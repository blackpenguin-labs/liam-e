"""Named folder moves through chat, provider confirmation, the index and Undo."""

import imaplib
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
    """One indexed email. Each mailbox assigns independent UIDs and UIDVALIDITY.

    Failure injection: `fail` refuses a command before it is applied, `lose_reply` applies the write
    and then drops the connection (the reply is lost), and `hooks` run other clients' writes just
    before a command, e.g. expunging the source during the move.
    """

    target = 'Projekte/M&APw-nchen'
    message_id = "<synthetic@example.org>"

    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.boxes = {"INBOX": {"12"}, self.target: set(), "Done": set()}
        self.mail = {"12": self.message_id}
        self.validity = {"INBOX": "7", self.target: "8", "Done": "9"}
        self.deleted = set()
        self.writes = []
        self.searched = []
        self.copy = None
        self.uidvalidity = None
        self.omit_copyuid = False
        self.fail = {}
        self.lose_reply = {}
        self.hooks = {}

    @staticmethod
    def _quoted(value):
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'

    def _fail(self, command):
        if self.fail.get(command, 0) > 0:
            self.fail[command] -= 1
            return True
        return False

    def _lose(self, command):
        if self.lose_reply.get(command, 0) > 0:
            self.lose_reply[command] -= 1
            return True
        return False

    def _run_hooks(self, command):
        for hook in self.hooks.pop(command, []):
            hook()

    def external_expunge(self, uid, box="INBOX"):
        """Another client expunges a mail from a mailbox."""
        self.boxes[box].discard(uid)
        self.deleted.discard(uid)
        self.mail.pop(uid, None)

    def login(self, *args):
        return "OK", []

    def logout(self):
        pass

    def list(self, *args):
        return "OK", [b'(\\Noselect) "/" "Projekte"', *(f'() "/" "{name}"'.encode() for name in self.boxes)]

    def select(self, name, readonly=False):
        self._run_hooks("select")
        if self._fail("select"):
            return "NO", [b"injected failure"]
        self.current = name.strip('"')
        self.copy = None
        # Like imaplib, SELECT arms the untagged UIDVALIDITY response and response() hands it out once.
        self.uidvalidity = self.validity[self.current].encode()
        return "OK", []

    def response(self, code):
        if code == "UIDVALIDITY":
            value, self.uidvalidity = self.uidvalidity, None
            return code, [value] if value is not None else [None]
        assert code == "COPYUID"
        copy, self.copy = self.copy, None
        if b"UIDPLUS" in self.capabilities and not self.omit_copyuid:
            return code, [copy]
        return code, [None]

    def uid(self, command, *args):
        box = self.boxes[self.current]
        if command == "SEARCH":
            self.searched.append(self.current)
            self._run_hooks("SEARCH")
            if self._fail("SEARCH"):
                return "NO", [b"injected failure"]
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
        self._run_hooks(command)
        if self._fail(command):
            return "NO", [b"injected failure"]
        uid = args[0]
        if command in ("STORE", "EXPUNGE") and uid not in box:
            # A real server answers OK for a UID that no longer exists and proves nothing.
            return "OK", []
        if command in ("MOVE", "COPY") and uid not in box:
            return "NO", [b"no such message"]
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
        if self._lose(command):
            raise imaplib.IMAP4.abort("reply lost after the write was applied")
        return "OK", []

    def expunge(self):
        self.writes.append("EXPUNGE")
        self._run_hooks("expunge")
        if self._fail("expunge"):
            return "NO", [b"injected failure"]
        self.boxes[self.current].difference_update(self.deleted)
        self.deleted.clear()
        if self._lose("expunge"):
            raise imaplib.IMAP4.abort("reply lost after the write was applied")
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
    # An unrelated mail in the target carries the same Message-ID: a match alone never counts as an
    # earlier copy, so the move refuses instead of guessing one.
    server.boxes["Done"].add("33")
    server.mail["33"] = Imap.message_id
    result = await confirm(await propose(ctx, "Done"))
    assert not result.done and not server.writes and result.failed[0].code == "action_unsupported"
    assert "12" in server.boxes["INBOX"] and server.boxes["Done"] == {"33"} and mail.folder == "INBOX"
    server.boxes["Done"].clear()
    del server.mail["33"]
    # Two copies in the target are ambiguous as well.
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


def pending_move_record(fake_store, mail, *, moved_to, moved_uid=None, copy_uid=None, uidvalidity=None,
                        source_uid="12", source_folder="INBOX"):
    """A pending move record as the action layer writes it before the provider write."""
    from db.models.mail_action import MailAction

    previous = {"folder": source_folder, "moved_to": moved_to}
    if moved_uid is not None:
        previous["moved_uid"] = moved_uid
    if copy_uid is not None:
        previous["moved_copy_uid"] = copy_uid
    if uidvalidity is not None:
        previous["moved_uidvalidity"] = uidvalidity
    row = MailAction(message_id=mail.id, account_id=mail.account_id, kind="move", previous_json=json.dumps(previous),
                     inbox_source_uid=source_uid if source_folder == "INBOX" else None,
                     imap_source_uidvalidity="7" if source_folder == "INBOX" else None,
                     pending_move=True, move_source_uid=source_uid)
    fake_store.actions[row.id] = row
    return row


async def test_imap_move_reuses_recorded_copy_of_a_failed_attempt(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # A crashed earlier attempt left its copy in the target and recorded it as pending evidence.
    server.boxes[server.target].add("40")
    server.mail["40"] = Imap.message_id
    record = pending_move_record(fake_store, mail, moved_to="PROVIDER:" + server.target, moved_uid="8:40",
                                 copy_uid="40", uidvalidity="8")
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1
    assert "COPY" not in server.writes  # the retry does not add a second copy
    assert server.boxes[server.target] == {"40"} and not server.boxes["INBOX"]
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid == "8:40"
    assert not record.pending_move  # the index commit settled the pending move


async def test_imap_move_refuses_target_copy_without_recorded_evidence(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # A copy in the target without recorded evidence of this attempt: never reused, never deleted.
    server.boxes[server.target].add("40")
    server.mail["40"] = Imap.message_id
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_unsupported"
    assert not server.writes and server.boxes[server.target] == {"40"} and "12" in server.boxes["INBOX"]
    assert mail.folder == "INBOX" and mail.provider_uid == "12"


async def test_imap_move_indexes_recorded_copy_when_source_is_gone(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # The provider move finished, but its index commit failed: source expunged, copy in the target.
    server.boxes[server.target].add("41")
    server.mail["41"] = Imap.message_id
    server.boxes["INBOX"].clear()
    del server.mail["12"]
    pending_move_record(fake_store, mail, moved_to="PROVIDER:" + server.target, moved_uid="8:41",
                        copy_uid="41", uidvalidity="8")
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1
    assert not server.writes  # no provider write at all
    assert server.boxes[server.target] == {"41"}
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid == "8:41"


async def test_imap_move_lost_reply_after_copy_is_uncertain_and_not_retried(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    server.lose_reply["COPY"] = 1  # the COPY is applied, then the reply is lost
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    # The state is not proven: no rollback, no further write at the provider.
    assert server.writes == ["COPY"]
    assert len(server.boxes[server.target]) == 1 and "12" in server.boxes["INBOX"] and "12" not in server.deleted
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move and record.kind == "move"
    # Not retried automatically: a retry refuses the unproven target copy instead of duplicating it.
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_unsupported"
    assert server.writes == ["COPY"] and len(server.boxes[server.target]) == 1


async def test_imap_move_lost_reply_after_store_is_reconciled_by_sync(store, fake_store, monkeypatch):
    from api.mail import sync, sync_types

    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    server.lose_reply["STORE"] = 1  # COPY lands, STORE \\Deleted is applied, then the reply is lost
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    assert server.writes == ["COPY", "STORE"]  # no rollback expunge after the lost reply
    copy_uid = next(iter(server.boxes[server.target]))
    assert "12" in server.boxes["INBOX"] and "12" in server.deleted
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move
    assert json.loads(record.previous_json)["moved_uid"] == f"8:{copy_uid}"
    # The next sync consumes the removal (the flagged source) before the evidence is settled and
    # reconciles the pending move instead of hiding the mail as IMAP_DELETED.
    changes = sync_types.SyncChanges(cursor="7:12", moved_out=["12"], imap_hidden={"12": mail.id})
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_imap, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid == f"8:{copy_uid}"
    assert mail.folder != "IMAP_DELETED"
    assert not record.pending_move


async def test_imap_move_other_client_expunges_source_keeps_the_copy(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # Another client expunges the source right before our UID EXPUNGE, which then fails.
    server.hooks["EXPUNGE"] = [lambda: server.external_expunge("12")]
    server.fail["EXPUNGE"] = 1
    result = await confirm(await propose(ctx, "Projekte/München"))
    # The rollback could not restore the pre-move state (the source is gone): the result is uncertain.
    assert not result.done and result.failed[0].code == "action_uncertain"
    # The rollback proved the source is gone and kept the only copy instead of deleting it.
    assert not server.boxes["INBOX"] and len(server.boxes[server.target]) == 1
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move
    copy_uid = next(iter(server.boxes[server.target]))
    # The source is gone, so the copy is the mail's only home and may be indexed: evidence recorded.
    assert json.loads(record.previous_json)["moved_uid"] == f"8:{copy_uid}"
    # A retry reuses the recorded copy: the source is gone, so the target copy is indexed without a write.
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1
    assert server.writes.count("COPY") == 1 and len(server.boxes[server.target]) == 1
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid == f"8:{copy_uid}"
    assert not record.pending_move


async def test_imap_move_rollback_expunge_fails_and_retry_leaves_one_copy(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    server.fail["EXPUNGE"] = 2  # the source expunge and the rollback's own copy expunge both fail
    result = await confirm(await propose(ctx, "Projekte/München"))
    # The rollback is incomplete: the state is not proven, so the result is uncertain, not a failure.
    assert not result.done and result.failed[0].code == "action_uncertain"
    # The rollback cleared \\Deleted on the source (and read it back) but could not remove the copy.
    assert "12" in server.boxes["INBOX"] and "12" not in server.deleted
    assert len(server.boxes[server.target]) == 1 and next(iter(server.boxes[server.target])) in server.deleted
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move
    previous = json.loads(record.previous_json)
    assert previous["moved_copy_uid"] == next(iter(server.boxes[server.target]))
    # The source still exists, so the \\Deleted copy is never publishable: no moved_uid is recorded.
    assert "moved_uid" not in previous
    # The retry does not reuse the \\Deleted copy: it removes the proven copy and copies again.
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1
    assert len(server.boxes[server.target]) == 1 and not server.boxes["INBOX"]
    assert server.writes.count("COPY") == 2
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid.startswith("8:")
    assert not record.pending_move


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
    # The next sync sees the INBOX UID disappear and reconciles the row with the provider state,
    # consuming the removal before the evidence is settled.
    changes = sync_types.SyncChanges(cursor="7:12", moved_out=["12"])
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_imap, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert mail.folder == "PROVIDER:" + server.target and mail.provider_uid == f"8:{copy_uid}"
    # The reconcile settled the pending record, so a later departure is never reconciled again.
    assert not next(action for action in fake_store.actions.values() if action.kind == "move").pending_move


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
    assert not next(action for action in fake_store.actions.values() if action.kind == "move").pending_move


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


async def test_graph_pending_move_from_named_folder_recovers_without_inbox_removal(fake_store, monkeypatch):
    from api.mail import sync, sync_types

    account, mail, _ = await setup_mail(fake_store, "microsoft")
    mail.folder = "PROVIDER:child"
    mail.provider_uid = "moved"
    # A move from a named folder whose provider write landed but whose index commit did not settle.
    # Graph polls only the Inbox delta feed, so a removal of the source UID can never arrive: the
    # test must not inject one, and the recovery must not depend on it.
    record = pending_move_record(fake_store, mail, moved_to="PROVIDER:parent", moved_uid="moved2",
                                 source_uid="moved", source_folder="PROVIDER:child")
    changes = sync_types.SyncChanges(cursor="delta-link")
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_graph, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert (mail.folder, mail.provider_uid) == ("PROVIDER:parent", "moved2")
    assert not record.pending_move


async def test_graph_finished_move_is_not_applied_again_after_the_mail_left_again(fake_store, monkeypatch):
    from api.mail import sync, sync_types

    account, mail, _ = await setup_mail(fake_store, "microsoft")
    # A finished, settled move record; the mail returned to the Inbox under its original id …
    record = pending_move_record(fake_store, mail, moved_to="PROVIDER:child", moved_uid="moved")
    record.pending_move = False
    # … and left it again: the removal must not replay the historical destination.
    changes = sync_types.SyncChanges(cursor="delta-link", moved_out=["12"])
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_graph, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    session.get.return_value = mail
    session.scalar.return_value = None
    upsert = AsyncMock(return_value=mail)
    monkeypatch.setattr(sync.message_access, "upsert_message", upsert)
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert (mail.folder, mail.provider_uid) == ("ARCHIVE", "12")
    assert not record.pending_move
    upsert.assert_not_awaited()


async def test_sync_inbox_removal_before_evidence_keeps_pending_until_evidence_arrives(store, fake_store, monkeypatch):
    from api.mail import sync, sync_types

    account, mail, _ = await setup_mail(fake_store, "imap")
    # The action recorded the pending move before its provider write; the destination evidence
    # (the COPYUID of the copy) is not recorded yet.
    record = pending_move_record(fake_store, mail, moved_to="PROVIDER:" + Imap.target)

    async def fake_hidden(session, account_id, validity, hidden, retired):
        for uid, local_id in hidden.items():
            row = fake_store.messages.get(local_id)
            if row is not None:
                row.folder, row.provider_uid, row.imap_uidvalidity = "IMAP_DELETED", f"{validity}:{uid}", validity

    monkeypatch.setattr(sync.message_access, "apply_imap_hidden", fake_hidden)
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_imap, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    # First sync: the Inbox removal arrives before the destination evidence.
    changes = sync_types.SyncChanges(cursor="7:12", moved_out=["12"], imap_hidden={"12": mail.id})
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    # The removal was consumed (the row is hidden), but the pending record must not be settled:
    # the later evidence would otherwise be discarded.
    assert mail.folder == "IMAP_DELETED" and mail.provider_uid == "7:12"
    assert record.pending_move
    # The evidence arrives afterwards (the action layer records the COPYUID after the provider write).
    await fake_store.action_record_move_evidence(record.id, moved_to="PROVIDER:" + Imap.target,
                                                 moved_uid="8:31", moved_copy_uid="31", moved_uidvalidity="8")
    # Second sync: no removal this time — recovery must not depend on it.
    changes = sync_types.SyncChanges(cursor="7:12")
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert (mail.folder, mail.provider_uid) == ("PROVIDER:" + Imap.target, "8:31")
    assert not record.pending_move


async def test_imap_move_failed_target_read_after_copy_is_uncertain(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, ())
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # The COPY is applied, then the target read fails: without UIDPLUS the copy cannot be identified.
    server.hooks["COPY"] = [lambda: server.fail.__setitem__("select", 1)]
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    assert server.writes == ["COPY"]
    assert len(server.boxes[server.target]) == 1 and "12" in server.boxes["INBOX"] and "12" not in server.deleted
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move and "moved_uid" not in json.loads(record.previous_json)
    # Not retried automatically: a retry refuses the unproven target copy instead of duplicating it.
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_unsupported"
    assert server.writes == ["COPY"] and len(server.boxes[server.target]) == 1


async def test_uidplus_server_omitting_copyuid_leaves_the_move_uncertain(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    server.omit_copyuid = True  # a UIDPLUS server that omits the COPYUID response code
    server.hooks["COPY"] = [lambda: setattr(server, "searched_at_copy", len(server.searched))]
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    assert server.writes == ["COPY"]
    assert len(server.boxes[server.target]) == 1 and "12" in server.boxes["INBOX"]
    # The Message-ID search is only for servers without UIDPLUS: the target was not searched after the COPY.
    assert server.searched[server.searched_at_copy:] == []
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move and "moved_uid" not in json.loads(record.previous_json)


async def test_imap_move_lost_reply_after_native_move_is_uncertain(store, fake_store, monkeypatch):
    from api.mail import sync, sync_types

    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"MOVE", b"UIDPLUS"))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    server.lose_reply["MOVE"] = 1  # the native MOVE is applied, then the reply is dropped
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    assert server.writes == ["MOVE"]
    assert not server.boxes["INBOX"] and len(server.boxes[server.target]) == 1
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move and "moved_uid" not in json.loads(record.previous_json)
    # The next sync sees the Inbox removal but has no destination evidence: the record stays pending.
    changes = sync_types.SyncChanges(cursor="7:12", moved_out=["12"])
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_imap, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert record.pending_move
    assert mail.folder != "PROVIDER:" + server.target


async def test_graph_move_lost_reply_is_uncertain_and_not_retried(store, fake_store, monkeypatch):
    from api.mail import sync, sync_types

    account, mail, ctx = await setup_mail(fake_store, "microsoft")
    target = {"id": "child", "displayName": "April"}
    applied = []

    def handle(request):
        path = request.url.path.split("/me/")[1]
        if request.method == "POST" and path == "messages/12/move":
            applied.append("moved")  # the move is applied at the provider ...
            raise httpx.ConnectError("reply lost after the write was applied")  # ... then the reply is dropped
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
    result = await confirm(await propose(ctx, "Invoices/April"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    assert applied == ["moved"]
    record = next(iter(fake_store.actions.values()))
    previous = json.loads(record.previous_json)
    assert record.pending_move and previous.get("moved_to") == "PROVIDER:child" and "moved_uid" not in previous
    # The next sync sees the Inbox removal but no destination evidence: the record stays pending.
    changes = sync_types.SyncChanges(cursor="delta-link", moved_out=["12"])
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_graph, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert record.pending_move
    assert (mail.folder, mail.provider_uid) == ("ARCHIVE", "12")


async def test_deleted_target_copy_is_not_indexed_while_the_source_exists(store, fake_store, monkeypatch):
    from api.mail import sync, sync_types

    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    server.fail["EXPUNGE"] = 2  # the source expunge and the rollback's own copy expunge both fail
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    # The rollback ran: the copy is flagged \Deleted (its expunge failed) and the source still exists.
    assert "12" in server.boxes["INBOX"] and "12" not in server.deleted
    copy_uid = next(iter(server.boxes[server.target]))
    assert copy_uid in server.deleted
    record = next(iter(fake_store.actions.values()))
    previous = json.loads(record.previous_json)
    assert previous.get("moved_copy_uid") == copy_uid and "moved_uid" not in previous
    # A sync must not publish the \Deleted copy to the index while the source still exists.
    changes = sync_types.SyncChanges(cursor="7:12")
    monkeypatch.setattr(sync.message_access, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync.sync_imap, "confirm_inbox", AsyncMock(return_value=set()))
    session = AsyncMock()
    moves = await sync._check_native_returns(account, changes)
    new, _ = await sync._apply_changes(account, changes, session, False, moves)
    assert not new
    assert record.pending_move
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    # A retry removes the proven \Deleted copy and copies again: exactly one copy remains.
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert result.done == 1
    assert len(server.boxes[server.target]) == 1 and not server.boxes["INBOX"]
    assert server.writes.count("COPY") == 2
    assert mail.folder == "PROVIDER:" + server.target
    assert not record.pending_move


async def test_legacy_archive_row_restores_with_a_different_archive_generation(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    # A legacy Archive row carries the Inbox UIDVALIDITY; the Archive mailbox has another generation.
    server.boxes["INBOX"] = set()
    server.boxes["Archive"] = {"12"}
    server.validity["Archive"] = "10"
    mail.folder = "ARCHIVE"
    mail.provider_uid = "12"
    mail.imap_uidvalidity = "7"
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    result = await confirm(await propose(ctx, "INBOX"))
    assert result.done == 1
    assert mail.folder == "INBOX" and mail.provider_uid in server.boxes["INBOX"] and mail.imap_uidvalidity == "7"
    assert not server.boxes["Archive"] and len(server.boxes["INBOX"]) == 1
    assert server.writes == ["COPY", "STORE", "UID EXPUNGE"]


async def test_special_folder_retry_accepts_the_proven_copy(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    server.boxes["Archive"] = set()
    server.validity["Archive"] = "10"
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # COPY lands with its COPYUID, STORE \Deleted is applied, then the reply is lost.
    server.lose_reply["STORE"] = 1
    result = await confirm(await propose(ctx, "Archive"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    record = next(iter(fake_store.actions.values()))
    previous = json.loads(record.previous_json)
    # The evidence names the special key ARCHIVE while the backend moves to PROVIDER:Archive.
    assert previous["moved_to"] == "ARCHIVE"
    copy_uid = next(iter(server.boxes["Archive"]))
    assert previous["moved_copy_uid"] == copy_uid and previous["moved_uid"] == f"10:{copy_uid}"
    assert record.pending_move and "12" in server.boxes["INBOX"] and "12" in server.deleted
    # A retry compares like with like (ARCHIVE and PROVIDER:Archive are the same destination)
    # and reuses the proven copy instead of copying again.
    result = await confirm(await propose(ctx, "Archive"))
    assert result.done == 1
    assert server.writes.count("COPY") == 1
    assert len(server.boxes["Archive"]) == 1 and not server.boxes["INBOX"]
    assert (mail.folder, mail.provider_uid) == ("ARCHIVE", f"10:{copy_uid}")
    assert not record.pending_move


def test_fake_hands_uidvalidity_out_once_per_select(monkeypatch):
    # Like imaplib, SELECT arms the untagged UIDVALIDITY response and response() clears it on read,
    # so a second read after the same SELECT finds nothing.
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    server.select('"INBOX"')
    assert server.response("UIDVALIDITY") == ("UIDVALIDITY", [b"7"])
    assert server.response("UIDVALIDITY") == ("UIDVALIDITY", [None])
    server.select('"Done"')
    assert server.response("UIDVALIDITY") == ("UIDVALIDITY", [b"9"])
    assert server.response("UIDVALIDITY") == ("UIDVALIDITY", [None])


async def test_imap_move_failed_target_select_after_native_move_is_uncertain(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"MOVE",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # The native MOVE is applied, then the target SELECT fails.
    server.hooks["MOVE"] = [lambda: server.fail.__setitem__("select", 1)]
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    assert server.writes == ["MOVE"]
    assert not server.boxes["INBOX"] and len(server.boxes[server.target]) == 1
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move and "moved_uid" not in json.loads(record.previous_json)


async def test_imap_move_failed_target_search_after_native_move_is_uncertain(store, fake_store, monkeypatch):
    account, mail, ctx = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"MOVE",))
    await execute_tool("list_provider_folders", {"account_id": account.id}, ctx)
    # The native MOVE is applied, then the target SEARCH fails.
    server.hooks["MOVE"] = [lambda: server.fail.__setitem__("SEARCH", 1)]
    result = await confirm(await propose(ctx, "Projekte/München"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    assert server.writes == ["MOVE"]
    assert not server.boxes["INBOX"] and len(server.boxes[server.target]) == 1
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move and "moved_uid" not in json.loads(record.previous_json)


@pytest.mark.parametrize("reply", [
    httpx.Response(408, json={"error": {"code": "requestTimeout"}}),
    httpx.Response(201, content=b"<html>gateway</html>"),
    httpx.Response(201, json={"parentFolderId": "child"}),
], ids=["http_408", "unreadable_json", "success_without_id"])
async def test_graph_move_unreadable_or_incomplete_success_is_uncertain(store, fake_store, monkeypatch, reply):
    account, mail, ctx = await setup_mail(fake_store, "microsoft")
    target = {"id": "child", "displayName": "April"}
    calls = []

    def handle(request):
        path = request.url.path.split("/me/")[1]
        calls.append((request.method, path))
        if request.method == "POST" and path == "messages/12/move":
            return reply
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
    result = await confirm(await propose(ctx, "Invoices/April"))
    assert not result.done and result.failed[0].code == "action_uncertain"
    assert ("POST", "messages/12/move") in calls
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    record = next(iter(fake_store.actions.values()))
    assert record.pending_move and "moved_uid" not in json.loads(record.previous_json)


async def test_direct_trash_reports_uncertain_when_the_provider_reply_is_lost(store, fake_store, monkeypatch):
    account, mail, _ = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    server.boxes["Trash"] = set()
    server.validity["Trash"] = "11"
    server.lose_reply["COPY"] = 1  # the trash COPY is applied, then the reply is lost
    with pytest.raises(actions.ActionUncertainError):
        await actions.apply_action(mail.id, "trash")
    assert server.writes == ["COPY"]
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    assert not fake_store.actions


async def test_direct_archive_reports_uncertain_and_restores_the_index(store, fake_store, monkeypatch):
    account, mail, _ = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    server.boxes["Archive"] = set()
    server.validity["Archive"] = "10"
    server.lose_reply["COPY"] = 1  # the archive COPY is applied, then the reply is lost
    with pytest.raises(actions.ActionUncertainError):
        await actions.apply_action(mail.id, "archive")
    assert server.writes == ["COPY"]
    # The optimistic index write was rolled back: the provider state is not proven.
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
    assert not fake_store.actions


@pytest.fixture
async def imap_trash_setup(fake_store, monkeypatch):
    account, mail, _ = await setup_mail(fake_store, "imap")
    server = mock_imap(monkeypatch, (b"UIDPLUS",))
    server.boxes["Trash"] = set()
    server.validity["Trash"] = "11"
    server.lose_reply["COPY"] = 1
    return account, mail, server


def test_trash_route_reports_provider_uncertain_when_the_reply_is_lost(client, imap_trash_setup):
    _, mail, server = imap_trash_setup
    response = client.post("/api/v1/mail/messages/m/actions", json={"kind": "trash"})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "provider_uncertain"
    assert server.writes == ["COPY"]
    assert mail.folder == "INBOX" and mail.provider_uid == "12"
