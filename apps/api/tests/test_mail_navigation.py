from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from db.accessors import agent_access
from db.models.mail_account import MailAccount
from db.models.mail_sync_state import MailSyncState

from api.mail import action_backends, connector_mailbox, connectors
from api.mail.provider_folders import ProviderFolder
from api.mail.seed_ids import seed_id
from api.routers.api.v1.mail import messages, navigation

BASE = "/api/v1/mail/navigation"
LABELS = [
    {"id": "INBOX", "type": "system", "name": "Inbox"},
    {"id": "CATEGORY_UPDATES", "type": "system", "name": "Updates"},
    {"id": "Label_1", "type": "user", "name": "Projects"},
    {"id": "Label_2", "type": "user", "name": "Projects/Spring"},
    {"id": "Label_3", "type": "user", "name": "Projects/Summer", "labelListVisibility": "labelShowIfUnread"},
    {"id": "Label_4", "type": "user", "name": "Other/Spring"},
    {"id": "Label_5", "type": "user", "name": "Hidden", "labelListVisibility": "labelHide"},
]


@pytest.fixture
def accounts(monkeypatch):
    accounts = {
        provider: MailAccount(id=provider, provider=provider, auth_type=auth, email_address=f"{provider}@example.org")
        for provider, auth in (("google", "oauth2"), ("gmail", "mistral_connector"), ("microsoft", "oauth2"), ("other", "imap_password"))
    }
    get = AsyncMock(side_effect=accounts.get)
    monkeypatch.setattr(navigation.mail_account, "get_account", get)
    sync = MailSyncState(account_id="google", last_sync_at=datetime(2026, 12, 1, tzinfo=UTC))
    monkeypatch.setattr(navigation.mail_sync_state, "get_state", AsyncMock(return_value=sync))
    return accounts


def test_gmail_labels_are_read_independently_of_move_support_and_aggregate_by_account(client, accounts, monkeypatch):
    listed = AsyncMock(return_value={"labels": LABELS})
    monkeypatch.setattr(action_backends.LabelBackend, "label_inventory", listed)
    indexed = AsyncMock(return_value=[
        (["Label_1", "Label_2", "Label_2", "Label_5"], 1),
        (["Label_2", "Label_4"], 1),
    ])
    monkeypatch.setattr(navigation.mail_message, "navigation_unread", indexed)
    response = client.get(f"{BASE}/google")
    assert response.status_code == 200
    tree = response.json()
    assert tree["status"] == "ready"
    assert tree["unread"] == 2
    nodes = {node["id"]: node for node in tree["nodes"]}
    assert set(nodes) == {"Label_1", "Label_2", "Label_3", "Label_4", "path:Other"}
    assert nodes["Label_1"]["unread"] == 2
    assert (nodes["Label_2"]["parent_id"], nodes["Label_2"]["name"], nodes["Label_2"]["unread"]) == ("Label_1", "Spring", 2)
    assert (nodes["Label_3"]["target"], nodes["Label_3"]["unread"]) == ("Label_3", 0)
    assert (nodes["Label_4"]["parent_id"], nodes["path:Other"]["target"], nodes["path:Other"]["unread"]) == ("path:Other", None, 1)
    assert indexed.await_args.args[0] == "google"
    assert set(indexed.await_args.args[1]) == {"Label_1", "Label_2", "Label_3", "Label_4"}
    assert indexed.await_args.kwargs == {"labels": True}
    indexed.return_value = [(["Label_2", "Label_4"], 1)]
    assert client.get(f"{BASE}/google").json()["unread"] == 1
    assert listed.await_count == 2


def test_partial_empty_unsupported_and_unsynced_inventories_are_distinct(client, accounts, monkeypatch):
    listed = AsyncMock(return_value={"labels": LABELS + [{"type": "user", "id": "Label_6"}]})
    monkeypatch.setattr(action_backends.LabelBackend, "label_inventory", listed)
    indexed = AsyncMock(return_value=[])
    monkeypatch.setattr(navigation.mail_message, "navigation_unread", indexed)
    partial = client.get(f"{BASE}/google").json()
    assert partial["status"] == "partial"
    assert partial["unread"] is None
    assert all(node["unread"] is None for node in partial["nodes"])
    indexed.assert_not_awaited()
    listed.return_value = {"labels": []}
    assert client.get(f"{BASE}/google").json() == {"status": "ready", "nodes": [], "unread": 0}
    assert client.get(f"{BASE}/other").json() == {"status": "unsupported", "nodes": [], "unread": None}
    assert client.get(f"{BASE}/missing").status_code == 404
    navigation.mail_sync_state.get_state.return_value = None
    listed.return_value = {"labels": LABELS}
    unsynced = client.get(f"{BASE}/google").json()
    assert unsynced["status"] == "ready"
    assert all(node["unread"] is None for node in unsynced["nodes"])


def test_sample_gmail_accounts_do_not_read_provider_inventory(client, accounts, monkeypatch):
    account_id = seed_id("account", "privat")
    accounts[account_id] = accounts["google"].model_copy(update={"id": account_id})
    listed = AsyncMock()
    monkeypatch.setattr(action_backends.LabelBackend, "label_inventory", listed)
    assert client.get(f"{BASE}/{account_id}").json()["status"] == "unsupported"
    listed.assert_not_awaited()



def test_native_inventory_uses_parent_ids_and_reports_indexed_fallbacks(client, accounts, monkeypatch):
    backend = action_backends.GraphBackend(accounts["microsoft"])
    live = AsyncMock(return_value=[
        ProviderFolder(id="one", name="Projects"),
        ProviderFolder(id="two", parent_id="one", name="Projects/April", leaf_name="April"),
        ProviderFolder(id="three", name="Projects/April", leaf_name="Projects/April"),
    ])
    monkeypatch.setattr(action_backends, "folder_backend", lambda _: backend)
    monkeypatch.setattr(backend, "list_folders", live)
    stored = AsyncMock(return_value=[])
    monkeypatch.setattr(navigation.mail_message, "stored_provider_folders", stored)
    monkeypatch.setattr(navigation.mail_message, "navigation_unread", AsyncMock(
        return_value=[(["PROVIDER:one"], 1), (["PROVIDER:two"], 3), (["PROVIDER:three"], 2)],
    ))
    result = client.get(f"{BASE}/microsoft").json()
    nodes = {node["id"]: node for node in result["nodes"]}
    assert result["unread"] == 6
    assert nodes["PROVIDER:one"]["unread"] == 4
    assert nodes["PROVIDER:two"]["parent_id"] == "PROVIDER:one"
    assert nodes["PROVIDER:three"]["parent_id"] is None
    live.side_effect = TimeoutError
    stored.return_value = ["PROVIDER:two"]
    stale = client.get(f"{BASE}/microsoft").json()
    assert stale["status"] == "partial"
    assert stale["nodes"][0]["target"] == "PROVIDER:two"
    assert stale["nodes"][0]["unread"] is None


def test_imap_browse_uses_the_delimiter_of_each_mailbox():
    connection = Mock()
    connection.capability.return_value = ("OK", [b"IMAP4rev1"])
    connection.list.return_value = ("OK", [
        b'() "." "Projects"',
        b'() "." "Projects.Spring"',
        b'() "/" "Reference"',
        b'() "/" "Reference/Spring"',
        b'() NIL "Literal.Dot"',
    ])
    backend = action_backends.ImapBackend(MailAccount(provider="imap", auth_type="imap_password", email_address="imap@example.org"))
    folders = {folder.id: folder for folder in backend._list_folders(connection, True, False, None, browsing=True)}
    assert (folders["Projects.Spring"].parent_id, folders["Projects.Spring"].leaf_name) == ("Projects", "Spring")
    assert (folders["Reference/Spring"].parent_id, folders["Reference/Spring"].leaf_name) == ("Reference", "Spring")
    assert folders["Literal.Dot"].parent_id is None


def test_agent_access_cannot_read_the_navigation_routes(client, monkeypatch):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    for url in (BASE, f"{BASE}/google"):
        response = client.get(url, headers={"x-api-key": str(uuid4())})
        assert response.status_code == 403
        assert response.json() == {"detail": "agent_operation_refused"}



def test_studio_inventory_reads_only_the_bound_mailbox(client, accounts, monkeypatch):
    verify = AsyncMock()
    monkeypatch.setattr(connector_mailbox, "_verify", verify)
    invalidate = AsyncMock()
    monkeypatch.setattr(connector_mailbox.chat_settings, "invalidate_connector", invalidate)
    mailbox = ("synthetic-mailbox", "thread", "message")
    sync = navigation.mail_sync_state.get_state.return_value
    sync.connector_cursor = connector_mailbox.encode(mailbox, "")
    sync.connector_verified = True

    async def read(provider, tool, parameters):
        assert connectors.mailbox_credential.get() == mailbox[0]
        assert (provider, tool, parameters) == ("gmail", "list_labels", {})
        return {"labels": LABELS}

    listed = AsyncMock(side_effect=read)
    monkeypatch.setattr(connectors, "call_read_tool_json", listed)
    monkeypatch.setattr(navigation.mail_message, "navigation_unread", AsyncMock(return_value=[]))
    assert client.get(f"{BASE}/gmail").json()["status"] == "ready"
    listed.assert_awaited_once()
    assert verify.await_count == 2
    verify.side_effect = connector_mailbox.MailboxUnavailable
    assert client.get(f"{BASE}/gmail").json() == {"status": "partial", "nodes": [], "unread": None}
    listed.assert_awaited_once()
    invalidate.assert_not_awaited()
    sync.connector_verified = False
    assert client.get(f"{BASE}/gmail").json()["status"] == "partial"
    listed.assert_awaited_once()


@pytest.mark.parametrize(("label", "account", "status"), [
    ("Label_1", "google", 200), ("INBOX", "google", 422), ("Label_1", None, 422), ("Label_1", "microsoft", 404),
])
def test_gmail_view_is_account_scoped_and_browser_only(client, accounts, monkeypatch, label, account, status):
    page = AsyncMock(return_value=[])
    monkeypatch.setattr(messages.message_access, "list_page", page)
    monkeypatch.setattr(messages.insight_access, "get_for_messages", AsyncMock(return_value={}))
    monkeypatch.setattr(messages.filing_access, "for_messages", AsyncMock(return_value={}))
    monkeypatch.setattr(messages.account_access, "list_accounts", AsyncMock(return_value=list(accounts.values())))
    query = {"provider_label_id": label, **({"account_id": account} if account else {})}
    assert client.get("/api/v1/mail/messages", params=query).status_code == status
    if status == 200:
        assert page.await_args.kwargs["account_ids"] == ["google"]
        assert page.await_args.kwargs["provider_label_id"] == "Label_1"
        assert not page.await_args.kwargs["hide_filed"]
        monkeypatch.setattr(messages, "agent_caller", lambda _: True)
        assert client.get("/api/v1/mail/messages", params=query).status_code == 403
        assert page.await_count == 1
    else:
        page.assert_not_awaited()
