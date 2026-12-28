"""Incremental inbox sync contracts; all providers are faked."""

import asyncio
import imaplib
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx
import pytest

from api.mail import secrets, sync, sync_connector, sync_gmail, sync_graph, sync_imap, sync_types
from support.fake_imap import FakeIMAP
from utils.mistral import MistralNotConfiguredError


@pytest.fixture(autouse=True)
def empty_connector_archive(monkeypatch):
    monkeypatch.setattr(sync_connector.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync_connector.message_access, "trash_conflicts", AsyncMock(return_value={}))
    monkeypatch.setattr(sync_connector.message_access, "archived_connector_members", AsyncMock(return_value=[]))


def account(provider="imap", auth_type="imap_password"):
    return SimpleNamespace(id="a", provider=provider, auth_type=auth_type, email_address="a@example.org",
                           created_at=datetime(2026, 1, 1, tzinfo=UTC))


@pytest.mark.anyio
async def test_connector_initial_history_is_distinct_from_incremental_deliveries(monkeypatch):
    delta = sync_types.SyncChanges(cursor='101', upserts=[{'provider_uid': 'new', 'labels_json': None}, {'provider_uid': 'overlap', 'labels_json': None}])
    history = sync_types.SyncChanges(cursor='101', upserts=[{'provider_uid': 'old', 'labels_json': None}, {'provider_uid': 'overlap', 'labels_json': None}], deferred_threads=['old-thread'], restored_members={'restored-thread': {}})
    monkeypatch.setattr(sync_connector, '_fetch_page', AsyncMock(return_value=delta))
    monkeypatch.setattr(sync_connector, '_history_page', AsyncMock(return_value=history))
    result = await sync_connector.fetch_changes(account('gmail', 'mistral_connector'), cursor='initial:[100,"next"]', folders=['INBOX'], limit=10, max_body_chars=100)
    assert {row['provider_uid'] for row in result.upserts} == {'new', 'old', 'overlap'}
    assert result.initial_history_uids == {'old', 'overlap'}
    assert result.initial_deferred_threads == {'old-thread', 'restored-thread'}


async def imap_run(monkeypatch, server, cursor="", known=None, limit=3):
    async def credentials(_):
        return {"imap_host": "example.org", "password": "secret"}
    async def password(_):
        return "secret"
    async def check(_):
        pass
    async def uids(*_):
        return known or {}
    monkeypatch.setattr(sync_imap.service, "load_credentials", credentials)
    monkeypatch.setattr(sync_imap.service, "imap_password", password)
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", check)
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: server)
    monkeypatch.setattr(sync_imap.message_access, "known_uids", uids)
    return await sync_imap.fetch_changes(account(), cursor=cursor, folders=["INBOX"], limit=limit, max_body_chars=100)


@pytest.mark.anyio
async def test_imap_first_sync_takes_newest_limit(monkeypatch):
    changes = await imap_run(monkeypatch, FakeIMAP(range(1, 7)))
    assert [m["provider_uid"] for m in changes.upserts] == ["4", "5", "6"]
    assert changes.full_rebuild


@pytest.mark.anyio
async def test_imap_incremental_fetches_only_new_uids(monkeypatch):
    changes = await imap_run(monkeypatch, FakeIMAP(range(118, 124)), "7:120")
    assert [m["provider_uid"] for m in changes.upserts] == ["121", "122", "123"]


@pytest.mark.anyio
@pytest.mark.parametrize("cursor", ["", "7:120"])
async def test_imap_poll_stores_valid_mail_amid_invalid_search_uids(monkeypatch, fake_store, caplog, cursor):
    class Server(FakeIMAP):
        def uid(self, command, *args):
            if command == "search":
                return "OK", [b"invalid +123 1_24 4294967296 " + b"9" * 5000, b"121"]
            return super().uid(command, *args)

    server = Server([121])
    owner = account()
    fake_store.accounts[owner.id] = owner
    await sync.sync_state_access.save_state(account_id=owner.id, cursor=cursor, status="ok")
    live_imap(monkeypatch, server)
    monkeypatch.setattr(sync.message_access, "rebuild_imap_uids", AsyncMock(return_value=set()))
    monkeypatch.setattr(sync.message_access, "delete_folder", AsyncMock(return_value=0))
    upsert = AsyncMock(return_value=SimpleNamespace(id="local-121"))
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)

    for _ in range(2):
        assert (await sync.sync_account(owner.id)).status == "ok"
        assert fake_store.states[owner.id].cursor == "7:121"
    upsert.assert_awaited_once()
    assert upsert.await_args.kwargs["provider_uid"] == "121"
    assert [cmd[1] for cmd in server.commands if cmd[0] == "fetch"] == ["121"]
    assert [record.getMessage() for record in caplog.records if record.name == sync_imap.__name__] == [
        "IMAP inbox search skipped 5 malformed UID tokens",
        "IMAP inbox search skipped 5 malformed UID tokens",
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("cursor", ["", "7:invalid", "6:120"])
async def test_imap_rebuild_keeps_inbox_when_all_search_uids_are_invalid(monkeypatch, fake_store, caplog, cursor):
    class Server(FakeIMAP):
        def uid(self, command, *args):
            if command == "search":
                return "OK", [b"invalid 0 4294967296"]
            return super().uid(command, *args)

    owner = account()
    existing = stored("local-120", "120", validity="6")
    fake_store.accounts[owner.id] = owner
    fake_store.messages[existing.id] = existing
    await sync.sync_state_access.save_state(account_id=owner.id, cursor=cursor, status="ok")
    server = Server([120])
    live_imap(monkeypatch, server)
    monkeypatch.setattr(sync.message_access, "rebuild_imap_uids", AsyncMock(return_value=set()))
    monkeypatch.setattr(sync.message_access, "imap_inbox_moves_in_generation", AsyncMock(return_value={}))
    delete_folder = AsyncMock(return_value=0)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)

    for _ in range(2):
        result = await sync.sync_account(owner.id)
        delete_folder.assert_not_awaited()
        assert (result.status, result.error_code, result.cursor) == ("error", "provider_error", cursor)
        assert fake_store.states[owner.id].cursor == cursor
        assert fake_store.messages[existing.id] == existing
    assert all(cmd[0] != "fetch" for cmd in server.commands)
    assert [record.getMessage() for record in caplog.records if record.name == sync_imap.__name__] == [
        "IMAP inbox search skipped 3 malformed UID tokens",
        "IMAP inbox search skipped 3 malformed UID tokens",
    ]


@pytest.mark.anyio
async def test_imap_rebuild_accepts_empty_search_reply(monkeypatch):
    changes = await imap_run(monkeypatch, FakeIMAP([]), "6:120")
    assert changes.full_rebuild
    assert changes.cursor == "7:0"
    assert changes.upserts == []


@pytest.mark.anyio
async def test_imap_incremental_cursor_stops_at_limit(monkeypatch):
    changes = await imap_run(monkeypatch, FakeIMAP(range(118, 124)), "7:120", limit=2)
    assert [m["provider_uid"] for m in changes.upserts] == ["121", "122"]
    assert changes.cursor == "7:122"


@pytest.mark.anyio
async def test_imap_uidvalidity_change_rebuilds(monkeypatch):
    assert (await imap_run(monkeypatch, FakeIMAP([1], validity=8), "7:120")).full_rebuild


@pytest.mark.anyio
async def test_imap_flags_update_read_state_and_detect_moved(monkeypatch):
    server = FakeIMAP([118, 120], flags={118: r"\Seen \Flagged"})
    changes = await imap_run(monkeypatch, server, "7:120", {"118": "a", "119": "b", "120": "c"})
    assert changes.read_updates["118"] is True
    assert changes.flag_updates["118"] is True
    assert changes.moved_out == ["119"]


@pytest.mark.anyio
async def test_imap_fetch_never_sets_seen(monkeypatch):
    server = FakeIMAP([1, 2], flags={2: r"\Seen \Flagged"})
    changes = await imap_run(monkeypatch, server)
    fetches = [str(c) for c in server.commands if c[0] == "fetch"]
    assert all("BODY.PEEK[]" in c and "RFC822)" not in c for c in fetches)
    assert changes.upserts[-1]["is_read"] and changes.upserts[-1]["is_flagged"]


def mock_client(monkeypatch, module, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))


async def token_setup(monkeypatch, module):
    async def credentials(_): return {}
    async def token(*_): return "test"
    monkeypatch.setattr(module.service, "load_credentials", credentials)
    monkeypatch.setattr(module.service, "valid_access_token", token)


@pytest.mark.anyio
async def test_gmail_history_404_triggers_full_rebuild(monkeypatch):
    await token_setup(monkeypatch, sync_gmail)
    def handler(request):
        if request.url.path.endswith("/history"):
            return httpx.Response(404)
        if request.url.path.endswith("/messages"):
            assert request.url.params["q"] == "in:inbox"
            return httpx.Response(200, json={"messages": []})
        return httpx.Response(200, json={"historyId": "42"})
    mock_client(monkeypatch, sync_gmail, handler)
    changes = await sync_gmail.fetch_changes(account("google", "oauth2"), cursor="1", folders=["INBOX"], limit=10, max_body_chars=100)
    assert changes.full_rebuild


@pytest.mark.anyio
async def test_graph_delta_removed_marks_moved_out(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    mock_client(monkeypatch, sync_graph, lambda request: httpx.Response(200, json={"value": [{"id": "old", "@removed": {"reason": "deleted"}}], "@odata.deltaLink": "https://graph.microsoft.com/v1.0/next"}))
    changes = await sync_graph.fetch_changes(account("microsoft", "oauth2"), cursor="https://graph.microsoft.com/v1.0/delta", folders=["INBOX"], limit=10, max_body_chars=100)
    assert changes.moved_out == ["old"]


@pytest.mark.anyio
async def test_connector_uses_after_query_and_reconciles_unread(monkeypatch):
    queries = []
    async def call(provider, tool, args):
        queries.append(args["query"])
        return {"threads": [{"id": "t"}]} if "after:" not in args["query"] else {"threads": []}
    async def known(*_): return {"m": "local"}
    async def get(_): return SimpleNamespace(thread_id="t", internal_date=None)
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known)
    monkeypatch.setattr(sync_connector.message_access, "get_message", get)
    changes = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="123", folders=["INBOX"], limit=10, max_body_chars=100)
    assert "in:inbox after:122" in queries
    assert changes.read_updates["m"] is False


@pytest.mark.anyio
async def test_sync_account_applies_changes_and_reports_new_ids(monkeypatch, fake_store):
    stored = {}
    async def get_account(_): return account()
    async def known(*_, session=None): return {"old": "local-old"}
    async def fetch(*_, **__):
        return sync_types.SyncChanges(upserts=[{"folder": "INBOX", "provider_uid": "old"}, {"folder": "INBOX", "provider_uid": "new"}], read_updates={"old": True}, flag_updates={"old": True}, moved_out=[], cursor="7:2", full_rebuild=False)
    async def upsert(**kwargs): return SimpleNamespace(id="local-new")
    async def set_state(id, *, session=None, **kwargs): stored[id] = kwargs
    monkeypatch.setattr(sync.account_access, "get_account", get_account)
    monkeypatch.setattr(sync.message_access, "known_uids", known)
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    monkeypatch.setattr(sync.message_access, "set_state", set_state)
    monkeypatch.setattr(sync.message_access, "stale_body_texts", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.message_access, "stale_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync_imap, "fetch_changes", fetch)
    result = await sync.sync_account("a")
    assert result.new_message_ids == ["local-new"]
    assert stored["local-old"] == {"is_read": True, "is_flagged": True, "imap_uidvalidity": "7"}


@pytest.mark.anyio
async def test_sync_moved_out_leaves_spam_untouched(monkeypatch, fake_store):
    from unittest.mock import AsyncMock
    from db.models.mail_message import MailMessage

    fake_store.accounts["a"] = account()
    fake_store.messages["m"] = MailMessage(id="m", account_id="a", provider_uid="old", folder="SPAM")
    async def known(account_id, folder, *, session=None):
        return {row.provider_uid: row.id for row in fake_store.messages.values() if row.account_id == account_id and row.folder == folder}
    monkeypatch.setattr(sync.message_access, "known_uids", known)
    monkeypatch.setattr(sync_imap, "fetch_changes", AsyncMock(return_value=sync_types.SyncChanges(moved_out=["old"], cursor="1")))
    result = await sync.sync_account("a")
    assert result.status == "ok"
    assert fake_store.messages["m"].folder == "SPAM"
    assert await sync.message_access.known_uids("a", "INBOX") == {}


@pytest.mark.anyio
async def test_connector_paginates_past_empty_threads(monkeypatch):
    calls = []
    async def call(provider, tool, args):
        calls.append((tool, args.copy()))
        if tool == "get_thread":
            return {"id": args["threadId"], "messages": [] if args["threadId"] == "empty" else [{"id": "m", "date": "2026-11-13T10:00:00+00:00", "labelIds": ["INBOX"]}]}
        if not args.get("pageToken"):
            return {"threads": [{"id": "empty"}], "nextPageToken": "next"}
        return {"threads": [{"id": "full"}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    async def known(*_): return {}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known)
    result = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="", folders=["INBOX"], limit=1, max_body_chars=100)
    assert [m["provider_uid"] for m in result.upserts] == ["m"]
    assert any(args.get("pageToken") == "next" for tool, args in calls if tool == "search_threads")


@pytest.mark.anyio
async def test_gmail_follows_all_history_pages(monkeypatch):
    await token_setup(monkeypatch, sync_gmail)
    requests = []
    def gmail(request):
        requests.append(request)
        if request.url.path.endswith("/history"):
            if not request.url.params.get("pageToken"):
                return httpx.Response(200, json={"historyId": "8", "nextPageToken": "p"})
            return httpx.Response(200, json={"historyId": "9", "history": [{"messagesDeleted": [{"message": {"id": "gone"}}]}]})
        return httpx.Response(404)
    mock_client(monkeypatch, sync_gmail, gmail)
    result = await sync_gmail.fetch_changes(account("google", "oauth2"), cursor="7", folders=["INBOX"], limit=2, max_body_chars=100)
    assert result.cursor == "9" and result.moved_out == ["gone"]
    assert any(r.url.params.get("pageToken") == "p" for r in requests)


@pytest.mark.anyio
async def test_graph_follows_next_link_until_delta(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    requests = []
    def graph(request):
        requests.append(str(request.url))
        if len(requests) == 1:
            return httpx.Response(200, json={"value": [], "@odata.nextLink": "https://graph.microsoft.com/v1.0/page2"})
        return httpx.Response(200, json={"value": [{"id": "gone", "@removed": {}}], "@odata.deltaLink": "https://graph.microsoft.com/v1.0/delta2"})
    mock_client(monkeypatch, sync_graph, graph)
    result = await sync_graph.fetch_changes(account("microsoft", "oauth2"), cursor="https://graph.microsoft.com/v1.0/delta", folders=["INBOX"], limit=1, max_body_chars=100)
    assert len(requests) == 2 and result.cursor.endswith("delta2")
    assert result.moved_out == ["gone"]


STORED_LINK = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken=test-only"


FRESH_LINK = "https://graph.microsoft.com/v1.0/fresh-delta"
NEXT_LINK = "https://graph.microsoft.com/v1.0/next-delta"


def checked_id(request):
    """The id of a single-message inbox check, or None for any other Graph request."""
    head, _, uid = request.url.path.rpartition("/")
    return uid if head.endswith("/mailFolders/inbox/messages") and uid != "delta" else None


def graph_reset(monkeypatch, reset, inbox, *, known=("a", "b", "gone"), answers=None):
    """Graph answers the stored link with ``reset``; ``inbox`` holds the ids Graph keeps in the inbox.

    The restarted round returns "a" and "new"; later rounds on the new delta link report no changes.
    ``answers`` overrides the reply to single-message checks by id; an exception there is raised.
    """
    requests = []
    def graph(request):
        requests.append(request)
        if str(request.url) == STORED_LINK:
            return reset
        if str(request.url) in (FRESH_LINK, NEXT_LINK):
            return httpx.Response(200, json={"value": [], "@odata.deltaLink": NEXT_LINK})
        uid = checked_id(request)
        if uid is not None:
            if answers and uid in answers:
                if isinstance(answers[uid], Exception):
                    raise answers[uid]
                return answers[uid]
            return httpx.Response(200, json={"id": uid}) if uid in inbox else httpx.Response(404)
        assert request.url.path.endswith("/inbox/messages/delta") and "$select" in request.url.params
        return httpx.Response(200, json={"value": [{"id": "a", "subject": "A"}, {"id": "new", "subject": "N"}],
                                         "@odata.deltaLink": FRESH_LINK})
    mock_client(monkeypatch, sync_graph, graph)
    if known is not None:
        monkeypatch.setattr(sync_graph.message_access, "known_uids", AsyncMock(return_value={uid: f"local-{uid}" for uid in known}))
    return requests


def checks(requests):
    return [uid for uid in map(checked_id, requests) if uid is not None]


GONE = httpx.Response(410, headers={"Location": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta?$deltatoken="})
EXPIRED = httpx.Response(400, json={"error": {"code": "syncStateNotFound", "message": "test-only"}})


async def poll(cursor, *, limit=10):
    return await sync_graph.fetch_changes(account("microsoft", "oauth2"), cursor=cursor, folders=["INBOX"], limit=limit, max_body_chars=100)


@pytest.mark.anyio
@pytest.mark.parametrize("reset", [GONE, EXPIRED], ids=["gone", "expired"])
async def test_graph_reset_restarts_the_delta_and_moves_out_only_mail_graph_no_longer_has(monkeypatch, reset):
    await token_setup(monkeypatch, sync_graph)
    requests = graph_reset(monkeypatch, reset, {"a", "b", "new"})
    changes = await poll(STORED_LINK)
    assert not changes.full_rebuild
    assert changes.cursor == FRESH_LINK
    assert [row["provider_uid"] for row in changes.upserts] == ["a", "new"]
    assert changes.moved_out == ["gone"]
    assert sorted(checks(requests)) == ["b", "gone"]


async def graph_owner_after_reset(fake_store, monkeypatch):
    """A Graph account whose stored delta link Graph no longer accepts, with three INBOX rows."""
    from db.models.mail_message import MailMessage
    from db.models.mail_sync_state import MailSyncState
    owner = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="me@example.test")
    fake_store.states[owner.id] = MailSyncState(account_id=owner.id, cursor=STORED_LINK)
    for uid in ("a", "b", "gone"):
        fake_store.messages[f"local-{uid}"] = MailMessage(id=f"local-{uid}", account_id=owner.id, provider_uid=uid, folder="INBOX",
                                                          body_version=sync.BODY_VERSION, thread_id=uid)
    await token_setup(monkeypatch, sync_graph)
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    async def upsert(*, account_id, provider_uid, folder, session=None, **fields):
        row = fake_store.messages.get(f"local-{provider_uid}")
        if row is None:
            row = fake_store.messages[f"local-{provider_uid}"] = MailMessage(id=f"local-{provider_uid}", account_id=account_id, provider_uid=provider_uid, folder=folder)
        return row
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    return owner


def folders(store):
    return {row.provider_uid: row.folder for row in store.messages.values()}


@pytest.mark.anyio
async def test_graph_sync_recovers_from_a_reset(monkeypatch, fake_store):
    owner = await graph_owner_after_reset(fake_store, monkeypatch)
    graph_reset(monkeypatch, GONE, {"a", "b", "new"}, known=None)
    result = await sync.sync_account(owner.id)
    assert (result.status, result.error_code) == ("ok", "")
    assert fake_store.states[owner.id].cursor == FRESH_LINK
    assert folders(fake_store) == {"a": "INBOX", "b": "INBOX", "gone": "ARCHIVE", "new": "INBOX"}


@pytest.mark.anyio
async def test_graph_sync_finishes_the_inbox_check_over_later_polls(monkeypatch, fake_store):
    owner = await graph_owner_after_reset(fake_store, monkeypatch)
    monkeypatch.setattr(sync_graph, "INBOX_CHECKS_PER_POLL", 1)
    graph_reset(monkeypatch, GONE, {"a", "b", "new"}, known=None)
    cursors = []
    for _ in range(3):
        assert (await sync.sync_account(owner.id)).status == "ok"
        cursors.append(fake_store.states[owner.id].cursor)
    assert cursors == [f"{sync_graph.INBOX_CHECK}b|{FRESH_LINK}", f"{sync_graph.INBOX_CHECK}gone|{NEXT_LINK}", NEXT_LINK]
    assert folders(fake_store) == {"a": "INBOX", "b": "INBOX", "gone": "ARCHIVE", "new": "INBOX"}


@pytest.mark.anyio
async def test_graph_reset_reports_a_mail_that_leaves_the_inbox_while_it_restarts(monkeypatch):
    """The mail leaves right after the restart's first request; the round or a later check must see it."""
    await token_setup(monkeypatch, sync_graph)
    inbox = ["a", "moving"]
    clock = {"tick": 0.0, "baseline": None, "removed": None}
    order = []
    def graph(request):
        clock["tick"] += 1
        url, path = str(request.url), request.url.path
        if url == STORED_LINK:
            return GONE
        uid = checked_id(request)
        if uid is not None:
            order.append("check")
            return httpx.Response(200, json={"id": uid}) if uid in inbox else httpx.Response(404)
        if path.endswith("/inbox/messages/delta"):
            clock["baseline"] = clock["tick"]
            order.append("delta")
            answer = {"value": [{"id": uid, "subject": uid} for uid in inbox], "@odata.deltaLink": FRESH_LINK}
        else:
            # Later rounds report what changed after the baseline.
            gone = clock["removed"] is not None and clock["removed"] > clock["baseline"]
            answer = {"value": [{"id": "moving", "@removed": {}}] if gone else [], "@odata.deltaLink": NEXT_LINK}
        if clock["removed"] is None:
            inbox.remove("moving")
            clock["removed"] = clock["tick"] + 0.5
        return httpx.Response(200, json=answer)
    mock_client(monkeypatch, sync_graph, graph)
    monkeypatch.setattr(sync_graph.message_access, "known_uids", AsyncMock(return_value={"a": "local-a", "moving": "local-moving"}))
    first = await poll(STORED_LINK)
    second = await poll(first.cursor)
    assert order[0] == "delta"
    assert "moving" in set(first.moved_out) | set(second.moved_out)
    assert "a" not in set(first.moved_out) | set(second.moved_out)


@pytest.mark.anyio
async def test_graph_reset_checks_stored_mail_in_bounded_steps_until_done(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    monkeypatch.setattr(sync_graph, "INBOX_CHECKS_PER_POLL", 2)
    requests = graph_reset(monkeypatch, GONE, {"a", "b", "c", "d", "new"}, known=("a", "b", "c", "d", "gone"))
    cursor, results, per_poll = STORED_LINK, [], []
    for _ in range(3):
        before = len(checks(requests))
        changes = await poll(cursor)
        cursor = changes.cursor
        results.append((changes.moved_out, cursor))
        per_poll.append(len(checks(requests)) - before)
    assert results == [([], f"{sync_graph.INBOX_CHECK}c|{FRESH_LINK}"), (["gone"], NEXT_LINK), ([], NEXT_LINK)]
    assert per_poll == [2, 2, 0]
    assert checks(requests) == ["b", "c", "d", "gone"]


@pytest.mark.anyio
async def test_graph_reset_checks_the_inbox_after_the_round_reaches_its_delta_link(monkeypatch):
    """A stored mail leaves while the restarted round still pages; the round never returns it."""
    await token_setup(monkeypatch, sync_graph)
    inbox = {"a", "b", "late"}
    page_two = "https://graph.microsoft.com/v1.0/delta-page-2"
    checked = []
    def graph(request):
        url, path = str(request.url), request.url.path
        if url == STORED_LINK:
            return GONE
        uid = checked_id(request)
        if uid is not None:
            checked.append(uid)
            return httpx.Response(200, json={"id": uid}) if uid in inbox else httpx.Response(404)
        if path.endswith("/inbox/messages/delta"):
            return httpx.Response(200, json={"value": [{"id": "a", "subject": "A"}], "@odata.nextLink": page_two})
        assert url == page_two
        return httpx.Response(200, json={"value": [{"id": "b", "subject": "B"}], "@odata.deltaLink": NEXT_LINK})
    mock_client(monkeypatch, sync_graph, graph)
    monkeypatch.setattr(sync_graph.message_access, "known_uids", AsyncMock(return_value={uid: f"local-{uid}" for uid in ("a", "b", "late")}))
    first = await poll(STORED_LINK, limit=1)
    assert (first.moved_out, first.cursor, checked) == ([], f"{sync_graph.INBOX_CHECK}|{page_two}", [])
    inbox.remove("late")
    second = await poll(first.cursor, limit=1)
    assert (second.moved_out, second.cursor, sorted(checked)) == (["late"], NEXT_LINK, ["a", "late"])


@pytest.mark.anyio
async def test_graph_inbox_check_keeps_mail_that_graph_cannot_look_up(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    graph_reset(monkeypatch, GONE, {"a", "new"}, answers={"b": httpx.Response(400, json={"error": {"code": "ErrorInvalidIdMalformed"}})})
    changes = await poll(STORED_LINK)
    assert (changes.moved_out, changes.cursor) == (["gone"], FRESH_LINK)


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [httpx.Response(503), httpx.Response(429), httpx.ReadTimeout("test-only")], ids=["server", "throttled", "timeout"])
@pytest.mark.parametrize(("failing", "resume_after"), [("b", ""), ("gone", "b")], ids=["first", "later"])
async def test_graph_inbox_check_pauses_on_a_graph_error_and_keeps_the_delta(monkeypatch, caplog, failure, failing, resume_after):
    await token_setup(monkeypatch, sync_graph)
    monkeypatch.setattr(sync_graph, "_INBOX_CHECK_CONCURRENCY", 1)
    answers = {failing: failure}
    requests = graph_reset(monkeypatch, GONE, {"a", "b", "new"}, answers=answers)
    first = await poll(STORED_LINK)
    assert [row["provider_uid"] for row in first.upserts] == ["a", "new"]
    assert first.cursor == f"{sync_graph.INBOX_CHECK}{resume_after}|{FRESH_LINK}"
    assert first.moved_out == []
    assert checks(requests) == ["b", "gone"][:["b", "gone"].index(failing) + 1]
    assert "Graph inbox check paused" in caplog.text
    answers.clear()
    second = await poll(first.cursor)
    assert (second.moved_out, second.cursor) == (["gone"], NEXT_LINK)


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [httpx.Response(429), httpx.Response(503), httpx.ReadTimeout("test-only")], ids=["throttled", "server", "timeout"])
async def test_graph_inbox_check_starts_no_more_checks_after_a_graph_error(monkeypatch, caplog, failure):
    """Checks run side by side; once one fails, only the checks already sent may still finish."""
    await token_setup(monkeypatch, sync_graph)
    stored = [f"m{index:02}" for index in range(20)]
    checked = []
    async def graph(request):
        if str(request.url) == STORED_LINK:
            return GONE
        uid = checked_id(request)
        if uid is None:
            return httpx.Response(200, json={"value": [{"id": "new", "subject": "N"}], "@odata.deltaLink": FRESH_LINK})
        checked.append(uid)
        await asyncio.sleep(0)  # Let the other checks start before this one answers.
        if uid == "m02":
            if isinstance(failure, Exception):
                raise failure
            return failure
        return httpx.Response(200, json={"id": uid})
    mock_client(monkeypatch, sync_graph, graph)
    monkeypatch.setattr(sync_graph.message_access, "known_uids", AsyncMock(return_value={uid: f"local-{uid}" for uid in stored}))
    changes = await poll(STORED_LINK)
    assert [row["provider_uid"] for row in changes.upserts] == ["new"]
    assert (changes.moved_out, changes.cursor) == ([], f"{sync_graph.INBOX_CHECK}m01|{FRESH_LINK}")
    assert len(checked) <= stored.index("m02") + sync_graph._INBOX_CHECK_CONCURRENCY
    assert "Graph inbox check paused" in caplog.text


@pytest.mark.anyio
async def test_graph_inbox_check_stops_at_its_time_budget_and_keeps_the_delta(monkeypatch, caplog):
    """Two checks answer at once, the others hang; the poll ends at the budget with what it has."""
    await token_setup(monkeypatch, sync_graph)
    monkeypatch.setattr(sync_graph, "INBOX_CHECK_SECONDS", 0.05)
    stored = [f"m{index:02}" for index in range(8)]
    async def graph(request):
        if str(request.url) == STORED_LINK:
            return GONE
        uid = checked_id(request)
        if uid is None:
            return httpx.Response(200, json={"value": [{"id": "new", "subject": "N"}], "@odata.deltaLink": FRESH_LINK})
        await asyncio.sleep(0 if uid in ("m00", "m01") else 2)
        return httpx.Response(404) if uid == "m00" else httpx.Response(200, json={"id": uid})
    mock_client(monkeypatch, sync_graph, graph)
    monkeypatch.setattr(sync_graph.message_access, "known_uids", AsyncMock(return_value={uid: f"local-{uid}" for uid in stored}))
    started = time.monotonic()
    changes = await poll(STORED_LINK)
    assert time.monotonic() - started < 1
    assert [row["provider_uid"] for row in changes.upserts] == ["new"]
    assert (changes.moved_out, changes.cursor) == (["m00"], f"{sync_graph.INBOX_CHECK}m01|{FRESH_LINK}")
    assert "Graph inbox check paused" in caplog.text


def inbox_check(after, stuck="", failed_polls=0, link=NEXT_LINK):
    return sync_graph._InboxCheck(after, stuck, failed_polls).cursor(link)


async def polls(count, cursor=STORED_LINK, *, before_each=None):
    results = []
    for index in range(count):
        if before_each:
            before_each(index)
        changes = await poll(cursor)
        cursor = changes.cursor
        results.append((changes.moved_out, cursor))
    return results


@pytest.mark.anyio
@pytest.mark.parametrize("refusal", [httpx.Response(403), httpx.Response(409)], ids=["forbidden", "conflict"])
async def test_graph_inbox_check_keeps_a_mail_graph_refuses_poll_after_poll(monkeypatch, caplog, refusal):
    await token_setup(monkeypatch, sync_graph)
    monkeypatch.setattr(sync_graph, "_INBOX_CHECK_CONCURRENCY", 1)
    graph_reset(monkeypatch, GONE, {"a", "new"}, answers={"b": refusal})
    limit = sync_graph.INBOX_CHECK_FAILED_POLLS
    # After the first poll the delta no longer returns "a", so the check answers it and stops at "b".
    stalled = [([], inbox_check("", "b", 1, FRESH_LINK))] + [([], inbox_check("a", "b", count)) for count in range(2, limit)]
    assert await polls(limit + 1) == [*stalled, ([], inbox_check("b")), (["gone"], NEXT_LINK)]
    assert "Graph inbox check skipped" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("busy", [httpx.Response(408), httpx.Response(429), httpx.Response(500), httpx.Response(501), httpx.Response(503),
                                  httpx.ReadTimeout("test-only"), httpx.ConnectError("test-only")],
                         ids=["request-timeout", "throttled", "server", "not-implemented", "unavailable", "timeout", "connect"])
async def test_graph_inbox_check_never_skips_a_mail_while_graph_is_busy(monkeypatch, caplog, busy):
    await token_setup(monkeypatch, sync_graph)
    monkeypatch.setattr(sync_graph, "_INBOX_CHECK_CONCURRENCY", 1)
    graph_reset(monkeypatch, GONE, {"a", "new"}, answers={"b": busy})
    results = await polls(sync_graph.INBOX_CHECK_FAILED_POLLS + 2)
    assert results == [([], inbox_check("", link=FRESH_LINK))] + [([], inbox_check("a"))] * (sync_graph.INBOX_CHECK_FAILED_POLLS + 1)
    assert "Graph inbox check skipped" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(("recovered", "archived"), [(httpx.Response(404), ["b", "gone"]), (None, ["gone"])], ids=["left", "still-there"])
async def test_graph_inbox_check_waits_at_a_mail_with_server_errors_until_graph_answers(monkeypatch, caplog, recovered, archived):
    """A server error says nothing about the mail: the check never goes past it, and finishes once Graph answers."""
    await token_setup(monkeypatch, sync_graph)
    monkeypatch.setattr(sync_graph, "_INBOX_CHECK_CONCURRENCY", 1)
    answers = {"b": httpx.Response(500)}
    graph_reset(monkeypatch, GONE, {"a", "b", "new"}, answers=answers)
    results = await polls(sync_graph.INBOX_CHECK_FAILED_POLLS + 2)
    assert results == [([], inbox_check("", link=FRESH_LINK))] + [([], inbox_check("a"))] * (sync_graph.INBOX_CHECK_FAILED_POLLS + 1)
    assert "Graph inbox check skipped" not in caplog.text
    answers.clear()
    if recovered is not None:
        answers["b"] = recovered
    changes = await poll(results[-1][1])
    assert (changes.moved_out, changes.cursor) == (archived, NEXT_LINK)


@pytest.mark.anyio
async def test_graph_inbox_check_busy_answers_neither_count_nor_reset_a_refusal(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    monkeypatch.setattr(sync_graph, "_INBOX_CHECK_CONCURRENCY", 1)
    monkeypatch.setattr(sync_graph, "INBOX_CHECK_FAILED_POLLS", 3)
    answers = {}
    graph_reset(monkeypatch, GONE, {"a", "new"}, answers=answers)
    sequence = [httpx.Response(403), httpx.Response(500), httpx.Response(403), httpx.Response(403), httpx.Response(403)]
    results = await polls(5, before_each=lambda index: answers.update(b=sequence[index]))
    assert results == [([], inbox_check("", "b", 1, FRESH_LINK)), ([], inbox_check("a", "b", 1)), ([], inbox_check("a", "b", 2)),
                       ([], inbox_check("b")), (["gone"], NEXT_LINK)]


@pytest.mark.anyio
async def test_graph_inbox_check_asks_again_until_a_mail_failed_on_enough_polls(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    monkeypatch.setattr(sync_graph, "_INBOX_CHECK_CONCURRENCY", 1)
    answers = {"b": httpx.Response(403)}
    graph_reset(monkeypatch, GONE, {"a", "new"}, answers=answers)
    cursor = STORED_LINK
    for _ in range(sync_graph.INBOX_CHECK_FAILED_POLLS - 1):
        cursor = (await poll(cursor)).cursor
    answers.clear()
    changes = await poll(cursor)
    assert (changes.moved_out, changes.cursor) == (["b", "gone"], NEXT_LINK)


def test_graph_inbox_check_cursor_keeps_ids_with_separators():
    pending = sync_graph._InboxCheck("x|y/z=;", stuck="s;t|", failed_polls=2)
    cursor = pending.cursor(NEXT_LINK)
    assert sync_graph._split_cursor(cursor) == (pending, NEXT_LINK)
    assert cursor[cursor.index("|") + 1:] == NEXT_LINK  # What the rollback note strips relies on this.
    plain = f"{sync_graph.INBOX_CHECK}{quote('x|y/z=', safe='')}|{NEXT_LINK}"
    assert sync_graph._split_cursor(plain) == (sync_graph._InboxCheck("x|y/z="), NEXT_LINK)
    assert sync_graph._split_cursor(NEXT_LINK) == (None, NEXT_LINK)


@pytest.mark.anyio
@pytest.mark.parametrize("answer", [
    httpx.Response(400, json={"error": {"code": "badRequest"}}),
    httpx.Response(404, text="not json"),
    httpx.Response(500),
], ids=["other-code", "no-json", "server"])
async def test_graph_other_errors_on_the_stored_link_are_not_a_reset(monkeypatch, answer):
    await token_setup(monkeypatch, sync_graph)
    requests = graph_reset(monkeypatch, answer, {"a"})
    with pytest.raises(httpx.HTTPStatusError):
        await sync_graph.fetch_changes(account("microsoft", "oauth2"), cursor=STORED_LINK, folders=["INBOX"], limit=10, max_body_chars=100)
    assert len(requests) == 1


@pytest.mark.anyio
async def test_graph_reset_on_a_fresh_enumeration_fails_instead_of_looping(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    requests = []
    def graph(request):
        requests.append(request)
        return GONE
    mock_client(monkeypatch, sync_graph, graph)
    with pytest.raises(Exception):
        await sync_graph.fetch_changes(account("microsoft", "oauth2"), cursor="", folders=["INBOX"], limit=10, max_body_chars=100)
    assert len(requests) == 1


@pytest.mark.anyio
async def test_graph_first_sync_selects_reply_to(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    requests = []
    def graph(request):
        requests.append(request)
        return httpx.Response(200, json={"value": [], "@odata.deltaLink": "https://graph.microsoft.com/v1.0/delta"})
    mock_client(monkeypatch, sync_graph, graph)
    await sync_graph.fetch_changes(account("microsoft", "oauth2"), cursor="", folders=["INBOX"], limit=5, max_body_chars=100)
    assert "replyTo" in requests[0].url.params["$select"].split(",")


@pytest.mark.anyio
async def test_connector_backlog_and_boundary_progress(monkeypatch):
    from datetime import UTC, datetime
    import re
    known = {"old": "old"}
    messages = {str(i): i for i in range(101, 106)}
    messages["old"] = 100
    async def known_uids(*_): return dict(known)
    async def get(_): return None
    async def call(provider, tool, args):
        if tool == "get_thread":
            uid = args["threadId"]
            date = datetime.fromtimestamp(messages[uid], UTC).isoformat()
            return {"id": uid, "messages": [{"id": uid, "date": date, "labelIds": ["INBOX"]}]}
        query = args["query"]
        if "newer_than" in query:
            return {"threads": []}
        after = re.search(r"after:(-?\d+)", query)
        before = re.search(r"before:(-?\d+)", query)
        ids = [uid for uid, ts in sorted(messages.items(), key=lambda item: -item[1]) if (not after or ts > int(after.group(1))) and (not before or ts < int(before.group(1)))]
        return {"threads": [{"id": uid} for uid in ids]}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known_uids)
    monkeypatch.setattr(sync_connector.message_access, "get_message", get)
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    cursor = "100"
    for _ in range(3):
        changes = await sync_connector.fetch_changes(account("gmail", "connector"), cursor=cursor, folders=["INBOX"], limit=2, max_body_chars=100)
        assert len(changes.upserts) <= 2
        known.update({m["provider_uid"]: m["provider_uid"] for m in changes.upserts})
        cursor = changes.cursor
    assert set(known) == set(messages)
    assert cursor == "105"
    known.clear()
    known.update({"105": "105", "104": "104"})
    changes = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="105:100:104", folders=["INBOX"], limit=2, max_body_chars=100)
    assert {m["provider_uid"] for m in changes.upserts} == {"102", "103"}
    assert changes.cursor == "105:100:102"
    messages["same-second"] = 105
    known.update({"102": "102", "103": "103"})
    changes = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="105", folders=["INBOX"], limit=2, max_body_chars=100)
    assert [m["provider_uid"] for m in changes.upserts] == ["same-second"]


@pytest.mark.anyio
async def test_connector_invalid_cursor_rescans_without_removing_links(monkeypatch):
    async def known(*_): return {}
    async def call(*_): return {"threads": []}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known)
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    result = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="not-a-cursor", folders=["INBOX"], limit=2, max_body_chars=100)
    assert not result.full_rebuild and result.cursor == "0"


@pytest.mark.anyio
async def test_gmail_stops_at_history_page_boundary(monkeypatch):
    await token_setup(monkeypatch, sync_gmail)
    def handler(request):
        if request.url.path.endswith("/history"):
            assert request.url.params["maxResults"] == "1"
            return httpx.Response(200, json={"historyId": "99", "history": [{"id": "11", "messagesDeleted": [{"message": {"id": "gone"}}]}], "nextPageToken": "next"})
        return httpx.Response(404)
    mock_client(monkeypatch, sync_gmail, handler)
    result = await sync_gmail.fetch_changes(account("google", "oauth2"), cursor="10", folders=["INBOX"], limit=1, max_body_chars=100)
    assert result.cursor == "11" and result.moved_out == ["gone"]


@pytest.mark.anyio
async def test_graph_stops_at_page_boundary(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"value": [{"id": "a", "@removed": {}}, {"id": "b", "@removed": {}}], "@odata.nextLink": "https://graph.microsoft.com/v1.0/next"})
    mock_client(monkeypatch, sync_graph, handler)
    result = await sync_graph.fetch_changes(account("microsoft", "oauth2"), cursor="https://graph.microsoft.com/v1.0/delta", folders=["INBOX"], limit=1, max_body_chars=100)
    assert result.cursor.endswith("/next") and result.moved_out == ["a", "b"]
    assert result.initial_pending
    assert len(calls) == 1 and calls[0].headers["Prefer"] == "odata.maxpagesize=1"


@pytest.mark.anyio
async def test_graph_rejects_network_path_delta_link(monkeypatch):
    await token_setup(monkeypatch, sync_graph)
    requests = []
    def graph(request):
        requests.append(request)
        return httpx.Response(200, json={"value": [], "@odata.nextLink": "//evil.example/path"})
    mock_client(monkeypatch, sync_graph, graph)
    with pytest.raises(ValueError):
        await sync_graph.fetch_changes(account("microsoft", "oauth2"), cursor="", folders=["INBOX"], limit=1, max_body_chars=100)
    assert len(requests) == 1


@pytest.mark.anyio
async def test_sync_error_stores_code_not_provider_text(fake_store, monkeypatch):
    async def get_account(_): return account()
    async def fetch(*_, **__): raise ValueError("token=abc failed")
    monkeypatch.setattr(sync.account_access, "get_account", get_account)
    monkeypatch.setattr(sync_imap, "fetch_changes", fetch)
    result = await sync.sync_account("a")
    assert result.error_code == "provider_error"
    assert fake_store.states["a"].last_error == "provider_error"


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [1, 2])
async def test_connector_whole_thread_frontier_preserves_backlog(monkeypatch, limit):
    from datetime import UTC, datetime
    import re

    threads = {"x": [("outside", 900), ("new", 2000)], "y": [("backlog", 1900)]}
    known = {}
    async def known_uids(*_): return dict(known)
    async def get(_): return None
    async def call(provider, tool, args):
        if tool == "get_thread":
            return {"messages": [{"id": uid, "date": datetime.fromtimestamp(ts, UTC).isoformat(), "labelIds": ["INBOX"]} for uid, ts in threads[args["threadId"]]]}
        query = args["query"]
        if "newer_than" in query:
            return {"threads": []}
        after = re.search(r"after:(-?\d+)", query)
        before = re.search(r"before:(-?\d+)", query)
        matching = [(name, max(ts for _, ts in messages)) for name, messages in threads.items()
                    if any((not after or ts > int(after.group(1))) and (not before or ts < int(before.group(1))) for _, ts in messages)]
        return {"threads": [{"id": name} for name, _ in sorted(matching, key=lambda item: -item[1])]}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known_uids)
    monkeypatch.setattr(sync_connector.message_access, "get_message", get)
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    cursor = "1000"
    for _ in range(5):
        changes = await sync_connector.fetch_changes(account("gmail", "connector"), cursor=cursor, folders=["INBOX"], limit=limit, max_body_chars=100)
        known.update({m["provider_uid"]: m["provider_uid"] for m in changes.upserts})
        cursor = changes.cursor
        parts = cursor.split(":")
        if len(parts) == 3:
            assert int(parts[2]) >= int(parts[1])
        else:
            break
    assert set(known) == {"new", "backlog"}
    assert cursor == "2000"


@pytest.mark.anyio
async def test_connector_gap_skips_messages_outside_window_without_budget(monkeypatch):
    from datetime import UTC, datetime

    async def known(*_): return {}
    async def call(provider, tool, args):
        if tool == "get_thread":
            stamps = [("above", 3000), ("inside", 1500)] if args["threadId"] == "x" else [("other", 1400)]
            return {"messages": [{"id": uid, "date": datetime.fromtimestamp(ts, UTC).isoformat(), "labelIds": ["INBOX"]} for uid, ts in stamps]}
        query = args["query"]
        if "before:" in query:
            return {"threads": [{"id": "x"}, {"id": "y"}]}
        return {"threads": []}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known)
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    result = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="2500:1000:2000", folders=["INBOX"], limit=2, max_body_chars=100)
    assert {m["provider_uid"] for m in result.upserts} == {"inside", "other"}
    assert result.cursor == "2500"


@pytest.mark.anyio
async def test_connector_one_second_gap_is_kept(monkeypatch):
    from datetime import UTC, datetime
    import re

    threads = {"t1": [("a", 1500)], "t2": [("1000b", 1000)], "t3": [("1000c", 1000)]}
    known = {}
    async def known_uids(*_): return dict(known)
    async def get(_): return None
    async def call(provider, tool, args):
        if tool == "get_thread":
            return {"messages": [{"id": uid, "date": datetime.fromtimestamp(ts, UTC).isoformat(), "labelIds": ["INBOX"]} for uid, ts in threads[args["threadId"]]]}
        query = args["query"]
        if "newer_than" in query:
            return {"threads": []}
        after = re.search(r"after:(-?\d+)", query)
        before = re.search(r"before:(-?\d+)", query)
        matching = [name for name, messages in threads.items()
                    if any((not after or ts > int(after.group(1))) and (not before or ts < int(before.group(1))) for _, ts in messages)]
        return {"threads": [{"id": name} for name in sorted(matching, key=lambda name: -max(ts for _, ts in threads[name]))]}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known_uids)
    monkeypatch.setattr(sync_connector.message_access, "get_message", get)
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    first = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="1000", folders=["INBOX"], limit=2, max_body_chars=100)
    assert first.cursor == "1500:1000:1000"
    known.update({m["provider_uid"]: m["provider_uid"] for m in first.upserts})
    second = await sync_connector.fetch_changes(account("gmail", "connector"), cursor=first.cursor, folders=["INBOX"], limit=2, max_body_chars=100)
    assert [m["provider_uid"] for m in second.upserts] == ["1000c"]
    assert second.cursor == "1500"


@pytest.mark.anyio
@pytest.mark.parametrize(("exception_type", "code"), [(sync_imap.imaplib.IMAP4.abort, "unreachable"), (sync_imap.imaplib.IMAP4.readonly, "unreachable"), (sync_imap.imaplib.IMAP4.error, "auth_expired")])
async def test_imap_login_error_classification(fake_store, monkeypatch, exception_type, code):
    class Server:
        def login(self, *_): raise exception_type("login failed")
        def logout(self): pass
    async def get_account(_): return account()
    async def credentials(_): return {"imap_host": "example.org"}
    async def password(_): return "placeholder"
    async def check(_): pass
    monkeypatch.setattr(sync.account_access, "get_account", get_account)
    monkeypatch.setattr(sync_imap.service, "load_credentials", credentials)
    monkeypatch.setattr(sync_imap.service, "imap_password", password)
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", check)
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: Server())
    result = await sync.sync_account("a")
    assert result.error_code == code
    assert fake_store.states["a"].last_error == code


@pytest.mark.anyio
async def test_imap_login_with_non_ascii_password_is_an_expired_login_without_leaking(fake_store, monkeypatch, caplog):
    password = "test-only-pässwörd"

    class Server:
        def login(self, user, secret):
            # imaplib encodes the LOGIN command as ASCII.
            f"LOGIN {user} {secret}".encode("ascii")
        def logout(self): pass
    async def get_account(_): return account()
    async def credentials(_): return {"imap_host": "example.org"}
    async def imap_password(_): return password
    async def check(_): pass
    monkeypatch.setattr(sync.account_access, "get_account", get_account)
    monkeypatch.setattr(sync_imap.service, "load_credentials", credentials)
    monkeypatch.setattr(sync_imap.service, "imap_password", imap_password)
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", check)
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: Server())
    with caplog.at_level("DEBUG"):
        result = await sync.sync_account("a")
    assert result.status == "error"
    assert result.error_code == "auth_expired"
    assert fake_store.states["a"].last_error == "auth_expired"
    for fragment in (password, "test-only", "pässwörd", "ä", "ö", "\\xe4", "\\xf6"):
        assert fragment not in caplog.text


@pytest.mark.anyio
async def test_connector_skips_messages_without_inbox_label(monkeypatch):
    async def known(*_): return {}
    async def call(provider, tool, args):
        if tool == "get_thread":
            return {"id": "t", "messages": [
                {"id": "in", "date": "1970-01-01T00:01:40+00:00", "labelIds": ["INBOX"]},
                {"id": "self", "date": "1970-01-01T00:02:40+00:00", "labelIds": ["SENT", "INBOX"]},
                {"id": "sent", "date": "1970-01-01T00:03:20+00:00", "labelIds": ["SENT"]},
            ]}
        return {"threads": [{"id": "t"}]}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known)
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    result = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="", folders=["INBOX"], limit=10, max_body_chars=100)
    assert [m["provider_uid"] for m in result.upserts] == ["in", "self"]
    assert result.cursor == "200"


@pytest.mark.anyio
async def test_connector_scan_uses_per_message_listing_when_full_labels_are_missing(monkeypatch):
    async def known(*_): return {}
    async def call(provider, tool, args):
        if tool == "get_thread":
            return {"id": "t", "messages": [
                {"id": "missing", "date": "1970-01-01T00:01:40+00:00"},
                {"id": "none", "date": "1970-01-01T00:03:20+00:00", "labelIds": None},
            ]}
        return {"threads": [{"id": "t", "messages": [
            {"id": "missing", "labelIds": ["INBOX", "UNREAD", "STARRED"]}, {"id": "none", "labelIds": ["INBOX"]},
        ]}]}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known)
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    result = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="", folders=["INBOX"], limit=10, max_body_chars=100)
    assert [m["provider_uid"] for m in result.upserts] == ["missing", "none"]
    assert [(row["is_read"], row["is_flagged"], json.loads(row["labels_json"])) for row in result.upserts] == [
        (False, True, ["INBOX", "UNREAD", "STARRED"]), (True, False, ["INBOX"]),
    ]


@pytest.mark.anyio
async def test_connector_history_archives_an_old_indexed_sibling(monkeypatch):
    stamp = datetime(2024, 1, 1, tzinfo=UTC)
    options = {"folders": ["INBOX"], "limit": 10, "max_body_chars": 100}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={"archived": "local"}))
    monkeypatch.setattr(sync_connector.message_access, "get_message", AsyncMock(return_value=SimpleNamespace(
        thread_id="historic", internal_date=stamp)))

    async def provider(_, tool, args):
        if tool == "search_threads":
            return {"threads": [{"id": "historic"}] if args.get("pageToken") == "older" else []}
        return {"id": "historic", "messages": [
            {"id": "archived", "date": stamp.isoformat(), "labelIds": ["STARRED"]},
            {"id": "still-here", "date": stamp.isoformat(), "labelIds": ["INBOX"]},
        ]}

    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    changes = await sync_connector.fetch_changes(account("gmail", "connector"),
        cursor='initial:["1800000000", "older"]', **options)
    assert changes.cursor == "1800000000"
    assert changes.moved_out == ["archived"]
    assert [row["provider_uid"] for row in changes.upserts] == ["still-here"]


async def connector_reconciliation(monkeypatch, threads, unread_threads):
    queries = []
    async def known(*_): return {"a": "a", "b": "b"}
    async def get(_): return SimpleNamespace(thread_id="t", internal_date=None)
    async def call(provider, tool, args):
        query = args["query"]
        queries.append(query)
        if "after:" in query: return {"threads": []}
        if "is:unread" in query: return {"threads": unread_threads}
        return {"threads": threads}
    monkeypatch.setattr(sync_connector.message_access, "known_uids", known)
    monkeypatch.setattr(sync_connector.message_access, "get_message", get)
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    result = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="123", folders=["INBOX"], limit=10, max_body_chars=100)
    return result, queries


@pytest.mark.anyio
async def test_connector_reconciles_read_state_per_message(monkeypatch):
    result, queries = await connector_reconciliation(monkeypatch, [{"id": "t", "messages": [
        {"id": "a", "labelIds": ["INBOX", "UNREAD"]}, {"id": "b", "labelIds": ["INBOX"]},
    ]}], [{"id": "t"}])
    assert result.read_updates == {"a": False, "b": True}
    assert not any("is:unread" in query for query in queries)


@pytest.mark.anyio
async def test_connector_archived_sibling_is_moved_out(monkeypatch):
    result, queries = await connector_reconciliation(monkeypatch, [{"id": "t", "messages": [
        {"id": "a", "labelIds": ["INBOX"]}, {"id": "b", "labelIds": []},
    ]}], [])
    assert result.moved_out == ["b"]
    assert result.read_updates == {"a": True}
    assert not any("is:unread" in query for query in queries)


@pytest.mark.anyio
async def test_connector_reconcile_unknown_labels_uses_thread_state(monkeypatch):
    result, queries = await connector_reconciliation(monkeypatch, [{"id": "t", "messages": [
        {"id": "a"}, {"id": "b", "labelIds": None},
    ]}], [{"id": "t"}])
    assert result.moved_out == []
    assert result.read_updates == {"a": False, "b": False}
    assert "is:unread in:inbox newer_than:14d" in queries


@pytest.mark.anyio
async def test_connector_falls_back_to_thread_state_without_messages(monkeypatch):
    result, queries = await connector_reconciliation(monkeypatch, [{"id": "t"}], [{"id": "t"}])
    assert result.read_updates == {"a": False, "b": False}
    assert "is:unread in:inbox newer_than:14d" in queries


@pytest.mark.parametrize(("failure", "code"), [
    (MistralNotConfiguredError("private data"), "mistral_not_configured"),
    (secrets.WorkspaceSecretAccessDeniedError("private data"), "secret_access_denied"),
])
def test_missing_mistral_access_is_not_an_expired_login(failure, code):
    assert sync._error_code(failure) == code


@pytest.mark.parametrize(("failure", "code"), [
    (sync.netguard.ResolutionFailedError("test-only"), "unreachable"),
    (sync.netguard.BlockedAddressError("test-only"), "host_not_allowed"),
], ids=["lookup-failed", "blocked"])
def test_a_failed_lookup_can_be_retried_but_a_blocked_host_cannot(failure, code):
    assert sync._error_code(failure) == code


# Bodies stored by an older text extraction are re-read in place: same row, new text, insight dropped.
def stored(id, uid, *, version=0, body="", rfc="", thread="t1", validity=None):
    from db.models.mail_message import MailMessage
    return MailMessage(id=id, account_id="a", provider_uid=uid, folder="INBOX", body_text=body, snippet=body, body_version=version, rfc_message_id=rfc, thread_id=thread, imap_uidvalidity=validity)


def refresh_store(monkeypatch, fake_store, rows, fetch_bodies, upserts=()):
    fake_store.accounts["a"] = account()
    for row in rows:
        fake_store.messages[row.id] = row
        fake_store.insights[row.id] = "old insight"
    async def known(account_id, folder, *, session=None):
        return {row.provider_uid: row.id for row in fake_store.messages.values() if row.account_id == account_id and row.folder == folder}
    async def upsert(*, account_id, provider_uid, body_version, drop_insight=False, **fields):
        row = next(row for row in fake_store.messages.values() if row.provider_uid == provider_uid)
        row.body_text, row.body_version = fields["body_text"], body_version
        if drop_insight:
            fake_store.insights.pop(row.id, None)
        return row
    monkeypatch.setattr(sync.message_access, "known_uids", known)
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    monkeypatch.setattr(sync_imap, "fetch_changes", AsyncMock(return_value=sync_types.SyncChanges(upserts=list(upserts), cursor="7:9")))
    monkeypatch.setattr(sync_imap, "fetch_bodies", fetch_bodies)


def read(text, rfc=""):
    return {"body_text": text, "snippet": text, "rfc_message_id": rfc}


@pytest.mark.anyio
async def test_html_refresh_failure_preserves_text_refresh_insight_signal(monkeypatch, fake_store, caplog):
    refresh_store(monkeypatch, fake_store, [stored("m1", "5", body="old")], AsyncMock(return_value={"5": read("new")}))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock(side_effect=RuntimeError("private content")))
    result = await sync.sync_account("a")
    assert result.status == "ok" and result.refresh_insights
    assert "m1" not in fake_store.insights
    assert "RuntimeError" in caplog.text and "private content" not in caplog.text
    # The job that computes the dropped insight again is stored by the re-read itself.
    assert [(job.kind, job.status, job.dedupe_key) for job in fake_store.jobs.values()] == [("insights", "queued", "insights:a")]


@pytest.mark.anyio
async def test_a_reread_that_drops_no_insight_queues_no_insight_job(monkeypatch, fake_store):
    refresh_store(monkeypatch, fake_store, [stored("m1", "5", body="same")], AsyncMock(return_value={"5": read("same")}))
    result = await sync.sync_account("a")
    assert result.status == "ok" and not result.refresh_insights
    assert fake_store.jobs == {}


@pytest.mark.anyio
async def test_new_mail_and_its_insight_job_are_stored_by_the_same_sync_step(monkeypatch, fake_store):
    """A sync that cannot queue the job publishes nothing: the cursor stays, so the mail comes again."""
    row = {"folder": "INBOX", "provider_uid": "5", "body_text": "text"}
    refresh_store(monkeypatch, fake_store, [], AsyncMock(return_value={}), upserts=[row])
    monkeypatch.setattr(sync.message_access, "upsert_message", AsyncMock(return_value=SimpleNamespace(id="local-new")))
    fake_store.queue_insights_failure = RuntimeError("down")

    failed = await sync.sync_account("a")

    assert (failed.status, failed.error_code) == ("error", "provider_error")
    assert fake_store.states["a"].cursor == "" and fake_store.jobs == {}

    fake_store.queue_insights_failure = None
    result = await sync.sync_account("a")
    assert result.status == "ok" and result.new_message_ids == ["local-new"] and fake_store.states["a"].cursor == "7:9"
    assert [(job.kind, job.dedupe_key) for job in fake_store.jobs.values()] == [("insights", "insights:a")]


@pytest.mark.anyio
async def test_a_mail_the_index_refuses_is_skipped_and_the_rest_of_the_page_is_published(monkeypatch, fake_store, caplog):
    rows = [{"folder": "INBOX", "provider_uid": uid, "subject": f"Subject {uid}", "body_text": "text"} for uid in ("5", "6", "7")]
    refresh_store(monkeypatch, fake_store, [], AsyncMock(return_value={}), upserts=rows)

    async def upsert(*, provider_uid, **fields):
        if provider_uid == "6":
            raise sync.message_access.UnstorableMessage("22021")
        return SimpleNamespace(id=f"local-{provider_uid}")

    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)

    result = await sync.sync_account("a")

    assert (result.status, result.synced, result.new_message_ids) == ("ok", 2, ["local-5", "local-7"])
    assert fake_store.states["a"].cursor == "7:9" and fake_store.states["a"].last_error == ""
    assert [(job.kind, job.dedupe_key) for job in fake_store.jobs.values()] == [("insights", "insights:a")]
    assert "Mail skipped" in caplog.text and "22021" in caplog.text and "Subject" not in caplog.text


@pytest.mark.anyio
async def test_a_stored_mail_whose_refresh_is_refused_keeps_its_read_and_star_state(monkeypatch, fake_store):
    rows = [{"folder": "INBOX", "provider_uid": uid, "body_text": "text"} for uid in ("5", "6", "7")]
    known = [stored(f"m{uid}", uid, version=sync_types.BODY_VERSION, body="text") for uid in ("5", "6", "7")]
    refresh_store(monkeypatch, fake_store, known, AsyncMock(return_value={}), upserts=rows)
    changes = sync_imap.fetch_changes.return_value
    changes.read_updates.update({"5": True, "6": True})
    changes.flag_updates.update({"5": True, "6": True})
    # Leaving the inbox is no part of the refresh: it still counts for a mail whose refresh was refused.
    changes.moved_out.append("7")

    async def upsert(*, provider_uid, **fields):
        if provider_uid in ("5", "7"):
            raise sync.message_access.UnstorableMessage("22021")
        return fake_store.messages[f"m{provider_uid}"]

    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)

    result = await sync.sync_account("a")

    assert (result.status, result.synced) == ("ok", 1) and fake_store.states["a"].cursor == "7:9"
    refused, refreshed, left = (fake_store.messages[local_id] for local_id in ("m5", "m6", "m7"))
    assert (refused.is_read, refused.is_flagged) == (False, False)
    assert (refreshed.is_read, refreshed.is_flagged) == (True, True)
    assert left.folder != "INBOX"


@pytest.mark.anyio
async def test_a_stored_mail_whose_refresh_is_refused_stays_in_the_folder_it_was_in(monkeypatch, fake_store, caplog):
    """A mail back in the inbox moves its stored row there before the mail itself is written."""
    rows = [{"folder": "INBOX", "provider_uid": uid, "body_text": "text"} for uid in ("5", "6")]
    archived = [stored(f"m{uid}", uid, version=sync_types.BODY_VERSION, body="text") for uid in ("5", "6")]
    for row in archived:
        row.folder = "ARCHIVE"
    refresh_store(monkeypatch, fake_store, archived, AsyncMock(return_value={}), upserts=rows)
    fake_store.accounts["a"] = account("google", "oauth2")
    monkeypatch.setattr(sync_gmail, "fetch_changes", sync_imap.fetch_changes)
    monkeypatch.setattr(sync_gmail, "fetch_bodies", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.backfill.env, "mail_backfill_days", 0)
    moves = []

    async def reconcile(session, account_id, inbox, archived, *, verified, restored, trashed):
        """As the accessor: a stored row whose id is in the inbox again moves back there."""
        moves.append(set(inbox))
        for row in fake_store.messages.values():
            if row.provider_uid in inbox and row.folder == "ARCHIVE":
                row.folder = "INBOX"
        return set(), {}

    async def upsert(*, provider_uid, **fields):
        if provider_uid == "5":
            raise sync.message_access.UnstorableMessage("22021")
        return fake_store.messages[f"m{provider_uid}"]

    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", reconcile)
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)

    result = await sync.sync_account("a")

    assert (result.status, result.synced) == ("ok", 1) and fake_store.states["a"].cursor == "7:9"
    # The page is taken back together with the refused mail's move and applied again without that mail.
    assert moves == [{"5", "6"}, {"6"}]
    assert (fake_store.messages["m5"].folder, fake_store.messages["m6"].folder) == ("ARCHIVE", "INBOX")
    assert caplog.text.count("Mail skipped: the index cannot hold it (22021)") == 1


@pytest.mark.anyio
async def test_any_other_database_failure_still_fails_the_page(monkeypatch, fake_store):
    row = {"folder": "INBOX", "provider_uid": "5", "body_text": "text"}
    refresh_store(monkeypatch, fake_store, [], AsyncMock(return_value={}), upserts=[row])
    monkeypatch.setattr(sync.message_access, "upsert_message", AsyncMock(side_effect=RuntimeError("connection lost")))

    result = await sync.sync_account("a")

    assert (result.status, result.error_code) == ("error", "provider_error")
    assert fake_store.states["a"].cursor == ""


@pytest.mark.anyio
async def test_sync_rereads_stale_bodies_and_drops_their_insights(monkeypatch, fake_store):
    fetch_bodies = AsyncMock(return_value={"5": read("Lesbarer Text", "<m@x>")})
    refresh_store(monkeypatch, fake_store, [stored("m1", "5", body="96 p{ margin:10px }", rfc="<m@x>"), stored("m2", "6", version=sync_types.BODY_VERSION, body="aktuell")], fetch_bodies)
    result = await sync.sync_account("a")
    assert result.status == "ok"
    assert [row.id for row in fetch_bodies.await_args.args[1]] == ["m1"]
    assert fake_store.messages["m1"].body_text == "Lesbarer Text" and fake_store.messages["m1"].snippet == "Lesbarer Text"
    assert fake_store.messages["m1"].body_version == sync_types.BODY_VERSION
    assert "m1" not in fake_store.insights and fake_store.insights["m2"] == "old insight"


@pytest.mark.anyio
async def test_sync_reread_with_same_text_keeps_the_insight(monkeypatch, fake_store):
    refresh_store(monkeypatch, fake_store, [stored("m1", "5", body="gleich")], AsyncMock(return_value={"5": read("gleich")}))
    await sync.sync_account("a")
    assert fake_store.messages["m1"].body_version == sync_types.BODY_VERSION
    assert fake_store.insights["m1"] == "old insight"


@pytest.mark.anyio
async def test_sync_reread_that_stays_empty_drops_the_insight_made_from_the_subject(monkeypatch, fake_store):
    refresh_store(monkeypatch, fake_store, [stored("m1", "5"), stored("m2", "6")], AsyncMock(return_value={"5": read(""), "6": None}))
    await sync.sync_account("a")
    assert "m1" not in fake_store.insights and "m2" not in fake_store.insights
    assert fake_store.messages["m2"].body_version == sync_types.BODY_VERSION


@pytest.mark.anyio
async def test_sync_reread_leaves_text_of_mail_the_provider_no_longer_has(monkeypatch, fake_store):
    refresh_store(monkeypatch, fake_store, [stored("m1", "5", body="alt")], AsyncMock(return_value={"5": None}))
    await sync.sync_account("a")
    # The version moves on so a vanished mail is not asked for again on every run.
    assert fake_store.messages["m1"].body_version == sync_types.BODY_VERSION
    assert fake_store.messages["m1"].body_text == "alt" and fake_store.insights["m1"] == "old insight"


@pytest.mark.anyio
async def test_sync_reread_keeps_mails_it_could_not_read_for_the_next_run(monkeypatch, fake_store):
    # One mail failed (no entry), the other was read: the read one is done, the failed one waits.
    refresh_store(monkeypatch, fake_store, [stored("m1", "5", body="alt"), stored("m2", "6", body="alt")], AsyncMock(return_value={"6": read("neu")}))
    await sync.sync_account("a")
    assert (fake_store.messages["m1"].body_version, fake_store.messages["m1"].body_text, fake_store.insights["m1"]) == (0, "alt", "old insight")
    assert (fake_store.messages["m2"].body_version, fake_store.messages["m2"].body_text) == (sync_types.BODY_VERSION, "neu")


@pytest.mark.anyio
async def test_sync_reread_lets_an_unreadable_mail_wait_instead_of_holding_up_the_others(monkeypatch, fake_store):
    # The list is read newest first: a mail that never answers (a deleted thread the connector reports
    # as text) must not take a place in every run, nor be asked for every five minutes.
    monkeypatch.setattr(sync, "BODY_REFRESH_BATCH", 1)
    fetch_bodies = AsyncMock(side_effect=lambda account, rows, **_: {"6": read("neu")} if rows[0].provider_uid == "6" else {})
    refresh_store(monkeypatch, fake_store, [stored("m1", "5", body="alt"), stored("m2", "6", body="alt")], fetch_bodies)
    await sync.sync_account("a")
    failures, retry_at = sync._reread_backoff["m1"]
    assert failures == 1 and retry_at - datetime.now(UTC) > sync.REREAD_WAIT - timedelta(minutes=1)
    await sync.sync_account("a")
    assert [call.args[1][0].id for call in fetch_bodies.await_args_list] == ["m1", "m2"]
    assert fake_store.messages["m2"].body_text == "neu"
    await sync.sync_account("a")  # m1 still waits, nothing else is stale
    assert fetch_bodies.await_count == 2
    # After its wait it is asked again; every failure doubles the wait, up to a day.
    sync._reread_backoff["m1"] = (1, datetime.now(UTC) - timedelta(seconds=1))
    await sync.sync_account("a")
    assert fetch_bodies.await_count == 3 and sync._reread_backoff["m1"][0] == 2
    assert sync._reread_backoff["m1"][1] - datetime.now(UTC) > 2 * sync.REREAD_WAIT - timedelta(minutes=1)
    sync._reread_backoff["m1"] = (40, datetime.now(UTC) - timedelta(seconds=1))
    await sync.sync_account("a")
    assert sync._reread_backoff["m1"][1] - datetime.now(UTC) <= sync.REREAD_WAIT_MAX


@pytest.mark.anyio
async def test_sync_reread_forgets_the_wait_of_a_mail_it_finally_reads(monkeypatch, fake_store):
    refresh_store(monkeypatch, fake_store, [stored("m1", "5", body="alt")], AsyncMock(return_value={"5": read("neu")}))
    sync._reread_backoff["m1"] = (3, datetime.now(UTC) - timedelta(seconds=1))
    await sync.sync_account("a")
    assert "m1" not in sync._reread_backoff and fake_store.messages["m1"].body_text == "neu"


@pytest.mark.anyio
async def test_sync_reread_never_takes_text_of_another_mail(monkeypatch, fake_store):
    refresh_store(monkeypatch, fake_store, [stored("m1", "5", body="alt", rfc="<m@x>")], AsyncMock(return_value={"5": read("fremd", "<other@x>")}))
    await sync.sync_account("a")
    assert fake_store.messages["m1"].body_text == "alt" and fake_store.insights["m1"] == "old insight"
    assert fake_store.messages["m1"].body_version == sync_types.BODY_VERSION


@pytest.mark.anyio
async def test_sync_reread_failure_keeps_sync_ok_and_retries_later(monkeypatch, fake_store):
    refresh_store(monkeypatch, fake_store, [stored("m1", "5")], AsyncMock(side_effect=httpx.ConnectError("down")))
    result = await sync.sync_account("a")
    assert result.status == "ok"
    assert fake_store.messages["m1"].body_version == 0 and fake_store.insights["m1"] == "old insight"


@pytest.mark.anyio
async def test_sync_reupsert_of_stale_row_drops_its_insight_only_when_the_text_changes(monkeypatch, fake_store):
    fetch_bodies = AsyncMock(return_value={})
    rows = [stored("m1", "5", body="alt"), stored("m2", "6", body="gleich")]
    refresh_store(monkeypatch, fake_store, rows, fetch_bodies, upserts=[{"folder": "INBOX", "provider_uid": "5", "body_text": "neu"}, {"folder": "INBOX", "provider_uid": "6", "body_text": "gleich"}])
    await sync.sync_account("a")
    assert fake_store.messages["m1"].body_version == fake_store.messages["m2"].body_version == sync_types.BODY_VERSION
    assert "m1" not in fake_store.insights and fake_store.insights["m2"] == "old insight"
    fetch_bodies.assert_not_awaited()


@pytest.mark.parametrize("old, new, outdated", [("a", "b", True), ("a", "a", False), ("", "", True), ("  ", "  ", True)])
def test_insight_is_outdated_when_the_text_changes_or_there_is_none(old, new, outdated):
    assert sync.insight_outdated(old, new) is outdated


class FlakyIMAP(FakeIMAP):
    """UID 6 answers NO; UID 8 loses the connection."""

    def uid(self, command, *args):
        if command.lower() == "fetch" and str(args[0]) == "6":
            self.commands.append(("fetch", *args))
            return "NO", [b"[UNAVAILABLE]"]
        if command.lower() == "fetch" and str(args[0]) == "8":
            raise imaplib.IMAP4.abort("socket error")
        return super().uid(command, *args)


def live_imap(monkeypatch, server, *, legacy=None):
    """Route the real IMAP body reader to ``server``; ``legacy`` is the generation of pre-upgrade rows."""
    async def credentials(_): return {"imap_host": "example.org"}
    async def password(_): return "secret"
    async def check(_): pass
    monkeypatch.setattr(sync_imap.service, "load_credentials", credentials)
    monkeypatch.setattr(sync_imap.service, "imap_password", password)
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", check)
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: server)
    monkeypatch.setattr(sync_imap.message_access, "legacy_imap_uidvalidity", AsyncMock(return_value=legacy))


async def imap_bodies(monkeypatch, server, uids, *, validity="7", legacy=None):
    live_imap(monkeypatch, server, legacy=legacy)
    rows = [stored(f"m{uid}", uid, validity=validity) for uid in uids]
    return await sync_imap.fetch_bodies(account(), rows, max_body_chars=100)


@pytest.mark.anyio
@pytest.mark.parametrize(("validity", "legacy"), [("6", None), (None, "6"), (None, None)], ids=["other", "legacy-other", "unknown"])
async def test_imap_fetch_bodies_reads_nothing_outside_the_rows_mailbox_generation(monkeypatch, validity, legacy):
    server = FakeIMAP([5, 6], validity=7)
    assert await imap_bodies(monkeypatch, server, ["5", "6"], validity=validity, legacy=legacy) == {}
    assert not [c for c in server.commands if c[0] == "fetch"]


@pytest.mark.anyio
async def test_imap_fetch_bodies_reads_legacy_rows_of_the_live_generation(monkeypatch):
    found = await imap_bodies(monkeypatch, FakeIMAP([5], validity=7), ["5"], validity=None, legacy="7")
    assert found["5"]["body_text"] == "body"


@pytest.mark.anyio
async def test_body_refresh_keeps_the_stored_text_when_the_mailbox_generation_changed(monkeypatch, fake_store, caplog):
    row = stored("m1", "5", body="old", validity="6")
    refresh_store(monkeypatch, fake_store, [row], sync_imap.fetch_bodies)
    live_imap(monkeypatch, FakeIMAP([5], validity=7))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    assert (await sync.sync_account("a")).status == "ok"
    assert "refresh failed" not in caplog.text
    assert row.body_text == "old" and row.body_version == 0
    assert fake_store.insights["m1"] == "old insight"


@pytest.mark.anyio
async def test_imap_fetch_bodies_peeks_and_marks_vanished_uids_gone(monkeypatch):
    server = FakeIMAP([5])
    found = await imap_bodies(monkeypatch, server, ["5", "6", "x"])
    assert found["5"]["body_text"] == "body" and found["6"] is None and found["x"] is None
    fetches = [str(c) for c in server.commands if c[0] == "fetch"]
    assert fetches and all("BODY.PEEK[]" in c for c in fetches)
    assert ("select", '"INBOX"') in server.commands


@pytest.mark.anyio
async def test_imap_fetch_bodies_keeps_what_it_read_when_one_mail_or_the_connection_fails(monkeypatch):
    found = await imap_bodies(monkeypatch, FlakyIMAP([5, 6, 7, 8, 9]), ["5", "6", "7", "8", "9"])
    # 6 failed now (asked again next run); the lost connection at 8 leaves 8 and 9 for the next run.
    assert sorted(found) == ["5", "7"]


def gmail_or_graph(module):
    if module is sync_gmail:
        return httpx.Response(200, json={"id": "m/1", "payload": {"mimeType": "text/html", "headers": [], "body": {"data": "PHA-SGFsbG88L3A-"}}})
    return httpx.Response(200, json={"id": "m/1", "body": {"contentType": "html", "content": "<p>Hallo</p>"}})


@pytest.mark.anyio
@pytest.mark.parametrize("module, provider, path", [(sync_gmail, "google", "/messages/m%2F1"), (sync_graph, "microsoft", "/me/messages/m%2F1")])
async def test_api_fetch_bodies_marks_mails_the_provider_no_longer_has(monkeypatch, module, provider, path):
    await token_setup(monkeypatch, module)
    seen = []
    def handler(request):
        seen.append(request.url.raw_path.decode().split("?")[0])
        return httpx.Response(404) if seen[-1].endswith("gone") else gmail_or_graph(module)
    mock_client(monkeypatch, module, handler)
    found = await module.fetch_bodies(account(provider, "oauth2"), [stored("a1", "m/1"), stored("a2", "gone")], max_body_chars=100)
    assert found["m/1"]["body_text"] == "Hallo" and found["gone"] is None
    assert any(p.endswith(path) for p in seen)


@pytest.mark.anyio
@pytest.mark.parametrize("module, provider", [(sync_gmail, "google"), (sync_graph, "microsoft")])
async def test_api_fetch_bodies_skips_a_failing_mail_and_stops_when_rate_limited(monkeypatch, module, provider):
    await token_setup(monkeypatch, module)
    answers = {"ok1": None, "boom": 503, "bad": 400, "ok2": None, "limit": 429, "after": None}
    asked = []
    def handler(request):
        uid = request.url.raw_path.decode().split("?")[0].rsplit("/", 1)[-1]
        asked.append(uid)
        return httpx.Response(answers[uid]) if answers[uid] else gmail_or_graph(module)
    mock_client(monkeypatch, module, handler)
    found = await module.fetch_bodies(account(provider, "oauth2"), [stored(uid, uid) for uid in answers], max_body_chars=100)
    assert {uid: (parsed or {}).get("body_text") for uid, parsed in found.items()} == {"ok1": "Hallo", "bad": None, "ok2": "Hallo"}
    assert asked == ["ok1", "boom", "bad", "ok2", "limit"]


@pytest.mark.anyio
async def test_api_fetch_bodies_returns_what_it_read_when_the_provider_goes_away(monkeypatch):
    await token_setup(monkeypatch, sync_gmail)
    def handler(request):
        if request.url.raw_path.decode().endswith("down?format=full"):
            raise httpx.ConnectError("down")
        return gmail_or_graph(sync_gmail)
    mock_client(monkeypatch, sync_gmail, handler)
    found = await sync_gmail.fetch_bodies(account("google", "oauth2"), [stored("a", "first"), stored("b", "down"), stored("c", "never")], max_body_chars=100)
    assert list(found) == ["first"]


@pytest.mark.anyio
async def test_connector_fetch_bodies_reads_each_thread_once(monkeypatch):
    calls = []
    async def call(provider, tool, args):
        calls.append(args["threadId"])
        if args["threadId"] == "text":
            raise ValueError("not JSON")
        return {"id": "t1", "messages": [{"id": "x1", "htmlBody": "<p>Eins</p>"}, {"id": "x2", "plaintextBody": "Zwei"}, {"id": "x3", "plaintextBody": "nicht gefragt"}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    found = await sync_connector.fetch_bodies(account("gmail", "connector"), [stored("a", "x1"), stored("b", "x2"), stored("c", "x9"), stored("d", "y", thread="text")], max_body_chars=100)
    # x9 is not in its thread any more (gone); a text answer may be a tool error, so y is asked again next run.
    assert {uid: (parsed or {}).get("body_text") for uid, parsed in found.items()} == {"x1": "Eins", "x2": "Zwei", "x9": None}
    assert calls == ["t1", "text"]


@pytest.mark.anyio
async def test_connector_fetch_bodies_returns_what_it_read_when_the_connector_fails(monkeypatch):
    async def call(provider, tool, args):
        if args["threadId"] == "t2":
            raise httpx.ConnectError("down")
        return {"messages": [{"id": "x1", "plaintextBody": "Eins"}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", call)
    found = await sync_connector.fetch_bodies(account("gmail", "connector"), [stored("a", "x1"), stored("b", "x2", thread="t2"), stored("c", "x3", thread="t3")], max_body_chars=100)
    assert list(found) == ["x1"]


@pytest.mark.anyio
@pytest.mark.parametrize("bad", [None, [], {"id": "deferred"}, {"id": "wrong", "messages": []}])
async def test_malformed_full_thread_preserves_valid_initial_and_incremental_mail(monkeypatch, bad):
    from api.mail import sync
    client_account = account("gmail", "connector")
    monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={}))
    stamp = "2026-01-20T10:00:00+00:00"
    async def provider(_, tool, args):
        if tool == "get_thread":
            if args["threadId"] == "deferred":
                return bad
            return {"id": "valid", "messages": [{"id": "new", "date": stamp, "labelIds": ["INBOX"]}]}
        if "newer_than" in args["query"]:
            return {"threads": []}
        return {"threads": [{"id": "deferred"}, {"id": "valid"}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    options = {"folders": ["INBOX"], "limit": 10, "max_body_chars": 100}
    first, pending = await sync._connector_changes(client_account, "", [], options)
    assert [row["provider_uid"] for row in first.upserts] == ["new"] and pending == ["deferred"]
    current, still_pending = await sync._connector_changes(client_account, first.cursor, pending, options)
    assert [row["provider_uid"] for row in current.upserts] == ["new"] and still_pending == ["deferred"]


@pytest.mark.anyio
@pytest.mark.parametrize("labels", [None, "missing"])
@pytest.mark.parametrize("listed,expected", [(False, []), (True, ["old"])])
async def test_retry_of_old_message_without_labels_requires_current_inbox_match(monkeypatch, labels, listed, expected):
    row = {"id": "old", "date": "2025-01-20T10:00:00+00:00"}
    if labels is None:
        row["labelIds"] = None
    async def provider(_, tool, args):
        if tool == "get_thread":
            return {"id": "held", "messages": [row]}
        assert args["query"].startswith("in:inbox after:") and "before:" in args["query"]
        return {"threads": [{"id": "held"}] if listed else []}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    changes = await sync_connector.retry_threads(account("gmail", "connector"), ["held"], 100)
    assert [message["provider_uid"] for message in changes.upserts] == expected
    assert changes.moved_out == ([] if listed else ["old"])
    assert changes.deferred_threads == []


@pytest.mark.anyio
async def test_retry_does_not_infer_membership_from_another_message_in_the_thread(monkeypatch):
    stamp = "2025-01-20T10:00:00+00:00"
    rows = [{"id": "archived", "date": stamp}, {"id": "visible", "date": stamp, "labelIds": ["INBOX"]}]
    async def provider(_, tool, args):
        if tool == "get_thread":
            return {"id": "held", "messages": rows}
        return {"threads": [{"id": "held", "messages": [rows[1]]}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    changes = await sync_connector.retry_threads(account("gmail", "connector"), ["held"], 100)
    assert [message["provider_uid"] for message in changes.upserts] == ["visible"]
    assert changes.deferred_threads == ["held"]


@pytest.mark.anyio
@pytest.mark.parametrize("initial_labels", [None, ["INBOX"]])
@pytest.mark.parametrize("membership_timeout", [False, True])
async def test_regular_and_deferred_reads_only_publish_confirmed_siblings(monkeypatch, initial_labels, membership_timeout):
    stamp = "2026-06-01T11:00:00+00:00"
    visible = {"id": "visible", "date": stamp, "labelIds": ["INBOX"]}
    reads = 0

    async def provider(_, tool, args):
        nonlocal reads
        if tool == "get_thread":
            reads += 1
            archived = {"id": "archived", "date": stamp, "labelIds": initial_labels if reads == 1 else None}
            return {"id": "mixed", "messages": [archived, visible]}
        if membership_timeout and "before:" in args["query"]:
            raise httpx.ReadTimeout("Inbox lookup timed out")
        return {"threads": [{"id": "mixed", "messages": [visible]}]}

    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={}))
    options = {"folders": ["INBOX"], "limit": 10, "max_body_chars": 100}
    changes, pending = await sync._connector_changes(account("gmail", "connector"), "15", ["mixed"], options)
    assert reads == 2
    assert [message["provider_uid"] for message in changes.upserts] == ["visible"]
    assert pending == ["mixed"]


@pytest.mark.anyio
async def test_imap_deleted_source_no_longer_belongs_to_inbox(monkeypatch):
    server = FakeIMAP([12, 13], flags={12: r"\Deleted"})
    page = await imap_run(monkeypatch, server)
    assert [row["provider_uid"] for row in page.upserts] == ["13"]
    flags = await imap_run(monkeypatch, server, cursor="7:13", known={"12": "old", "13": "other"})
    assert flags.moved_out == ["12"]


@pytest.mark.anyio
async def test_gmail_history_deletions_are_not_fetched(monkeypatch):
    await token_setup(monkeypatch, sync_gmail)
    fetched = []
    def gmail(request):
        if request.url.path.endswith("/history"):
            return httpx.Response(200, json={"historyId": "9", "history": [
                {"messagesAdded": [{"message": {"id": "gone"}}]},
                {"messagesDeleted": [{"message": {"id": "gone"}}, {"message": {"id": "older"}}]},
            ]})
        fetched.append(request.url.path)
        return httpx.Response(404)
    mock_client(monkeypatch, sync_gmail, gmail)
    result = await sync_gmail.fetch_changes(account("google", "oauth2"), cursor="7", folders=["INBOX"], limit=10, max_body_chars=100)
    assert sorted(result.moved_out) == ["gone", "older"] and result.cursor == "9"
    assert fetched == []
    assert result.deleted == {"gone", "older"}


def _status_error(status, reason):
    request = httpx.Request("GET", "https://example.test/messages")
    body = {"error": {"code": status, "errors": [{"reason": reason}]}} if reason else {}
    return httpx.HTTPStatusError("test-only", request=request, response=httpx.Response(status, json=body, request=request))


@pytest.mark.parametrize("status,reason,code", [
    (403, "rateLimitExceeded", "provider_error"),
    (403, "userRateLimitExceeded", "provider_error"),
    (403, "dailyLimitExceeded", "provider_error"),
    (403, "insufficientPermissions", "auth_expired"),
    (403, "", "auth_expired"),
    (401, "authError", "auth_expired"),
    (401, "rateLimitExceeded", "auth_expired"),
])
def test_a_quota_refusal_is_not_an_expired_login(status, reason, code):
    assert sync._error_code(_status_error(status, reason)) == code


@pytest.mark.anyio
async def test_gmail_return_check_skips_mail_the_history_deleted(monkeypatch):
    monkeypatch.setattr(sync.message_access, "trash_conflicts", AsyncMock(return_value={"gone": "", "back": ""}))
    labels = AsyncMock(return_value=({}, set()))
    monkeypatch.setattr(sync_gmail, "current_labels", labels)
    changes = sync_types.SyncChanges(moved_out=["gone", "back"], deleted={"gone"})
    await sync._check_native_returns(account("google", "oauth2"), changes)
    assert labels.await_args.args[1] == {"back"}


@pytest.mark.anyio
async def test_gmail_return_check_skips_label_lookup_when_only_deleted_candidates_remain(monkeypatch):
    monkeypatch.setattr(sync.message_access, "trash_conflicts", AsyncMock(return_value={"gone": ""}))
    labels = AsyncMock(return_value=({}, set()))
    monkeypatch.setattr(sync_gmail, "current_labels", labels)
    changes = sync_types.SyncChanges(moved_out=["gone"], deleted={"gone"}, trashed={"gone"}, read_updates={"gone": True}, flag_updates={"gone": True})
    await sync._check_native_returns(account("google", "oauth2"), changes)
    labels.assert_not_awaited()
    assert "gone" in changes.moved_out
    assert "gone" not in changes.confirmed_inbox
    assert "gone" not in changes.trashed
    assert "gone" not in changes.read_updates
    assert "gone" not in changes.flag_updates


@pytest.mark.anyio
async def test_gmail_current_labels_skips_credentials_for_empty_candidates(monkeypatch):
    load_credentials = AsyncMock(side_effect=AssertionError("credentials must not be loaded"))
    monkeypatch.setattr(sync_gmail.service, "load_credentials", load_credentials)
    assert await sync_gmail.current_labels(account("google", "oauth2"), set()) == ({}, set())
    load_credentials.assert_not_awaited()


def test_unusable_provider_ids_skip_themselves_without_moving_anything():
    bad, good = "x\ud800y", "ok"
    changes = sync_types.SyncChanges(
        cursor="9", upserts=[{"provider_uid": bad}, {"provider_uid": "t", "thread_id": "a\x00b"}, {"provider_uid": good}],
        moved_out=[bad, "gone", ""], deleted={bad, "gone"}, trashed={bad}, read_updates={bad: True, good: True},
        deferred_threads=[bad, "thread"], restored_members={bad: {}, "thread": {bad: ["INBOX"], good: ["INBOX"]}},
        unanswered={bad, good})
    assert changes.drop_unusable() == 10
    # A usable message ID keeps its row whatever its thread ID is: the database refuses that row by
    # itself, and a rebuild still counts its mail as present.
    assert [row["provider_uid"] for row in changes.upserts] == ["t", good]
    assert changes.moved_out == ["gone"] and changes.deleted == {"gone"} and not changes.trashed
    assert changes.read_updates == {good: True} and changes.deferred_threads == ["thread"]
    assert changes.restored_members == {"thread": {good: ["INBOX"]}} and changes.unanswered == {good}
    assert changes.cursor == "9"


NUL_ID, HALF_ID = "bad\x00id", "bad\ud83did"


def as_sent(body):
    """A provider answer as it arrives: JSON escapes half a surrogate pair, which UTF-8 cannot hold."""
    return httpx.Response(200, content=json.dumps(body), headers={"content-type": "application/json"})


def gmail_message(uid, *, labels=("INBOX",), **fields):
    return {"id": uid, "threadId": f"t-{uid}", "labelIds": list(labels), "payload": {"headers": []}, **fields}


@pytest.mark.anyio
async def test_gmail_rebuild_does_not_count_unusable_ids_against_its_limit(monkeypatch, caplog):
    """Unusable IDs used to fill the limit: the rebuild came back empty and the indexed inbox was deleted."""
    await token_setup(monkeypatch, sync_gmail)
    read = []
    def gmail(request):
        path = request.url.path
        if path.endswith("/profile"):
            return httpx.Response(200, json={"historyId": "42"})
        if path.endswith("/messages"):
            if "pageToken" not in request.url.params:
                return httpx.Response(200, json={"messages": [{"id": NUL_ID}, {"id": ""}, {}, {"id": 7}], "nextPageToken": "next"})
            return httpx.Response(200, json={"messages": [{"id": "m1"}, {"id": "m2"}]})
        read.append(path.rsplit("/", 1)[1])
        return httpx.Response(200, json=gmail_message(read[-1]))
    mock_client(monkeypatch, sync_gmail, gmail)
    changes = await sync_gmail.fetch_changes(account("google", "oauth2"), cursor="", folders=["INBOX"], limit=2, max_body_chars=100)
    assert changes.full_rebuild and changes.cursor == "42"
    assert sorted(row["provider_uid"] for row in changes.upserts) == ["m1", "m2"] == sorted(read)
    assert not changes.moved_out and not changes.deleted
    assert "listed entries skipped, no usable message or thread ID (4)" in caplog.text and "bad" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("listed", [["m1"], []], ids=["one-usable", "none-usable"])
async def test_gmail_rebuild_with_an_unusable_id_deletes_no_stored_row(monkeypatch, fake_store, listed):
    """After an expired history cursor, a listing with one unusable ID used to delete every stored
    inbox row it did not list, and one without any usable ID failed the poll on the same cursor."""
    from db.models.mail_sync_state import MailSyncState
    await token_setup(monkeypatch, sync_gmail)
    def gmail(request):
        path = request.url.path
        if path.endswith("/history"):
            return httpx.Response(404)
        if path.endswith("/profile"):
            return httpx.Response(200, json={"historyId": "42"})
        if path.endswith("/messages"):
            return as_sent({"messages": [{"id": HALF_ID}, *({"id": uid} for uid in listed)]})
        return httpx.Response(200, json=gmail_message(path.rsplit("/", 1)[1]))
    mock_client(monkeypatch, sync_gmail, gmail)
    changes = await sync_gmail.fetch_changes(account("google", "oauth2"), cursor="7", folders=["INBOX"], limit=10, max_body_chars=100)
    assert changes.full_rebuild and changes.incomplete and changes.cursor == "42"
    assert [row["provider_uid"] for row in changes.upserts] == listed and not changes.moved_out
    fake_store.accounts["a"] = account("google", "oauth2")
    fake_store.states["a"] = MailSyncState(account_id="a", cursor="7")
    fake_store.messages["kept"] = stored("kept", "unlisted")
    monkeypatch.setattr(sync_gmail, "fetch_bodies", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.backfill.env, "mail_backfill_days", 0)
    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", AsyncMock(return_value=(set(), {})))
    monkeypatch.setattr(sync.message_access, "upsert_message", AsyncMock(return_value=SimpleNamespace(id="local-m1")))
    delete_folder = AsyncMock(return_value=0)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)
    result = await sync.sync_account("a")
    assert (result.status, result.cursor) == ("ok", "42")
    delete_folder.assert_not_awaited()
    assert fake_store.messages["kept"].folder == "INBOX"


@pytest.mark.anyio
async def test_gmail_poll_skips_unusable_ids_and_answers_that_name_another_mail(monkeypatch):
    """Nothing is recorded for a mail before its answer is checked: no move, no trash, no row."""
    await token_setup(monkeypatch, sync_gmail)
    read = []
    answers = {
        "other": gmail_message("someone-else", labels=["TRASH"]),
        "thread": gmail_message("thread", labels=["TRASH"], threadId=NUL_ID),
        "trashed": gmail_message("trashed", labels=["TRASH"]),
        "ok": gmail_message("ok"),
    }
    def gmail(request):
        if request.url.path.endswith("/history"):
            return as_sent({"historyId": "9", "history": [
                {"messagesAdded": [{"message": {"id": uid}} for uid in (*answers, NUL_ID, HALF_ID)] + [{"message": "no object"}]},
                {"messagesDeleted": [{"message": {"id": HALF_ID}}, {"message": {"id": "gone"}}]},
            ]})
        read.append(request.url.path.rsplit("/", 1)[1])
        return as_sent(answers[read[-1]])
    mock_client(monkeypatch, sync_gmail, gmail)
    changes = await sync_gmail.fetch_changes(account("google", "oauth2"), cursor="7", folders=["INBOX"], limit=10, max_body_chars=100)
    assert sorted(read) == sorted(answers) and changes.cursor == "9"
    assert [row["provider_uid"] for row in changes.upserts] == ["ok"]
    # Negative case: a real move to the trash and a real deletion are still recorded.
    assert sorted(changes.moved_out) == ["gone", "trashed"] and changes.trashed == {"trashed"} and changes.deleted == {"gone"}
    assert changes.unanswered == {"other", "thread"}


@pytest.mark.anyio
async def test_a_rebuild_keeps_the_stored_row_of_a_mail_whose_read_gave_no_usable_answer(monkeypatch, fake_store):
    fake_store.accounts["a"] = account("google", "oauth2")
    for uid in ("unanswered", "left"):
        fake_store.messages[uid] = stored(uid, uid)
    page = sync_types.SyncChanges(full_rebuild=True, cursor="42", unanswered={"unanswered"})
    monkeypatch.setattr(sync_gmail, "fetch_changes", AsyncMock(return_value=page))
    monkeypatch.setattr(sync_gmail, "fetch_bodies", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.backfill.env, "mail_backfill_days", 0)
    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", AsyncMock(return_value=(set(), {})))
    delete_folder = AsyncMock(return_value=1)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)
    assert (await sync.sync_account("a")).status == "ok"
    assert delete_folder.await_args.kwargs["exclude_uids"] == {"unanswered"}


@pytest.mark.anyio
async def test_graph_delta_skips_entries_without_a_usable_id_before_any_request(monkeypatch, caplog):
    """An unhashable ID used to abort the page, and a raw ID went into the attachment request."""
    await token_setup(monkeypatch, sync_graph)
    requests = []
    def graph(request):
        requests.append(request.url.raw_path.decode())
        if "/attachments" in request.url.path:
            return httpx.Response(200, json={"value": []})
        return as_sent({"@odata.deltaLink": "https://graph.microsoft.com/v1.0/next", "value": [
            {"id": ["no", "text"], "hasAttachments": True}, {"id": NUL_ID, "hasAttachments": True},
            {"id": "a/../b?c", "hasAttachments": True}, "no object", {"id": {"x": 1}, "@removed": {"reason": "deleted"}},
            {"id": HALF_ID, "@removed": {"reason": "deleted"}},
            {"id": "thread", "conversationId": NUL_ID, "hasAttachments": True},
            {"id": "ok+/=", "conversationId": "c", "hasAttachments": True}, {"id": "old", "@removed": {"reason": "deleted"}},
        ]})
    mock_client(monkeypatch, sync_graph, graph)
    changes = await sync_graph.fetch_changes(account("microsoft", "oauth2"), cursor="https://graph.microsoft.com/v1.0/delta", folders=["INBOX"], limit=10, max_body_chars=100)
    assert [row["provider_uid"] for row in changes.upserts] == ["ok+/="]
    assert changes.moved_out == ["old"] and changes.unanswered == {"thread"}
    assert [path for path in requests if "attachments" in path] == ["/v1.0/me/messages/ok%2B%2F%3D/attachments?%24select=id%2Cname%2Csize%2CcontentType"]
    assert "Graph poll: listed entries skipped, no valid message ID (6)" in caplog.text and "bad" not in caplog.text


@pytest.mark.anyio
async def test_connector_poll_skips_unusable_thread_and_member_ids_where_they_enter(monkeypatch):
    """The recent listing handed raw member and thread IDs to a query, and the scan read a thread by its raw ID."""
    stamp = "2026-01-20T10:00:00+00:00"
    read = []
    async def provider(_, tool, args):
        if tool == "get_thread":
            read.append(args["threadId"])
            return {"id": "t", "messages": [{"id": "new", "date": stamp, "labelIds": ["INBOX"]},
                                             {"id": HALF_ID, "date": stamp, "labelIds": ["INBOX"]},
                                             {"id": NUL_ID, "date": stamp, "labelIds": ["TRASH"]}, {"id": 7, "date": stamp}]}
        if "newer_than" in args["query"]:
            return {"threads": [{"id": NUL_ID}, {"id": "t", "messages": [{"id": "new", "labelIds": ["INBOX"]}, {"id": HALF_ID, "labelIds": ["INBOX"]}]},
                                {"id": "only-bad", "messages": [{"id": NUL_ID, "labelIds": ["INBOX"]}]}, {"id": "bare"}]}
        return {"threads": [{"id": HALF_ID}, {"id": "t"}]}
    members = AsyncMock(return_value=[])
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={}))
    monkeypatch.setattr(sync_connector.message_access, "archived_connector_members", members)
    changes = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="15", folders=["INBOX"], limit=10, max_body_chars=100)
    assert read == ["t"]
    assert [row["provider_uid"] for row in changes.upserts] == ["new"]
    # The unusable members skip themselves: nothing moved, nothing trashed, and no reason to read the thread again.
    assert not changes.moved_out and not changes.trashed and not changes.deferred_threads and not changes.unconfirmed_uids
    # A thread whose listed members are all unusable is no thread without members.
    assert members.await_args.args[1:3] == ([], ["bare"])
    assert changes.drop_unusable() == 0


@pytest.mark.anyio
async def test_deferred_connector_reads_leave_out_unusable_ids(monkeypatch):
    """Stored deferred threads and the answers of their reads passed the filter by."""
    stamp = "2026-01-20T10:00:00+00:00"
    read = []
    async def provider(_, tool, args):
        if tool == "get_thread":
            read.append(args["threadId"])
            return {"id": "later", "messages": [{"id": "new", "date": stamp, "labelIds": ["INBOX"]},
                                                 {"id": NUL_ID, "date": stamp, "labelIds": ["INBOX"]},
                                                 {"id": HALF_ID, "date": stamp, "labelIds": ["TRASH"]}]}
        return {"threads": []}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={}))
    options = {"folders": ["INBOX"], "limit": 10, "max_body_chars": 100}
    changes, pending = await sync._connector_changes(account("gmail", "connector"), "15", [NUL_ID, "later"], options)
    assert read == ["later"] and pending == []
    assert [row["provider_uid"] for row in changes.upserts] == ["new"]
    assert not changes.moved_out and not changes.trashed and changes.drop_unusable() == 0


BAD_THREAD_IDS = [[], 0, False, {}, 7, ["t"], NUL_ID]


@pytest.mark.anyio
@pytest.mark.parametrize("thread", BAD_THREAD_IDS, ids=repr)
async def test_gmail_answer_with_a_thread_id_that_is_no_text_moves_nothing(monkeypatch, thread):
    """A falsey thread ID that is no text passed the check, and its TRASH label moved the stored mail."""
    await token_setup(monkeypatch, sync_gmail)
    def gmail(request):
        if request.url.path.endswith("/history"):
            return httpx.Response(200, json={"historyId": "9", "history": [{"labelsAdded": [{"message": {"id": "m"}}, {"message": {"id": "ok"}}]}]})
        uid = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, json=gmail_message(uid, labels=["TRASH"], **({"threadId": thread} if uid == "m" else {})))
    mock_client(monkeypatch, sync_gmail, gmail)
    changes = await sync_gmail.fetch_changes(account("google", "oauth2"), cursor="7", folders=["INBOX"], limit=10, max_body_chars=100)
    assert changes.unanswered == {"m"}
    # Negative case: the answer beside it, with a thread ID that is text, still moves its mail.
    assert changes.moved_out == ["ok"] and changes.trashed == {"ok"} and not changes.upserts


@pytest.mark.anyio
@pytest.mark.parametrize("thread", BAD_THREAD_IDS, ids=repr)
async def test_graph_entry_with_a_thread_id_that_is_no_text_is_not_stored(monkeypatch, thread):
    await token_setup(monkeypatch, sync_graph)
    mock_client(monkeypatch, sync_graph, lambda request: httpx.Response(200, json={"@odata.deltaLink": NEXT_LINK, "value": [
        {"id": "m", "conversationId": thread}, {"id": "ok", "conversationId": "c"}, {"id": "none"}]}))
    changes = await poll(STORED_LINK)
    assert changes.unanswered == {"m"} and not changes.moved_out
    assert [row["provider_uid"] for row in changes.upserts] == ["ok", "none"]


@pytest.mark.anyio
@pytest.mark.parametrize("listed", [[{"id": "a", "subject": "A"}], []], ids=["one-usable", "none-usable"])
async def test_graph_fresh_enumeration_with_an_unusable_id_deletes_no_stored_row(monkeypatch, fake_store, listed):
    """With an empty cursor, a left-out delta entry left its stored row outside the retention set."""
    owner = await graph_owner_after_reset(fake_store, monkeypatch)
    fake_store.states[owner.id].cursor = ""
    requests = []
    def graph(request):
        requests.append(request)
        uid = checked_id(request)
        if uid is not None:
            return httpx.Response(200, json={"id": uid}) if uid in ("a", "b") else httpx.Response(404)
        if str(request.url) == FRESH_LINK:
            return httpx.Response(200, json={"value": [], "@odata.deltaLink": FRESH_LINK})
        assert request.url.path.endswith("/inbox/messages/delta")
        return as_sent({"value": [{"id": NUL_ID, "subject": "x"}, *listed], "@odata.deltaLink": FRESH_LINK})
    mock_client(monkeypatch, sync_graph, graph)
    delete_folder = AsyncMock(return_value=0)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)
    result = await sync.sync_account(owner.id)
    # The incomplete page takes nothing out: the inbox check is owed and runs with the next page.
    assert (result.status, fake_store.states[owner.id].cursor) == ("ok", f"{sync_graph.INBOX_CHECK}|{FRESH_LINK}")
    assert folders(fake_store) == {"a": "INBOX", "b": "INBOX", "gone": "INBOX"} and not checks(requests)
    assert (await sync.sync_account(owner.id)).status == "ok" and fake_store.states[owner.id].cursor == FRESH_LINK
    delete_folder.assert_not_awaited()
    # Only the mail Graph answers 404 for leaves; the listing alone proves nothing gone.
    assert folders(fake_store) == {"a": "INBOX", "b": "INBOX", "gone": "ARCHIVE"}
    assert sorted(checks(requests)) == ["a", "b", "gone"]


@pytest.mark.anyio
@pytest.mark.parametrize("answer", [{"id": "other"}, {"id": NUL_ID}, {"id": 7}, {}, "no object"], ids=repr)
async def test_graph_inbox_check_takes_only_a_404_for_absence(monkeypatch, answer):
    """A point read that named another mail or none counted as absence and archived the stored mail."""
    await token_setup(monkeypatch, sync_graph)
    graph_reset(monkeypatch, GONE, {"a", "new"}, answers={"b": as_sent(answer)})
    changes = await poll(STORED_LINK)
    assert changes.moved_out == ["gone"] and changes.cursor == FRESH_LINK


@pytest.mark.anyio
async def test_graph_inbox_check_waits_for_a_page_that_left_nothing_out(monkeypatch):
    """What the check finds gone is not applied with an incomplete page, so it must not run with one."""
    await token_setup(monkeypatch, sync_graph)
    requests = []
    def graph(request):
        requests.append(request)
        if str(request.url) == STORED_LINK:
            return GONE
        if str(request.url) == FRESH_LINK:
            return httpx.Response(200, json={"value": [], "@odata.deltaLink": NEXT_LINK})
        if (uid := checked_id(request)) is not None:
            return httpx.Response(200, json={"id": uid}) if uid == "b" else httpx.Response(404)
        return httpx.Response(200, json={"value": [{"id": "b", "conversationId": 0}], "@odata.deltaLink": FRESH_LINK})
    mock_client(monkeypatch, sync_graph, graph)
    monkeypatch.setattr(sync_graph.message_access, "known_uids", AsyncMock(return_value={"b": "local-b", "gone": "local-gone"}))
    first = await poll(STORED_LINK)
    assert first.incomplete and first.unanswered == {"b"} and not first.moved_out and not checks(requests)
    assert first.cursor == f"{sync_graph.INBOX_CHECK}|{FRESH_LINK}"
    second = await poll(first.cursor)
    assert sorted(checks(requests)) == ["b", "gone"] and second.moved_out == ["gone"] and second.cursor == NEXT_LINK


@pytest.mark.anyio
async def test_graph_removal_with_an_unusable_thread_id_removes_nothing_and_owes_the_inbox_check(monkeypatch):
    """A removal used to be applied before its conversation ID was checked."""
    await token_setup(monkeypatch, sync_graph)
    mock_client(monkeypatch, sync_graph, lambda request: httpx.Response(200, json={"@odata.deltaLink": NEXT_LINK, "value": [
        {"id": "kept", "conversationId": 7, "@removed": {"reason": "deleted"}}, {"id": "old", "@removed": {"reason": "deleted"}},
        {"id": "ok", "conversationId": "c"}]}))
    changes = await poll(STORED_LINK)
    assert changes.unanswered == {"kept"} and changes.moved_out == ["old"] and changes.incomplete
    assert [row["provider_uid"] for row in changes.upserts] == ["ok"]
    # The whole page is incomplete: it removes nothing, and the check that finds "old" gone is owed.
    assert changes.removals() == (set(), set(), set())
    assert changes.cursor == f"{sync_graph.INBOX_CHECK}|{NEXT_LINK}"


@pytest.mark.anyio
@pytest.mark.parametrize("stored_rows", [True, False], ids=["stored-mail", "first-import"])
async def test_graph_unfinished_fresh_enumeration_deletes_no_stored_row(monkeypatch, fake_store, stored_rows):
    """A fresh enumeration that stopped at its limit used to delete every stored row its first page did not list."""
    owner = await graph_owner_after_reset(fake_store, monkeypatch)
    fake_store.states[owner.id].cursor = ""
    if not stored_rows:
        fake_store.messages.clear()
    page_two = "https://graph.microsoft.com/v1.0/delta-page-2"
    requests = []
    def graph(request):
        requests.append(request)
        if (uid := checked_id(request)) is not None:
            return httpx.Response(404) if uid == "gone" else httpx.Response(200, json={"id": uid})
        if str(request.url) == page_two:
            return httpx.Response(200, json={"value": [{"id": "b", "subject": "B"}], "@odata.deltaLink": FRESH_LINK})
        return httpx.Response(200, json={"value": [{"id": "a", "subject": "A"}], "@odata.nextLink": page_two})
    mock_client(monkeypatch, sync_graph, graph)
    monkeypatch.setattr(sync.mail_env, "mail_sync_page_size", 1)
    delete_folder = AsyncMock(return_value=0)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)
    assert (await sync.sync_account(owner.id)).status == "ok"
    first = fake_store.states[owner.id].cursor
    # Stored mail the page does not list is asked for one by one; a first import owes no check.
    assert first == (f"{sync_graph.INBOX_CHECK}|{page_two}" if stored_rows else page_two)
    assert not checks(requests) and (not stored_rows or folders(fake_store)["gone"] == "INBOX")
    assert (await sync.sync_account(owner.id)).status == "ok" and fake_store.states[owner.id].cursor == FRESH_LINK
    delete_folder.assert_not_awaited()
    if stored_rows:
        assert folders(fake_store) == {"a": "INBOX", "b": "INBOX", "gone": "ARCHIVE"} and sorted(checks(requests)) == ["a", "gone"]
    else:
        assert not checks(requests)


@pytest.mark.anyio
@pytest.mark.parametrize("answer", [{"id": "other"}, {"id": 7}, {}, "no object"], ids=repr)
async def test_graph_return_check_takes_only_a_404_for_absence(monkeypatch, answer):
    """A point read that named another mail or none counted as gone from the inbox."""
    await token_setup(monkeypatch, sync_graph)
    answers = {"odd": httpx.Response(200, json=answer), "gone": httpx.Response(404), "back": httpx.Response(200, json={"id": "back"})}
    mock_client(monkeypatch, sync_graph, lambda request: answers[checked_id(request)])
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={uid: f"local-{uid}" for uid in answers}))
    changes = sync_types.SyncChanges(upserts=[{"provider_uid": uid} for uid in answers])
    moves = await sync._check_native_returns(account("microsoft", "oauth2"), changes)
    assert moves == {"gone": ("local-gone", False), "back": ("local-back", True)}
    assert [row["provider_uid"] for row in changes.upserts] == ["back"]
    assert changes.unanswered == {"odd"} and changes.incomplete


NO_ID_ENTRIES = [{"id": ""}, {}, {"id": None}, {"id": 0}, {"id": 7}, {"id": ["x"]}, "no object", None, {"id": NUL_ID}]


@pytest.mark.anyio
async def test_connector_entries_without_any_id_only_skip_themselves(monkeypatch):
    """An empty, missing or non-text thread ID failed the whole listing; one such member discarded
    the labels of the members beside it or had its thread read again on every poll."""
    stamp = "2026-01-20T10:00:00+00:00"
    async def provider(_, tool, args):
        if tool == "get_thread":
            assert args["threadId"] == "t"
            return {"id": "t", "messages": [{"id": "new", "date": stamp}, {"id": "known", "date": stamp, "labelIds": ["INBOX"]}, *NO_ID_ENTRIES]}
        if "newer_than" in args["query"]:
            return {"threads": [*NO_ID_ENTRIES, {"id": "t", "messages": [
                {"id": "new", "labelIds": ["INBOX"]}, *NO_ID_ENTRIES, {"id": "known", "labelIds": ["INBOX", "UNREAD", "STARRED"]}]}]}
        return {"threads": [*NO_ID_ENTRIES, {"id": "t", "messages": [{"id": "new", "labelIds": ["INBOX", "UNREAD"]}, *NO_ID_ENTRIES]}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={"known": "local-known"}))
    monkeypatch.setattr(sync_connector.message_access, "get_message", AsyncMock(return_value=SimpleNamespace(internal_date=None, thread_id="t")))
    monkeypatch.setattr(sync_connector.message_access, "archived_connector_members", AsyncMock(return_value=[]))
    changes = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="15", folders=["INBOX"], limit=10, max_body_chars=100)
    assert [(row["provider_uid"], row["is_read"]) for row in changes.upserts] == [("new", False)]
    assert changes.read_updates == {"known": False} and changes.flag_updates == {"known": True}
    assert not changes.moved_out and not changes.trashed and not changes.deferred_threads and changes.drop_unusable() == 0


@pytest.mark.anyio
@pytest.mark.parametrize("entry", [*NO_ID_ENTRIES, {"id": HALF_ID}], ids=repr)
async def test_connector_recent_listing_with_an_unusable_thread_id_takes_no_thread_for_gone(monkeypatch, entry):
    """The stored thread may be the entry that was left out: it used to count as gone from the inbox."""
    async def recent(listing, unread=()):
        async def provider(_, tool, args):
            assert tool == "search_threads"
            if "is:unread" in args["query"]:
                return {"threads": list(unread)}
            return {"threads": listing if "newer_than" in args["query"] else []}
        monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
        monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={"old": "local-old"}))
        monkeypatch.setattr(sync_connector.message_access, "get_message", AsyncMock(return_value=SimpleNamespace(internal_date=None, thread_id="t-old")))
        monkeypatch.setattr(sync_connector.message_access, "archived_connector_members", AsyncMock(return_value=[]))
        return await sync_connector.fetch_changes(account("gmail", "connector"), cursor="15", folders=["INBOX"], limit=10, max_body_chars=100)
    changes = await recent([entry, {"id": "other"}])
    assert not changes.moved_out and not changes.read_updates
    # An incomplete unread listing does not make a present thread read either.
    assert not (await recent([{"id": "t-old"}], unread=[entry])).read_updates
    assert (await recent([{"id": "t-old"}], unread=[entry, {"id": "t-old"}])).read_updates == {"old": False}
    # Negative case: a listing that left nothing out still proves the thread gone.
    assert (await recent([{"id": "other"}])).moved_out == ["old"]


@pytest.mark.anyio
@pytest.mark.parametrize("entry", [*NO_ID_ENTRIES, {"id": HALF_ID}], ids=repr)
async def test_deferred_inbox_probe_with_an_unusable_thread_id_takes_no_mail_for_moved(monkeypatch, entry):
    async def provider(_, tool, args):
        if tool == "get_thread":
            return {"id": "held", "messages": [{"id": "old", "date": "2025-01-20T10:00:00+00:00"}]}
        return {"threads": [entry]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    changes = await sync_connector.retry_threads(account("gmail", "connector"), ["held"], 100)
    assert not changes.moved_out and not changes.upserts
    assert changes.deferred_threads == ["held"] and changes.unconfirmed_uids == {"old"}


def gmail_store(monkeypatch, fake_store):
    """A Gmail account with one stored inbox row; returns the store calls that take a mail out of its folder."""
    from db.models.mail_sync_state import MailSyncState
    fake_store.accounts["a"] = account("google", "oauth2")
    fake_store.states["a"] = MailSyncState(account_id="a", cursor="7")
    fake_store.messages["kept"] = stored("kept", "unlisted")
    monkeypatch.setattr(sync_gmail, "fetch_bodies", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.backfill.env, "mail_backfill_days", 0)
    monkeypatch.setattr(sync.message_access, "upsert_message", AsyncMock(return_value=SimpleNamespace(id="local-new")))
    calls = SimpleNamespace(delete_folder=AsyncMock(return_value=0), drop_gone=AsyncMock(),
                            reconcile_label_folders=AsyncMock(return_value=(set(), {})))
    for name, call in vars(calls).items():
        monkeypatch.setattr(sync.message_access, name, call)
    return calls


@pytest.mark.anyio
@pytest.mark.parametrize("more", [True, False], ids=["unfinished", "finished"])
async def test_gmail_rebuild_that_stops_at_its_limit_deletes_no_stored_row(monkeypatch, fake_store, more):
    """The pages a rebuild did not read may hold any stored mail: it used to delete every row it had not listed yet."""
    await token_setup(monkeypatch, sync_gmail)
    def gmail(request):
        path = request.url.path
        if path.endswith("/history"):
            return httpx.Response(404)
        if path.endswith("/profile"):
            return httpx.Response(200, json={"historyId": "42"})
        if path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "m1", "threadId": "t"}], **({"nextPageToken": "next"} if more else {})})
        return httpx.Response(200, json=gmail_message(path.rsplit("/", 1)[1]))
    mock_client(monkeypatch, sync_gmail, gmail)
    calls = gmail_store(monkeypatch, fake_store)
    monkeypatch.setattr(sync.mail_env, "mail_sync_page_size", 1)
    result = await sync.sync_account("a")
    assert (result.status, result.cursor, result.synced) == ("ok", "42", 1)
    # Negative case: a rebuild that read its listing to the end still replaces the indexed inbox.
    assert calls.delete_folder.await_count == (0 if more else 1)


@pytest.mark.anyio
@pytest.mark.parametrize("broken", [True, False], ids=["incomplete", "complete"])
async def test_gmail_history_checks_every_entry_before_a_deletion_or_move_counts(monkeypatch, fake_store, caplog, broken):
    """A null entry used to fail the poll, and a deletion was applied before its thread ID was checked."""
    await token_setup(monkeypatch, sync_gmail)
    odd = [None, "no object", {"messagesAdded": [None, "x", {"message": None}], "labelsAdded": "no list"},
           {"messagesDeleted": [{"message": {"id": "kept", "threadId": 7}}]}]
    def gmail(request):
        if request.url.path.endswith("/history"):
            return httpx.Response(200, json={"historyId": "9", "history": [
                *(odd if broken else []), {"messagesAdded": [{"message": {"id": "new", "threadId": "t"}}]},
                {"labelsAdded": [{"message": {"id": "trashed"}}], "messagesDeleted": [{"message": {"id": "gone", "threadId": "t"}}]}]})
        uid = request.url.path.rsplit("/", 1)[1]
        return httpx.Response(200, json=gmail_message(uid, labels=["TRASH"] if uid == "trashed" else ["INBOX"]))
    mock_client(monkeypatch, sync_gmail, gmail)
    changes = await sync_gmail.fetch_changes(account("google", "oauth2"), cursor="7", folders=["INBOX"], limit=10, max_body_chars=100)
    # The usable entries are read as before, and "kept" is in no list.
    assert changes.incomplete is broken and changes.cursor == "9" and changes.deleted == {"gone"}
    assert sorted(changes.moved_out) == ["gone", "trashed"] and [row["provider_uid"] for row in changes.upserts] == ["new"]
    assert ("listed entries skipped, no usable message or thread ID (7)" in caplog.text) is broken
    calls = gmail_store(monkeypatch, fake_store)
    result = await sync.sync_account("a")
    assert (result.status, result.cursor, result.synced) == ("ok", "9", 1)
    moved, trashed = calls.reconcile_label_folders.await_args.args[3], calls.reconcile_label_folders.await_args.kwargs["trashed"]
    if broken:
        # The page is incomplete: it stores its new mail and takes no stored mail out of its folder.
        assert (moved, trashed) == (set(), set())
        calls.drop_gone.assert_not_awaited()
    else:
        assert (moved, trashed) == ({"gone", "trashed"}, {"trashed"})
        assert calls.drop_gone.await_args.args[3] == {"gone"}


@pytest.mark.anyio
@pytest.mark.parametrize("answer", [
    {"id": "other", "threadId": "t", "labelIds": ["TRASH"]}, {"id": "m", "threadId": 7, "labelIds": ["TRASH"]},
    {"id": "m", "threadId": NUL_ID, "labelIds": []}, {"id": "m", "threadId": "t"}, "no object"], ids=repr)
async def test_gmail_label_read_that_is_not_the_mail_asked_for_changes_nothing(monkeypatch, answer):
    """A mismatched message ID failed the poll, and a malformed thread ID let the labels move or drop the stored mail."""
    await token_setup(monkeypatch, sync_gmail)
    def gmail(request):
        uid = request.url.path.rsplit("/", 1)[1]
        if uid == "gone":
            return httpx.Response(404)
        return as_sent(answer if uid == "m" else {"id": uid, "threadId": "t", "labelIds": ["INBOX", "UNREAD"]})
    mock_client(monkeypatch, sync_gmail, gmail)
    monkeypatch.setattr(sync.message_access, "trash_conflicts", AsyncMock(return_value={"m": "", "gone": "", "back": ""}))
    changes = sync_types.SyncChanges(upserts=[{"provider_uid": "m"}, {"provider_uid": "back"}], read_updates={"m": True})
    await sync._check_native_returns(account("google", "oauth2"), changes)
    assert changes.unanswered == {"m"} and changes.incomplete
    assert "m" not in changes.moved_out and "m" not in changes.trashed and "m" not in changes.confirmed_inbox and not changes.read_updates.get("m")
    # Negative case: the answers beside it still count, a 404 as gone and a matching one as present.
    assert changes.moved_out == ["gone"] and changes.confirmed_inbox == {"back"}
    assert [row["provider_uid"] for row in changes.upserts] == ["back"]


@pytest.mark.anyio
@pytest.mark.parametrize("entry", [None, {"id": ""}, {"id": 7}, {"id": NUL_ID, "labelIds": ["INBOX"]}, "none"], ids=repr)
async def test_connector_member_list_that_left_an_entry_out_proves_no_singleton(monkeypatch, entry):
    """Filtering the list left one member, and the singleton fallback then took an archived mail for inbox mail."""
    listed = [{"id": "arch"}] if entry == "none" else [entry, {"id": "arch"}]
    async def provider(_, tool, args):
        if tool == "get_thread":
            return {"id": "t", "messages": [{"id": "arch", "date": "2026-01-20T10:00:00+00:00"}]}
        return {"threads": [{"id": "t", "messages": listed}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(sync_connector.message_access, "known_uids", AsyncMock(return_value={}))
    monkeypatch.setattr(sync_connector.message_access, "archived_connector_members", AsyncMock(return_value=[]))
    scanned = await sync_connector.fetch_changes(account("gmail", "connector"), cursor="15", folders=["INBOX"], limit=10, max_body_chars=100)
    retried = await sync_connector.retry_threads(account("gmail", "connector"), ["t"], 100)
    for changes in (scanned, retried):
        if entry == "none":
            # Negative case: a member list that left nothing out still proves the only member.
            assert [row["provider_uid"] for row in changes.upserts] == ["arch"] and not changes.incomplete
        else:
            assert not changes.upserts and not changes.moved_out and changes.incomplete
            assert changes.unconfirmed_uids == {"arch"} and changes.deferred_threads == ["t"]


@pytest.mark.anyio
async def test_merged_connector_reads_stay_incomplete():
    current, later = sync_types.SyncChanges(moved_out=["left"]), sync_types.SyncChanges(incomplete=True)
    sync_connector.merge_observations(current, later)
    assert current.incomplete and current.removals() == (set(), set(), set())


@pytest.mark.anyio
async def test_a_rebuild_page_with_more_to_come_deletes_no_stored_row(monkeypatch, fake_store):
    owner = await graph_owner_after_reset(fake_store, monkeypatch)
    page = sync_types.SyncChanges(full_rebuild=True, initial_pending=True, cursor="https://graph.microsoft.com/v1.0/page-2")
    monkeypatch.setattr(sync_graph, "fetch_changes", AsyncMock(return_value=page))
    delete_folder = AsyncMock(return_value=0)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)
    assert (await sync.sync_account(owner.id)).status == "ok"
    delete_folder.assert_not_awaited()
    assert folders(fake_store) == {"a": "INBOX", "b": "INBOX", "gone": "INBOX"}
