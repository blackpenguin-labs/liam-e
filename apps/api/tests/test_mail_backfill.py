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
from api.mail.sync_types import HistoryPage, HistoryRequest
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


async def test_imap_checks_older_inbox_mail_within_the_documented_polls(monkeypatch):
    gone: set[int] = set()

    class Server(FakeIMAP):
        def uid(self, command, *args):
            if command == "search":
                return "OK", [b""]
            assert args[1] == "(FLAGS)"
            if ":" in args[0]:
                low, high = map(int, args[0].split(":"))
                ids = range(low, high + 1)
            else:
                ids = [int(uid) for uid in args[0].split(",")]
                assert len(ids) <= 400
            return "OK", [f"1 (UID {uid} FLAGS ())".encode() for uid in ids if uid not in gone]

    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: Server([]))

    def poll(count, number):
        known = {str(uid): str(uid) for uid in range(1, count + 1)}
        return sync_imap._fetch("mail.example", 993, "owner@example.test", "", f"7:{count}", known, {}, 100, 100, number)

    # Up to 2,200 indexed inbox mails: the next poll sees an old mail deleted elsewhere.
    gone.add(3)
    for number in range(3):
        changes = poll(2200, number)
        assert changes.moved_out == ["3"] and len(changes.read_updates) == 2199
    # A larger inbox: the newest mail on every poll, all of it within FLAG_ROTATION_POLLS polls.
    gone.clear()
    gone.update({7, 19990})
    seen, found = set(), set()
    for number in range(sync_imap.FLAG_ROTATION_POLLS):
        changes = poll(20000, 41 + number)
        assert "19990" in changes.moved_out and "20000" in changes.read_updates
        assert len(changes.read_updates) <= 200 + 3300
        seen.update(changes.read_updates)
        found.update(changes.moved_out)
    # Every mail was checked, and none outside the checked ranges was retired.
    assert seen == {str(uid) for uid in range(1, 20001)} - {"7", "19990"}
    assert found == {"7", "19990"}


class Transaction:
    """Stands for the publishing transaction: no session, the given sync state."""

    def __init__(self, state):
        self.state = state

    async def __aenter__(self):
        return None, self.state

    async def __aexit__(self, *error):
        return False


async def test_imap_page_names_its_generation_and_reports_expunged_loaded_mail():
    server = Mailbox([1, 2, 4])
    assert sync_imap._history(server, PAGE, "7:5", "").generation == "7"
    assert not sync_imap._history(server, replace(PAGE, folder="INBOX"), "7:5", "").generation

    class Folders(FakeIMAP):
        list = Mailbox.list

    server = Folders([1, 2, 4], flags={2: r"\Deleted"})
    # Only an expunged UID of the live generation is gone. A flagged one still exists.
    assert sync_imap._gone(server, "SENT", ["7:1", "7:2", "7:3", "7:4", "6:3", "12", "inbox:7:3"]) == {"7:3"}
    assert server.commands == [("select", '"Out"'), ("fetch", "1:4", "(FLAGS)")]

    class NoSent(FakeIMAP):
        def list(self, *args):
            return "OK", [b'(\\Archive) "/" "Old"']

    assert sync_imap._gone(NoSent([]), "SENT", ["7:1"]) == set()


async def test_gmail_and_graph_report_only_proven_deletions_without_reading_content(monkeypatch):
    requests = []

    def gmail(req):
        requests.append(req.url)
        uid = req.url.path.split("/")[-1]
        assert req.url.params["format"] == "minimal"
        if uid == "deleted":
            return httpx.Response(404)
        return httpx.Response(200, json={"id": uid, "labelIds": {"trashed": ["TRASH", "SENT"], "spam": ["SPAM"]}.get(uid, ["SENT"])})

    with monkeypatch.context() as patch:
        http(patch, gmail)
        ids = ["kept", "deleted", "trashed", "spam"]
        assert await sync_gmail.gone_from(account("google"), "SENT", ids) == {"deleted", "trashed", "spam"}
        assert len(requests) == 4

    def graph(req):
        assert req.url.params["$select"] == "id" and "/mailFolders/sentitems/messages/" in req.url.path
        uid = req.url.path.split("/")[-1]
        if uid in ("moved", "unreadable"):
            return httpx.Response(404 if uid == "moved" else 400)
        return httpx.Response(200, json={"id": uid})

    with monkeypatch.context() as patch:
        http(patch, graph)
        assert await sync_graph.gone_from(account("microsoft"), "SENT", ["kept", "moved", "unreadable"]) == {"moved"}
    # A provider error proves nothing: the whole check fails and is retried.
    http(monkeypatch, lambda req: httpx.Response(404 if req.url.path.endswith("/a") else 503))
    with pytest.raises(httpx.HTTPStatusError):
        await sync_graph.gone_from(account("microsoft"), "ARCHIVE", ["a", "b"])
    with pytest.raises(httpx.HTTPStatusError):
        await sync_gmail.gone_from(account("google"), "ARCHIVE", ["b"])


async def test_connector_check_needs_a_missing_thread_or_a_trash_label(monkeypatch):
    from api.mail import sync_connector

    async def call(provider, name, args):
        assert name == "get_thread" and args["messageFormat"] == "MINIMAL"
        if args["threadId"] == "gone":
            raise httpx.HTTPStatusError("", request=httpx.Request("POST", "https://connector.example"), response=httpx.Response(404))
        if args["threadId"] == "broken":
            return {"id": "other"}
        return {"id": "thread", "messages": [{"id": "kept", "labelIds": ["SENT"]}, {"id": "trashed", "labelIds": ["SENT", "TRASH"]},
                                             {"id": "unlabelled"}]}

    monkeypatch.setattr(connectors, "call_read_tool_json", call)
    owner = account("gmail", connectors.CONNECTOR)
    threads = {"thread": {"kept", "trashed", "unlabelled", "unlisted"}, "gone": {"lost"}}
    assert await sync_connector.gone_from(owner, "SENT", threads) == {"trashed", "lost"}
    with pytest.raises(ValueError):
        await sync_connector.gone_from(owner, "SENT", {"broken": {"x"}})


async def test_failing_step_backs_off_while_the_others_go_on_and_shows_in_the_account_status(monkeypatch):
    from api.mail.state import account_status

    owner = account("microsoft")
    state = MailSyncState(account_id=owner.id, status="ok", cursor="delta")
    saved = []

    async def defer(previous, until, *, cursor=None):
        saved.append(until)
        if cursor is not None:
            state.backfill_cursor = cursor

    calls = []

    async def fetch(account, state, progress, request):
        calls.append(request.folder)
        if request.folder == "SENT":
            raise httpx.ConnectError("")
        return HistoryPage(cursor=f"page-{len(calls)}")

    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "insert_history", AsyncMock())
    monkeypatch.setattr(backfill, "_fetch", fetch)
    monkeypatch.setattr(backfill.mail_env, "mail_sync_interval_minutes", 24 * 60)
    clock = [STAMP]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(backfill, "datetime", Clock)
    waits, others = [], []
    while len(waits) < 4:
        tried = len(calls)
        await backfill.run_page(owner)
        if calls[tried] == "ARCHIVE":
            # Its own page went through; the worker is due again after the page delay.
            clock[0] = state.backfill_after
            continue
        waits.append(json.loads(state.backfill_cursor)["retry"]["SENT"] - int(clock[0].timestamp()))
        others.append(calls.count("ARCHIVE"))
        shown = account_status(owner, state, None)
        assert (shown.state, shown.error_code) == (("error", "unreachable") if len(waits) >= backfill.VISIBLE_FAILURES else ("ok", ""))
        # The account's import pauses five minutes. The failed page itself waits longer each time.
        assert saved[-1] == clock[0] + backfill.RETRY_DELAY
        clock[0] = saved[-1]
    assert waits == [300, 600, 1200, 2400]
    # The other folder loaded a page on every turn in between, more of them as the wait grew.
    assert others[0] == 0 and others[1] >= 1 and others[2] - others[1] >= 10 and others[3] - others[2] >= 30
    assert state.status == "ok" and not state.sign_in_expired and not state.last_error
    progress = backfill.Progress.load(state.backfill_cursor)
    # The wait never grows beyond the limit, and a page that goes through clears the standing error.
    for _ in range(20):
        progress.failed("SENT", 0, "unreachable")
    assert progress.retry["SENT"] == backfill.RETRY_DELAY_MAX.total_seconds()
    progress.succeeded("SENT")
    assert not progress.error and "SENT" not in progress.retry
    # Switching the import off hides its error.
    owner.backfill_enabled = False
    assert account_status(owner, state, None).state == "ok"


async def test_round_goes_on_without_a_stuck_listing_and_catches_up_once_it_recovers(monkeypatch):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("microsoft")
    first = backfill.Progress.resume("", owner, STAMP)
    assert list(first.pages) == ["SENT", "ARCHIVE"] and not first.checks
    stamp = int(STAMP.timestamp())
    first.pages = {"SENT": "page"}
    for _ in range(2):
        first.failed("SENT", stamp, "provider_error")
    # Within the round interval the stuck listing only waits.
    waiting = backfill.Progress.resume(first.encode(), owner, STAMP + timedelta(minutes=1))
    assert waiting.pages == {"SENT": "page"} and waiting.next_step(stamp + 60) is None
    assert waiting.wake(stamp + 60) == stamp + 300
    # Then the next round loads the other folder, and the stuck listing keeps its window and place.
    later = STAMP + timedelta(minutes=5)
    second = backfill.Progress.resume(first.encode(), owner, later)
    assert second.pages == {"ARCHIVE": "", "SENT": "page"} and second.window("SENT") == (first.since, first.until)
    assert second.window("ARCHIVE") == (first.until - 1, int(later.timestamp())) and second.failures == {"SENT": 2}
    second.advance("SENT", HistoryPage(), catch_up=True)
    # Its own window ended at the first round, so it lists the time since then before it is done.
    assert second.pages["SENT"] == "" and second.window("SENT") == (first.until - 1, second.until)
    second.advance("SENT", HistoryPage(), catch_up=True)
    assert "SENT" not in second.pages and not second.windows
    # A day after the last pass, a round also checks the loaded mail, after its pages.
    second.pages.clear()
    third = backfill.Progress.resume(second.encode(), owner, STAMP + backfill.CHECK_INTERVAL)
    assert third.steps() == ["SENT", "ARCHIVE", "check:SENT", "check:ARCHIVE"]
    third.checked_rows("SENT", [("a", "1", "")], 2)
    third.checked_rows("ARCHIVE", [("a", "1", ""), ("b", "2", "")], 2)
    assert third.checks == {"ARCHIVE": "b"}
    # A stored checkpoint from before these fields still loads.
    old = json.dumps({"days": 30, "since": 1, "until": 2, "pages": {"SENT": "x"}, "watermarks": {}, "next_watermarks": {}})
    assert backfill.Progress.resume(old, owner, STAMP).pages == {"SENT": "x"}


async def test_check_step_removes_only_what_the_provider_proves_gone(monkeypatch):
    owner = account("google")
    progress = backfill.Progress.resume("", owner, datetime.now(UTC))
    progress.pages.clear()
    progress.checks = {"SENT": "", "ARCHIVE": ""}
    state = MailSyncState(account_id=owner.id, status="ok", cursor="live", backfill_cursor=progress.encode())
    rows = {"SENT": [("m1", "kept", ""), ("m2", "deleted", "")], "ARCHIVE": []}
    loaded, dropped = [], []

    async def loaded_rows(account_id, folder, *, after, limit):
        loaded.append((folder, after, limit))
        return rows[folder]

    async def drop_gone(session, account_id, folders, uids):
        dropped.append((folders, set(uids)))

    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "loaded_rows", loaded_rows)
    monkeypatch.setattr(backfill.mail_message, "drop_gone", drop_gone)
    monkeypatch.setattr(sync_gmail, "gone_from", AsyncMock(return_value={"deleted"}))
    await backfill.run_page(owner)
    await backfill.run_page(owner)
    assert loaded == [("SENT", "", backfill.CHECK_ROWS), ("ARCHIVE", "", backfill.CHECK_ROWS)]
    assert dropped == [(["SENT"], {"deleted"}), (["ARCHIVE"], set())]
    sync_gmail.gone_from.assert_awaited_once_with(owner, "SENT", ["kept", "deleted"])
    assert not json.loads(state.backfill_cursor)["checks"]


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
