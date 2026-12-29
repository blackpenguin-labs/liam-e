"""Flag and unflag: index state, undo, refusal and the provider requests."""

import json
from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
from db.accessors import mail_message, mail_sync_state
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from db.models.mail_sync_state import MailSyncState

from api.mail import action_backends, connector_mailbox, connectors, providers, transport
from api.routers.api.v1.mail import messages


@pytest.fixture
def flag_store(fake_store, monkeypatch):
    fake_store.accounts['a'] = MailAccount(id='a', provider='google', auth_type='oauth2', email_address='me@example.test')
    fake_store.messages['one'] = MailMessage(id='one', account_id='a', provider_uid='one', folder='INBOX', is_read=False)
    backend = AsyncMock()
    backend.apply.return_value = {}
    backend.is_flagged.side_effect = lambda message: fake_store.messages[message.id].is_flagged
    monkeypatch.setattr(action_backends, 'backend_for', lambda _: backend)
    monkeypatch.setattr(messages.insight_access, 'get_for_messages', AsyncMock(return_value={}))
    return fake_store, backend


def test_flag_sets_the_index_and_undo_reverses_only_the_flag(client, flag_store):
    store, backend = flag_store
    response = client.post('/api/v1/mail/messages/one/actions', json={'kind': 'flag'})
    assert response.status_code == 200
    assert store.messages['one'].is_flagged
    # A read state that arrives later survives the undo.
    store.messages['one'].is_read = True
    action_id = response.json()['action_id']
    assert client.post('/api/v1/mail/actions/undo', json={'action_ids': [action_id]}).json()['restored'] == [action_id]
    assert not store.messages['one'].is_flagged
    assert store.messages['one'].is_read
    assert [call.args[1] for call in backend.apply.await_args_list] == ['flag', 'unflag']


def test_unflag_and_undo(client, flag_store):
    store, _ = flag_store
    store.messages['one'].is_flagged = True
    action_id = client.post('/api/v1/mail/messages/one/actions', json={'kind': 'unflag'}).json()['action_id']
    assert not store.messages['one'].is_flagged
    client.post('/api/v1/mail/actions/undo', json={'action_ids': [action_id]})
    assert store.messages['one'].is_flagged


@pytest.mark.parametrize('kind', ['flag', 'unflag'])
def test_undo_restores_the_live_mark_not_the_indexed_one(client, flag_store, kind):
    store, backend = flag_store
    live = kind == 'flag'
    # Changed at the provider after the last sync: the index still holds the opposite.
    store.messages['one'].is_flagged = not live
    backend.is_flagged.side_effect = None
    backend.is_flagged.return_value = live
    action_id = client.post('/api/v1/mail/messages/one/actions', json={'kind': kind}).json()['action_id']
    assert client.post('/api/v1/mail/actions/undo', json={'action_ids': [action_id]}).json()['restored'] == [action_id]
    assert store.messages['one'].is_flagged is live
    assert [call.args[1] for call in backend.apply.await_args_list] == [kind, kind]


def test_unreadable_live_mark_changes_nothing(client, flag_store):
    store, backend = flag_store
    backend.is_flagged.side_effect = RuntimeError('private provider diagnostic')
    assert client.post('/api/v1/mail/messages/one/actions', json={'kind': 'flag'}).status_code == 502
    assert not store.messages['one'].is_flagged and not store.actions
    backend.apply.assert_not_awaited()


def test_refused_flag_keeps_the_state_and_reports_it(client, flag_store):
    store, backend = flag_store
    backend.apply.side_effect = RuntimeError('private provider diagnostic')
    response = client.post('/api/v1/mail/messages/one/actions', json={'kind': 'flag'})
    assert response.status_code == 502
    assert not store.messages['one'].is_flagged
    assert not store.actions
    assert 'private provider diagnostic' not in response.text


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(action_backends, '_headers', AsyncMock(return_value={}))


@pytest.mark.parametrize('flagged', [True, False])
async def test_gmail_and_graph_read_the_live_mark(token, flagged):
    message = MailMessage(id='one', account_id='a', provider_uid='uid', folder='INBOX', is_flagged=not flagged)
    google = MailAccount(id='a', provider='google', auth_type='oauth2', email_address='me@example.test')
    microsoft = MailAccount(id='a', provider='microsoft', auth_type='oauth2', email_address='me@example.test')
    with respx.mock as router:
        router.get(f'{providers.GMAIL_API}/messages/uid').mock(
            return_value=httpx.Response(200, json={'labelIds': ['STARRED'] if flagged else ['INBOX']}))
        router.get(f'{providers.GRAPH_API}/me/messages/uid').mock(
            return_value=httpx.Response(200, json={'flag': {'flagStatus': 'flagged' if flagged else 'notFlagged'}}))
        assert await action_backends.LabelBackend(google).is_flagged(message) is flagged
        assert await action_backends.GraphBackend(microsoft).is_flagged(message) is flagged


@pytest.mark.parametrize('flags, flagged', [(b'\\Flagged', True), (b'\\Seen', False)])
async def test_imap_reads_the_live_mark_without_writing(monkeypatch, flags, flagged):
    connection = MagicMock()
    connection.login.return_value = connection.select.return_value = ('OK', [])
    connection.response.return_value = ('UIDVALIDITY', [b'9'])
    connection.uid.return_value = ('OK', [b'1 (UID 7 FLAGS (' + flags + b'))'])
    monkeypatch.setattr(transport, 'open_imap', lambda host, port: connection)
    monkeypatch.setattr(action_backends.ImapBackend, '_credentials',
                        AsyncMock(return_value=('imap.example.test', 993, 'test-only')))
    monkeypatch.setattr(action_backends.message_access, 'legacy_imap_uidvalidity', AsyncMock(return_value='9'))
    account = MailAccount(id='a', provider='imap', auth_type='imap_password', email_address='me@example.test')
    message = MailMessage(id='one', account_id='a', provider_uid='7', folder='INBOX')

    assert await action_backends.ImapBackend(account).is_flagged(message) is flagged

    connection.uid.assert_called_once_with('FETCH', '7', '(FLAGS)')


@pytest.mark.parametrize('kind, status', [('flag', 'flagged'), ('unflag', 'notFlagged')])
async def test_graph_patches_the_flag_status(token, kind, status):
    account = MailAccount(id='a', provider='microsoft', auth_type='oauth2', email_address='me@example.test')
    message = MailMessage(id='one', account_id='a', provider_uid='uid', folder='INBOX')
    with respx.mock as router:
        route = router.patch(f'{providers.GRAPH_API}/me/messages/uid').mock(return_value=httpx.Response(200, json={}))
        assert await action_backends.GraphBackend(account).apply(message, kind) == {}
    assert json.loads(route.calls.last.request.content) == {'flag': {'flagStatus': status}}


@pytest.mark.parametrize('kind, status', [('flag', 'flagged'), ('unflag', 'notFlagged')])
def test_graph_undo_restores_a_completed_follow_up(client, fake_store, token, monkeypatch, kind, status):
    fake_store.accounts['a'] = MailAccount(id='a', provider='microsoft', auth_type='oauth2', email_address='me@example.test')
    fake_store.messages['one'] = MailMessage(id='one', account_id='a', provider_uid='uid', folder='INBOX')
    monkeypatch.setattr(messages.insight_access, 'get_for_messages', AsyncMock(return_value={}))
    url = f'{providers.GRAPH_API}/me/messages/uid'
    with respx.mock as router:
        router.get(url).mock(return_value=httpx.Response(200, json={'flag': {'flagStatus': 'complete'}}))
        patch = router.patch(url).mock(return_value=httpx.Response(200, json={}))
        action_id = client.post('/api/v1/mail/messages/one/actions', json={'kind': kind}).json()['action_id']
        result = client.post('/api/v1/mail/actions/undo', json={'action_ids': [action_id]}).json()

    assert result['restored'] == [action_id]
    assert [json.loads(call.request.content) for call in patch.calls] == [
        {'flag': {'flagStatus': status}}, {'flag': {'flagStatus': 'complete'}}]
    assert not fake_store.messages['one'].is_flagged


@pytest.mark.parametrize('kind, body', [
    ('flag', {'addLabelIds': ['STARRED'], 'removeLabelIds': []}),
    ('unflag', {'addLabelIds': [], 'removeLabelIds': ['STARRED']}),
])
async def test_gmail_changes_only_the_starred_label(token, kind, body):
    account = MailAccount(id='a', provider='google', auth_type='oauth2', email_address='me@example.test')
    message = MailMessage(id='one', account_id='a', provider_uid='uid', folder='INBOX', labels_json='["INBOX"]')
    with respx.mock as router:
        route = router.post(f'{providers.GMAIL_API}/messages/uid/modify').mock(return_value=httpx.Response(200, json={}))
        await action_backends.LabelBackend(account).apply(message, kind)
    assert json.loads(route.calls.last.request.content) == body


@pytest.mark.parametrize('flagged, operation', [(True, '+FLAGS'), (False, '-FLAGS')])
@pytest.mark.parametrize('status', ['OK', 'NO'])
def test_imap_stores_the_flagged_flag_and_reports_a_refusal(monkeypatch, flagged, operation, status):
    connection = MagicMock()
    connection.capabilities = ()
    connection.login.return_value = connection.select.return_value = ('OK', [])
    connection.response.return_value = ('UIDVALIDITY', [b'9'])
    fetched = b'1 (UID 7 FLAGS (\\Flagged))' if flagged else b'1 (UID 7 FLAGS (\\Seen))'
    connection.uid.side_effect = lambda command, *args: (status, [fetched] if command == 'FETCH' else [])
    monkeypatch.setattr(transport, 'open_imap', lambda host, port: connection)
    account = MailAccount(id='a', provider='imap', auth_type='imap_password', email_address='me@example.test')
    message = MailMessage(id='one', account_id='a', provider_uid='7', folder='INBOX')

    def change():
        return action_backends.ImapBackend(account)._change(
            'imap.example.test', 993, 'test-only', message, 'INBOX', None, '9', flagged)

    if status == 'OK':
        assert change() == {'provider_uid': '7'}
    else:
        with pytest.raises(RuntimeError):
            change()
    assert connection.uid.call_args_list[0].args == ('STORE', '7', operation, '(\\Flagged)')


@pytest.mark.parametrize('fetched', [[None], [b'1 (UID 7 FLAGS (\\Seen))'], [b'1 (UID 70 FLAGS (\\Flagged))']])
def test_imap_ok_for_a_vanished_uid_is_not_a_flag_change(monkeypatch, fetched):
    connection = MagicMock()
    connection.capabilities = ()
    connection.login.return_value = connection.select.return_value = ('OK', [])
    connection.uid.side_effect = lambda command, *args: ('OK', fetched if command == 'FETCH' else [None])
    connection.response.return_value = ('UIDVALIDITY', [b'9'])
    monkeypatch.setattr(transport, 'open_imap', lambda host, port: connection)
    account = MailAccount(id='a', provider='imap', auth_type='imap_password', email_address='me@example.test')
    message = MailMessage(id='one', account_id='a', provider_uid='7', folder='INBOX')

    with pytest.raises(RuntimeError, match='unconfirmed'):
        action_backends.ImapBackend(account)._change('imap.example.test', 993, 'test-only', message, 'INBOX', None, '9', True)


@pytest.mark.parametrize('kind', ['flag', 'unflag'])
@pytest.mark.parametrize('generation', ['8', None], ids=['mailbox-reset', 'unknown-generation'])
async def test_imap_flags_no_legacy_row_outside_its_mailbox_generation(monkeypatch, kind, generation):
    connection = MagicMock()
    connection.capabilities = ()
    connection.login.return_value = connection.select.return_value = ('OK', [])
    connection.response.return_value = ('UIDVALIDITY', [b'9'])
    monkeypatch.setattr(transport, 'open_imap', lambda host, port: connection)
    monkeypatch.setattr(action_backends.ImapBackend, '_credentials',
                        AsyncMock(return_value=('imap.example.test', 993, 'test-only')))
    lookup = AsyncMock(return_value=generation)
    monkeypatch.setattr(action_backends.message_access, 'legacy_imap_uidvalidity', lookup)
    account = MailAccount(id='a', provider='imap', auth_type='imap_password', email_address='me@example.test')
    message = MailMessage(id='one', account_id='a', provider_uid='7', folder='INBOX')

    with pytest.raises(RuntimeError, match='UIDVALIDITY'):
        await action_backends.ImapBackend(account).apply(message, kind)

    lookup.assert_awaited_once_with(message)
    connection.uid.assert_not_called()


def test_failed_flag_keeps_a_move_that_finished_meanwhile(client, flag_store):
    store, backend = flag_store

    async def move_then_fail(message, kind):
        store.messages['one'].folder, store.messages['one'].provider_uid = 'PROVIDER:projects', 'moved'
        raise RuntimeError('old provider id')

    backend.apply.side_effect = move_then_fail
    assert client.post('/api/v1/mail/messages/one/actions', json={'kind': 'flag'}).status_code == 502
    row = store.messages['one']
    assert (row.folder, row.provider_uid, row.is_flagged) == ('PROVIDER:projects', 'moved', False)


def test_flag_and_undo_overwrite_what_a_concurrent_poll_committed(client, flag_store):
    store, backend = flag_store

    async def poll_then_confirm(message, kind):
        # An ordinary poll read the old flag and commits it while the provider change is in flight.
        store.messages['one'].is_flagged = kind != 'flag'
        return {}

    backend.apply.side_effect = poll_then_confirm
    action_id = client.post('/api/v1/mail/messages/one/actions', json={'kind': 'flag'}).json()['action_id']
    assert store.messages['one'].is_flagged
    client.post('/api/v1/mail/actions/undo', json={'action_ids': [action_id]})
    assert not store.messages['one'].is_flagged


async def test_publishing_a_flag_fences_the_sync_in_the_same_transaction(monkeypatch):
    session, calls = object(), []

    async def fence(*args):
        calls.append(('fence', *args))

    async def write(message_id, **kwargs):
        calls.append(('write', message_id, kwargs))

    maker = MagicMock()
    maker.return_value.begin.return_value.__aenter__ = AsyncMock(return_value=session)
    maker.return_value.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(mail_message, 'get_session_maker', maker)
    monkeypatch.setattr(mail_sync_state, 'fence_folder_change', fence)
    monkeypatch.setattr(mail_message, 'set_state', write)

    await mail_message.publish_flag(MailMessage(id='one', account_id='a', provider_uid='uid'), {'is_flagged': True})

    assert calls == [('fence', session, 'a'), ('write', 'one', {'session': session, 'is_flagged': True})]


@pytest.mark.parametrize('line, flagged', [
    (b'1 (uid 7 flags (\\flagged))', True),
    (b'1 (Uid 7 Flags (\\Seen \\FLAGGED))', True),
    (b'1 (uid 7 flags (\\seen))', False),
])
def test_imap_reads_flags_in_any_case(line, flagged):
    connection = MagicMock()
    connection.uid.return_value = ('OK', [line])

    assert action_backends._flagged(connection, '7') is flagged
    if flagged:
        with pytest.raises(RuntimeError, match='unconfirmed'):
            action_backends._confirm_flagged(connection, '7', False)


def studio_gmail(fake_store):
    """A verified Studio Gmail account and its sync state."""
    account = MailAccount(id='a', provider='gmail', auth_type='mistral_connector', email_address='me@example.test')
    state = MailSyncState(account_id='a', connector_verified=True,
                          connector_cursor=connector_mailbox.encode(('named', 'thread', 'proof'), ''))
    fake_store.accounts['a'] = account
    fake_store.states['a'] = state
    return account, state


@pytest.mark.parametrize('answer', [
    {'isError': True, 'content': [{'type': 'text', 'text': 'Unsupported label: STARRED'}]},
    {'content': [{'type': 'text', 'text': 'Label STARRED is not supported.'}]},
])
def test_connector_refusing_starred_stops_offering_flags(client, fake_store, monkeypatch, answer):
    _, state = studio_gmail(fake_store)
    fake_store.messages['one'] = MailMessage(id='one', account_id='a', provider_uid='uid', thread_id='thread',
                                             folder='INBOX', labels_json='["INBOX"]')
    post = AsyncMock(return_value=answer)
    monkeypatch.setattr(connectors, '_post', post)
    monkeypatch.setattr(connectors, 'thread_labels', AsyncMock(return_value={'uid': ['INBOX']}))
    monkeypatch.setattr(connector_mailbox, 'bound_mailbox', lambda *args, **kwargs: nullcontext())

    async def refuse_flags(account_id, binding):
        assert binding == state.write_evidence()[0]
        state.connector_write_evidence = f"{':'.join(state.write_evidence())}:noflag"

    monkeypatch.setattr(mail_sync_state, 'record_flag_refusal', refuse_flags)
    assert client.get('/api/v1/mail/accounts').json()[0]['action_capabilities']['flag']

    response = client.post('/api/v1/mail/messages/one/actions', json={'kind': 'flag'})

    assert response.status_code == 409
    assert response.json()['detail']['code'] == 'provider_action_unsupported'
    assert not fake_store.messages['one'].is_flagged and not fake_store.actions
    capabilities = client.get('/api/v1/mail/accounts').json()[0]['action_capabilities']
    assert not capabilities['flag'] and not capabilities['unflag'] and capabilities['mark_read']
    assert client.post('/api/v1/mail/messages/one/actions', json={'kind': 'unflag'}).status_code == 409
    post.assert_awaited_once()


def test_undo_keeps_a_star_that_gmail_had_before_the_flag(client, fake_store, monkeypatch):
    studio_gmail(fake_store)
    # Starred in Gmail after the last sync: the index does not know yet.
    fake_store.messages['one'] = MailMessage(id='one', account_id='a', provider_uid='uid', thread_id='thread',
                                             folder='INBOX', labels_json='["INBOX"]')
    live = ['INBOX', 'STARRED']
    change = AsyncMock(return_value=(live, live))
    monkeypatch.setattr(connectors, 'change_gmail_labels', change)
    monkeypatch.setattr(messages.insight_access, 'get_for_messages', AsyncMock(return_value={}))

    action_id = client.post('/api/v1/mail/messages/one/actions', json={'kind': 'flag'}).json()['action_id']
    assert client.post('/api/v1/mail/actions/undo', json={'action_ids': [action_id]}).json()['restored'] == [action_id]

    assert fake_store.messages['one'].is_flagged
    assert [call.kwargs['action'] for call in change.await_args_list] == ['flag', 'flag']
