"""SSE route and pump contracts."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from conftest import build_app
from test_chat_agent import store  # noqa: F401
from support.fake_mistral import FakeMistral
from api.mail import agent, chat_turns


@pytest.fixture(autouse=True)
def mock_context_resolution(monkeypatch):
    from api.routers.api.v1.chat import stream
    monkeypatch.setattr(stream, 'resolve_context', AsyncMock(return_value=None))


def test_revoked_context_rest_message_and_stream_code_cover_all_scopes(monkeypatch):
    from api.routers.api.v1.chat import stream
    from api.mail.chat_events import ErrorEvent
    async def revoked(**kwargs):
        yield ErrorEvent(code='context_revoked')
    monkeypatch.setattr(agent, 'run_turn_events', revoked)
    monkeypatch.setattr(stream, 'run_turn_events', revoked)
    client = TestClient(build_app())
    response = client.post('/api/v1/chat', json={'message': 'Hallo'})
    assert response.status_code == 409
    assert response.json()['detail'] == {'code': 'context_revoked', 'message':
        'Die Vorlage, Präferenzen oder die Auswahl von Konten, Kalendern oder Aufgaben sind nicht mehr gültig. Starte eine neue Unterhaltung.'}
    with client.stream('POST', '/api/v1/chat/stream', json={'text': 'Hallo'}) as response:
        assert response.status_code == 200
        events = [json.loads(line[5:]) for line in response.iter_lines() if line.startswith('data:')]
    assert events == [{'event': 'error', 'code': 'context_revoked'}]


def test_a_recipient_change_found_by_the_agent_answers_409(monkeypatch):
    from api.routers.api.v1.chat import stream
    from api.mail.chat_events import ErrorEvent
    async def changed(**kwargs):
        yield ErrorEvent(code='conversation_recipient_change_requires_new')
    monkeypatch.setattr(agent, 'run_turn_events', changed)
    monkeypatch.setattr(stream, 'run_turn_events', changed)
    client = TestClient(build_app())
    response = client.post('/api/v1/chat', json={'message': 'Hallo'})
    assert response.status_code == 409
    assert response.json()['detail']['code'] == 'conversation_recipient_change_requires_new'
    with client.stream('POST', '/api/v1/chat/stream', json={'text': 'Hallo'}) as response:
        events = [json.loads(line[5:]) for line in response.iter_lines() if line.startswith('data:')]
    assert events == [{'event': 'error', 'code': 'conversation_recipient_change_requires_new'}]


def test_stream_emits_sse_frames(monkeypatch):
    from api.routers.api.v1.chat import stream
    from api.mail.chat_events import StartEvent, DeltaEvent, DoneEvent

    async def fake(**kwargs):
        assert kwargs['locale'] == 'de'
        yield StartEvent(conversation_id='c', user_message_id='u', model='test-model')
        yield DeltaEvent(text='Hallo')
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    monkeypatch.setattr(stream, 'run_turn_events', fake)
    with TestClient(build_app()).stream('POST', '/api/v1/chat/stream', json={'text': 'Hallo', 'locale': 'de'}) as response:
        assert response.status_code == 200
        assert response.headers['content-type'].startswith('text/event-stream')
        lines = list(response.iter_lines())
    assert [line for line in lines if line.startswith('event:')] == ['event: start', 'event: delta', 'event: done']
    events = [json.loads(line[5:]) for line in lines if line.startswith('data:')]
    assert [event['event'] for event in events] == ['start', 'delta', 'done']
    assert events[0]['model'] == 'test-model'


def _model_stream_app(monkeypatch, *, known=('valid',)):
    from api.routers.api.v1.chat import stream
    from api.mail.chat_events import DoneEvent
    from api.mail.models_catalog import ChatModelOut
    seen = []
    async def fake(**kwargs):
        seen.append(kwargs)
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    async def models(): return [ChatModelOut(id=name, label=name, description='', is_default=False) for name in known]
    monkeypatch.setattr(stream, 'run_turn_events', fake)
    monkeypatch.setattr(stream, 'list_chat_models', models)
    return TestClient(build_app()), seen


def test_stream_passes_a_known_model_to_a_new_conversation(monkeypatch):
    client, seen = _model_stream_app(monkeypatch)
    with client.stream('POST', '/api/v1/chat/stream', json={'text': 'Hallo', 'model': 'valid'}) as response:
        assert response.status_code == 200
        list(response.iter_lines())
    assert seen[0]['model'] == 'valid' and seen[0]['conversation_id'] is None
    with client.stream('POST', '/api/v1/chat/stream', json={'text': 'Hallo'}) as response:
        list(response.iter_lines())
    assert seen[1]['model'] is None


def test_stream_refuses_an_unknown_model_before_it_starts(monkeypatch):
    client, seen = _model_stream_app(monkeypatch)
    response = client.post('/api/v1/chat/stream', json={'text': 'Hallo', 'model': 'gone'})
    assert response.status_code == 422
    assert response.json()['detail']['code'] == 'model_unknown'
    assert seen == []


def test_stream_does_not_check_the_model_of_an_existing_conversation(monkeypatch):
    from db.accessors import chat_conversation
    from unittest.mock import AsyncMock
    monkeypatch.setattr(chat_conversation, 'get_conversation', AsyncMock(return_value=object()))
    client, seen = _model_stream_app(monkeypatch)
    with client.stream('POST', '/api/v1/chat/stream', json={'text': 'Hallo', 'conversation_id': 'c', 'model': 'gone'}) as response:
        assert response.status_code == 200
        list(response.iter_lines())
    assert seen[0]['conversation_id'] == 'c'


async def paused_stream(monkeypatch, conversation_id=None):
    from api.routers.api.v1.chat import stream

    resume = asyncio.Event()
    async def deltas(*args):
        yield NS(content='Teil')
        await resume.wait()
        yield NS(content=' weiter')

    monkeypatch.setattr(agent, '_model_deltas', deltas)
    request = NS(is_disconnected=AsyncMock(return_value=False))
    response = await stream.chat_stream(stream.ChatStreamRequest(text='Hallo', conversation_id=conversation_id), request)
    frames = response.body_iterator
    start = json.loads((await anext(frames)).split('data:', 1)[1])
    assert start['event'] == 'start'
    return frames, start, resume


@pytest.mark.anyio
@pytest.mark.parametrize('revoked', [False, True])
async def test_stream_disconnect_after_start_keeps_the_turn_and_its_revocation_checks(store, monkeypatch, revoked):
    frames, start, resume = await paused_stream(monkeypatch)
    await frames.aclose()
    assert chat_turns.running_message(start['conversation_id']) == start['user_message_id']
    monkeypatch.setattr(agent.chat_context, 'is_live', AsyncMock(return_value=not revoked))
    resume.set()
    async with asyncio.timeout(2):
        while chat_turns.running_message(start['conversation_id']):
            await asyncio.sleep(0)
    answer = store.rows[-1]
    assert answer.role == 'assistant' and answer.stopped is revoked
    if revoked:
        assert agent.to_message_out(store.rows[0]).extras.turn_error == 'context_revoked'
    else:
        assert answer.content == 'Teil weiter'
        assert agent.to_message_out(store.rows[0]).extras.turn_error is None


@pytest.mark.anyio
@pytest.mark.parametrize('ending', ['stop', 'shutdown', 'timeout'])
async def test_cancel_stores_partial_answer_and_releases_conversation(store, monkeypatch, ending):
    from api.lifespan.shutdown import database, mail_worker

    if ending == 'timeout':
        monkeypatch.setattr(chat_turns, 'TURN_SECONDS', 0.1)
    frames, start, _ = await paused_stream(monkeypatch)
    conversation_id = start['conversation_id']
    assert 'event: status' in await anext(frames)
    assert 'event: delta' in await anext(frames)
    if ending == 'shutdown':
        dispose = AsyncMock()
        monkeypatch.setattr(database, 'dispose_engine', dispose)
        await mail_worker.shutdown(NS(state=NS()))
        assert store.rows[-1].stopped
        await database.shutdown(None)
        dispose.assert_awaited_once()
    elif ending == 'stop':
        from db.accessors import chat_conversation, agent_access
        monkeypatch.setattr(chat_conversation, 'list_conversations', AsyncMock(return_value=list(store.conversations.values())))
        path = f'/api/v1/chat/conversations/{conversation_id}/stop'
        body = {'user_message_id': start['user_message_id']}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app()), base_url='http://app.test') as client:
            listing = await client.get('/api/v1/chat/conversations')
            assert listing.json()[0]['running_user_message_id'] == start['user_message_id']
            monkeypatch.setattr(agent_access, 'is_enabled', AsyncMock(return_value=True))
            headers = {'x-api-key': uuid4().hex}
            assert (await client.post(path, json=body, headers=headers)).status_code == 403
            assert (await client.get('/api/v1/chat/conversations', headers=headers)).json()[0]['running_user_message_id'] is None
            assert (await client.post(path, json={'user_message_id': 'earlier'})).json() is False
            for suffix, key in [('/stream', 'text'), ('', 'message')]:
                second = await client.post('/api/v1/chat' + suffix, json={'conversation_id': conversation_id, key: 'Weiter'})
                assert second.status_code == 409 and second.json()['detail']['code'] == 'turn_running'
            assert len(store.rows) == 1
            assert (await client.post(path, json=body)).json() is True
            assert (await client.post(path, json=body)).json() is False
    done = json.loads((await asyncio.wait_for(anext(frames), timeout=2)).split('data:', 1)[1])
    await frames.aclose()
    assert done['event'] == 'done' and done['stopped'] and done['message_id'] == store.rows[-1].id
    assert len(store.rows) == 2 and store.rows[-1].content == 'Teil' and store.rows[-1].stopped
    assert chat_turns.running_message(conversation_id) is None
    again, _, resume = await paused_stream(monkeypatch, conversation_id)
    resume.set()
    assert 'event: done' in [frame async for frame in again][-1]


@pytest.mark.anyio
@pytest.mark.parametrize('voice_response', [False, True])
@pytest.mark.parametrize('status, code', [(401, 'model_access'), (402, 'model_access'), (403, 'model_access'), (502, 'model_unavailable')])
async def test_stream_names_a_model_access_error_in_its_error_event(store, monkeypatch, status, code, voice_response):
    from api.routers.api.v1.chat.stream import sse_frames
    from test_chat_agent import PROVIDER_TEXT, http_error
    monkeypatch.setattr(agent, 'mistral_client', lambda: FakeMistral(streams=[http_error(status)]))
    turn = agent.run_turn_events(conversation_id=None, text='Hallo', voice_response=voice_response)
    frames = [frame async for frame in sse_frames(turn, AsyncMock(return_value=False))]
    assert 'event: error' in frames[-1]
    assert json.loads(frames[-1].split('data:', 1)[1]) == {'event': 'error', 'code': code}
    assert not any(PROVIDER_TEXT in frame for frame in frames)


@pytest.mark.anyio
async def test_oversized_chat_ends_the_stream_without_a_model_call_or_empty_answer(store, monkeypatch):
    from api.routers.api.v1.chat.stream import sse_frames
    fake = FakeMistral(streams=[])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    monkeypatch.setattr(agent.chat_budget.env, 'mail_chat_context_tokens', 4096)
    turn = agent.run_turn_events(conversation_id=None, text='Hallo')
    frames = [frame async for frame in sse_frames(turn, AsyncMock(return_value=False))]
    assert json.loads(frames[-1].split('data:', 1)[1]) == {'event': 'error', 'code': 'context_too_large'}
    assert not fake.requests and [r.role for r in store.rows] == ['user']


@pytest.mark.anyio
async def test_close_after_start_saves_stopped_reply_before_turn_context_exists(store):
    events = agent.run_turn_events(conversation_id=None, text='Synthetic message')
    assert (await anext(events)).event == 'start'
    await events.aclose()
    assert store.rows[-1].role == 'assistant' and store.rows[-1].stopped


@pytest.mark.anyio
async def test_ping_keeps_pending_step_alive():
    from api.routers.api.v1.chat.stream import sse_frames
    from api.mail.chat_events import DeltaEvent
    cancelled = False
    async def slow():
        nonlocal cancelled
        try:
            await asyncio.sleep(0.04)
            yield DeltaEvent(text='ok')
        except asyncio.CancelledError:
            cancelled = True
            raise
    frames = [frame async for frame in sse_frames(slow(), AsyncMock(return_value=False), ping_seconds=0.01)]
    assert ': ping\n\n' in frames and any('event: delta' in frame for frame in frames)
    assert not cancelled


def test_stream_schema_exports_chat_event():
    schema = build_app().openapi()
    response = schema['paths']['/api/v1/chat/stream']['post']['responses']['200']['content']
    assert set(response) == {'text/event-stream'}
    assert response['text/event-stream']['schema'] == {'$ref': '#/components/schemas/ChatEvent'}
    components = schema['components']['schemas']
    assert len(components['ChatEvent']['oneOf']) == 9
    assert 'CalendarsEvent' in components
    assert components['ChatEvent']['discriminator']['propertyName'] == 'event'
    for name in ('StartEvent', 'StatusEvent', 'DeltaEvent', 'MailsEvent', 'ProposalEvent', 'SuggestionsEvent', 'DoneEvent', 'ErrorEvent'):
        assert set(components[name]['properties']) == set(components[name]['required'])
    assert 'MailRefOut' in components and 'ChatMessageOut' in components


def test_continue_stream_accepts_only_a_click_in_an_existing_text_conversation(monkeypatch):
    from db.accessors import chat_conversation

    monkeypatch.setattr(chat_conversation, 'get_conversation', AsyncMock(return_value=object()))
    client, seen = _model_stream_app(monkeypatch)
    click = {'conversation_id': 'c', 'continue_proposal_id': 'card', 'expected_mail_scope_version': 4}
    for invalid in [{}, {'continue_proposal_id': 'card'}, {**click, 'text': 'New request'},
                    {**click, 'voice_response': True}, {**click, 'context_message_id': 'other'},
                    {**click, 'context_occurrence_id': 'other'}]:
        assert client.post('/api/v1/chat/stream', json=invalid).status_code == 422
    assert seen == []
    assert client.post('/api/v1/chat/stream', json=click).status_code == 200
    assert seen[0]['continue_proposal_id'] == 'card' and seen[0]['text'] == ''
    assert seen[0]['expected_mail_scope_version'] == 4


@pytest.mark.anyio
@pytest.mark.parametrize('case', ['approved', 'pending', 'stop'])
async def test_disconnect_during_bulk_action_only_an_explicit_stop_interrupts_it(store, monkeypatch, standing_approvals, case):
    from db.accessors import chat_message
    from db.models.mail_message import MailMessage
    from api.mail import proposals
    from api.routers.api.v1.chat import stream
    from test_chat_agent import chunk

    mails = [MailMessage(account_id=store.account.id, provider_uid=str(i), folder='INBOX') for i in range(3)]
    ids = [mail.id for mail in mails]
    store.mail.messages.update({mail.id: mail for mail in mails})
    call = chunk('propose_action', {'kind': 'archive', 'message_ids': ids, 'reason': 'Aufräumen'})
    fake = FakeMistral(streams=[[call], ['Antwort']])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    entered, resume = asyncio.Event(), asyncio.Event()
    applied = []

    async def claim(id, **options):
        assert options['standing_kind'] == 'archive' and 'archive' in standing_approvals
        row = await chat_message.get_message(id)
        row.proposal_status = 'running'
        return row

    async def archive(id, kind):
        applied.append(id)
        entered.set()
        await resume.wait()
        return NS(id=f'undo-{id}')

    if case == 'pending':
        # Lose the reader before the tool even checks whether this card may run.
        check = proposals.confirm_by_standing_approval
        async def paused_check(message):
            entered.set()
            await resume.wait()
            return await check(message)
        monkeypatch.setattr(proposals, 'confirm_by_standing_approval', paused_check)
    else:
        standing_approvals.append('archive')
    monkeypatch.setattr(chat_message, 'claim_proposal', claim)
    monkeypatch.setattr(proposals.actions, 'apply_action', archive)
    monkeypatch.setattr(proposals.draft_attachment_access, 'delete_for_proposal', AsyncMock())
    request = NS(is_disconnected=AsyncMock(return_value=False))
    response = await stream.chat_stream(stream.ChatStreamRequest(text='Archivieren'), request)
    frames = response.body_iterator
    start = json.loads((await anext(frames)).split('data:', 1)[1])
    async with asyncio.timeout(2):
        await entered.wait()
        request.is_disconnected.return_value = True
        assert [frame async for frame in frames] == []
        if case == 'stop':
            stopping = asyncio.create_task(chat_turns.stop(start['conversation_id'], start['user_message_id']))
            await asyncio.sleep(0)
        resume.set()
        if case == 'stop':
            assert await stopping
        while chat_turns.running_message(start['conversation_id']):
            await asyncio.sleep(0)
    card, = [agent.to_message_out(row) for row in store.rows if row.role == 'proposal']
    assert card.proposal_status == {'approved': 'done', 'pending': 'pending', 'stop': 'partial'}[case]
    assert applied == {'approved': ids, 'pending': [], 'stop': ids[:1]}[case]
    if applied:
        assert card.proposal.result.undo_action_ids == [f'undo-{id}' for id in applied]
        assert [item.code for item in card.proposal.result.failed] == ['interrupted'] * (len(ids) - len(applied))
    assert store.rows[-1].stopped is (case == 'stop')
    if case != 'stop':
        assert store.rows[-1].content == 'Antwort'


@pytest.mark.anyio
async def test_stop_racing_an_answer_commit_does_not_append_another_answer(store, monkeypatch):
    from db.accessors import chat_message

    committed, acknowledged = asyncio.Event(), asyncio.Event()
    add = chat_message.add_message
    async def write(**kwargs):
        row = await add(**kwargs)
        if row.role == 'assistant':
            committed.set()
            await acknowledged.wait()
        return row

    monkeypatch.setattr(chat_message, 'add_message', write)
    frames, start, resume = await paused_stream(monkeypatch)
    resume.set()
    async with asyncio.timeout(2):
        await committed.wait()
        stop = asyncio.create_task(chat_turns.stop(start['conversation_id'], start['user_message_id']))
        await asyncio.sleep(0)
        acknowledged.set()
        assert not await stop
        result = [frame async for frame in frames]
    assert json.loads(result[-1].split('data:', 1)[1])['stopped'] is False
    assert len(store.rows) == 2 and not store.rows[-1].stopped


@pytest.mark.anyio
async def test_unread_subscription_does_not_hold_the_turn_or_drop_its_start(store, monkeypatch):
    from api.routers.api.v1.chat import stream

    monkeypatch.setattr(chat_turns, 'MAX_BUFFERED_EVENTS', 2)
    monkeypatch.setattr(agent, 'mistral_client', lambda: FakeMistral(streams=[['Teil', ' weiter']]))
    response = await stream.chat_stream(stream.ChatStreamRequest(text='Hallo'), NS(is_disconnected=AsyncMock(return_value=False)))
    async with asyncio.timeout(2):
        while not store.rows or chat_turns.running_message(store.rows[0].conversation_id):
            await asyncio.sleep(0)
    frames = [frame async for frame in response.body_iterator]
    assert len(frames) == 2 and 'event: start' in frames[0]
    assert store.rows[-1].content == 'Teil weiter' and not store.rows[-1].stopped


@pytest.mark.anyio
async def test_concurrent_request_cannot_write_a_second_context_and_refusal_releases_slot(store, monkeypatch):
    from api.errors import refuse
    from api.routers.api.v1.chat import stream
    from fastapi import HTTPException

    conversation = await store.create()
    entered, finish = asyncio.Event(), asyncio.Event()
    async def resolve(**kwargs):
        entered.set()
        await finish.wait()
        raise refuse(409, 'chat_settings_changed', 'Check the account selection.')

    monkeypatch.setattr(stream, 'resolve_context', AsyncMock(side_effect=resolve))
    body = stream.ChatStreamRequest(text='Hallo', conversation_id=conversation.id)
    async with asyncio.timeout(2):
        first = asyncio.create_task(stream.chat_stream(body, None))
        await entered.wait()
        with pytest.raises(HTTPException) as second:
            await stream.chat_stream(body, None)
        assert second.value.status_code == 409 and second.value.detail['code'] == 'turn_running'
        stream.resolve_context.assert_awaited_once()
        finish.set()
        with pytest.raises(HTTPException) as refused:
            await first
        assert refused.value.detail['code'] == 'chat_settings_changed'
        assert store.rows == []
        monkeypatch.setattr(stream, 'resolve_context', agent.resolve_context)
        frames, _, resume = await paused_stream(monkeypatch, conversation.id)
        resume.set()
        assert 'event: done' in [frame async for frame in frames][-1]


@pytest.mark.anyio
async def test_json_request_cancellation_does_not_cancel_its_turn(store, monkeypatch):
    from api.routers.api.v1.chat import route

    entered, resume = asyncio.Event(), asyncio.Event()
    async def deltas(*args):
        entered.set()
        await resume.wait()
        yield NS(content='Antwort')

    monkeypatch.setattr(agent, '_model_deltas', deltas)
    async with asyncio.timeout(2):
        request = asyncio.create_task(route.chat_turn(route.ChatTurnRequest(message='Hallo')))
        await entered.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        user, = store.rows
        assert chat_turns.running_message(user.conversation_id) == user.id
        resume.set()
        while chat_turns.running_message(user.conversation_id):
            await asyncio.sleep(0)
    assert store.rows[-1].content == 'Antwort' and not store.rows[-1].stopped


@pytest.mark.anyio
@pytest.mark.parametrize('code', ['model_unavailable', 'context_too_large', 'context_revoked'])
async def test_failure_after_disconnect_is_visible_in_browser_history_only(store, monkeypatch, code):
    from db.accessors import agent_access
    from api.routers.api.v1.chat import stream
    from test_chat_agent import http_error

    monkeypatch.setattr(agent, 'mistral_client', lambda: FakeMistral(streams=[http_error(502)]))
    monkeypatch.setattr(agent.chat_budget, 'fit_request', lambda *_: code != 'context_too_large')
    monkeypatch.setattr(agent.chat_context, 'is_live', AsyncMock(return_value=code != 'context_revoked'))
    monkeypatch.setattr(agent.chat_context, 'replaced_feed_contexts', AsyncMock(return_value=set()))
    monkeypatch.setattr(agent_access, 'is_enabled', AsyncMock(return_value=True))
    body = stream.ChatStreamRequest(text='Hallo', request_id=uuid4())
    response = await stream.chat_stream(body, NS(is_disconnected=AsyncMock(return_value=True)))
    assert [frame async for frame in response.body_iterator] == []
    async with asyncio.timeout(2):
        while not store.rows or chat_turns.running_message(store.rows[0].conversation_id):
            await asyncio.sleep(0)
    user, = store.rows
    assert user.role == 'user'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app()), base_url='http://app.test') as client:
        path = '/api/v1/chat/history'
        params = {'conversation_id': user.conversation_id}
        assert (await client.get(path, params=params)).json()[0]['extras']['turn_error'] == code
        external = await client.get(path, params=params, headers={'x-api-key': uuid4().hex})
        assert external.json()[0]['extras']['turn_error'] is None


@pytest.mark.anyio
async def test_lost_start_can_be_recovered_and_stopped_without_resubmitting(store, monkeypatch):
    from db.accessors import agent_access
    from api.routers.api.v1.chat import stream

    entered = asyncio.Event()
    async def deltas(*args):
        yield NS(content='Teil')
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(agent, '_model_deltas', deltas)
    monkeypatch.setattr(agent_access, 'is_enabled', AsyncMock(return_value=True))
    request_id = str(uuid4())
    body = stream.ChatStreamRequest(text='Hallo', request_id=request_id)
    response = await stream.chat_stream(body, NS(is_disconnected=AsyncMock(return_value=True)))
    assert [frame async for frame in response.body_iterator] == []
    async with asyncio.timeout(3):
        await entered.wait()
        user, = store.rows
        path = '/api/v1/chat/stream/recover'
        data = {'request_id': request_id, 'stop': True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app()), base_url='http://app.test') as client:
            assert (await client.post(path, json=data, headers={'x-api-key': uuid4().hex})).status_code == 403
            assert (await client.post(path, json={'request_id': str(uuid4())})).json() == 'unknown'
            start = (await client.post(path, json={'request_id': request_id})).json()
            assert start['conversation_id'] == user.conversation_id and start['user_message_id'] == user.id
            assert chat_turns.running_message(user.conversation_id) == user.id
            assert (await client.post(path, json=data)).json() == start
            while chat_turns.running_message(user.conversation_id):
                await asyncio.sleep(0)
            assert len(store.rows) == 2 and store.rows[-1].content == 'Teil' and store.rows[-1].stopped
            duplicate = await client.post('/api/v1/chat/stream', json={'text': 'Hallo', 'request_id': request_id})
            assert duplicate.status_code == 409 and len(store.rows) == 2
            frames, second, resume = await paused_stream(monkeypatch, user.conversation_id)
            assert (await client.post(path, json=data)).json() == start
            assert chat_turns.running_message(user.conversation_id) == second['user_message_id']
            resume.set()
            assert 'event: done' in [frame async for frame in frames][-1]
            assert not store.rows[-1].stopped


@pytest.mark.anyio
async def test_stop_during_preflight_runs_no_model_and_saves_stopped_answer(store, monkeypatch):
    from api.routers.api.v1.chat import stream
    from fastapi import HTTPException

    request_id = uuid4()
    async def resolve(**kwargs):
        assert chat_turns.recover(request_id, stop_requested=True) == 'pending'
        return await agent.resolve_context(**kwargs)

    monkeypatch.setattr(stream, 'resolve_context', resolve)
    fake = FakeMistral(streams=[])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    body = stream.ChatStreamRequest(text='Hallo', request_id=request_id)
    response = await stream.chat_stream(body, NS(is_disconnected=AsyncMock(return_value=True)))
    # Before the new task gets its first timeslice, a voice turn cannot take its slot.
    with pytest.raises(HTTPException) as busy:
        with chat_turns.reserve(next(iter(store.conversations))):
            pytest.fail('A second turn entered the new conversation')
    assert busy.value.status_code == 409
    assert [frame async for frame in response.body_iterator] == []
    async with asyncio.timeout(2):
        while not store.rows or chat_turns.running_message(store.rows[0].conversation_id):
            await asyncio.sleep(0)
    assert not fake.requests and len(store.rows) == 2 and store.rows[-1].stopped
    assert chat_turns.recover(request_id, stop_requested=False).user_message_id == store.rows[0].id
    late = uuid4()
    assert chat_turns.recover(late, stop_requested=True) == 'unknown'
    with pytest.raises(HTTPException) as refused:
        await stream.chat_stream(stream.ChatStreamRequest(text='Hallo', request_id=late), None)
    assert refused.value.status_code == 409 and len(store.rows) == 2


@pytest.mark.anyio
@pytest.mark.parametrize('existing', [True, False])
async def test_live_voice_and_text_share_the_slot_until_voice_exits(store, monkeypatch, existing):
    from api.routers.api.v1.audio.live import turn
    from api.routers.api.v1.chat import stream
    from fastapi import HTTPException

    conversation = await store.create()
    monkeypatch.setattr(turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(turn, 'live_voice_covers', AsyncMock(return_value=True))
    monkeypatch.setattr(turn, 'resolve_locale', AsyncMock(return_value='de'))
    monkeypatch.setattr(turn.ui_settings, 'get_or_create', AsyncMock(return_value=NS(voice_model='test', speech_pace='normal', locale='de')))
    resolve = AsyncMock(return_value=(conversation, NS(id='ctx'), None))
    monkeypatch.setattr(turn, 'resolve_context', resolve)
    body = {'voice_response': True, 'text': 'Hallo', 'conversation_id': conversation.id}
    def socket(data):
        return NS(accept=AsyncMock(), close=AsyncMock(), send_json=AsyncMock(), receive_text=AsyncMock(return_value=json.dumps(data)))

    async def voice(*args, **kwargs):
        assert chat_turns.running_message(conversation.id) is None
        with pytest.raises(HTTPException) as refused:
            await stream.chat_stream(stream.ChatStreamRequest(conversation_id=conversation.id, text='Hallo'), None)
        assert refused.value.status_code == 409
        other = socket(body)
        await turn.voice_turn(other)
        other.send_json.assert_awaited_once_with({'event': 'refusal', 'code': 'turn_running'})
        raise turn.WebSocketDisconnect()

    monkeypatch.setattr(turn, 'run_voice_turn', voice)
    first = socket(body if existing else {**body, 'conversation_id': None})
    await turn.voice_turn(first)
    first.close.assert_awaited_once_with()
    resolve.assert_awaited_once()
    frames, _, resume = await paused_stream(monkeypatch, conversation.id)
    other = socket(body)
    await turn.voice_turn(other)
    other.send_json.assert_awaited_once_with({'event': 'refusal', 'code': 'turn_running'})
    resume.set()
    assert 'event: done' in [frame async for frame in frames][-1]


@pytest.mark.anyio
async def test_error_storage_failure_preserves_the_error_and_releases_the_slot(store, monkeypatch, caplog):
    from api.routers.api.v1.chat import stream

    monkeypatch.setattr(agent.message_access, 'record_turn_error', AsyncMock(side_effect=RuntimeError('private detail')))
    monkeypatch.setattr(agent.chat_budget, 'fit_request', lambda *_: False)
    conversation = await store.create()
    body = stream.ChatStreamRequest(text='Hallo', conversation_id=conversation.id)
    response = await stream.chat_stream(body, NS(is_disconnected=AsyncMock(return_value=False)))
    frames = [frame async for frame in response.body_iterator]
    assert json.loads(frames[-1].split('data:', 1)[1])['code'] == 'context_too_large'
    assert 'Chat error storage failed: RuntimeError' in caplog.text and 'private detail' not in caplog.text
    with chat_turns.reserve(conversation.id):
        pass


@pytest.mark.anyio
async def test_error_record_preserves_continuation_metadata_and_never_changes_a_card(store):
    messages = agent.message_access
    conversation = await store.create()
    click = await messages.add_message(conversation_id=conversation.id, role='continuation', extras_json='{"other":1}')
    card = await messages.add_message(conversation_id=conversation.id, role='proposal', proposal_status='pending')
    await messages.record_turn_error(click.id, 'context_too_large')
    await messages.record_turn_error(card.id, 'context_too_large')
    assert json.loads(click.extras_json) == {'other': 1, 'turn_error': 'context_too_large'}
    assert card.extras_json == '' and card.proposal_status == 'pending'
