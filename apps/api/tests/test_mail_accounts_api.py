import pytest
import asyncio

import httpx
from db.models.mail_account import MailAccount
from db.models.mail_action import MailAction
from db.models.mail_message import MAX_FOLDER_KEY_BYTES, MailMessage
from unittest.mock import AsyncMock, Mock

from api.mail import action_backends, connectors, crypto, providers, transport
from api.mail.provider_folders import ProviderFolder
from utils.mistral import MistralNotConfiguredError

BASE = '/api/v1/mail/accounts'


def account(store):
    row = MailAccount(provider='google', auth_type='oauth2', email_address='a@example.test')
    store.accounts[row.id] = row
    return row


def oauth(monkeypatch, email='a@example.test'):
    """Configure both OAuth clients and a fresh key; stub the provider calls; return the exchange."""
    monkeypatch.setattr(crypto.mail_env, 'mail_token_encryption_key', crypto.new_key())
    for provider in providers.OAUTH_PROVIDERS:
        monkeypatch.setattr(providers.mail_env, f'mail_oauth_{provider}_client_id', 'test-only')
        monkeypatch.setattr(providers.mail_env, f'mail_oauth_{provider}_client_secret', 'test-only')
    exchange = AsyncMock(return_value={'access_token': 'test-only'})
    monkeypatch.setattr(providers, 'exchange_code', exchange)
    monkeypatch.setattr(providers, 'fetch_account_email', AsyncMock(return_value=email))
    return exchange


def authorize(client, provider='google', **params):
    r = client.get(f'{BASE}/oauth/{provider}/authorize', params=params)
    assert r.status_code == 200
    return r.json()['state']


def test_callback_redirects_to_accounts_with_connected_id(client, fake_store, monkeypatch):
    oauth(monkeypatch)
    r = client.get(BASE + '/oauth/google/callback', params={'code': 'test-only', 'state': authorize(client)}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers['location'] == '/accounts?connected=' + next(iter(fake_store.accounts))
    assert len(fake_store.jobs) == 1


def test_callback_error_redirects_with_code_and_no_provider_text(client, fake_store, monkeypatch):
    oauth(monkeypatch)
    async def fail(*args, **kwargs):
        raise ValueError('private@example.test')
    monkeypatch.setattr(providers, 'exchange_code', fail)
    r = client.get(BASE + '/oauth/google/callback', params={'code': 'test-only', 'state': authorize(client)}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers['location'] == '/accounts?error=oauth_exchange_failed'
    assert 'private' not in r.headers['location']
    state = authorize(client)
    r = client.get(BASE + '/oauth/google/callback', params={'error': 'private@example.test', 'state': state}, follow_redirects=False)
    assert r.headers['location'] == '/accounts?error=oauth_denied'
    assert not fake_store.oauth_intents
    r = client.get(BASE + '/oauth/google/callback?error=private@example.test', follow_redirects=False)
    assert r.headers['location'] == '/accounts?error=oauth_denied'


def test_reconnect_with_other_mailbox_is_refused(client, fake_store, monkeypatch):
    row = account(fake_store)
    oauth(monkeypatch, 'other@example.test')
    state = authorize(client, account_id=row.id)
    r = client.get(BASE + '/oauth/google/callback', params={'code': 'test-only', 'state': state}, follow_redirects=False)
    assert r.headers['location'] == '/accounts?error=oauth_account_mismatch'
    assert not fake_store.credentials


@pytest.mark.parametrize('failure', [crypto.TokenEncryptionNotConfiguredError('test-only'), ValueError('test-only')], ids=['missing', 'malformed'])
@pytest.mark.parametrize('reconnect', [False, True], ids=['new', 'reconnect'])
def test_callback_without_usable_key_stores_nothing(client, fake_store, monkeypatch, failure, reconnect):
    row = account(fake_store) if reconnect else None
    before = dict(fake_store.accounts)
    oauth(monkeypatch)
    state = authorize(client, **({'account_id': row.id} if row else {}))

    def refuse_tokens(payload):
        raise failure
    monkeypatch.setattr(crypto, 'encrypt_payload', refuse_tokens)
    r = client.get(BASE + '/oauth/google/callback', params={'code': 'test-only', 'state': state}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers['location'] == '/accounts?error=encryption_not_configured'
    assert fake_store.accounts == before
    assert not fake_store.credentials
    assert not fake_store.jobs


@pytest.mark.parametrize('key', [None, 'not-a-fernet-key'], ids=['missing', 'malformed'])
def test_authorize_without_usable_key_starts_nothing(client, fake_store, monkeypatch, key):
    oauth(monkeypatch)
    monkeypatch.setattr(crypto.mail_env, 'mail_token_encryption_key', key)
    r = client.get(BASE + '/oauth/google/authorize')
    assert r.status_code == 503
    assert r.json()['detail']['code'] == 'encryption_not_configured'
    assert not fake_store.oauth_intents


def test_patch_display_name(client, fake_store):
    row = account(fake_store)
    r = client.patch(f'{BASE}/{row.id}', json={'display_name': '  Arbeit  '})
    assert r.status_code == 200 and r.json()['display_name'] == 'Arbeit'
    assert client.patch(f'{BASE}/{row.id}', json={'display_name': '  '}).status_code == 422


def test_delete_removes_local_data_only(client, fake_store, monkeypatch):
    row = account(fake_store)
    async def forbidden(*args, **kwargs):
        raise AssertionError('external call')
    monkeypatch.setattr(connectors, 'list_connectors', forbidden)
    monkeypatch.setattr(providers, 'fetch_account_email', forbidden)
    monkeypatch.setattr(transport, 'check_mail_host', forbidden)
    assert client.delete(f'{BASE}/{row.id}').status_code == 204
    assert row.id not in fake_store.accounts
    assert client.delete(f'{BASE}/{row.id}').status_code == 404


def test_options_hide_google_oauth_when_gmail_connector_exists(client, fake_store, monkeypatch):
    async def listing():
        return [{'name': 'gmail', 'id': 'example'}]
    monkeypatch.setattr(connectors, 'list_connectors', listing)
    monkeypatch.setattr(providers, 'oauth_configured', lambda provider: True)
    r = client.get(BASE + '/options')
    assert r.status_code == 200
    assert r.json()['gmail_connector'] is True and r.json()['google_oauth'] is False


def test_authorize_reconnect_binds_account_id_and_validates(client, fake_store, monkeypatch):
    row = account(fake_store)
    oauth(monkeypatch)
    authorize(client, account_id=row.id)
    assert [intent.account_id for intent in fake_store.oauth_intents.values()] == [row.id]
    assert client.get(BASE + '/oauth/google/authorize', params={'account_id': 'missing'}).status_code == 404
    assert client.get(BASE + '/oauth/microsoft/authorize', params={'account_id': row.id}).status_code == 422
    assert len(fake_store.oauth_intents) == 1


def test_callback_invalid_state_and_missing_code(client, fake_store, monkeypatch):
    exchange = oauth(monkeypatch)
    r = client.get(BASE + '/oauth/google/callback', follow_redirects=False)
    assert r.headers['location'] == '/accounts?error=oauth_state_invalid'
    r = client.get(BASE + '/oauth/google/callback', params={'code': 'test-only', 'state': 'test-only-unknown'}, follow_redirects=False)
    assert r.headers['location'] == '/accounts?error=oauth_state_invalid'
    r = client.get(BASE + '/oauth/google/callback', params={'state': authorize(client)}, follow_redirects=False)
    assert r.headers['location'] == '/accounts?error=oauth_exchange_failed'
    exchange.assert_not_called()


def test_account_rows_include_summary_and_counts(client, fake_store):
    row = account(fake_store)
    fake_store.unread[row.id] = 3
    result = client.get(BASE).json()[0]
    assert result['connection'] == 'oauth'
    assert result['unread'] == 3 and result['message_count'] == 0
    assert result['state'] == 'never' and result['color_index'] == 0


@pytest.mark.parametrize('method,path', [('get', ''), ('get', '/gmail/tools'), ('post', '/gmail/connect')])
def test_connector_routes_explain_missing_app_credential(client, fake_store, monkeypatch, method, path):
    def missing():
        raise MistralNotConfiguredError('private data')
    monkeypatch.setattr(connectors, 'mistral_app_token', missing)
    r = getattr(client, method)('/api/v1/mail/connectors' + path)
    assert r.status_code == 503
    assert r.json()['detail']['code'] == 'mistral_not_configured'
    assert 'private data' not in r.text
    assert not fake_store.accounts


def provider_account(store, **kwargs):
    row = MailAccount(provider='microsoft', auth_type='oauth2', email_address='w@example.test', **kwargs)
    store.accounts[row.id] = row
    return row


def test_provider_folders_unknown_account(client, fake_store):
    r = client.get(f'{BASE}/missing/provider-folders')
    assert r.status_code == 404
    assert r.json()['detail']['code'] == 'account_not_found'


def test_provider_folders_list_named_folders_only(client, fake_store, monkeypatch):
    row = provider_account(fake_store)
    backend = Mock()
    backend.list_folders = AsyncMock(return_value=[
        ProviderFolder(id='inbox-id', name='Inbox', special='INBOX'),
        ProviderFolder(id='child', name='Invoices/April'),
        ProviderFolder(id='archive-id', name='Archive', special='ARCHIVE'),
    ])
    monkeypatch.setattr(action_backends, 'folder_backend', Mock(return_value=backend))
    r = client.get(f'{BASE}/{row.id}/provider-folders')
    assert r.status_code == 200
    assert r.json() == [{'key': 'PROVIDER:child', 'name': 'Invoices/April'}]


def test_outlook_browse_folders_omit_localized_sent_and_drafts(client, fake_store, monkeypatch):
    row = provider_account(fake_store)
    fake_store.messages["legacy"] = MailMessage(
        id="legacy", account_id=row.id, provider_uid="1", folder="PROVIDER:sent-id",
    )

    def handle(request):
        path = request.url.path
        if path.endswith("/mailFolders"):
            return httpx.Response(200, json={"value": [
                {"id": "sent-id", "displayName": "Envoyés", "childFolderCount": 1},
                {"id": "draft-id", "displayName": "Brouillons"},
                {"id": "custom-id", "displayName": "Sent Items"},
            ]})
        if path.endswith("/sent-id/childFolders"):
            return httpx.Response(200, json={"value": [{"id": "child-id", "displayName": "Projects"}]})
        alias = path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"id": {"sentitems": "sent-id", "drafts": "draft-id"}.get(alias, alias)})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient",
                        lambda **options: real_client(transport=httpx.MockTransport(handle), **options))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    url = f"{BASE}/{row.id}/provider-folders"

    response = client.get(url)
    assert response.status_code == 200
    assert response.json() == [
        {"key": "PROVIDER:custom-id", "name": "Sent Items"},
        {"key": "PROVIDER:child-id", "name": "Envoyés/Projects"},
    ]
    assert {item["key"] for item in client.get(url, params={"for_move": "true"}).json()} == {
        "PROVIDER:sent-id", "PROVIDER:draft-id", "PROVIDER:custom-id", "PROVIDER:child-id",
    }


def test_imap_browse_folders_omit_localized_sent_and_drafts(client, fake_store, monkeypatch):
    row = MailAccount(provider="imap", auth_type="imap_password", email_address="w@example.test")
    fake_store.accounts[row.id] = row
    fake_store.messages["custom"] = MailMessage(
        id="custom", account_id=row.id, provider_uid="1", folder="PROVIDER:Sent",
    )
    plain = [b'() "/" "Enviados"', b'() "/" "Borradores"', b'() "/" "Sent"']
    roles = [rb'(\Sent) "/" "Enviados"', rb'(\Drafts) "/" "Borradores"', plain[-1]]
    connection = Mock()
    connection.capability.return_value = ("OK", [b"IMAP4rev1 SPECIAL-USE"])
    connection._simple_command.return_value = ("OK", [])
    connection._untagged_response.return_value = ("OK", roles)
    connection.list.return_value = ("OK", plain)

    async def connected(self, callback, **_):
        return callback(connection)

    monkeypatch.setattr(action_backends.ImapBackend, "_with_action_connection", connected)
    url = f"{BASE}/{row.id}/provider-folders"
    response = client.get(url)
    assert response.status_code == 200
    assert response.json() == [{"key": "PROVIDER:Sent", "name": "Sent"}]
    connection._simple_command.assert_called_once_with("LIST", '""', '"*"', "RETURN", "(SPECIAL-USE)")
    assert {item["key"] for item in client.get(url, params={"for_move": "true"}).json()} == {
        "PROVIDER:Enviados", "PROVIDER:Borradores", "PROVIDER:Sent",
    }


@pytest.mark.parametrize(("role_lookup", "plain_available"), [
    ("capability-fails", False),
    ("capability-disconnects", False),
    ("special-use-fails", False),
    ("special-use-fails", True),
    ("flagless", True),
])
def test_imap_browse_falls_back_to_known_sent_and_drafts_names(
    client, fake_store, monkeypatch, role_lookup, plain_available,
):
    row = MailAccount(provider="imap", auth_type="imap_password", email_address="w@example.test")
    fake_store.accounts[row.id] = row
    folders = ["Envoy&AOk-s", "Borradores", "INBOX.Entw&APw-rfe", "Projects/Enviados"]
    for index, name in enumerate(folders, start=1):
        uid = str(index)
        fake_store.messages[uid] = MailMessage(
            id=uid, account_id=row.id, provider_uid=uid, folder="PROVIDER:" + name,
        )

    connection = Mock()
    connection.capability.return_value = ("NO", []) if role_lookup == "capability-fails" else (
        "OK", [b"IMAP4rev1 SPECIAL-USE"] if role_lookup == "special-use-fails" else [b"IMAP4rev1"],
    )
    if role_lookup == "capability-disconnects":
        connection.capability.side_effect = OSError()
    connection._simple_command.return_value = ("BAD", [])
    connection._untagged_response.return_value = ("BAD", [])
    live_folders = ["Borradores", "Projects/Enviados", "Posta inviata", "Bozze", "Projects/2026"]
    plain_list = ("OK", [f'() "/" "{name}"'.encode("ascii") for name in live_folders])
    connection.list.return_value = plain_list if plain_available else ("NO", [])

    async def connected(self, callback, **_):
        return callback(connection)

    monkeypatch.setattr(action_backends.ImapBackend, "_with_action_connection", connected)
    url = f"{BASE}/{row.id}/provider-folders"
    expected = [{"key": "PROVIDER:Projects/Enviados", "name": "Projects/Enviados"}]
    if plain_available:
        expected.append({"key": "PROVIDER:Projects/2026", "name": "Projects/2026"})
    for _ in range(2):
        response = client.get(url)
        assert response.status_code == 200
        assert response.json() == expected
    if role_lookup == "capability-disconnects":
        connection.list.assert_not_called()

    connection.list.return_value = plain_list
    move_choices = client.get(url, params={"for_move": "true"})
    assert move_choices.status_code == 200
    assert {item["key"] for item in move_choices.json()} == {
        "PROVIDER:" + name for name in set(folders + live_folders)
    }


def test_provider_folders_list_only_keys_the_index_can_store(client, fake_store, monkeypatch):
    # One shared byte limit (MAX_FOLDER_KEY_BYTES), safely below the Postgres B-tree row limit
    # for the indexes on mail_message.folder: discovery offers a key just below it and hides a
    # longer one, which no move can store anyway.
    row = provider_account(fake_store)
    backend = Mock()
    below = "x" * (MAX_FOLDER_KEY_BYTES - len("PROVIDER:"))
    above = "y" * MAX_FOLDER_KEY_BYTES
    assert len(("PROVIDER:" + below).encode()) == MAX_FOLDER_KEY_BYTES
    assert len(("PROVIDER:" + above).encode()) > MAX_FOLDER_KEY_BYTES
    backend.list_folders = AsyncMock(return_value=[
        ProviderFolder(id='child', name='Invoices/April'),
        ProviderFolder(id=below, name='Long but storable mailbox'),
        ProviderFolder(id=above, name='Too long to index'),
    ])
    monkeypatch.setattr(action_backends, 'folder_backend', Mock(return_value=backend))
    r = client.get(f'{BASE}/{row.id}/provider-folders')
    assert r.status_code == 200
    keys = {entry['key'] for entry in r.json()}
    assert keys == {'PROVIDER:child', 'PROVIDER:' + below}


def test_provider_folders_keep_a_stored_folder_whose_key_exceeds_the_limit(client, fake_store, monkeypatch):
    # A folder that already holds indexed mail stays selectable in the browser even when its key
    # is above the shared byte limit: the browser-only list merges the stored keys with the live
    # ones. Live discovery keeps hiding the over-long key, and new moves to it stay refused
    # (test_provider_move.py). Synthetic 2,049-byte key, one byte over MAX_FOLDER_KEY_BYTES.
    row = provider_account(fake_store)
    suffix = "z" * (MAX_FOLDER_KEY_BYTES + 1 - len("PROVIDER:"))
    key = "PROVIDER:" + suffix
    assert len(key.encode()) == MAX_FOLDER_KEY_BYTES + 1 == 2049
    fake_store.messages["m1"] = MailMessage(id="m1", account_id=row.id, provider_uid="1", folder=key)
    fake_store.messages["m2"] = MailMessage(id="m2", account_id=row.id, provider_uid="2", folder="ARCHIVE")
    # Another account's stored folder must not leak into this account's list (keys are per account).
    other = provider_account(fake_store)
    fake_store.messages["m3"] = MailMessage(id="m3", account_id=other.id, provider_uid="1", folder="PROVIDER:other-folder")
    backend = Mock()
    backend.list_folders = AsyncMock(return_value=[
        ProviderFolder(id="child", name="Invoices/April"),
        ProviderFolder(id=suffix, name="Too long to index"),
    ])
    monkeypatch.setattr(action_backends, "folder_backend", Mock(return_value=backend))
    r = client.get(f'{BASE}/{row.id}/provider-folders')
    assert r.status_code == 200
    entries = {entry["key"]: entry["name"] for entry in r.json()}
    # The over-limit key the provider still lists is hidden by discovery, but because it holds
    # indexed mail it is offered anyway with its discovered name.
    assert entries == {"PROVIDER:child": "Invoices/April", key: "Too long to index"}


def test_provider_folders_without_folder_support_show_none(client, fake_store):
    # Own-OAuth Google moves through labels and has no named folders to list.
    row = account(fake_store)
    r = client.get(f'{BASE}/{row.id}/provider-folders')
    assert r.status_code == 409
    assert r.json()['detail']['code'] == 'provider_action_unsupported'


def test_provider_folders_inactive_account_shows_none(client, fake_store):
    row = provider_account(fake_store, is_active=False)
    r = client.get(f'{BASE}/{row.id}/provider-folders')
    assert r.status_code == 409
    assert r.json()['detail']['code'] == 'provider_action_unsupported'


def test_provider_folders_provider_failure_still_lists_stored_folders(client, fake_store, monkeypatch):
    # Live discovery fails with a provider error: the answer still contains the folders that
    # hold indexed mail, so that mail stays reachable from the picker.
    row = provider_account(fake_store)
    fake_store.messages["m1"] = MailMessage(id="m1", account_id=row.id, provider_uid="1", folder="PROVIDER:kept")
    fake_store.messages["m2"] = MailMessage(id="m2", account_id=row.id, provider_uid="2", folder="INBOX")
    backend = Mock()
    backend.list_folders = AsyncMock(side_effect=RuntimeError('private host name'))
    monkeypatch.setattr(action_backends, 'folder_backend', Mock(return_value=backend))
    r = client.get(f'{BASE}/{row.id}/provider-folders')
    assert r.status_code == 200
    assert r.json() == [{'key': 'PROVIDER:kept', 'name': ''}]
    assert 'private host name' not in r.text


@pytest.mark.parametrize('timeout', [asyncio.TimeoutError(), httpx.ReadTimeout('test-only')], ids=['asyncio-timeout', 'httpx-timeout'])
def test_provider_folders_discovery_timeout_still_lists_stored_folders(client, fake_store, monkeypatch, timeout):
    # Timeout variant of the failure fallback: same answer, only the stored folders.
    row = provider_account(fake_store)
    fake_store.messages["m1"] = MailMessage(id="m1", account_id=row.id, provider_uid="1", folder="PROVIDER:kept")
    backend = Mock()
    backend.list_folders = AsyncMock(side_effect=timeout)
    monkeypatch.setattr(action_backends, 'folder_backend', Mock(return_value=backend))
    r = client.get(f'{BASE}/{row.id}/provider-folders')
    assert r.status_code == 200
    assert r.json() == [{'key': 'PROVIDER:kept', 'name': ''}]



def test_imap_discovery_failure_decodes_the_indexed_mailbox_name(client, fake_store, monkeypatch):
    row = MailAccount(provider="imap", auth_type="imap_password", email_address="w@example.test")
    fake_store.accounts[row.id] = row
    key = "PROVIDER:Projekte/M&APw-nchen"
    fake_store.messages["m1"] = MailMessage(id="m1", account_id=row.id, provider_uid="1", folder=key)
    backend = Mock()
    backend.list_folders = AsyncMock(side_effect=asyncio.TimeoutError())
    monkeypatch.setattr(action_backends, "folder_backend", Mock(return_value=backend))
    response = client.get(f"{BASE}/{row.id}/provider-folders")
    assert response.status_code == 200
    assert response.json() == [{"key": key, "name": "Projekte/München"}]


def test_outlook_folder_list_uses_live_names_and_keeps_legacy_mail_reachable(client, fake_store, monkeypatch):
    row = provider_account(fake_store)
    fake_store.messages["m1"] = MailMessage(id="m1", account_id=row.id, provider_uid="1", folder="PROVIDER:graph-1")
    fake_store.messages["m2"] = MailMessage(id="m2", account_id=row.id, provider_uid="2", folder="PROVIDER:graph-2")
    action = MailAction(message_id="m2", account_id=row.id, kind="move",
                        previous_json='{"moved_to":"PROVIDER:graph-2","moved_to_name":"Old name"}')
    fake_store.actions[action.id] = action
    backend = Mock()
    backend.list_folders = AsyncMock(side_effect=[
        [ProviderFolder(id="graph-1", name="April")],
        [ProviderFolder(id="graph-1", name="May")],
        httpx.ReadTimeout("test-only"),
    ])
    monkeypatch.setattr(action_backends, "folder_backend", Mock(return_value=backend))
    url = f"{BASE}/{row.id}/provider-folders"
    for name in ("April", "May", ""):
        response = client.get(url)
        assert response.status_code == 200
        assert response.json() == [
            {"key": "PROVIDER:graph-1", "name": name},
            {"key": "PROVIDER:graph-2", "name": ""},
        ]


def test_provider_folders_discovery_failure_without_stored_folders_is_empty(client, fake_store, monkeypatch):
    row = provider_account(fake_store)
    backend = Mock()
    backend.list_folders = AsyncMock(side_effect=asyncio.TimeoutError())
    monkeypatch.setattr(action_backends, 'folder_backend', Mock(return_value=backend))
    r = client.get(f'{BASE}/{row.id}/provider-folders')
    assert r.status_code == 200
    assert r.json() == []
