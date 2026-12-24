"""In-app notifications: the first producer (a sign-in that expired), the browser-only routes and
the agent boundary. The database accessors are replaced by ``FakeStore``; the table's unique key and
the cleanup are checked against Postgres in ``packages/py/db/tests/test_notification_pg.py``."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import notifications
from api.mail import connector_mailbox, connectors, crypto, expiry, service, sync, sync_imap, sync_types, transport
from api.routers.api.v1.mail import accounts
from api.routers.api.v1.mail import connectors as connector_routes
from conftest import build_app
from db.accessors import agent_access, chat_settings, mail_action, mail_credential, mail_insight, mail_job, mail_message, mail_sync_state
from test_mail_accounts_api import BASE, authorize, oauth
from test_mail_accounts_api import account as oauth_account
from db.models.mail_account import MailAccount
from db.models.mail_sync_state import MailSyncState
from db.models.notification import Notification


@pytest.fixture
def expiring(monkeypatch, fake_store):
    """One IMAP account whose sign-in fails until ``works`` is set."""
    state = SimpleNamespace(works=False)
    account = MailAccount(id="acct-1", provider="imap", auth_type="imap_password", email_address="me@example.org", display_name="Work")
    fake_store.accounts[account.id] = account

    async def fetch(*_, **__):
        if not state.works:
            raise service.CredentialError("expired")
        return sync_types.SyncChanges(cursor="1:1")

    monkeypatch.setattr(sync_imap, "fetch_changes", fetch)
    return state


async def failing_sync(store) -> str:
    result = await sync.sync_account("acct-1")
    assert result.status == "error"
    return result.error_code


@pytest.mark.anyio
async def test_a_change_to_auth_expired_creates_one_unread_entry(expiring, fake_store):
    assert await failing_sync(fake_store) == "auth_expired"
    assert await failing_sync(fake_store) == "auth_expired"
    assert await failing_sync(fake_store) == "auth_expired"

    [row] = fake_store.notifications.values()
    assert (row.kind, row.target, row.params_json, row.read_at) == ("account_auth_expired", "/accounts", {"account_id": "acct-1"}, None)


@pytest.mark.anyio
async def test_expiring_again_after_reconnecting_creates_a_new_entry(expiring, fake_store, monkeypatch):
    await failing_sync(fake_store)
    expiring.works = True
    # The sync that follows a reconnect succeeds and clears the error.
    assert (await sync.sync_account("acct-1")).status == "ok"
    assert fake_store.states["acct-1"].last_error == ""
    expiring.works = False
    await failing_sync(fake_store)

    assert len(fake_store.notifications) == 2


@pytest.fixture
def invalidating(monkeypatch, fake_store):
    """``chat_settings.invalidate_connector`` as the database does it: a newer generation, the stored
    error and a ``True`` answer. The fake hands out live rows; a copy makes a running poll's claim
    stale. ``superseded`` makes it answer ``False``, as when a newer proof won."""
    state = SimpleNamespace(superseded=False, calls=0)

    async def invalidate(account_id, generation=None, *, observed=None):
        state.calls += 1
        if state.superseded:
            return False
        current = fake_store.states[account_id]
        fake_store.states[account_id] = current.model_copy(update={"connector_generation": current.connector_generation + 1, "status": "error", "last_error": "auth_expired"})
        return True

    monkeypatch.setattr(chat_settings, "invalidate_connector", invalidate)
    return state


@pytest.mark.anyio
async def test_a_connector_identity_failure_notifies_although_it_supersedes_the_poll(expiring, fake_store, monkeypatch, invalidating):
    async def fetch(*_, **__):
        async with connector_mailbox._check_identity("acct-1", 0, None):
            raise connector_mailbox.MailboxUnavailable()

    monkeypatch.setattr(sync_imap, "fetch_changes", fetch)

    assert await failing_sync(fake_store) == "auth_expired"
    assert await failing_sync(fake_store) == "auth_expired"

    [row] = fake_store.notifications.values()
    assert (row.kind, row.params_json, row.read_at) == ("account_auth_expired", {"account_id": "acct-1"}, None)


async def connector_action_without_proof(fake_store, monkeypatch):
    """A mail action on a connector account whose provider mailbox no longer matches, outside any sync."""
    account = MailAccount(id="conn-1", provider="gmail", auth_type="mistral_connector", email_address="me@example.org", display_name="Gmail")
    fake_store.accounts[account.id] = account
    fake_store.states[account.id] = MailSyncState(account_id=account.id, connector_verified=True, connector_cursor=connector_mailbox.encode(("named", "thread-a", "message-a"), "5"))

    async def other_mailbox(*_, **__):
        return {"id": "thread-b", "messages": []}

    monkeypatch.setattr(connectors, "call_read_tool_json", other_mailbox)
    with pytest.raises(connector_mailbox.MailboxUnavailable):
        async with connector_mailbox.bound_mailbox(account):
            pytest.fail("the mismatch must stop the action")


@pytest.mark.anyio
async def test_a_connector_mail_action_that_loses_the_proof_notifies_once(fake_store, monkeypatch, invalidating):
    await connector_action_without_proof(fake_store, monkeypatch)
    await connector_action_without_proof(fake_store, monkeypatch)

    assert invalidating.calls == 2
    [row] = fake_store.notifications.values()
    assert (row.kind, row.params_json) == ("account_auth_expired", {"account_id": "conn-1"})


@pytest.mark.anyio
async def test_an_invalidation_that_a_newer_proof_superseded_notifies_nothing(fake_store, monkeypatch, invalidating):
    invalidating.superseded = True

    await connector_action_without_proof(fake_store, monkeypatch)

    assert fake_store.notifications == {}


@pytest.mark.anyio
async def test_a_superseded_poll_without_an_expired_sign_in_notifies_nothing(expiring, fake_store, monkeypatch):
    async def fetch(*_, **__):
        state = fake_store.states["acct-1"]
        fake_store.states["acct-1"] = state.model_copy(update={"connector_generation": state.connector_generation + 1})
        raise service.CredentialError("expired")

    monkeypatch.setattr(sync_imap, "fetch_changes", fetch)

    assert await failing_sync(fake_store) == "auth_expired"
    assert fake_store.notifications == {}


@pytest.mark.anyio
async def test_a_timeout_between_two_expiries_does_not_start_a_new_entry(expiring, fake_store, monkeypatch):
    await failing_sync(fake_store)

    async def down(*_, **__):
        raise OSError("down")

    monkeypatch.setattr(sync_imap, "fetch_changes", down)
    assert await failing_sync(fake_store) == "unreachable"
    assert fake_store.states["acct-1"].last_error == "unreachable"

    async def expired(*_, **__):
        raise service.CredentialError("expired")

    monkeypatch.setattr(sync_imap, "fetch_changes", expired)
    assert await failing_sync(fake_store) == "auth_expired"
    assert await failing_sync(fake_store) == "auth_expired"

    assert len(fake_store.notifications) == 1


@pytest.mark.anyio
async def test_retention_cleanup_does_not_let_an_ongoing_expiry_notify_again(expiring, fake_store):
    await failing_sync(fake_store)
    [row] = fake_store.notifications.values()
    row.read_at = datetime.now(UTC) - timedelta(days=60)
    # An old read entry of another event goes; the one that holds the dedupe of the expiry stays.
    old = add(fake_store, "other-event", read=True)
    old.read_at = datetime.now(UTC) - timedelta(days=60)

    assert await notifications.cleanup() == 1
    assert await failing_sync(fake_store) == "auth_expired"

    assert [kept.id for kept in fake_store.notifications.values()] == [row.id]


@pytest.mark.anyio
async def test_a_removed_account_frees_its_entry_for_retention(expiring, fake_store):
    await failing_sync(fake_store)
    [row] = fake_store.notifications.values()
    row.read_at = datetime.now(UTC) - timedelta(days=60)

    await expiry.recovered("acct-1")

    assert await notifications.cleanup() == 1
    assert fake_store.notifications == {}


def _imap_app(monkeypatch):
    monkeypatch.setattr(transport, "resolve_public", AsyncMock(return_value=["8.8.8.8"]))
    monkeypatch.setattr(crypto.mail_env, "mail_token_encryption_key", crypto.new_key())
    monkeypatch.setattr(accounts, "check_imap_login", AsyncMock())
    app = FastAPI()
    app.include_router(accounts.router, prefix="/accounts")
    return TestClient(app)


def _expire(account_id: str) -> bool:
    return asyncio.run(notifications.notify_account_auth_expired(account_id))


def test_a_new_password_allows_a_new_entry_before_any_sync_succeeds(fake_store, monkeypatch):
    client = _imap_app(monkeypatch)
    first = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": "test-only-old"})
    assert first.status_code == 201
    assert _expire(first.json()["id"]) is True
    assert _expire(first.json()["id"]) is False

    assert client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": "test-only-new"}).status_code == 201

    assert _expire(first.json()["id"]) is True
    assert len(fake_store.notifications) == 2


def test_the_account_specific_oauth_reconnect_allows_a_new_entry(client, fake_store, monkeypatch):
    row = oauth_account(fake_store)
    oauth(monkeypatch)
    assert _expire(row.id) is True
    assert _expire(row.id) is False

    # The reconnect for this one account does not pass through upsert_account.
    state = authorize(client, account_id=row.id)
    response = client.get(f"{BASE}/oauth/google/callback", params={"code": "test-only", "state": state}, follow_redirects=False)
    assert response.headers["location"] == "/accounts?connected=" + row.id

    assert _expire(row.id) is True
    assert len(fake_store.notifications) == 2


def test_connecting_a_studio_connector_again_allows_a_new_entry(fake_store, monkeypatch):
    monkeypatch.setattr(connectors, "list_tools", AsyncMock(return_value=[{"name": "other_tool"}]))
    app = FastAPI()
    app.include_router(connector_routes.router, prefix="/connectors")
    client = TestClient(app)
    account_id = client.post("/connectors/gmail/connect").json()["id"]
    assert _expire(account_id) is True
    assert _expire(account_id) is False

    assert client.post("/connectors/gmail/connect").json()["id"] == account_id

    assert _expire(account_id) is True


def test_deleting_an_account_frees_the_notification_key(client, fake_store, monkeypatch):
    row = oauth_account(fake_store)
    assert _expire(row.id) is True

    async def nothing(account_id):
        return None

    for module in (mail_insight, mail_message, mail_action, mail_job, mail_credential, mail_sync_state):
        monkeypatch.setattr(module, "delete_for_account", nothing)

    assert client.delete(f"{BASE}/{row.id}").status_code == 204

    assert _expire(row.id) is True


def test_only_the_expiry_module_records_or_ends_an_expiry():
    """Every path to ``auth_expired`` and every recovery goes through ``api.mail.expiry``."""
    root = Path(__file__).resolve().parents[1] / "src" / "api"
    guarded = ("fail_poll(", "invalidate_connector(", "notify_account_auth_expired(", "account_recovered(")
    offenders = []
    for path in root.rglob("*.py"):
        if path.name == "expiry.py" or path.parent.name == "notifications":
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if any(call in line for call in guarded) and not line.lstrip().startswith(("#", '"""')) and "expiry." not in line:
                offenders.append(f"{path.relative_to(root)}:{number}")
    assert offenders == []


@pytest.mark.anyio
async def test_other_sync_errors_create_no_entry(monkeypatch, fake_store, expiring):
    async def fetch(*_, **__):
        raise OSError("down")

    monkeypatch.setattr(sync_imap, "fetch_changes", fetch)
    assert await failing_sync(fake_store) == "unreachable"
    assert fake_store.notifications == {}


@pytest.mark.anyio
async def test_a_failing_notification_write_does_not_fail_the_sync(expiring, fake_store, caplog):
    fake_store.notification_failure = RuntimeError("database down at db.example.test")

    assert await failing_sync(fake_store) == "auth_expired"

    assert fake_store.notifications == {}
    assert "database down" not in caplog.text and "cause=RuntimeError" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["", "accounts", "//example.org/x", "https://example.org/x", "/a\\b", "/" + "x" * 250])
async def test_notify_refuses_a_target_outside_the_app(fake_store, target):
    assert await notifications.notify("account_auth_expired", {}, target, "key") is False
    assert fake_store.notifications == {}


@pytest.mark.anyio
async def test_notify_stores_a_key_once(fake_store):
    assert await notifications.notify("account_auth_expired", {"account_id": "a"}, "/accounts", "key") is True
    assert await notifications.notify("account_auth_expired", {"account_id": "a"}, "/accounts", "key") is False
    assert len(fake_store.notifications) == 1


def add(store, key, *, minutes=0, read=False, kind="account_auth_expired", account_id="acct-1") -> Notification:
    row = Notification(kind=kind, params_json={"account_id": account_id}, target="/accounts", dedupe_key=key,
                       created_at=datetime(2026, 12, 1, tzinfo=UTC) + timedelta(minutes=minutes))
    if read:
        row.read_at = datetime(2026, 12, 2, tzinfo=UTC)
    store.notifications[key] = row
    return row


def test_the_list_pages_newest_first_and_counts_every_unread_entry(client, fake_store):
    fake_store.accounts["acct-1"] = MailAccount(id="acct-1", provider="imap", auth_type="imap_password", email_address="me@example.org", display_name="Work")
    first, second, third = add(fake_store, "a", minutes=1), add(fake_store, "b", minutes=2, read=True), add(fake_store, "c", minutes=3)

    page = client.get("/api/v1/notifications", params={"limit": 2}).json()
    assert [item["id"] for item in page["items"]] == [third.id, second.id]
    assert page["unread_count"] == 2 and page["next_cursor"]
    assert page["items"][0]["subject"] == "Work" and page["items"][1]["read_at"] is not None

    rest = client.get("/api/v1/notifications", params={"limit": 2, "cursor": page["next_cursor"]}).json()
    assert [item["id"] for item in rest["items"]] == [first.id] and rest["next_cursor"] is None
    assert rest["unread_count"] == 2


def test_an_entry_about_a_removed_account_is_neutral(client, fake_store):
    add(fake_store, "a", account_id="gone")
    [item] = client.get("/api/v1/notifications").json()["items"]
    assert item["subject"] is None and "gone" not in str(item)


def test_a_bad_cursor_is_refused(client, fake_store):
    response = client.get("/api/v1/notifications", params={"cursor": "not-a-cursor"})
    assert response.status_code == 422 and response.json()["detail"]["code"] == "cursor_invalid"


def test_mark_read_and_mark_all_read_agree_with_the_count(client, fake_store):
    one, two, _ = add(fake_store, "a", minutes=1), add(fake_store, "b", minutes=2), add(fake_store, "c", minutes=3)

    assert client.post(f"/api/v1/notifications/{one.id}/read").status_code == 204
    assert client.post(f"/api/v1/notifications/{one.id}/read").status_code == 204
    assert client.get("/api/v1/notifications").json()["unread_count"] == 2
    assert client.post("/api/v1/notifications/read-all").json() == {"marked": 2}
    assert client.get("/api/v1/notifications").json()["unread_count"] == 0
    assert client.post("/api/v1/notifications/read-all").json() == {"marked": 0}
    assert client.post(f"/api/v1/notifications/{two.id}/read").status_code == 204


def test_marking_an_unknown_entry_read_answers_404(client, fake_store):
    response = client.post("/api/v1/notifications/nope/read")
    assert response.status_code == 404 and response.json()["detail"]["code"] == "notification_not_found"


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("method, path", [("GET", "/api/v1/notifications"), ("POST", "/api/v1/notifications/read-all"), ("POST", "/api/v1/notifications/x/read")])
def test_an_agent_caller_cannot_read_or_change_notifications(client, fake_store, monkeypatch, enabled, method, path):
    async def switch():
        return enabled

    monkeypatch.setattr(agent_access, "is_enabled", switch)
    add(fake_store, "a")

    response = client.request(method, path, headers={"x-api-key": "test-only"})

    assert response.status_code == 403
    assert response.json()["detail"] == ("agent_operation_refused" if enabled else "agent_access_disabled")
    assert next(iter(fake_store.notifications.values())).read_at is None


def test_the_mcp_transport_serves_no_notification_tool():
    from api.mcp.registry import OPERATIONS

    assert not [operation for operation in OPERATIONS if "notification" in operation.operation_id]
