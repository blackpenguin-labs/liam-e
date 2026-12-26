"""Read-only provider contracts for historical pages."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from db.models.mail_account import MailAccount
from db.models.mail_sync_state import MailSyncState

from api.mail import backfill, connector_mailbox, connectors, providers, service, sync, sync_gmail, sync_graph, sync_imap
from api.mail.sync_types import HistoryRequest
from support.fake_imap import FakeIMAP

pytestmark = pytest.mark.anyio
STAMP = datetime(2026, 12, 1, 12, tzinfo=UTC)
PAGE = HistoryRequest("SENT", int(STAMP.timestamp()) - 60, int(STAMP.timestamp()) + 60, 2, 100)


def account(provider, auth_type="oauth2"):
    return MailAccount(provider=provider, auth_type=auth_type, email_address="owner@example.test")


def http(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))


async def test_gmail_follows_token_at_equal_dates_and_checks_live_labels(monkeypatch):
    queries = []
    monkeypatch.setattr(sync_gmail.mail_message, "known_uids", AsyncMock(return_value={}))

    def respond(req):
        assert req.method == "GET"
        uid = req.url.path.split("/")[-1]
        if uid == "messages":
            queries.append(req.url.params["q"])
            assert req.url.params["maxResults"] == "2"
            if "pageToken" not in req.url.params:
                return httpx.Response(200, json={"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "continue"})
            assert req.url.params["pageToken"] == "continue"
            return httpx.Response(200, json={"messages": [{"id": "c"}, {"id": "d"}]})
        labels = ["TRASH", "SENT"] if uid == "b" else ["SENT", "UNREAD"]
        return httpx.Response(200, json={"id": uid, "labelIds": labels,
                                         "internalDate": 1 if uid == "d" else int(STAMP.timestamp()) * 1000})

    http(monkeypatch, respond)
    first = await sync_gmail.fetch_history(account("google"), PAGE)
    second = await sync_gmail.fetch_history(account("google"), replace(PAGE, cursor=first.cursor))
    assert [(row["provider_uid"], row["folder"]) for row in first.rows + second.rows] == [("a", "SENT"), ("c", "SENT")]
    assert not second.cursor and queries[0] == queries[1] and "in:sent" in queries[0]
    inbox = replace(PAGE, folder="INBOX")
    assert "-in:sent" not in inbox.gmail_query()
    assert inbox.matches_labels(["INBOX", "SENT"])
    assert not PAGE.matches_labels(["INBOX", "SENT"])


@pytest.mark.parametrize(("folder", "path", "field"), [
    ("SENT", "sentitems", "sentDateTime"), ("ARCHIVE", "archive", "receivedDateTime"),
])
async def test_graph_uses_opaque_successor_and_rejects_foreign_links(monkeypatch, folder, path, field):
    link = f"{providers.GRAPH_API}/me/mailFolders/{path}/messages?$skip=2"
    calls = []

    def respond(req):
        calls.append(req.url)
        if len(calls) == 1:
            assert req.url.path.endswith(f"/{path}/messages")
            assert req.url.params["$orderby"] == f"{field} desc"
            assert f"{field} ge " in req.url.params["$filter"]
            return httpx.Response(200, json={"value": [{"id": "a", field: STAMP.isoformat()}], "@odata.nextLink": link})
        assert str(req.url) == link
        return httpx.Response(200, json={"value": [{"id": "b", field: STAMP.isoformat(), "isDraft": True}]})

    http(monkeypatch, respond)
    request = replace(PAGE, folder=folder)
    first = await sync_graph.fetch_history(account("microsoft"), request)
    assert first.rows[0]["folder"] == folder
    second = await sync_graph.fetch_history(account("microsoft"), replace(request, cursor=first.cursor))
    assert not second.rows and not second.cursor
    with pytest.raises(ValueError):
        await sync_graph.fetch_history(account("microsoft"), replace(request, cursor="https://other.example/messages"))
    assert len(calls) == 2


class Mailbox(FakeIMAP):
    def list(self, *args):
        return "OK", [b'(\\Sent) "/" "Out"', b'(\\Archive) "/" "Old"']

    def response(self, name):
        return (name, [b"6"]) if name == "UIDNEXT" else super().response(name)

    def uid(self, command, *args):
        status, data = super().uid(command, *args)
        if command == "fetch":
            header, raw = data[0]
            data[0] = (header + b' INTERNALDATE "01-Dec-2026 12:00:00 +0000"', raw)
        return status, data


@pytest.mark.parametrize(("folder", "mailbox"), [("INBOX", "INBOX"), ("ARCHIVE", "Old"), ("SENT", "Out")])
async def test_imap_descends_below_committed_high_uid_and_checks_generation(folder, mailbox):
    server = Mailbox(range(1, 6), flags={4: r"\Deleted"})
    request = replace(PAGE, folder=folder)
    first = sync_imap._history(server, request, "7:5", "")
    second = sync_imap._history(server, replace(request, cursor=first.cursor), "7:5", "")
    assert ("select", f'"{mailbox}"') in server.commands
    prefix = "" if folder == "INBOX" else "7:"
    assert [row["provider_uid"] for row in first.rows + second.rows] == [prefix + "5", prefix + "3", prefix + "2"]
    assert second.cursor == "7:1"
    assert all("BODY.PEEK" in cmd[-1] for cmd in server.commands if cmd[0] == "fetch")
    assert [cmd[3] for cmd in server.commands if cmd[0] == "search"] == ["1:5", "1:3"]
    if folder == "INBOX":
        with pytest.raises(RuntimeError):
            sync_imap._history(server, request, "8:5", "")
    else:
        assert not sync_imap._history(server, request, "7:5", first.watermark).rows


@pytest.mark.parametrize(("provider", "status"), [("google", 403), ("microsoft", 429), ("imap", None)])
async def test_quota_defers_the_same_page_without_expiring_sign_in(monkeypatch, provider, status):
    owner = account(provider, "imap_password" if provider == "imap" else "oauth2")
    state = MailSyncState(account_id=owner.id, status="ok", cursor="7:5")
    claim = AsyncMock(return_value=state)
    defer = AsyncMock()
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", claim)
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    failed = AsyncMock()
    monkeypatch.setattr(backfill.mail_sync_state, "fail_poll", failed)
    if status:
        def refuse(req):
            return httpx.Response(status, json={"error": {"errors": [{"reason": "quotaExceeded"}]}},
                                  headers={"Retry-After": "900"})
        http(monkeypatch, refuse)
    else:
        server = Mailbox([])
        def refuse_login(*_):
            raise sync_imap.imaplib.IMAP4.error("[OVERQUOTA]")

        server.login = refuse_login
        monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "mail.example"}))
        monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test-only"))
        monkeypatch.setattr(sync_imap.message_access, "known_uids", AsyncMock(return_value={}))
        monkeypatch.setattr(sync_imap.transport, "check_mail_host", AsyncMock())
        monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: server)
        with pytest.raises(RuntimeError) as failure:
            sync_imap._open_inbox(server, owner.email_address, "")
        assert sync._error_code(failure.value) == "provider_error"
    start = datetime.now(UTC)
    await backfill.run_page(owner)
    assert defer.await_args.args[1] >= start + timedelta(seconds=900 if status else 300)
    pending = json.loads(defer.await_args.kwargs["cursor"])["pages"]
    assert list(pending) == (["ARCHIVE", "SENT"] if provider == "microsoft" else ["SENT", "ARCHIVE", "INBOX"])
    assert state.cursor == "7:5" and state.status == "ok" and not state.sign_in_expired and not state.backfill_cursor
    failed.assert_not_awaited()


async def test_imap_skips_the_hundred_live_bodies_and_resumes_below_them(monkeypatch):
    owner = account("imap", "imap_password")
    server = Mailbox(range(1, 106))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "mail.example"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: server)
    known = AsyncMock(return_value={str(uid): str(uid) for uid in range(6, 106)})
    monkeypatch.setattr(sync_imap.message_access, "known_uids", known)
    request = replace(PAGE, folder="INBOX")
    page = await sync_imap.fetch_history(owner, request, "7:105", "")
    assert page.cursor == "7:3"
    await sync_imap.fetch_history(owner, replace(request, cursor=page.cursor), "7:107", "")
    assert known.await_args.kwargs["candidates"] == ["3", "2", "1"]
    assert [cmd[1] for cmd in server.commands if cmd[0] == "fetch"] == ["5", "4", "3", "2"]


async def test_connector_requires_both_proofs_and_exact_member_labels(monkeypatch):
    owner = account("gmail", connectors.CONNECTOR)
    state = MailSyncState(account_id=owner.id, connector_verified=True,
                          connector_cursor=connector_mailbox.encode(("test-only", "anchor", "proof"), "7"))
    tools = []

    async def call(provider, name, args):
        assert connectors.mailbox_credential.get() == "test-only"
        tools.append(name)
        if name == "search_threads":
            assert args["pageToken"] == "page"
            return {"threads": [{"id": "thread"}], "nextPageToken": "more"}
        if args["threadId"] == "anchor":
            return {"id": "anchor", "messages": [{"id": "proof", "sender": owner.email_address, "labelIds": ["SENT"]}]}
        return {"id": "thread", "messages": [
            {"id": str(i), "date": STAMP.isoformat(), "labelIds": [label]}
            for i, label in enumerate(["INBOX", "SENT", "DRAFT", "SPAM"])
        ]}

    monkeypatch.setattr(connectors, "call_read_tool_json", call)
    page = await backfill._fetch(owner, state, backfill.Progress.resume("", owner, STAMP), replace(PAGE, cursor="page"))
    assert [row["provider_uid"] for row in page.rows] == ["1"] and page.cursor == "more"
    assert tools == ["get_thread", "search_threads", "get_thread", "get_thread"]
    assert connectors.mailbox_credential.get() is None


async def test_imap_flag_checks_stay_bounded_and_do_not_retire_unchecked_history(monkeypatch):
    class Server(FakeIMAP):
        def uid(self, command, *args):
            if command == "search":
                return "OK", [b""]
            assert args[1] == "(FLAGS)"
            if ":" in args[0]:
                low, high = map(int, args[0].split(":"))
                ids = range(low, high + 1)
            else:
                ids = args[0].split(",")
            assert len(ids) <= 400
            return "OK", [f"1 (UID {uid} FLAGS ())".encode() for uid in ids]

    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: Server([]))
    known = {str(uid): str(uid) for uid in range(1, 1201)}
    seen = set()
    for poll in range(5):
        changes = sync_imap._fetch("mail.example", 993, "owner@example.test", "", "7:1200", known, {}, 100, 100, poll)
        assert not changes.moved_out and "1200" in changes.read_updates
        seen.update(changes.read_updates)
    assert seen == known.keys()


async def test_imap_metadata_can_follow_the_literal():
    class Trailing(Mailbox):
        def uid(self, command, *args):
            if command == "fetch":
                return "OK", [(b"1 (BODY[] {24}", b"Subject: UID 2 FLAGS ()\r\n\r\n"),
                              b' UID 1 FLAGS (\\Seen) INTERNALDATE "01-Dec-2026 12:00:00 +0000")']
            return super().uid(command, *args)

    page = sync_imap._history(Trailing([1]), PAGE, "7:1", "")
    assert page.rows[0]["provider_uid"] == "7:1" and page.rows[0]["is_read"]


async def test_only_a_refused_listing_can_reset_a_continuation(monkeypatch):
    from api.mail.sync_types import HistoryCursorExpired

    request = replace(PAGE, cursor="page")
    owner = account("google")
    with monkeypatch.context() as patch:
        http(patch, lambda req: httpx.Response(400))
        with pytest.raises(HistoryCursorExpired):
            await sync_gmail.fetch_history(owner, request)

    def respond(req):
        if req.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "a"}]})
        return httpx.Response(400)

    http(monkeypatch, respond)
    monkeypatch.setattr(sync_gmail.mail_message, "known_uids", AsyncMock(return_value={}))
    with pytest.raises(httpx.HTTPStatusError):
        await sync_gmail.fetch_history(owner, request)


async def test_disabled_and_unsupported_accounts_never_take_a_lease(monkeypatch):
    from api.mail.seed_ids import seed_id

    claim = AsyncMock()
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", claim)
    owner = account("google")
    owner.id = seed_id("account", "privat")
    await backfill.run_page(owner)
    await backfill.run_page(account("microsoft", connectors.CONNECTOR))
    placeholder = account("gmail", connectors.CONNECTOR)
    placeholder.email_address = ""
    await backfill.run_page(placeholder)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 0)
    await backfill.run_page(account("google"))
    claim.assert_not_awaited()


async def test_cancelling_imap_page_stops_after_the_current_fetch(monkeypatch):
    import asyncio
    from threading import Event

    started, release, closed = Event(), Event(), Event()

    class SlowMailbox(Mailbox):
        def uid(self, command, *args):
            if command == "fetch":
                started.set()
                assert release.wait(5)
            return super().uid(command, *args)

        def logout(self):
            closed.set()
            return super().logout()

    server = SlowMailbox([1, 2])
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "mail.example"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value=uuid4().hex))
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: server)
    task = asyncio.create_task(sync_imap.fetch_history(account("imap", "imap_password"), PAGE, "7:2", ""))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert await asyncio.to_thread(closed.wait, 2)
    assert [cmd[1] for cmd in server.commands if cmd[0] == "fetch"] == ["2"]


@pytest.mark.parametrize(("span", "days"), [(None, 42), ("30d", 30), ("90d", 90), ("1y", 365), ("5y", 1825), ("all", None)])
async def test_account_span_replaces_the_default_and_resets_only_a_different_window(monkeypatch, span, days):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 42)
    owner = account("google")
    original = backfill.Progress.resume("", owner, STAMP)
    original.pages["INBOX"] = "page"
    owner.backfill_span = span
    current = backfill.Progress.resume(original.encode(), owner, STAMP)
    assert current.days == days
    assert current.since == (int((STAMP - timedelta(days=days)).timestamp()) if days else None)
    assert current.pages["INBOX"] == ("page" if span is None else "")
    current.pages.clear()
    follow_up = backfill.Progress.resume(current.encode(), owner, STAMP + timedelta(minutes=5))
    assert follow_up.since == current.until - 1
    assert list(follow_up.pages) == ["SENT", "ARCHIVE"]


async def test_all_history_omits_provider_lower_bounds(monkeypatch):
    request = replace(PAGE, since=None)
    assert "after:" not in request.gmail_query() and "before:" in request.gmail_query()
    assert request.contains(datetime(1960, 1, 1, tzinfo=UTC))
    assert not request.contains(datetime.fromtimestamp(request.until, UTC))
    server = Mailbox([1])
    assert sync_imap._history(server, request, "7:1", "").rows
    assert "SINCE" not in next(cmd for cmd in server.commands if cmd[0] == "search")

    def respond(req):
        assert req.url.params["$filter"] == "sentDateTime lt 2026-12-01T12:01:00Z"
        return httpx.Response(200, json={"value": []})

    http(monkeypatch, respond)
    await sync_graph.fetch_history(account("microsoft"), request)


async def test_account_patch_preserves_rename_and_rejects_invalid_or_unavailable_choices(client, fake_store, monkeypatch):
    from db.accessors import agent_access

    owner = account("google")
    fake_store.accounts[owner.id] = owner
    base = "/api/v1/mail/accounts"
    url = f"{base}/{owner.id}"
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 42)
    assert client.get(base).json()[0]["backfill"] == {"enabled": True, "span": None, "default_days": 42}
    choice = {"backfill": {"enabled": False, "span": "5y"}}
    for _ in range(2):
        assert client.patch(url, json=choice).json()["backfill"] == {**choice["backfill"], "default_days": 42}
    assert client.patch(url, json={"display_name": "Work"}).json()["backfill"]["span"] == "5y"
    for span in ("31d", "0", 10, True):
        assert client.patch(url, json={"backfill": {"enabled": True, "span": span}}).status_code == 422
    assert not owner.backfill_enabled and owner.backfill_span == "5y"
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    reset = {"backfill": {"enabled": True, "span": None}}
    denied = client.patch(url, json=reset, headers={"x-api-key": uuid4().hex})
    assert denied.status_code == 403 and denied.json()["detail"] == "agent_operation_refused"
    assert not owner.backfill_enabled
    assert client.patch(url, json=reset).json()["display_name"] == "Work"
    assert owner.backfill_span is None and owner.backfill_enabled
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 0)
    assert client.get(base).json()[0]["backfill"]["default_days"] == 0
    owner.provider, owner.auth_type = "gmail", connectors.CONNECTOR
    assert client.get(base).json()[0]["backfill"] is None
    assert client.patch(url, json=choice).status_code == 409
    fake_store.states[owner.id] = MailSyncState(account_id=owner.id, connector_verified=True)
    assert client.patch(url, json=choice).status_code == 409
    fake_store.states[owner.id].connector_cursor = connector_mailbox.encode((uuid4().hex, "anchor", "proof"), "7")
    assert client.patch(url, json=choice).status_code == 200
    assert client.patch(f"{base}/gone", json=choice).status_code == 404
