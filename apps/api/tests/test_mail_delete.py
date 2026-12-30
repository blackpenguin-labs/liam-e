"""Permanent deletion of trash mail: provider wire contracts, index removal, proposal cards.

Deletion runs only through a confirmed proposal (never a direct route), refuses anything that is
not in the trash — at the index and again at the provider right before deleting — and records no
undo action: the index row goes only after the provider confirms. The confirmation of the two
destructive kinds needs an explicit acknowledgement of the kind, so an older client's payload is
refused. Gmail OAuth requires a grant for the full mailbox scope.
"""

import imaplib
import json
import socket
import threading
from contextlib import suppress
from datetime import date
from time import time
from unittest.mock import DEFAULT, AsyncMock, Mock, call

import httpx
import pytest
from db.accessors import mail_message
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.mail import action_backends as backends, action_capabilities, connectors, crypto, netguard, proposals, provider_folders, providers, service, transport
from api.mail.actions import ActionDeleteUnconfirmedError, ActionFailedError, ActionUnsupportedError, apply_delete
from api.mail.seed_ids import seed_id
from api.routers.api.v1.chat.proposals import router
from test_chat_proposals import store  # noqa: F401

pytestmark = pytest.mark.anyio


def account(provider="imap", auth_type="imap_password", id="a"):
    return MailAccount(id=id, provider=provider, auth_type=auth_type, email_address="ada@example.test")


def message(**kwargs):
    fields = dict(id="m", account_id="a", provider_uid="12", imap_uidvalidity="7",
                  rfc_message_id="<invented@example.test>")
    fields.update(kwargs)
    return MailMessage(**fields)


@pytest.fixture
def imap(monkeypatch):
    connection = Mock()
    connection.capabilities = (b"IMAP4rev1", b"MOVE", b"UIDPLUS")
    connection.login.return_value = ("OK", [])
    # The real imaplib answers CAPABILITY with (status, [capability line]); the deletion
    # refreshes the capabilities explicitly after login through this call.
    connection.capability.side_effect = lambda: ("OK", [b" ".join(connection.capabilities)])
    connection._new_tag.return_value = b"TAG1"
    connection._command_complete.return_value = ("OK", [])
    connection._simple_command.return_value = ("OK", [])
    # The real _untagged_response answers (status, data); the second half holds the lines.
    connection._untagged_response.side_effect = lambda typ, dat, name: (typ, dat)
    connection.select.return_value = ("OK", [])
    connection.expunge.return_value = ("OK", [])
    connection.list.return_value = ("OK", [b'(\\HasNoChildren \\Archive) "/" "Archiv"', b'(\\Trash) "/" "Bin"'])
    connection.response.side_effect = lambda name: (name, [b"1 12 91"] if name == "COPYUID" else [b"7"])
    monkeypatch.setattr(transport, "open_imap", Mock(return_value=connection))
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value=""))
    return connection


def http_router(monkeypatch, *, message_json=None, trash_folder_id="trash-folder-id", status=200,
                delete_status=204, graph_delete_status=204, connect_error=False):
    """A provider fake that answers the live trash read as configured and records every call."""
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.method == "GET" and "/messages/" in request.url.path:
            if status != 200:
                return httpx.Response(status)
            if request.url.path.startswith("/gmail/"):
                assert request.url.params["format"] == "minimal"
            payload = {"labelIds": ["TRASH"], "parentFolderId": "deleteditems"} if message_json is None else message_json
            return httpx.Response(200, json=payload)
        if request.method == "GET" and request.url.path.endswith("/mailFolders/deleteditems"):
            return httpx.Response(200, json={"id": trash_folder_id})
        if request.method == "DELETE":
            if connect_error:
                raise httpx.ConnectError("Connection refused", request=request)
            if delete_status is None:
                raise httpx.ReadError("Response lost", request=request)
            return httpx.Response(delete_status)
        if request.method == "POST" and request.url.path.endswith("/permanentDelete"):
            if graph_delete_status is None:
                raise httpx.ReadError("Response lost", request=request)
            return httpx.Response(graph_delete_status)
        return httpx.Response(status, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(backends, "_headers", AsyncMock(return_value={}))
    return calls


@pytest.fixture
def http(monkeypatch):
    return http_router(monkeypatch)


def http_with_status(monkeypatch, status):
    client = httpx.AsyncClient
    monkeypatch.setattr(backends.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(lambda request: httpx.Response(status)), **kw))
    monkeypatch.setattr(backends, "_headers", AsyncMock(return_value={}))


@pytest.fixture
async def gmail(fake_store, monkeypatch):
    monkeypatch.setattr(crypto.mail_env, "mail_token_encryption_key", crypto.new_key())
    row = account("google", "oauth2")
    fake_store.accounts[row.id] = row
    await service.save_tokens(row, {
        "access_token": "test-only", "expires_at": int(time()) + 3600,
        "scope": f"openid {providers.GMAIL_FULL_MAIL_SCOPE}",
    })
    return row


# --- provider wire contracts -------------------------------------------------


async def test_gmail_delete_permanently_checks_the_trash_label_then_deletes(gmail, http):
    await backends.backend_for(gmail).delete_permanently(message(folder="TRASH"))
    assert http == [("GET", "/gmail/v1/users/me/messages/12", None), ("DELETE", "/gmail/v1/users/me/messages/12", None)]


@pytest.mark.parametrize("labels", [["INBOX"], "NOT_TRASH"])
async def test_gmail_delete_permanently_requires_an_exact_trash_label(gmail, monkeypatch, labels):
    calls = http_router(monkeypatch, message_json={"labelIds": labels})
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(gmail).delete_permanently(message(folder="TRASH"))
    assert calls == [("GET", "/gmail/v1/users/me/messages/12", None)]


async def test_gmail_delete_permanently_404_on_the_read_is_a_lookup_error(gmail, monkeypatch):
    http_with_status(monkeypatch, 404)
    with pytest.raises(LookupError):
        await backends.backend_for(gmail).delete_permanently(message(folder="TRASH"))


async def test_graph_delete_permanently_checks_deleted_items_then_posts_permanent_delete(http):
    await backends.backend_for(account("microsoft", "oauth2")).delete_permanently(message(folder="TRASH"))
    assert http == [("GET", "/v1.0/me/messages/12", None), ("POST", "/v1.0/me/messages/12/permanentDelete", None)]


async def test_graph_delete_permanently_accepts_the_resolved_trash_folder_id(monkeypatch):
    calls = http_router(monkeypatch, message_json={"parentFolderId": "trash-folder-id"}, trash_folder_id="trash-folder-id")
    await backends.backend_for(account("microsoft", "oauth2")).delete_permanently(message(folder="TRASH"))
    assert calls == [("GET", "/v1.0/me/messages/12", None), ("GET", "/v1.0/me/mailFolders/deleteditems", None),
                     ("POST", "/v1.0/me/messages/12/permanentDelete", None)]


async def test_graph_delete_permanently_refuses_mail_outside_deleted_items(monkeypatch):
    calls = http_router(monkeypatch, message_json={"parentFolderId": "some-archive-id"}, trash_folder_id="trash-folder-id")
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account("microsoft", "oauth2")).delete_permanently(message(folder="TRASH"))
    assert calls == [("GET", "/v1.0/me/messages/12", None), ("GET", "/v1.0/me/mailFolders/deleteditems", None)]


async def test_graph_delete_permanently_404_is_a_lookup_error(monkeypatch):
    http_with_status(monkeypatch, 404)
    with pytest.raises(LookupError):
        await backends.backend_for(account("microsoft", "oauth2")).delete_permanently(message(folder="TRASH"))


async def test_connector_delete_permanently_is_unsupported(http):
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account("gmail", connectors.CONNECTOR)).delete_permanently(message(folder="TRASH"))
    assert http == []


def _trash_search(confirm=b""):
    """UID answers for a trash mailbox: locate by Message-ID, post-expunge confirm."""
    def uid_command(command, *args):
        if command.upper() != "SEARCH":
            return ("OK", [])
        if "HEADER" in args:
            return ("OK", [b"12"])
        return ("OK", [b"" if "DELETED" in args else confirm])
    return uid_command


async def test_imap_delete_permanently_uses_uid_expunge_with_uidplus(imap):
    imap.uid.side_effect = _trash_search()
    await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    imap.select.assert_any_call('"Bin"')
    imap.uid.assert_any_call("STORE", "12", "+FLAGS", "(\\Deleted)")
    imap.uid.assert_any_call("EXPUNGE", "12")
    assert not imap.expunge.called
    imap.uid.assert_any_call("SEARCH", None, "UID", "12")


async def test_imap_delete_permanently_without_uidplus_is_refused(imap):
    imap.capabilities = (b"IMAP4rev1",)
    imap.uid.side_effect = _trash_search()
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    # Never a mailbox-wide EXPUNGE, and nothing is flagged or expunged at all.
    imap.uid.assert_not_called()
    imap.expunge.assert_not_called()


async def test_imap_delete_permanently_requires_a_stored_uidvalidity(imap):
    imap.uid.side_effect = _trash_search()
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="12"))
    assert not any(call.args[0] == "STORE" for call in imap.uid.call_args_list)
    assert not any(call.args[0] == "EXPUNGE" for call in imap.uid.call_args_list)
    imap.expunge.assert_not_called()


async def test_imap_delete_permanently_refuses_a_changed_uidvalidity(imap):
    imap.uid.side_effect = _trash_search()
    with pytest.raises(RuntimeError):
        await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="9:12"))
    assert not any(call.args[0] == "STORE" for call in imap.uid.call_args_list)
    imap.expunge.assert_not_called()


async def test_imap_delete_permanently_requires_the_confirm_search(imap):
    imap.uid.side_effect = _trash_search(confirm=b"12")
    with pytest.raises(ActionDeleteUnconfirmedError):
        await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))


async def test_imap_delete_permanently_refuses_an_unlocatable_row(imap):
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account()).delete_permanently(message(folder="IMAP_DELETED"))
    imap.uid.assert_not_called()


async def test_imap_delete_permanently_refuses_a_trash_named_archive_mailbox(imap):
    # No \Trash mailbox at all; the name fallback alone would resolve "Trash" and expunge it.
    imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Archive) "/" "Trash"'])
    imap.uid.side_effect = _trash_search()
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    imap.select.assert_not_called()
    imap.uid.assert_not_called()
    imap.expunge.assert_not_called()


async def test_imap_delete_permanently_refuses_a_trash_role_that_changed_after_the_proposal(imap):
    # The proposal-time LIST answered \Trash on "Trash"; by the confirm the server has
    # reassigned the role, and the delete re-lists so it sees the contradicting flag.
    imap.list.side_effect = [("OK", [b'(\\Trash) "/" "Trash"']), ("OK", [b'(\\HasNoChildren \\Archive) "/" "Trash"'])]
    imap.list('""', '"*"')
    imap.uid.side_effect = _trash_search()
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    imap.select.assert_not_called()
    imap.uid.assert_not_called()
    imap.expunge.assert_not_called()


@pytest.mark.parametrize("role", sorted((provider_folders._IMAP_SPECIAL_USE - {"\\trash"}) | {"\\inbox"}))
@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_destructive_commands_refuse_every_contradicting_trash_role(imap, fake_store, role, via_empty_trash):
    # A mailbox named "Trash" carrying any special-use role other than \\Trash must never be
    # selected, STOREd or EXPUNGEd — neither by a permanent delete nor by empty trash, whose
    # confirmation runs apply_delete per trash mail.
    imap.list.return_value = ("OK", [f'(\\HasNoChildren {role}) "/" "Trash"'.encode()])
    imap.uid.side_effect = _trash_search()
    if via_empty_trash:
        account_ = account()
        fake_store.accounts[account_.id] = account_
        fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")
        with pytest.raises(ActionUnsupportedError):
            await apply_delete("m")
        assert "m" in fake_store.messages
    else:
        with pytest.raises(ActionUnsupportedError):
            await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    imap.select.assert_not_called()
    assert not any(invocation.args[0] in ("STORE", "EXPUNGE") for invocation in imap.uid.call_args_list)
    imap.expunge.assert_not_called()


# --- fourth round: role discovery, unfiltered parsing, flag allowlist ----------------


async def _assert_refused(imap, fake_store, via_empty_trash):
    """Run the permanent delete through one path; nothing destructive may be sent."""
    if via_empty_trash:
        account_ = account()
        fake_store.accounts[account_.id] = account_
        fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")
        with pytest.raises(ActionUnsupportedError):
            await apply_delete("m")
        assert "m" in fake_store.messages
    else:
        with pytest.raises(ActionUnsupportedError):
            await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    imap.select.assert_not_called()
    assert not any(invocation.args[0] in ("STORE", "EXPUNGE") for invocation in imap.uid.call_args_list)
    imap.expunge.assert_not_called()


def _run_delete(imap, fake_store, via_empty_trash):
    if via_empty_trash:
        account_ = account()
        fake_store.accounts[account_.id] = account_
        fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")
        return apply_delete("m")
    return backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_destructive_commands_ask_for_the_roles_with_return_special_use(imap, fake_store, via_empty_trash):
    # SPECIAL-USE capability: the roles are asked for explicitly, a plain LIST would omit them.
    imap.capabilities = (b"IMAP4rev1", b"UIDPLUS", b"SPECIAL-USE")
    imap._simple_command.return_value = ("OK", [])
    imap._untagged_response.side_effect = lambda typ, dat, name: ("OK", [b'(\\Trash) "/" "Bin"'])
    imap.uid.side_effect = _trash_search()
    await _run_delete(imap, fake_store, via_empty_trash)
    imap._simple_command.assert_any_call("LIST", '""', '"*"', "RETURN", "(SPECIAL-USE)")
    imap.list.assert_not_called()
    imap.select.assert_any_call('"Bin"')
    imap.uid.assert_any_call("STORE", "12", "+FLAGS", "(\\Deleted)")
    imap.uid.assert_any_call("EXPUNGE", "12")
    assert not imap.expunge.called


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_destructive_commands_ask_for_the_roles_with_xlist_on_legacy_servers(imap, fake_store, via_empty_trash):
    imap.capabilities = (b"IMAP4rev1", b"UIDPLUS", b"XLIST")
    imap._untagged_response.side_effect = lambda typ, dat, name: ("OK", [b'(\\Trash) "/" "Bin"'])
    imap.uid.side_effect = _trash_search()
    await _run_delete(imap, fake_store, via_empty_trash)
    # XLIST is not in imaplib.Commands, so it is sent as a raw command line, not via _simple_command.
    imap.send.assert_any_call(b'TAG1 XLIST "" "*"\r\n')
    imap._simple_command.assert_not_called()
    imap.list.assert_not_called()
    imap.select.assert_any_call('"Bin"')
    imap.uid.assert_any_call("STORE", "12", "+FLAGS", "(\\Deleted)")
    imap.uid.assert_any_call("EXPUNGE", "12")


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_destructive_commands_refuse_a_rejected_role_discovery(imap, fake_store, via_empty_trash):
    imap.capabilities = (b"IMAP4rev1", b"UIDPLUS", b"SPECIAL-USE")
    imap._simple_command.return_value = ("NO", [b"RETURN is not supported"])
    imap.uid.side_effect = _trash_search()
    await _assert_refused(imap, fake_store, via_empty_trash)
    imap._simple_command.assert_any_call("LIST", '""', '"*"', "RETURN", "(SPECIAL-USE)")
    imap.list.assert_not_called()


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_destructive_commands_refuse_a_failed_role_discovery(imap, fake_store, via_empty_trash):
    imap.capabilities = (b"IMAP4rev1", b"UIDPLUS", b"XLIST")
    imap._command_complete.side_effect = imaplib.IMAP4.error("BAD")
    imap.uid.side_effect = _trash_search()
    await _assert_refused(imap, fake_store, via_empty_trash)
    imap.send.assert_any_call(b'TAG1 XLIST "" "*"\r\n')
    imap._simple_command.assert_not_called()
    imap.list.assert_not_called()


@pytest.mark.parametrize("via_empty_trash", [False, True])
@pytest.mark.parametrize("listing", [
    # Not selectable, NIL delimiter or unparseable: a \\Trash designation that cannot be used
    # must refuse, never fall back to the benignly named second mailbox.
    [b'(\\Noselect \\Trash) "/" "Trash"', b'(\\HasNoChildren) "/" "Papierkorb"'],
    [b'(\\Trash) NIL "Trash"', b'(\\HasNoChildren) "/" "Papierkorb"'],
    [b'(\\Trash) "Trash"', b'(\\HasNoChildren) "/" "Papierkorb"'],
])
async def test_imap_destructive_commands_refuse_an_unusable_trash_designation(imap, fake_store, listing, via_empty_trash):
    imap.list.return_value = ("OK", listing)
    imap.uid.side_effect = _trash_search()
    await _assert_refused(imap, fake_store, via_empty_trash)


@pytest.mark.parametrize("via_empty_trash", [False, True])
@pytest.mark.parametrize("flag", ["\\Snoozed", "\\Recent"])
async def test_imap_destructive_commands_refuse_a_name_fallback_flag_outside_the_allowlist(imap, fake_store, flag, via_empty_trash):
    # The name fallback allows only plain non-role attributes; \\Snoozed is in no list of the code.
    imap.list.return_value = ("OK", [f'(\\HasNoChildren {flag}) "/" "Trash"'.encode()])
    imap.uid.side_effect = _trash_search()
    await _assert_refused(imap, fake_store, via_empty_trash)


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_destructive_commands_allow_a_name_fallback_with_plain_flags_only(imap, fake_store, via_empty_trash):
    # No \\Trash designation, a known trash name and nothing but non-role attributes: allowed.
    imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Subscribed) "/" "Papierkorb"'])
    imap.uid.side_effect = _trash_search()
    await _run_delete(imap, fake_store, via_empty_trash)
    imap.select.assert_any_call('"Papierkorb"')
    imap.uid.assert_any_call("STORE", "12", "+FLAGS", "(\\Deleted)")
    imap.uid.assert_any_call("EXPUNGE", "12")
    assert not imap.expunge.called


# --- fifth round: the real imaplib.IMAP4 against a scripted fake IMAP server ---------------


class FakeImapServer:
    """A scripted IMAP server on a loopback socket.

    The tests patch ``transport.open_imap`` to hand the backend a real ``imaplib.IMAP4``
    connected here, so the actual imaplib return shapes — tagged and untagged responses,
    the capability refresh after login, the raw ``XLIST`` command line — are exercised
    instead of a mock of the connection. Every received command line is recorded.
    """

    def __init__(self, *, preauth_caps="IMAP4rev1", login_caps="IMAP4rev1 UIDPLUS",
                 caps="IMAP4rev1 UIDPLUS", list_lines=(), return_lines=None, xlist_lines=None,
                 capability_refused=False, capability_silent=False, return_refused=False, xlist_refused=False,
                 expunge_refusal=None, refuse_rollback=False, lost_searches=0, already_deleted=False,
                 lose_expunge_reply=False, recheck_generation=7, store_refusal=None,
                 lose_store_reply=False, message_id_matches=True, lose_rollback=None):
        self.preauth_caps = preauth_caps.encode()
        self.login_caps = login_caps.encode()
        self.caps = caps.encode()
        self.list_lines = [line.encode() for line in list_lines]
        self.return_lines = self.list_lines if return_lines is None else [line.encode() for line in return_lines]
        self.xlist_lines = self.list_lines if xlist_lines is None else [line.encode() for line in xlist_lines]
        self.capability_refused = capability_refused
        self.capability_silent = capability_silent
        self.return_refused = return_refused
        self.xlist_refused = xlist_refused
        self.authed = False
        self.store_refusal = store_refusal
        self.expunge_refusal = expunge_refusal
        self.refuse_rollback = refuse_rollback
        self.lose_rollback = lose_rollback
        self.lost_searches = lost_searches
        self.lose_expunge_reply = lose_expunge_reply
        self.lose_store_reply = lose_store_reply
        self.message_id_matches = message_id_matches
        self.recheck_generation = recheck_generation
        self.selected_once = False
        self.deleted_flag = already_deleted
        self.present = True
        self.commands = []
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(1)
        self.port = self._socket.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while True:
            try:
                connection, _ = self._socket.accept()
            except OSError:
                return
            self.authed = False
            self._serve_connection(connection)

    def _serve_connection(self, connection):
        try:
            connection.sendall(b"* OK [CAPABILITY " + self.preauth_caps + b"] fake IMAP4rev1 ready\r\n")
            for raw in connection.makefile("rb"):
                line = raw.decode("ascii", "replace").rstrip("\r\n")
                if line:
                    self.commands.append(line)
                tag, _, rest = line.partition(" ")
                name, _, argument = rest.partition(" ")
                for response in self._respond(tag, name.upper(), argument):
                    connection.sendall(response + b"\r\n")
        except OSError:
            pass
        finally:
            with suppress(OSError):
                connection.close()

    def _respond(self, tag, name, argument):
        tagged = tag.encode()
        if name == "CAPABILITY":
            if self.authed and self.capability_refused:
                return [tagged + b" NO capability refused"]
            if self.authed and self.capability_silent:
                # Only a tagged OK, no untagged CAPABILITY line: the refresh must not
                # answer from the capabilities the login response cached.
                return [tagged + b" OK CAPABILITY completed"]
            caps = self.caps if self.authed else self.preauth_caps
            return [b"* CAPABILITY " + caps, tagged + b" OK CAPABILITY completed"]
        if name == "LOGIN":
            self.authed = True
            return [tagged + b" OK [CAPABILITY " + self.login_caps + b"] LOGIN completed"]
        if name == "LIST":
            if "RETURN" in argument.upper():
                if self.return_refused:
                    return [tagged + b" NO RETURN is not supported"]
                lines = self.return_lines
            else:
                lines = self.list_lines
            return [b"* LIST " + line for line in lines] + [tagged + b" OK LIST completed"]
        if name == "XLIST":
            if self.xlist_refused:
                return [tagged + b" NO XLIST is not supported"]
            return [b"* XLIST " + line for line in self.xlist_lines] + [tagged + b" OK XLIST completed"]
        if name in {"SELECT", "EXAMINE"}:
            generation = self.recheck_generation if self.selected_once else 7
            self.selected_once = True
            mode = b"READ-ONLY" if name == "EXAMINE" else b"READ-WRITE"
            return [b"* 1 EXISTS", b"* 0 RECENT", b"* FLAGS (\\Answered \\Deleted)",
                    b"* OK [UIDVALIDITY %d] uidvalidity" % generation,
                    b"* OK [PERMANENTFLAGS (\\Deleted)] flags",
                    tagged + b" OK [" + mode + b"] completed"]
        if name == "UID":
            subcommand = argument.split(" ", 1)[0].upper()
            if subcommand == "SEARCH":
                if not self.present and self.lost_searches:
                    self.lost_searches -= 1
                    return [b"* BYE verification connection lost"]
                criteria = argument.upper().split()
                matches = (
                    self.present
                    and ("DELETED" not in criteria or self.deleted_flag)
                    and ("UNDELETED" not in criteria or not self.deleted_flag)
                    and ("HEADER" not in criteria or self.message_id_matches)
                )
                return [b"* SEARCH 12" if matches else b"* SEARCH", tagged + b" OK SEARCH completed"]
            if subcommand == "STORE":
                if self.store_refusal and "+FLAGS" in argument:
                    return [tagged + b" " + self.store_refusal.encode() + b" STORE refused"]
                if self.refuse_rollback and "-FLAGS" in argument:
                    return [tagged + b" NO STORE refused"]
                if "-FLAGS" in argument and self.lose_rollback:
                    if self.lose_rollback == "reply":
                        self.deleted_flag = False
                    self.lose_rollback = None
                    return [b"* BYE rollback connection lost"]
                self.deleted_flag = "+FLAGS" in argument
                if self.deleted_flag and self.lose_store_reply:
                    return [b"* BYE store connection lost"]
                return [tagged + b" OK STORE completed"]
            if subcommand == "EXPUNGE":
                if self.expunge_refusal:
                    return [tagged + b" " + self.expunge_refusal.encode() + b" EXPUNGE refused"]
                self.present = False
                if self.lose_expunge_reply:
                    return [b"* BYE expunge connection lost"]
                return [b"* 1 EXPUNGE", tagged + b" OK EXPUNGE completed"]
            return [tagged + b" OK UID completed"]
        if name == "LOGOUT":
            return [b"* BYE", tagged + b" OK LOGOUT completed"]
        return [tagged + b" OK " + name.encode() + b" completed"]

    def close(self):
        with suppress(OSError):
            self._socket.shutdown(socket.SHUT_RDWR)
        self._socket.close()
        self._thread.join(timeout=1)

    def rests(self):
        """The command lines without their tag."""
        return [line.split(" ", 1)[1] if " " in line else line for line in self.commands]

    def destructive(self):
        """Every STORE/EXPUNGE (plain or UID) the server received, in order."""
        return [rest for rest in self.rests()
                if rest.upper().startswith(("STORE", "EXPUNGE", "UID STORE", "UID EXPUNGE"))]


@pytest.fixture
def fake_imap(monkeypatch):
    """Start scripted fake IMAP servers; the backend gets a real imaplib.IMAP4 connected to one."""
    servers = []

    def start(**kwargs):
        server = FakeImapServer(**kwargs)
        servers.append(server)
        monkeypatch.setattr(transport, "open_imap",
                            lambda host, port: imaplib.IMAP4("127.0.0.1", server.port, timeout=10))
        monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
        monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
        monkeypatch.setattr(service, "imap_password", AsyncMock(return_value=""))
        return server

    yield start
    for server in servers:
        server.close()


async def _run_delete_live(fake_store, via_empty_trash):
    """Permanent delete through the fake server, once directly and once as empty trash."""
    if via_empty_trash:
        account_ = account()
        fake_store.accounts[account_.id] = account_
        fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")
        await apply_delete("m")
        return "m" not in fake_store.messages
    await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    return True


async def _assert_refused_live(fake_store, via_empty_trash, server):
    with pytest.raises(ActionUnsupportedError):
        await _run_delete_live(fake_store, via_empty_trash)
    if via_empty_trash:
        assert "m" in fake_store.messages
    assert server.destructive() == []
    assert not any(rest.upper().startswith("SELECT") for rest in server.rests())


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_delete_live_with_special_use_succeeds(fake_imap, fake_store, via_empty_trash):
    # The greeting offers only IMAP4rev1 and the login code only UIDPLUS, so SPECIAL-USE is
    # known solely through the explicit CAPABILITY refresh after the login — what older
    # imaplib versions never do on their own.
    server = fake_imap(preauth_caps="IMAP4rev1", login_caps="IMAP4rev1 UIDPLUS",
                       caps="IMAP4rev1 UIDPLUS SPECIAL-USE", return_lines=[r'(\Trash) "/" "Bin"'])
    assert await _run_delete_live(fake_store, via_empty_trash)
    rests = server.rests()
    login_at = next(index for index, rest in enumerate(rests) if rest.startswith("LOGIN"))
    assert any(rest == "CAPABILITY" for rest in rests[login_at + 1:])
    assert 'LIST "" "*" RETURN (SPECIAL-USE)' in rests
    assert 'LIST "" "*"' not in rests
    assert 'SELECT "Bin"' in rests
    assert server.destructive() == [r"UID STORE 12 +FLAGS (\Deleted)", "UID EXPUNGE 12"]


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_delete_live_with_xlist_succeeds(fake_imap, fake_store, via_empty_trash):
    # XLIST is not in imaplib.Commands: it must go out as a raw command line and its
    # untagged XLIST answer must be read back.
    server = fake_imap(caps="IMAP4rev1 UIDPLUS XLIST", xlist_lines=[r'(\Trash) "/" "Bin"'])
    assert await _run_delete_live(fake_store, via_empty_trash)
    rests = server.rests()
    assert 'XLIST "" "*"' in rests
    assert not any(rest.startswith("LIST") for rest in rests)
    assert 'SELECT "Bin"' in rests
    assert server.destructive() == [r"UID STORE 12 +FLAGS (\Deleted)", "UID EXPUNGE 12"]


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_delete_live_with_a_plain_list_server_succeeds(fake_imap, fake_store, via_empty_trash):
    server = fake_imap(caps="IMAP4rev1 UIDPLUS", list_lines=[r'(\Trash) "/" "Bin"'])
    assert await _run_delete_live(fake_store, via_empty_trash)
    rests = server.rests()
    assert 'LIST "" "*"' in rests
    assert not any("RETURN" in rest or rest.startswith("XLIST") for rest in rests)
    assert 'SELECT "Bin"' in rests
    assert server.destructive() == [r"UID STORE 12 +FLAGS (\Deleted)", "UID EXPUNGE 12"]


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_delete_live_refuses_a_failed_capability_refresh(fake_imap, fake_store, via_empty_trash):
    # The login code still carries the capabilities, but the explicit CAPABILITY after the
    # login is refused: the deletion must stop before any destructive command.
    server = fake_imap(capability_refused=True, list_lines=[r'(\Trash) "/" "Bin"'])
    await _assert_refused_live(fake_store, via_empty_trash, server)
    rests = server.rests()
    login_at = next(index for index, rest in enumerate(rests) if rest.startswith("LOGIN"))
    assert any(rest == "CAPABILITY" for rest in rests[login_at + 1:])


@pytest.mark.parametrize("via_empty_trash", [False, True])
@pytest.mark.parametrize("listing", [
    # A malformed attribute list that still mentions \Trash must refuse, never fall back to
    # the benignly named second mailbox.
    [r'(\Trash \HasNoChildren "/" "Trash"', r'(\HasNoChildren) "/" "Papierkorb"'],
    [r'(\Trash) "Trash"', r'(\HasNoChildren) "/" "Papierkorb"'],
    [r'(Trash) "/" "Bin"', r'(\HasNoChildren) "/" "Papierkorb"'],
    ['(\\Trash\t\\HasNoChildren) "/" "Bin"'],
    [r'(\Trash  \HasNoChildren) "/" "Bin"'],
    [r'( \Trash) "/" "Bin"'],
    [r'(\Trash ) "/" "Bin"'],
])
async def test_imap_delete_live_refuses_a_malformed_trash_designation(fake_imap, fake_store, via_empty_trash, listing):
    server = fake_imap(caps="IMAP4rev1 UIDPLUS", list_lines=listing)
    await _assert_refused_live(fake_store, via_empty_trash, server)


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_delete_live_refuses_a_rejected_return_special_use(fake_imap, fake_store, via_empty_trash):
    server = fake_imap(caps="IMAP4rev1 UIDPLUS SPECIAL-USE", return_refused=True,
                       return_lines=[r'(\Trash) "/" "Bin"'])
    await _assert_refused_live(fake_store, via_empty_trash, server)
    assert 'LIST "" "*" RETURN (SPECIAL-USE)' in server.rests()


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_delete_live_refuses_a_rejected_xlist(fake_imap, fake_store, via_empty_trash):
    server = fake_imap(caps="IMAP4rev1 UIDPLUS XLIST", xlist_refused=True, xlist_lines=[r'(\Trash) "/" "Bin"'])
    await _assert_refused_live(fake_store, via_empty_trash, server)
    assert 'XLIST "" "*"' in server.rests()


# --- sixth round: name fallback only on plain LIST, fresh capabilities, flag syntax ------


@pytest.mark.parametrize("via_empty_trash", [False, True])
@pytest.mark.parametrize("server_kind", ["special-use", "xlist"])
async def test_imap_delete_live_refuses_when_the_trash_designation_was_removed(fake_imap, fake_store, via_empty_trash, server_kind):
    # The proposal-time listing marked \\Trash; by the confirmation the server answers role
    # discovery (SPECIAL-USE or XLIST) but marks no mailbox \\Trash any more. The name
    # fallback exists only for plain LIST servers, so the deletion is refused — the benignly
    # named mailbox must not be expunged in place of the removed designation.
    if server_kind == "special-use":
        server = fake_imap(caps="IMAP4rev1 UIDPLUS SPECIAL-USE",
                           return_lines=[r'(\HasNoChildren) "/" "Trash"'])
    else:
        server = fake_imap(caps="IMAP4rev1 UIDPLUS XLIST",
                           xlist_lines=[r'(\HasNoChildren) "/" "Papierkorb"'])
    await _assert_refused_live(fake_store, via_empty_trash, server)
    rests = server.rests()
    if server_kind == "special-use":
        assert 'LIST "" "*" RETURN (SPECIAL-USE)' in rests
    else:
        assert 'XLIST "" "*"' in rests


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_delete_live_refuses_when_the_capability_refresh_lacks_uidplus(fake_imap, fake_store, via_empty_trash):
    # The login response still carries UIDPLUS, but the explicit CAPABILITY after the login
    # answers without it: only the fresh answer counts, so the deletion is refused before
    # anything is selected, flagged or expunged.
    server = fake_imap(login_caps="IMAP4rev1 UIDPLUS", caps="IMAP4rev1",
                       list_lines=[r'(\Trash) "/" "Bin"'])
    await _assert_refused_live(fake_store, via_empty_trash, server)
    rests = server.rests()
    login_at = next(index for index, rest in enumerate(rests) if rest.startswith("LOGIN"))
    assert any(rest == "CAPABILITY" for rest in rests[login_at + 1:])


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_delete_live_refuses_a_capability_refresh_with_only_a_tagged_ok(fake_imap, fake_store, via_empty_trash):
    # The explicit CAPABILITY is answered with only a tagged OK and no untagged line: the
    # capabilities the login response cached must not be read as its answer.
    server = fake_imap(login_caps="IMAP4rev1 UIDPLUS", capability_silent=True,
                       list_lines=[r'(\Trash) "/" "Bin"'])
    await _assert_refused_live(fake_store, via_empty_trash, server)
    assert "CAPABILITY" in server.rests()


@pytest.mark.parametrize("via_empty_trash", [False, True])
async def test_imap_delete_live_refuses_a_merged_flag_atom(fake_imap, fake_store, via_empty_trash):
    # (\\Trash\\HasNoChildren) merges two flags into one invalid atom: the \\Trash
    # designation must not be missed, and the deletion must never fall back to the benignly
    # named second mailbox.
    server = fake_imap(caps="IMAP4rev1 UIDPLUS",
                       list_lines=[r'(\Trash\HasNoChildren) "/" "Bin"', r'(\HasNoChildren) "/" "Papierkorb"'])
    await _assert_refused_live(fake_store, via_empty_trash, server)


# --- apply_delete: capability, trash-only refusal, index removal ---------------


@pytest.fixture
def graph(fake_store):
    account_ = account("microsoft", "oauth2")
    fake_store.accounts[account_.id] = account_
    return account_


async def test_apply_delete_calls_the_provider_and_removes_the_index_row(fake_store, graph, http):
    fake_store.messages["m"] = message(folder="TRASH", labels_json='["TRASH"]')
    await fake_store.action_record(message_id="m", account_id="a", kind="trash", previous_json="{}")
    fake_store.insights["m"] = object()
    await apply_delete("m")
    assert http == [("GET", "/v1.0/me/messages/12", None), ("POST", "/v1.0/me/messages/12/permanentDelete", None)]
    assert "m" not in fake_store.messages
    assert not fake_store.actions
    assert "m" not in fake_store.insights


@pytest.mark.parametrize("folder", ["INBOX", "ARCHIVE", "SPAM"])
async def test_apply_delete_refuses_mail_outside_the_trash(fake_store, graph, http, folder):
    fake_store.messages["m"] = message(folder=folder)
    with pytest.raises(ActionUnsupportedError):
        await apply_delete("m")
    assert http == []
    assert "m" in fake_store.messages


async def test_apply_delete_refuses_when_the_provider_no_longer_has_the_mail_in_trash(fake_store, graph, monkeypatch):
    calls = http_router(monkeypatch, message_json={"parentFolderId": "some-archive-id"}, trash_folder_id="trash-folder-id")
    fake_store.messages["m"] = message(folder="TRASH", labels_json='["TRASH"]')
    with pytest.raises(ActionUnsupportedError):
        await apply_delete("m")
    assert not any(method == "POST" for method, _, _ in calls)
    assert "m" in fake_store.messages


async def test_apply_delete_missing_message_is_a_safe_404(fake_store, graph, http):
    with pytest.raises(HTTPException) as error:
        await apply_delete("missing")
    assert error.value.status_code == 404
    assert error.value.detail["code"] == "message_not_found"
    assert http == []


async def test_apply_delete_on_a_connector_account_is_unsupported(fake_store, http):
    studio = account("gmail", connectors.CONNECTOR)
    fake_store.accounts[studio.id] = studio
    fake_store.messages["m"] = message(folder="TRASH")
    with pytest.raises(HTTPException) as error:
        await apply_delete("m")
    assert error.value.status_code == 409
    assert error.value.detail["code"] == "provider_action_unsupported"
    assert http == []
    assert "m" in fake_store.messages


async def test_apply_delete_on_a_gmail_oauth_account_without_the_scope_is_unsupported(fake_store, http):
    gmail = account("google", "oauth2")
    fake_store.accounts[gmail.id] = gmail
    fake_store.messages["m"] = message(folder="TRASH")
    with pytest.raises(HTTPException) as error:
        await apply_delete("m")
    assert error.value.status_code == 409
    assert error.value.detail["code"] == "provider_action_unsupported"
    assert http == []
    assert "m" in fake_store.messages


async def test_apply_delete_on_a_seed_account_removes_only_the_index_row(fake_store, http):
    seed = account("imap", "imap_password", id=seed_id("account", "verein"))
    fake_store.accounts[seed.id] = seed
    fake_store.messages["m"] = message(account_id=seed.id, folder="TRASH")
    await apply_delete("m")
    assert http == []
    assert "m" not in fake_store.messages


async def test_apply_delete_provider_404_keeps_the_index_row(fake_store, graph, monkeypatch):
    http_with_status(monkeypatch, 404)
    fake_store.messages["m"] = message(folder="TRASH")
    with pytest.raises(HTTPException) as error:
        await apply_delete("m")
    assert error.value.status_code == 404
    assert error.value.detail["code"] == "message_not_found"
    assert "m" in fake_store.messages


async def test_apply_delete_provider_failure_keeps_the_index_row(fake_store, graph, monkeypatch):
    http_with_status(monkeypatch, 500)
    fake_store.messages["m"] = message(folder="TRASH")
    with pytest.raises(ActionFailedError):
        await apply_delete("m")
    assert "m" in fake_store.messages


# --- proposal cards -------------------------------------------------------------


def delete_proposal(*ids, kind="delete"):
    return proposals.Proposal(kind=kind, reason="Papierkorb", items=[
        proposals.ProposalItem(id=id, kind="mail", title="Mail", subtitle="") for id in ids])


async def test_delete_card_is_irreversible_and_confirms_without_undo(store, fake_store, monkeypatch):  # noqa: F811
    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    for mid in ("t1", "t2"):
        fake_store.messages[mid] = MailMessage(id=mid, account_id=account_.id, folder="TRASH", provider_uid=mid)
    delete = AsyncMock()
    monkeypatch.setattr(proposals.actions, "apply_delete", delete)
    row = await proposals.create_proposal("chat", delete_proposal("t1", "t2"))
    card = proposals.proposal_view(row)
    assert card.kind == "delete" and card.irreversible
    confirmed = await proposals.confirm(row.id, selected_ids=["t1", "t2"], acknowledge="delete")
    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "done"
    assert result.done == 2
    assert result.undo_action_ids == []
    assert delete.await_args_list == [call("t1"), call("t2")]


@pytest.mark.parametrize("acknowledge", [None, "empty_trash", "trash"])
async def test_delete_card_confirm_without_the_matching_acknowledgement_is_refused(store, fake_store, monkeypatch, acknowledge):  # noqa: F811
    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    fake_store.messages["t1"] = MailMessage(id="t1", account_id=account_.id, folder="TRASH", provider_uid="t1")
    delete = AsyncMock()
    monkeypatch.setattr(proposals.actions, "apply_delete", delete)
    row = await proposals.create_proposal("chat", delete_proposal("t1"))
    with pytest.raises(proposals.ProposalSelectionError) as error:
        await proposals.confirm(row.id, selected_ids=["t1"], acknowledge=acknowledge)
    assert error.value.code == "acknowledge_required"
    delete.assert_not_awaited()
    assert row.proposal_status == "pending"


async def test_acknowledgement_on_a_non_destructive_kind_is_refused(store, fake_store, monkeypatch):  # noqa: F811
    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    fake_store.messages["t1"] = MailMessage(id="t1", account_id=account_.id, folder="TRASH", provider_uid="t1")
    row = await proposals.create_proposal("chat", delete_proposal("t1", kind="trash"))
    with pytest.raises(proposals.ProposalSelectionError) as error:
        await proposals.confirm(row.id, selected_ids=["t1"], acknowledge="trash")
    assert error.value.code == "selection_invalid"


async def test_delete_card_confirm_without_acknowledgement_is_a_422_on_the_route(store, fake_store, monkeypatch):  # noqa: F811
    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    fake_store.messages["t1"] = MailMessage(id="t1", account_id=account_.id, folder="TRASH", provider_uid="t1")
    delete = AsyncMock()
    monkeypatch.setattr(proposals.actions, "apply_delete", delete)
    row = await proposals.create_proposal("chat", delete_proposal("t1"))
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    client = TestClient(app)
    # An older client that does not know the kind sends no acknowledgement: refused.
    response = client.post(f"/proposals/{row.id}/confirm", json={"selected_ids": ["t1"]})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "acknowledge_required"
    delete.assert_not_awaited()
    response = client.post(f"/proposals/{row.id}/confirm", json={"selected_ids": ["t1"], "acknowledge": "delete"})
    assert response.status_code == 200
    assert delete.await_args_list == [call("t1")]


async def test_delete_card_confirm_removes_index_rows_end_to_end(store, fake_store, http):  # noqa: F811
    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    for mid in ("t1", "t2"):
        fake_store.messages[mid] = MailMessage(id=mid, account_id=account_.id, folder="TRASH", provider_uid=mid)
    row = await proposals.create_proposal("chat", delete_proposal("t1", "t2"))
    confirmed = await proposals.confirm(row.id, selected_ids=["t1", "t2"], acknowledge="delete")
    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "done" and result.done == 2 and result.undo_action_ids == []
    assert not fake_store.messages
    assert sorted(path for _, path, _ in http) == [
        "/v1.0/me/messages/t1", "/v1.0/me/messages/t1/permanentDelete",
        "/v1.0/me/messages/t2", "/v1.0/me/messages/t2/permanentDelete",
    ]


@pytest.mark.parametrize("kind", ["delete", "empty_trash"])
@pytest.mark.parametrize("outcome", [
    "deleted", "untrashed", "read_failure", "delete_refused", "lost_reply", "server_error",
    "accepted", "timeout_response", "connect_error", "scope_lost", "scope_lost_on_refresh",
])
async def test_gmail_trash_proposal_rechecks_grant_and_live_trash_before_removing_index(
    store, fake_store, gmail, monkeypatch, kind, outcome,  # noqa: F811
):
    from api.mail.agent_tools import TurnContext, execute_tool

    mail = message(folder="TRASH")
    rows = [mail]
    if kind == "empty_trash" and outcome == "deleted":
        rows.append(message(id="m2", provider_uid="13", folder="TRASH"))
    fake_store.messages.update({row.id: row for row in rows})
    monkeypatch.setattr(mail_message, "list_page", AsyncMock(return_value=rows))
    calls = http_router(monkeypatch, message_json={"labelIds": ["INBOX" if outcome == "untrashed" else "TRASH"]},
                        status=503 if outcome == "read_failure" else 200,
                        delete_status={"delete_refused": 403, "lost_reply": None, "server_error": 500,
                                       "accepted": 202, "timeout_response": 408}.get(outcome, 204),
                        connect_error=outcome == "connect_error")
    ctx = TurnContext("chat", None, date.today(), account_ids=[gmail.id])
    tool, arguments = (
        ("propose_action", {"kind": "delete", "message_ids": [mail.id]})
        if kind == "delete" else ("propose_empty_trash", {"account_id": gmail.id})
    )
    proposed = await execute_tool(tool, {**arguments, "reason": "Clean up"}, ctx)
    row = proposed.proposal_message
    assert row is not None and row.proposal_status == "pending"
    assert proposals.proposal_view(row).kind == kind
    assert calls == [] and mail.id in fake_store.messages

    if outcome.startswith("scope_lost"):
        tokens = await service.load_credentials(gmail)
        if outcome == "scope_lost":
            await service.save_tokens(gmail, {**tokens, "scope": "openid"})
        else:
            await service.save_tokens(gmail, {**tokens, "expires_at": 0, "refresh_token": "test-only"})
            monkeypatch.setattr(providers, "refresh_access_token", AsyncMock(return_value={**tokens, "scope": "openid"}))

    confirmed = await proposals.confirm(row.id, selected_ids=[mail.id for mail in rows], acknowledge=kind)
    result = proposals.proposal_view(confirmed).result
    assert not result.undo_action_ids and not fake_store.actions
    path = "/gmail/v1/users/me/messages/12"
    if outcome == "deleted":
        assert confirmed.proposal_status == "done" and result.done == len(rows)
        assert not fake_store.messages
        assert calls == [(method, f"/gmail/v1/users/me/messages/{mail.provider_uid}", None)
                         for mail in rows for method in ("GET", "DELETE")]
    else:
        unconfirmed = outcome in ("lost_reply", "server_error", "accepted", "timeout_response")
        assert confirmed.proposal_status == ("partial" if unconfirmed else "failed")
        assert result.done == 0
        assert mail.id in fake_store.messages
        code, methods = {
            "untrashed": ("action_unsupported", ["GET"]),
            "read_failure": ("action_failed", ["GET"]),
            "delete_refused": ("action_failed", ["GET", "DELETE"]),
            "lost_reply": ("delete_unconfirmed", ["GET", "DELETE"]),
            "server_error": ("delete_unconfirmed", ["GET", "DELETE"]),
            "accepted": ("delete_unconfirmed", ["GET", "DELETE"]),
            "timeout_response": ("delete_unconfirmed", ["GET", "DELETE"]),
            "connect_error": ("action_failed", ["GET", "DELETE"]),
            "scope_lost": ("provider_action_unsupported", []),
            "scope_lost_on_refresh": ("provider_action_unsupported", []),
        }[outcome]
        assert [(problem.code, problem.outcome) for problem in result.failed] == [
            (code, "unconfirmed" if unconfirmed else None),
        ]
        assert calls == [(method, path, None) for method in methods]


async def test_delete_card_refuses_mail_that_left_the_trash(store, fake_store, monkeypatch):  # noqa: F811
    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    fake_store.messages["inbox"] = MailMessage(id="inbox", account_id=account_.id, folder="INBOX", provider_uid="inBOX")
    delete = AsyncMock()
    monkeypatch.setattr(proposals.actions, "apply_delete", delete)
    row = await proposals.create_proposal("chat", delete_proposal("inbox"))
    confirmed = await proposals.confirm(row.id, selected_ids=["inbox"], acknowledge="delete")
    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "failed"
    assert result.done == 0
    assert [problem.code for problem in result.failed] == ["item_gone"]
    delete.assert_not_awaited()


async def test_empty_trash_card_confirms_with_its_own_acknowledgement(store, fake_store, monkeypatch):  # noqa: F811
    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    fake_store.messages["t1"] = MailMessage(id="t1", account_id=account_.id, folder="TRASH", provider_uid="t1")
    delete = AsyncMock()
    monkeypatch.setattr(proposals.actions, "apply_delete", delete)
    row = await proposals.create_proposal("chat", delete_proposal("t1", kind="empty_trash"))
    card = proposals.proposal_view(row)
    assert card.kind == "empty_trash" and card.irreversible
    with pytest.raises(proposals.ProposalSelectionError):
        await proposals.confirm(row.id, selected_ids=["t1"], acknowledge="delete")
    confirmed = await proposals.confirm(row.id, selected_ids=["t1"], acknowledge="empty_trash")
    assert confirmed.proposal_status == "done"
    assert delete.await_args_list == [call("t1")]


# --- agent tools ----------------------------------------------------------------


async def test_propose_action_delete_cards_only_trash_mail(store, fake_store):  # noqa: F811
    from api.mail.agent_tools import TurnContext, execute_tool

    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    fake_store.messages["inbox"] = MailMessage(id="inbox", account_id=account_.id, folder="INBOX", provider_uid="inbox")
    fake_store.messages["trash"] = MailMessage(id="trash", account_id=account_.id, folder="TRASH", provider_uid="trash", subject="Alt")
    ctx = TurnContext("chat", None, date.today(), account_ids=[account_.id])
    rejected = await execute_tool("propose_action", {"kind": "delete", "message_ids": ["inbox"]}, ctx)
    assert rejected.proposal_message is None
    assert json.loads(rejected.content) == {"error": "no_valid_items"}
    outcome = await execute_tool("propose_action", {"kind": "delete", "message_ids": ["inbox", "trash"]}, ctx)
    row = outcome.proposal_message
    assert row is not None and row.proposal_status == "pending"
    card = proposals.proposal_view(row)
    assert card.kind == "delete" and card.irreversible
    assert [item.id for item in card.items] == ["trash"]
    assert json.loads(outcome.content)["status"] == "pending"


async def test_propose_action_delete_on_a_gmail_account_without_the_scope_is_refused(store, fake_store):  # noqa: F811
    from api.mail.agent_tools import TurnContext, execute_tool

    gmail = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    fake_store.messages["trash"] = MailMessage(id="trash", account_id=gmail.id, folder="TRASH", provider_uid="trash", subject="Alt")
    ctx = TurnContext("chat", None, date.today(), account_ids=[gmail.id])
    outcome = await execute_tool("propose_action", {"kind": "delete", "message_ids": ["trash"]}, ctx)
    assert outcome.proposal_message is None
    assert json.loads(outcome.content)["error"] == "provider_action_unsupported"


async def test_propose_empty_trash_cards_every_trash_mail_of_one_account(store, fake_store, monkeypatch):  # noqa: F811
    from api.mail.agent_tools import TurnContext, execute_tool

    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    rows = [MailMessage(id=f"t{i}", account_id=account_.id, folder="TRASH", provider_uid=str(i), subject=f"Alt {i}")
            for i in range(3)]

    async def list_page(**kwargs):
        assert kwargs["folder"] == "TRASH" and kwargs["account_ids"] == [account_.id]
        return rows

    monkeypatch.setattr(mail_message, "list_page", list_page)
    ctx = TurnContext("chat", None, date.today(), account_ids=[account_.id])
    outcome = await execute_tool("propose_empty_trash", {"account_id": account_.id, "reason": "Aufräumen"}, ctx)
    row = outcome.proposal_message
    assert row is not None and row.proposal_status == "pending"
    card = proposals.proposal_view(row)
    assert card.kind == "empty_trash" and card.irreversible
    assert [item.id for item in card.items] == ["t0", "t1", "t2"]
    assert all(account_.email_address in item.subtitle for item in card.items)


async def test_propose_empty_trash_without_trash_mail_finds_nothing(store, fake_store, monkeypatch):  # noqa: F811
    from api.mail.agent_tools import TurnContext, execute_tool

    account_ = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="work@example.org")
    monkeypatch.setattr(mail_message, "list_page", AsyncMock(return_value=[]))
    ctx = TurnContext("chat", None, date.today(), account_ids=[account_.id])
    outcome = await execute_tool("propose_empty_trash", {"account_id": account_.id, "reason": "Aufräumen"}, ctx)
    assert outcome.proposal_message is None
    assert json.loads(outcome.content) == {"error": "no_valid_items"}


async def test_propose_empty_trash_refuses_a_studio_connector(store):  # noqa: F811
    from api.mail.agent_tools import TurnContext, execute_tool

    ctx = TurnContext("chat", None, date.today(), account_ids=[store.id])
    outcome = await execute_tool("propose_empty_trash", {"account_id": store.id, "reason": "Aufräumen"}, ctx)
    assert outcome.proposal_message is None
    assert json.loads(outcome.content)["error"] == "provider_action_unsupported"


async def test_propose_empty_trash_refuses_a_gmail_oauth_account_without_the_scope(store, fake_store):  # noqa: F811
    from api.mail.agent_tools import TurnContext, execute_tool

    gmail = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    ctx = TurnContext("chat", None, date.today(), account_ids=[gmail.id])
    outcome = await execute_tool("propose_empty_trash", {"account_id": gmail.id, "reason": "Aufräumen"}, ctx)
    assert outcome.proposal_message is None
    assert json.loads(outcome.content)["error"] == "provider_action_unsupported"


@pytest.mark.parametrize("arguments", [
    {"account_id": "a", "reason": "x", "extra": 1},
    {"account_id": 5, "reason": "x"},
    {"reason": "x"},
])
async def test_propose_empty_trash_rejects_bad_arguments(store, arguments):  # noqa: F811
    from api.mail.agent_tools import TurnContext, execute_tool

    ctx = TurnContext("chat", None, date.today(), account_ids=[store.id])
    outcome = await execute_tool("propose_empty_trash", arguments, ctx)
    assert outcome.proposal_message is None
    assert json.loads(outcome.content) == {"error": "invalid_arguments"}


async def test_delete_tools_are_offered_only_where_the_account_supports_delete(store, fake_store, gmail):  # noqa: F811
    from api.mail.agent import _turn_scope_note
    from api.mail.agent_tools import TurnContext, tools_for_context

    async def offered(*account_ids):
        ctx = TurnContext("chat", None, date.today(), account_ids=list(account_ids))
        _, allowed = await _turn_scope_note(ctx)
        tools = {tool["function"]["name"]: tool["function"] for tool in tools_for_context(ctx, allowed)}
        return ("propose_empty_trash" in tools, "delete" in tools["propose_action"]["parameters"]["properties"]["kind"]["enum"])

    # The Studio connector account offers neither.
    assert await offered(store.id) == (False, False)
    limited = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    assert await offered(store.id, limited.id) == (False, False)
    assert await offered(gmail.id) == (True, True)
    outlook = await fake_store.create_account(provider="microsoft", auth_type="oauth2", email_address="out@example.org")
    assert await offered(store.id, limited.id, outlook.id) == (True, True)


@pytest.mark.parametrize("status", [None, 500, 503], ids=["lost-reply", "500", "503"])
async def test_graph_delete_card_reports_uncertain_post(store, fake_store, graph, monkeypatch, status):  # noqa: F811
    calls = http_router(monkeypatch, graph_delete_status=status)
    fake_store.messages["m"] = message(folder="TRASH")
    row = await proposals.create_proposal("chat", delete_proposal("m"))

    confirmed = await proposals.confirm(row.id, selected_ids=["m"], acknowledge="delete")

    assert confirmed.proposal_status == "partial"
    result = proposals.proposal_view(confirmed).result
    assert result.done == 0
    assert [(problem.code, problem.outcome) for problem in result.failed] == [
        ("delete_unconfirmed", "unconfirmed"),
    ]
    assert "m" in fake_store.messages
    assert calls == [("GET", "/v1.0/me/messages/12", None), ("POST", "/v1.0/me/messages/12/permanentDelete", None)]


@pytest.mark.parametrize("refusal", ["NO", "BAD"])
async def test_imap_refused_store_does_not_attempt_expunge(fake_imap, fake_store, refusal):
    server = fake_imap(list_lines=[r'(\Trash) "/" "Bin"'], store_refusal=refusal)
    fake_store.accounts["a"] = account()
    fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")

    with pytest.raises(ActionFailedError) as error:
        await apply_delete("m")

    assert type(error.value) is ActionFailedError
    assert "m" in fake_store.messages
    assert server.present and not server.deleted_flag
    assert server.destructive() == [r"UID STORE 12 +FLAGS (\Deleted)"]


@pytest.mark.parametrize("server_options,restored", [
    ({}, True),
    ({"recheck_generation": 8}, False),
    ({"refuse_rollback": True}, False),
])
async def test_imap_rechecks_and_clears_its_flag_after_a_lost_store_reply(
    fake_imap, fake_store, server_options, restored,
):
    server = fake_imap(list_lines=[r'(\Trash) "/" "Bin"'], lose_store_reply=True, **server_options)
    fake_store.accounts["a"] = account()
    fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")

    with pytest.raises(ActionFailedError) as error:
        await apply_delete("m")

    assert type(error.value) is (ActionFailedError if restored else ActionDeleteUnconfirmedError)
    assert "m" in fake_store.messages
    assert server.present and server.deleted_flag is (not restored)
    assert server.rests().count('SELECT "Bin"') == 2
    expected = [r"UID STORE 12 +FLAGS (\Deleted)"]
    if "recheck_generation" not in server_options:
        expected.append(r"UID STORE 12 -FLAGS (\Deleted)")
    assert server.destructive() == expected


@pytest.mark.parametrize("lost, generation, restored, retry", [
    ("command", 7, True, True),
    ("reply", 7, True, False),
    ("command", 8, False, False),
])
async def test_imap_recovers_lost_rollback_after_refused_expunge(
    fake_imap, fake_store, lost, generation, restored, retry,
):
    server = fake_imap(list_lines=[r'(\Trash) "/" "Bin"'], expunge_refusal="NO",
                       lose_rollback=lost, recheck_generation=generation)
    fake_store.accounts["a"] = account()
    fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")

    with pytest.raises(ActionFailedError) as error:
        await apply_delete("m")

    assert type(error.value) is (ActionFailedError if restored else ActionDeleteUnconfirmedError)
    assert "m" in fake_store.messages
    assert server.present and server.deleted_flag is (not restored)
    assert server.rests().count('SELECT "Bin"') == 2
    rollback = r"UID STORE 12 -FLAGS (\Deleted)"
    assert server.destructive() == [
        r"UID STORE 12 +FLAGS (\Deleted)", "UID EXPUNGE 12", *([rollback] * (1 + retry)),
    ]


@pytest.mark.parametrize("already_deleted", [False, True])
@pytest.mark.parametrize("refusal", ["NO", "BAD"])
async def test_imap_refused_expunge_preserves_original_flag(fake_imap, fake_store, already_deleted, refusal):
    server = fake_imap(list_lines=[r'(\Trash) "/" "Bin"'], expunge_refusal=refusal, already_deleted=already_deleted)
    fake_store.accounts["a"] = account()
    fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")

    with pytest.raises(ActionFailedError) as error:
        await apply_delete("m")

    assert type(error.value) is ActionFailedError
    assert "m" in fake_store.messages
    assert server.present and server.deleted_flag == already_deleted
    assert server.destructive() == (["UID EXPUNGE 12"] if already_deleted else [
        r"UID STORE 12 +FLAGS (\Deleted)", "UID EXPUNGE 12", r"UID STORE 12 -FLAGS (\Deleted)",
    ])


@pytest.mark.parametrize("server_options,expected", [
    ({"lost_searches": 1}, "done"),
    ({"lose_expunge_reply": True}, "done"),
    ({"lost_searches": 2}, "partial"),
    ({"lost_searches": 1, "recheck_generation": 8}, "partial"),
    ({"expunge_refusal": "NO", "refuse_rollback": True}, "partial"),
])
async def test_delete_card_reconciles_imap_before_reporting_result(
    store, fake_store, fake_imap, server_options, expected,  # noqa: F811
):
    server = fake_imap(list_lines=[r'(\Trash) "/" "Bin"'], **server_options)
    fake_store.accounts["a"] = account()
    fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")
    row = await proposals.create_proposal("chat", delete_proposal("m", kind="empty_trash"))

    confirmed = await proposals.confirm(row.id, selected_ids=["m"], acknowledge="empty_trash")

    assert confirmed.proposal_status == expected
    if server_options.get("refuse_rollback"):
        assert server.rests().count('SELECT "Bin"') == 2
        assert server.destructive().count(r"UID STORE 12 -FLAGS (\Deleted)") == 2
    else:
        assert 'EXAMINE "Bin"' in server.rests()
    assert server.destructive().count("UID EXPUNGE 12") == 1
    result = proposals.proposal_view(confirmed).result
    if expected == "done":
        assert result.done == 1 and not result.failed and "m" not in fake_store.messages
    else:
        assert result.done == 0 and "m" in fake_store.messages
        assert [(problem.code, problem.outcome) for problem in result.failed] == [
            ("delete_unconfirmed", "unconfirmed"),
        ]
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(row.id, selected_ids=["m"], acknowledge="empty_trash")
        assert server.destructive().count("UID EXPUNGE 12") == 1


@pytest.mark.parametrize("lost_command", ["STORE", "EXPUNGE"])
@pytest.mark.parametrize("reconnect_error", [
    netguard.ResolutionFailedError,
    netguard.BlockedAddressError,
    transport.MailHostNotAllowedError,
])
async def test_delete_card_keeps_imap_outcome_unconfirmed_when_reconnect_fails(
    store, fake_store, fake_imap, monkeypatch, lost_command, reconnect_error,  # noqa: F811
):
    server = fake_imap(list_lines=[r'(\Trash) "/" "Bin"'], lose_store_reply=lost_command == "STORE",
                       lose_expunge_reply=lost_command == "EXPUNGE")
    open_imap = Mock(wraps=transport.open_imap, side_effect=[DEFAULT, reconnect_error()])
    monkeypatch.setattr(transport, "open_imap", open_imap)
    fake_store.accounts["a"] = account()
    fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")
    row = await proposals.create_proposal("chat", delete_proposal("m"))

    confirmed = await proposals.confirm(row.id, selected_ids=["m"], acknowledge="delete")

    assert confirmed.proposal_status == "partial"
    result = proposals.proposal_view(confirmed).result
    assert result.done == 0 and "m" in fake_store.messages
    assert [(problem.code, problem.outcome) for problem in result.failed] == [
        ("delete_unconfirmed", "unconfirmed"),
    ]
    assert open_imap.call_count == 2
    expected = [r"UID STORE 12 +FLAGS (\Deleted)"]
    if lost_command == "EXPUNGE":
        expected.append("UID EXPUNGE 12")
    assert server.destructive() == expected


async def test_new_delete_card_reports_gone_after_an_unconfirmed_imap_expunge(store, fake_store, fake_imap):  # noqa: F811
    server = fake_imap(list_lines=[r'(\Trash) "/" "Bin"'], lost_searches=2)
    fake_store.accounts["a"] = account()
    fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")
    row = await proposals.create_proposal("chat", delete_proposal("m"))
    first = await proposals.confirm(row.id, selected_ids=["m"], acknowledge="delete")
    assert proposals.proposal_view(first).result.failed[0].code == "delete_unconfirmed"
    assert "m" in fake_store.messages and not server.present
    writes = server.destructive()
    recheck_start = len(server.rests())

    row = await proposals.create_proposal("chat", delete_proposal("m"))
    second = await proposals.confirm(row.id, selected_ids=["m"], acknowledge="delete")

    result = proposals.proposal_view(second).result
    assert result.done == 0 and [problem.code for problem in result.failed] == ["item_gone"]
    assert "UID SEARCH UID 12" in server.rests()[recheck_start:]
    assert server.destructive() == writes


async def test_imap_refuses_a_present_uid_with_a_different_message_id(fake_imap, fake_store):
    server = fake_imap(list_lines=[r'(\Trash) "/" "Bin"'], message_id_matches=False)
    fake_store.accounts["a"] = account()
    fake_store.messages["m"] = message(folder="TRASH", provider_uid="7:12")

    with pytest.raises(ActionFailedError) as error:
        await apply_delete("m")

    assert type(error.value) is ActionFailedError
    assert "m" in fake_store.messages and server.present
    assert server.destructive() == []


async def test_delete_keeps_a_concurrently_restored_index_row(fake_store, graph, monkeypatch):
    original = message(folder="TRASH")
    restored = original.model_copy(update={"folder": "INBOX", "provider_uid": "restored"})
    fake_store.messages["m"] = original

    async def delete(self, row):
        assert row.id == original.id and row.folder == "TRASH"
        fake_store.messages["m"] = restored

    monkeypatch.setattr(backends.GraphBackend, "delete_permanently", delete)
    await apply_delete("m")
    assert fake_store.messages["m"] == restored


async def test_old_gmail_delete_card_returns_conflict(store, fake_store, gmail, http, monkeypatch):  # noqa: F811
    fake_store.messages["m"] = message(folder="TRASH")
    row = await proposals.create_proposal("chat", delete_proposal("m"))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    app = FastAPI()
    app.include_router(router, prefix="/proposals")

    response = TestClient(app).post(f"/proposals/{row.id}/confirm",
                                    json={"selected_ids": ["m"], "acknowledge": "delete"})

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "provider_action_unsupported"
    assert "m" in fake_store.messages and not http


async def test_gmail_grant_hint_is_cached_and_db_failure_keeps_other_capabilities(monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    monkeypatch.setattr(action_capabilities, "_gmail_grant_hints", action_capabilities.OrderedDict())
    load = AsyncMock(side_effect=SQLAlchemyError)
    monkeypatch.setattr(service, "load_credentials", load)
    gmail_account = account("google", "oauth2")

    capabilities = await action_capabilities.for_account(gmail_account)
    assert capabilities.move and not capabilities.delete
    load.side_effect = None
    load.return_value = {"scope": providers.GMAIL_FULL_MAIL_SCOPE}
    assert (await action_capabilities.for_account(gmail_account)).delete
    assert (await action_capabilities.for_account(gmail_account)).delete
    assert load.await_count == 2

    load.return_value = {}
    with pytest.raises(HTTPException) as error:
        await action_capabilities.require_action(gmail_account, "delete")
    assert error.value.status_code == 409
