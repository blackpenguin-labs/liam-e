"""Confirmed mail selections and searches against a scripted IMAP server."""

import asyncio
import imaplib
import logging
import socket
from unittest.mock import AsyncMock, Mock

import pytest
from db.models.mail_message import MailMessage

from api.mail import newsletters, proposals, service, transport
from api.mail.provider_folders import ProviderFolder
from test_chat_proposals import search_index, store  # noqa: F401
from test_mail_delete import FakeImapServer

pytestmark = pytest.mark.anyio


class ActionServer(FakeImapServer):
    def __init__(self, *, drop_uid=None, drop_on=None, drop_on_occurrence=1, fail_shutdown=False):
        self.drop_uid = drop_uid
        self.drop_on = drop_on
        self.drop_on_occurrence = drop_on_occurrence
        self.fail_shutdown = fail_shutdown
        self.moves = []
        self.flags = {}
        self.expunged = set()
        capabilities = "IMAP4rev1 MOVE UIDPLUS"
        super().__init__(preauth_caps=capabilities, login_caps=capabilities, caps=capabilities,
                         list_lines=[r'(\Archive) "/" "Archive"', r'(\Trash) "/" "Bin"', '() "/" "Project"'])

    def _serve_connection(self, connection):
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        super()._serve_connection(connection)

    def _respond(self, tag, name, argument):
        command = f"{name} {argument}".rstrip()
        if self.authed and self.drop_on == command:
            self.drop_on_occurrence -= 1
            if self.drop_on_occurrence == 0:
                self.drop_on = None
                return [b"* BYE connection lost"]
        if name == "UID":
            command, uid, *rest = argument.split()
            if command == "MOVE":
                self.moves.append(uid)
                if uid == self.drop_uid:
                    # The server moved it, then lost the reply.
                    self.drop_uid = None
                    return [b"* BYE connection lost"]
                return [f"{tag} OK [COPYUID 9 {uid} {int(uid) + 1000}] moved".encode()]
            if command == "SEARCH" and uid == "UID":
                target, *criteria = rest
                exists = target not in self.expunged
                if "DELETED" in criteria:
                    exists &= r"\Deleted" in self.flags.get(target, set())
                match = f" {target}" if exists else ""
                return [f"* SEARCH{match}".encode(), f"{tag} OK search".encode()]
            if command == "STORE":
                flags = self.flags.setdefault(uid, set())
                operation, flag = rest
                (flags.add if operation == "+FLAGS" else flags.discard)(flag.strip("()"))
                return [f"{tag} OK stored".encode()]
            if command == "FETCH":
                if uid in self.moves and "BODY.PEEK" in argument:
                    return [f"{tag} OK fetched".encode()]
                flags = " ".join(sorted(self.flags.get(uid, set())))
                return [f"* 1 FETCH (UID {uid} FLAGS ({flags}))".encode(), f"{tag} OK fetched".encode()]
            if command == "EXPUNGE":
                self.expunged.add(uid)
                return [b"* 1 EXPUNGE", f"{tag} OK expunged".encode()]
        return super()._respond(tag, name, argument)

    def logins(self):
        return [command.split()[1] for command in self.rests() if command.startswith("LOGIN ")]


class ShutdownFailingConnection(imaplib.IMAP4):
    def shutdown(self):
        super().shutdown()
        if self.state != "LOGOUT":
            raise RuntimeError("IMAP shutdown failed after closing the socket")


@pytest.fixture
def imap_servers(monkeypatch):
    servers = []
    credentials = AsyncMock(return_value={"imap_host": "imap.example.test"})
    host_check = AsyncMock()
    password = AsyncMock(return_value="")
    def connect(host, port):
        server = servers[min(open_imap.call_count, len(servers)) - 1]
        connection = ShutdownFailingConnection if server.fail_shutdown else imaplib.IMAP4
        return connection("127.0.0.1", server.port, timeout=2)

    open_imap = Mock(side_effect=connect)
    monkeypatch.setattr(transport, "open_imap", open_imap)
    monkeypatch.setattr(transport, "check_mail_host", host_check)
    monkeypatch.setattr(service, "load_credentials", credentials)
    monkeypatch.setattr(service, "imap_password", password)

    def start(**options):
        server = ActionServer(**options)
        servers.append(server)
        return server

    yield start, credentials, host_check, password
    for server in servers:
        server.close()


def inbox(fake_store, account, uid):
    message = MailMessage(id=f"mail-{uid:03}", account_id=account.id, folder="INBOX",
                          provider_uid=str(uid), imap_uidvalidity="7", subject="Statement",
                          rfc_message_id=f"<mail-{uid}@example.test>")
    fake_store.messages[message.id] = message
    return message


def items_for(messages):
    return [proposals.ProposalItem(id=m.id, kind="mail", title=m.subject, subtitle="", source_folder=m.folder)
            for m in messages]


async def archive_card(messages, *, search=False):
    if search:
        return await proposals.create_proposal("chat", proposals.Proposal(
            kind="archive", reason="Archive", items=[], search=proposals.ProposalSearch(
                query="statement", folder="INBOX", accounts={messages[0].account_id: "Mailbox"},
                match_count=len(messages), matcher=proposals.mail_access.SEARCH_MATCHER,
            ),
        ))
    return await proposals.create_proposal("chat", proposals.Proposal(
        kind="archive", reason="Archive", items=items_for(messages),
    ))


async def imap_account(fake_store, address="mailbox@example.test"):
    return await fake_store.create_account(provider="imap", auth_type="imap_password", email_address=address)


async def test_precheck_skips_an_original_moved_by_an_unsubscribe_card(
    store, fake_store, imap_servers, monkeypatch, caplog,  # noqa: F811
):
    start, *_ = imap_servers
    archive_server, read_server = start(), start()
    read_server.moves = archive_server.moves  # Both IMAP sessions see the same mailbox.
    account = await imap_account(fake_store)
    message = inbox(fake_store, account, 1)
    message.sender_address = "weekly@example.org"
    message.list_unsubscribe = "<https://example.org/leave>"
    message.list_unsubscribe_post = "List-Unsubscribe=One-Click"
    sender_id = f"{account.id}|{message.sender_address}"
    target = "mailto:leave@example.org"
    sender = newsletters.NewsletterSender(
        sender_id, account.id, message.sender_address, "Weekly", 1, 0, None, "mailto", target,
    )
    monkeypatch.setattr(newsletters, "sender_by_id", AsyncMock(return_value=sender))
    send = AsyncMock()
    post = AsyncMock()
    verify = Mock()
    put_verdict = AsyncMock()
    monkeypatch.setattr(newsletters.send, "send_message", send)
    monkeypatch.setattr(newsletters.netguard, "safe_https_post", post)
    monkeypatch.setattr(newsletters.dkimcheck, "check_one_click", verify)
    monkeypatch.setattr(newsletters.verdicts, "put", put_verdict)
    monkeypatch.setattr(newsletters.mail_message, "message_ids_from_sender", AsyncMock(return_value=[message.id]))
    candidate = message.model_copy()
    monkeypatch.setattr(newsletters.mail_message, "newest_unsubscribe_mails", AsyncMock(return_value=[candidate]))
    monkeypatch.setattr(newsletters, "PRECHECK_INTERVAL", 0)
    listed, moved = asyncio.Event(), asyncio.Event()

    async def get_verdict(*key):
        listed.set()
        await moved.wait()
        return None

    monkeypatch.setattr(newsletters.verdicts, "get", get_verdict)
    item = proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="", method="mailto", target=target)
    card = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="", items=[item]))
    apply_action = newsletters.actions.apply_action

    async def archive_and_wait(message_id, kind):
        action = await apply_action(message_id, kind)
        assert card.proposal_status == "running"
        assert archive_server.moves == ["1"]
        moved.set()
        await asyncio.wait_for(precheck, timeout=5)
        return action

    monkeypatch.setattr(newsletters.actions, "apply_action", archive_and_wait)

    with caplog.at_level(logging.DEBUG, logger=newsletters.logger.name):
        async with asyncio.TaskGroup() as group:
            precheck = group.create_task(newsletters.precheck_sender_originals(account.id, may_fetch=lambda: True))
            await asyncio.wait_for(listed.wait(), timeout=5)
            confirmed = await proposals.confirm(card.id, selected_ids=[sender_id])
            assert confirmed.proposal_status == "done"

    assert precheck.result() == ""
    result = proposals.proposal_view(confirmed).result
    assert result.done == len(result.undo_action_ids) == 1
    assert any(line.startswith("UID MOVE 1 ") for line in archive_server.rests())
    assert any(line.startswith("UID FETCH 1 (RFC822.SIZE BODY.PEEK") for line in read_server.rests())
    assert [record.getMessage() for record in caplog.records if record.name == newsletters.logger.name] == [
        "unsubscribe_original_fetch_skipped provider=imap error=ImapOriginalMissing",
    ]
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    verify.assert_not_called()
    put_verdict.assert_not_awaited()
    send.assert_awaited_once()  # The confirmed card is the only sender.
    post.assert_not_awaited()

    caplog.clear()
    assert await newsletters._check_original_one_click(account, candidate, candidate.sender_address) == (None, True)
    assert caplog.messages == ["unsubscribe_original_fetch_failed provider=imap error=ImapOriginalMissing"]


@pytest.mark.parametrize("search", [False, True])
async def test_confirmation_reuses_one_login_across_all_mails(
    store, fake_store, search_index, imap_servers, search,  # noqa: F811
):
    start, credentials, host_check, password = imap_servers
    server = start()
    account = await imap_account(fake_store)
    messages = [inbox(fake_store, account, uid) for uid in range(1, 102 if search else 51)]
    card = await archive_card(messages, search=search)

    confirmed = await proposals.confirm(card.id, selected_ids=[] if search else [m.id for m in messages],
                                        acknowledge="search" if search else None)

    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "done"
    assert result.progress.processed == result.done == len(set(result.undo_action_ids)) == len(messages)
    assert server.moves == [str(uid) for uid in range(1, len(messages) + 1)]
    assert server.logins() == [account.email_address]
    assert server.rests().count("LOGOUT") == 1
    credentials.assert_awaited_once()
    host_check.assert_awaited_once_with("imap.example.test")
    password.assert_awaited_once()


@pytest.mark.parametrize("fail_shutdown", [False, True])
async def test_dropped_move_is_unconfirmed_and_the_next_mail_reconnects(
    store, fake_store, imap_servers, fail_shutdown,  # noqa: F811
):
    start, credentials, host_check, password = imap_servers
    server = start(drop_uid="2", fail_shutdown=fail_shutdown)
    account = await imap_account(fake_store)
    messages = [inbox(fake_store, account, uid) for uid in range(1, 5)]
    card = await archive_card(messages)

    confirmed = await proposals.confirm(card.id, selected_ids=[m.id for m in messages])

    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "partial"
    assert result.progress.processed == 4 and result.done == len(set(result.undo_action_ids)) == 3
    assert [(p.id, p.code, p.outcome) for p in result.failed] == [
        (messages[1].id, "interrupted", "unconfirmed"),
    ]
    assert fake_store.messages[messages[1].id].folder == "INBOX"
    # This server accepts the next login only after the dropped connection is closed.
    commands = server.rests()
    relevant = [line.split()[0:3] if line.startswith("UID MOVE") else ["LOGIN"]
                for line in commands if line.startswith(("LOGIN ", "UID MOVE "))]
    assert relevant == [["LOGIN"], ["UID", "MOVE", "1"], ["UID", "MOVE", "2"],
                        ["LOGIN"], ["UID", "MOVE", "3"], ["UID", "MOVE", "4"]]
    assert server.logins() == [account.email_address] * 2
    assert commands.count("LOGOUT") == 1
    assert credentials.await_count == host_check.await_count == password.await_count == 2
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(card.id, selected_ids=[m.id for m in messages])
    assert server.moves == ["1", "2", "3", "4"]


@pytest.mark.parametrize("search", [False, True])
async def test_preflight_drop_on_a_reused_connection_retries_the_current_mail(
    store, fake_store, search_index, imap_servers, search,  # noqa: F811
):
    start, credentials, host_check, password = imap_servers
    server = start(drop_on='LIST "" "*"', drop_on_occurrence=2)
    account = await imap_account(fake_store)
    messages = [inbox(fake_store, account, uid) for uid in range(1, 4)]
    card = await archive_card(messages, search=search)

    confirmed = await proposals.confirm(card.id, selected_ids=[] if search else [m.id for m in messages],
                                        acknowledge="search" if search else None)

    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "done"
    assert result.progress.processed == result.done == len(set(result.undo_action_ids)) == 3
    assert server.moves == ["1", "2", "3"]
    assert [line.split()[0] for line in server.rests() if line.startswith(("LOGIN ", "UID MOVE "))] == [
        "LOGIN", "UID", "LOGIN", "UID", "UID",
    ]
    assert server.logins() == [account.email_address] * 2 and server.rests().count("LOGOUT") == 1
    assert credentials.await_count == host_check.await_count == password.await_count == 2


async def test_only_one_preflight_reconnect_per_mail_across_folder_checks(
    store, fake_store, imap_servers,  # noqa: F811
):
    start, credentials, host_check, password = imap_servers
    first = start(drop_on='LIST "" "*"')
    second = start(drop_on='SELECT "INBOX"')
    third = start()
    account = await imap_account(fake_store)
    messages = [inbox(fake_store, account, uid) for uid in range(1, 3)]
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="move", reason="Mail action", items=items_for(messages),
        provider_folders={account.id: ProviderFolder(id="Project", name="Project")},
    ))

    confirmed = await proposals.confirm(card.id, selected_ids=[m.id for m in messages])

    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "partial" and result.done == len(result.undo_action_ids) == 1
    assert [(p.id, p.code, p.outcome) for p in result.failed] == [(messages[0].id, "action_failed", None)]
    assert not first.moves and not second.moves and third.moves == ["2"]
    assert all(server.logins() == [account.email_address] for server in (first, second, third))
    assert third.rests().count("LOGOUT") == 1
    assert credentials.await_count == host_check.await_count == password.await_count == 3


async def test_interleaved_accounts_at_the_same_host_have_separate_connections(
    store, fake_store, imap_servers,  # noqa: F811
):
    start, credentials, host_check, password = imap_servers
    first, second = start(), start()
    one = await imap_account(fake_store)
    two = await imap_account(fake_store, "other@example.test")
    messages = [inbox(fake_store, one if uid % 2 else two, uid) for uid in range(1, 5)]
    card = await archive_card(messages)

    confirmed = await proposals.confirm(card.id, selected_ids=[m.id for m in messages])

    assert confirmed.proposal_status == "done"
    assert first.moves == ["1", "3"] and second.moves == ["2", "4"]
    assert first.logins() == [one.email_address] and second.logins() == [two.email_address]
    assert first.rests().count("LOGOUT") == second.rests().count("LOGOUT") == 1
    assert credentials.await_count == host_check.await_count == password.await_count == 2


async def test_reconnect_checks_the_host_and_leaves_later_mails_eligible(store, fake_store, imap_servers):  # noqa: F811
    start, credentials, host_check, password = imap_servers
    dropped, replacement = start(drop_uid="1"), start()
    host_check.side_effect = [None, transport.MailHostNotAllowedError(), None]
    account = await imap_account(fake_store)
    messages = [inbox(fake_store, account, uid) for uid in range(1, 4)]
    card = await archive_card(messages)

    confirmed = await proposals.confirm(card.id, selected_ids=[m.id for m in messages])

    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "partial" and result.done == 1
    assert [(p.id, p.code, p.outcome) for p in result.failed] == [
        (messages[0].id, "interrupted", "unconfirmed"),
        (messages[1].id, "action_failed", None),
    ]
    assert dropped.moves == ["1"] and replacement.moves == ["3"]
    assert transport.open_imap.call_count == password.await_count == 2
    assert credentials.await_count == host_check.await_count == 3


async def test_each_mail_is_checked_against_the_current_uidvalidity(store, fake_store, imap_servers):  # noqa: F811
    start, *_ = imap_servers
    server = start()
    server.recheck_generation = 8
    account = await imap_account(fake_store)
    messages = [inbox(fake_store, account, uid) for uid in range(1, 3)]
    card = await archive_card(messages)

    confirmed = await proposals.confirm(card.id, selected_ids=[m.id for m in messages])

    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "partial" and result.done == 1
    assert [(p.id, p.code, p.outcome) for p in result.failed] == [(messages[1].id, "action_failed", None)]
    assert server.moves == ["1"] and server.logins() == [account.email_address]
    assert server.rests().count('SELECT "INBOX"') == 2


@pytest.mark.parametrize("kind,drop_on", [
    ("move", None), ("mark_read", None), ("flag", None), ("empty_trash", None),
    ("flag", "UID FETCH 1 (FLAGS)"), ("empty_trash", "CAPABILITY"),
])
async def test_confirmation_reuses_the_session_for_preflight_and_writes(
    store, fake_store, imap_servers, kind, drop_on,  # noqa: F811
):
    start, *_ = imap_servers
    server = start(drop_on=drop_on)
    account = await imap_account(fake_store)
    messages = [inbox(fake_store, account, uid) for uid in range(1, 3)]
    if kind == "empty_trash":
        for message in messages:
            message.folder = "TRASH"
            message.provider_uid = f"7:{message.provider_uid}"
    folders = {account.id: ProviderFolder(id="Project", name="Project")} if kind == "move" else {}
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=kind, reason="Mail action", items=items_for(messages), provider_folders=folders,
    ))

    confirmed = await proposals.confirm(card.id, selected_ids=[m.id for m in messages],
                                        acknowledge=kind if kind == "empty_trash" else None)

    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "done" and result.done == 2
    assert len(result.undo_action_ids) == (0 if kind == "empty_trash" else 2)
    assert server.logins() == [account.email_address] * (2 if drop_on else 1)
    assert server.rests().count("LOGOUT") == 1
    if kind == "move":
        assert server.moves == ["1", "2"]
    elif kind == "empty_trash":
        assert server.expunged == {"1", "2"} and all(m.id not in fake_store.messages for m in messages)
    else:
        flag = r"\Flagged" if kind == "flag" else r"\Seen"
        assert server.flags == {"1": {flag}, "2": {flag}}


async def test_drop_during_flag_readback_does_not_repeat_the_write(store, fake_store, imap_servers):  # noqa: F811
    start, *_ = imap_servers
    server = start(drop_on="UID FETCH 1 (FLAGS)", drop_on_occurrence=2)
    account = await imap_account(fake_store)
    messages = [inbox(fake_store, account, uid) for uid in range(1, 3)]
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="flag", reason="Mail action", items=items_for(messages),
    ))

    confirmed = await proposals.confirm(card.id, selected_ids=[m.id for m in messages])

    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "partial" and result.done == len(result.undo_action_ids) == 1
    assert [(p.id, p.code, p.outcome) for p in result.failed] == [
        (messages[0].id, "interrupted", "unconfirmed"),
    ]
    assert not fake_store.messages[messages[0].id].is_flagged
    assert server.flags == {"1": {r"\Flagged"}, "2": {r"\Flagged"}}
    assert server.destructive() == [r"UID STORE 1 +FLAGS (\Flagged)", r"UID STORE 2 +FLAGS (\Flagged)"]
    assert server.logins() == [account.email_address] * 2 and server.rests().count("LOGOUT") == 1


async def test_stopping_a_standing_confirmation_closes_the_session_after_the_in_flight_mail(
    store, fake_store, imap_servers, monkeypatch,  # noqa: F811
):
    start, *_ = imap_servers
    server = start()
    account = await imap_account(fake_store)
    messages = [inbox(fake_store, account, uid) for uid in range(1, 3)]
    card = await archive_card(messages)
    moving, finish = asyncio.Event(), asyncio.Event()
    apply_action = proposals.actions.apply_action

    async def delayed_receipt(id, kind):
        action = await apply_action(id, kind)
        moving.set()
        await finish.wait()
        return action

    monkeypatch.setattr(proposals.actions, "apply_action", delayed_receipt)
    run = asyncio.create_task(proposals.confirm(card.id, selected_ids=[m.id for m in messages], standing=True))
    await asyncio.wait_for(moving.wait(), timeout=5)
    run.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await run

    result = proposals.proposal_view(card).result
    assert card.proposal_status == "partial" and result.done == len(result.undo_action_ids) == 1
    assert [(p.id, p.code, p.outcome) for p in result.failed] == [(messages[1].id, "interrupted", None)]
    assert server.moves == ["1"] and server.rests().count("LOGOUT") == 1
