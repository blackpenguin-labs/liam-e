"""Permanent deletion of trash mail: provider wire contracts, index removal, proposal cards.

Deletion runs only through a confirmed proposal (never a direct route), refuses anything that is
not in the trash, and records no undo action: the index row goes only after the provider confirms.
"""

import json
from datetime import date
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from db.accessors import mail_message
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from fastapi import HTTPException

from api.mail import action_backends as backends, connectors, proposals, service, transport
from api.mail.actions import ActionFailedError, ActionUnsupportedError, apply_delete
from api.mail.seed_ids import seed_id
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
    connection.select.return_value = ("OK", [])
    connection.expunge.return_value = ("OK", [])
    connection.list.return_value = ("OK", [b'(\\HasNoChildren \\Archive) "/" "Archiv"', b'(\\Trash) "/" "Bin"'])
    connection.response.side_effect = lambda name: (name, [b"1 12 91"] if name == "COPYUID" else [b"7"])
    monkeypatch.setattr(transport, "open_imap", Mock(return_value=connection))
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"imap_host": "imap.example.test"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value=""))
    return connection


@pytest.fixture
def http(monkeypatch):
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        return httpx.Response(200, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(backends, "_headers", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value=""))
    return calls


def http_with_status(monkeypatch, status):
    client = httpx.AsyncClient
    monkeypatch.setattr(backends.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(lambda request: httpx.Response(status)), **kw))
    monkeypatch.setattr(backends, "_headers", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value=""))


# --- provider wire contracts -------------------------------------------------


async def test_gmail_delete_permanently_posts_messages_delete(http):
    await backends.backend_for(account("google", "oauth2")).delete_permanently(message(folder="TRASH"))
    assert http == [("POST", "/gmail/v1/users/me/messages/12/delete", None)]


async def test_gmail_delete_permanently_404_is_a_lookup_error(monkeypatch):
    http_with_status(monkeypatch, 404)
    with pytest.raises(LookupError):
        await backends.backend_for(account("google", "oauth2")).delete_permanently(message(folder="TRASH"))


async def test_graph_delete_permanently_posts_permanent_delete(http):
    await backends.backend_for(account("microsoft", "oauth2")).delete_permanently(message(folder="TRASH"))
    assert http == [("POST", "/v1.0/me/messages/12/permanentDelete", None)]


async def test_graph_delete_permanently_404_is_a_lookup_error(monkeypatch):
    http_with_status(monkeypatch, 404)
    with pytest.raises(LookupError):
        await backends.backend_for(account("microsoft", "oauth2")).delete_permanently(message(folder="TRASH"))


async def test_connector_delete_permanently_is_unsupported(http):
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account("gmail", connectors.CONNECTOR)).delete_permanently(message(folder="TRASH"))
    assert http == []


def _trash_search(deleted=b"12", confirm=b""):
    """UID answers for a trash mailbox: locate by Message-ID, DELETED set, post-expunge confirm."""
    def uid_command(command, *args):
        if command.upper() != "SEARCH":
            return ("OK", [])
        if "HEADER" in args:
            return ("OK", [b"12"])
        if "DELETED" in args:
            return ("OK", [deleted])
        return ("OK", [confirm])
    return uid_command


async def test_imap_delete_permanently_uses_uid_expunge_with_uidplus(imap):
    imap.uid.side_effect = _trash_search()
    await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    imap.select.assert_any_call('"Bin"')
    imap.uid.assert_any_call("STORE", "12", "+FLAGS", "(\\Deleted)")
    imap.uid.assert_any_call("EXPUNGE", "12")
    assert not imap.expunge.called
    imap.uid.assert_any_call("SEARCH", None, "UID", "12")


async def test_imap_delete_permanently_without_uidplus_expunges_only_the_flagged_message(imap):
    imap.capabilities = (b"IMAP4rev1",)
    imap.uid.side_effect = _trash_search()
    await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    imap.uid.assert_any_call("STORE", "12", "+FLAGS", "(\\Deleted)")
    imap.expunge.assert_called_once_with()
    assert not any(call.args[0] == "EXPUNGE" for call in imap.uid.call_args_list)


async def test_imap_delete_permanently_without_uidplus_refuses_a_shared_deleted_set(imap):
    imap.capabilities = (b"IMAP4rev1",)
    imap.uid.side_effect = _trash_search(deleted=b"12 13")
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))
    assert not any(call.args[0] == "STORE" for call in imap.uid.call_args_list)
    imap.expunge.assert_not_called()


async def test_imap_delete_permanently_requires_the_confirm_search(imap):
    imap.uid.side_effect = _trash_search(confirm=b"12")
    with pytest.raises(RuntimeError):
        await backends.backend_for(account()).delete_permanently(message(folder="TRASH", provider_uid="7:12"))


async def test_imap_delete_permanently_refuses_an_unlocatable_row(imap):
    with pytest.raises(ActionUnsupportedError):
        await backends.backend_for(account()).delete_permanently(message(folder="IMAP_DELETED"))
    imap.uid.assert_not_called()


# --- apply_delete: capability, trash-only refusal, index removal ---------------


@pytest.fixture
def google(fake_store):
    account_ = account("google", "oauth2")
    fake_store.accounts[account_.id] = account_
    return account_


async def test_apply_delete_calls_the_provider_and_removes_the_index_row(fake_store, google, http):
    fake_store.messages["m"] = message(folder="TRASH", labels_json='["TRASH"]')
    await fake_store.action_record(message_id="m", account_id="a", kind="trash", previous_json="{}")
    fake_store.insights["m"] = object()
    await apply_delete("m")
    assert http == [("POST", "/gmail/v1/users/me/messages/12/delete", None)]
    assert "m" not in fake_store.messages
    assert not fake_store.actions
    assert "m" not in fake_store.insights


@pytest.mark.parametrize("folder", ["INBOX", "ARCHIVE", "SPAM"])
async def test_apply_delete_refuses_mail_outside_the_trash(fake_store, google, http, folder):
    fake_store.messages["m"] = message(folder=folder)
    with pytest.raises(ActionUnsupportedError):
        await apply_delete("m")
    assert http == []
    assert "m" in fake_store.messages


async def test_apply_delete_missing_message_is_a_safe_404(fake_store, google, http):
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


async def test_apply_delete_on_a_seed_account_removes_only_the_index_row(fake_store, http):
    seed = account("google", "oauth2", id=seed_id("account", "privat"))
    fake_store.accounts[seed.id] = seed
    fake_store.messages["m"] = message(account_id=seed.id, folder="TRASH")
    await apply_delete("m")
    assert http == []
    assert "m" not in fake_store.messages


async def test_apply_delete_provider_404_keeps_the_index_row(fake_store, google, monkeypatch):
    http_with_status(monkeypatch, 404)
    fake_store.messages["m"] = message(folder="TRASH")
    with pytest.raises(HTTPException) as error:
        await apply_delete("m")
    assert error.value.status_code == 404
    assert error.value.detail["code"] == "message_not_found"
    assert "m" in fake_store.messages


async def test_apply_delete_provider_failure_keeps_the_index_row(fake_store, google, monkeypatch):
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
    account_ = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    for mid in ("t1", "t2"):
        fake_store.messages[mid] = MailMessage(id=mid, account_id=account_.id, folder="TRASH", provider_uid=mid)
    delete = AsyncMock()
    monkeypatch.setattr(proposals.actions, "apply_delete", delete)
    row = await proposals.create_proposal("chat", delete_proposal("t1", "t2"))
    card = proposals.proposal_view(row)
    assert card.kind == "delete" and card.irreversible
    confirmed = await proposals.confirm(row.id, selected_ids=["t1", "t2"])
    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "done"
    assert result.done == 2
    assert result.undo_action_ids == []
    assert delete.await_args_list == [call("t1"), call("t2")]


async def test_delete_card_confirm_removes_index_rows_end_to_end(store, fake_store, http):  # noqa: F811
    account_ = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    for mid in ("t1", "t2"):
        fake_store.messages[mid] = MailMessage(id=mid, account_id=account_.id, folder="TRASH", provider_uid=mid)
    row = await proposals.create_proposal("chat", delete_proposal("t1", "t2"))
    confirmed = await proposals.confirm(row.id, selected_ids=["t1", "t2"])
    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "done" and result.done == 2 and result.undo_action_ids == []
    assert not fake_store.messages
    assert sorted(path for _, path, _ in http) == ["/gmail/v1/users/me/messages/t1/delete", "/gmail/v1/users/me/messages/t2/delete"]


async def test_delete_card_refuses_mail_that_left_the_trash(store, fake_store, monkeypatch):  # noqa: F811
    account_ = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    fake_store.messages["inbox"] = MailMessage(id="inbox", account_id=account_.id, folder="INBOX", provider_uid="inBOX")
    delete = AsyncMock()
    monkeypatch.setattr(proposals.actions, "apply_delete", delete)
    row = await proposals.create_proposal("chat", delete_proposal("inbox"))
    confirmed = await proposals.confirm(row.id, selected_ids=["inbox"])
    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "failed"
    assert result.done == 0
    assert [problem.code for problem in result.failed] == ["item_gone"]
    delete.assert_not_awaited()


# --- agent tools ----------------------------------------------------------------


async def test_propose_action_delete_cards_only_trash_mail(store, fake_store):  # noqa: F811
    from api.mail.agent_tools import TurnContext, execute_tool

    account_ = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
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

    account_ = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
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


async def test_delete_tools_are_offered_only_where_the_account_supports_delete(store, fake_store):  # noqa: F811
    from api.mail.agent import _turn_scope_note
    from api.mail.agent_tools import TurnContext, tools_for_context

    ctx = TurnContext("chat", None, date.today(), account_ids=[store.id])
    _, allowed = await _turn_scope_note(ctx)
    tools = {tool["function"]["name"]: tool["function"] for tool in tools_for_context(ctx, allowed)}
    assert "propose_empty_trash" not in tools
    assert "delete" not in tools["propose_action"]["parameters"]["properties"]["kind"]["enum"]
    account_ = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    ctx.account_ids.append(account_.id)
    _, allowed = await _turn_scope_note(ctx)
    tools = {tool["function"]["name"]: tool["function"] for tool in tools_for_context(ctx, allowed)}
    assert "propose_empty_trash" in tools
    assert "delete" in tools["propose_action"]["parameters"]["properties"]["kind"]["enum"]
