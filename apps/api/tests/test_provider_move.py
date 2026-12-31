"""Named folder moves through chat, provider confirmation, the index and Undo."""

import json
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from db.models.mail_message import MAX_FOLDER_KEY_BYTES, MAX_PROVIDER_DESTINATION_NAME_CHARS, MailMessage, folder_key_within_limit
from fastapi import HTTPException

from api.mail import action_backends, action_capabilities, actions, agent, agent_tools, proposals, providers, service, transport
from api.mail.agent_tools import TurnContext, execute_tool
from api.mail.provider_folders import ProviderFolder, graph_folders
from test_chat_proposals import store  # noqa: F401

pytestmark = pytest.mark.anyio


async def setup_mail(fake_store, provider):
    account = await fake_store.create_account(provider=provider, email_address="work@example.org",
        auth_type="oauth2" if provider == "microsoft" else "imap_password")
    ctx = TurnContext("chat", None, date.today(), account_ids=[account.id])
    mail = MailMessage(id="m", account_id=account.id, provider_uid="12", imap_uidvalidity="7" if provider == "imap" else None,
                       rfc_message_id="<synthetic@example.org>")
    fake_store.messages[mail.id] = mail
    return account, mail, ctx


@pytest.mark.parametrize(("kind", "later_move"), [
    ("move", None), ("archive", None), ("trash", None),
    ("move", "move"), ("move", "archive"), ("archive", "move"), ("archive", "trash"),
])
async def test_folder_undo_after_opening_mail(fake_store, monkeypatch, kind, later_move):
    account, mail, _ = await setup_mail(fake_store, "microsoft")
    writes = []

    def handle(request):
        writes.append((request.method, request.url.path.split("/me/messages/")[1], json.loads(request.content)))
        return httpx.Response(200, json={"id": f"message-{len(writes)}"})

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    if kind == "move":
        action = await actions.apply_provider_move(mail, account, ProviderFolder(id="first", name="Invoices"))
    else:
        action = await actions.apply_action(mail.id, kind)
    if later_move == "move":
        await actions.apply_provider_move(mail, account, ProviderFolder(id="second", name="Receipts"))
    elif later_move:
        if later_move == "archive":
            # A sync observed an external return to the inbox before the user archived it.
            await fake_store.set_message_state(mail.id, folder="INBOX")
        await actions.apply_action(mail.id, later_move)
    assert not mail.is_read
    uid = mail.provider_uid
    read = await actions.apply_action(mail.id, "mark_read")
    assert mail.is_read and writes[-1] == ("PATCH", uid, {"isRead": True})
    folder = mail.folder
    writes.clear()

    undo = await actions.undo_actions([action.id], now=datetime.now(UTC))
    if later_move:
        assert undo.skipped == [action.id]
        assert action.undone_at is None
        assert mail.folder == folder and mail.is_read
        assert not writes
        return

    assert undo.restored == [action.id]
    assert mail.folder == "INBOX" and mail.is_read
    assert writes == [("POST", f"{uid}/move", {"destinationId": "inbox"})]
    assert (await actions.undo_actions([action.id], now=datetime.now(UTC))).skipped == [action.id]
    uid = mail.provider_uid
    writes.clear()
    assert (await actions.undo_actions([read.id], now=datetime.now(UTC))).restored == [read.id]
    assert mail.folder == "INBOX" and not mail.is_read
    assert writes == [("PATCH", uid, {"isRead": False})]


async def propose(ctx, name):
    return await execute_tool("propose_action", {"message_ids": ["m"], "kind": "move", "destination": name}, ctx)


async def confirm(outcome):
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=["m"])
    return proposals.proposal_view(confirmed).result


@pytest.mark.parametrize("provider", ["microsoft", "imap"])
async def test_move_scope_and_unknown_folder_before_any_provider_request(store, fake_store, monkeypatch, provider):
    account, mail, ctx = await setup_mail(fake_store, provider)
    backend = Mock()
    monkeypatch.setattr(action_backends, "folder_backend", backend)
    capabilities = await action_capabilities.for_account(account)
    assert capabilities.move and not capabilities.label
    assert not (await action_capabilities.for_account(account.model_copy(update={"is_active": False}))).move
    assert not (await action_capabilities.for_account(account.model_copy(update={"auth_type": "mistral_connector"}))).move
    _, allowed = await agent._turn_scope_note(ctx)
    tools = {tool["function"]["name"] for tool in agent_tools.tools_for_context(ctx, allowed)}
    assert "list_provider_folders" in tools and "list_provider_labels" not in tools
    outside = await execute_tool("list_provider_folders", {"account_id": store.id}, ctx)
    assert json.loads(outside.content)["error"] == "account_out_of_scope"
    assert json.loads((await propose(ctx, "Unknown")).content)["error"] == "list_provider_folders_first"
    ctx.folder_lists[account.id] = []
    rejected = await propose(ctx, "Unknown")
    assert json.loads(rejected.content)["error"] == "provider_folder_not_found"
    assert not rejected.proposal_message and not fake_store.actions and mail.folder == "INBOX"
    backend.assert_not_called()


@pytest.mark.parametrize(("changed", "legacy_receipt"), [(None, False), (None, True), ("destination", False), ("source", False)])
async def test_graph_move_binds_nested_path_and_new_uid_through_undo(store, fake_store, monkeypatch, changed, legacy_receipt):
    account, mail, ctx = await setup_mail(fake_store, "microsoft")
    calls = []
    target = {"id": "child", "displayName": "April"}

    def handle(request):
        path = request.url.path.split("/me/")[1]
        calls.append((request.method, path))
        if request.method == "POST":
            destination = json.loads(request.content)["destinationId"]
            if path == "messages/12/move":
                assert destination == "child"
                return httpx.Response(201, json={"id": "moved"})
            assert path == "messages/moved/move" and destination == "inbox"
            return httpx.Response(201, json={"id": "restored"})
        if path == "mailFolders":
            if "page" in request.url.params:
                return httpx.Response(200, json={"value": [{"id": "parent", "displayName": "Invoices", "childFolderCount": 1}]})
            return httpx.Response(200, json={"value": [{"id": "inbox-id", "displayName": "Inbox"}],
                                            "@odata.nextLink": providers.GRAPH_API + "/me/mailFolders?page=2"})
        if path == "mailFolders/parent/childFolders":
            return httpx.Response(200, json={"value": [target]})
        return httpx.Response(200, json={"id": path.split("/")[-1] + "-id"})

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    listed = await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    assert json.loads(listed.content)["untrusted_folders"] == ["Inbox", "Invoices", "Invoices/April"]
    calls.clear()
    assert not (await propose(ctx, "April")).proposal_message
    outcome = await propose(ctx, "Invoices/April")
    assert outcome.proposal_message and not calls and mail.folder == "INBOX"
    if changed == "destination":
        target["id"] = "replacement"
    if changed == "source":
        mail.folder = "ARCHIVE"
        calls.clear()
    result = await confirm(outcome)
    if changed:
        assert result.failed[0].code == "provider_folder_changed"
        assert not any(method == "POST" for method, _ in calls)
        if changed == "source":
            assert not calls
        assert not fake_store.actions and mail.folder == ("ARCHIVE" if changed == "source" else "INBOX")
        return
    assert result.done == 1 and (mail.folder, mail.provider_uid) == ("PROVIDER:child", "moved")
    action = fake_store.actions[result.undo_action_ids[0]]
    assert action.inbox_source_uid == "12"
    previous = json.loads(action.previous_json)
    assert previous == {"folder": "INBOX", "moved_to": "PROVIDER:child"}
    if legacy_receipt:
        action.previous_json = json.dumps({**previous, "moved_to_name": "Invoices/April"})
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(agent_tools.mail_message, "list_chat_page", search)
    await execute_tool("search_messages", {"account_id": account.id, "provider_folder": "Invoices/April"}, ctx)
    assert search.await_args.kwargs["folder"] == mail.folder
    undo = await actions.undo_actions(result.undo_action_ids, now=datetime.now(UTC))
    assert undo.restored == result.undo_action_ids
    assert (mail.folder, mail.provider_uid) == ("INBOX", "restored")
    assert (await actions.undo_actions(result.undo_action_ids, now=datetime.now(UTC))).skipped == result.undo_action_ids


class Imap:
    """One indexed email. Each mailbox assigns independent UIDs and UIDVALIDITY."""

    target = 'Projekte/M&APw-nchen'

    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.boxes = {"INBOX": {"12"}, self.target: set(), "Done": set()}
        self.validity = {"INBOX": "7", self.target: "8", "Done": "9"}
        self.deleted = set()
        self.writes = []
        self.copy = None

    def login(self, *args):
        return "OK", []

    def logout(self):
        pass

    def list(self, *args):
        return "OK", [b'(\\Noselect) "/" "Projekte"', *(f'() "/" "{name}"'.encode() for name in self.boxes)]

    def select(self, name):
        self.current = name.strip('"')
        self.copy = None
        return "OK", []

    def response(self, code):
        if code == "UIDVALIDITY":
            return code, [self.validity[self.current].encode()]
        assert code == "COPYUID"
        return code, [self.copy if b"UIDPLUS" in self.capabilities else None]

    def uid(self, command, *args):
        box = self.boxes[self.current]
        if command == "SEARCH":
            return "OK", [" ".join(self.deleted if args[-1] == "DELETED" else box).encode()]
        self.writes.append(command)
        uid = args[0]
        assert uid in box
        if command in ("MOVE", "COPY"):
            target = args[1].strip('"')
            new = str(30 + len(self.writes))
            self.boxes[target].add(new)
            self.copy = f"{self.validity[target]} {uid} {new}".encode()
            if command == "MOVE":
                box.remove(uid)
        elif command == "STORE":
            assert args[1:] == ("+FLAGS", "(\\Deleted)")
            self.deleted.add(uid)
        else:
            assert command == "EXPUNGE" and b"UIDPLUS" in self.capabilities
            box.remove(uid)
            self.deleted.remove(uid)
        return "OK", []

    def expunge(self):
        self.writes.append("EXPUNGE")
        self.boxes[self.current].difference_update(self.deleted)
        self.deleted.clear()
        return "OK", []


def mock_imap(monkeypatch, capabilities):
    server = Imap(capabilities)
    monkeypatch.setattr(transport, "open_imap", Mock(return_value=server))
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test-only"))
    return server


@pytest.mark.parametrize("provider", ["microsoft", "imap"])
@pytest.mark.parametrize("suffix", [MAX_FOLDER_KEY_BYTES, MAX_FOLDER_KEY_BYTES + 1 - len("PROVIDER:")], ids=["2056-byte key", "2049-byte key"])
async def test_move_to_folder_key_above_the_shared_limit_is_refused_before_any_provider_call(store, fake_store, monkeypatch, provider, suffix):
    account, mail, ctx = await setup_mail(fake_store, provider)
    # A destination whose key exceeds the shared byte limit can never be indexed — including a
    # synthetic key of exactly 2,049 bytes, one byte over MAX_FOLDER_KEY_BYTES.
    folder = ProviderFolder(id="x" * suffix, name="Zu lang")
    assert len(folder.key.encode()) > MAX_FOLDER_KEY_BYTES
    assert not folder_key_within_limit(folder.key)

    calls = []
    real_client = httpx.AsyncClient

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"value": [], "id": "unused"})

    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    opened = Mock(side_effect=AssertionError("the provider must not be called"))
    monkeypatch.setattr(transport, "open_imap", opened)
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test-only"))

    # The move itself refuses the over-long destination before the provider backend runs.
    with pytest.raises(HTTPException) as error:
        await actions.apply_provider_move(mail, account, folder)
    assert error.value.status_code == 422
    assert error.value.detail["code"] == "folder_key_too_long"
    assert not calls and not opened.called

    # A confirmed card with such a destination fails the same way, without any provider
    # request — neither the destination re-list nor the move reaches the provider.
    ctx.folder_lists[account.id] = [folder]
    outcome = await propose(ctx, "Zu lang")
    assert outcome.proposal_message
    result = await confirm(outcome)
    assert not result.done and result.failed[0].code == "folder_key_too_long"
    assert not calls and not opened.called
    assert mail.folder == "INBOX" and not fake_store.actions


async def test_graph_discovery_offers_keys_up_to_the_limit_and_hides_longer_ones(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "microsoft")
    below = "b" * (MAX_FOLDER_KEY_BYTES - len("PROVIDER:"))
    above = "a" * MAX_FOLDER_KEY_BYTES
    assert folder_key_within_limit("PROVIDER:" + below)
    assert not folder_key_within_limit("PROVIDER:" + above)

    def handle(request):
        path = request.url.path.split("/me/")[1]
        if path == "mailFolders":
            return httpx.Response(200, json={"value": [
                {"id": "inbox-id", "displayName": "Inbox"},
                {"id": below, "displayName": "Long but storable"},
                {"id": above, "displayName": "Too long to index"},
            ]})
        return httpx.Response(200, json={"id": path.split("/")[-1] + "-id"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    listed = await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    names = json.loads(listed.content)["untrusted_folders"]
    assert "Long but storable" in names and "Too long to index" not in names


async def test_graph_discovery_traverses_children_of_a_folder_with_an_over_long_key(store, fake_store, monkeypatch):
    # A Graph folder whose own key exceeds the shared byte limit is left out of discovery, but its
    # child folders are still traversed and listed when their keys fit.
    account, mail, ctx = await setup_mail(fake_store, "microsoft")
    above = "a" * MAX_FOLDER_KEY_BYTES
    assert not folder_key_within_limit("PROVIDER:" + above)
    calls = []

    def handle(request):
        path = request.url.path.split("/me/")[1]
        calls.append(path)
        if path == "mailFolders":
            return httpx.Response(200, json={"value": [
                {"id": "inbox-id", "displayName": "Inbox"},
                {"id": above, "displayName": "Too long to index", "childFolderCount": 1},
            ]})
        if path == f"mailFolders/{above}/childFolders":
            return httpx.Response(200, json={"value": [
                {"id": "child-ok", "displayName": "Child"},
            ]})
        return httpx.Response(200, json={"id": path.split("/")[-1] + "-id"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    listed = await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    names = json.loads(listed.content)["untrusted_folders"]
    assert "Too long to index" not in names
    assert "Too long to index/Child" in names
    assert f"mailFolders/{above}/childFolders" in calls




@pytest.mark.parametrize("duplicate", [False, True])
async def test_graph_inventory_validates_actual_keys_and_tracks_skipped_ids(monkeypatch, duplicate):
    long_id = "ä" * MAX_FOLDER_KEY_BYTES
    skipped = "ü" * MAX_FOLDER_KEY_BYTES
    exact = "a" + "ü" * ((MAX_FOLDER_KEY_BYTES - len("PROVIDER:") - 1) // 2)
    assert len(("PROVIDER:" + exact).encode()) == MAX_FOLDER_KEY_BYTES

    def handle(request):
        path = request.url.path.split("/me/")[1]
        if path == "mailFolders":
            entries = [
                {"id": long_id, "displayName": "Inbox"},
                {"id": exact, "displayName": "Exact fit"},
                {"id": skipped, "displayName": "Skipped"},
            ]
            return httpx.Response(200, json={"value": entries + ([entries[-1]] if duplicate else [])})
        if path == "mailFolders/inbox":
            return httpx.Response(200, json={"id": long_id})
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    if duplicate:
        with pytest.raises(ValueError, match="Invalid Graph folder"):
            await graph_folders({})
    else:
        assert [folder.key for folder in await graph_folders({})] == ["INBOX", "PROVIDER:" + exact]



async def test_graph_discovery_lists_paths_of_any_length_and_limits_only_the_key(
    store, fake_store, monkeypatch,
):
    # No folder is hidden because its display path is long: discovery is limited by the key only,
    # and a rule shortens a longer name when it stores it. A path longer than 255 characters and
    # even one above the shared name bound stay listed, and their children are traversed and listed
    # too, as long as their own keys fit.
    account, mail, ctx = await setup_mail(fake_store, "microsoft")
    long_but_fits = "p" * 1000
    over_bound = "q" * (MAX_PROVIDER_DESTINATION_NAME_CHARS + 100)
    child_fits = "ok"
    child_over = "c" * (MAX_PROVIDER_DESTINATION_NAME_CHARS + 200)

    def handle(request):
        path = request.url.path.split("/me/")[1]
        if path == "mailFolders":
            return httpx.Response(200, json={"value": [
                {"id": "inbox-id", "displayName": "Inbox"},
                {"id": "long-id", "displayName": long_but_fits, "childFolderCount": 2},
                {"id": "over-id", "displayName": over_bound},
            ]})
        if path == "mailFolders/long-id/childFolders":
            return httpx.Response(200, json={"value": [
                {"id": "child-fits-id", "displayName": child_fits},
                {"id": "child-over-id", "displayName": child_over},
            ]})
        return httpx.Response(200, json={"id": path.split("/")[-1] + "-id"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    listed = await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    names = json.loads(listed.content)["untrusted_folders"]
    assert long_but_fits in names
    assert over_bound in names
    assert f"{long_but_fits}/{child_fits}" in names
    assert f"{long_but_fits}/{child_over}" in names

async def test_imap_discovery_offers_keys_up_to_the_limit_and_hides_longer_ones(store, fake_store, monkeypatch):
    # Long synthetic LIST entries go through the real IMAP parser: the mailbox whose wire name
    # makes the key exactly MAX_FOLDER_KEY_BYTES long stays listed, a longer one does not.
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"MOVE", b"UIDPLUS"))
    below = "b" * (MAX_FOLDER_KEY_BYTES - len("PROVIDER:"))
    above = "a" * (MAX_FOLDER_KEY_BYTES - len("PROVIDER:") + 1)
    server.boxes[below] = set()
    server.boxes[above] = set()
    assert any(len(name.encode()) + len("PROVIDER:") >= MAX_FOLDER_KEY_BYTES for name in server.boxes)
    listed = await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    names = json.loads(listed.content)["untrusted_folders"]
    assert below in names and above not in names


@pytest.mark.parametrize("capabilities", [(b"MOVE", b"UIDPLUS"), (b"MOVE",), (b"UIDPLUS",), ()])
async def test_imap_move_between_folders_and_undo_without_duplicate(store, fake_store, monkeypatch, capabilities):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, capabilities)
    listed = await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    assert json.loads(listed.content)["untrusted_folders"] == ["INBOX", "Projekte/München", "Done"]
    outcome = await propose(ctx, "Projekte/München")
    assert not server.writes and mail.folder == "INBOX"
    first = await confirm(outcome)
    assert first.done == 1 and (mail.folder, mail.provider_uid) == ("PROVIDER:" + server.target, "8:31")
    assert server.writes == (["MOVE"] if b"MOVE" in capabilities else ["COPY", "STORE", "EXPUNGE"])
    assert server.boxes == {"INBOX": set(), server.target: {"31"}, "Done": set()}
    assert fake_store.actions[first.undo_action_ids[0]].imap_source_uidvalidity == "7"
    second = await confirm(await propose(ctx, "Done"))
    assert second.done == 1 and mail.folder == "PROVIDER:Done"
    assert not server.boxes[server.target] and len(server.boxes["Done"]) == 1
    for result, target in [(second, server.target), (first, "INBOX")]:
        undo = await actions.undo_actions(result.undo_action_ids, now=datetime.now(UTC))
        assert undo.restored == result.undo_action_ids
        assert sum(map(len, server.boxes.values())) == 1 and len(server.boxes[target]) == 1
    assert mail.folder == "INBOX" and mail.imap_uidvalidity == "7" and mail.provider_uid in server.boxes["INBOX"]


async def test_imap_move_refuses_unrelated_deletions_or_new_generation(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, ())
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    server.deleted.add("22")
    result = await confirm(await propose(ctx, "Done"))
    assert not result.done and not server.writes
    server.deleted.clear()
    server.boxes["Done"].add("33")
    result = await confirm(await propose(ctx, "Done"))
    assert not result.done and not server.writes
    server.boxes["Done"].clear()
    server.validity["INBOX"] = "10"
    result = await confirm(await propose(ctx, "Done"))
    assert not result.done and not server.writes and mail.folder == "INBOX"


@pytest.mark.parametrize("provider", ["microsoft", "imap"])
async def test_move_sync_rejects_replayed_inbox_and_reuses_graph_return(fake_store, monkeypatch, provider):
    from api.mail import sync, sync_types

    account, mail, _ = await setup_mail(fake_store, provider)
    mail.folder = "PROVIDER:Done"
    mail.provider_uid = "moved" if provider == "microsoft" else "9:31"
    mail.imap_uidvalidity = None
    origins = AsyncMock(return_value={"12": mail.id})
    monkeypatch.setattr(sync.message_access, "trash_origins", origins)
    point_read = AsyncMock(return_value=set())
    monkeypatch.setattr(sync.sync_graph if provider == "microsoft" else sync.sync_imap, "confirm_inbox", point_read)
    session = AsyncMock()
    session.get.return_value = mail
    session.scalar.return_value = None
    upsert = AsyncMock(return_value=mail)
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)

    async def poll():
        changes = sync_types.SyncChanges(cursor="7:12", upserts=[{"provider_uid": "12", "folder": "INBOX"}])
        moves = await sync._check_native_returns(account, changes)
        new, _ = await sync._apply_changes(account, changes, session, False, moves)
        assert not new

    await poll()
    assert origins.await_args.kwargs["imap_validity"] == ("7" if provider == "imap" else None)
    upsert.assert_not_awaited()
    assert mail.folder == "PROVIDER:Done"
    if provider == "microsoft":
        point_read.return_value = {"12"}
        await poll()
        assert (mail.folder, mail.provider_uid) == ("INBOX", "12")
        upsert.assert_awaited_once()
