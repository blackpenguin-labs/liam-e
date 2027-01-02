"""Connector capability boundaries."""

import ast
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.mail import connectors
from api.routers.api.v1.mail import connectors as routes


def test_call_tool_route_is_gone():
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1/mail/connectors")
    assert TestClient(app).post("/api/v1/mail/connectors/gmail/tools/send_email", json={}).status_code in (404, 405)
    assert "mail_connector_call_tool" not in {op["operationId"] for path in app.openapi()["paths"].values() for op in path.values()}


@pytest.mark.anyio
async def test_read_call_refuses_write_tool():
    with pytest.raises(connectors.ToolNotAllowedError):
        await connectors.call_read_tool("gmail", "send_email", {})


@pytest.mark.anyio
async def test_write_call_refuses_unknown_tool():
    with pytest.raises(connectors.ToolNotAllowedError):
        await connectors.call_write_tool("gmail", "delete_label", {})


def test_only_send_and_actions_call_write_tools():
    root = Path(__file__).parents[1] / "src/api"
    allowed = {"mail/connectors.py", "mail/send.py", "mail/actions.py"}
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text())
        if any(getattr(node, "attr", None) == "call_write_tool" or getattr(node, "id", None) == "call_write_tool" or getattr(node, "name", None) == "call_write_tool" for node in ast.walk(tree)):
            assert path.relative_to(root).as_posix() in allowed


@pytest.mark.anyio
async def test_named_mailbox_is_pinned_for_reads_and_writes(monkeypatch):
    import json
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlsplit
    from unittest.mock import AsyncMock
    from api.mail import connector_mailbox

    mailbox = SimpleNamespace(id='account-a', provider='gmail', email_address='a@example.test')
    thread = {'id': 'sent-thread', 'messages': [{'id': 'sent-message', 'labelIds': ['SENT'], 'sender': 'A <a@example.test>'}]}
    listing = AsyncMock(return_value={'credentials': [{'name': 'credential A/1', 'authentication_type': 'oauth2'}]})
    monkeypatch.setattr(connectors, '_get', listing)
    sent = []
    visible = thread

    async def dispatch(path, payload):
        parsed = urlsplit(path)
        assert parse_qs(parsed.query) == {'credentials_name': ['credential A/1']}
        tool = parsed.path.split('/')[-2]
        if tool == 'search_threads':
            assert payload['arguments']['query'] == 'in:sent from:me'
            result = {'threads': [visible]}
        elif tool == 'get_thread':
            result = visible
        else:
            sent.append(tool)
            result = {'id': 'sent-copy', 'threadId': 'sent-thread'}
        return {'content': [{'text': json.dumps(result)}]}

    invalidated = AsyncMock()
    monkeypatch.setattr(connector_mailbox.chat_settings, 'invalidate_connector', invalidated)
    monkeypatch.setattr(connectors, '_post', dispatch)
    async with connector_mailbox.bound_mailbox(mailbox, cursor='234', bootstrap=True, check_after=True) as (binding, progress):
        assert progress == ''
    state = SimpleNamespace(connector_verified=True, connector_generation=0, connector_cursor=connector_mailbox.encode(binding, '350'))
    monkeypatch.setattr(connector_mailbox.mail_sync_state, 'get_state', AsyncMock(return_value=state))
    listing.return_value = {'credentials': [{'name': 'new-default', 'authentication_type': 'oauth2'}]}
    await connectors.call_write_tool(mailbox, 'send_email', {})
    assert sent == ['send_email']
    assert listing.await_count == 1
    visible = {'id': 'different-thread', 'messages': thread['messages']}
    with pytest.raises(connector_mailbox.MailboxUnavailable):
        await connectors.call_write_tool(mailbox, 'send_email', {})
    assert sent == ['send_email']
    invalidated.assert_awaited_once_with(mailbox.id, 0, observed=state)
    assert connectors.mailbox_credential.get() is None


@pytest.mark.anyio
async def test_connector_change_during_sync_discards_the_unverified_page(fake_store, monkeypatch):
    from unittest.mock import AsyncMock
    from api.mail import connector_mailbox, sync, sync_connector
    from api.mail.sync_types import SyncChanges
    account = await fake_store.create_account(provider='gmail', auth_type=connectors.CONNECTOR, email_address='a@example.test')
    binding = ('named', 'thread-a', 'message-a')
    await fake_store.save_state(account_id=account.id, cursor='27', connector_cursor=connector_mailbox.encode(binding, '27'), connector_verified=True)
    thread = {'id': 'thread-a', 'messages': [{'id': 'message-a', 'sender': account.email_address, 'labelIds': ['SENT']}]}
    monkeypatch.setattr(connectors, 'call_read_tool_json', AsyncMock(side_effect=[thread, {'id': 'thread-b', 'messages': []}]))
    invalidated = AsyncMock()
    monkeypatch.setattr(connector_mailbox.chat_settings, 'invalidate_connector', invalidated)
    monkeypatch.setattr(sync_connector, 'fetch_changes', AsyncMock(return_value=SyncChanges(cursor='29', full_rebuild=True)))
    monkeypatch.setattr(sync.message_access, 'trash_conflicts', AsyncMock(return_value={}))
    replace = AsyncMock()
    monkeypatch.setattr(sync.message_access, 'delete_folder', replace)
    result = await sync.sync_account(account.id)
    assert (result.status, result.error_code) == ('error', 'auth_expired')
    replace.assert_not_awaited()
    invalidated.assert_awaited_once_with(account.id, 1, observed=await fake_store.get_state(account.id))


@pytest.mark.anyio
@pytest.mark.parametrize('after,status_code', [(False, 429), (True, 503), (True, None)])
async def test_transient_proof_failure_retains_the_mailbox_binding(monkeypatch, after, status_code):
    import httpx
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from api.mail import connector_mailbox
    account = SimpleNamespace(id='account', provider='gmail', email_address='a@example.test')
    thread = {'id': 'thread', 'messages': [{'id': 'message', 'sender': account.email_address, 'labelIds': ['SENT']}]}
    request = httpx.Request('GET', 'https://example.test')
    error = httpx.ReadTimeout('timeout', request=request) if status_code is None else httpx.HTTPStatusError(
        'temporary', request=request, response=httpx.Response(status_code, request=request))
    monkeypatch.setattr(connectors, 'call_read_tool_json', AsyncMock(side_effect=[thread, error] if after else [error]))
    invalidate = AsyncMock()
    monkeypatch.setattr(connector_mailbox.chat_settings, 'invalidate_connector', invalidate)
    with pytest.raises(httpx.HTTPError):
        async with connector_mailbox.bound_mailbox(account, cursor=connector_mailbox.encode(('pinned', 'thread', 'message'), '12'), check_after=True):
            assert after
    invalidate.assert_not_awaited()
    assert connectors.mailbox_credential.get() is None


@pytest.mark.anyio
@pytest.mark.parametrize('header,original,changed,display', [
    ('subject', 'Example', 'Edited', 'Example'),
    ('subject', 'x' * 2001, 'x' * 2000 + 'y', 'x' * 2000),
    ('subject', 'Ex\x00ample', 'Example', 'Example'),
    ('sender', 'x' * 2000 + ' <a@example.test>', 'x' * 2000 + ' <b@example.test>', 'x' * 2000),
    ('sender', 'Test\ud83d <a@example.test>', 'Test <a@example.test>', 'Test <a@example.test>'),
], ids=['ordinary', 'capped-subject', 'cleaned-subject', 'capped-sender', 'cleaned-sender'])
async def test_incoming_only_labels_verify_the_target_message_without_allowing_send(
    monkeypatch, fake_store, header, original, changed, display,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from api.mail import actions, connector_mailbox, sync_connector
    account = await fake_store.create_account(provider='outlook', auth_type=connectors.CONNECTOR, email_address='')
    row = {'id': 'uid', 'sender': 'a@example.test', 'subject': 'Example', 'date': '2026-03-01T12:00:00+00:00',
           'labelIds': ['INBOX', 'UNREAD']}
    row[header] = original
    thread = {'id': 'thread', 'messages': [row]}
    get = AsyncMock(side_effect=[{'threads': [thread]}, thread, thread,
                                 {'id': 'thread', 'messages': [{**row, header: changed}]},
                                 {'id': 'thread', 'messages': []}])
    monkeypatch.setattr(connectors, 'call_read_tool_json', get)
    monkeypatch.setattr(connector_mailbox, '_credential', AsyncMock(return_value='pinned'))
    changes = await sync_connector.fetch_changes(account, cursor='', folders=['INBOX'], limit=20, max_body_chars=100)
    parsed, = changes.upserts
    mail = SimpleNamespace(account_id=account.id, **parsed)
    assert getattr(mail, header) == display

    async def dispatch(*args):
        assert connectors.mailbox_credential.get() == 'pinned'
        return '{}'
    write = AsyncMock(side_effect=dispatch)
    monkeypatch.setattr(connectors, '_call_tool', write)
    await actions.write_connector_labels(account, mail, added=[], removed=['UNREAD'])
    with pytest.raises(connector_mailbox.MailboxUnavailable):
        await actions.write_connector_labels(account, mail, added=['TRASH'], removed=[])
    with pytest.raises(connector_mailbox.MailboxUnavailable):
        await actions.write_connector_labels(account, mail, added=['TRASH'], removed=[])
    with pytest.raises(connector_mailbox.MailboxUnavailable):
        await connectors.call_write_tool(account, 'send_email', {}, target=mail)
    write.assert_awaited_once_with('outlook', 'unlabel_message', {'messageId': mail.provider_uid, 'labelIds': ['UNREAD']})
    assert connectors.mailbox_credential.get() is None
    monkeypatch.setattr(connector_mailbox, '_credential', AsyncMock(side_effect=connector_mailbox.MailboxUnproven()))
    get.reset_mock()
    with pytest.raises(connector_mailbox.MailboxUnavailable):
        await actions.write_connector_labels(account, mail, added=['TRASH'], removed=[])
    get.assert_not_awaited()
    assert write.await_count == 1


@pytest.mark.anyio
async def test_incoming_only_label_proof_rejects_rebinding_and_ambiguous_evidence(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.mail import connector_mailbox
    from db.models.mail_message import MailMessage

    account = SimpleNamespace(id='account-a', provider='gmail', email_address='')
    other_account = SimpleNamespace(id='account-b', provider='gmail', email_address='')
    row = {'id': 'uid', 'sender': 'Synthetic <a@example.test>', 'subject': 'Example'}
    proof = connector_mailbox.inbox_header_proof(account.id, 'thread', row)
    mail = MailMessage(account_id=account.id, provider_uid='uid', thread_id='thread', connector_inbox_header_proof=proof)
    credential = AsyncMock(return_value='named')
    get = AsyncMock()
    monkeypatch.setattr(connector_mailbox, '_credential', credential)
    monkeypatch.setattr(connectors, 'call_read_tool_json', get)

    for selected, stored in [(other_account, mail), (account, mail.model_copy(update={'connector_inbox_header_proof': None})),
                             (account, mail.model_copy(update={'connector_inbox_header_proof': b'invalid'}))]:
        with pytest.raises(connector_mailbox.MailboxUnavailable):
            async with connector_mailbox.bound_inbox_message(selected, stored):
                pytest.fail('Unproven label target')
    credential.assert_not_awaited()
    get.assert_not_awaited()

    for selected, stored, thread in [
        (other_account, mail.model_copy(update={'account_id': other_account.id}), {'id': 'thread', 'messages': [row]}),
        (account, mail.model_copy(update={'thread_id': 'other'}), {'id': 'other', 'messages': [row]}),
        (account, mail.model_copy(update={'provider_uid': 'other'}), {'id': 'thread', 'messages': [dict(row, id='other')]}),
        (account, mail, {'id': 'other', 'messages': [row]}),
        (account, mail, {'id': 'thread', 'messages': [dict(row, id='other')]}),
        (account, mail, {'id': 'thread', 'messages': [row, dict(row, subject='Conflicting duplicate')]}),
        (account, mail, {'id': 'thread', 'messages': [dict(row, subject=None)]}),
        (account, mail, {'id': 'thread', 'messages': [{'id': 'uid', 'sender': row['sender']}]}),
        (account, mail, {'id': 'thread', 'messages': None}),
    ]:
        get.return_value = thread
        with pytest.raises(connector_mailbox.MailboxUnavailable):
            async with connector_mailbox.bound_inbox_message(selected, stored):
                pytest.fail('Unproven label target')
        assert connectors.mailbox_credential.get() is None


@pytest.mark.anyio
async def test_insights_removed_from_existing_mail_are_rescheduled(fake_store, monkeypatch):
    """An unverified connector sync that rewrites a stored text queues the insight job with that change."""
    from unittest.mock import AsyncMock
    from api.mail import connector_mailbox, sync, sync_connector
    from api.mail.sync_types import SyncChanges
    from db.accessors import mail_message
    from db.models.mail_message import MailMessage
    account = await fake_store.create_account(provider='gmail', auth_type=connectors.CONNECTOR, email_address='known@example.test')
    await fake_store.save_state(account_id=account.id, cursor='19')
    # Text from an older extraction: the sync that rewrites it drops the insight that summarized it.
    row = MailMessage(id='m1', account_id=account.id, provider_uid='5', body_text='old', body_version=sync.BODY_VERSION - 1)
    fake_store.messages[row.id] = row

    async def upsert(*, invalidated_insights=None, drop_insight=False, **fields):
        if drop_insight:
            invalidated_insights.append(row.id)
        return row

    monkeypatch.setattr(connector_mailbox, 'inbox_only', lambda account: True)
    monkeypatch.setattr(sync_connector, 'fetch_changes', AsyncMock(return_value=SyncChanges(
        upserts=[{'folder': 'INBOX', 'provider_uid': '5', 'body_text': 'new'}], cursor='25')))
    monkeypatch.setattr(mail_message, 'trash_conflicts', AsyncMock(return_value={}))
    monkeypatch.setattr(mail_message, 'reconcile_label_folders', AsyncMock(return_value=(set(), {})))
    monkeypatch.setattr(mail_message, 'upsert_message', upsert)
    monkeypatch.setattr(sync, 'refresh_bodies', AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, 'refresh_html_bodies', AsyncMock())
    result = await sync.sync_account(account.id)
    assert result.status == 'ok' and result.new_message_ids == [] and result.refresh_insights
    assert [(job.kind, job.dedupe_key) for job in fake_store.jobs.values()] == [('insights', f'insights:{account.id}')]


@pytest.mark.anyio
async def test_named_legacy_account_keeps_its_index_when_identity_is_unprovable(fake_store, monkeypatch):
    from unittest.mock import AsyncMock
    from api.mail import connector_mailbox, sync, sync_connector
    account = await fake_store.create_account(provider='gmail', auth_type=connectors.CONNECTOR, email_address='known@example.test')
    await fake_store.save_state(account_id=account.id, cursor='19')
    monkeypatch.setattr(connector_mailbox, '_credential', AsyncMock(return_value='named'))
    monkeypatch.setattr(connectors, 'call_read_tool_json', AsyncMock(return_value={'threads': []}))
    fetch = AsyncMock()
    monkeypatch.setattr(sync_connector, 'fetch_changes', fetch)
    result = await sync.sync_account(account.id)
    assert result.status == 'error'
    assert (await fake_store.get_state(account.id)).cursor == '19'
    fetch.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize('tool,target_key', [
    ('label_message', 'messageId'), ('unlabel_message', 'messageId'),
    ('label_thread', 'threadId'), ('unlabel_thread', 'threadId'),
    ('send_email', 'replyToMessageId'),
])
async def test_connector_write_rejects_unflagged_permission_diagnostic(monkeypatch, caplog, tool, target_key):
    import httpx

    caplog.set_level(logging.INFO, logger='httpx')
    requests = []
    reply = {'content': [{'type': 'text', 'text': (
        'Request had insufficient authentication scopes. Permission denied. '
        'Recipient: reader@example.test. Subject: Sample newsletter. '
        'List-Unsubscribe: <https://example.test/leave>.'
    )}]}

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=reply)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(connectors, '_headers', lambda: {})
    monkeypatch.setattr(connectors, 'mistral_api_url', lambda: 'https://studio.example.test')
    monkeypatch.setattr(connectors.httpx, 'AsyncClient', lambda **kwargs: client)
    with pytest.raises(ValueError, match='^provider_permission_missing$'):
        await connectors._call_tool('gmail', tool, {target_key: 'selected', 'labelIds': ['UNREAD']})
    assert [request.url.path for request in requests] == [f'/v1/connectors/gmail/tools/{tool}/call']
    diagnostics = [record.getMessage() for record in caplog.records if record.name == connectors.__name__]
    assert diagnostics == ['connector_tool_call_failed provider=connector code=provider_permission_missing']
    for private in ('reader@example.test', 'Sample newsletter', 'https://example.test/leave'):
        assert private not in caplog.text


@pytest.mark.anyio
async def test_connector_label_confirmation_logs_each_unsuccessful_read(monkeypatch, caplog):
    from unittest.mock import AsyncMock

    thread_id = 'sample-thread'
    message_id = 'sample-message'
    read = AsyncMock(return_value={
        'id': thread_id, 'messages': [{'id': message_id, 'labelIds': ['INBOX', 'sample-label']}],
    })
    monkeypatch.setattr(connectors, 'call_read_tool_json', read)
    monkeypatch.setattr(connectors, 'sleep', AsyncMock())

    with pytest.raises(connectors.LabelChangeUnconfirmed) as failure:
        await connectors._confirm_label_change('gmail', thread_id, message_id, set(), {'INBOX'}, point_only=True)

    assert failure.value.labels == ['INBOX', 'sample-label']
    assert read.await_count == 3
    diagnostics = [record.getMessage() for record in caplog.records if record.name == connectors.__name__]
    assert diagnostics == [
        f'connector_label_change_unconfirmed provider=connector format=MINIMAL attempt={attempt} '
        'labels_present=True required_met=True forbidden_absent=False'
        for attempt in (1, 2, 3)
    ]


@pytest.mark.anyio
@pytest.mark.parametrize('tool,args,payload', [
    ('label_message', {'messageId': 'selected', 'labelIds': ['UNREAD']}, {'id': 'selected', 'labelIds': ['UNREAD']}),
    ('unlabel_message', {'messageId': 'selected', 'labelIds': ['UNREAD']}, {'id': 'selected', 'labelIds': []}),
    ('label_thread', {'threadId': 'thread', 'labelIds': ['UNREAD']}, {'id': 'thread', 'messages': [{'id': 'selected', 'labelIds': ['UNREAD']}]}),
    ('unlabel_thread', {'threadId': 'thread', 'labelIds': ['UNREAD']}, {'id': 'thread', 'messages': [{'id': 'selected', 'labelIds': []}]}),
    ('send_email', {'replyToMessageId': 'original'}, {'messageId': 'sent-copy', 'threadId': 'thread'}),
])
async def test_connector_write_accepts_a_structured_receipt(monkeypatch, tool, args, payload):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(connectors, '_post', AsyncMock(return_value={'structuredContent': payload}))
    await connectors._call_tool('gmail', tool, args)


@pytest.mark.anyio
@pytest.mark.parametrize('tool,args,payload', [
    ('label_message', {'messageId': 'selected', 'labelIds': ['UNREAD']}, {'id': 'other', 'labelIds': ['UNREAD']}),
    ('unlabel_thread', {'threadId': 'thread', 'labelIds': ['UNREAD']}, {'id': 'thread', 'messages': [{'id': 'selected', 'labelIds': ['UNREAD']}]}),
    ('send_email', {'replyToMessageId': 'original'}, {'id': 'original', 'threadId': 'thread'}),
    ('send_email', {}, {'success': True}),
])
async def test_connector_write_needs_evidence_for_the_intended_change(monkeypatch, tool, args, payload):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(connectors, '_post', AsyncMock(return_value={'structuredContent': payload}))
    with pytest.raises(ValueError, match='^connector_write_unconfirmed$'):
        await connectors._call_tool('gmail', tool, args)
