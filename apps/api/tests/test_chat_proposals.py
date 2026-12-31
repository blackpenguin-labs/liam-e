"""Proposal confirmation is explicit, atomic and safe to expose."""

import asyncio
import json
import smtplib
import socket
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpcore
import httpx
import pytest
from db.models.chat_message import ChatMessage
from db.models.mail_message import MailMessage
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.mail import connectors, newsletters, proposals, service, transport
from api.mail.agent_tools import TurnContext, execute_tool
from api.mail.chat_schemas import to_message_out
from api.mail.connector_mailbox import encode
from api.mail.seed_ids import seed_id
from api.routers.api.v1.chat.proposals import router

pytestmark = pytest.mark.anyio


@pytest.fixture
async def store(fake_store, monkeypatch):
    rows = {}

    async def add(**kwargs):
        row = ChatMessage(**kwargs)
        rows[row.id] = row
        return row

    async def get(id):
        return rows.get(id)

    async def claim(id, **targets):
        row = rows.get(id)
        if row and row.proposal_status == "pending":
            row.proposal_status = "running"
            row.claimed_at = datetime.now(UTC)
            return row
        return None

    async def cancel(id):
        row = rows.get(id)
        if row and row.proposal_status == "pending":
            row.proposal_status = "cancelled"
            return row
        return None

    async def replace_card(card):
        for row in rows.values():
            if row.conversation_id == card.conversation_id and row.proposal_status == "pending":
                row.proposal_status = "cancelled"
        rows[card.id] = card
        return card

    async def checkpoint(id, claimed_at, result, *, initial=None):
        row = rows[id]
        if row.proposal_status != "running" or row.claimed_at != claimed_at:
            return False
        if initial:
            row.proposal_json = initial
        row.extras_json = json.dumps({**json.loads(row.extras_json or "{}"), "item_checkpoint": result})
        return True

    monkeypatch.setattr(proposals.message_access, "checkpoint_items", checkpoint)

    async def update(id, *, expected_statuses=None, expected_claimed_at=None, **kwargs):
        if expected_claimed_at and rows[id].claimed_at != expected_claimed_at:
            return None
        if expected_statuses and rows[id].proposal_status not in expected_statuses:
            return None
        for key, value in kwargs.items():
            setattr(rows[id], key, value)
        return rows[id]

    for name, fn in [("add_message", add), ("get_message", get), ("claim_proposal", claim), ("cancel_proposal", cancel), ("replace_with_proposal", replace_card), ("set_proposal", update)]:
        monkeypatch.setattr(proposals.message_access, name, fn)
    account = await fake_store.create_account(provider="gmail", auth_type=connectors.CONNECTOR, email_address="mira@example.org")
    return account


@pytest.fixture
def search_index(fake_store, monkeypatch):
    def matching(filters):
        return sorted(
            (row for row in fake_store.messages.values()
             if row.account_id in filters.account_ids and not row.unverified_connector
             and row.folder == filters.folder and filters.query.casefold() in row.subject.casefold()
             and (filters.sender_address is None or row.sender_address.lower() == filters.sender_address.lower())),
            key=lambda row: row.id,
        )

    async def preview(filters, *, limit):
        rows = matching(filters)
        return len(rows), rows[:limit]

    async def ids(filters, *, ids=None, session=None):
        return [row.id for row in matching(filters) if ids is None or row.id in ids]

    monkeypatch.setattr(proposals.mail_access, "proposal_search_preview", preview)
    monkeypatch.setattr(proposals.mail_access, "proposal_search_ids", ids)
    return ids


@pytest.mark.parametrize("fails", [False, True])
async def test_search_proposal_applies_confirmation_matches_in_batches(store, fake_store, search_index, monkeypatch, fails):
    await fake_store.save_state(account_id=store.id, connector_verified=True,
                                connector_cursor=encode(("named", "anchor", "proof"), ""))
    seed = seed_id("account", "privat")
    fake_store.accounts[seed] = store.model_copy(update={"id": seed, "email_address": "sample@example.org"})
    other = await fake_store.create_account(provider="imap", auth_type="imap_password", email_address="other@example.org")

    def add(id, **overrides):
        fields = {"account_id": store.id, "subject": "Monthly statement", "sender_address": "billing@example.org", **overrides}
        fake_store.messages[id] = MailMessage(id=id, provider_uid=id, **fields)

    for index in range(267):
        add(f"mail-{index:03}")
    add("seed-mail", account_id=seed)
    add("outside-mail", account_id=other.id)
    add("unverified-mail", unverified_connector=True)
    add("wrong-sender", sender_address="other@example.org")
    add("wrong-folder", folder="ARCHIVE")
    applied, batches = [], []

    async def match_ids(filters, *, ids=None):
        assert filters.account_ids == [store.id]
        if ids is not None:
            batches.append(len(ids))
            if fails and len(batches) == 2:
                raise RuntimeError("Index temporarily unavailable")
        return await search_index(filters, ids=ids)

    async def archive(id, kind):
        assert kind == "archive"
        applied.append(id)
        fake_store.messages[id].folder = "ARCHIVE"
        if len(applied) == 1:
            # One arrival after the confirmation snapshot and one change before its batch.
            add("during-run")
            fake_store.messages["mail-260"].subject = "Different subject"
        return SimpleNamespace(id=f"undo-{id}")

    monkeypatch.setattr(proposals.mail_access, "proposal_search_ids", match_ids)
    monkeypatch.setattr(proposals.actions, "apply_action", archive)
    turn = TurnContext("chat", None, date.today(), account_ids=[store.id, seed], context_id="live")
    outcome = await execute_tool("propose_action", {
        "kind": "archive", "search": {"query": "statement", "folder": "INBOX", "sender_address": "Billing@example.org"},
        "reason": "Archive monthly statements",
    }, turn)
    row = outcome.proposal_message
    assert row is not None and row.proposal_status == "pending", outcome.content
    card = proposals.proposal_view(row)
    assert card.search.match_count == json.loads(outcome.content)["match_count"] == 267
    assert len(card.items) == 5 and not applied
    assert not proposals.standing_approval_allowed(card)
    with pytest.raises(proposals.StandingApprovalRefused):
        await proposals.confirm(row.id, selected_ids=[], acknowledge="search", standing=True)

    fake_store.messages["mail-000"].folder = "ARCHIVE"
    fake_store.messages["mail-001"].subject = "Different subject"
    add("before-confirm")
    checkpoints = []
    set_proposal = proposals.message_access.set_proposal

    async def capture(id, **fields):
        updated = await set_proposal(id, **fields)
        if fields["proposal_status"] == "running":
            checkpoints.append(proposals.proposal_view(updated).result.search_progress.processed)
        return updated

    monkeypatch.setattr(proposals.message_access, "set_proposal", capture)
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    with TestClient(app) as client:
        path = f"/proposals/{row.id}/confirm"
        assert client.post(path, json={"selected_ids": [card.items[0].id]}).status_code == 422
        assert not applied
        confirmed = client.post(path, json={"selected_ids": [], "acknowledge": "search"})
        assert confirmed.status_code == 200
        assert client.post(path, json={"selected_ids": [], "acknowledge": "search"}).status_code == 409
    payload = confirmed.json()
    assert payload["proposal_status"] == ("partial" if fails else "done")
    assert payload["proposal"]["search"]["match_count"] == 267
    assert checkpoints == sorted(checkpoints)
    assert {0, 50, 100, 150, 200, 250, 266}.issubset(checkpoints)
    assert len(checkpoints) > len(applied)
    assert batches == [50, 50, 50, 50, 50, 16]
    result = payload["proposal"]["result"]
    assert result["search_progress"] == {"total": 266, "processed": 266, "skipped": 1}
    assert len(result["failed"]) == (50 if fails else 0)
    assert result["done"] == len(result["undo_action_ids"]) == len(set(applied)) == (215 if fails else 265)
    assert "before-confirm" in applied
    assert not ({"during-run", "mail-000", "mail-001", "mail-260", "seed-mail", "outside-mail",
                 "unverified-mail", "wrong-sender", "wrong-folder"} & set(applied))


@pytest.mark.parametrize("stored", ["current", "before", "previous", "later"])
async def test_search_card_previewed_with_another_matcher_asks_for_a_new_preview(store, fake_store, search_index, monkeypatch, stored):
    """A card stored before the wider matching names no matcher. A search finds other mail today
    than its preview counted, so confirming it fails and asking again previews the current search.
    This also covers a card with an explicit earlier or later matcher number."""
    await fake_store.save_state(account_id=store.id, connector_verified=True,
                                connector_cursor=encode(("named", "anchor", "proof"), ""))

    def add(id):
        fake_store.messages[id] = MailMessage(id=id, provider_uid=id, account_id=store.id, subject="Monthly statement")

    for index in range(3):
        add(f"mail-{index}")
    searched, applied = [], []

    async def capture_ids(filters, *, ids=None, session=None):
        searched.append(ids)
        return await search_index(filters, ids=ids)

    async def archive(id, kind):
        applied.append(id)
        return SimpleNamespace(id=f"undo-{id}")

    monkeypatch.setattr(proposals.mail_access, "proposal_search_ids", capture_ids)
    monkeypatch.setattr(proposals.actions, "apply_action", archive)
    turn = TurnContext("chat", None, date.today(), account_ids=[store.id], context_id="live")
    outcome = await execute_tool("propose_action", {"kind": "archive", "search": {"query": "statement", "folder": "INBOX"}}, turn)
    row = outcome.proposal_message
    assert row is not None and row.proposal_status == "pending", outcome.content
    current = proposals.mail_access.SEARCH_MATCHER
    card = json.loads(row.proposal_json)
    assert card["search"]["matcher"] == current
    if stored == "before":
        del card["search"]["matcher"]
    elif stored == "previous":
        card["search"]["matcher"] = 2
    elif stored == "later":
        card["search"]["matcher"] = current + 1
    row.proposal_json = json.dumps(card)
    assert proposals.proposal_view(row).search.matcher == {
        "current": current, "before": 1, "previous": 2, "later": current + 1,
    }[stored]
    # Mail the preview never counted: it arrived afterwards and matches the stored search.
    add("arrived-later")

    done = await proposals.confirm(row.id, selected_ids=[], acknowledge="search")

    result = proposals.proposal_view(done).result
    if stored == "current":
        # A card of the current matcher acts on what its search finds at confirmation, as the card says.
        assert done.proposal_status == "done" and result.done == 4 and not result.failed
        assert sorted(applied) == ["arrived-later", "mail-0", "mail-1", "mail-2"]
    else:
        assert done.proposal_status == "failed" and result.done == 0 and not result.undo_action_ids
        assert [(problem.id, problem.code) for problem in result.failed] == [(row.id, "search_failed")]
        assert result.search_progress.total == result.search_progress.processed == 0
        assert searched == [] and applied == []
        assert all(mail.folder == "INBOX" for mail in fake_store.messages.values())
    # The card is settled either way: a second click cannot run it.
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(row.id, selected_ids=[], acknowledge="search")
    assert len(applied) == (4 if stored == "current" else 0)
    # The number is a stored detail of the card, not part of the API schema.
    assert "matcher" not in proposals.ProposalSearch.model_json_schema()["properties"]


@pytest.mark.parametrize(("tool", "arguments"), [
    ("propose_action", {"kind": "delete"}),
    ("propose_action", {"kind": "empty_trash"}),
    ("propose_empty_trash", {}),
])
async def test_search_cannot_permanently_delete_or_empty_trash(store, monkeypatch, tool, arguments):
    preview = AsyncMock()
    monkeypatch.setattr(proposals.mail_access, "proposal_search_preview", preview)
    turn = TurnContext("chat", store.id, date.today(), account_ids=[store.id], context_id="live")
    outcome = await execute_tool(tool, {**arguments, "search": {"folder": "TRASH"}}, turn)
    assert json.loads(outcome.content)["error"] == "invalid_arguments"
    assert outcome.proposal_message is None
    preview.assert_not_awaited()


async def test_search_filing_keeps_the_destination_and_reports_uncommitted_batch(store, fake_store, search_index, monkeypatch):
    from db.accessors import mail_filing
    from db.models.mail_folder import MailFolder

    for index in range(126):
        id = f"receipt-{index:03}"
        fake_store.messages[id] = MailMessage(id=id, provider_uid=id, account_id=store.id, subject="Receipt")
    destination = MailFolder(name="Receipts", kind="label")
    create = AsyncMock(return_value=destination)
    assign = AsyncMock(side_effect=[RuntimeError("Could not file this batch"), None])
    monkeypatch.setattr(mail_filing, "create_and_assign", create)
    monkeypatch.setattr(mail_filing, "assign", assign)
    monkeypatch.setattr(mail_filing.user_preference, "lock", AsyncMock())
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    session = MagicMock(commit=AsyncMock())
    manager = MagicMock()
    manager.__aenter__.return_value = session
    monkeypatch.setattr(proposals, "get_session_maker", lambda: lambda: manager)

    async def set_in_session(current_session, id, **fields):
        assert current_session is session
        return await proposals.message_access.set_proposal(id, **fields)

    monkeypatch.setattr(proposals.message_access, "set_proposal_in_session", set_in_session)
    turn = TurnContext("chat", store.id, date.today(), account_ids=[store.id], context_id="live")
    outcome = await execute_tool("propose_filing", {
        "search": {"query": "receipt"}, "new_destination": {"name": destination.name, "kind": destination.kind},
        "reason": "File receipts",
    }, turn)
    row = outcome.proposal_message
    assert row is not None and row.proposal_status == "pending"
    assert proposals.proposal_view(row).search.match_count == 126
    create.assert_not_awaited()
    assign.assert_not_awaited()
    updated = await proposals.confirm(row.id, selected_ids=[], acknowledge="search")
    result = proposals.proposal_view(updated).result
    assert updated.proposal_status == "partial" and result.done == 76 and len(result.failed) == 50
    assert result.search_progress.processed == 126
    assert session.commit.await_count == 2
    create.assert_awaited_once()
    assert len(create.await_args.args[0]) == 50
    assert [len(call.args[0]) for call in assign.await_args_list] == [50, 26]
    assert all(call.kwargs["add_labels"] == [destination.id] for call in assign.await_args_list)


def draft(account):
    return proposals.Proposal(kind="send", reason="Antwort", items=[], draft=proposals.SendDraft(account_id=account.id, mode="new", to=["toni@example.org"], cc=[], subject="Hallo", body="Text", quote="", reply_to_message_id=None), irreversible=True, result=None)


def mail_proposal():
    return proposals.Proposal(kind="archive", reason="Aufräumen", items=[proposals.ProposalItem(id=str(i), kind="mail", title="Mail", subtitle="", count=None, unread=None, last_read_at=None, method=None) for i in range(3)], draft=None, irreversible=False, result=None)


@pytest.mark.parametrize("mode", ["transient", "persistent", "permission", "retry-after"])
async def test_gmail_bulk_archive_settles_quota_refusals(store, fake_store, search_index, monkeypatch, caplog, mode):
    from api.mail import action_backends, gmail_requests

    account = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    ids = [f"paper-{index:03}" for index in range(3 if mode == "permission" else 200)]
    for uid in ids:
        fake_store.messages[uid] = MailMessage(id=uid, provider_uid=uid, account_id=account.id,
                                               subject="Monthly statement", labels_json='["INBOX"]')
    elapsed = 10.0
    requests = []

    async def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    def handle(request):
        assert request.method == "POST" and request.url.path.endswith("/modify")
        uid = request.url.path.split("/")[-2]
        requests.append((uid, elapsed))
        assert json.loads(request.content)["removeLabelIds"] == ["INBOX"]
        if mode == "permission":
            return httpx.Response(403, json={"error": {"errors": [{"reason": "insufficientPermissions", "message": "Synthetic private detail"}]}})
        if mode == "retry-after":
            return httpx.Response(429, headers={"Retry-After": "120"})
        if (mode == "transient" and elapsed < 16) or (mode == "persistent" and len(requests) > 1):
            return httpx.Response(403, json={"error": {"errors": [{"reason": "userRateLimitExceeded"}]}})
        return httpx.Response(200, json={"id": uid, "labelIds": []})

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    monkeypatch.setattr(gmail_requests, "sleep", sleep)
    monkeypatch.setattr(gmail_requests, "monotonic", lambda: elapsed)
    monkeypatch.setattr(gmail_requests, "_cooldowns", {})
    monkeypatch.setattr(gmail_requests, "_next_request", {})
    turn = TurnContext("chat", None, date.today(), account_ids=[account.id], context_id="live")
    outcome = await execute_tool("propose_action", {
        "kind": "archive", "search": {"query": "statement", "folder": "INBOX"}, "reason": "Archive statements",
    }, turn)
    row = outcome.proposal_message
    assert row is not None and not requests
    with caplog.at_level("INFO", logger="httpx"):
        confirmed = await proposals.confirm(row.id, selected_ids=[], acknowledge="search")
    result = proposals.proposal_view(confirmed).result
    assert result.search_progress.processed == len(ids)
    assert "Synthetic private detail" not in caplog.text and ids[0] not in caplog.text
    if mode == "transient":
        assert confirmed.proposal_status == "done" and result.done == 200 and not result.failed
        assert [uid for uid, _ in requests] == [ids[0]] * 3 + ids
        assert [when for _, when in requests[:4]] == [10, 11, 13, 17]
        assert all(after - before >= 0.083 for (_, before), (_, after) in zip(requests, requests[1:]))
    elif mode == "persistent":
        assert confirmed.proposal_status == "partial" and result.done == 1
        assert [uid for uid, _ in requests] == ids[:1] + [ids[1]] * 7
        assert requests[-1][1] - requests[1][1] == pytest.approx(63)
        assert [(item.id, item.code, item.outcome) for item in result.failed] == [(uid, "provider_rate_limited", None) for uid in ids[1:]]
    elif mode == "retry-after":
        assert confirmed.proposal_status == "failed" and result.done == 0
        assert requests == [(ids[0], 10.0)]
        assert [(item.id, item.code) for item in result.failed] == [(uid, "provider_rate_limited") for uid in ids]
    else:
        assert confirmed.proposal_status == "failed" and result.done == 0
        assert [uid for uid, _ in requests] == ids
        assert [item.code for item in result.failed] == ["action_failed"] * len(ids)
        assert "reason=insufficientPermissions" in caplog.text
    if mode in {"transient", "persistent"}:
        assert "reason=userRateLimitExceeded" in caplog.text
    assert len(result.undo_action_ids) == result.done == len(fake_store.actions)
    assert [uid for uid in ids if fake_store.messages[uid].folder == "ARCHIVE"] == ids[:result.done]


async def test_new_proposal_cancels_previous_open_one(store):
    first = await proposals.create_proposal("chat", draft(store))
    second = await proposals.create_proposal("chat", draft(store))
    assert first.proposal_status == "cancelled"
    assert second.proposal_status == "pending"


async def test_confirm_executes_only_selected_items(store, monkeypatch):
    action = AsyncMock(return_value=SimpleNamespace(id="undo"))
    monkeypatch.setattr(proposals.actions, "apply_action", action)
    monkeypatch.setattr(proposals.mail_access, "get_message", AsyncMock(return_value=SimpleNamespace(id="1", folder="INBOX", unverified_connector=False)))
    row = await proposals.create_proposal("chat", mail_proposal())
    result = await proposals.confirm(row.id, selected_ids=["1"])
    action.assert_awaited_once_with("1", "archive")
    assert proposals.proposal_view(result).result.done == 1
    assert [i.selected for i in proposals.proposal_view(result).items] == [False, True, False]


async def test_revoked_context_confirm_is_rejected_and_cancel_allowed(store, monkeypatch):
    row = await proposals.create_proposal("chat", draft(store), context_id="revoked")
    monkeypatch.setattr(proposals.message_access, "claim_proposal", AsyncMock(return_value=None))
    monkeypatch.setattr(proposals, "context_access", SimpleNamespace(is_live=AsyncMock(return_value=False)), raising=False)
    send = AsyncMock()
    monkeypatch.setattr(proposals.send, "send_message", send)
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    client = TestClient(app)
    response = client.post(f"/proposals/{row.id}/confirm", json={"selected_ids": []})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "proposal_context_revoked"
    assert row.proposal_status == "pending"
    send.assert_not_awaited()
    assert client.post(f"/proposals/{row.id}/cancel").status_code == 200


@pytest.mark.parametrize(("kind", "action", "existing_name"), [
    ("folder", "confirm", None),
    ("label", "confirm", None),
    ("folder", "confirm", "tAXES"),
    ("label", "confirm", "taxes"),
    ("folder", "cancel", None),
])
async def test_named_filing_proposal(store, fake_store, monkeypatch, kind, action, existing_name):
    from datetime import date
    from db.accessors import mail_filing
    from db.models.mail_folder import MailFolder
    from api.mail.agent_tools import TurnContext, execute_tool

    for id in ("receipt", "invoice"):
        fake_store.messages[id] = MailMessage(id=id, account_id=store.id, provider_uid=id, subject=id.title())
    context = SimpleNamespace(account_scope_json=json.dumps({"account_ids": [store.id]}), revoked=False, conversation_id="chat")
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    monkeypatch.setattr(proposals.context_access, "get_context_in_session", AsyncMock(return_value=context))
    monkeypatch.setattr(mail_filing.user_preference, "lock", AsyncMock())
    assign = AsyncMock()
    monkeypatch.setattr(mail_filing, "assign", assign)
    existing = MailFolder(name=existing_name, kind=kind, color="plum") if existing_name else None
    session = MagicMock()
    session.scalars = AsyncMock(return_value=[existing] if existing else [])
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session_manager = MagicMock()
    session_manager.__aenter__.return_value = session
    open_session = MagicMock(return_value=session_manager)
    monkeypatch.setattr(proposals, "get_session_maker", lambda: open_session)

    turn = TurnContext("chat", None, date.today(), account_ids=[store.id], context_id="live")
    outcome = await execute_tool("propose_filing", {"message_ids": ["receipt", "invoice"],
        "new_destination": {"name": "  Taxes ", "kind": kind}, "reason": "File receipts"}, turn)
    row = outcome.proposal_message
    assert row is not None and row.proposal_status == "pending"
    card = to_message_out(row).proposal
    assert card.filing.new_destination.model_dump() == {"name": "Taxes", "kind": kind}
    assert [item.title for item in card.items] == ["Receipt", "Invoice"]
    open_session.assert_not_called()
    assign.assert_not_awaited()

    async def finish(current_session, proposal_id, *, proposal_json):
        assert current_session is session and proposal_id == row.id
        assert assign.await_count == 1
        row.proposal_json = proposal_json
        row.proposal_status = "done"
        return row

    claim = AsyncMock(side_effect=lambda _, proposal_id: row if proposal_id == row.id and row.proposal_status == "pending" else None)
    monkeypatch.setattr(proposals.message_access, "claim_proposal_in_session", claim)
    monkeypatch.setattr(proposals.message_access, "finish_proposal_in_session", finish)
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    client = TestClient(app)
    path = f"/proposals/{row.id}"
    selection = {"selected_ids": ["receipt"]}
    if action == "cancel":
        assert client.post(f"{path}/cancel").json()["proposal_status"] == "cancelled"
        assert client.post(f"{path}/confirm", json=selection).status_code == 409
        session.add.assert_not_called()
        assign.assert_not_awaited()
        return

    assert client.post(f"{path}/confirm", json={"selected_ids": ["outside"]}).status_code == 422
    assign.assert_not_awaited()
    response = client.post(f"{path}/confirm", json=selection)
    assert response.status_code == 200
    assert response.json()["proposal"]["result"]["done"] == 1
    if existing is None:
        session.add.assert_called_once()
        target = session.add.call_args.args[0]
        assert (target.name, target.kind) == ("Taxes", kind)
        session.flush.assert_awaited_once()
    else:
        session.add.assert_not_called()
        target = existing
    filing = {"folder_id": target.id} if kind == "folder" else {"add_labels": [target.id]}
    assign.assert_awaited_once_with(["receipt"], session=session, account_ids=[store.id], **filing)
    session.commit.assert_awaited_once()
    assert client.post(f"{path}/confirm", json=selection).status_code == 409
    assert assign.await_count == 1


@pytest.mark.parametrize("arguments", [
    {"new_destination": {"name": " ", "kind": "folder"}},
    {"new_destination": {"name": "Taxes", "kind": "provider_folder"}},
    {"new_destination": {"name": "Taxes", "kind": "label"}, "set_folder": True},
    {"new_destination": {"name": "Taxes", "kind": "folder"}, "add_labels": ["label"]},
])
async def test_invalid_named_filing_proposal_is_refused(store, fake_store, monkeypatch, arguments):
    from datetime import date
    from api.mail.agent_tools import TurnContext, execute_tool

    fake_store.messages["receipt"] = MailMessage(id="receipt", account_id=store.id, provider_uid="receipt")
    monkeypatch.setattr(proposals.context_access, "is_live", AsyncMock(return_value=True))
    turn = TurnContext("chat", None, date.today(), account_ids=[store.id], context_id="live")
    outcome = await execute_tool("propose_filing", {"message_ids": ["receipt"], **arguments}, turn)
    assert outcome.proposal_message is None
    assert json.loads(outcome.content) == {"error": "filing_invalid"}


async def test_confirm_twice_runs_once(store, monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(proposals.send, "send_message", send)
    row = await proposals.create_proposal("chat", draft(store))
    results = await asyncio.gather(*(proposals.confirm(row.id, selected_ids=[]) for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(r, proposals.ProposalStateError) for r in results) == 1
    assert sum(isinstance(r, ChatMessage) for r in results) == 1
    send.assert_awaited_once()


async def test_alias_and_current_id_on_new_and_existing_cards_have_one_target(store, fake_store, monkeypatch):
    from datetime import date
    from api.mail.agent_tools import TurnContext, execute_tool

    store.provider = "outlook"
    mail = MailMessage(id="current", account_id=store.id, provider_uid="item", connector_alias_ids=["former"])
    fake_store.messages[mail.id] = mail
    ids = ["former", mail.id]
    ctx = TurnContext("chat", None, date.today(), account_ids=[store.id])
    outcome = await execute_tool("propose_action", {"kind": "archive", "message_ids": ids}, ctx)
    card = proposals.proposal_view(outcome.proposal_message)
    assert [item.id for item in card.items] == [mail.id]

    # These items had different local IDs when the card was saved.
    card.items = [card.items[0].model_copy(update={"id": id}) for id in ids]
    saved = await proposals.create_proposal("chat", card)
    async def archive(id, kind):
        assert ((await fake_store.get_message(id)).id, kind, mail.folder) == (mail.id, "archive", "INBOX")
        mail.folder = "ARCHIVE"
        return SimpleNamespace(id="undo")
    action = AsyncMock(side_effect=archive)
    monkeypatch.setattr(proposals.actions, "apply_action", action)
    confirmed = await proposals.confirm(saved.id, selected_ids=ids)
    result = proposals.proposal_view(confirmed).result
    assert confirmed.proposal_status == "done" and result.done == 1 and result.undo_action_ids == ["undo"]
    action.assert_awaited_once()


async def test_confirm_skips_items_gone_since_proposal(store, monkeypatch):
    monkeypatch.setattr(proposals.actions, "apply_action", AsyncMock(return_value=SimpleNamespace(id="undo")))
    mails = [SimpleNamespace(id=str(i), folder=folder, unverified_connector=False) for i, folder in enumerate(["INBOX", "ARCHIVE", "INBOX"])]
    monkeypatch.setattr(proposals.mail_access, "get_message", AsyncMock(side_effect=mails))
    row = await proposals.create_proposal("chat", mail_proposal())
    await proposals.confirm(row.id, selected_ids=["0", "1", "2"])
    assert row.proposal_status == "partial"
    result = proposals.proposal_view(row).result
    assert result.done == 2
    assert [p.model_dump() for p in result.failed] == [{"id": "1", "code": "item_gone"}]


async def test_cancel_after_confirm_is_409(store, monkeypatch):
    monkeypatch.setattr(proposals.send, "send_message", AsyncMock())
    row = await proposals.create_proposal("chat", draft(store))
    await proposals.confirm(row.id, selected_ids=[])
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    response = TestClient(app).post(f"/proposals/{row.id}/cancel")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "proposal_not_pending"


async def test_confirm_sends_connector_without_credentials(store, monkeypatch):
    monkeypatch.setattr(service, "load_credentials", AsyncMock(side_effect=AssertionError("credentials loaded")))
    call = AsyncMock(return_value="sent")
    monkeypatch.setattr(connectors, "call_write_tool", call)
    row = await proposals.create_proposal("chat", draft(store))
    await proposals.confirm(row.id, selected_ids=[])
    assert row.proposal_status == "done"
    call.assert_awaited_once_with(store, "send_email", {"to": ["toni@example.org"], "subject": "Hallo", "body": "Text"})


@pytest.mark.parametrize("send_error,code", [
    (None, None),
    (smtplib.SMTPRecipientsRefused({}), "send_failed"),
    (smtplib.SMTPServerDisconnected(), "send_unconfirmed"),
    (TimeoutError(), "send_unconfirmed"),
])
async def test_confirm_smtp_outcome_despite_quit_failure(store, monkeypatch, send_error, code):
    store.provider = "imap"
    store.auth_type = "imap_password"
    server = MagicMock()
    server.send_message.side_effect = send_error
    server.quit.side_effect = OSError()
    monkeypatch.setattr(transport, "open_smtp", MagicMock(return_value=server))
    monkeypatch.setattr(transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={"smtp_host": "smtp.example.org"}))
    monkeypatch.setattr(service, "imap_password", AsyncMock(return_value="test-only"))

    row = await proposals.create_proposal("chat", draft(store))
    await proposals.confirm(row.id, selected_ids=[])

    assert row.proposal_status == ("done" if code is None else "failed")
    result = proposals.proposal_view(row).result
    assert result.done == (1 if code is None else 0)
    assert [problem.code for problem in result.failed] == ([code] if code else [])
    server.send_message.assert_called_once()
    server.quit.assert_called_once()


@pytest.mark.parametrize("provider,path", [
    ("google", "/messages/send"),
    ("microsoft", "/me/sendMail"),
])
@pytest.mark.parametrize("response,code", [
    (httpx.ReadTimeout, "send_unconfirmed"),
    (httpx.ReadError, "send_unconfirmed"),
    (504, "send_unconfirmed"),
    (403, "send_failed"),
    (httpx.ConnectError, "send_failed"),
])
async def test_confirm_http_send_outcome(store, monkeypatch, provider, path, response, code):
    store.provider = provider
    store.auth_type = "oauth2"
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))

    requests = []

    def handle(request):
        requests.append(request)
        if isinstance(response, int):
            return httpx.Response(response)
        raise response("synthetic transport error", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="https://mail.example.org")
    monkeypatch.setattr(proposals.send.httpx, "AsyncClient", lambda **kwargs: client)
    row = await proposals.create_proposal("chat", draft(store))
    await proposals.confirm(row.id, selected_ids=[])

    assert row.proposal_status == "failed"
    result = proposals.proposal_view(row).result
    assert result.done == 0
    assert [problem.code for problem in result.failed] == [code]
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(row.id, selected_ids=[])
    assert [(request.method, request.url.path) for request in requests] == [("POST", path)]


@pytest.mark.parametrize("error,code", [(transport.MailHostNotAllowedError("private"), "host_not_allowed"), (RuntimeError("secret-ish provider text"), "send_failed")])
async def test_send_errors_are_safe(store, monkeypatch, error, code):
    monkeypatch.setattr(proposals.send, "send_message", AsyncMock(side_effect=error))
    row = await proposals.create_proposal("chat", draft(store))
    await proposals.confirm(row.id, selected_ids=[])
    assert row.proposal_status == "failed"
    assert proposals.proposal_view(row).result.failed[0].code == code
    assert "secret-ish" not in row.proposal_json + to_message_out(row).model_dump_json()


async def test_legacy_draft_rows_read_as_send_proposals():
    for old, new in [("sent", "done"), ("pending", "cancelled"), ("failed", "failed"), ("cancelled", "cancelled")]:
        row = ChatMessage(conversation_id="chat", role="draft", draft_json=json.dumps({"account_id": "a", "to": [], "subject": "Hallo", "body": "Text", "status": old}))
        output = to_message_out(row)
        assert output.proposal.kind == "send"
        assert output.proposal.draft.mode == "new"
        assert output.proposal_status == new


@pytest.mark.parametrize("selection,code", [([], "selection_empty"), (["unknown"], "selection_invalid")])
async def test_invalid_selection_does_not_claim(store, selection, code):
    row = await proposals.create_proposal("chat", mail_proposal())
    with pytest.raises(proposals.ProposalSelectionError) as error:
        await proposals.confirm(row.id, selected_ids=selection)
    assert error.value.code == code
    assert row.proposal_status == "pending"


async def test_cancel_only_pending_and_unknown_is_not_found(store):
    row = await proposals.create_proposal("chat", draft(store))
    assert (await proposals.cancel(row.id)).proposal_status == "cancelled"
    with pytest.raises(proposals.ProposalStateError):
        await proposals.cancel(row.id)
    with pytest.raises(proposals.ProposalNotFoundError):
        await proposals.confirm("missing", selected_ids=[])


async def test_unsubscribe_results_and_manual_steps(store, monkeypatch):
    proposal = mail_proposal()
    proposal.kind = "unsubscribe"
    for item in proposal.items:
        item.kind = "sender"
        item.method = "link"
        item.target = "https://newsletter.example.org/leave"
    monkeypatch.setattr(proposals.newsletters, "sender_by_id", AsyncMock(return_value=SimpleNamespace(
        account_id=store.id, address="news@example.org", method="link", link="https://newsletter.example.org/leave")))
    outcomes = iter([
        SimpleNamespace(status="done"),
        SimpleNamespace(status="manual", link="https://newsletter.example.org/leave"),
        SimpleNamespace(status="failed", error_code="unsubscribe_failed"),
    ])

    async def archive_sender(account_id, address, archived):
        await archived("undo-1")

    monkeypatch.setattr(proposals.newsletters, "unsubscribe", AsyncMock(side_effect=outcomes))
    monkeypatch.setattr(proposals.newsletters, "archive_sender", archive_sender)
    row = await proposals.create_proposal("chat", proposal)
    await proposals.confirm(row.id, selected_ids=["0", "1", "2"])
    result = proposals.proposal_view(row).result
    assert row.proposal_status == "partial"
    assert result.done == 1
    assert result.manual[0].id == "1"
    assert result.failed[0].code == "unsubscribe_failed"
    assert result.undo_action_ids == ["undo-1"]


@pytest.mark.parametrize("old,new,changed", [
    ("mailto:old@example.org", "mailto:new@example.org", True),
    ("https://example.org/leave", "mailto:new@example.org", True),
    ("mailto:old@example.org", "mailto:old@example.org", False),
])
async def test_unsubscribe_binds_latest_sender_target(store, monkeypatch, old, new, changed):
    from db.accessors.mail_message import NewsletterRow

    latest = [old]
    async def rows(*, account_ids=None, chat_only=False, sender_address=None):
        return [NewsletterRow(store.id, "news@example.org", "News", len(latest), 0, None, f"<{latest[-1]}>", "", "[]")]

    monkeypatch.setattr(proposals.newsletters.mail_message, "newsletter_senders", rows)
    sender_id = f"{store.id}|news@example.org"
    sender = await proposals.newsletters.sender_by_id(sender_id)
    item = proposals.ProposalItem(id=sender_id, kind="sender", title="News", subtitle="", method=sender.method, target=sender.link)
    row = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="Alt", items=[item]))
    latest.append(new)
    send_call = AsyncMock()
    archive = AsyncMock(return_value=SimpleNamespace(id="undo"))
    monkeypatch.setattr(proposals.send, "send_message", send_call)
    monkeypatch.setattr(proposals.actions, "apply_action", archive)
    monkeypatch.setattr(proposals.newsletters.mail_message, "message_ids_from_sender", AsyncMock(return_value=["mail"]))
    await proposals.confirm(row.id, selected_ids=[sender_id])
    result = proposals.proposal_view(row).result
    if changed:
        assert [(f.id, f.code) for f in result.failed] == [(sender_id, "item_changed")]
        send_call.assert_not_awaited()
        archive.assert_not_awaited()
    else:
        assert result.done == 1
        send_call.assert_awaited_once()
        archive.assert_awaited_once()


async def test_unsubscribe_missing_stored_target_fails_closed(store, monkeypatch):
    sender = SimpleNamespace(account_id=store.id, method="mailto", link=None)
    monkeypatch.setattr(proposals.newsletters, "sender_by_id", AsyncMock(return_value=sender))
    unsubscribe = AsyncMock()
    monkeypatch.setattr(proposals.newsletters, "unsubscribe", unsubscribe)
    item = proposals.ProposalItem(id="sender", kind="sender", title="News", subtitle="", method="mailto")
    row = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="Alt", items=[item]))
    await proposals.confirm(row.id, selected_ids=[item.id])
    assert proposals.proposal_view(row).result.failed[0].code == "item_changed"
    unsubscribe.assert_not_awaited()


async def test_old_unsubscribe_card_without_usable_route_archives_nothing(store, monkeypatch):
    sender = SimpleNamespace(account_id=store.id, method="none", link=None)
    monkeypatch.setattr(proposals.newsletters, "sender_by_id", AsyncMock(return_value=sender))
    unsubscribe = AsyncMock()
    monkeypatch.setattr(proposals.newsletters, "unsubscribe", unsubscribe)
    item = proposals.ProposalItem(id="sender", kind="sender", title="News", subtitle="", method="none")
    row = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="Alt", items=[item]))
    await proposals.confirm(row.id, selected_ids=[item.id])
    assert proposals.proposal_view(row).result.failed[0].code == "item_changed"
    unsubscribe.assert_not_awaited()


async def test_unexpected_failure_never_leaves_running(store, monkeypatch):
    async def explode(*args):
        raise RuntimeError("private")
    monkeypatch.setattr(proposals, "_send", explode)
    row = await proposals.create_proposal("chat", draft(store))
    with pytest.raises(RuntimeError):
        await proposals.confirm(row.id, selected_ids=[])
    assert row.proposal_status == "failed"
    assert proposals.proposal_view(row).result.done == 0
    assert "private" not in row.proposal_json


async def test_send_replaces_body_and_preserves_quote(store, monkeypatch):
    proposal = draft(store)
    proposal.draft.quote = "> Original"
    proposal.draft.mode = "reply_all"
    proposal.draft.reply_to_message_id = "mail"
    original = SimpleNamespace(id="mail")
    monkeypatch.setattr(proposals.mail_access, "get_message", AsyncMock(return_value=original))
    send = AsyncMock()
    monkeypatch.setattr(proposals.send, "send_message", send)
    row = await proposals.create_proposal("chat", proposal)
    await proposals.confirm(row.id, selected_ids=[], body="Neue Antwort")
    assert send.call_args.kwargs["quoted"].plain(send.call_args.kwargs["body"]) == "Neue Antwort\n\n> Original"
    assert send.call_args.kwargs["reply_to"] is original
    assert send.call_args.kwargs["reply_all"] is True


async def test_draft_routes_are_gone():
    from api.main import create_app
    app = create_app()
    operations = {op.get("operationId") for path in app.openapi()["paths"].values() for op in path.values()}
    assert "chat_draft_confirm" not in operations
    assert "chat_draft_cancel" not in operations
    assert "chat_proposal_confirm" in operations


@pytest.mark.parametrize("kind", ["archive", "trash", "mark_read"])
@pytest.mark.parametrize("blocked", [False, True])
async def test_gmail_studio_tool_explains_why_no_proposal_is_created(store, fake_store, kind, blocked):
    from datetime import date
    from api.mail.agent_tools import TurnContext, execute_tool
    from api.mail.connector_mailbox import encode
    from db.models.mail_sync_state import MailSyncState

    if blocked:
        state = MailSyncState(account_id=store.id, connector_verified=True,
                              connector_cursor=encode(("named", "thread", "proof"), ""))
        binding, generation, _ = state.write_evidence()
        state.connector_write_evidence = f"{binding}:{generation}:blocked"
        fake_store.states[store.id] = state

    mail = MailMessage(id="target", account_id=store.id, provider_uid="indexed", is_read=False)
    fake_store.messages[mail.id] = mail
    ctx = TurnContext("chat", None, date.today(), account_ids=[store.id])
    outcome = await execute_tool("propose_action", {"kind": kind, "message_ids": [mail.id]}, ctx)
    assert outcome.proposal_message is None
    detail = json.loads(outcome.content)
    assert detail["error"] == ("provider_permission_missing" if blocked else "provider_action_unsupported")
    assert "Gmail" in detail["note"] and "Mistral Studio" in detail["note"]
    assert ("allow another attempt" if blocked else "unavailable") in detail["note"]


async def test_studio_scope_omits_unsupported_provider_tools(store, fake_store):
    from datetime import date
    from api.mail.agent import _turn_scope_note
    from api.mail.agent_tools import TurnContext, tools_for_context

    ctx = TurnContext("chat", None, date.today(), account_ids=[store.id])
    _, allowed = await _turn_scope_note(ctx)
    tools = {tool["function"]["name"]: tool["function"] for tool in tools_for_context(ctx, allowed)}
    assert "list_provider_labels" not in tools
    properties = tools["propose_action"]["parameters"]["properties"]
    assert not {"spam", "move", "label"}.intersection(properties["kind"]["enum"])
    assert not {"destination", "add_labels", "remove_labels"}.intersection(properties)
    assert "propose_filing" in tools

    account = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    ctx.account_ids.append(account.id)
    _, allowed = await _turn_scope_note(ctx)
    tools = {tool["function"]["name"]: tool["function"] for tool in tools_for_context(ctx, allowed)}
    assert "list_provider_labels" in tools
    assert {"spam", "move", "label"} <= set(tools["propose_action"]["parameters"]["properties"]["kind"]["enum"])


@pytest.mark.parametrize('mode', ['new', 'reply'])
@pytest.mark.parametrize('outcome', ['permission', 'unknown', 'confirmed'])
async def test_confirm_connector_send_requires_positive_receipt(store, fake_store, monkeypatch, mode, outcome):
    from api.mail import connector_mailbox

    proof = ('named', 'anchor', 'sent-proof')
    await fake_store.save_state(account_id=store.id, connector_verified=True, connector_cursor=connector_mailbox.encode(proof, '42'))
    original = MailMessage(id='original', account_id=store.id, provider_uid='original-provider', thread_id='thread')
    fake_store.messages[original.id] = original
    proposal = draft(store)
    proposal.draft.mode = mode
    if mode == 'reply':
        proposal.draft.reply_to_message_id = original.id
    receipt = {'id': 'new-copy', 'threadId': 'thread', 'labelIds': ['SENT']}
    response_text = {
        'permission': 'Insufficient authentication scopes. Permission denied. Synthetic private detail.',
        'unknown': '{}',
        'confirmed': json.dumps(receipt),
    }
    payload = {'content': [{'type': 'text', 'text': response_text[outcome]}]}
    writes = []

    async def dispatch(path, request):
        assert path.endswith('?credentials_name=named')
        if '/get_thread/' in path:
            return {'content': [{'text': json.dumps({'id': 'anchor', 'messages': [{'id': 'sent-proof', 'sender': store.email_address, 'labelIds': ['SENT']}]})}]}
        assert '/send_email/' in path
        writes.append(request['arguments'])
        return payload

    monkeypatch.setattr(connectors, '_post', dispatch)
    row = await proposals.create_proposal('chat', proposal)
    await proposals.confirm(row.id, selected_ids=[])
    assert len(writes) == 1
    assert writes[0].get('replyToMessageId') == (original.provider_uid if mode == 'reply' else None)
    confirmed = outcome == 'confirmed'
    assert row.proposal_status == ('done' if confirmed else 'failed')
    result = proposals.proposal_view(row).result
    assert result.done == int(confirmed)
    expected = {'permission': ['provider_permission_missing'], 'unknown': ['send_unconfirmed'], 'confirmed': []}
    assert [problem.code for problem in result.failed] == expected[outcome]
    assert 'Synthetic private detail' not in row.proposal_json


@pytest.mark.parametrize("arguments", [
    {"kind": "move", "message_ids": ["m"]},
    {"kind": "move", "message_ids": ["m"], "destination": ["Projects"]},
    {"kind": "spam", "message_ids": "m"},
    {"kind": "restore", "message_ids": [{}]},
    {"kind": "mark_unread", "message_ids": ["m"], "confirmed": True},
    {"kind": "label", "message_ids": ["m"], "add_labels": ["Projects"], "remove_labels": ["Projects"]},
    {"kind": "label", "message_ids": ["m"], "remove_labels": {"name": "Projects"}},
    {"kind": "label", "message_ids": ["m"]},
])
async def test_provider_proposal_rejects_bad_tool_arguments(store, fake_store, monkeypatch, arguments):
    from datetime import date
    from api.mail.agent_tools import TurnContext, execute_tool

    get_message = AsyncMock()
    monkeypatch.setattr(proposals.mail_access, "get_message", get_message)
    ctx = TurnContext("chat", None, date.today(), account_ids=[store.id])
    outcome = await execute_tool("propose_action", arguments, ctx)
    assert outcome.proposal_message is None
    assert json.loads(outcome.content) == {"error": "invalid_arguments"}
    get_message.assert_not_awaited()


@pytest.mark.parametrize("kind,folder,before,extra,after", [
    ("spam", "INBOX", {"INBOX"}, {}, {"SPAM"}),
    ("mark_unread", "INBOX", {"INBOX"}, {}, {"INBOX", "UNREAD"}),
    ("restore", "ARCHIVE", {"ProjectsId"}, {}, {"ProjectsId", "INBOX"}),
    ("move", "INBOX", {"INBOX", "KeepId"}, {"destination": "Projects"}, {"ProjectsId", "KeepId"}),
    ("label", "INBOX", {"INBOX", "KeepId"}, {"add_labels": ["Projects"], "remove_labels": ["Keep"]},
     {"INBOX", "ProjectsId"}),
])
async def test_provider_proposal_confirm_and_undo(store, fake_store, monkeypatch, kind, folder, before, extra, after):
    from datetime import UTC, date, datetime
    import httpx
    import respx
    from api.mail import action_backends, actions, providers
    from api.mail.agent_tools import TurnContext, execute_tool

    account = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    native = MailMessage(id="m", account_id=account.id, folder=folder, is_read=True,
                         provider_uid="gmail-message", labels_json=json.dumps(sorted(before)))
    studio = MailMessage(id="s", account_id=store.id, folder=folder, is_read=True, provider_uid="studio-message")
    fake_store.messages.update({native.id: native, studio.id: studio})
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    ctx = TurnContext("chat", None, date.today(), account_ids=[account.id, store.id])
    current = set(before)

    def modify(request):
        change = json.loads(request.content)
        current.update(change["addLabelIds"])
        current.difference_update(change["removeLabelIds"])
        return httpx.Response(200, json={"labelIds": sorted(current)})

    with respx.mock(base_url=providers.GMAIL_API, assert_all_called=False) as gmail:
        gmail.get("/labels").respond(json={"labels": [
            {"id": "ProjectsId", "name": "Projects", "type": "user"},
            {"id": "KeepId", "name": "Keep", "type": "user"},
            {"id": "INBOX", "name": "INBOX", "type": "system"},
        ]})
        gmail.get("/messages/gmail-message", params={"format": "minimal"}).mock(
            side_effect=lambda _: httpx.Response(200, json={"labelIds": sorted(current)}))
        write = gmail.post("/messages/gmail-message/modify").mock(side_effect=modify)
        statuses = json.loads((await execute_tool("list_accounts", {}, ctx)).content)
        capabilities = {row["id"]: row["action_capabilities"] for row in statuses}
        assert all(capabilities[account.id][name] for name in ("spam", "move", "label", "restore", "mark_unread"))
        assert not any(capabilities[store.id][name] for name in ("spam", "move", "label"))
        assert json.loads((await execute_tool("list_provider_labels", {"account_id": store.id}, ctx)).content) == {
            "error": "provider_action_unsupported"}
        assert not gmail.calls
        if extra:
            listed = await execute_tool("list_provider_labels", {"account_id": account.id}, ctx)
            assert json.loads(listed.content) == {"untrusted_labels": ["Projects", "Keep"]}
        arguments = {"kind": kind, "message_ids": [native.id, studio.id], **extra}
        outcome = await execute_tool("propose_action", arguments, ctx)
        row = outcome.proposal_message
        assert row is not None
        card = proposals.proposal_view(row)
        assert [item.id for item in card.items] == [native.id]
        assert account.email_address in card.items[0].subtitle
        assert card.excluded_accounts == [store.email_address]
        assert not write.called and not fake_store.actions

        with pytest.raises(proposals.ProposalSelectionError):
            await proposals.confirm(row.id, selected_ids=[native.id, studio.id])
        assert not write.called
        confirmed = await proposals.confirm(row.id, selected_ids=[native.id])
        card = proposals.proposal_view(confirmed)
        assert confirmed.proposal_status == "done"
        assert current == after
        assert set(json.loads(native.labels_json)) == after
        assert write.call_count == 1
        if extra:
            current.add("OtherId")  # A change made independently after confirmation.
        undo = await actions.undo_actions(card.result.undo_action_ids, now=datetime.now(UTC))
        assert undo.restored == card.result.undo_action_ids
        assert write.call_count == 2
        assert current == (before | {"OtherId"} if extra else before)


async def test_provider_label_proposal_rejects_unknown_labels_and_checks_bound_name_at_confirm(
    store, fake_store, monkeypatch,
):
    from datetime import date
    from api.mail import action_backends, actions
    from api.mail.agent_tools import TurnContext, execute_tool

    account = await fake_store.create_account(provider="google", auth_type="oauth2", email_address="work@example.org")
    fake_store.messages["m"] = MailMessage(id="m", account_id=account.id, provider_uid="gmail-message")
    live = AsyncMock(return_value={"LabelId": "Projects"})
    monkeypatch.setattr(action_backends.LabelBackend, "list_user_labels", live)
    write = AsyncMock()
    monkeypatch.setattr(actions, "apply_provider_labels", write)
    ctx = TurnContext("chat", None, date.today(), account_ids=[account.id])
    arguments = {"kind": "label", "message_ids": ["m"], "add_labels": ["Projects"]}
    rejected = await execute_tool("propose_action", {**arguments, "add_labels": ["Invented"]}, ctx)
    assert rejected.proposal_message is None
    assert json.loads(rejected.content)["error"] == "provider_label_not_found"

    outcome = await execute_tool("propose_action", arguments, ctx)
    live.return_value = {"LabelId": "Renamed", "OtherId": "Projects"}
    confirmed = await proposals.confirm(outcome.proposal_message.id, selected_ids=["m"])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "provider_label_changed"
    write.assert_not_awaited()


@pytest.mark.parametrize("error", [newsletters.send.SendUnconfirmed, newsletters.write_result.WriteUnconfirmed])
async def test_confirm_mailto_unknown_send_outcome_stays_pending(store, fake_store, monkeypatch, error):
    address = "weekly@example.org"
    target = "mailto:leave@example.org"
    sender_id = f"{store.id}|{address}"
    sender = newsletters.NewsletterSender(sender_id, store.id, address, "Weekly", 1, 0, None, "mailto", target)
    monkeypatch.setattr(newsletters, "sender_by_id", AsyncMock(return_value=sender))
    send = AsyncMock(side_effect=error())
    monkeypatch.setattr(newsletters.send, "send_message", send)
    archive = AsyncMock()
    monkeypatch.setattr(newsletters, "archive_sender", archive)
    item = proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="", method="mailto", target=target)
    card = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="", items=[item]))
    stored = await proposals.confirm(card.id, selected_ids=[sender_id])
    attempt, = fake_store.attempts.values()
    # The only item of the card has an unknown outcome: the stored card and its item say so.
    result = proposals.proposal_view(stored).result
    problem, = result.failed
    assert (problem.code, problem.outcome) == ("interrupted", "unconfirmed")
    assert (stored.proposal_status, attempt.outcome) == ("partial", "pending")
    assert result.done == 0 and not result.manual and not result.undo_action_ids
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(card.id, selected_ids=[sender_id])
    assert len(fake_store.attempts) == 1
    send.assert_awaited_once()
    archive.assert_not_awaited()


@pytest.mark.parametrize("provider", ["google", "microsoft"])
async def test_confirm_mailto_lost_send_answer_with_shutdown_error_is_unconfirmed(fake_store, store, monkeypatch, provider):
    """The submit answer is lost and the client then fails to close: still an unknown outcome."""
    import httpx

    from api.mail import newsletters, service

    class FailingShutdown(httpx.MockTransport):
        closes = 0

        async def aclose(self):
            self.closes += 1
            raise RuntimeError("shutdown failed")

    def lose_answer(request):
        raise httpx.ReadTimeout("no status line")

    transport = FailingShutdown(lose_answer)
    client = httpx.AsyncClient(transport=transport, base_url="https://mail.example.org")
    monkeypatch.setattr(newsletters.send.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value="test-only"))
    account = await fake_store.create_account(provider=provider, auth_type="oauth2", email_address="work@example.org")
    address = "weekly@example.org"
    target = "mailto:leave@example.org"
    sender_id = f"{account.id}|{address}"
    sender = newsletters.NewsletterSender(sender_id, account.id, address, "Weekly", 1, 0, None, "mailto", target)
    monkeypatch.setattr(newsletters, "sender_by_id", AsyncMock(return_value=sender))
    archive = AsyncMock()
    monkeypatch.setattr(newsletters.actions, "apply_action", archive)
    item = proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="", method="mailto", target=target)
    card = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="", items=[item]))
    stored = await proposals.confirm(card.id, selected_ids=[sender_id])
    assert transport.closes == 1
    attempt, = fake_store.attempts.values()
    problem, = proposals.proposal_view(stored).result.failed
    assert (problem.code, problem.outcome) == ("interrupted", "unconfirmed")
    assert (stored.proposal_status, attempt.outcome) == ("partial", "pending")
    archive.assert_not_awaited()


@pytest.mark.parametrize("method,failed", [("link", False), ("mailto", False), ("mailto", True)])
async def test_confirm_records_one_attempt_and_defers_manual_archive(store, fake_store, monkeypatch, caplog, method, failed):
    from api.mail import newsletters

    address = "weekly@example.org"
    target = "https://example.org/leave" if method == "link" else "mailto:leave@example.org"
    sender_id = f"{store.id}|{address}"
    sender = newsletters.NewsletterSender(sender_id, store.id, address, "Weekly", 1, 0, None, method, target)
    monkeypatch.setattr(newsletters, "sender_by_id", AsyncMock(return_value=sender))
    send = AsyncMock(side_effect=OSError(address) if failed else None)
    monkeypatch.setattr(newsletters.send, "send_message", send)
    ids = AsyncMock(return_value=["inbox"])
    archive = AsyncMock(return_value=SimpleNamespace(id="undo"))
    monkeypatch.setattr(newsletters.mail_message, "message_ids_from_sender", ids)
    monkeypatch.setattr(newsletters.actions, "apply_action", archive)
    item = proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="", method=method, target=target)
    card = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="", items=[item]))
    assert not fake_store.attempts and card.proposal_status == "pending"
    send.assert_not_awaited()
    archive.assert_not_awaited()
    await proposals.confirm(card.id, selected_ids=[sender_id])
    attempt, = fake_store.attempts.values()
    assert (attempt.account_id, attempt.sender_address, attempt.method) == (store.id, address, method)
    result = proposals.proposal_view(card).result
    if failed:
        assert attempt.outcome == "failed" and result.failed[0].code == "unsubscribe_send_failed"
        assert "unsubscribe_mailto_send_failed provider=connector error=OSError" in caplog.messages
        assert address not in caplog.text and target not in caplog.text
        archive.assert_not_awaited()
        return
    if method == "link":
        send.assert_not_awaited()
        ids.assert_not_awaited()
        archive.assert_not_awaited()
        assert attempt.outcome == "manual" and result.done == 0 and not result.undo_action_ids
        assert result.manual == [proposals.ManualStep(id=sender_id, link=target, attempt_id=attempt.id)]
        async def claim_link(message, attempt_id, account_id, sender_address, completed_json):
            message.proposal_status = "running"
            fake_store.attempts[attempt_id].outcome = "done"
            message.proposal_json = completed_json
            return message

        claim = AsyncMock(side_effect=claim_link)
        monkeypatch.setattr(proposals.message_access, "claim_manual_unsubscribe", claim)
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(card.id, selected_ids=[], manual_attempt_id="different")
        claim.assert_not_awaited()
        archive.assert_not_awaited()
        await proposals.confirm(card.id, selected_ids=[], manual_attempt_id=attempt.id)
        assert claim.await_args.args[:4] == (card, attempt.id, store.id, address)
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(card.id, selected_ids=[], manual_attempt_id=attempt.id)
        result = proposals.proposal_view(card).result
    else:
        send.assert_awaited_once()
        assert attempt.outcome == "done"
    assert attempt.outcome == "done" and result.done == 1 and not result.manual and result.undo_action_ids == ["undo"]
    assert len(fake_store.attempts) == 1
    archive.assert_awaited_once_with("inbox", "archive")


@pytest.mark.parametrize("reply,code,receipt", [
    pytest.param(socket.gaierror, "unsubscribe_unreachable", "failed", id="dns-lookup-failed"),
    pytest.param("0.0.0.0", "unsubscribe_blocked", "failed", id="dns-non-public"),
    (httpcore.ConnectError, "unsubscribe_unreachable", "failed"),
    (httpcore.ConnectTimeout, "unsubscribe_unreachable", "failed"),
    (httpcore.ReadTimeout, "interrupted", "pending"),
    (httpcore.RemoteProtocolError, "interrupted", "pending"),
    (400, "unsubscribe_rejected", "failed"),
    (408, "interrupted", "pending"),
    (429, "unsubscribe_rejected", "failed"),
    (500, "interrupted", "pending"),
    (503, "interrupted", "pending"),
    (599, "interrupted", "pending"),
])
async def test_one_click_unsubscribe_records_post_outcome(store, fake_store, monkeypatch, caplog, reply, code, receipt):
    newsletters = proposals.newsletters
    address = "weekly@example.org"
    sender_id = f"{store.id}|{address}"
    host = "unsubscribe.example.net"
    target = f"https://{host}/leave"
    message = MailMessage(id="carrying-mail", account_id=store.id, provider_uid="newsletter")
    fake_store.messages[message.id] = message
    sender = newsletters.NewsletterSender(
        sender_id, store.id, address, "Weekly", 1, 0, None, "one_click", target, message_id=message.id,
    )
    monkeypatch.setattr(newsletters, "sender_by_id", AsyncMock(return_value=sender))
    proof = newsletters.dkimcheck.OneClickProof(target, "List-Unsubscribe=One-Click")
    monkeypatch.setattr(newsletters, "_verified_one_click", AsyncMock(return_value=(proof, None)))
    ip = reply if isinstance(reply, str) else "8.8.8.8"
    resolve = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))])
    if reply is socket.gaierror:
        resolve.side_effect = socket.gaierror(socket.EAI_AGAIN, target)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    caplog.set_level("DEBUG")
    archive = AsyncMock()
    monkeypatch.setattr(newsletters, "archive_sender", archive)

    stream = AsyncMock(spec=httpcore.AsyncNetworkStream)
    stream.start_tls.return_value = stream
    stream.get_extra_info.return_value = None
    dial = AsyncMock(return_value=stream)
    dns_refused = reply is socket.gaierror or isinstance(reply, str)
    if dns_refused:
        dial.side_effect = AssertionError("A refused DNS result must not reach the network")
    elif isinstance(reply, int):
        stream.read.return_value = f"HTTP/1.1 {reply} Test\r\nContent-Length: 0\r\n\r\n".encode()
    elif reply in (httpcore.ConnectError, httpcore.ConnectTimeout):
        dial.side_effect = reply()
    else:
        stream.read.side_effect = reply()
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", dial)

    item = proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="",
                                  method="one_click", target=target, message_id=message.id)
    card = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="", items=[item]))
    await proposals.confirm(card.id, selected_ids=[sender_id])
    stored = await proposals.message_access.get_message(card.id)
    assert stored.proposal_status == ("partial" if receipt == "pending" else "failed")
    result = proposals.proposal_view(stored).result
    assert result.done == 0 and not result.manual and not result.undo_action_ids
    problem, = result.failed
    assert (problem.code, problem.outcome) == (code, "unconfirmed" if receipt == "pending" else None)
    persisted_result = json.loads(stored.proposal_json)["result"]
    assert persisted_result["failed"] == [problem.model_dump()]
    for destination in (target, host, ip):
        assert destination not in caplog.text
        assert destination not in json.dumps(persisted_result)
    attempt, = fake_store.attempts.values()
    assert attempt.outcome == receipt
    if dial.side_effect:
        stream.write.assert_not_awaited()
    else:
        assert stream.write.await_args_list[0].args[0].startswith(b"POST /leave HTTP/1.1\r\n")
    archive.assert_not_awaited()
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(card.id, selected_ids=[sender_id])
    resolve.assert_awaited_once_with(host, None, type=socket.SOCK_STREAM)
    if dns_refused:
        dial.assert_not_awaited()
    else:
        dial.assert_awaited_once()


@pytest.mark.parametrize("failure", ["route", "message", "unconfirmed", "receipt", "lost_receipt_reply", "unwritable_receipt"])
async def test_unsubscribe_distinguishes_preflight_failure_and_confirmed_delivery(
        store, fake_store, monkeypatch, caplog, failure):
    newsletters = proposals.newsletters
    address = "weekly@example.org"
    sender_id = f"{store.id}|{address}"
    method = "one_click" if failure == "message" else "mailto"
    target = "https://example.org/leave" if method == "one_click" else "mailto:leave@example.org"
    message_id = "carrying-mail" if method == "one_click" else None
    sender = newsletters.NewsletterSender(sender_id, store.id, address, "Weekly", 1, 0, None, method, target)
    sender.message_id = message_id
    resolve = AsyncMock(return_value=sender, side_effect=OSError() if failure == "route" else None)
    monkeypatch.setattr(newsletters, "sender_by_id", resolve)
    send, post, archive = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(newsletters.send, "send_message", send)
    monkeypatch.setattr(newsletters.netguard, "safe_https_post", post)
    monkeypatch.setattr(newsletters, "archive_sender", archive)
    if failure == "message":
        monkeypatch.setattr(newsletters.mail_message, "get_message", AsyncMock(side_effect=OSError()))
    if failure == "unconfirmed":
        monkeypatch.setattr(newsletters, "unsubscribe", AsyncMock(side_effect=OSError()))
    finish = proposals.attempts.finish
    writes = []

    async def write(attempt_id, status):
        writes.append((attempt_id, status))
        if failure == "unwritable_receipt" or (failure == "receipt" and len(writes) == 1):
            raise OSError()
        if fake_store.attempts[attempt_id].outcome == "pending":
            await finish(attempt_id, status)
        if failure == "lost_receipt_reply":
            raise OSError()

    monkeypatch.setattr(proposals.attempts, "finish", write)
    item = proposals.ProposalItem(id=sender_id, kind="sender", title="Weekly", subtitle="",
                                  method=method, target=target, message_id=message_id)
    card = await proposals.create_proposal("chat", proposals.Proposal(kind="unsubscribe", reason="", items=[item]))
    await proposals.confirm(card.id, selected_ids=[sender_id])
    attempt, = fake_store.attempts.values()
    result = proposals.proposal_view(card).result
    if failure in ("route", "message", "unconfirmed"):
        assert card.proposal_status == ("partial" if failure == "unconfirmed" else "failed")
        assert result.failed[0].outcome == ("unconfirmed" if failure == "unconfirmed" else None)
        assert attempt.outcome == ("pending" if failure == "unconfirmed" else "failed")
        assert result.failed[0].code == {
            "route": "unsubscribe_failed", "message": "unsubscribe_unverified", "unconfirmed": "interrupted",
        }[failure]
        send.assert_not_awaited()
        archive.assert_not_awaited()
    else:
        assert (card.proposal_status, result.done, result.failed) == ("done", 1, [])
        assert attempt.outcome == ("pending" if failure == "unwritable_receipt" else "done")
        assert writes == [(attempt.id, "done")] * 2
        send.assert_awaited_once()
        archive.assert_awaited_once()
    warnings = {
        "route": ["unsubscribe_card_resolve_failed"],
        "message": ["unsubscribe_preflight_failed"],
        "unconfirmed": ["unsubscribe_card_dispatch_unconfirmed"],
        "receipt": ["unsubscribe_receipt_failed"],
        "lost_receipt_reply": ["unsubscribe_receipt_failed", "unsubscribe_receipt_retry_failed"],
        "unwritable_receipt": ["unsubscribe_receipt_failed", "unsubscribe_receipt_retry_failed"],
    }[failure]
    assert caplog.messages == [f"{step} provider=connector error=OSError" for step in warnings]
    post.assert_not_awaited()
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(card.id, selected_ids=[sender_id])


@pytest.mark.parametrize("kind", ["archive", "trash"])
async def test_sender_search_requires_an_exact_selection_and_keeps_undo(store, fake_store, monkeypatch, kind):
    await fake_store.save_state(account_id=store.id, connector_verified=True,
                                connector_cursor=encode(("named", "anchor", "proof"), ""))
    bulk, other = "bulk@example.org", "other@example.org"
    for i in range(61):
        fake_store.messages[str(i)] = MailMessage(id=str(i), account_id=store.id, provider_uid=str(i),
                                                   sender_address=bulk if i < 60 else other)

    async def preview(filters, *, limit):
        assert filters.is_read is False and filters.sender_addresses == (bulk, other)
        return {bulk: 60, other: 1}, list(fake_store.messages.values())[:limit]

    async def current(filters, *, ids=None):
        assert filters.sender_addresses == (bulk,) and filters.created_before is not None
        return [id for id, row in fake_store.messages.items() if row.sender_address in filters.sender_addresses
                and (ids is None or id in ids) and row.created_at <= filters.created_before and not row.is_read]

    async def apply(id, action):
        assert action == kind
        if id == "0":
            fake_store.messages["late"] = MailMessage(id="late", account_id=store.id, provider_uid="late", sender_address=bulk)
            fake_store.messages["2"].is_read = True
        return SimpleNamespace(id=f"undo-{id}")

    dispatch = AsyncMock(side_effect=apply)
    monkeypatch.setattr(proposals.actions, "apply_action", dispatch)
    monkeypatch.setattr(proposals.mail_access, "proposal_sender_preview", preview)
    monkeypatch.setattr(proposals.mail_access, "proposal_search_ids", current)
    ctx = TurnContext("chat", None, date.today(), account_ids=[store.id], context_id="live")
    outcome = await execute_tool("propose_action", {
        "kind": kind, "search": {"sender_addresses": [bulk.upper(), other], "unread_only": True},
    }, ctx)
    row = outcome.proposal_message
    assert row.proposal_status == "pending"
    card = proposals.proposal_view(row)
    assert card.search.sender_counts == {bulk: 60, other: 1} and card.search.match_count == 61
    assert not proposals.standing_approval_allowed(card)
    app = FastAPI()
    app.include_router(router, prefix="/proposals")
    with TestClient(app) as client:
        path = f"/proposals/{row.id}/confirm"
        body = {"selected_ids": [], "acknowledge": "search"}
        for invalid in ({}, {"selected_senders": []}, {"selected_senders": [bulk, bulk]},
                        {"selected_senders": [bulk, "outside@example.org"]}, {"selected_ids": [bulk]}):
            assert client.post(path, json=body | invalid).status_code == 422
            assert row.proposal_status == "pending"
            dispatch.assert_not_awaited()
        selected = body | {"selected_senders": [bulk]}
        response = client.post(path, json=selected)
        assert response.status_code == 200 and response.json()["proposal_status"] == "done"
        assert client.post(path, json=selected).status_code == 409
    expected = [str(i) for i in range(60) if i != 2]
    assert [call.args[0] for call in dispatch.await_args_list] == expected
    result = proposals.proposal_view(row).result
    assert result.search_progress.total == 60 and result.search_progress.skipped == 1
    assert result.done == 59 and result.undo_action_ids == [f"undo-{id}" for id in expected]


@pytest.mark.parametrize("search", [
    {"sender_addresses": None}, {"sender_addresses": []}, {"sender_addresses": ["a@example.org", "A@example.org"]},
    {"sender_addresses": [f"{i}@example.org" for i in range(51)]},
    {"sender_addresses": ["a@example.org"], "sender_address": "b@example.org"},
    {"sender_addresses": ["a@example.org"], "unread_only": "yes"},
    {"sender_addresses": ["a@example.org"], "folder": "TRASH"},
])
async def test_invalid_sender_search_cannot_widen_into_an_ordinary_search(search):
    ctx = TurnContext("chat", None, date.today(), account_ids=["a"])
    outcome = await execute_tool("propose_action", {"kind": "trash", "search": search}, ctx)
    assert json.loads(outcome.content) == {"error": "invalid_arguments"}
