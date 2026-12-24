"""In-app notifications: the first producer (a sign-in that expired), the browser-only routes and
the agent boundary. The database accessors are replaced by ``FakeStore``; the unique key, the
snapshot of the list, the sign-in episode and the cleanup are checked against Postgres in
``packages/py/db/tests/test_notification_pg.py``."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import notifications
from api.mail import connector_mailbox, connectors, crypto, expiry, service, sync, sync_imap, sync_types, transport
from api.mail.seed_ids import seed_id
from api.routers.api.v1.mail import accounts
from api.routers.api.v1.mail import connectors as connector_routes
from db.accessors import agent_access, chat_settings, mail_action, mail_insight, mail_job, mail_message, mail_sync_state, notification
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
    # The store does not replace the HTML reread's accessor; a successful sync must not look for a database.
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    return state


async def failing_sync(account_id="acct-1") -> str:
    result = await sync.sync_account(account_id)
    assert result.status == "error"
    return result.error_code


def expire(store, account_id) -> MailSyncState:
    """Record ``auth_expired`` as a failed poll or a lost mailbox proof does: the error, nothing else."""
    state = store.states.get(account_id) or MailSyncState(account_id=account_id)
    state.status, state.last_error = "error", "auth_expired"
    store.states[account_id] = state
    return state


def keys(store) -> list[str]:
    return sorted(store.notifications)


@pytest.mark.anyio
async def test_a_change_to_auth_expired_creates_one_unread_entry(expiring, fake_store):
    assert await failing_sync() == "auth_expired"
    assert await failing_sync() == "auth_expired"
    assert await failing_sync() == "auth_expired"

    [row] = fake_store.notifications.values()
    assert (row.kind, row.target, row.params_json, row.read_at) == ("account_auth_expired", "/accounts", {"account_id": "acct-1"}, None)
    assert row.dedupe_key == "account_auth_expired:acct-1:0"


@pytest.mark.anyio
async def test_a_seed_account_that_is_expired_has_one_entry_after_two_sync_runs(fake_store):
    account_id = seed_id("account", "arbeit")
    fake_store.accounts[account_id] = MailAccount(id=account_id, provider="imap", auth_type="imap_password", email_address="arbeit@example.org")
    expire(fake_store, account_id)

    assert (await sync.sync_account(account_id)).status == "ok"
    assert (await sync.sync_account(account_id)).status == "ok"

    assert keys(fake_store) == [f"account_auth_expired:{account_id}:0"]


@pytest.mark.anyio
async def test_expiring_again_after_a_successful_sync_creates_a_new_entry(expiring, fake_store):
    await failing_sync()
    expiring.works = True
    assert (await sync.sync_account("acct-1")).status == "ok"
    state = fake_store.states["acct-1"]
    assert (state.last_error, state.auth_epoch) == ("", 1)
    expiring.works = False
    await failing_sync()
    await failing_sync()

    assert keys(fake_store) == ["account_auth_expired:acct-1:0", "account_auth_expired:acct-1:1"]


@pytest.mark.anyio
async def test_a_timeout_between_two_expiries_does_not_start_a_new_entry(expiring, fake_store, monkeypatch):
    await failing_sync()

    async def down(*_, **__):
        raise OSError("down")

    monkeypatch.setattr(sync_imap, "fetch_changes", down)
    assert await failing_sync() == "unreachable"
    assert (fake_store.states["acct-1"].last_error, fake_store.states["acct-1"].auth_epoch) == ("unreachable", 0)

    async def expired(*_, **__):
        raise service.CredentialError("expired")

    monkeypatch.setattr(sync_imap, "fetch_changes", expired)
    assert await failing_sync() == "auth_expired"
    assert await failing_sync() == "auth_expired"

    assert keys(fake_store) == ["account_auth_expired:acct-1:0"]


@pytest.mark.anyio
async def test_an_expiry_recorded_right_after_a_successful_sync_is_not_dropped(expiring, fake_store, monkeypatch):
    """Third rework, finding 1: nothing runs between the recovery and the next expiry that could lose it."""
    await failing_sync()
    expiring.works = True

    async def lose_the_sign_in_again(*_, **__):
        # The successful page is published; the sign-in is lost before the sync run has returned.
        assert fake_store.states["acct-1"].auth_epoch == 1
        expire(fake_store, "acct-1")
        return []

    monkeypatch.setattr(sync, "refresh_bodies", lose_the_sign_in_again)
    assert (await sync.sync_account("acct-1")).status == "ok"

    assert keys(fake_store) == ["account_auth_expired:acct-1:0", "account_auth_expired:acct-1:1"]


@pytest.mark.anyio
async def test_a_failed_write_is_repeated_by_the_periodic_reconcile(expiring, fake_store, caplog):
    """Third rework, finding 2, and the acceptance criterion that a failing write never fails the sync."""
    fake_store.notification_failure = RuntimeError("database down at db.example.test")

    assert await failing_sync() == "auth_expired"

    assert fake_store.notifications == {}
    assert "database down" not in caplog.text and "cause=RuntimeError" in caplog.text
    assert await expiry.reconcile() == 0
    # The database is back. No sync runs: the account is expired and the worker skips it.
    fake_store.notification_failure = None

    assert await expiry.reconcile() == 1
    assert await expiry.reconcile() == 0
    assert keys(fake_store) == ["account_auth_expired:acct-1:0"]


@pytest.mark.anyio
async def test_reconcile_never_raises_when_the_state_cannot_be_read(expiring, fake_store, monkeypatch, caplog):
    async def unreadable(**_):
        raise RuntimeError("database down at db.example.test")

    monkeypatch.setattr(mail_sync_state, "sign_in_epochs", unreadable)

    assert await failing_sync() == "auth_expired"
    assert await expiry.reconcile() == 0
    assert fake_store.notifications == {}
    assert "database down" not in caplog.text and "expiry_reconcile=failed cause=RuntimeError" in caplog.text


@pytest.mark.anyio
async def test_reconcile_covers_only_accounts_that_exist_and_are_expired_now(fake_store):
    for account_id, error in (("expired", "auth_expired"), ("down", "unreachable"), ("fine", "")):
        fake_store.accounts[account_id] = MailAccount(id=account_id, provider="imap", auth_type="imap_password", email_address=f"{account_id}@example.org")
        fake_store.states[account_id] = MailSyncState(account_id=account_id, status="error" if error else "ok", last_error=error, auth_epoch=3)
    # Sync state that outlived its account names nobody the owner could sign in.
    fake_store.states["gone"] = MailSyncState(account_id="gone", status="error", last_error="auth_expired")

    assert await expiry.reconcile("fine") == 0
    assert await expiry.reconcile() == 1

    assert keys(fake_store) == ["account_auth_expired:expired:3"]


@pytest.fixture
def invalidating(monkeypatch, fake_store):
    """``chat_settings.invalidate_connector`` as the database does it: a newer generation and the
    stored error, or nothing when a newer proof superseded the observation (``superseded``)."""
    state = SimpleNamespace(superseded=False, calls=0)

    async def invalidate(account_id, generation=None, *, observed=None):
        state.calls += 1
        if state.superseded:
            return
        current = fake_store.states[account_id]
        fake_store.states[account_id] = current.model_copy(update={"connector_generation": current.connector_generation + 1, "status": "error", "last_error": "auth_expired"})

    monkeypatch.setattr(chat_settings, "invalidate_connector", invalidate)
    return state


@pytest.mark.anyio
async def test_a_connector_identity_failure_notifies_although_it_supersedes_the_poll(expiring, fake_store, monkeypatch, invalidating):
    async def fetch(*_, **__):
        async with connector_mailbox._check_identity("acct-1", 0, None):
            raise connector_mailbox.MailboxUnavailable()

    monkeypatch.setattr(sync_imap, "fetch_changes", fetch)

    assert await failing_sync() == "auth_expired"
    assert await failing_sync() == "auth_expired"

    assert keys(fake_store) == ["account_auth_expired:acct-1:0"]


async def connector_action_without_proof(fake_store, monkeypatch):
    """A mail action on a connector account whose provider mailbox no longer matches, outside any sync."""
    account = fake_store.accounts.setdefault("conn-1", MailAccount(id="conn-1", provider="gmail", auth_type="mistral_connector", email_address="me@example.org", display_name="Gmail"))
    fake_store.states.setdefault(account.id, MailSyncState(account_id=account.id))
    fake_store.states[account.id].connector_verified = True
    fake_store.states[account.id].connector_cursor = connector_mailbox.encode(("named", "thread-a", "message-a"), "5")

    async def other_mailbox(*_, **__):
        return {"id": "thread-b", "messages": []}

    monkeypatch.setattr(connectors, "call_read_tool_json", other_mailbox)
    with pytest.raises(connector_mailbox.MailboxUnavailable):
        async with connector_mailbox.bound_mailbox(account):
            pytest.fail("the mismatch must stop the action")


@pytest.mark.anyio
async def test_a_connector_mail_action_that_loses_the_proof_is_notified_by_the_worker_once(fake_store, monkeypatch, invalidating):
    await connector_action_without_proof(fake_store, monkeypatch)
    await connector_action_without_proof(fake_store, monkeypatch)
    assert invalidating.calls == 2
    # No sync ran and the action itself notifies nothing: the worker's next tick does.
    assert fake_store.notifications == {}

    assert await expiry.reconcile() == 1
    assert await expiry.reconcile() == 0

    [row] = fake_store.notifications.values()
    assert (row.kind, row.params_json, row.dedupe_key) == ("account_auth_expired", {"account_id": "conn-1"}, "account_auth_expired:conn-1:0")


@pytest.mark.anyio
async def test_an_invalidation_that_a_newer_proof_superseded_notifies_nothing(fake_store, monkeypatch, invalidating):
    invalidating.superseded = True

    await connector_action_without_proof(fake_store, monkeypatch)

    assert await expiry.reconcile() == 0
    assert fake_store.notifications == {}


@pytest.mark.anyio
async def test_a_superseded_poll_without_an_expired_sign_in_notifies_nothing(expiring, fake_store, monkeypatch):
    async def fetch(*_, **__):
        state = fake_store.states["acct-1"]
        fake_store.states["acct-1"] = state.model_copy(update={"connector_generation": state.connector_generation + 1})
        raise service.CredentialError("expired")

    monkeypatch.setattr(sync_imap, "fetch_changes", fetch)

    assert await failing_sync() == "auth_expired"
    assert await expiry.reconcile() == 0
    assert fake_store.notifications == {}


@pytest.mark.anyio
async def test_other_sync_errors_create_no_entry(monkeypatch, fake_store, expiring):
    async def fetch(*_, **__):
        raise OSError("down")

    monkeypatch.setattr(sync_imap, "fetch_changes", fetch)
    assert await failing_sync() == "unreachable"
    assert await expiry.reconcile() == 0
    assert fake_store.notifications == {}


def _imap_app(monkeypatch):
    monkeypatch.setattr(transport, "resolve_public", AsyncMock(return_value=["8.8.8.8"]))
    monkeypatch.setattr(crypto.mail_env, "mail_token_encryption_key", crypto.new_key())
    monkeypatch.setattr(accounts, "check_imap_login", AsyncMock())
    app = FastAPI()
    app.include_router(accounts.router, prefix="/accounts")
    return TestClient(app)


async def reconciled(store) -> list[str]:
    await expiry.reconcile()
    return keys(store)


@pytest.mark.anyio
async def test_a_new_password_ends_the_expiry_and_a_later_one_is_a_new_entry(fake_store, monkeypatch):
    client = _imap_app(monkeypatch)
    account_id = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": "test-only-old"}).json()["id"]
    expire(fake_store, account_id)
    assert await reconciled(fake_store) == [f"account_auth_expired:{account_id}:0"]

    assert client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": "test-only-new"}).status_code == 201

    # The new sign-in is no expiry: the stored error is gone with the old password, before any sync.
    state = fake_store.states[account_id]
    assert (state.status, state.last_error, state.auth_epoch) == ("idle", "", 1)
    assert await reconciled(fake_store) == [f"account_auth_expired:{account_id}:0"]
    expire(fake_store, account_id)
    assert await reconciled(fake_store) == [f"account_auth_expired:{account_id}:0", f"account_auth_expired:{account_id}:1"]


@pytest.mark.anyio
async def test_the_account_specific_oauth_reconnect_ends_the_expiry(fake_store, monkeypatch):
    from conftest import build_app

    client = TestClient(build_app())
    row = oauth_account(fake_store)
    oauth(monkeypatch)
    expire(fake_store, row.id)
    assert await reconciled(fake_store) == [f"account_auth_expired:{row.id}:0"]

    # The reconnect for this one account does not pass through upsert_account.
    state = authorize(client, account_id=row.id)
    response = client.get(f"{BASE}/oauth/google/callback", params={"code": "test-only", "state": state}, follow_redirects=False)
    assert response.headers["location"] == "/accounts?connected=" + row.id

    assert (fake_store.states[row.id].last_error, fake_store.states[row.id].auth_epoch) == ("", 1)
    assert await reconciled(fake_store) == [f"account_auth_expired:{row.id}:0"]
    expire(fake_store, row.id)
    assert await reconciled(fake_store) == [f"account_auth_expired:{row.id}:0", f"account_auth_expired:{row.id}:1"]


@pytest.mark.anyio
async def test_a_poll_on_the_replaced_credential_cannot_expire_the_new_sign_in(fake_store, monkeypatch):
    client = _imap_app(monkeypatch)
    account_id = client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": "test-only-old"}).json()["id"]

    async def reconnect_then_fail(*_, **__):
        # The owner enters the new password while this poll still runs on the old one.
        assert client.post("/accounts/imap", json={"email_address": "me@yahoo.com", "password": "test-only-new"}).status_code == 201
        raise service.CredentialError("expired")

    monkeypatch.setattr(sync_imap, "fetch_changes", reconnect_then_fail)

    assert await failing_sync(account_id) == "auth_expired"

    assert fake_store.states[account_id].last_error == ""
    assert fake_store.notifications == {}


@pytest.mark.anyio
async def test_registering_a_connector_again_does_not_end_the_expiry(fake_store, monkeypatch):
    """Third rework, finding 3: a registration proves no sign-in, least of all a fallback one under
    the placeholder address. Only a successful sync ends a connector's expiry."""
    monkeypatch.setattr(connectors, "list_tools", AsyncMock(return_value=[{"name": "other_tool"}]))
    app = FastAPI()
    app.include_router(connector_routes.router, prefix="/connectors")
    client = TestClient(app)
    account_id = client.post("/connectors/gmail/connect").json()["id"]
    assert fake_store.accounts[account_id].email_address == "gmail@connector.mistral"
    expire(fake_store, account_id)
    assert await reconciled(fake_store) == [f"account_auth_expired:{account_id}:0"]

    assert client.post("/connectors/gmail/connect").json()["id"] == account_id

    state = fake_store.states[account_id]
    assert (state.last_error, state.auth_epoch) == ("auth_expired", 0)
    assert await reconciled(fake_store) == [f"account_auth_expired:{account_id}:0"]


def old(row: Notification) -> Notification:
    row.read_at = datetime.now(UTC) - notification.RETENTION - timedelta(days=1)
    return row


@pytest.mark.anyio
async def test_an_old_read_entry_of_an_ongoing_expiry_is_hidden_but_still_guards_it(expiring, fake_store):
    """Third rework, finding 4, and the second rework's cleanup finding."""
    from conftest import build_app

    client = TestClient(build_app())
    await failing_sync()
    [row] = fake_store.notifications.values()
    old(row)
    other = old(add(fake_store, "other-event"))

    assert await notifications.cleanup() == 1
    assert other.dedupe_key not in fake_store.notifications
    # Its row is kept, so the same expiry cannot notify again ...
    assert await failing_sync() == "auth_expired"
    assert await expiry.reconcile() == 0
    assert keys(fake_store) == ["account_auth_expired:acct-1:0"]
    # ... but the owner no longer sees it.
    assert client.get("/api/v1/notifications").json() == {"items": [], "next_cursor": None, "unread_count": 0}

    # The recovery ends the episode: nothing holds the row any more.
    expiring.works = True
    assert (await sync.sync_account("acct-1")).status == "ok"
    assert await notifications.cleanup() == 1
    assert fake_store.notifications == {}


def test_a_removed_account_no_longer_holds_its_entry(client, fake_store, monkeypatch):
    row = oauth_account(fake_store)
    fake_store.states[row.id] = MailSyncState(account_id=row.id, status="error", last_error="auth_expired", auth_epoch=2)
    old(add(fake_store, expiry.dedupe_key(row.id, 2), account_id=row.id))

    async def nothing(account_id):
        return None

    for module in (mail_insight, mail_message, mail_action, mail_job):
        monkeypatch.setattr(module, "delete_for_account", nothing)

    async def cleaned() -> int:
        return await notifications.cleanup()

    import asyncio

    assert asyncio.run(cleaned()) == 0
    assert client.delete(f"{BASE}/{row.id}").status_code == 204
    assert asyncio.run(cleaned()) == 1


@pytest.mark.anyio
async def test_cleanup_removes_nothing_when_the_held_keys_cannot_be_read(expiring, fake_store, monkeypatch):
    await failing_sync()
    [row] = fake_store.notifications.values()
    old(row)

    async def unreadable(**_):
        raise RuntimeError("down")

    monkeypatch.setattr(mail_sync_state, "sign_in_epochs", unreadable)

    with pytest.raises(RuntimeError):
        await notifications.cleanup()
    assert keys(fake_store) == ["account_auth_expired:acct-1:0"]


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
                       created_at=datetime.now(UTC) - timedelta(days=1) + timedelta(minutes=minutes))
    if read:
        row.read_at = datetime.now(UTC) - timedelta(hours=1)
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


def test_the_page_and_the_count_of_a_response_come_from_one_read(client, fake_store, monkeypatch):
    """Third rework, finding 5: the route asks the database once and adds no count of its own."""
    calls = []

    async def listing(cursor, limit, *, now=None):
        calls.append((cursor, limit))
        return [add(fake_store, "a")], False, 7

    monkeypatch.setattr(notification, "listing", listing)
    assert not hasattr(notification, "unread_count") and not hasattr(notification, "page")

    page = client.get("/api/v1/notifications", params={"limit": 200}).json()

    assert calls == [(None, 200)]
    assert (len(page["items"]), page["unread_count"]) == (1, 7)
    assert client.get("/api/v1/notifications", params={"limit": 201}).status_code == 422


def test_the_subject_is_the_current_account_name(client, fake_store):
    account = fake_store.accounts["acct-1"] = MailAccount(id="acct-1", provider="imap", auth_type="imap_password", email_address="me@example.org", display_name="Work")
    add(fake_store, "a")
    add(fake_store, "b", minutes=1, account_id="gone")
    add(fake_store, "c", minutes=2, kind="something_else")

    def subjects():
        return [item["subject"] for item in client.get("/api/v1/notifications").json()["items"]]

    # A kind without a subject and a removed account are neutral, never a stored name or ID.
    assert subjects() == [None, None, "Work"]
    account.display_name = "Office"
    assert subjects() == [None, None, "Office"]
    account.display_name = ""
    assert subjects() == [None, None, "me@example.org"]
    del fake_store.accounts["acct-1"]
    assert subjects() == [None, None, None]
    assert "gone" not in client.get("/api/v1/notifications").text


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
