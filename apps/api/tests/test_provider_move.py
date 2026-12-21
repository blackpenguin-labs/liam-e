"""Named folder moves through chat, provider confirmation, the index and Undo."""

import json
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from db.models.mail_message import MailMessage

from api.mail import action_backends, action_capabilities, actions, agent, agent_tools, proposals, providers, service, transport
from api.mail.agent_tools import TurnContext, execute_tool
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
    capabilities = action_capabilities.for_account(account)
    assert capabilities.move and not capabilities.label
    assert not action_capabilities.for_account(account.model_copy(update={"is_active": False})).move
    assert not action_capabilities.for_account(account.model_copy(update={"auth_type": "mistral_connector"})).move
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


@pytest.mark.parametrize("changed", [None, "destination", "source"])
async def test_graph_move_binds_nested_path_and_new_uid_through_undo(store, fake_store, monkeypatch, changed):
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
    assert fake_store.actions[result.undo_action_ids[0]].inbox_source_uid == "12"
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(agent_tools.mail_message, "list_page", search)
    await execute_tool("search_messages", {"account_id": account.id, "provider_folder": "Invoices/April"}, ctx)
    assert search.await_args.kwargs["folder"] == mail.folder
    undo = await actions.undo_actions(result.undo_action_ids, now=datetime.now(UTC))
    assert undo.restored == result.undo_action_ids
    assert (mail.folder, mail.provider_uid) == ("INBOX", "restored")
    assert (await actions.undo_actions(result.undo_action_ids, now=datetime.now(UTC))).skipped == result.undo_action_ids


class Imap:
    """One indexed email. Each mailbox assigns independent UIDs and UIDVALIDITY."""

    target = 'Projekte/M&APw-nchen'
    message_id = "<synthetic@example.org>"

    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.boxes = {"INBOX": {"12"}, self.target: set(), "Done": set()}
        self.mail = {"12": self.message_id}
        self.validity = {"INBOX": "7", self.target: "8", "Done": "9"}
        self.deleted = set()
        self.writes = []
        self.copy = None
        self.fail = {}

    @staticmethod
    def _quoted(value):
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'

    def _fail(self, command):
        if self.fail.get(command, 0) > 0:
            self.fail[command] -= 1
            return True
        return False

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
            if args[-1] == "DELETED":
                found = sorted(self.deleted, key=int)
            elif "HEADER" in args:
                wanted = args[-1]
                uids = set(box)
                if "UID" in args:
                    uids &= {args[args.index("UID") + 1]}
                found = sorted((uid for uid in uids if self._quoted(self.mail.get(uid, "")) == wanted), key=int)
            else:
                found = sorted(box, key=int)
            return "OK", [" ".join(found).encode()]
        self.writes.append("UID EXPUNGE" if command == "EXPUNGE" else command)
        if self._fail(command):
            return "NO", [b"injected failure"]
        uid = args[0]
        assert uid in box
        if command in ("MOVE", "COPY"):
            target = args[1].strip('"')
            new = str(30 + len(self.writes))
            self.boxes[target].add(new)
            self.mail[new] = self.mail[uid]
            self.copy = f"{self.validity[target]} {uid} {new}".encode()
            if command == "MOVE":
                box.remove(uid)
                del self.mail[uid]
        elif command == "STORE":
            assert args[2] == "(\\Deleted)"
            if args[1] == "+FLAGS":
                self.deleted.add(uid)
            else:
                self.deleted.discard(uid)
        else:
            assert command == "EXPUNGE" and b"UIDPLUS" in self.capabilities
            box.remove(uid)
            self.deleted.discard(uid)
        return "OK", []

    def expunge(self):
        self.writes.append("EXPUNGE")
        if self._fail("expunge"):
            return "NO", [b"injected failure"]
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
    # A UIDPLUS server expunges the one UID; only a server without both extensions needs EXPUNGE.
    assert server.writes == (["MOVE"] if b"MOVE" in capabilities else
                            ["COPY", "STORE", "UID EXPUNGE" if b"UIDPLUS" in capabilities else "EXPUNGE"])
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
    # Two copies in the target are ambiguous: the move refuses instead of guessing one.
    server.boxes["Done"].update({"33", "34"})
    server.mail["33"] = server.mail["34"] = Imap.message_id
    result = await confirm(await propose(ctx, "Done"))
    assert not result.done and not server.writes
    server.boxes["Done"].clear()
    del server.mail["33"], server.mail["34"]
    server.validity["INBOX"] = "10"
    result = await confirm(await propose(ctx, "Done"))
    assert not result.done and not server.writes and mail.folder == "INBOX"


async def test_imap_move_failure_after_copy_rolls_back_and_retry_leaves_one_copy(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    server.fail["STORE"] = 1  # the \Deleted flag write fails after the COPY
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_failed"
    # Rollback: the source is unflagged again and the partial copy is removed.
    assert "12" in server.boxes["INBOX"] and "12" not in server.deleted and not server.boxes[server.target]
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    # A retry succeeds and leaves exactly one copy.
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1
    assert not server.boxes["INBOX"] and len(server.boxes[server.target]) == 1
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid.startswith("8:")


async def test_imap_move_failure_between_store_and_expunge_keeps_mail_visible(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    server.fail["EXPUNGE"] = 1  # UID EXPUNGE fails after STORE \Deleted
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_failed"
    # The rollback cleared \Deleted on the source, so the next sync cannot hide the mail as IMAP_DELETED.
    assert "12" in server.boxes["INBOX"] and "12" not in server.deleted and not server.boxes[server.target]
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1 and not server.boxes["INBOX"] and len(server.boxes[server.target]) == 1
    assert mail.folder == "PROVIDER:" + server.target


async def test_imap_move_reuses_copy_left_by_a_failed_attempt(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # A crashed earlier attempt left its copy in the target and could not roll back.
    server.boxes[server.target].add("40")
    server.mail["40"] = Imap.message_id
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1
    assert "COPY" not in server.writes  # the retry does not add a second copy
    assert server.boxes[server.target] == {"40"} and not server.boxes["INBOX"]
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid == "8:40"


async def test_imap_move_indexes_target_copy_when_source_is_gone(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # The provider move finished, but its index commit failed: source expunged, copy in the target.
    server.boxes[server.target].add("41")
    server.mail["41"] = Imap.message_id
    server.boxes["INBOX"].clear()
    del server.mail["12"]
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1
    assert not server.writes  # no provider write at all
    assert server.boxes[server.target] == {"41"}
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid == "8:41"


async def test_imap_uidplus_server_never_uses_mailbox_wide_expunge(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1
    # Negative case: a regression to a mailbox-wide EXPUNGE on a UIDPLUS server fails this test.
    assert "UID EXPUNGE" in server.writes and "EXPUNGE" not in server.writes


async def test_imap_move_reconciled_on_next_sync_after_index_commit_failure(store, fake_store, monkeypatch):
    from api.mail import sync, sync_types

    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    outcome = await propose(ctx, "Projekte/München")

    async def failing_commit(message, updates, *, action=None, undo_id=None, sync_session=None):
        raise RuntimeError("index commit failed")

    from db.accessors import mail_message as message_access
    monkeypatch.setattr(message_access, "commit_trash_move", failing_commit)
    result = await confirm(outcome)
    assert not result.done and result.failed[0].code == "action_failed"
    # The provider move stands, the index row does not; the action evidence was recorded anyway.
    assert not server.boxes["INBOX"] and len(server.boxes[server.target]) == 1
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    assert any(action.kind == "move" and action.inbox_source_uid == "12" for action in fake_store.actions.values())
    copy_uid = next(iter(server.boxes[server.target]))
    # The next sync sees the INBOX UID disappear and reconciles the row with the provider state.
    changes = sync_types.SyncChanges(cursor="7:12", moved_out=["12"])
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_imap, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid == f"8:{copy_uid}"


async def test_graph_move_reconciled_on_next_sync_after_index_commit_failure(store, fake_store, monkeypatch):
    from api.mail import sync, sync_types

    account, mail, ctx = await setup_mail(fake_store, "microsoft")
    calls = []
    target = {"id": "child", "displayName": "April"}

    def handle(request):
        path = request.url.path.split("/me/")[1]
        calls.append((request.method, path))
        if request.method == "POST" and path == "messages/12/move":
            return httpx.Response(201, json={"id": "moved", "parentFolderId": "child"})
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
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    outcome = await propose(ctx, "Invoices/April")

    async def failing_commit(message, updates, *, action=None, undo_id=None, sync_session=None):
        raise RuntimeError("index commit failed")

    from db.accessors import mail_message as message_access
    monkeypatch.setattr(message_access, "commit_trash_move", failing_commit)
    result = await confirm(outcome)
    assert not result.done and result.failed[0].code == "action_failed"
    # The provider move stands, the index row does not; the action evidence was recorded anyway.
    assert ("POST", "messages/12/move") in calls
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    assert any(action.kind == "move" and action.inbox_source_uid == "12" for action in fake_store.actions.values())
    # The next sync sees the old id leave the inbox and reconciles the row with the provider state.
    changes = sync_types.SyncChanges(cursor="delta-link", moved_out=["12"])
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_graph, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert mail.folder == "PROVIDER:child" and mail.provider_uid == "moved"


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
