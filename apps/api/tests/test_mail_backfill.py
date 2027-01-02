"""Read-only provider contracts for historical pages."""

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from urllib.parse import unquote
from uuid import uuid4

import httpx
import pytest
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from db.models.mail_sync_state import MailSyncState

from api.mail import backfill, connector_mailbox, connectors, providers, service, sync, sync_gmail, sync_graph, sync_imap
from api.mail.sync_types import HistoryPage, HistoryRequest
from api.notifications import triggers
from support.fake_imap import FakeIMAP

pytestmark = pytest.mark.anyio
STAMP = datetime(2026, 12, 1, 12, tzinfo=UTC)
IMPORTS = ["IMPORTED_SPAM", "IMPORTED_TRASH"]
CHECKED = ["SENT", "ARCHIVE", *IMPORTS]
GRAPH_PAGES = ["SENT", "ARCHIVE", "folders:", *IMPORTS]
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
    ("IMPORTED_SPAM", "junkemail", "receivedDateTime"), ("IMPORTED_TRASH", "deleteditems", "receivedDateTime"),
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
        return "OK", [b'(\\Sent) "/" "Out"', b'(\\Archive) "/" "Old"', b'(\\Junk) "/" "Bad"', b'(\\Trash) "/" "Removed"']

    def response(self, name):
        return (name, [b"6"]) if name == "UIDNEXT" else super().response(name)

    def uid(self, command, *args):
        status, data = super().uid(command, *args)
        if command == "fetch" and data and isinstance(data[0], tuple):
            header, raw = data[0]
            data[0] = (header + b' INTERNALDATE "01-Dec-2026 12:00:00 +0000"', raw)
        return status, data


@pytest.mark.parametrize(("folder", "mailbox"), [("INBOX", "INBOX"), ("ARCHIVE", "Old"), ("SENT", "Out"),
                                                    ("IMPORTED_SPAM", "Bad"), ("IMPORTED_TRASH", "Removed")])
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
    assert list(pending) == {
        "microsoft": ["ARCHIVE", "folders:", *IMPORTS, "SENT"],
        "imap": [*GRAPH_PAGES, "INBOX"],
        "google": [*CHECKED, "INBOX"],
    }[provider]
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


class Flagless(FakeIMAP):
    """Answers a FLAGS range read with ``items`` in place of the items of the UIDs it names by
    their position, or with ``refusal``."""

    list = Mailbox.list
    items: dict = {}
    refusal = None

    def uid(self, command, *args):
        status, data = super().uid(command, *args)
        if command == "fetch" and args[1] == "(FLAGS)":
            if isinstance(self.refusal, Exception):
                raise self.refusal
            if self.refusal is not None:
                return "NO", [self.refusal]
            data = [self.items.get(position, item) for position, item in enumerate(data)]
        return status, data


LOADED = ["7:1", "7:2", "7:3", "7:4"]


async def test_imap_check_keeps_a_mail_whose_answer_has_no_flags_and_reports_the_expunged_one(caplog):
    class Server(Flagless):
        # The item of UID 2 comes without its FLAGS.
        items = {1: b"2 (UID 2)"}

    server = Server([1, 2, 4])
    with caplog.at_level("WARNING"):
        # The item names its UID, so that mail exists and keeps its row. The UID the answer
        # does not name is expunged.
        assert sync_imap._gone(server, "SENT", LOADED) == {"7:3"}
    assert server.commands == [("select", '"Out"'), ("fetch", "1:4", "(FLAGS)")] and not caplog.text


@pytest.mark.parametrize("item", [b"2 (FLAGS (\\Seen))", b"2 ()", b"hidden"], ids=["flags-only", "empty", "text"])
async def test_imap_check_proves_no_mail_gone_from_an_answer_with_an_item_that_names_no_uid(caplog, item):
    class Server(Flagless):
        items = {1: item}

    with caplog.at_level("WARNING"):
        # The item stands for a mail the answer does not place, and a UID missing from the
        # answer may be that mail: 2 exists here, and nothing tells it from the expunged 3.
        assert sync_imap._gone(Server([1, 2, 4]), "SENT", LOADED) == set()
    assert "items that name no UID proves no mail gone (1)" in caplog.text and "hidden" not in caplog.text


def _imap_check_step(monkeypatch, server):
    """One turn of the check of the loaded sent mail of an IMAP account against ``server``."""
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("imap", "imap_password")
    progress = backfill.Progress.resume("", owner, datetime.now(UTC))
    progress.pages.clear()
    progress.checks = {"SENT": ""}
    state = MailSyncState(account_id=owner.id, status="ok", cursor="7:5", backfill_cursor=progress.encode())
    dropped = []

    async def drop_gone(session, account_id, folders, uids):
        dropped.append((folders, set(uids)))

    defer = AsyncMock()
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "mail.example"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: server)
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "loaded_rows",
                        AsyncMock(return_value=[(f"m{number}", uid, "") for number, uid in enumerate(LOADED)]))
    monkeypatch.setattr(backfill.mail_message, "drop_gone", drop_gone)
    return owner, state, dropped, defer


@pytest.mark.parametrize(("item", "gone"), [(b"2 (UID 2)", {"7:3"}), (b"2 (FLAGS ())", set())], ids=["no-flags", "no-uid"])
async def test_imap_check_step_goes_through_after_an_item_it_cannot_use(monkeypatch, caplog, item, gone):
    class Server(Flagless):
        items = {1: item}

    owner, state, dropped, defer = _imap_check_step(monkeypatch, Server([1, 2, 4]))
    with caplog.at_level("WARNING"):
        await backfill.run_page(owner)
    # The row of the mail without flags stays and the expunged mail is removed. From an answer
    # that does not place one of its items, nothing is removed.
    assert dropped == [(["SENT"], gone)]
    # Either way the check went through and is stored as done: it does not start again at the same row.
    saved = backfill.Progress.load(state.backfill_cursor)
    assert not saved.checks and not saved.failures and not saved.retry and not saved.error
    defer.assert_not_awaited()
    assert "deferred" not in caplog.text


@pytest.mark.parametrize("refusal", [b"[UNAVAILABLE] Temporary failure", sync_imap.imaplib.IMAP4.abort("socket error: EOF"),
                                     sync_imap.imaplib.IMAP4.error("UID command error: BAD"), ConnectionResetError()],
                         ids=["no", "abort", "bad", "connection"])
async def test_imap_check_step_fails_when_the_server_refuses_the_range_read(monkeypatch, refusal):
    class Server(Flagless):
        pass

    server = Server([1, 2, 4])
    server.refusal = refusal
    owner, state, dropped, defer = _imap_check_step(monkeypatch, server)
    await backfill.run_page(owner)
    # Nothing is removed, and the check stays where it was, to be asked again.
    saved = backfill.Progress.load(defer.await_args.kwargs["cursor"])
    assert not dropped and saved.checks == {"SENT": ""} and saved.failures == {"check:SENT": 1}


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


def _status_error(status):
    """What a connector call raises for an HTTP status, as ``raise_for_status`` does."""
    return httpx.HTTPStatusError("", request=httpx.Request("POST", "https://connector.example"),
                                 response=httpx.Response(status, headers={"Retry-After": "60"}))


def _failure_name(failure):
    if isinstance(failure, httpx.HTTPStatusError):
        return f"status-{failure.response.status_code}"
    return type(failure).__name__ if isinstance(failure, Exception) else str(failure)


async def test_connector_check_needs_a_missing_thread_or_a_trash_label_and_keeps_mail_a_thread_answer_omits(monkeypatch, caplog):
    from api.mail import sync_connector

    answers = {"broken": {"id": "other", "messages": [{"id": "x", "labelIds": ["TRASH"]}]}, "empty": {"id": "empty", "messages": []},
               "unlisted": {"id": "unlisted"}, "text": "hidden"}

    async def call(provider, name, args):
        assert name == "get_thread" and args["messageFormat"] == "MINIMAL"
        if args["threadId"] == "gone":
            raise _status_error(404)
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
    # An answer that is no member list of that thread says nothing about its mails: they keep
    # their rows, and the threads after it still count.
    with caplog.at_level("WARNING"):
        assert await sync_connector.gone_from(owner, "SENT", {**{thread_id: {"x"} for thread_id in answers}, **threads}) \
            == {"trashed", "lost"}
    assert "without a usable answer proves nothing (ValueError, ValueError, ValueError, ValueError)" in caplog.text
    assert "hidden" not in caplog.text


# A failure that concerns the whole account, as a connector call raises it: the sign-in, a rate
# limit, a server error, a request without an answer, the pause after a rate limit, and a text
# where the connector owes JSON, which is how it words a missing permission.
def _connector_account_failures():
    from api.mail import connector_throttle

    return [*(_status_error(status) for status in (401, 403, 408, 429, 500, 503)), httpx.ConnectError(""), httpx.ReadTimeout(""),
            connector_throttle.RateLimited(), json.JSONDecodeError("Expecting value", "hidden", 0)]


def _refusing_connector(monkeypatch, owner, refusal, asked):
    """The connector answers the mailbox proof of ``owner``, raises ``refusal`` for the thread
    "refused" and lists one mail in the trash for every other thread."""

    async def call(provider, name, args):
        assert name == "get_thread"
        if args["threadId"] == "anchor":
            return {"id": "anchor", "messages": [{"id": "proof", "sender": owner.email_address, "labelIds": ["SENT"]}]}
        assert args["messageFormat"] == "MINIMAL"
        asked.append(args["threadId"])
        if args["threadId"] == "refused":
            raise refusal
        return {"id": args["threadId"], "messages": [{"id": "trashed", "labelIds": ["SENT", "TRASH"]}]}

    monkeypatch.setattr(connectors, "call_read_tool_json", call)


@pytest.mark.parametrize("status", [400, 410, 422])
async def test_connector_check_goes_on_after_a_thread_the_connector_refuses(monkeypatch, caplog, status):
    from api.mail import sync_connector

    owner, asked = account("gmail", connectors.CONNECTOR), []
    _refusing_connector(monkeypatch, owner, _status_error(status), asked)
    with caplog.at_level("WARNING"):
        # Nothing is known about the mails of the refused thread, so they keep their rows. The
        # thread after it is still read, and the mail it lists in the trash is reported.
        assert await sync_connector.gone_from(owner, "SENT", {"refused": {"unknown", "other"}, "later": {"trashed"}}) == {"trashed"}
    assert asked == ["refused", "later"]
    assert f"without a usable answer proves nothing (HTTPStatusError {status})" in caplog.text


@pytest.mark.parametrize("failure", _connector_account_failures(), ids=_failure_name)
async def test_connector_check_stops_at_a_failure_that_concerns_the_whole_account(monkeypatch, failure):
    from api.mail import sync_connector

    owner, asked = account("gmail", connectors.CONNECTOR), []
    _refusing_connector(monkeypatch, owner, failure, asked)
    with pytest.raises(type(failure)):
        await sync_connector.gone_from(owner, "SENT", {"refused": {"unknown"}, "later": {"trashed"}})
    # The check fails as a whole and is retried: the next thread would fail the same way.
    assert asked == ["refused"]


async def test_connector_check_step_keeps_the_rows_of_a_refused_thread_removes_the_proven_one_and_moves_on(monkeypatch, caplog):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner, asked = account("gmail", connectors.CONNECTOR), []
    progress = backfill.Progress.resume("", owner, datetime.now(UTC))
    progress.pages.clear()
    progress.checks = {"SENT": ""}
    state = MailSyncState(account_id=owner.id, status="ok", connector_verified=True, backfill_cursor=progress.encode(),
                          connector_cursor=connector_mailbox.encode(("test-only", "anchor", "proof"), "7"))
    # The connector rejects the ID of the first stored thread with 400. The thread after it
    # lists a mail in the trash.
    _refusing_connector(monkeypatch, owner, _status_error(400), asked)
    rows = [("m1", "unknown", "refused"), ("m2", "other", "refused"), ("m3", "trashed", "later")]
    dropped = []

    async def drop_gone(session, account_id, folders, uids):
        dropped.append((folders, set(uids)))

    defer = AsyncMock()
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "loaded_rows", AsyncMock(return_value=rows))
    monkeypatch.setattr(backfill.mail_message, "drop_gone", drop_gone)
    with caplog.at_level("WARNING"):
        await backfill.run_page(owner)
    # Only the mail the connector lists in the trash is removed. The rows of the rejected
    # thread stay, and the thread after it was still read.
    assert dropped == [(["SENT"], {"trashed"})] and asked == ["refused", "later"]
    # The check went through and is stored as done: it does not start again at the same row.
    saved = backfill.Progress.load(state.backfill_cursor)
    assert not saved.checks and not saved.failures and not saved.retry and not saved.error
    defer.assert_not_awaited()
    assert "deferred" not in caplog.text and "proves nothing (HTTPStatusError 400)" in caplog.text
    # A failure that concerns the whole account stores nothing and leaves the check where it was.
    progress.checks = {"SENT": ""}
    state.backfill_cursor = progress.encode()
    _refusing_connector(monkeypatch, owner, _status_error(503), asked)
    await backfill.run_page(owner)
    saved = backfill.Progress.load(defer.await_args.kwargs["cursor"])
    assert len(dropped) == 1 and saved.checks == {"SENT": ""} and saved.failures == {"check:SENT": 1}


# Entries of a thread's member list that name no mail: no ID, an empty one, one that is no text,
# and an entry that is no object.
NO_MEMBERS = [{"labelIds": ["SENT", "TRASH"]}, {"id": "", "labelIds": ["TRASH"]}, {"id": 7, "labelIds": ["TRASH"]},
              "hidden", None, ["hidden"]]


def _connector_threads(monkeypatch, owner, threads):
    """The connector answers the mailbox proof of ``owner`` and returns ``threads`` by ID."""
    asked = []

    async def call(provider, name, args):
        assert name == "get_thread"
        if args["threadId"] == "anchor":
            return {"id": "anchor", "messages": [{"id": "proof", "sender": owner.email_address, "labelIds": ["SENT"]}]}
        assert args["messageFormat"] == "MINIMAL"
        asked.append(args["threadId"])
        return {"id": args["threadId"], "messages": threads[args["threadId"]]}

    monkeypatch.setattr(connectors, "call_read_tool_json", call)
    return asked


@pytest.mark.parametrize("unusable", NO_MEMBERS, ids=["no-id", "empty-id", "number-id", "text", "null", "list"])
async def test_connector_check_goes_on_after_a_thread_member_without_a_usable_id(monkeypatch, caplog, unusable):
    from api.mail import sync_connector

    owner = account("gmail", connectors.CONNECTOR)
    trashed = {"id": "trashed", "labelIds": ["SENT", "TRASH"]}
    asked = _connector_threads(monkeypatch, owner, {
        "thread": [unusable, trashed, {"id": "kept", "labelIds": ["SENT"]}],
        "nameless": [unusable], "later": [{"id": "spam", "labelIds": ["SPAM"]}],
    })
    threads = {"thread": {"unknown", "trashed", "kept"}, "nameless": {"alone"}, "later": {"spam"}}
    with caplog.at_level("WARNING"):
        # The member without an ID names no mail, so the row it may stand for has no answer and
        # stays. The member listed after it and the threads after that one still count.
        assert await sync_connector.gone_from(owner, "SENT", threads) == {"trashed", "spam"}
    assert asked == ["thread", "nameless", "later"]
    # Reported with a reason and with nothing of the answer.
    assert caplog.text.count("thread member without a usable answer proves nothing") == 1 and "hidden" not in caplog.text


async def test_connector_check_step_keeps_the_unknown_row_removes_the_proven_one_and_moves_on(monkeypatch, caplog):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("gmail", connectors.CONNECTOR)
    progress = backfill.Progress.resume("", owner, datetime.now(UTC))
    progress.pages.clear()
    progress.checks = {"SENT": ""}
    state = MailSyncState(account_id=owner.id, status="ok", connector_verified=True, backfill_cursor=progress.encode(),
                          connector_cursor=connector_mailbox.encode(("test-only", "anchor", "proof"), "7"))
    # The answer for the thread lists a member without an ID and, after it, a mail in the trash.
    asked = _connector_threads(monkeypatch, owner, {"thread": [{"labelIds": ["SENT"]}, {"id": "trashed", "labelIds": ["SENT", "TRASH"]}],
                                                   "other": [{"id": "kept", "labelIds": ["SENT"]}]})
    rows = [("m1", "unknown", "thread"), ("m2", "trashed", "thread"), ("m3", "kept", "other")]
    dropped = []

    async def drop_gone(session, account_id, folders, uids):
        dropped.append((folders, set(uids)))

    defer = AsyncMock()
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "loaded_rows", AsyncMock(return_value=rows))
    monkeypatch.setattr(backfill.mail_message, "drop_gone", drop_gone)
    with caplog.at_level("WARNING"):
        await backfill.run_page(owner)
    # Only the mail the connector lists in the trash is removed. The row whose mail has no
    # answer stays, and the thread after it was still read.
    assert dropped == [(["SENT"], {"trashed"})] and asked == ["thread", "other"]
    # The check went through and is stored as done: it does not start again at the same row.
    saved = backfill.Progress.load(state.backfill_cursor)
    assert not saved.checks and not saved.failures and not saved.retry and not saved.error
    defer.assert_not_awaited()
    assert "deferred" not in caplog.text and "thread member without a usable answer proves nothing (KeyError)" in caplog.text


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
    monkeypatch.setattr(sync_graph, "history_folders", AsyncMock(return_value=backfill.FolderPage()))
    monkeypatch.setattr(backfill.mail_message, "stored_provider_folders", AsyncMock(return_value=[]))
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
        if len(calls) == tried or calls[tried] != "SENT":
            # Its own page went through; the worker is due again after the page delay.
            clock[0] = state.backfill_after
            continue
        waits.append(json.loads(state.backfill_cursor)["retry"]["SENT"] - int(clock[0].timestamp()))
        others.append(len(calls) - calls.count("SENT"))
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
    monkeypatch.setattr(sync_graph, "history_folders", AsyncMock(return_value=backfill.FolderPage()))
    monkeypatch.setattr(backfill.mail_message, "stored_provider_folders", AsyncMock(return_value=[]))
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
            if len(calls) == tried:
                clock[0] = state.backfill_after
                continue
            if calls[tried] == ("SENT", "second"):
                return others
            others += calls[tried][0] != "SENT"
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
    raw = (headers + f"Content-Type: text/plain; charset=utf-8\r\n\r\n  {article}").encode()

    def scanned(mail=raw, *, limit=5000):
        """The mail as the scan reads it from the archive under this ``MAIL_SYNC_MAX_BODY_CHARS``."""
        return {**sync_imap.parse_rfc822(mail, max_body_chars=limit), "folder": "ARCHIVE", "provider_uid": "7:91",
                "internal_date": STAMP, EARLIER_TEXTS: sync_imap.earlier_texts(mail, max_body_chars=limit)}

    seen = scanned()
    text, earlier = seen["body_text"], seen[EARLIER_TEXTS]
    # The current extraction trims layout whitespace that the earlier one kept.
    assert text == article.strip() and earlier == {0: "  " + article}
    assert seen["body_complete"] is True

    def stored(**fields):
        """A row whose text sync stored whole, and recorded as whole."""
        mail = dict(rfc_message_id="<report@example.test>", sender_address="sender@example.test", subject="Report",
                    internal_date=STAMP, body_text=earlier[0], body_version=0, body_complete=True, html_status="absent")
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
    assert sync_graph.earlier_texts(html, max_body_chars=100) == {}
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
        compared = ("rfc_message_id", "sender_address", "subject", "internal_date", "body_text", "body_complete", "html_status")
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


UTF8 = b"Content-Type: text/plain; charset=utf-8\r\n"
QUOTED = UTF8 + b"Content-Transfer-Encoding: quoted-printable\r\n"
BASE64 = UTF8 + b"Content-Transfer-Encoding: base64\r\n"
# The part headers and the bodies of two different mails. Decoding leaves both with the same
# text, because it replaces or reads past what it cannot decode, in the second mail at least.
LOSSY_IMAP_MAILS = {
    "undecodable-byte": (UTF8, b"Pay \xff00 now", b"Pay \xfe00 now"),
    "no-charset": (b"Content-Type: text/plain\r\n", b"Pay \xe900 now", b"Pay \xe800 now"),
    "quoted-printable": (QUOTED, b"Pay =FF00 now", b"Pay =FE00 now"),
    # A bare CR after "=" makes the decoder discard the rest of the line.
    "quoted-printable-bare-cr": (QUOTED, b"Pay =\rfirst\r\n100 now", b"Pay =\rsecond\r\n100 now"),
    # Raw 8-bit bytes make get_payload() decode the whole part as cp037, hiding the ASCII '='.
    "quoted-printable-bare-cr-ebcdic": (QUOTED.replace(b"utf-8", b"cp037"),
                                      b"\xc1=\rfirst\r\n\xf1", b"\xc1=\rsecond\r\n\xf1"),
    # The decoder reads only the lines between begin and end.
    "uuencode-preamble": (UTF8 + b"Content-Transfer-Encoding: x-uuencode\r\n",
                          b'First\r\nbegin 644 body.txt\r\n+4&%Y(#$P,"!N;W< \r\nend\r\n',
                          b'Second\r\nbegin 644 body.txt\r\n+4&%Y(#$P,"!N;W< \r\nend\r\n'),
    "html": (b"Content-Type: text/html; charset=utf-8\r\n", b"<p>Pay \xff00 now</p>", b"<p>Pay \xfe00 now</p>"),
    "unknown-charset": (b"Content-Type: text/plain; charset=x-unknown\r\n", b"Pay \xff00 now", b"Pay \xfe00 now"),
    "base64-characters": (BASE64, b"UGF5IDEwMCBub3c=", b"UGF5!IDEwMCBub3c="),
}
# Mails whose bytes say exactly what is stored.
WHOLE_IMAP_MAILS = {
    "utf-8": (UTF8, "Pay 100 \u20ac now".encode()),
    "latin-1": (b"Content-Type: text/plain; charset=iso-8859-1\r\n", b"Pay \xe900 now"),
    "quoted-printable": (QUOTED, b"Pay =E2=82=AC100 now"),
    "quoted-printable-soft-break": (QUOTED, b"Pay =\r\n100 now"),
    "quoted-printable-ebcdic-soft-break": (QUOTED.replace(b"utf-8", b"cp037"),
                                         "Pay ".encode("cp037") + b"=\r\n" + "100 now".encode("cp037")),
    "base64": (BASE64, b"UGF5IDEwMCBub3c="),
    # The replacement character itself, sent as the bytes that encode it, is text like any other.
    "U+FFFD-as-sent": (UTF8, "Pay \ufffd00 now".encode()),
}


def _imap_bytes(part, body):
    """A mail as the bytes a sender put on the wire, valid or not, read by the scan of the archive."""
    from db.accessors.mail_message import EARLIER_TEXTS

    raw = (b"From: Sender <sender@example.test>\r\nSubject: Invoice\r\nMessage-ID: <invoice@example.test>\r\n"
           b"Date: Tue, 01 Dec 2026 12:00:00 +0000\r\n" + part + b"\r\n" + body)
    return {**sync_imap.parse_rfc822(raw, max_body_chars=1000), "folder": "ARCHIVE", "provider_uid": "7:91",
            EARLIER_TEXTS: sync_imap.earlier_texts(raw, max_body_chars=1000)}


def _stored(row, *, version=1, text=None):
    """The row sync stored for this mail, left in the archive without the mail's ID there."""
    from db.models.mail_message import MailMessage

    compared = ("rfc_message_id", "sender_address", "subject", "internal_date", "body_complete", "body_html",
                "html_status", "html_version", "attachments_json")
    return MailMessage(account_id="account", folder="ARCHIVE", provider_uid="before", body_version=version,
                       body_text=row["body_text"] if text is None else text, **{key: row[key] for key in compared})


@pytest.mark.parametrize(("part", "first", "second"), LOSSY_IMAP_MAILS.values(), ids=LOSSY_IMAP_MAILS)
def test_an_imap_text_that_lost_something_to_decoding_is_not_proven_whole(part, first, second):
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail

    one, other = _imap_bytes(part, first), _imap_bytes(part, second)
    # Two different mails, stored with the same text and equal in everything else that is compared.
    assert first != second and one["body_text"] == other["body_text"] != ""
    assert all(one[key] == other[key] for key in ("rfc_message_id", "sender_address", "subject", "internal_date"))
    # The mail whose bytes decoding could not keep carries no proof, and no text of the earlier
    # extraction, which read text parts only.
    assert other["body_complete"] is False and other[EARLIER_TEXTS] == {}
    # Whichever of the two the index holds, the other one keeps its own row.
    assert not _same_mail(_stored(one), other, 1) and not _same_mail(_stored(other), one, 1)
    assert not _same_mail(_stored(other), other, 1)
    # Nor does the text of the earlier extraction join them.
    for mail in (one, other):
        earlier = dict(mail, body_complete=True)
        assert not _same_mail(_stored(earlier, version=0, text=mail["body_text"]), other, 1)


@pytest.mark.parametrize(("part", "body"), WHOLE_IMAP_MAILS.values(), ids=WHOLE_IMAP_MAILS)
def test_an_imap_text_decoded_without_loss_is_proven_whole(part, body):
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail

    mail = _imap_bytes(part, body)
    assert mail["body_text"].startswith("Pay ") and mail["body_complete"] is True
    # The copy the scan meets is the mail of the stored row, for the current extraction and,
    # where the earlier one read the mail too, for that one.
    assert _same_mail(_stored(mail), mail, 1)
    assert mail[EARLIER_TEXTS] == {0: mail["body_text"]} and _same_mail(_stored(mail, version=0), mail, 1)


def test_an_imap_text_part_that_cannot_be_read_leaves_the_text_unproven(monkeypatch):
    def fail(part):
        raise KeyError("hidden")

    monkeypatch.setattr(sync_imap, "_part_text", fail)
    raw = b"Subject: Invoice\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nPay 100 now"
    # The mail is stored without the part, and nothing says that its text is whole.
    assert sync_imap.parse_rfc822(raw, max_body_chars=1000) | {"body_text": "", "body_complete": False} \
        == sync_imap.parse_rfc822(raw, max_body_chars=1000)
    assert sync_imap.earlier_texts(raw, max_body_chars=1000) == {}


MIXED = b'Content-Type: multipart/mixed; boundary="part"\r\n'
PLAIN_PART = b"--part\r\n" + UTF8 + b"\r\n"
# The headers and the bodies of two different mails whose MIME structure the parser cannot
# follow. It reads past what it cannot place, so both mails are stored with the same text.
BROKEN_IMAP_MAILS = {
    # Without its opening boundary a multipart has no parts, and nothing it says is text.
    "no-opening-boundary": (MIXED, b"Pay 100 now\r\n", b"Pay 200 now\r\n"),
    "no-boundary-parameter": (b"Content-Type: multipart/mixed\r\n", PLAIN_PART + b"Pay 100 now\r\n--part--\r\n",
                              PLAIN_PART + b"Pay 200 now\r\n--part--\r\n"),
    # The defect lies in a container below a text part that is read without loss.
    "nested": (MIXED, *(PLAIN_PART + b'Dear customer\r\n--part\r\nContent-Type: multipart/alternative; boundary="inner"\r\n\r\n'
                        + body + b"\r\n--part--\r\n" for body in (b"Pay 100 now", b"Pay 200 now"))),
    # And in a mail that is attached to this one.
    "attached-mail": (MIXED, *(PLAIN_PART + b"Dear customer\r\n--part\r\nContent-Type: message/rfc822\r\n\r\nSubject: Invoice\r\n"
                               b'Content-Type: multipart/mixed; boundary="inner"\r\n\r\n' + body + b"\r\n--part--\r\n"
                               for body in (b"Pay 100 now", b"Pay 200 now"))),
}
ALTERNATIVE = b'Content-Type: multipart/alternative; boundary="part"\r\n'
HTML_PART = b"--part\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"


@pytest.mark.parametrize("kind", ["imap-alternative", "imap-html", "graph-html"])
def test_html_content_dropped_from_the_index_text_cannot_merge_two_mails(kind):
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail

    plain = "Please open the receipt. " * 12

    def mail(target):
        if kind == "imap-alternative":
            # The HTML alternative can contain different visible text as well.
            html = f"<p>Receipt {target}.</p>"
            body = PLAIN_PART + plain.encode() + b"\r\n" + HTML_PART + html.encode() + b"\r\n--part--\r\n"
            return _imap_bytes(ALTERNATIVE, body)
        html = f'<a href="https://example.test/{target}">{plain}</a>'
        if kind == "imap-html":
            return _imap_bytes(b"Content-Type: text/html; charset=utf-8\r\n", html.encode())
        message = {"id": "copy", "subject": "Invoice", "internetMessageId": "<invoice@example.test>",
                   "receivedDateTime": STAMP.isoformat(), "from": {"emailAddress": {"address": "sender@example.test"}},
                   "body": {"contentType": "html", "content": html}}
        return {**sync_graph.parse_message(message, folder="ARCHIVE", max_body_chars=1000),
                EARLIER_TEXTS: sync_graph.earlier_texts(message, max_body_chars=1000)}

    one, other = mail("first"), mail("second")
    assert one["body_text"] == other["body_text"] == plain.strip()
    assert one["body_html"] != other["body_html"]
    for row in (one, other):
        assert row["body_complete"] is (kind != "imap-alternative") and row[EARLIER_TEXTS] == {}
        assert _same_mail(_stored(row), row, 1) is (kind != "imap-alternative")
    assert not _same_mail(_stored(one), other, 1)
    # A row from before the fix may still claim its text is whole. An incoming plain mail
    # with the same text must not be matched to that row either.
    plain_mail = _graph_mail(plain) if kind == "graph-html" else _imap_bytes(UTF8, plain.encode())
    assert plain_mail["body_complete"] is True and plain_mail["body_text"] == other["body_text"]
    for status in ("available", "too_large", "pending"):
        legacy = _stored(dict(one, body_complete=True, html_status=status, html_version=1))
        assert not _same_mail(legacy, one, 1)
        assert not _same_mail(legacy, plain_mail, 1)
        assert not _same_mail(_stored(plain_mail), dict(other, body_complete=True, html_status=status), 1)
    assert not _same_mail(_stored(dict(one, body_complete=True), version=0), other, 1)


@pytest.mark.parametrize("kind", [b"plain", b"html", b"calendar"])
@pytest.mark.parametrize("file_header", [b'; name="details"\r\n',
                                         b'\r\nContent-Disposition: inline; filename="details"\r\n'])
def test_named_inline_imap_text_is_not_proven_whole(kind, file_header):
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail

    def mail(content):
        return _imap_bytes(MIXED, PLAIN_PART + b"Pay now\r\n--part\r\n"
                           b"Content-Type: text/" + kind + file_header + b"\r\n" + content + b"\r\n--part--\r\n")

    one, other = mail(b"Amount 100"), mail(b"Amount 200")
    assert one["body_text"] == other["body_text"] == "Pay now"
    assert one["attachments_json"] == other["attachments_json"]
    assert one["has_attachments"] and other["has_attachments"]
    assert one["html_status"] == other["html_status"] == "absent"
    assert not one["body_complete"] and not other["body_complete"]
    assert one[EARLIER_TEXTS] == other[EARLIER_TEXTS] == {}
    assert not _same_mail(_stored(one), other, 1)
    legacy = _stored(dict(one, body_complete=True, html_version=1))
    plain = _imap_bytes(UTF8, b"Pay now")
    assert not _same_mail(legacy, plain, 1)


def test_imap_html_alternative_requires_exact_retention_of_the_plain_part():
    from db.accessors.mail_message import _same_mail

    def mail(plain):
        return _imap_bytes(ALTERNATIVE, PLAIN_PART + plain + b"\r\n"
                           + HTML_PART + b"<p>Invoice</p>\r\n--part--\r\n")

    one, other, trimmed = mail(b"Pay 100"), mail(b"Pay 200"), mail(b"Pay 100 ")
    assert one["body_html"] == other["body_html"] == trimmed["body_html"]
    assert one["body_text"] == trimmed["body_text"]
    assert _same_mail(_stored(one), one, 1)
    assert not _same_mail(_stored(one), other, 1)
    assert not _same_mail(_stored(one), trimmed, 1)
    assert not _same_mail(_stored(trimmed), trimmed, 1)


@pytest.mark.parametrize(("header", "html"), [
    (b"", b"<p>Receipt\x00</p>"),
    (b"", b" " * 200_001 + b"<p>Receipt</p>"),
    (b"", b"\r\n"),
    (b"Content-Transfer-Encoding: quoted-printable\r\n", b"<p>Receipt</p>="),
    (b"Content-Transfer-Encoding: x-unknown\r\n", b"<p>Receipt</p>"),
])
def test_imap_html_only_matches_with_exact_decoding_and_storage(header, html):
    from db.accessors.mail_message import _same_mail

    row = _imap_bytes(b"Content-Type: text/html; charset=utf-8\r\n" + header, html)
    assert not row["body_complete"]
    assert not _same_mail(_stored(row), row, 1)


@pytest.mark.parametrize("content", ["<a href='\x00'>Receipt</a>", "<a href='\ud800'>Receipt</a>",
                                     " " * 200_001 + "<p>Receipt</p>", ""])
def test_graph_html_only_matches_with_exact_storage(content):
    from db.accessors.mail_message import _same_mail

    row = sync_graph.parse_message({"id": "copy", "internetMessageId": "<invoice@example.test>",
                                   "body": {"contentType": "html", "content": content}},
                                   folder="ARCHIVE", max_body_chars=1000)
    assert not row["body_complete"]
    assert not _same_mail(_stored(row), row, 1)


# Mails of several parts with a structure known to keep everything: multipart containers whose
# leaves are plain-text parts or attachments.
SOUND_IMAP_MAILS = {
    "nested": (MIXED, b'--part\r\nContent-Type: multipart/mixed; boundary="inner"\r\n\r\n--inner\r\n' + UTF8
               + b"\r\nPay 100 now\r\n--inner--\r\n"
               b'--part\r\nContent-Type: application/pdf; name="invoice.pdf"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
               b"JVBERi0=\r\n--part--\r\n"),
    # A file is no part of the text: one whose content cannot be decoded, an image the text
    # shows that has a file name, and a text file.
    "undecodable-file": (MIXED, PLAIN_PART + b"Pay 100 now\r\n--part\r\nContent-Type: application/pdf\r\n"
                         b'Content-Disposition: attachment; filename="invoice.pdf"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
                         b"JVBERi0!\r\n--part--\r\n"),
    "named-image": (b'Content-Type: multipart/related; boundary="part"\r\n', PLAIN_PART + b"Pay 100 now\r\n--part\r\n"
                    b'Content-Type: image/png; name="logo.png"\r\nContent-Disposition: inline; filename="logo.png"\r\n'
                    b"Content-Transfer-Encoding: base64\r\n\r\niVBORw0KGgo=\r\n--part--\r\n"),
    "text-file": (MIXED, PLAIN_PART + b"Pay 100 now\r\n--part\r\nContent-Type: text/calendar; charset=utf-8\r\n"
                  b"Content-Disposition: attachment\r\n\r\nBEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n--part--\r\n"),
}


def _invitation(summary):
    return (b"BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\nSUMMARY:" + summary
            + b"\r\nDTSTART:20261203T120000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


CALENDAR = b"Content-Type: text/calendar; method=REQUEST; charset=utf-8\r\n"
ATTACHED_MAIL = b"--part\r\nContent-Type: message/rfc822\r\n"


def _attached(subject, disposition=b""):
    return (PLAIN_PART + b"Dear customer\r\n" + ATTACHED_MAIL + disposition + b"\r\nSubject: " + subject + b"\r\n" + UTF8
            + b"\r\nPay now\r\n--part--\r\n")


# The headers and the bodies of two different mails in a structure that is not known to keep
# everything: something the mail says outside its attachments is no text/plain or text/html
# part. The extraction leaves it out, so both mails are stored with the same text.
UNLISTED_IMAP_MAILS = {
    # An invitation whose only part is its calendar data, and one that says the same in text.
    "invitation": (CALENDAR, _invitation(b"Lunch"), _invitation(b"Dinner")),
    "invitation-with-text": (ALTERNATIVE, *(PLAIN_PART + b"You are invited.\r\n--part\r\n" + CALENDAR + b"\r\n" + _invitation(summary)
                                            + b"--part--\r\n" for summary in (b"Lunch", b"Dinner"))),
    "other-text-type": (b"Content-Type: text/enriched; charset=utf-8\r\n", b"Pay <bold>100</bold> now", b"Pay <bold>200</bold> now"),
    # A type the parser cannot read is not known to be text.
    "unreadable-type": (b"Content-Type: text/calendar method=REQUEST\r\n", _invitation(b"Lunch"), _invitation(b"Dinner")),
    "unnamed-image": (b'Content-Type: multipart/related; boundary="part"\r\n', *(
        HTML_PART + b"<p>Pay now</p>\r\n--part\r\nContent-Type: image/png\r\nContent-ID: <amount>\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + image + b"\r\n--part--\r\n" for image in (b"iVBORw0KGgo=", b"iVBORw0KGgp="))),
    "signature": (b'Content-Type: multipart/signed; protocol="application/pgp-signature"; boundary="part"\r\n', *(
        PLAIN_PART + b"Pay now\r\n--part\r\nContent-Type: application/pgp-signature\r\n\r\n" + signature + b"\r\n--part--\r\n"
        for signature in (b"signed by one", b"signed by another"))),
    # The headers of an attached mail are no part of the text, however the mail is attached.
    "attached-mail": (MIXED, _attached(b"Invoice 100"), _attached(b"Invoice 200")),
    "attached-mail-as-file": (MIXED, *(_attached(subject, b"Content-Disposition: attachment\r\n")
                                       for subject in (b"Invoice 100", b"Invoice 200"))),
    "digest": (b'Content-Type: multipart/digest; boundary="part"\r\n', *(
        b"--part\r\n\r\nSubject: " + subject + b"\r\n\r\nPay now\r\n--part--\r\n" for subject in (b"Invoice 100", b"Invoice 200"))),
    # A container that is itself marked as a file.
    "container-as-file": (MIXED + b"Content-Disposition: attachment\r\n", *(
        preamble + PLAIN_PART + b"Pay now\r\n--part--\r\n" for preamble in (b"One\r\n", b"Two\r\n"))),
}


@pytest.mark.parametrize(("part", "first", "second"), BROKEN_IMAP_MAILS.values(), ids=BROKEN_IMAP_MAILS)
def test_an_imap_mail_with_a_broken_mime_structure_is_not_proven_whole(part, first, second):
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail

    one, other = _imap_bytes(part, first), _imap_bytes(part, second)
    # Two different mails, stored with the same text and equal in everything else that is compared.
    assert first != second and one["body_text"] == other["body_text"] and "Pay" not in one["body_text"]
    assert all(one[key] == other[key] for key in ("rfc_message_id", "sender_address", "subject", "internal_date"))
    for mail in (one, other):
        # Neither carries the proof, nor a text of the earlier extraction.
        assert mail["body_complete"] is False and mail[EARLIER_TEXTS] == {}
    # Whichever of the two the index holds, the other one keeps its own row.
    assert not _same_mail(_stored(one), other, 1) and not _same_mail(_stored(other), one, 1)
    assert not _same_mail(_stored(one), one, 1)
    # A mail that really says nothing is not the mail of either.
    empty = _imap_bytes(UTF8, b"")
    assert empty["body_complete"] is True and _same_mail(_stored(empty), empty, 1)
    assert not _same_mail(_stored(empty), dict(one, body_text=""), 1) and not _same_mail(_stored(one, text=""), empty, 1)


# Mails whose text parts are read without loss, with a defect elsewhere in their structure.
DEFECTIVE_IMAP_MAILS = {
    # The mail may end before its last part.
    "no-closing-boundary": (MIXED, PLAIN_PART + b"Pay 100 now\r\n"),
    "nested-no-closing-boundary": (MIXED, PLAIN_PART + b'Pay 100 now\r\n--part\r\nContent-Type: multipart/alternative; boundary="inner"\r\n\r\n'
                                   b"--inner\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>Pay 100 now</p>\r\n--part--\r\n"),
    "encoded-container": (MIXED + b"Content-Transfer-Encoding: base64\r\n", PLAIN_PART + b"Pay 100 now\r\n--part--\r\n"),
    "headers-without-end": (MIXED, b"--part\r\n" + UTF8 + b"Pay 100 now\r\n--part--\r\n"),
}


@pytest.mark.parametrize(("part", "body"), DEFECTIVE_IMAP_MAILS.values(), ids=DEFECTIVE_IMAP_MAILS)
def test_any_defect_in_the_mime_structure_of_an_imap_mail_leaves_its_text_unproven(part, body):
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail

    mail = _imap_bytes(part, body)
    # The text that was found is stored. Nothing says that it is all the mail holds.
    assert mail["body_text"] == "Pay 100 now" and mail["body_complete"] is False and mail[EARLIER_TEXTS] == {}
    assert not _same_mail(_stored(mail), mail, 1)


@pytest.mark.parametrize(("part", "body"), SOUND_IMAP_MAILS.values(), ids=SOUND_IMAP_MAILS)
def test_an_imap_mail_of_several_parts_with_a_sound_structure_is_proven_whole(part, body):
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail

    mail = _imap_bytes(part, body)
    assert mail["body_text"].startswith("Pay 100 now") and mail["body_complete"] is True
    assert mail[EARLIER_TEXTS] and _same_mail(_stored(mail), mail, 1)


@pytest.mark.parametrize(("part", "first", "second"), UNLISTED_IMAP_MAILS.values(), ids=UNLISTED_IMAP_MAILS)
def test_an_imap_mail_of_a_structure_not_known_to_keep_everything_is_not_proven_whole(part, first, second):
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail

    one, other = _imap_bytes(part, first), _imap_bytes(part, second)
    # Two different mails, stored with the same text and equal in everything else that is compared.
    assert first != second and one["body_text"] == other["body_text"]
    assert all(one[key] == other[key] for key in ("rfc_message_id", "sender_address", "subject", "internal_date"))
    for mail in (one, other):
        # Neither carries the proof, nor a text of the earlier extraction.
        assert mail["body_complete"] is False and mail[EARLIER_TEXTS] == {}
    # Whichever of the two the index holds, the other one keeps its own row.
    assert not _same_mail(_stored(one), other, 1) and not _same_mail(_stored(other), one, 1)
    assert not _same_mail(_stored(one), one, 1)
    # Nor does a row an earlier extraction stored with the same text take either as its mail.
    for mail in (one, other):
        earlier = dict(mail, body_complete=True)
        assert not _same_mail(_stored(earlier, version=0, text=mail["body_text"] or "kept"), other, 1)


def test_a_graph_answer_of_a_shape_not_known_to_keep_everything_is_not_proven_whole():
    from db.accessors.mail_message import EARLIER_TEXTS, _same_mail

    def scanned(**fields):
        """The answer for a mail as the scan of the archive reads it."""
        message = {"id": "after", "subject": "Planning", "internetMessageId": "<planning@example.test>",
                   "receivedDateTime": STAMP.isoformat(), "from": {"emailAddress": {"address": "sender@example.test"}},
                   "body": {"contentType": "text", "content": "Please join."}, **fields}
        row = sync_graph.parse_message(message, folder="ARCHIVE", max_body_chars=1000)
        return {**row, EARLIER_TEXTS: sync_graph.earlier_texts(message, max_body_chars=1000)}

    # A plain message with a plain-text body, whether or not the answer names its type.
    for known in (scanned(), scanned(**{"@odata.type": "#microsoft.graph.message"}),
                  scanned(body={"contentType": "Text", "content": "Please join."})):
        assert known["body_text"] == "Please join." and known["body_complete"] is True and known[EARLIER_TEXTS]
        assert _same_mail(_stored(known), known, 1)
    # Two meeting requests that differ only in their time, which is no part of the body.
    requests = [scanned(**{"@odata.type": "#microsoft.graph.eventMessageRequest", "startDateTime": {"dateTime": start}})
                for start in ("2026-12-03T12:00:00", "2026-12-04T12:00:00")]
    # A type or a body kind this code does not know, and an answer without body content.
    unknown = [scanned(**{"@odata.type": "#microsoft.graph.newKindOfMessage"}), scanned(body={"contentType": "rtf", "content": "Please join."}),
               scanned(body={"content": "Please join."}), scanned(body={"contentType": "text"}), scanned(body=None)]
    for mail in (*requests, *unknown):
        assert mail["body_complete"] is False and mail[EARLIER_TEXTS] == {}
        assert not _same_mail(_stored(mail), mail, 1) and not _same_mail(_stored(requests[0]), mail, 1)
    assert requests[0]["body_text"] == requests[1]["body_text"] == "Please join."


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
                                                    "body": {"contentType": "text", "content": "Hello"}}]})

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
    assert not actions.unaddressable(legacy, imap)
    assert actions.unaddressable(MailMessage(account_id=imap.id, folder=IMAP_RETIRED, provider_uid=legacy.provider_uid), imap)
    server = FakeIMAP([44])
    assert action_backends._message_uid(server, legacy) == "44"
    assert server.commands == [("search", None, "HEADER", "Message-ID", '"<kept@example.test>"')]
    with pytest.raises(ActionUnsupportedError):
        action_backends._message_uid(FakeIMAP([44]), MailMessage(account_id=imap.id, folder="ARCHIVE", provider_uid=legacy.provider_uid))


async def test_round_goes_on_without_a_stuck_listing_and_catches_up_once_it_recovers(monkeypatch):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("microsoft")
    first = backfill.Progress.resume("", owner, STAMP)
    assert list(first.pages) == GRAPH_PAGES and not first.checks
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
    assert second.pages == {**dict.fromkeys(GRAPH_PAGES[1:], ""), "SENT": "page"} and second.window("SENT") == (first.since, first.until)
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
    assert third.steps() == [*GRAPH_PAGES, *("check:" + key for key in CHECKED), *("sweep:" + key for key in CHECKED)]
    third.checked_rows("SENT", [("a", "1", "")], 2)
    third.checked_rows("ARCHIVE", [("a", "1", ""), ("b", "2", "")], 2)
    assert third.checks == {"ARCHIVE": "b", **dict.fromkeys(IMPORTS, "")}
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
    assert swept.sweeps == dict.fromkeys(CHECKED, "") and swept.sweep_window == [span, stamp] and swept.swept == stamp
    assert swept.window("ARCHIVE") == (soon.until - 1, stamp)
    assert swept.steps() == [*GRAPH_PAGES, *("check:" + key for key in CHECKED), *("sweep:" + key for key in CHECKED)]
    # Behind the pages, the sweep and the check of loaded mail take turns.
    swept.pages.clear()
    assert [swept.next_step(stamp) for _ in range(4)] == ["check:SENT", "sweep:SENT", "check:ARCHIVE", "sweep:ARCHIVE"]
    for folder in ["SENT", *IMPORTS]:
        swept.swept_page(folder, HistoryPage())
    swept.swept_page("ARCHIVE", HistoryPage(cursor="next"))
    with pytest.raises(ValueError, match="Repeated"):
        swept.swept_page("ARCHIVE", HistoryPage(cursor="next"))
    # A sweep that is still listing does not hold back the next round, which lists the time
    # since this one. The sweep keeps its window and position, and no second one begins beside it.
    carried = backfill.Progress.resume(swept.encode(), owner, later + timedelta(minutes=5))
    assert carried.pages == dict.fromkeys(GRAPH_PAGES, "") and carried.window("ARCHIVE") == (stamp - 1, stamp + 300)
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
    assert again.sweeps == dict.fromkeys(CHECKED, "") and again.sweep_window == [span + 86400, stamp + 86400]
    # A checkpoint from before sweeps existed is swept in its next round.
    old = json.dumps({"days": 30, "since": 1, "until": 2, "pages": {}, "started": 1})
    assert list(backfill.Progress.resume(old, owner, STAMP).sweeps) == CHECKED
    # Gmail needs a sweep for old mail moved into spam or trash after a history gap.
    for other in (account("google"), account("imap", "imap_password")):
        start = backfill.Progress.resume("", other, STAMP)
        start.pages.clear()
        assert list(backfill.Progress.resume(start.encode(), other, later).sweeps) == (IMPORTS if other.provider == "google" else [])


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
    assert ran == ["SENT", "check:SENT", "ARCHIVE", "sweep:SENT", "folders:", "check:ARCHIVE", "IMPORTED_SPAM", "sweep:ARCHIVE"]
    # A step behind the pages that waits for its retry leaves its turn to a page.
    stamp = int(STAMP.timestamp())
    waiting = backfill.Progress(30, None, stamp, {"SENT": ""}, checks={"SENT": ""}, page_ran=True)
    assert waiting.steps() == ["check:SENT", "SENT"]
    waiting.failed("check:SENT", stamp, "provider_error")
    assert waiting.next_step(stamp) == "SENT" and waiting.next_step(stamp + 300) == "check:SENT"
    assert waiting.next_step(stamp + 300) == "SENT"


@pytest.mark.parametrize(("provider", "turns"), [
    ("microsoft", ["check:SENT", "SENT", "sweep:SENT", "SENT", "check:ARCHIVE", "SENT", "sweep:ARCHIVE", "SENT"]),
    ("google", ["check:SENT", "SENT", "sweep:IMPORTED_SPAM", "SENT", "check:ARCHIVE", "SENT", "sweep:IMPORTED_TRASH", "SENT"]),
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
    assert progress.checked == stamp and set(progress.checks) == set(CHECKED)
    if provider == "microsoft":
        assert progress.swept == stamp and progress.sweep_window == [span, stamp]
    else:
        assert list(progress.sweeps) == IMPORTS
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
    # A server error on a read fails the page, which is retried.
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


GRAPH_MAIL = {"receivedDateTime": STAMP.isoformat(), "subject": "Kept", "body": {"contentType": "text", "content": "Hello"}}
# An ID as Graph forms them. "=" has that form too (`sync_graph._MESSAGE_ID`) and names no mail.
GRAPH_ID, NO_GRAPH_MAIL = "AAMkAGI2_valid-1=", "="
# How a provider answers the read of one mail when the failure is that mail's own, and when it
# concerns the whole account: sign-in, rate limit, server error, timeout, lost connection.
OWN_FAILURES = [400, 410, 422]
ACCOUNT_FAILURES = [401, 403, 408, 429, 500, 503, httpx.ConnectError(""), httpx.ReadTimeout("")]


def _answer(failure):
    if isinstance(failure, Exception):
        raise failure
    if isinstance(failure, httpx.Response):
        return failure
    return httpx.Response(failure, headers={"Retry-After": "60"})


def _graph_sweep(monkeypatch, failure, asked):
    """A sweep lists a mail Graph answers with ``failure``, then one it returns."""
    monkeypatch.setattr(sync_graph.message_access, "held_uids", AsyncMock(return_value=set()))

    def respond(req):
        uid = unquote(req.url.raw_path.decode().partition("?")[0].rpartition("/")[2])
        if uid == "messages" and "$filter" in req.url.params:
            return httpx.Response(200, json={"value": [{"id": NO_GRAPH_MAIL}, {"id": GRAPH_ID}]})
        asked.append(uid)
        return httpx.Response(200, json=GRAPH_MAIL | {"id": uid}) if uid == GRAPH_ID else _answer(failure)

    http(monkeypatch, respond)
    return sync_graph.fetch_history(account("microsoft"), replace(PAGE, folder="ARCHIVE", sweep=True))


@pytest.mark.parametrize("status", OWN_FAILURES)
async def test_graph_sweep_goes_on_after_a_mail_graph_refuses_to_read(monkeypatch, status):
    asked = []
    page = await _graph_sweep(monkeypatch, status, asked)
    # Only the refused mail is left out, with a reason that holds nothing of it. The mail
    # listed after it is read and loaded.
    assert asked == [NO_GRAPH_MAIL, GRAPH_ID]
    assert [(row["provider_uid"], row["body_text"]) for row in page.rows] == [(GRAPH_ID, "Hello")]
    assert page.skipped == [f"HTTPStatusError {status}"]


@pytest.mark.parametrize("failure", ACCOUNT_FAILURES, ids=_failure_name)
async def test_graph_sweep_stops_at_a_failure_that_concerns_the_whole_account(monkeypatch, failure):
    asked = []
    with pytest.raises(httpx.HTTPError):
        await _graph_sweep(monkeypatch, failure, asked)
    # The page fails as a whole and is retried: the next mail would fail the same way.
    assert asked == [NO_GRAPH_MAIL]


@pytest.mark.parametrize("sweep", [True, False], ids=["sweep", "listing"])
async def test_graph_history_page_goes_on_after_a_mail_it_cannot_parse(monkeypatch, sweep):
    monkeypatch.setattr(sync_graph.message_access, "held_uids", AsyncMock(return_value=set()))
    # The ID of an attachment is hashed for its card, and half a surrogate pair cannot be encoded.
    files = [{"id": f"hidden{HALF}", "name": "hidden.pdf", "size": 3, "contentType": "application/pdf"}]
    mails = {"AAMkAGI2_broken=": GRAPH_MAIL | {"subject": "Hidden", "hasAttachments": True, "attachments": files},
             GRAPH_ID: GRAPH_MAIL}

    def respond(req):
        uid = unquote(req.url.raw_path.decode().partition("?")[0].rpartition("/")[2])
        found = [mails[uid] | {"id": uid}] if uid in mails else [mail | {"id": uid} for uid, mail in mails.items()]
        # As a response carries them: json.dumps writes half a surrogate pair as an escape.
        return httpx.Response(200, content=json.dumps(found[0] if uid in mails else {"value": found}),
                              headers={"Content-Type": "application/json"})

    http(monkeypatch, respond)
    page = await sync_graph.fetch_history(account("microsoft"), replace(PAGE, folder="ARCHIVE", sweep=sweep))
    # The mail whose attachment ID cannot be handled is left out. The mail after it is loaded.
    assert [(row["provider_uid"], row["subject"]) for row in page.rows] == [(GRAPH_ID, "Kept")]
    assert page.skipped == ["UnicodeEncodeError"]


async def test_page_that_left_mail_out_is_stored_and_reports_each_one_without_its_content(monkeypatch, caplog):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("microsoft")
    progress = backfill.Progress.resume("", owner, datetime.now(UTC))
    progress.pages = {"ARCHIVE": ""}
    progress.windows["ARCHIVE"] = [PAGE.since, PAGE.until]
    state = MailSyncState(account_id=owner.id, status="ok", cursor="delta", backfill_cursor=progress.encode())
    files = [{"id": f"hidden{HALF}", "name": "hidden.pdf"}]
    listed = [GRAPH_MAIL | {"id": "AAMkAGI2_broken=", "subject": "Hidden", "attachments": files}, GRAPH_MAIL | {"id": GRAPH_ID}]
    link = f"{providers.GRAPH_API}/me/mailFolders/archive/messages?$skip=2"
    http(monkeypatch, lambda req: httpx.Response(200, content=json.dumps({"value": listed, "@odata.nextLink": link}),
                                                 headers={"Content-Type": "application/json"}))
    stored = AsyncMock(return_value=[])
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "insert_history", stored)
    monkeypatch.setattr(backfill.mail_message, "unproven_archive_uids", AsyncMock(return_value=[]))
    with caplog.at_level("WARNING"):
        await backfill.run_page(owner)
    # The page went through without the mail: its row is stored, and the listing continues.
    saved = backfill.Progress.load(state.backfill_cursor)
    assert saved.pages == {"ARCHIVE": link} and not saved.failures and not saved.retry and not saved.error
    assert [row["provider_uid"] for row in stored.await_args.args[2]] == [GRAPH_ID]
    assert "mail skipped, it could not be read (UnicodeEncodeError)" in caplog.text
    assert "deferred" not in caplog.text and "Hidden" not in caplog.text and "hidden" not in caplog.text


async def test_gmail_history_page_goes_on_after_a_mail_it_cannot_read_or_parse(monkeypatch):
    known = AsyncMock(return_value={})
    monkeypatch.setattr(sync_gmail.mail_message, "known_uids", known)
    # No query can bind the first two IDs and the third entry has none.
    listed = [{"id": f"hidden{NUL}"}, {"id": f"hidden{HALF}"}, {"threadId": "t"}, {"id": "refused"}, {"id": "odd"}, {"id": "kept"}]
    asked = []

    def respond(req):
        uid = req.url.path.split("/")[-1]
        if uid == "messages":
            return httpx.Response(200, content=json.dumps({"messages": listed}), headers={"Content-Type": "application/json"})
        asked.append(uid)
        if uid == "refused":
            return httpx.Response(400)
        return httpx.Response(200, json={"id": uid, "labelIds": ["SENT"],
                                         "internalDate": "soon" if uid == "odd" else int(STAMP.timestamp()) * 1000})

    http(monkeypatch, respond)
    owner = account("google")
    page = await sync_gmail.fetch_history(owner, replace(PAGE, limit=6))
    # An ID that cannot be handled is neither looked up nor asked for. A mail Gmail refuses and
    # one that cannot be parsed are left out. The mail listed after all of them is loaded.
    known.assert_awaited_once_with(owner.id, "SENT", candidates=["refused", "odd", "kept"])
    assert asked == ["refused", "odd", "kept"]
    assert [row["provider_uid"] for row in page.rows] == ["kept"]
    assert page.skipped == ["ValueError", "ValueError", "KeyError", "HTTPStatusError 400", "ValueError"]


@pytest.mark.parametrize("failure", ACCOUNT_FAILURES, ids=_failure_name)
async def test_gmail_history_page_stops_at_a_failure_that_concerns_the_whole_account(monkeypatch, failure):
    monkeypatch.setattr(sync_gmail.mail_message, "known_uids", AsyncMock(return_value={}))
    asked = []

    def respond(req):
        if req.url.path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "first"}, {"id": "second"}]})
        asked.append(req.url.path.split("/")[-1])
        return _answer(failure)

    http(monkeypatch, respond)
    with pytest.raises(httpx.HTTPError):
        await sync_gmail.fetch_history(account("google"), PAGE)
    assert asked == ["first"]


@pytest.mark.parametrize("provider", ["google", "microsoft"])
async def test_history_commits_after_a_malformed_message_response(monkeypatch, caplog, provider):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return STAMP + timedelta(hours=1)

    monkeypatch.setattr(backfill, "datetime", Clock)
    owner = account(provider)
    progress = backfill.Progress.resume("", owner, Clock.now())
    progress.pages = {"SENT": ""} if provider == "google" else {}
    link = f"{providers.GRAPH_API}/me/mailFolders/archive/messages?$skip=2"
    if provider == "microsoft":
        progress.sweeps, progress.sweep_window = {"ARCHIVE": ""}, [PAGE.since, PAGE.until]
    state = MailSyncState(account_id=owner.id, status="ok", cursor="live", backfill_cursor=progress.encode())
    stored = AsyncMock(return_value=[])
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    defer = AsyncMock()
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "insert_history", stored)
    monkeypatch.setattr(backfill.mail_message, "known_uids", AsyncMock(return_value={}))
    monkeypatch.setattr(backfill.mail_message, "held_uids", AsyncMock(return_value=set()))
    monkeypatch.setattr(backfill.mail_message, "unproven_archive_uids", AsyncMock(return_value=[]))
    asked = []

    def respond(req):
        uid = req.url.path.split("/")[-1]
        if uid == "messages":
            listed = [{"id": "broken"}, {"id": "kept"}]
            if provider == "google":
                return httpx.Response(200, json={"messages": listed, "nextPageToken": "next"})
            return httpx.Response(200, json={"value": listed, "@odata.nextLink": link})
        asked.append(uid)
        if uid == "broken":
            return httpx.Response(200, content=b'{"subject":"hidden"')
        if provider == "google":
            return httpx.Response(200, json={"id": uid, "labelIds": ["SENT"], "internalDate": int(STAMP.timestamp()) * 1000})
        return httpx.Response(200, json=GRAPH_MAIL | {"id": uid})

    http(monkeypatch, respond)
    with caplog.at_level("WARNING"):
        await backfill.run_page(owner)
    defer.assert_not_awaited()
    saved = backfill.Progress.load(state.backfill_cursor)
    assert saved.pages == ({"SENT": "next"} if provider == "google" else {})
    assert saved.sweeps == ({"ARCHIVE": link} if provider == "microsoft" else {})
    assert not saved.failures and not saved.retry and not saved.error
    assert asked == ["broken", "kept"]
    assert [row["provider_uid"] for row in stored.await_args.args[2]] == ["kept"]
    assert "mail skipped, it could not be read (JSONDecodeError)" in caplog.text
    assert "hidden" not in caplog.text


@pytest.mark.parametrize("provider", ["google", "microsoft"])
async def test_malformed_history_listing_still_fails_the_step(monkeypatch, provider):
    http(monkeypatch, lambda req: httpx.Response(200, content=b'{"broken"'))
    fetch = sync_gmail.fetch_history if provider == "google" else sync_graph.fetch_history
    with pytest.raises(json.JSONDecodeError):
        await fetch(account(provider), PAGE)


def _gmail_html_only(monkeypatch, answers):
    """A history page lists two mails whose only text is an HTML part that Gmail returns by
    reference. The reads of that part are answered with ``answers`` in turn, then with the
    content. Returns what was asked for after the listing."""
    monkeypatch.setattr(sync_gmail.mail_message, "known_uids", AsyncMock(return_value={}))
    content = base64.urlsafe_b64encode(b"<p>Pay 100 now</p>").decode()
    mail = {"labelIds": ["SENT"], "internalDate": int(STAMP.timestamp()) * 1000,
            "payload": {"mimeType": "text/html", "body": {"attachmentId": "body", "size": 18}}}
    asked = []

    def respond(req):
        path = req.url.path.partition("/messages")[2].removeprefix("/")
        if not path:
            return httpx.Response(200, json={"messages": [{"id": "first"}, {"id": "second"}]})
        asked.append(path)
        if not path.endswith("/attachments/body"):
            return httpx.Response(200, json=mail | {"id": path})
        return _answer(answers.pop(0)) if answers else httpx.Response(200, json={"data": content})

    http(monkeypatch, respond)
    return asked


@pytest.mark.parametrize("failure", [*ACCOUNT_FAILURES, 502, 504, httpx.ReadError("")], ids=_failure_name)
async def test_gmail_history_page_fails_when_an_html_body_cannot_be_read_for_a_reason_of_the_account(monkeypatch, failure):
    asked = _gmail_html_only(monkeypatch, [failure])
    with pytest.raises(httpx.HTTPError):
        await sync_gmail.fetch_history(account("google"), PAGE)
    # The page fails as a whole and is read again: no mail is stored without its text.
    assert asked == ["first", "first/attachments/body"]


@pytest.mark.parametrize("status", [404, *OWN_FAILURES])
async def test_gmail_history_page_goes_on_after_an_html_body_gmail_refuses_for_that_mail(monkeypatch, status):
    asked = _gmail_html_only(monkeypatch, [status])
    page = await sync_gmail.fetch_history(account("google"), PAGE)
    # A client error for that one part is the mail's own: the page is not read again for it.
    # The mail is left out and reported, never stored without its text, and the mail after it
    # is loaded with its text.
    assert [(row["provider_uid"], row["body_text"], row["html_status"]) for row in page.rows] == [("second", "Pay 100 now", "available")]
    assert page.skipped == [f"HTTPStatusError {status}"]
    assert asked == ["first", "first/attachments/body", "second", "second/attachments/body"]


@pytest.mark.parametrize(("answer", "reason"), [
    ({}, "ValueError"), ({"data": None}, "ValueError"), ({"data": 7}, "ValueError"), (["hidden"], "ValueError"),
    (httpx.Response(200, content=b'{"data":'), "JSONDecodeError"),
], ids=["no-data", "null", "number", "list", "invalid-json"])
async def test_gmail_history_page_leaves_out_a_mail_whose_html_body_comes_without_content(monkeypatch, answer, reason):
    response = answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)
    asked = _gmail_html_only(monkeypatch, [response])
    page = await sync_gmail.fetch_history(account("google"), PAGE)
    # An answer that holds no content gives the mail no text either: it is left out and reported.
    assert [(row["provider_uid"], row["body_text"]) for row in page.rows] == [("second", "Pay 100 now")]
    assert page.skipped == [reason] and asked == ["first", "first/attachments/body", "second", "second/attachments/body"]


async def test_gmail_history_step_stores_the_page_without_a_mail_whose_html_body_gmail_refuses(monkeypatch, caplog):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("google")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return STAMP + timedelta(hours=1)

    monkeypatch.setattr(backfill, "datetime", Clock)
    progress = backfill.Progress.resume("", owner, Clock.now())
    progress.pages = {"SENT": ""}
    state = MailSyncState(account_id=owner.id, status="ok", cursor="live", backfill_cursor=progress.encode())
    stored, defer = AsyncMock(return_value=[]), AsyncMock()
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "insert_history", stored)
    # Gmail refuses the read of the first mail's HTML body with 400 and returns the second one's.
    _gmail_html_only(monkeypatch, [400])
    with caplog.at_level("WARNING"):
        await backfill.run_page(owner)
    # The page went through without that mail: the mail after it is stored with its text, the
    # listing ended, and the log names the reason and nothing of the mail.
    assert [(row["provider_uid"], row["body_text"]) for row in stored.await_args.args[2]] == [("second", "Pay 100 now")]
    saved = backfill.Progress.load(state.backfill_cursor)
    assert "SENT" not in saved.pages and not saved.failures and not saved.retry and not saved.error
    defer.assert_not_awaited()
    assert "mail skipped, it could not be read (HTTPStatusError 400)" in caplog.text and "deferred" not in caplog.text


async def test_gmail_history_page_is_read_again_after_one_server_error_for_an_html_body_and_stores_the_text(monkeypatch):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("google")
    clock = [STAMP + timedelta(hours=1)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(backfill, "datetime", Clock)
    progress = backfill.Progress.resume("", owner, clock[0])
    progress.pages = {"SENT": ""}
    state = MailSyncState(account_id=owner.id, status="ok", cursor="live", backfill_cursor=progress.encode())
    waits = []

    async def defer(previous, until, *, cursor=None):
        waits.append(until)
        state.backfill_cursor = cursor

    stored = AsyncMock(return_value=[])
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "insert_history", stored)
    # Gmail answers the read of the first mail's HTML body with one 500 and then returns it.
    asked = _gmail_html_only(monkeypatch, [500])
    await backfill.run_page(owner)
    # Nothing of the page is stored, and the listing stays where it was, to be read again.
    stored.assert_not_awaited()
    saved = backfill.Progress.load(state.backfill_cursor)
    assert saved.pages == {"SENT": ""} and saved.failures == {"SENT": 1} and waits == [clock[0] + backfill.RETRY_DELAY]
    clock[0] = waits[0]
    await backfill.run_page(owner)
    # The retry reads the same page, and both mails are stored with their text.
    assert asked == ["first", "first/attachments/body", "first", "first/attachments/body", "second", "second/attachments/body"]
    assert [(row["provider_uid"], row["folder"], row["body_text"], row["html_status"]) for row in stored.await_args.args[2]] \
        == [("first", "SENT", "Pay 100 now", "available"), ("second", "SENT", "Pay 100 now", "available")]
    saved = backfill.Progress.load(state.backfill_cursor)
    assert not saved.pages and not saved.failures and not saved.retry and not saved.error and len(waits) == 1


# How a server refuses one mail and nothing else.
PLAIN_NO = b"Some messages could not be FETCHed (Failure)"


class Refusing(Mailbox):
    """Answers the FETCH of the mails in ``answers`` with that ``NO``, or raises it. The flags
    of such a mail are still returned unless ``flags_too`` is set."""

    answers: dict = {}
    flags_too = False

    def uid(self, command, *args):
        answer = self.answers.get(args[0]) if command == "fetch" else None
        if answer is None or ("BODY.PEEK" not in args[1] and not self.flags_too):
            return super().uid(command, *args)
        self.commands.append((command, *args))
        if isinstance(answer, Exception):
            raise answer
        return "NO", [answer]


async def test_imap_history_page_goes_on_after_a_mail_the_server_refuses_or_it_cannot_parse(monkeypatch):
    class Server(Refusing):
        answers = {"4": PLAIN_NO}

        def uid(self, command, *args):
            status, data = super().uid(command, *args)
            if command == "fetch" and status == "OK" and "BODY.PEEK" in args[1]:
                if args[0] == "3":
                    # An answer without the time the server took the mail in.
                    data[0] = (data[0][0].partition(b" INTERNALDATE")[0], data[0][1])
                if args[0] == "2":
                    data[0] = (data[0][0], b"Subject: hidden\r\n\r\nbody")
            return status, data

    parse = sync_imap.parse_rfc822

    def parse_or_fail(raw, **options):
        if b"hidden" in raw:
            raise LookupError("hidden")
        return parse(raw, **options)

    monkeypatch.setattr(sync_imap, "parse_rfc822", parse_or_fail)
    server = Server(range(1, 6))
    page = sync_imap._history(server, replace(PAGE, limit=5), "7:5", "")
    # Every mail is asked for. The three that fail are left out, each with a reason that holds
    # nothing of the mail, and the listing ends as it would have without them.
    bodies = [cmd[1] for cmd in server.commands if cmd[0] == "fetch" and "BODY.PEEK" in cmd[2]]
    assert bodies == ["5", "4", "3", "2", "1"]
    assert [row["provider_uid"] for row in page.rows] == ["7:5", "7:1"] and not page.cursor
    assert page.skipped == ["FetchRefused", "ValueError", "LookupError"]
    # Before the refused mail is left out, the server showed that it still answers for it.
    assert [cmd[1:] for cmd in server.commands if cmd[0] == "fetch" and "BODY.PEEK" not in cmd[2]] == [("4", "(UID FLAGS)")]


async def test_imap_history_skips_invalid_search_tokens_and_continues_below_the_valid_uid():
    class Server(Mailbox):
        def uid(self, command, *args):
            status, data = super().uid(command, *args)
            if command == "search":
                data = [b"invalid +3 " + data[0]]
            return status, data

    server = Server([1, 4])
    request = replace(PAGE, limit=1)
    first = sync_imap._history(server, request, "7:5", "")
    assert first.cursor == "7:3" and first.skipped == ["ValueError", "ValueError"]
    second = sync_imap._history(server, replace(request, cursor=first.cursor), "7:5", "")
    assert [row["provider_uid"] for row in first.rows + second.rows] == ["7:4", "7:1"]
    assert not second.cursor
    assert [cmd[1] for cmd in server.commands if cmd[0] == "fetch"] == ["4", "1"]


@pytest.mark.parametrize(("answer", "flags_too"), [
    (b"[UNAVAILABLE] Temporary failure, try again later", False), (b"[SERVERBUG] Internal error occurred", False),
    (b"Too many commands, slow down", False), (PLAIN_NO, True),
    (sync_imap.imaplib.IMAP4.error("UID command error: BAD [b'Command Argument Error. 11']"), False),
    (sync_imap.imaplib.IMAP4.abort("socket error: EOF"), False), (ConnectionResetError(), False), (TimeoutError(), False),
], ids=["unavailable", "serverbug", "limit", "refuses-everything", "bad", "abort", "connection", "timeout"])
async def test_imap_history_page_stops_at_a_failure_that_concerns_the_whole_account(answer, flags_too):
    class Server(Refusing):
        answers = {"5": answer}

    server = Server(range(1, 6))
    server.flags_too = flags_too
    with pytest.raises((sync_imap.imaplib.IMAP4.error, OSError)):
        sync_imap._history(server, replace(PAGE, limit=5), "7:5", "")
    # The page fails as a whole and is read again later. No mail after the failure is asked for.
    fetches = [cmd[1:] for cmd in server.commands if cmd[0] == "fetch"]
    assert {uid for uid, _ in fetches} == {"5"}
    # Only a plain refusal is checked against the flags of the same mail.
    assert [what for _, what in fetches if "BODY.PEEK" not in what] == (["(UID FLAGS)"] if flags_too else [])


async def test_connector_history_page_goes_on_after_a_thread_member_it_cannot_handle(monkeypatch):
    from api.mail import sync_connector

    def member(uid, **fields):
        return {"id": uid, "date": STAMP.isoformat(), "labelIds": ["SENT"], "plaintextBody": "Hello", **fields}

    members = [member("1"), {"labelIds": ["SENT"], "plaintextBody": "hidden"}, "hidden", member(7),
               member("2", attachments=["hidden"]), member("3")]

    async def call(provider, name, args):
        if name == "search_threads":
            return {"threads": [{"id": "thread"}]}
        assert args == {"threadId": "thread", "messageFormat": "FULL_CONTENT"}
        return {"id": "thread", "messages": members}

    monkeypatch.setattr(connectors, "call_read_tool_json", call)
    page = await sync_connector.fetch_history(account("gmail", connectors.CONNECTOR), PAGE)
    # A member without an ID and one that cannot be parsed are left out. The others are loaded.
    assert [(row["provider_uid"], row["body_text"]) for row in page.rows] == [("1", "Hello"), ("3", "Hello")]
    assert page.skipped == ["KeyError", "TypeError", "ValueError", "AttributeError"]


def _connector_history(monkeypatch, answer, asked):
    """A history page lists the threads "first", "refused" and "later". The read of "refused"
    is answered with ``answer`` (raised when it is an error); the other two hold one sent mail
    each, whose labels the thread answer leaves to a second read."""

    async def call(provider, name, args):
        if name == "search_threads":
            return {"threads": [{"id": "first"}, {"id": "refused"}, {"id": "later"}]}
        asked.append((args["threadId"], args["messageFormat"]))
        if args["threadId"] == "refused":
            if isinstance(answer, Exception):
                raise answer
            return answer
        member = {"id": "mail-" + args["threadId"], "date": STAMP.isoformat(), "plaintextBody": "Hello"}
        return {"id": args["threadId"], "messages": [member | ({"labelIds": ["SENT"]} if args["messageFormat"] == "MINIMAL" else {})]}

    monkeypatch.setattr(connectors, "call_read_tool_json", call)


# How the connector answers the read of one thread when the failure is that thread's own: it
# refuses the thread, or returns something that is no member list of it.
OWN_THREAD_FAILURES = {
    **{f"status-{status}": (_status_error(status), f"HTTPStatusError {status}") for status in OWN_FAILURES},
    "other-thread": ({"id": "other", "messages": [{"id": "hidden"}]}, "ValueError"),
    "no-members": ({"id": "refused"}, "ValueError"), "text": ("hidden", "ValueError"), "null": (None, "ValueError"),
}


@pytest.mark.parametrize(("answer", "reason"), OWN_THREAD_FAILURES.values(), ids=OWN_THREAD_FAILURES)
async def test_connector_history_page_goes_on_after_a_thread_it_cannot_read(monkeypatch, answer, reason):
    from api.mail import sync_connector

    asked = []
    _connector_history(monkeypatch, answer, asked)
    page = await sync_connector.fetch_history(account("gmail", connectors.CONNECTOR), replace(PAGE, limit=3))
    # Only that thread is left out, with a reason that holds nothing of it. The threads listed
    # before and after it are loaded.
    assert [row["provider_uid"] for row in page.rows] == ["mail-first", "mail-later"]
    assert page.skipped == [reason]
    assert [thread for thread, _ in asked] == ["first", "first", "refused", "later", "later"]


@pytest.mark.parametrize("failure", _connector_account_failures(), ids=_failure_name)
async def test_connector_history_page_stops_at_a_failure_that_concerns_the_whole_account(monkeypatch, failure):
    from api.mail import sync_connector

    asked = []
    _connector_history(monkeypatch, failure, asked)
    with pytest.raises(type(failure)):
        await sync_connector.fetch_history(account("gmail", connectors.CONNECTOR), replace(PAGE, limit=3))
    # The page fails as a whole and is read again: no thread after the failure is asked for.
    assert [thread for thread, _ in asked] == ["first", "first", "refused"]


async def test_check_keeps_a_mail_whose_question_fails_for_a_reason_of_its_own_and_goes_on(monkeypatch, caplog):
    asked = []

    def respond(req):
        uid = req.url.path.split("/")[-1]
        asked.append(uid)
        if uid in ("refused", "deleted"):
            return httpx.Response(410 if uid == "refused" else 404)
        if uid == "broken":
            return httpx.Response(200, content=b'{"id":"hidden"')
        # "odd" is answered with another mail.
        return httpx.Response(200, json={"id": "other" if uid == "odd" else uid, "labelIds": ["SENT"]})

    http(monkeypatch, respond)
    ids = ["refused", "odd", "broken", "deleted", "kept"]
    with caplog.at_level("WARNING"):
        # Only the proven deletion is reported. A mail without an answer keeps its row, and the
        # mails after it are still asked about.
        assert await sync_gmail.gone_from(account("google"), "SENT", ids) == {"deleted"}
        assert await sync_graph.gone_from(account("microsoft"), "SENT", ids) == {"deleted"}
    assert sorted(asked) == sorted(ids * 2)
    assert caplog.text.count("without an answer keeps its row (HTTPStatusError 410, JSONDecodeError, ValueError)") == 2
    assert all(value not in caplog.text for value in ("refused", "odd", "broken", "hidden"))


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
    missing_bodies = AsyncMock(return_value=[])
    monkeypatch.setattr(backfill.mail_message, "missing_gmail_history_bodies", missing_bodies)
    monkeypatch.setattr(sync_gmail, "gone_from", AsyncMock(return_value={"deleted"}))
    await backfill.run_page(owner)
    await backfill.run_page(owner)
    assert loaded == [("SENT", "", backfill.CHECK_ROWS), ("ARCHIVE", "", backfill.CHECK_ROWS)]
    assert dropped == [(["SENT"], {"deleted"}), (["ARCHIVE"], set())]
    missing_bodies.assert_awaited_once_with(owner.id, "SENT", ["m1", "m2"], version=backfill.BODY_VERSION)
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
    # The same answer to the read of one mail says nothing about the continuation: that mail is
    # left out and the listing goes on.
    page = await sync_gmail.fetch_history(owner, request)
    assert not page.rows and page.skipped == ["HTTPStatusError 400"]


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
    assert list(follow_up.pages) == CHECKED


@pytest.mark.parametrize("checkpoint", ["saved", "legacy", "missing", "missing_before_delta"])
@pytest.mark.parametrize("rebuild", [False, True])
async def test_widening_a_later_gmail_round_leaves_a_delivery_for_delta(monkeypatch, fake_store, checkpoint, rebuild):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    now = STAMP
    owner = account("google")
    owner.created_at = now - timedelta(days=1)
    owner.backfill_span = "30d"
    fake_store.accounts[owner.id] = owner
    if rebuild:
        legacy = backfill.Progress(30, None, int(owner.created_at.timestamp()), {"INBOX": "old-page"})
        saved = json.loads(legacy.encode())
        del saved["gmail_inbox_until"]
        fake_store.states[owner.id] = MailSyncState(account_id=owner.id, cursor="expired",
            last_sync_at=STAMP - timedelta(hours=2), backfill_cursor=json.dumps(saved))
    fake_store.notification_settings.important_mail_since = now - timedelta(days=90)
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    monkeypatch.setattr(backfill, "datetime", Clock)
    monkeypatch.setattr(sync, "datetime", Clock)
    original_save = fake_store.save_state

    async def claim_poll(**kwargs):
        previous = fake_store.states.get(owner.id)
        claimed = await original_save(**kwargs, last_sync_at=now)
        if previous:
            claimed.backfill_cursor = previous.backfill_cursor
        return claimed.model_copy()

    async def known_uids(account_id, folder, *, candidates=None, **kwargs):
        known = await fake_store.known_uids(account_id, folder, **kwargs)
        return {uid: local_id for uid, local_id in known.items() if candidates is None or uid in candidates}

    async def upsert(*, account_id, body_version, session, created=None, **row):
        uid = row["provider_uid"]
        if uid not in fake_store.messages:
            fake_store.messages[uid] = MailMessage(id=uid, account_id=account_id, body_version=body_version, **row)
            if created is not None:
                created.add(uid)
        return fake_store.messages[uid]

    async def insert_history(session, account_id, rows, *, body_version, **kwargs):
        for row in rows:
            message = await upsert(account_id=account_id, body_version=body_version, session=session, **row)
            message.backfilled = True
        return []

    rules = AsyncMock()
    monkeypatch.setattr(sync.sync_state_access, "save_state", claim_poll)
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill",
                        AsyncMock(side_effect=lambda *_: fake_store.states[owner.id]))
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda _, state: Transaction(state))
    monkeypatch.setattr(sync.message_access, "known_uids", known_uids)
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    monkeypatch.setattr(sync.message_access, "trash_conflicts", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.message_access, "delete_folder", AsyncMock())
    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", AsyncMock(return_value=(set(), {})))
    monkeypatch.setattr(backfill.mail_message, "insert_history", insert_history)
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    monkeypatch.setattr(sync.mail_job, "queue_mail_rules", rules)

    later_round = STAMP + timedelta(seconds=backfill._round_seconds())
    dates = {"old": STAMP - timedelta(days=45), "arrival": later_round - timedelta(seconds=1)}
    if rebuild:
        dates["gap"] = STAMP - timedelta(hours=1)
    if rebuild or checkpoint == "missing_before_delta":
        dates["during-rebuild"] = STAMP + timedelta(seconds=1)

    def respond(request):
        nonlocal now
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "profile":
            return httpx.Response(200, json={"historyId": "1"})
        if endpoint == "history":
            if request.url.params["startHistoryId"] == "expired":
                return httpx.Response(404)
            if request.url.params["startHistoryId"] == "1":
                # The poll returns after the arrival. It either captured its history earlier
                # or stops at a page limit before reaching that delivery.
                now = later_round
                events = [{"id": "2", "messagesAdded": [{"message": {"id": "during-rebuild"}}]}] if "during-rebuild" in dates else []
                if checkpoint == "missing_before_delta":
                    return httpx.Response(200, json={"historyId": "3", "history": events, "nextPageToken": "more"})
                return httpx.Response(200, json={"historyId": "2", "history": events})
            assert request.url.params["startHistoryId"] == "2"
            return httpx.Response(200, json={"historyId": "3", "history": [
                {"id": "3", "messagesAdded": [{"message": {"id": "arrival"}}]},
            ]})
        if endpoint == "messages":
            query = request.url.params["q"].split()
            if len(query) == 1 and rebuild:
                # This arrival was outside the initial list and belongs to the cursor just taken.
                now = STAMP + timedelta(seconds=2)
            if "in:inbox" not in query or len(query) == 1:
                return httpx.Response(200, json={})
            bounds = dict(part.split(":", 1) for part in query if part.startswith(("after:", "before:")))
            since, until = int(bounds["after"]), int(bounds["before"])
            return httpx.Response(200, json={"messages": [
                {"id": uid} for uid, date in dates.items()
                if since < date.timestamp() < until and date <= now
            ]})
        return httpx.Response(200, json={"id": endpoint, "labelIds": ["INBOX", "UNREAD", "STARRED"],
                                         "internalDate": int(dates[endpoint].timestamp() * 1000)})

    http(monkeypatch, respond)
    assert (await sync._sync_account(owner)).status == "ok"
    assert backfill.Progress.load(fake_store.states[owner.id].backfill_cursor).window("INBOX")[1] == int(STAMP.timestamp())
    for _ in range(3 + len(IMPORTS)):
        await backfill.run_page(owner)
        now += backfill.PAGE_DELAY
    assert set(fake_store.messages) == ({"gap"} if rebuild else set())
    if rebuild:
        assert fake_store.messages["gap"].backfilled
    now = dates["arrival"] - timedelta(seconds=1)
    if checkpoint == "missing_before_delta":
        fake_store.states[owner.id].backfill_cursor = ""
        now = later_round
        monkeypatch.setattr(sync.mail_env, "mail_sync_page_size", 1)
    rules.reset_mock()
    result = await sync._sync_account(owner)
    assert result.status == "ok"
    if "during-rebuild" in dates:
        assert result.new_message_ids == ["during-rebuild"]
        rules.assert_awaited_once_with(None, owner.id, ["during-rebuild"])
        assert (await triggers.notify_important_mail(owner.id, now=now)).stored == 1
    await backfill.run_page(owner)
    state = fake_store.states[owner.id]
    saved = json.loads(state.backfill_cursor)
    assert "INBOX" not in saved["pages"] and saved["started"] == int(later_round.timestamp())
    if checkpoint == "legacy":
        saved.pop("gmail_inbox_until", None)
        state.backfill_cursor = json.dumps(saved)
    if checkpoint == "missing":
        state.backfill_cursor = ""

    now += backfill.PAGE_DELAY
    owner.backfill_span = "90d"
    rules.reset_mock()
    await backfill.run_page(owner)
    assert "arrival" not in fake_store.messages
    assert fake_store.messages["old"].backfilled
    assert fake_store.messages["old"].important_candidate_at is None
    rules.assert_not_awaited()
    assert (await triggers.notify_important_mail(owner.id, now=now)).stored == 0

    result = await sync._sync_account(owner)
    assert result.status == "ok"
    assert result.new_message_ids == ["arrival"]
    rules.assert_awaited_once_with(None, owner.id, ["arrival"])
    assert (await triggers.notify_important_mail(owner.id, now=now)).stored == 1
    assert fake_store.messages["arrival"].important_notified_at == now
    assert fake_store.messages["old"].important_notified_at is None
    assert (await triggers.notify_important_mail(owner.id, now=now)).stored == 0


def test_gmail_legacy_sync_without_import_checkpoint_lists_inbox_up_to_account_creation():
    owner = account("google")
    owner.created_at = STAMP - timedelta(hours=2)
    progress = backfill.Progress.resume("", owner, STAMP + timedelta(seconds=20), last_sync_at=STAMP)
    request = replace(PAGE, folder="INBOX", since=progress.window("INBOX")[0], until=progress.window("INBOX")[1])
    assert request.contains(owner.created_at - timedelta(seconds=1))
    assert not request.contains(STAMP - timedelta(seconds=1))
    assert not request.contains(STAMP)
    assert progress.window("SENT")[1] == progress.window("ARCHIVE")[1] == int(STAMP.timestamp())


def test_widening_a_legacy_gmail_first_scan_reuses_its_open_inbox_window():
    owner = account("google")
    owner.created_at = STAMP - timedelta(days=1)
    saved = backfill.Progress(30, None, int(STAMP.timestamp()), {"INBOX": "old-page"})
    checkpoint = json.loads(saved.encode())
    del checkpoint["gmail_inbox_until"]
    owner.backfill_span = "90d"
    resumed = backfill.Progress.resume(json.dumps(checkpoint), owner, STAMP + timedelta(minutes=5))
    assert resumed.pages["INBOX"] == ""
    since, until = resumed.window("INBOX")
    assert since < int(owner.created_at.timestamp()) < until == int(STAMP.timestamp())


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
    waiting = client.get(base).json()[0]
    assert waiting["backfill"] is None and waiting["chat_eligibility"] == "awaiting_verification"
    assert client.patch(url, json=choice).status_code == 409
    fake_store.states[owner.id] = MailSyncState(account_id=owner.id, connector_verified=True)
    assert client.patch(url, json=choice).status_code == 409
    fake_store.states[owner.id].connector_cursor = connector_mailbox.encode((uuid4().hex, "anchor", "proof"), "7")
    assert client.patch(url, json=choice).status_code == 200
    assert client.patch(f"{base}/gone", json=choice).status_code == 404


@pytest.mark.parametrize(("provider", "auth"), [("imap", "imap_password"), ("microsoft", "oauth2")])
async def test_named_folder_import_off_never_lists_even_a_saved_continuation(monkeypatch, provider, auth):
    owner = account(provider, auth)
    saved = backfill.Progress.resume("", owner, STAMP)
    saved.pages = {"folders:": ""}
    state = MailSyncState(account_id=owner.id, status="ok", cursor="7:5", backfill_cursor=saved.encode())
    claim = AsyncMock(return_value=state)
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", claim)
    for module in (sync_graph, sync_imap):
        monkeypatch.setattr(module, "history_folders", AsyncMock())
    owner.backfill_enabled = False
    await backfill.run_page(owner)
    claim.assert_not_awaited()
    sync_graph.history_folders.assert_not_awaited()
    sync_imap.history_folders.assert_not_awaited()


async def test_graph_history_discovers_paged_children_and_checks_the_exact_folder(monkeypatch):
    owner = account("microsoft")
    link = providers.GRAPH_API + "/me/mailFolders?next=1"
    asked = []

    def respond(req):
        path = req.url.path.split("/me/mailFolders")[1]
        assert req.method == "GET"
        asked.append(path)
        if not path:
            if "next" in req.url.params:
                return httpx.Response(200, json={"value": [{"id": "projects", "childFolderCount": 1}]})
            return httpx.Response(200, json={
                "value": [{"id": name + "-id", "childFolderCount": 1} for name in
                          ("inbox", "archive", "drafts", "sentitems", "deleteditems", "junkemail")]
                         + [{"id": "hidden", "isHidden": True, "childFolderCount": 1}],
                "@odata.nextLink": link,
            })
        if path == "/projects/childFolders":
            return httpx.Response(200, json={"value": [{"id": "a/b+", "childFolderCount": 0}]})
        if path == "/a/b+/messages":
            assert b"/a%2Fb%2B/messages" in req.url.raw_path
            assert req.url.params["$orderby"] == "receivedDateTime desc"
            return httpx.Response(200, json={"value": [
                {"id": "own", "receivedDateTime": STAMP.isoformat(), "subject": "Invoice"},
                {"id": "draft", "receivedDateTime": STAMP.isoformat(), "isDraft": True},
            ]})
        if path.startswith("/a/b+/messages/"):
            return httpx.Response(404 if path.endswith("/gone") else 400)
        return httpx.Response(200, json={"id": path[1:] + "-id"})

    http(monkeypatch, respond)
    first = await sync_graph.history_folders(owner, "", "", {})
    assert not first.keys and first.cursor == link and first.children == ["inbox-id", "archive-id", "sentitems-id"]
    second = await sync_graph.history_folders(owner, "", first.cursor, first.systems)
    assert second.keys == ["PROVIDER:projects"] and second.children == ["projects"]
    child = await sync_graph.history_folders(owner, "projects", "", first.systems)
    assert child.keys == ["PROVIDER:a/b+"]
    with pytest.raises(ValueError):
        await sync_graph.history_folders(owner, "projects", link, first.systems)
    with pytest.raises(ValueError):
        await sync_graph.fetch_history(owner, replace(
            PAGE, folder=child.keys[0], cursor=providers.GRAPH_API + "/me/mailFolders/drafts/messages?next=1",
        ))
    page = await sync_graph.fetch_history(owner, replace(PAGE, folder=child.keys[0]))
    assert [(row["folder"], row["subject"]) for row in page.rows] == [("PROVIDER:a/b+", "Invoice")]
    assert await sync_graph.gone_from(owner, child.keys[0], ["gone", "unknown"]) == {"gone"}
    assert asked.count("/inbox") == 1


async def test_imap_history_uses_exact_wire_names_and_only_a_complete_list_proves_absence(monkeypatch):
    class Named(Mailbox):
        listing = [
            b'() "/" INBOX', b'(\\Noselect) "/" Projects', b'() "/" "Projects/M&APw-nchen"',
            b'(\\Sent) "/" Out', b'(\\Archive) "/" Old', b'(\\Trash) "/" Bin', b'() "/" Bin/Sub',
            b'(\\Junk) "/" Ads', b'() "/" Notes', b'(\\Drafts) "/" Notes', b'() "/" "Drafts"',
        ]

        def list(self, *args):
            return "OK", self.listing

        def select(self, mailbox, *, readonly):
            assert readonly and mailbox == '"Projects/M&APw-nchen"'
            return super().select(mailbox)

    owner = account("imap", "imap_password")
    server = Named([1, 2], flags={2: r"\Draft"})
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "mail.example"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value=uuid4().hex))
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: server)
    key = "PROVIDER:Projects/M&APw-nchen"
    assert (await sync_imap.history_folders(owner)).keys == [key]
    request = replace(PAGE, folder=key)
    first = await sync_imap.fetch_history(owner, request, "7:1", "")
    assert [(row["folder"], row["provider_uid"]) for row in first.rows] == [(key, "7:1")]
    assert not (await sync_imap.fetch_history(owner, request, "7:1", first.watermark)).rows
    server.uids = []
    assert await sync_imap.gone_from(owner, key, ["7:1", "8:1"]) == {"7:1"}
    for answer in ([None], [b'() "/" Other'], [b'() "/" INBOX', b'broken']):
        server.listing = answer
        with pytest.raises(ValueError):
            await sync_imap.gone_from(owner, key, ["7:1"])
    server.listing = [b'() "/" INBOX', b'(\\Noselect) "/" "Projects/M&APw-nchen"']
    assert not await sync_imap.gone_from(owner, key, ["7:1"])
    server.listing = [b'() "/" INBOX', b'() "/" Renamed']
    assert await sync_imap.gone_from(owner, key, ["7:1", "8:1"]) == {"7:1", "8:1"}


async def test_named_folder_rounds_resume_per_folder_and_failed_checks_do_not_block_the_next_pass(monkeypatch):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    owner = account("microsoft")
    old, new = "PROVIDER:old", "PROVIDER:new"
    first = backfill.Progress.resume("", owner, STAMP)
    first.discovered("folders:", backfill.FolderPage(keys=[old]), graph=True)
    first.pages.clear()
    later = STAMP + timedelta(days=1)
    next_round = backfill.Progress.resume(first.encode(), owner, later)
    next_round.discovered("folders:", backfill.FolderPage(keys=[old, new]), graph=True)
    assert next_round.window(old) == (first.until - 1, next_round.until)
    assert next_round.window(new) == (next_round.until - 30 * 86400, next_round.until)
    assert old in next_round.checks and old in next_round.sweeps
    next_round.pages.clear()
    next_round.sweeps = {old: "opaque"}
    next_round.checks = {old: "position"}
    for step in ("sweep:" + old, "check:" + old):
        for _ in range(backfill.VISIBLE_FAILURES):
            next_round.failed(step, next_round.until, "provider_error")
    carried = backfill.Progress.resume(next_round.encode(), owner, later + timedelta(days=1))
    assert carried.checks[old] == "position" and carried.sweeps[old] == "opaque"
    assert carried.windows["sweep:" + old] == next_round.sweep_window and carried.error == "provider_error"
    assert new in carried.checks and new in carried.sweeps


@pytest.mark.parametrize("provider", ["imap", "microsoft"])
async def test_unreadable_named_folder_yields_to_its_sibling_and_keeps_retry_state(monkeypatch, provider):
    owner = account(provider, "imap_password" if provider == "imap" else "oauth2")
    clock = [STAMP + timedelta(seconds=1)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    class Server(Mailbox):
        def list(self, *args):
            return "OK", [b'() "/" INBOX', b'() "/" Closed', b'() "/" Open']

        def select(self, mailbox, *, readonly):
            assert readonly
            return ("NO", [b"[NOPERM]"]) if mailbox == '"Closed"' else super().select(mailbox)

    def respond(req):
        path = req.url.path.split("/me/mailFolders")[1]
        if path == "":
            return httpx.Response(200, json={"value": [{"id": uid, "childFolderCount": 0} for uid in ("Closed", "Open")]})
        if path == "/Closed/messages":
            return httpx.Response(403)
        if path == "/Open/messages":
            return httpx.Response(200, json={"value": [{"id": "delivery", "receivedDateTime": STAMP.isoformat()}]})
        return httpx.Response(200, json={"id": path[1:] + "-id"})

    if provider == "imap":
        monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "mail.example"}))
        monkeypatch.setattr(service, "imap_password", AsyncMock(return_value=uuid4().hex))
        monkeypatch.setattr(sync_imap.transport, "check_mail_host", AsyncMock())
        monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: Server([1]))
    else:
        http(monkeypatch, respond)

    progress = backfill.Progress.resume("", owner, clock[0])
    progress.pages = {"folders:": ""}
    state = MailSyncState(account_id=owner.id, status="ok", cursor="7:5", backfill_cursor=progress.encode())

    async def defer(previous, until, *, cursor=None):
        state.backfill_after = until
        state.backfill_cursor = cursor

    stored = AsyncMock(return_value=[])
    monkeypatch.setattr(backfill, "datetime", Clock)
    monkeypatch.setattr(backfill.mail_sync_state, "claim_backfill", AsyncMock(return_value=state))
    monkeypatch.setattr(backfill.mail_sync_state, "defer_backfill", defer)
    monkeypatch.setattr(backfill.mail_sync_state, "backfill_transaction", lambda *_: Transaction(state))
    monkeypatch.setattr(backfill.mail_message, "stored_provider_folders", AsyncMock(return_value=[]))
    monkeypatch.setattr(backfill.mail_message, "unproven_archive_uids", AsyncMock(return_value=[]))
    monkeypatch.setattr(backfill.mail_message, "retire_imap_generation", AsyncMock())
    monkeypatch.setattr(backfill.mail_message, "insert_history", stored)
    for _ in range(3):
        await backfill.run_page(owner)
        clock[0] = state.backfill_after
    saved = backfill.Progress.load(state.backfill_cursor)
    assert saved.failures == {"PROVIDER:Closed": 1}
    assert saved.pages == {"PROVIDER:Closed": ""}
    assert [row["folder"] for row in stored.await_args.args[2]] == ["PROVIDER:Open"]


@pytest.mark.parametrize(("folder", "label"), [("IMPORTED_SPAM", "SPAM"), ("IMPORTED_TRASH", "TRASH")])
async def test_gmail_import_checks_current_folder_excludes_drafts_and_detects_purge(monkeypatch, folder, label):
    monkeypatch.setattr(sync_gmail.mail_message, "known_uids", AsyncMock(return_value={}))

    def respond(request):
        assert request.method == "GET"
        uid = request.url.path.split("/")[-1]
        if uid == "messages":
            assert request.url.params["includeSpamTrash"] == "true"
            assert f"in:{label.lower()}" in request.url.params["q"].split()
            return httpx.Response(200, json={"messages": [{"id": "keep"}, {"id": "draft"}]})
        if uid == "gone":
            return httpx.Response(404)
        if uid == "unknown":
            return httpx.Response(400)
        if uid == "partial":
            return httpx.Response(200, json={"id": uid})
        labels = ["INBOX"] if uid == "restored" else [label, "DRAFT" if uid == "draft" else "INBOX"]
        return httpx.Response(200, json={"id": uid, "labelIds": labels, "internalDate": int(STAMP.timestamp()) * 1000})

    http(monkeypatch, respond)
    owner = account("google")
    page = await sync_gmail.fetch_history(owner, replace(PAGE, folder=folder))
    assert [(row["folder"], row["provider_uid"]) for row in page.rows] == [(folder, "keep")]
    assert await sync_gmail.gone_from(owner, folder, ["keep", "gone", "unknown", "partial", "restored"]) == {"gone", "restored"}


@pytest.mark.parametrize(("folder", "alias"), [("IMPORTED_SPAM", "junkemail"), ("IMPORTED_TRASH", "deleteditems")])
async def test_graph_and_imap_check_only_the_selected_mailbox(monkeypatch, folder, alias):
    def respond(request):
        assert request.method == "GET" and f"/mailFolders/{alias}/messages/" in request.url.path
        uid = request.url.path.split("/")[-1]
        return httpx.Response({"keep": 200, "gone": 404, "unknown": 400}[uid], json={"id": uid})

    http(monkeypatch, respond)
    assert await sync_graph.gone_from(account("microsoft"), folder, ["keep", "gone", "unknown"]) == {"gone"}
    server = Mailbox([1, 2, 4], flags={2: r"\Draft"})
    page = sync_imap._history(server, replace(PAGE, folder=folder), "7:5", "")
    assert [row["provider_uid"] for row in page.rows] == ["7:4"]
    assert sync_imap._gone(server, folder, ["7:1", "7:3", "7:4"]) == {"7:3"}


def test_imap_archive_name_does_not_override_junk_role():
    class Server(Mailbox):
        def list(self, *args):
            return "OK", [b'(\\Junk) "/" "Archive"']

    server = Server([1])
    assert not sync_imap._history(server, replace(PAGE, folder="ARCHIVE"), "7:1", "").rows
    assert sync_imap._history(server, replace(PAGE, folder="IMPORTED_SPAM"), "7:1", "").rows


def test_imap_import_recognizes_roles_and_fallback_names():
    mailbox = sync_imap.imap_import_mailbox
    listing = [b'() "." "INBOX.Spam"', b'() "." "Deleted Messages"']
    assert mailbox(listing, "SPAM") == "INBOX.Spam"
    assert mailbox(listing, "TRASH") == "Deleted Messages"
    assert mailbox([*listing, b'(\\Spam) "." "Bad"'], "SPAM") == "Bad"
    assert mailbox([b'(\\Drafts) "." "Spam"'], "SPAM") is None
    assert mailbox([b'(\\Trash \\Noselect) "." "Gone"'], "TRASH") is None


def test_new_folders_start_with_the_whole_span_on_upgrade_and_skip_studio(monkeypatch):
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    for provider in ("microsoft", "google", "imap"):
        owner = account(provider, "imap_password" if provider == "imap" else "oauth2")
        before = int((STAMP - timedelta(hours=1)).timestamp())
        previous = json.dumps({"days": 30, "since": before - 60, "until": before, "pages": {}})
        state = backfill.Progress.resume(previous, owner, STAMP)
        for folder in IMPORTS:
            assert state.window(folder) == (int((STAMP - timedelta(days=30)).timestamp()), int(STAMP.timestamp()))
    studio = account("gmail", "mistral_connector")
    state = backfill.Progress.resume("", studio, STAMP)
    assert list(state.pages) == ["SENT", "ARCHIVE"]
    state.pages.clear()
    assert not any("IMPORTED_" in step for step in backfill.Progress.resume(
        state.encode(), studio, STAMP + backfill.CHECK_INTERVAL).steps())
