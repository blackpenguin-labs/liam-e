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
@pytest.mark.parametrize("unusable", [True, False], ids=["unusable-uid", "all-usable"])
async def test_imap_page_with_an_unusable_search_uid_only_adds(monkeypatch, fake_store, caplog, cursor, unusable):
    """A search answer with a token that is no UID stores its valid mail and does nothing else:
    the stored mail the server no longer lists stays in its folder, a row hidden by a flag is not
    restored, a rebuild deletes nothing, and the scan position stays where it was."""
    class Server(FakeIMAP):
        def uid(self, command, *args):
            if command == "search" and unusable:
                return "OK", [b"invalid +123 1_24 4294967296 " + b"9" * 5000, b"121 122"]
            return super().uid(command, *args)

    server = Server([121, 122])
    owner = account()
    fake_store.accounts[owner.id] = owner
    # Stored in the inbox, and no longer on the server.
    fake_store.messages["local-119"] = stored("local-119", "119", validity="7")
    # Stored outside the inbox, hidden by a \Deleted flag the server no longer reports.
    fake_store.messages["local-122"] = stored("local-122", "7:122", validity="7")
    fake_store.messages["local-122"].folder = "IMAP_DELETED"
    restore = AsyncMock(return_value=True)
    monkeypatch.setattr(sync.message_access, "restore_imap_flagged", restore)
    if unusable:
        # A trash conflict on the page: the confirmation is not asked for, so its failure cannot
        # stop the page.
        monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={"122": None}))
        monkeypatch.setattr(sync_imap, "confirm_inbox", AsyncMock(side_effect=OSError("test-only")))
    await sync.sync_state_access.save_state(account_id=owner.id, cursor=cursor, status="ok")
    live_imap(monkeypatch, server)
    monkeypatch.setattr(sync.message_access, "rebuild_imap_uids", AsyncMock(return_value=set()))
    monkeypatch.setattr(sync.message_access, "imap_inbox_moves_in_generation", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.message_access, "absorb_loaded_copies", AsyncMock())
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    delete_folder = AsyncMock(return_value=0)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)
    set_state = AsyncMock()
    monkeypatch.setattr(sync.message_access, "set_state", set_state)
    upsert = AsyncMock(return_value=SimpleNamespace(id="local-121"))
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)

    for _ in range(2):
        assert (await sync.sync_account(owner.id)).status == "ok"
        assert fake_store.states[owner.id].cursor == (cursor if unusable else "7:122")
    moves = [call for call in set_state.await_args_list if "folder" in call.kwargs]
    if unusable:
        # The same page is read again on every poll until the answer can be used whole.
        assert [call.kwargs["provider_uid"] for call in upsert.await_args_list] == ["121", "121"] and not moves
        restore.assert_not_awaited()
        assert fake_store.messages["local-122"].folder == "IMAP_DELETED"
        delete_folder.assert_not_awaited()
        assert [record.getMessage() for record in caplog.records if record.name == sync_imap.__name__] == [
            "IMAP inbox search skipped 5 malformed UID tokens",
            "IMAP inbox search skipped 5 malformed UID tokens",
        ]
    else:
        # Negative case: the same page without the token takes the stored mail out of the inbox
        # and brings the hidden row back.
        assert {call.kwargs["provider_uid"] for call in upsert.await_args_list} == {"121", "122"}
        assert restore.await_args.args[2:4] == ("122", "local-122")
        assert delete_folder.await_count == 1 if not cursor else {call.args[0] for call in moves} == {"local-119"}


@pytest.mark.anyio
async def test_imap_incomplete_rebuild_leaves_a_colliding_uid_to_the_complete_page(monkeypatch, fake_store, caplog):
    """A new mailbox generation lists UID 119, which an inbox row of the old generation also
    carries. While the search answer holds a token that is no UID, that row is neither
    overwritten nor deleted: the delivery is reported as waiting, the scan position stays, and
    the rebuild of the first complete answer stores it."""
    class Server(FakeIMAP):
        whole = False

        def uid(self, command, *args):
            if command == "search" and not self.whole:
                return "OK", [b"1_24 119 121"]
            return super().uid(command, *args)

    server = Server([119, 121], validity=8)
    owner = account()
    fake_store.accounts[owner.id] = owner
    fake_store.messages["local-119"] = stored("local-119", "119", validity="7")
    await sync.sync_state_access.save_state(account_id=owner.id, cursor="7:120", status="ok")
    live_imap(monkeypatch, server)
    monkeypatch.setattr(sync.message_access, "rebuild_imap_uids", AsyncMock(return_value=set()))
    monkeypatch.setattr(sync.message_access, "imap_inbox_moves_in_generation", AsyncMock(return_value={}))
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    delete_folder = AsyncMock(return_value=0)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)
    upsert = AsyncMock(return_value=SimpleNamespace(id="local-new"))
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)

    for _ in range(2):
        assert (await sync.sync_account(owner.id)).status == "ok"
        assert fake_store.states[owner.id].cursor == "7:120"
    assert [call.kwargs["provider_uid"] for call in upsert.await_args_list] == ["121", "121"]
    delete_folder.assert_not_awaited()
    assert [record.getMessage() for record in caplog.records if record.name == sync.__name__ and "wait" in record.getMessage()] == [
        "IMAP rebuild incomplete: 1 listed mails wait for a complete search answer"] * 2

    server.whole = True
    upsert.reset_mock()
    assert (await sync.sync_account(owner.id)).status == "ok"
    assert fake_store.states[owner.id].cursor == "8:121"
    assert [call.kwargs["provider_uid"] for call in upsert.await_args_list] == ["119", "121"]
    assert delete_folder.await_args.kwargs["exclude_uids"] == set()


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
            return {"id": args["threadId"], "messages": [{"id": uid, "date": datetime.fromtimestamp(ts, UTC).isoformat(), "labelIds": ["INBOX"]} for uid, ts in threads[args["threadId"]]]}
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
            return {"id": args["threadId"], "messages": [{"id": uid, "date": datetime.fromtimestamp(ts, UTC).isoformat(), "labelIds": ["INBOX"]} for uid, ts in stamps]}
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
            return {"id": args["threadId"], "messages": [{"id": uid, "date": datetime.fromtimestamp(ts, UTC).isoformat(), "labelIds": ["INBOX"]} for uid, ts in threads[args["threadId"]]]}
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

    async def reconcile(session, account_id, inbox, archived, *, verified, restored, trashed, spam=None):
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
    labels = AsyncMock(return_value={})
    monkeypatch.setattr(sync_gmail, "current_labels", labels)
    changes = sync_types.SyncChanges(moved_out=["gone", "back"], deleted={"gone"})
    await sync._check_native_returns(account("google", "oauth2"), changes)
    assert labels.await_args.args[1] == {"back"}


@pytest.mark.anyio
async def test_gmail_return_check_skips_label_lookup_when_only_deleted_candidates_remain(monkeypatch):
    monkeypatch.setattr(sync.message_access, "trash_conflicts", AsyncMock(return_value={"gone": ""}))
    labels = AsyncMock(return_value={})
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
    assert await sync_gmail.current_labels(account("google", "oauth2"), set()) == {}
    load_credentials.assert_not_awaited()


NUL_ID, HALF_ID = "bad\x00id", "bad\ud83did"


def as_sent(body):
    """A provider answer as it arrives: JSON escapes half a surrogate pair, which UTF-8 cannot hold."""
    return httpx.Response(200, content=json.dumps(body), headers={"content-type": "application/json"})


def gmail_message(uid, *, labels=("INBOX",), **fields):
    return {"id": uid, "threadId": f"t-{uid}", "labelIds": list(labels), "payload": {"headers": []}, **fields}


def held_anywhere(fake_store):
    """The accessor's answer: which of these provider IDs the index holds, in any folder."""
    async def held_uids(account_id, uids, **kwargs):
        return {row.provider_uid for row in fake_store.messages.values() if row.account_id == account_id and row.provider_uid in uids}
    return held_uids


def gmail_store(monkeypatch, fake_store):
    """A Gmail account with one stored inbox row and one archived row; returns the store calls
    that write a mail or take one out of its folder."""
    from db.models.mail_sync_state import MailSyncState
    fake_store.accounts["a"] = account("google", "oauth2")
    fake_store.states["a"] = MailSyncState(account_id="a", cursor="7")
    fake_store.messages["kept"] = stored("kept", "unlisted")
    # Stored outside the inbox; Gmail lists its mail in the inbox again.
    fake_store.messages["archived"] = stored("archived", "back")
    fake_store.messages["archived"].folder = "ARCHIVE"
    monkeypatch.setattr(sync_gmail, "fetch_bodies", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.backfill.env, "mail_backfill_days", 0)
    monkeypatch.setattr(sync.message_access, "held_uids", held_anywhere(fake_store))
    calls = SimpleNamespace(delete_folder=AsyncMock(return_value=0), drop_gone=AsyncMock(),
                            upsert_message=AsyncMock(return_value=SimpleNamespace(id="local-new")),
                            reconcile_label_folders=AsyncMock(return_value=(set(), {})))
    for name, call in vars(calls).items():
        monkeypatch.setattr(sync.message_access, name, call)
    return calls


@pytest.mark.anyio
async def test_gmail_label_history_uses_minimal_reads_for_stored_mail(monkeypatch, fake_store):
    await token_setup(monkeypatch, sync_gmail)
    calls = gmail_store(monkeypatch, fake_store)
    kept = fake_store.messages["kept"]
    kept.body_text = "Stored content"
    reads = {}

    def gmail(request):
        if request.url.path.endswith("/history"):
            def entries(*uids):
                return [{"message": {"id": uid}} for uid in uids]
            return as_sent({"historyId": "9", "history": [{
                "messagesAdded": entries("new"), "labelsAdded": entries("new", "back", "unindexed"),
                "labelsRemoved": entries("unlisted", "deleted"), "messagesDeleted": entries("deleted"),
            }]})
        uid = request.url.path.rsplit("/", 1)[1]
        assert uid not in reads
        reads[uid] = request.url.params["format"]
        if uid == "unlisted":
            return as_sent({"id": uid})  # An archive with zero labels can omit the array.
        if uid == "back":
            return as_sent({"id": uid, "labelIds": ["INBOX", "UNREAD", "STARRED", "Label_1"]})
        return as_sent(gmail_message(uid))

    # Stub folder reconciliation, then run the production label-writing accessor on those rows.
    async def reconcile(session, account_id, inbox, moved, *, verified, restored, trashed, spam=None):
        assert account_id == "a" and restored == {"back"} and moved == {"unlisted", "deleted"}
        kept.folder = "ARCHIVE"
        fake_store.messages["archived"].folder = "INBOX"
        return set(), {"back": "archived"}

    calls.reconcile_label_folders.side_effect = reconcile
    write = sync.message_access.apply_gmail_labels

    async def apply_labels(session, account_id, observed, *, inbox_only):
        records = [row for row in fake_store.messages.values() if row.account_id == account_id and row.provider_uid in observed]
        await write(SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: records))),
                    account_id, observed, inbox_only=inbox_only)

    monkeypatch.setattr(sync.message_access, "apply_gmail_labels", apply_labels)
    mock_client(monkeypatch, sync_gmail, gmail)
    result = await sync.sync_account("a")
    assert result.status == "ok" and result.cursor == "9"
    assert reads == {"new": "full", "unindexed": "full", "back": "minimal", "unlisted": "minimal"}
    assert result.synced == 2
    assert kept.folder == "ARCHIVE" and kept.body_text == "Stored content" and json.loads(kept.labels_json) == []
    restored = fake_store.messages["archived"]
    assert restored.folder == "INBOX" and restored.is_flagged and not restored.is_read
    assert json.loads(restored.labels_json) == ["INBOX", "UNREAD", "STARRED", "Label_1"]


# How the full message Gmail returns for the usable listed entry "odd" names itself.
GMAIL_ANSWERS = {"answer": {"id": NUL_ID}, "half-answer": {"id": HALF_ID}, "empty-answer": {"id": ""}, "missing-answer": {},
                 "no-text-answer": {"id": 7}, "list-answer": {"id": []}}
# What stands where a listed Gmail entry names its message. For the answers the entry is usable,
# and the full message Gmail then returns for it names itself by an unusable ID.
GMAIL_UNUSABLE = {"half-surrogate": {"id": HALF_ID}, "nul": {"id": NUL_ID}, "empty": {"id": ""}, "missing": {},
                  "no-text": {"id": 7}, "no-object": None, **dict.fromkeys(GMAIL_ANSWERS, {"id": "odd"})}


@pytest.mark.anyio
@pytest.mark.parametrize("rebuild", [False, True], ids=["history", "rebuild"])
@pytest.mark.parametrize("unusable", [*GMAIL_UNUSABLE, ""])
async def test_gmail_page_with_an_unusable_id_only_adds(monkeypatch, fake_store, rebuild, unusable):
    """The unusable ID is never asked for, and its page stores the mail it could use and does
    nothing else: no move, no merge, no trash, no deletion, no rebuild delete, and the cursor
    stays. The archived row of a mail the page lists in the inbox stays archived, and no label
    read is asked for a trash conflict, so a failing one cannot cost the page its usable mail.

    A history entry that states no message ID ("empty", "missing") is the exception: it is
    skipped and the page is applied whole
    (`test_gmail_history_entry_without_a_message_id_is_skipped`). In the rebuild listing the same
    entry keeps the page incomplete."""
    await token_setup(monkeypatch, sync_gmail)
    incomplete = bool(unusable) and (rebuild or unusable not in ("empty", "missing"))
    listed =[{"id": "new"}, {"id": "back"}, *([GMAIL_UNUSABLE[unusable]] if unusable else [])]
    read = []
    def gmail(request):
        path = request.url.path
        if path.endswith("/history"):
            return httpx.Response(404) if rebuild else as_sent({"historyId": "9", "history": [
                {"messagesAdded": [{"message": entry} for entry in listed],
                 "labelsAdded": [{"message": {"id": "trashed"}}], "messagesDeleted": [{"message": {"id": "gone"}}]}]})
        if path.endswith("/profile"):
            return httpx.Response(200, json={"historyId": "42"})
        if path.endswith("/messages"):
            return as_sent({"messages": listed})
        read.append(uid := path.rsplit("/", 1)[1])
        if uid == "odd":
            answer = {"threadId": "t-odd", "labelIds": ["TRASH"], **GMAIL_ANSWERS[unusable]}
            return as_sent({**answer, "payload": {"mimeType": "text/html", "body": {"attachmentId": "part"}}})
        return as_sent(gmail_message(uid, labels=["TRASH"] if uid == "trashed" else ["INBOX"]))
    mock_client(monkeypatch, sync_gmail, gmail)
    calls = gmail_store(monkeypatch, fake_store)
    if incomplete:
        monkeypatch.setattr(sync.message_access, "trash_conflicts", AsyncMock(return_value={"new": "t-new"}))
        monkeypatch.setattr(sync_gmail, "current_labels", AsyncMock(side_effect=httpx.ReadTimeout("test-only")))
    result = await sync.sync_account("a")
    assert result.status == "ok"
    # No request beyond the usable IDs, and none for an HTML part under the unusable one.
    assert sorted(read) == sorted(["new", "back", *([] if rebuild else ["trashed"]), *(["odd"] if unusable in GMAIL_ANSWERS else [])])
    written = sorted(call.kwargs["provider_uid"] for call in calls.upsert_message.await_args_list)
    if incomplete:
        assert fake_store.states["a"].cursor == "7" == result.cursor
        assert (written, result.synced) == (["new"], 1)
        calls.reconcile_label_folders.assert_not_awaited()
        calls.drop_gone.assert_not_awaited()
        calls.delete_folder.assert_not_awaited()
    else:
        # Negative case: the same page without the unusable ID brings the archived mail back and
        # removes what it reports gone.
        inbox, moved = calls.reconcile_label_folders.await_args.args[2:4]
        trashed = calls.reconcile_label_folders.await_args.kwargs["trashed"]
        assert written == ["back", "new"] and inbox == {"back", "new"}
        assert fake_store.states["a"].cursor == ("42" if rebuild else "9")
        assert calls.delete_folder.await_count == (1 if rebuild else 0)
        assert rebuild or ((moved, trashed) == ({"gone", "trashed"}, {"trashed"}) and calls.drop_gone.await_args.args[3] == {"gone"})


@pytest.mark.anyio
@pytest.mark.parametrize("entry", [{}, {"message": {}}, {"message": {"id": ""}}, {"message": {"id": None}}],
                         ids=["no-message", "missing", "empty", "null"])
async def test_gmail_history_entry_without_a_message_id_is_skipped(monkeypatch, fake_store, entry):
    """A history entry that states no message ID names no mail. As before, it is skipped: the poll
    is complete, the mail beside it is stored, the removals of the page are applied and the cursor
    advances."""
    await token_setup(monkeypatch, sync_gmail)
    read = []
    def gmail(request):
        if request.url.path.endswith("/history"):
            return as_sent({"historyId": "9", "history": [
                {"messagesAdded": [{"message": {"id": "new"}}, entry], "labelsRemoved": [entry],
                 "messagesDeleted": [{"message": {"id": "gone"}}, entry]}]})
        read.append(uid := request.url.path.rsplit("/", 1)[1])
        return as_sent(gmail_message(uid))
    mock_client(monkeypatch, sync_gmail, gmail)
    calls = gmail_store(monkeypatch, fake_store)
    changes = await sync_gmail.fetch_changes(fake_store.accounts["a"], cursor="7", folders=[], limit=50, max_body_chars=1000)
    assert not changes.incomplete and changes.deleted == {"gone"}
    result = await sync.sync_account("a")
    assert (result.status, result.synced, fake_store.states["a"].cursor) == ("ok", 1, "9")
    assert set(read) == {"new"}
    assert [call.kwargs["provider_uid"] for call in calls.upsert_message.await_args_list] == ["new"]
    assert calls.reconcile_label_folders.await_args.args[2:4] == ({"new"}, {"gone"})
    assert calls.drop_gone.await_args.args[3] == {"gone"}


@pytest.mark.anyio
@pytest.mark.parametrize("cursor", [STORED_LINK, ""], ids=["delta", "fresh"])
@pytest.mark.parametrize("unusable", [True, False], ids=["unusable-id", "all-usable"])
async def test_graph_page_with_an_unusable_id_only_adds(monkeypatch, fake_store, cursor, unusable):
    """Also for a mail whose row the app moved to the trash and Graph holds in the inbox again
    under its old ID ("back"): its row is neither brought back nor merged by such a page."""
    from db.models.mail_message import MailMessage
    owner = await graph_owner_after_reset(fake_store, monkeypatch)
    fake_store.states[owner.id].cursor = cursor
    fake_store.messages["local-trash"] = MailMessage(id="local-trash", account_id=owner.id, provider_uid="in-trash", folder="TRASH")
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={"back": "local-trash"}))
    # An incomplete page does not ask for the confirmation, so its failure cannot stop the page.
    confirm = AsyncMock(return_value={"back"}, side_effect=httpx.ReadTimeout("test-only") if unusable else None)
    monkeypatch.setattr(sync_graph, "confirm_inbox", confirm)
    native = AsyncMock(return_value=True)
    monkeypatch.setattr(sync.message_access, "reconcile_native_trash", native)
    requests = []
    def graph(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"@odata.deltaLink": NEXT_LINK, "value": [
            {"id": "new", "subject": "N"}, {"id": "back", "subject": "B"},
            *([{"id": NUL_ID, "hasAttachments": True}] if unusable else []),
            {"id": "gone", "@removed": {"reason": "deleted"}}]})
    mock_client(monkeypatch, sync_graph, graph)
    delete_folder = AsyncMock(return_value=0)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)
    assert (await sync.sync_account(owner.id)).status == "ok"
    # The unusable ID reached no request: only the delta itself was asked for.
    assert len(requests) == 1 and folders(fake_store)["new"] == "INBOX"
    if unusable:
        assert fake_store.states[owner.id].cursor == cursor
        assert folders(fake_store) == {"a": "INBOX", "b": "INBOX", "gone": "INBOX", "new": "INBOX", "in-trash": "TRASH"}
        native.assert_not_awaited()
        confirm.assert_not_awaited()
        delete_folder.assert_not_awaited()
    else:
        # Negative case: the same page without the unusable ID brings the trashed mail back and
        # removes what it reports gone.
        assert fake_store.states[owner.id].cursor == NEXT_LINK
        assert native.await_args.args[2:4] == ("back", "local-trash") and folders(fake_store)["back"] == "INBOX"
        assert delete_folder.await_count == 1 if not cursor else folders(fake_store)["gone"] == "ARCHIVE"


# A listed thread, and a member of a thread answer, without an ID a request or query can carry.
CONNECTOR_THREADS = {"thread": {"id": NUL_ID}, "empty-thread": {"id": ""}, "missing-thread": {},
                     "no-text-thread": {"id": 5}, "no-object-thread": None}
# A member that states no ID at all (missing, empty) is skipped without marking the poll:
# `test_connector_member_without_a_message_id_is_skipped`.
CONNECTOR_MEMBERS = {"member": {"id": NUL_ID}, "no-text-member": {"id": 5}}


@pytest.mark.anyio
@pytest.mark.parametrize("unusable", [*CONNECTOR_THREADS, *CONNECTOR_MEMBERS, "listed-member", "listed-labels", "unread-listed-member", "unread-search", ""])
async def test_connector_page_with_an_unusable_id_only_adds(monkeypatch, fake_store, unusable):
    """An unusable thread ID is never read, an unusable member is never stored, and their page
    takes no stored mail out of the inbox, brings no archived row back and keeps the scan position.

    "unread-listed-member": the listing names the unusable member, and the full read of its thread
    returns nothing. "unread-search": the search for unread threads holds the unusable thread ID;
    it then proves no stored mail read. "listed-labels": only the listing gives labels. Those of
    the usable member beside the unusable one still count for exactly that member, while a thread
    whose listing names only an unusable member proves nothing about the one mail its read returns."""
    from api.mail import connector_mailbox
    owner = await fake_store.create_account(provider="gmail", auth_type="mistral_connector", email_address="me@example.test")
    await fake_store.save_state(account_id=owner.id, cursor="15", connector_cursor="15")
    # Stored in the inbox; its thread is in no listing any more.
    fake_store.messages["local-old"] = stored("local-old", "old", thread="t-old")
    # Stored outside the inbox; its mail is listed in the inbox again.
    fake_store.messages["local-back"] = stored("local-back", "back", thread="t")
    fake_store.messages["local-back"].folder = "ARCHIVE"
    # Stored unread in the inbox; its thread is listed without members, so only the search for
    # unread threads says whether it was read.
    fake_store.messages["local-unread"] = stored("local-unread", "unread", thread="t")
    set_state = AsyncMock()
    monkeypatch.setattr(sync.message_access, "set_state", set_state)
    for row in fake_store.messages.values():
        row.account_id = owner.id
    stamp = "2026-01-20T10:00:00+00:00"
    read = []
    async def provider(_, tool, args):
        if tool == "get_thread":
            read.append(args["threadId"])
            if args["threadId"] == "t-solo":
                return {"id": "t-solo", "messages": [{"id": "solo", "date": stamp}]}
            if args["threadId"] != "t":
                return None
            if unusable == "listed-labels":
                return {"id": "t", "messages": [{"id": "new", "date": stamp}, {"id": "back", "date": stamp, "labelIds": ["INBOX"]}]}
            return {"id": "t", "messages": [{"id": "new", "date": stamp, "labelIds": ["INBOX"]}, {"id": "back", "date": stamp, "labelIds": ["INBOX"]},
                                             *([{**CONNECTOR_MEMBERS[unusable], "date": stamp, "labelIds": ["TRASH"]}] if unusable in CONNECTOR_MEMBERS else [])]}
        if "is:unread" in args["query"]:
            return {"threads": [{"id": NUL_ID}] if unusable == "unread-search" else []}
        listed = {"id": "t", **({"messages": [{"id": "new", "labelIds": ["INBOX", "STARRED"]}, {"id": NUL_ID, "labelIds": ["INBOX"]}]}
                                if unusable in ("listed-member", "listed-labels") else {})}
        return {"threads": [*([CONNECTOR_THREADS[unusable]] if unusable in CONNECTOR_THREADS else []),
                            *([{"id": "t-unread", "messages": [{"id": NUL_ID}]}] if unusable == "unread-listed-member" else []),
                            *([{"id": "t-solo", "messages": [{"id": NUL_ID, "labelIds": ["INBOX"]}]}] if unusable == "listed-labels" else []), listed]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(connector_mailbox, "inbox_only", lambda account: True)
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    monkeypatch.setattr(sync.message_access, "held_uids", held_anywhere(fake_store))
    reconcile = AsyncMock(return_value=(set(), {}))
    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", reconcile)
    upsert = AsyncMock(return_value=SimpleNamespace(id="local-new"))
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    assert (await sync.sync_account(owner.id)).status == "ok"
    state = fake_store.states[owner.id]
    written = [call.kwargs["provider_uid"] for call in upsert.await_args_list]
    assert read == [*(["t-unread"] if unusable == "unread-listed-member" else []), *(["t-solo"] if unusable == "listed-labels" else []), "t"]
    if unusable == "listed-labels":
        # The usable member is stored with the labels the listing gave for it.
        assert upsert.await_args.kwargs["is_flagged"] is True and json.loads(upsert.await_args.kwargs["labels_json"]) == ["INBOX", "STARRED"]
    # A complete search for unread threads that does not list the thread proves its mail read.
    marked_read = [call.args[0] for call in set_state.await_args_list if call.kwargs.get("is_read")]
    assert marked_read == ([] if unusable == "unread-search" else ["local-unread"])
    if unusable:
        assert (state.cursor, state.connector_cursor, state.connector_deferred_threads) == ("15", "15", [])
        assert written == ["new"]
        reconcile.assert_not_awaited()
    else:
        # Negative case: the same page without the unusable ID takes the unlisted mail out of the
        # inbox and brings the archived one back.
        assert state.cursor == state.connector_cursor == str(int(datetime.fromisoformat(stamp).timestamp()))
        assert written == ["new", "back"] and reconcile.await_args.args[2:4] == ({"new", "back"}, {"old"})


@pytest.mark.anyio
@pytest.mark.parametrize("absent", [{}, {"id": ""}, {"id": None}], ids=["missing", "empty", "null"])
async def test_connector_member_without_a_message_id_is_skipped(monkeypatch, fake_store, absent):
    """A thread member that states no message ID, in the listing or in the full thread answer, is
    skipped as before: the poll is complete, the scan position advances and removals are applied.
    Its valid siblings keep the labels the listing gave them. Nothing is inferred from the skipped
    entry: the one mail of a thread whose listing names only such a member stays unconfirmed."""
    from api.mail import connector_mailbox
    owner = await fake_store.create_account(provider="gmail", auth_type="mistral_connector", email_address="me@example.test")
    await fake_store.save_state(account_id=owner.id, cursor="15", connector_cursor="15")
    # Stored in the inbox; its thread is in no listing any more.
    fake_store.messages["local-old"] = stored("local-old", "old", thread="t-old")
    fake_store.messages["local-old"].account_id = owner.id
    stamp = "2026-01-20T10:00:00+00:00"
    async def provider(_, tool, args):
        if tool == "get_thread" and args["threadId"] == "t-solo":
            return {"id": "t-solo", "messages": [{"id": "solo", "date": stamp}]}
        if tool == "get_thread":
            # Labels come from the listing only; the answer also holds a member without an ID.
            return {"id": "t", "messages": [{"id": "new", "date": stamp}, {**absent, "date": stamp, "labelIds": ["TRASH"]}]}
        if "is:unread" in args["query"]:
            return {"threads": []}
        return {"threads": [{"id": "t", "messages": [{"id": "new", "labelIds": ["INBOX", "STARRED"]}, {**absent, "labelIds": ["INBOX"]}]},
                            {"id": "t-solo", "messages": [{**absent, "labelIds": ["INBOX"]}]}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(connector_mailbox, "inbox_only", lambda account: True)
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    monkeypatch.setattr(sync.message_access, "held_uids", held_anywhere(fake_store))
    reconcile = AsyncMock(return_value=(set(), {}))
    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", reconcile)
    upsert = AsyncMock(return_value=SimpleNamespace(id="local-new"))
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    assert (await sync.sync_account(owner.id)).status == "ok"
    state = fake_store.states[owner.id]
    assert [call.kwargs["provider_uid"] for call in upsert.await_args_list] == ["new"]
    assert upsert.await_args.kwargs["is_flagged"] is True and json.loads(upsert.await_args.kwargs["labels_json"]) == ["INBOX", "STARRED"]
    # Complete: the unlisted mail leaves the inbox and the scan position advances.
    assert reconcile.await_args.args[2:4] == ({"new"}, {"old"})
    assert state.cursor == state.connector_cursor == str(int(datetime.fromisoformat(stamp).timestamp()))
    # Both threads are read again later, as before: one for its skipped member, one unconfirmed.
    assert sorted(state.connector_deferred_threads) == ["t", "t-solo"]


@pytest.mark.anyio
@pytest.mark.parametrize("named", [{}, {"id": ""}, {"id": 5}, {"id": NUL_ID}, {"id": "t-odd"}],
                         ids=["missing", "empty", "no-text", "nul", "usable"])
async def test_connector_thread_answer_without_a_usable_thread_id_makes_the_poll_incomplete(monkeypatch, fake_store, named):
    """The full answer for a listed thread does not say which thread it holds. Its members are
    not stored, and the poll is incomplete: it stores the mail of the other thread, takes no
    stored mail out of the inbox and keeps the scan position."""
    from api.mail import connector_mailbox
    owner = await fake_store.create_account(provider="gmail", auth_type="mistral_connector", email_address="me@example.test")
    await fake_store.save_state(account_id=owner.id, cursor="15", connector_cursor="15")
    # Stored in the inbox; its thread is in no listing any more.
    fake_store.messages["local-old"] = stored("local-old", "old", thread="t-old")
    fake_store.messages["local-old"].account_id = owner.id
    stamp = "2026-01-20T10:00:00+00:00"
    async def provider(_, tool, args):
        if tool == "get_thread" and args["threadId"] == "t-odd":
            return {**named, "messages": [{"id": "odd", "date": stamp, "labelIds": ["INBOX"]}]}
        if tool == "get_thread":
            return {"id": "t", "messages": [{"id": "new", "date": stamp, "labelIds": ["INBOX"]}]}
        return {"threads": [{"id": "t-odd"}, {"id": "t"}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(connector_mailbox, "inbox_only", lambda account: True)
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    monkeypatch.setattr(sync.message_access, "held_uids", held_anywhere(fake_store))
    reconcile = AsyncMock(return_value=(set(), {}))
    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", reconcile)
    upsert = AsyncMock(return_value=SimpleNamespace(id="local-new"))
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    assert (await sync.sync_account(owner.id)).status == "ok"
    state = fake_store.states[owner.id]
    written = [call.kwargs["provider_uid"] for call in upsert.await_args_list]
    if named != {"id": "t-odd"}:
        assert written == ["new"]
        assert (state.cursor, state.connector_cursor, state.connector_deferred_threads) == ("15", "15", [])
        reconcile.assert_not_awaited()
    else:
        # Negative case: the answer names its thread, and the page is applied whole.
        assert written == ["odd", "new"] and reconcile.await_args.args[2:4] == ({"odd", "new"}, {"old"})
        assert state.cursor == state.connector_cursor == str(int(datetime.fromisoformat(stamp).timestamp()))


@pytest.mark.anyio
@pytest.mark.parametrize("unusable", [True, False], ids=["unusable-member", "all-usable"])
async def test_verified_connector_checkpoint_is_not_published_whole_after_an_unusable_id(monkeypatch, fake_store, unusable):
    """A verified poll checkpoints its clean delta, then reads a deferred thread, and the final
    mailbox check answers 503, so the poll falls back to the checkpoint. When the deferred thread
    held an unusable member ID, the checkpoint is no complete result: it takes no stored mail out
    of the inbox and keeps the scan position."""
    from contextlib import asynccontextmanager

    from api.mail import connector_mailbox
    binding = ("credential", "anchor-thread", "anchor-message")
    owner = await fake_store.create_account(provider="gmail", auth_type="mistral_connector", email_address="me@example.test")
    await fake_store.save_state(account_id=owner.id, cursor="15", connector_verified=True,
                                connector_cursor=connector_mailbox.encode(binding, "15"), connector_deferred_threads=["t-deferred"])
    # Stored in the inbox; its thread is in no listing any more.
    fake_store.messages["local-old"] = stored("local-old", "old", thread="t-old")
    fake_store.messages["local-old"].account_id = owner.id
    stamp = "2026-01-20T10:00:00+00:00"

    @asynccontextmanager
    async def bound_mailbox(account, **_):
        yield binding, "15"
        raise httpx.HTTPStatusError("test-only", request=httpx.Request("POST", "https://connector.test"), response=httpx.Response(503))

    async def provider(_, tool, args):
        if tool == "get_thread" and args["threadId"] == "t-deferred":
            return {"id": "t-deferred", "messages": [*([{"id": NUL_ID, "date": stamp, "labelIds": ["INBOX"]}] if unusable else []),
                                                     {"id": "late", "date": stamp, "labelIds": ["INBOX"]}]}
        if tool == "get_thread":
            return {"id": "t", "messages": [{"id": "new", "date": stamp, "labelIds": ["INBOX"]}]}
        return {"threads": [{"id": "t"}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(connector_mailbox, "inbox_only", lambda account: False)
    monkeypatch.setattr(connector_mailbox, "bound_mailbox", bound_mailbox)
    monkeypatch.setattr(connector_mailbox, "verify_bound_mailbox", AsyncMock())
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    monkeypatch.setattr(sync.message_access, "held_uids", held_anywhere(fake_store))
    reconcile = AsyncMock(return_value=(set(), {}))
    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", reconcile)
    upsert = AsyncMock(return_value=SimpleNamespace(id="local-new"))
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    assert (await sync.sync_account(owner.id)).status == "ok"
    state = fake_store.states[owner.id]
    # Only the mail of the checkpoint is stored either way: the fallback publishes what the
    # checkpoint read, not the mail a later read of the poll held beside the unusable member.
    assert [call.kwargs["provider_uid"] for call in upsert.await_args_list] == ["new"]
    if unusable:
        assert (state.cursor, state.connector_cursor) == ("15", connector_mailbox.encode(binding, "15"))
        assert state.connector_deferred_threads == ["t-deferred"]
        reconcile.assert_not_awaited()
    else:
        # Negative case: after usable answers only, the checkpoint is published whole.
        newest = str(int(datetime.fromisoformat(stamp).timestamp()))
        assert (state.cursor, state.connector_cursor) == (newest, connector_mailbox.encode(binding, newest))
        assert reconcile.await_args.args[2:4] == ({"new"}, {"old"})


@pytest.mark.anyio
async def test_inbox_only_connector_retries_the_first_import_after_an_incomplete_first_poll(monkeypatch, fake_store):
    """Both cursors start empty. The first poll lists a thread without a usable ID: it stores its
    usable mail and saves no scan position, so the second poll is a first import again and not a
    delta from "0"."""
    from api.mail import connector_mailbox
    owner = await fake_store.create_account(provider="gmail", auth_type="mistral_connector", email_address="me@example.test")
    await fake_store.save_state(account_id=owner.id, cursor="", connector_cursor="")
    stamp = "2026-01-20T10:00:00+00:00"
    listings = [[{"id": NUL_ID}, {"id": "t"}], [{"id": "t"}]]
    queries = []
    async def provider(_, tool, args):
        if tool == "get_thread":
            return {"id": "t", "messages": [{"id": "new", "date": stamp, "labelIds": ["INBOX"]}]}
        queries.append(args["query"])
        return {"threads": listings[len(queries) - 1]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(connector_mailbox, "inbox_only", lambda account: True)
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    monkeypatch.setattr(sync.message_access, "held_uids", held_anywhere(fake_store))
    reconcile = AsyncMock(return_value=(set(), {}))
    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", reconcile)
    upsert = AsyncMock(return_value=SimpleNamespace(id="local-new"))
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    assert (await sync.sync_account(owner.id)).status == "ok"
    state = fake_store.states[owner.id]
    assert [call.kwargs["provider_uid"] for call in upsert.await_args_list] == ["new"]
    assert (state.cursor, state.connector_cursor, state.rules_initial_import) == ("", "", "")
    reconcile.assert_not_awaited()
    assert (await sync.sync_account(owner.id)).status == "ok"
    state = fake_store.states[owner.id]
    # The second poll asked for the whole inbox again, not for mail after a saved position.
    assert queries == ["in:inbox", "in:inbox"]
    assert state.cursor == state.connector_cursor == str(int(datetime.fromisoformat(stamp).timestamp()))
    reconcile.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [410, 400, 500])
@pytest.mark.parametrize("unusable", [True, False], ids=["unusable-id", "all-usable"])
async def test_inbox_only_connector_import_stays_incomplete_after_an_expired_continuation(monkeypatch, fake_store, unusable, failure):
    """A resumed import reads a page with an unusable thread ID, and the continuation of that page
    is refused. 400 and 410 start the historical scan over, 500 defers it. Either way the poll
    stays incomplete: it takes no stored mail out of the inbox and keeps both cursors. It stores
    only what its own run read: "only", which the refused page alone listed, is dropped with that
    page and left to a later poll."""
    from api.mail import connector_mailbox
    resumed = "initial:" + json.dumps([15, "tok"])
    owner = await fake_store.create_account(provider="gmail", auth_type="mistral_connector", email_address="me@example.test")
    await fake_store.save_state(account_id=owner.id, cursor="15", connector_cursor=resumed)
    # Stored in the inbox; its thread is in no listing any more.
    fake_store.messages["local-old"] = stored("local-old", "old", thread="t-old")
    fake_store.messages["local-old"].account_id = owner.id
    stamp = "2026-01-20T10:00:00+00:00"
    tokens = []
    async def provider(_, tool, args):
        if tool == "get_thread":
            uid = "only" if args["threadId"] == "t-only" else "new"
            return {"id": args["threadId"], "messages": [{"id": uid, "date": stamp, "labelIds": ["INBOX"]}]}
        tokens.append(args.get("pageToken", ""))
        if tokens[-1] == "tok":
            return {"threads": [*([{"id": NUL_ID}] if unusable else []), {"id": "t"}, {"id": "t-only"}], "nextPageToken": "tok2"}
        if tokens[-1] == "tok2":
            raise httpx.HTTPStatusError("test-only", request=httpx.Request("POST", "https://connector.test"), response=httpx.Response(failure))
        return {"threads": [{"id": "t"}]}
    monkeypatch.setattr(sync_connector.connectors, "call_read_tool_json", provider)
    monkeypatch.setattr(connector_mailbox, "inbox_only", lambda account: True)
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    monkeypatch.setattr(sync.message_access, "held_uids", held_anywhere(fake_store))
    reconcile = AsyncMock(return_value=(set(), {}))
    monkeypatch.setattr(sync.message_access, "reconcile_label_folders", reconcile)
    upsert = AsyncMock(return_value=SimpleNamespace(id="local-new"))
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    assert (await sync.sync_account(owner.id)).status == "ok"
    state = fake_store.states[owner.id]
    # The historical scan read its page, was refused the continuation and, after 400 or 410, started over.
    assert tokens[-3 if failure != 500 else -2:] == ["tok", "tok2", ""][:3 if failure != 500 else 2]
    # The refused page is dropped whole, with or without an unusable entry.
    assert [call.kwargs["provider_uid"] for call in upsert.await_args_list] == ["new"]
    if unusable:
        assert (state.cursor, state.connector_cursor) == ("15", resumed)
        assert fake_store.messages["local-old"].folder == "INBOX"
        reconcile.assert_not_awaited()
    else:
        # Negative case: after usable answers only, the poll takes the unlisted mail out of the inbox
        # and saves its position.
        newest = str(int(datetime.fromisoformat(stamp).timestamp()))
        assert state.cursor == newest and state.connector_cursor == (newest if failure != 500 else "initial:" + json.dumps([newest, "tok"]))
        assert reconcile.await_args.args[2:4] == ({"new"}, {"old"})


@pytest.mark.anyio
@pytest.mark.parametrize("unusable", [True, False], ids=["unusable-id", "all-usable"])
async def test_gmail_rebuild_after_an_unusable_history_id_stays_incomplete(monkeypatch, fake_store, unusable):
    """A history page holds an unusable ID, and the next page answers 404. The rebuild that
    follows is incomplete as well: it stores what it lists, deletes nothing and keeps the cursor.
    "only", which the history page named beside the unusable ID and the rebuild listing does not
    return, is not stored: the rebuild publishes only what its own run read."""
    await token_setup(monkeypatch, sync_gmail)
    def gmail(request):
        path = request.url.path
        if path.endswith("/history"):
            if "pageToken" in request.url.params:
                return httpx.Response(404)
            return as_sent({"historyId": "9", "nextPageToken": "p2", "history": [
                {"messagesAdded": [{"message": {"id": NUL_ID if unusable else "new"}}, {"message": {"id": "only"}}]}]})
        if path.endswith("/profile"):
            return httpx.Response(200, json={"historyId": "42"})
        if path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": "new"}, {"id": "back"}]})
        return httpx.Response(200, json=gmail_message(path.rsplit("/", 1)[1]))
    mock_client(monkeypatch, sync_gmail, gmail)
    calls = gmail_store(monkeypatch, fake_store)
    result = await sync.sync_account("a")
    assert result.status == "ok"
    written = sorted(call.kwargs["provider_uid"] for call in calls.upsert_message.await_args_list)
    if unusable:
        assert fake_store.states["a"].cursor == "7" == result.cursor
        calls.delete_folder.assert_not_awaited()
        calls.reconcile_label_folders.assert_not_awaited()
    else:
        # Negative case: after usable history entries only, the rebuild deletes what it did not
        # list.
        assert fake_store.states["a"].cursor == "42"
        calls.delete_folder.assert_awaited_once()
    assert "only" not in written and "new" in written


@pytest.mark.anyio
@pytest.mark.parametrize("unusable", [True, False], ids=["unusable-id", "all-usable"])
async def test_graph_reset_after_an_unusable_delta_id_stays_incomplete(monkeypatch, fake_store, unusable):
    """A delta page holds an unusable ID, and its next link answers with a reset request. The
    round that starts over is incomplete as well: the mail its inbox check finds gone keeps its
    row, and the cursor stays. "only", which the first page held beside the unusable ID and the
    round that starts over does not return, is not stored: the round publishes only what its own
    run read."""
    owner = await graph_owner_after_reset(fake_store, monkeypatch)
    def graph(request):
        if str(request.url) == STORED_LINK:
            return as_sent({"@odata.nextLink": NEXT_LINK, "value": [{"id": NUL_ID} if unusable else {"id": "a", "subject": "A"}, {"id": "only", "subject": "O"}]})
        if str(request.url) == NEXT_LINK:
            return httpx.Response(410)
        if (uid := checked_id(request)) is not None:
            return httpx.Response(404) if uid == "gone" else httpx.Response(200, json={"id": uid})
        return httpx.Response(200, json={"@odata.deltaLink": FRESH_LINK, "value": [{"id": "new", "subject": "N"}]})
    mock_client(monkeypatch, sync_graph, graph)
    delete_folder = AsyncMock(return_value=0)
    monkeypatch.setattr(sync.message_access, "delete_folder", delete_folder)
    assert (await sync.sync_account(owner.id)).status == "ok"
    delete_folder.assert_not_awaited()
    if unusable:
        assert fake_store.states[owner.id].cursor == STORED_LINK
        assert folders(fake_store) == {"a": "INBOX", "b": "INBOX", "gone": "INBOX", "new": "INBOX"}
    else:
        # Negative case: after usable entries only, the reset moves the cursor and the inbox
        # check takes the mail Graph no longer has out of the inbox. The first round is dropped
        # whole, as it always was.
        assert fake_store.states[owner.id].cursor == FRESH_LINK
        assert folders(fake_store) == {"a": "INBOX", "b": "INBOX", "gone": "ARCHIVE", "new": "INBOX"}
