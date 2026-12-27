"""Read-only provider contracts for historical pages."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from urllib.parse import unquote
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


async def test_connector_check_needs_a_missing_thread_or_a_trash_label_and_keeps_mail_a_thread_answer_omits(monkeypatch):
    from api.mail import sync_connector

    answers = {"broken": {"id": "other", "messages": [{"id": "y"}]}, "empty": {"id": "empty", "messages": []},
               "unlisted": {"id": "unlisted"}, "nameless": {"id": "nameless", "messages": [{"labelIds": ["SENT"]}]}}

    async def call(provider, name, args):
        assert name == "get_thread" and args["messageFormat"] == "MINIMAL"
        if args["threadId"] == "gone":
            raise httpx.HTTPStatusError("", request=httpx.Request("POST", "https://connector.example"), response=httpx.Response(404))
        if args["threadId"] in answers:
            return answers[args["threadId"]]
        return {"id": "thread", "messages": [{"id": "kept", "labelIds": ["SENT"]}, {"id": "trashed", "labelIds": ["SENT", "TRASH"]},
                                             {"id": "unlabelled"}]}

    monkeypatch.setattr(connectors, "call_read_tool_json", call)
    owner = account("gmail", connectors.CONNECTOR)
    # The thread still exists and its answer leaves one indexed mail out. That answer may be a
    # partial member list, so it proves no deletion: the mail keeps its row.
    threads = {"thread": {"kept", "trashed", "unlabelled", "omitted"}, "gone": {"lost"}}
    assert await sync_connector.gone_from(owner, "SENT", threads) == {"trashed", "lost"}
    # Also when the answer lists none of the indexed mails.
    assert await sync_connector.gone_from(owner, "ARCHIVE", {"thread": {"omitted", "other"}}) == set()
    # An answer that is no member list of that thread proves nothing: the check fails and is retried.
    for thread_id in answers:
        with pytest.raises(ValueError):
            await sync_connector.gone_from(owner, "SENT", {thread_id: {"x"}})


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


async def test_listing_whose_continuation_keeps_expiring_backs_off_and_shows_in_the_account_status(monkeypatch):
    from api.mail.state import account_status
    from api.mail.sync_types import HistoryCursorExpired

    owner = account("microsoft")
    state = MailSyncState(account_id=owner.id, status="ok", cursor="delta")
    calls = []
    healed = []

    async def fetch(account, state, progress, request):
        calls.append((request.folder, request.cursor))
        if request.folder == "SENT":
            if not request.cursor:
                return HistoryPage(cursor="second")
            if healed:
                return HistoryPage()
            raise HistoryCursorExpired
        return HistoryPage(cursor=f"page-{len(calls)}")

    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", AsyncMock())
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

    async def until_sent_continues():
        """Run turns until the sent listing asks for its second page; the other folder's pages in between."""
        others = 0
        while True:
            tried = len(calls)
            await backfill.run_page(owner)
            if calls[tried] == ("SENT", "second"):
                return others
            others += calls[tried][0] == "ARCHIVE"
            clock[0] = state.backfill_after

    waits, others = [], []
    for expiry in range(1, 5):
        others.append(await until_sent_continues())
        saved = json.loads(state.backfill_cursor)
        # The listing starts again in its window, later after each expiry.
        assert saved["pages"]["SENT"] == "" and saved["expired"] == {"SENT": expiry}
        waits.append(saved["retry"]["SENT"] - int(clock[0].timestamp()))
        shown = account_status(owner, state, None)
        assert (shown.state, shown.error_code) == (("error", "provider_error") if expiry >= backfill.VISIBLE_FAILURES else ("ok", ""))
        clock[0] = state.backfill_after
    assert waits == [300, 600, 1200, 2400]
    # The first page of the restarted listing went through each time and cleared neither count nor error.
    assert calls.count(("SENT", "")) == 4
    # The other folder kept loading while the restart waited, more pages as the wait grew.
    assert others[1] >= 5 and others[2] > others[1] and others[3] > others[2]
    assert state.status == "ok" and not state.sign_in_expired and not state.last_error
    # Once the listing reaches its end, the count and the standing error are gone.
    healed.append(True)
    await until_sent_continues()
    saved = json.loads(state.backfill_cursor)
    assert "SENT" not in saved["pages"] and not saved["expired"] and not saved["error"]
    assert account_status(owner, state, None).state == "ok"


def test_archive_copy_is_recognized_only_by_a_text_proven_whole_in_the_stored_extraction():
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail
    from db.models.mail_message import IMAP_RETIRED, MailMessage

    headers = "From: Sender <sender@example.test>\r\nSubject: Report\r\nMessage-ID: <report@example.test>\r\n"
    article = "The annual report is attached. " * 40
    raw = (headers + "MIME-Version: 1.0\r\nContent-Type: multipart/alternative; boundary=part\r\n\r\n"
           "--part\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nOpen this mail in your browser.\r\n"
           f"--part\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<style>p {{ margin: 0 }}</style><p>{article}</p>\r\n"
           "--part--\r\n").encode()

    def scanned(mail=raw, *, limit=5000):
        """The mail as the scan reads it from the archive under this ``MAIL_SYNC_MAX_BODY_CHARS``."""
        return {**sync_imap.parse_rfc822(mail, max_body_chars=limit), "folder": "ARCHIVE", "provider_uid": "7:91",
                "internal_date": STAMP, EARLIER_TEXTS: sync_imap.earlier_texts(mail, max_body_chars=limit)}

    seen = scanned()
    text, earlier = seen["body_text"], seen[EARLIER_TEXTS]
    # The current extraction reads the HTML part; the one before it stored the text part only.
    assert text.startswith("The annual report") and earlier == {0: "Open this mail in your browser."}
    assert seen["body_complete"] is True

    def stored(**fields):
        """A row whose text sync stored whole, and recorded as whole."""
        mail = dict(rfc_message_id="<report@example.test>", sender_address="sender@example.test", subject="Report",
                    internal_date=STAMP, body_text=earlier[0], body_version=0, body_complete=True)
        return MailMessage(account_id="account", folder=IMAP_RETIRED, provider_uid="inbox:4:12", **{**mail, **fields})

    def current(body, **fields):
        return stored(body_text=body, body_version=1, **fields)

    copy = {key: value for key, value in seen.items() if key != EARLIER_TEXTS}
    assert _same_mail(stored(), seen, 1)
    # Also without a Message-ID, by the date.
    assert _same_mail(stored(rfc_message_id=""), {**seen, "rfc_message_id": ""}, 1)
    assert not _same_mail(stored(rfc_message_id="", internal_date=STAMP - timedelta(seconds=1)), {**seen, "rfc_message_id": ""}, 1)
    # Message-ID, sender, subject and date agree, the body does not: another mail.
    assert not _same_mail(stored(body_text="Please pay the attached invoice."), seen, 1)
    # Without the text of the stored extraction nothing proves the mail is the same.
    assert not _same_mail(stored(), copy, 1)
    assert not _same_mail(stored(body_version=2), seen, 1)
    # An extraction that kept no text says nothing about the body.
    assert not _same_mail(stored(body_text=""), {**seen, EARLIER_TEXTS: {0: ""}}, 1)
    # The same extraction compares the stored texts themselves.
    assert _same_mail(current(text), copy, 1)
    assert not _same_mail(stored(body_version=1), seen, 1)
    # A common beginning is no evidence, however long: a longer mail can begin like a shorter one.
    assert len(text) > 1100
    assert not _same_mail(current(text + " One more paragraph."), copy, 1) and not _same_mail(current(text[:1100]), copy, 1)

    # Sync stored this mail while MAIL_SYNC_MAX_BODY_CHARS was 1,000 and cut its text there.
    cut = sync_imap.parse_rfc822(raw, max_body_chars=1000)
    assert cut["body_text"] == text[:1000] and cut["body_complete"] is False
    truncated = current(cut["body_text"], body_complete=cut["body_complete"])
    # The limit was raised since, so the stored text is shorter than the limit. Another mail with
    # the same Message-ID, sender, subject and date has, as its whole text, exactly what was kept
    # of the stored one. Nothing proves that the stored text is whole: both mails stay.
    other = scanned((headers + f"Content-Type: text/plain; charset=utf-8\r\n\r\n{text[:1000]}\r\n").encode(), limit=200_000)
    assert other["body_text"] == truncated.body_text and other["body_complete"] is True
    assert not _same_mail(truncated, other, 1)
    # The same mail read again under the raised limit is whole now, and the stored text only starts it.
    assert not _same_mail(truncated, scanned(limit=200_000), 1)
    # A row from before rows recorded whether their text is whole holds no proof either.
    assert not _same_mail(current(text, body_complete=False), copy, 1)
    assert not _same_mail(stored(body_complete=False), seen, 1)
    # Nor does a copy whose text the scan cut, whatever the stored row holds.
    cut_copy = scanned(limit=1000)
    assert cut_copy["body_complete"] is False
    for kept in (text[:1000], text, text[:900]):
        assert not _same_mail(current(kept), cut_copy, 1)
    # A whole text that is exactly as long as the limit is whole, and recorded as that.
    exact = scanned(limit=len(text))
    assert exact["body_text"] == text and exact["body_complete"] is True and _same_mail(current(text), exact, 1)
    assert scanned(limit=len(text) - 1)["body_complete"] is False

    # The text of an earlier extraction is carried only whole.
    assert sync_imap.earlier_texts(raw, max_body_chars=len(earlier[0])) == earlier
    assert sync_imap.earlier_texts(raw, max_body_chars=len(earlier[0]) - 1) == {}
    assert not _same_mail(stored(), scanned(limit=len(earlier[0]) - 1), 1)
    # A stored text that was cut at an earlier, smaller limit only starts the whole one.
    assert not _same_mail(stored(body_text=earlier[0][:20], body_complete=False), seen, 1)

    html = {"id": "a", "body": {"contentType": "html", "content": "<style>p { margin: 0 }</style><p>Dear   customer</p>"}}
    plain = {"id": "b", "body": {"contentType": "text", "content": " Plain "}}
    assert sync_graph.earlier_texts(html, max_body_chars=100) == {0: "p { margin: 0 } Dear customer"}
    assert sync_graph.earlier_texts(plain, max_body_chars=7) == {0: " Plain "} and sync_graph.earlier_texts(plain, max_body_chars=6) == {}
    # Graph: the row says whether the limit cut its text, and an answer without a body proves nothing.
    assert [sync_graph.parse_message(plain, folder="ARCHIVE", max_body_chars=limit)["body_complete"] for limit in (5, 4)] == [True, False]
    assert sync_graph.parse_message({"id": "c"}, folder="ARCHIVE", max_body_chars=100)["body_complete"] is False


NUL, HALF = "\x00", "\ud83d"


def _imap_mail(body, *, kind="plain"):
    raw = ("From: Sender <sender@example.test>\r\nSubject: Invoice\r\nMessage-ID: <invoice@example.test>\r\n"
           f"Date: Tue, 01 Dec 2026 12:00:00 +0000\r\nContent-Type: text/{kind}; charset=utf-8\r\n\r\n{body}").encode()
    return {**sync_imap.parse_rfc822(raw, max_body_chars=1000), "folder": "ARCHIVE", "provider_uid": "7:91"}


def _graph_mail(body, *, kind="text"):
    return sync_graph.parse_message({
        "id": "after", "subject": "Invoice", "internetMessageId": "<invoice@example.test>", "receivedDateTime": STAMP.isoformat(),
        "from": {"emailAddress": {"address": "sender@example.test"}}, "body": {"contentType": kind, "content": body},
    }, folder="ARCHIVE", max_body_chars=1000)


# Raw IMAP bytes cannot carry half a surrogate pair.
@pytest.mark.parametrize(("parse", "removed"), [(_imap_mail, NUL), (_graph_mail, NUL), (_graph_mail, HALF)],
                         ids=["imap-U+0000", "graph-U+0000", "graph-U+D83D"])
def test_a_text_the_cleaning_changed_is_not_proven_whole_and_agrees_with_no_other_text(parse, removed):
    from db.accessors.mail_message import _same_mail
    from db.models.mail_message import MailMessage

    def stored(row):
        """The row sync stored for this mail, left in the archive without the mail's ID there."""
        compared = ("rfc_message_id", "sender_address", "subject", "internal_date", "body_text", "body_complete")
        return MailMessage(account_id="account", folder="ARCHIVE", provider_uid="before", body_version=1,
                           **{key: row[key] for key in compared})

    whole = parse("Pay 100 now")
    assert whole["body_complete"] is True and _same_mail(stored(whole), whole, 1)
    # The index cannot hold the character, so this other mail is stored with the same text.
    for cleaned in (parse(f"Pay 1{removed}00 now"), parse(f"<p>Pay 1{removed}00 now</p>", kind="html")):
        assert cleaned["body_text"] == whole["body_text"] and cleaned["body_complete"] is False
        assert all(cleaned[key] == whole[key] for key in ("rfc_message_id", "sender_address", "subject", "internal_date"))
        # Whichever of the two the index holds, the other one keeps its own row.
        assert not _same_mail(stored(cleaned), whole, 1) and not _same_mail(stored(whole), cleaned, 1)
        assert not _same_mail(stored(cleaned), cleaned, 1)


async def test_pages_carry_the_texts_stored_rows_are_compared_with(monkeypatch):
    from db.accessors.mail_message import EARLIER_TEXTS

    # An IMAP mail outside the inbox is compared with stored rows, a Graph mail in the archive.
    for folder in ("ARCHIVE", "SENT", "INBOX"):
        row = sync_imap._history(Mailbox([1]), replace(PAGE, folder=folder), "7:5", "").rows[0]
        assert (EARLIER_TEXTS in row) == (folder != "INBOX") and row["body_complete"] is True
        # A text the limit cuts is stored as cut, and its earlier extraction is not carried:
        # only a text proven whole is compared.
        cut = sync_imap._history(Mailbox([1]), replace(PAGE, folder=folder, max_body_chars=3), "7:5", "").rows[0]
        assert len(cut["body_text"]) == 3 and cut["body_complete"] is False and not cut.get(EARLIER_TEXTS)

    def respond(req):
        field = "sentDateTime" if "sentitems" in req.url.path else "receivedDateTime"
        return httpx.Response(200, json={"value": [{"id": "a", field: STAMP.isoformat(),
                                                    "body": {"contentType": "html", "content": "<b>Hello</b>"}}]})

    http(monkeypatch, respond)
    for folder in ("ARCHIVE", "SENT"):
        row = (await sync_graph.fetch_history(account("microsoft"), replace(PAGE, folder=folder))).rows[0]
        assert row.get(EARLIER_TEXTS) == ({0: "Hello"} if folder == "ARCHIVE" else None) and row["body_complete"] is True
        cut = (await sync_graph.fetch_history(account("microsoft"), replace(PAGE, folder=folder, max_body_chars=2))).rows[0]
        assert cut["body_text"] == "He" and cut["body_complete"] is False
        assert cut.get(EARLIER_TEXTS) == ({} if folder == "ARCHIVE" else None)


async def test_archive_row_that_only_remembers_its_copy_takes_no_provider_action(monkeypatch):
    from db.accessors import mail_message
    from db.models.mail_message import MailMessage

    from api.mail import action_capabilities, actions
    from api.mail.action_backends import ActionUnsupportedError
    from api.mail.provider_folders import ProviderFolder

    owner = account("microsoft")
    monkeypatch.setattr(action_capabilities, "require_action", AsyncMock())
    monkeypatch.setattr(actions.account_access, "get_account", AsyncMock(return_value=owner))
    row = MailMessage(account_id=owner.id, folder="ARCHIVE", provider_uid=mail_message.SEEN_IN_ARCHIVE + "after")
    for kind in ("trash", "restore", "mark_read", "flag"):
        with pytest.raises(ActionUnsupportedError):
            await actions._apply_action(row, owner, kind)
    with pytest.raises(ActionUnsupportedError):
        await actions.apply_provider_move(row, owner, ProviderFolder(id="folder", name="Bills"))
    with pytest.raises(ActionUnsupportedError):
        await actions.apply_provider_labels(row, "label", add={"Label_1"}, remove=set())

    # An IMAP row that an archive action without COPYUID left in the archive folder never held
    # an ID of that mailbox. With a remembered copy it is found by its Message-ID as before,
    # and never by the remembered UID.
    from db.models.mail_message import IMAP_RETIRED

    from api.mail import action_backends

    imap = account("imap", "imap_password")
    legacy = MailMessage(account_id=imap.id, folder="ARCHIVE", provider_uid=mail_message.SEEN_IN_ARCHIVE + "7:91",
                         rfc_message_id="<kept@example.test>")
    assert not actions._unaddressable(legacy, imap)
    assert actions._unaddressable(MailMessage(account_id=imap.id, folder=IMAP_RETIRED, provider_uid=legacy.provider_uid), imap)
    server = FakeIMAP([44])
    assert action_backends._message_uid(server, legacy) == "44"
    assert server.commands == [("search", None, "HEADER", "Message-ID", '"<kept@example.test>"')]
    with pytest.raises(ActionUnsupportedError):
        action_backends._message_uid(FakeIMAP([44]), MailMessage(account_id=imap.id, folder="ARCHIVE", provider_uid=legacy.provider_uid))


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
    # A day after the last pass, a round also checks the loaded mail, after its pages. A Graph
    # account lists the whole span again as well.
    second.pages.clear()
    third = backfill.Progress.resume(second.encode(), owner, STAMP + backfill.CHECK_INTERVAL)
    assert third.steps() == ["SENT", "ARCHIVE", "check:SENT", "check:ARCHIVE", "sweep:SENT", "sweep:ARCHIVE"]
    third.checked_rows("SENT", [("a", "1", "")], 2)
    third.checked_rows("ARCHIVE", [("a", "1", ""), ("b", "2", "")], 2)
    assert third.checks == {"ARCHIVE": "b"}
    # A stored checkpoint from before these fields still loads.
    old = json.dumps({"days": 30, "since": 1, "until": 2, "pages": {"SENT": "x"}, "watermarks": {}, "next_watermarks": {}})
    assert backfill.Progress.resume(old, owner, STAMP).pages == {"SENT": "x"}


async def test_graph_lists_the_whole_span_again_once_a_day_beside_its_rounds(monkeypatch):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("microsoft")
    day = backfill.SWEEP_INTERVAL
    first = backfill.Progress.resume("", owner, STAMP)
    # The first round lists the whole span itself.
    assert not first.sweeps and first.swept == int(STAMP.timestamp())
    first.pages.clear()
    # A later round lists only the time since the round before: a move leaves a mail's date as it was.
    soon = backfill.Progress.resume(first.encode(), owner, STAMP + timedelta(minutes=10))
    assert not soon.sweeps and soon.window("ARCHIVE") == (first.until - 1, soon.until)
    soon.pages.clear()
    # A day after the first round, a sweep of the whole span begins beside the round's own pages.
    later = STAMP + day
    stamp, span = int(later.timestamp()), int((later - timedelta(days=30)).timestamp())
    swept = backfill.Progress.resume(soon.encode(), owner, later)
    assert swept.sweeps == {"SENT": "", "ARCHIVE": ""} and swept.sweep_window == [span, stamp] and swept.swept == stamp
    assert swept.window("ARCHIVE") == (soon.until - 1, stamp)
    assert swept.steps() == ["SENT", "ARCHIVE", "check:SENT", "check:ARCHIVE", "sweep:SENT", "sweep:ARCHIVE"]
    # Behind the pages, the sweep and the check of loaded mail take turns.
    swept.pages.clear()
    assert [swept.next_step(stamp) for _ in range(4)] == ["check:SENT", "sweep:SENT", "check:ARCHIVE", "sweep:ARCHIVE"]
    swept.swept_page("SENT", HistoryPage())
    swept.swept_page("ARCHIVE", HistoryPage(cursor="next"))
    with pytest.raises(ValueError, match="Repeated"):
        swept.swept_page("ARCHIVE", HistoryPage(cursor="next"))
    # A sweep that is still listing does not hold back the next round, which lists the time
    # since this one. The sweep keeps its window and position, and no second one begins beside it.
    carried = backfill.Progress.resume(swept.encode(), owner, later + timedelta(minutes=5))
    assert carried.pages == {"SENT": "", "ARCHIVE": ""} and carried.window("ARCHIVE") == (stamp - 1, stamp + 300)
    assert carried.sweeps == {"ARCHIVE": "next"} and carried.sweep_window == [span, stamp] and carried.swept == stamp
    # A refused continuation restarts that listing in the sweep's window and waits like a failed step.
    carried.pages.clear()
    carried.restart("sweep:ARCHIVE", stamp + 300)
    assert carried.sweeps == {"ARCHIVE": ""} and carried.expired == {"sweep:ARCHIVE": 1}
    assert carried.retry["sweep:ARCHIVE"] == stamp + 600 and "sweep:ARCHIVE" not in [carried.next_step(stamp + 300) for _ in range(3)]
    kept = backfill.Progress.resume(carried.encode(), owner, later + timedelta(minutes=10))
    assert kept.started == stamp + 600 and kept.expired == {"sweep:ARCHIVE": 1} and kept.sweep_window == [span, stamp]
    kept.swept_page("ARCHIVE", HistoryPage())
    assert not kept.sweeps and not kept.expired
    # The next sweep is due a day after the last one began.
    kept.pages.clear()
    assert not backfill.Progress.resume(kept.encode(), owner, later + day - timedelta(minutes=1)).sweeps
    again = backfill.Progress.resume(kept.encode(), owner, later + day)
    assert again.sweeps == {"SENT": "", "ARCHIVE": ""} and again.sweep_window == [span + 86400, stamp + 86400]
    # A checkpoint from before sweeps existed is swept in its next round.
    old = json.dumps({"days": 30, "since": 1, "until": 2, "pages": {}, "started": 1})
    assert list(backfill.Progress.resume(old, owner, STAMP).sweeps) == ["SENT", "ARCHIVE"]
    # Providers that follow a mail by its ID, or list by UID, need no sweep.
    for other in (account("google"), account("imap", "imap_password")):
        start = backfill.Progress.resume("", other, STAMP)
        start.pages.clear()
        assert not backfill.Progress.resume(start.encode(), other, later).sweeps


async def test_fresh_pages_of_every_round_leave_the_sweep_and_the_check_their_turn(monkeypatch):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("microsoft")
    first = backfill.Progress.resume("", owner, STAMP)
    first.pages.clear()
    saved, ran = first.encode(), []
    # A slow worker reaches the account twice per round, which is as often as a round has fresh
    # pages. A day after the first round a check and a sweep are due.
    for number in range(1, 5):
        now = STAMP + backfill.CHECK_INTERVAL + timedelta(minutes=5) * number
        for _ in range(2):
            progress = backfill.Progress.resume(saved, owner, now)
            step = progress.next_step(int(now.timestamp()))
            ran.append(step)
            if step in progress.pages:
                progress.advance(step, HistoryPage())
            saved = progress.encode()
    # Every second turn belongs to a step behind the pages, and the pages keep the other one.
    assert ran == ["SENT", "check:SENT", "ARCHIVE", "sweep:SENT", "SENT", "check:ARCHIVE", "ARCHIVE", "sweep:ARCHIVE"]
    # A step behind the pages that waits for its retry leaves its turn to a page.
    stamp = int(STAMP.timestamp())
    waiting = backfill.Progress(30, None, stamp, {"SENT": ""}, checks={"SENT": ""}, page_ran=True)
    assert waiting.steps() == ["check:SENT", "SENT"]
    waiting.failed("check:SENT", stamp, "provider_error")
    assert waiting.next_step(stamp) == "SENT" and waiting.next_step(stamp + 300) == "check:SENT"
    assert waiting.next_step(stamp + 300) == "SENT"


@pytest.mark.parametrize(("provider", "turns"), [
    ("microsoft", ["check:SENT", "SENT", "sweep:SENT", "SENT", "check:ARCHIVE", "SENT", "sweep:ARCHIVE", "SENT"]),
    ("google", ["check:SENT", "SENT", "check:ARCHIVE", "SENT", "check:SENT", "SENT", "check:ARCHIVE", "SENT"]),
])
async def test_check_and_sweep_that_are_due_are_queued_before_a_long_listing_continues(monkeypatch, provider, turns):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner, day = account(provider), backfill.CHECK_INTERVAL
    first = backfill.Progress.resume("", owner, STAMP)
    # The listing of the first round is long: every page leaves a continuation, so the round
    # never ends and no later round begins.
    first.pages, first.page_ran = {"SENT": "page-0"}, False
    saved = first.encode()
    # Until a day has passed nothing is due, and the listing just goes on.
    early = backfill.Progress.resume(saved, owner, STAMP + day - timedelta(seconds=30))
    assert early.steps() == ["SENT"] and early.checked == first.checked
    due, ran = STAMP + day, []
    for number in range(1, 9):
        now = due + timedelta(seconds=30) * (number - 1)
        progress = backfill.Progress.resume(saved, owner, now)
        # Still the first round and its listing, with the check (and the Graph sweep) beside it.
        assert progress.started == first.started and progress.window("SENT") == (first.since, first.until)
        step = progress.next_step(int(now.timestamp()))
        ran.append(step)
        if step == "SENT":
            progress.advance("SENT", HistoryPage(cursor=f"page-{number}"))
        saved = progress.encode()
    # The step that became due takes the next turn, before the continuation, and from then on
    # every second one.
    assert ran == turns
    stamp, span = int(due.timestamp()), int((due - timedelta(days=30)).timestamp())
    # The pass began when it was due, once: no second one begins beside it.
    assert progress.checked == stamp and list(progress.checks) == ["SENT", "ARCHIVE"]
    if provider == "microsoft":
        assert progress.swept == stamp and progress.sweep_window == [span, stamp]
    else:
        assert not progress.sweeps
    # A listing whose continuation keeps expiring starts over each time and gets no further:
    # the next pass is queued all the same once the last one has ended and a day has passed.
    progress.checks.clear()
    progress.sweeps.clear()
    progress.restart("SENT", stamp)
    again = due + day
    later = backfill.Progress.resume(progress.encode(), owner, again)
    assert later.started == first.started and later.pages == {"SENT": ""} and later.checked == int(again.timestamp())
    assert later.next_step(int(again.timestamp())) == "check:SENT"


async def test_sweep_step_stores_what_it_finds_and_restarts_only_its_own_listing(monkeypatch):
    from api.mail.sync_types import HistoryCursorExpired

    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("microsoft")
    progress = backfill.Progress.resume("", owner, datetime.now(UTC))
    progress.pages.clear()
    progress.sweeps, progress.sweep_window = {"ARCHIVE": "next"}, [5, 9]
    state = MailSyncState(account_id=owner.id, status="ok", cursor="delta", backfill_cursor=progress.encode())
    rows = [{"folder": "ARCHIVE", "provider_uid": "moved-in"}]
    requests, answers = [], [HistoryCursorExpired(), HistoryPage(rows=rows, cursor="more"), HistoryPage()]
    stored = AsyncMock()

    async def fetch(account, state, progress, request):
        requests.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "insert_history", stored)
    monkeypatch.setattr(backfill.mail_message, "unproven_archive_uids", AsyncMock(return_value=[]))
    monkeypatch.setattr(backfill, "_fetch", fetch)
    await backfill.run_page(owner)
    # The refused continuation stores nothing and starts the sweep's listing again, after a wait.
    saved = backfill.Progress.load(state.backfill_cursor)
    assert saved.sweeps == {"ARCHIVE": ""} and saved.expired == {"sweep:ARCHIVE": 1} and not saved.pages
    stored.assert_not_awaited()
    saved.retry.clear()
    state.backfill_cursor = saved.encode()
    await backfill.run_page(owner)
    assert backfill.Progress.load(state.backfill_cursor).sweeps == {"ARCHIVE": "more"}
    await backfill.run_page(owner)
    saved = backfill.Progress.load(state.backfill_cursor)
    assert not saved.sweeps and not saved.expired and not saved.steps()
    # Every request is a sweep of the sweep's own window, from where the listing stood.
    assert [(request.folder, request.since, request.until, request.cursor, request.sweep) for request in requests] == [
        ("ARCHIVE", 5, 9, "next", True), ("ARCHIVE", 5, 9, "", True), ("ARCHIVE", 5, 9, "more", True)]
    assert [call.args[2] for call in stored.await_args_list] == [rows, []]


async def test_graph_sweep_lists_ids_and_reads_only_mail_the_index_does_not_hold(monkeypatch):
    held = AsyncMock(return_value={"held"})
    monkeypatch.setattr(sync_graph.message_access, "held_uids", held)
    calls = []

    def respond(req):
        calls.append(req.url)
        uid = req.url.path.split("/")[-1]
        if uid == "messages":
            # The listing asks for no content.
            assert req.url.params["$select"] == "id,isDraft,receivedDateTime" and "$expand" not in req.url.params
            assert "receivedDateTime ge " in req.url.params["$filter"]
            return httpx.Response(200, json={"value": [{"id": "held"}, {"id": "moved-in"}, {"id": "left"},
                                                       {"id": "draft", "isDraft": True}]})
        assert "/mailFolders/archive/messages/" in req.url.path and "body" in req.url.params["$select"]
        if uid == "left":
            return httpx.Response(404)
        return httpx.Response(200, json={"id": uid, "receivedDateTime": STAMP.isoformat(), "subject": "Moved in",
                                         "body": {"contentType": "text", "content": "Hello"}})

    owner = account("microsoft")
    with monkeypatch.context() as patch:
        http(patch, respond)
        page = await sync_graph.fetch_history(owner, replace(PAGE, folder="ARCHIVE", limit=4, sweep=True))
    # The mail that entered the archive with its old date is read in full, with the texts an
    # archive copy is compared by. The held one costs no request, the one that left none of ours.
    assert [(row["provider_uid"], row["folder"], row["body_text"]) for row in page.rows] == [("moved-in", "ARCHIVE", "Hello")]
    assert sync_graph.message_access.EARLIER_TEXTS in page.rows[0]
    held.assert_awaited_once_with(owner.id, ["held", "moved-in", "left"])
    assert [url.path.split("/")[-1] for url in calls] == ["messages", "moved-in", "left"]
    # A failing read fails the page, which is retried.
    http(monkeypatch, lambda req: httpx.Response(200, json={"value": [{"id": "x"}]}) if req.url.path.endswith("/messages")
         else httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):
        await sync_graph.fetch_history(owner, replace(PAGE, folder="ARCHIVE", sweep=True))


NO_ID = object()
# Values a listing can carry where a Graph message ID belongs. None of them names a mail.
INVALID_GRAPH_IDS = {
    "U+0000": f"hidden{NUL}id", "U+D83D": f"hidden{HALF}id", "path": "../hidden", "dots": "..", "space": "hidden id",
    "line-break": "hidden\n", "empty": "", "number": 7, "null": None, "list": ["hidden"], "missing": NO_ID,
    "too-long": "hidden" + "A" * 1024,
}


@pytest.mark.parametrize("sweep", [True, False], ids=["sweep", "listing"])
@pytest.mark.parametrize("invalid", INVALID_GRAPH_IDS.values(), ids=INVALID_GRAPH_IDS)
async def test_graph_history_page_goes_on_after_a_listed_id_that_is_no_graph_id(monkeypatch, caplog, invalid, sweep):
    held = AsyncMock(return_value=set())
    monkeypatch.setattr(sync_graph.message_access, "held_uids", held)
    # A real Graph ID uses the URL-safe alphabet with padding; an EWS-style one "+" and "/".
    valid = ["AAMkAGI2_valid-1=", "AAMkAGI2+valid/2=="]
    mail = {"receivedDateTime": STAMP.isoformat(), "subject": "Kept", "body": {"contentType": "text", "content": "Hello"}}
    asked = []

    def respond(req):
        # The last path segment as it was sent: an ID is one segment, whatever it holds.
        uid = unquote(req.url.raw_path.decode().partition("?")[0].rpartition("/")[2])
        if uid == "messages" and "$filter" in req.url.params:
            entries = [mail | ({} if invalid is NO_ID else {"id": invalid}), *(mail | {"id": uid} for uid in valid)]
            # As a response carries them: json.dumps writes half a surrogate pair as an escape.
            return httpx.Response(200, content=json.dumps({"value": entries}), headers={"Content-Type": "application/json"})
        asked.append(uid)
        return httpx.Response(200, json=mail | {"id": uid}) if uid in valid else httpx.Response(400)

    http(monkeypatch, respond)
    owner = account("microsoft")
    with caplog.at_level("WARNING"):
        page = await sync_graph.fetch_history(owner, replace(PAGE, folder="ARCHIVE", limit=3, sweep=sweep))
    # Only the entry without a Graph ID is left out. The mails listed after it are loaded.
    assert [(row["provider_uid"], row["body_text"]) for row in page.rows] == [(uid, "Hello") for uid in valid]
    assert "no valid message ID (1)" in caplog.text and "hidden" not in caplog.text
    if sweep:
        # No query binds the value and no request asks for it.
        held.assert_awaited_once_with(owner.id, valid)
        assert asked == valid
    else:
        held.assert_not_awaited()
        assert not asked


async def test_graph_archive_page_asks_graph_which_stored_ids_are_gone_before_it_is_stored(monkeypatch):
    owner = account("microsoft")
    state = MailSyncState(account_id=owner.id, status="ok", cursor="delta")
    rows = [{"folder": "ARCHIVE", "provider_uid": "after"}]
    stored = AsyncMock()
    # As the accessor answers: the stored rows an archive copy of the page may belong to.
    unproven = AsyncMock(side_effect=lambda account_id, page_rows, **options: ["before", "works"] if page_rows else [])
    gone = AsyncMock(return_value={"before"})
    pages = {"SENT": HistoryPage(), "ARCHIVE": HistoryPage(rows=rows)}

    async def fetch(account, state, progress, request):
        return pages[request.folder]

    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "insert_history", stored)
    monkeypatch.setattr(backfill.mail_message, "unproven_archive_uids", unproven)
    monkeypatch.setattr(sync_graph, "gone_from", gone)
    monkeypatch.setattr(backfill, "_fetch", fetch)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    await backfill.run_page(owner)
    await backfill.run_page(owner)
    gone.assert_awaited_once_with(owner, "ARCHIVE", ["before", "works"])
    assert [call.kwargs["dead"] for call in stored.await_args_list] == [set(), {"before"}]
    assert not any(call.kwargs["imap"] for call in stored.await_args_list)
    unproven.assert_awaited_with(owner.id, rows, body_version=backfill.BODY_VERSION)
    # No stored row in question: no request. And only Graph renumbers a moved mail.
    unproven.side_effect, unproven.return_value = None, []
    assert await backfill._dead_archive_uids(owner, pages["ARCHIVE"]) == set()
    unproven.reset_mock()
    assert await backfill._dead_archive_uids(account("google"), pages["ARCHIVE"]) == set()
    unproven.assert_not_awaited()
    gone.assert_awaited_once()
    # A failed question fails the page: nothing is stored, and the page is read again.
    unproven.return_value = ["before"]
    gone.side_effect = httpx.ConnectError("")
    progress = backfill.Progress.resume("", owner, datetime.now(UTC))
    progress.pages = {"ARCHIVE": ""}
    state.backfill_cursor = progress.encode()
    defer = AsyncMock()
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    await backfill.run_page(owner)
    assert stored.await_count == 2 and json.loads(defer.await_args.kwargs["cursor"])["failures"] == {"ARCHIVE": 1}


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
