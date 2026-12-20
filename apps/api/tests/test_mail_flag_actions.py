"""Flag and unflag: index state, undo, refusal and the provider requests."""

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import action_backends, providers, transport
from api.routers.api.v1.mail import messages


@pytest.fixture
def flag_store(fake_store, monkeypatch):
    fake_store.accounts['a'] = MailAccount(id='a', provider='google', auth_type='oauth2', email_address='me@example.test')
    fake_store.messages['one'] = MailMessage(id='one', account_id='a', provider_uid='one', folder='INBOX', is_read=False)
    backend = AsyncMock()
    backend.apply.return_value = {}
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


@pytest.mark.parametrize('kind, status', [('flag', 'flagged'), ('unflag', 'notFlagged')])
async def test_graph_patches_the_flag_status(token, kind, status):
    account = MailAccount(id='a', provider='microsoft', auth_type='oauth2', email_address='me@example.test')
    message = MailMessage(id='one', account_id='a', provider_uid='uid', folder='INBOX')
    with respx.mock as router:
        route = router.patch(f'{providers.GRAPH_API}/me/messages/uid').mock(return_value=httpx.Response(200, json={}))
        assert await action_backends.GraphBackend(account).apply(message, kind) == {}
    assert json.loads(route.calls.last.request.content) == {'flag': {'flagStatus': status}}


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
    connection.uid.return_value = (status, [])
    monkeypatch.setattr(transport, 'open_imap', lambda host, port: connection)
    account = MailAccount(id='a', provider='imap', auth_type='imap_password', email_address='me@example.test')
    message = MailMessage(id='one', account_id='a', provider_uid='7', folder='INBOX')

    def change():
        return action_backends.ImapBackend(account)._change(
            'imap.example.test', 993, 'test-only', message, 'INBOX', None, None, flagged)

    if status == 'OK':
        assert change() == {'provider_uid': '7'}
    else:
        with pytest.raises(RuntimeError):
            change()
    connection.uid.assert_called_once_with('STORE', '7', operation, '(\\Flagged)')
