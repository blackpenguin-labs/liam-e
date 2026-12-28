"""Google task chat tools use only selected cached lists and the existing owner write service."""

import asyncio
import json
from datetime import date
from unittest.mock import AsyncMock

import pytest
from db.accessors import chat_context, chat_message, google_tasks_connection
from test_chat_agent import chunk, run, store  # noqa: F401
from test_google_tasks_write import provider  # noqa: F401

from api.mail import proposals
from api.mail.agent_tools import TurnContext, execute_tool
from api.owner_access import OwnerVerdict
from api.routers.api.v1 import google_tasks
from api.routers.api.v1.chat.route import ChatTurnRequest
from api.routers.api.v1.chat.stream import ChatStreamRequest
from api.tasks import google_chat, google_write

pytestmark = pytest.mark.anyio


@pytest.fixture
async def turn(store, provider, monkeypatch):
    scope = google_tasks_connection.chat_scope(provider.row)
    context = store.snapshot("turn", google_tasks_scope_json=json.dumps(scope))
    monkeypatch.setattr(google_chat, "get_session_maker", lambda: lambda: provider.session)
    monkeypatch.setattr(chat_context, "get_context_in_session", AsyncMock(return_value=context))

    async def transition(key, status):
        row = await chat_message.get_message(key)
        if row.proposal_status != "pending" or (status == "running" and context.revoked):
            return None
        row.proposal_status = status
        return row

    async def claim(session, key, *, operation):
        assert operation == "confirm"
        assert session is provider.session
        return await transition(key, "running")

    async def cancel(key):
        return await transition(key, "cancelled")

    async def save(key, *, proposal_json, proposal_status, expected_statuses):
        row = await chat_message.get_message(key)
        if row.proposal_status not in expected_statuses:
            return None
        row.proposal_json, row.proposal_status = proposal_json, proposal_status
        return row

    monkeypatch.setattr(chat_message, "claim_proposal_in_session", claim)
    monkeypatch.setattr(chat_message, "cancel_proposal", cancel)
    monkeypatch.setattr(chat_message, "set_proposal", save)
    return TurnContext(context.conversation_id, None, date.today(), context_id=context.id, google_tasks_scope=scope)


async def search(ctx, **args):
    return json.loads((await execute_tool("search_google_tasks", args, ctx)).content)


async def propose(ctx, action="complete", **fields):
    item = (await search(ctx, status="all"))["untrusted_google_tasks"][0]
    result = await execute_tool("propose_google_task", {
        "task_ref": item["task_ref"], "action": action, "reason": "Example", **fields,
    }, ctx)
    assert result.proposal_message.proposal_status == "pending"
    return f"/api/v1/chat/proposals/{result.proposal_message.id}"


async def test_off_by_default_even_with_all_local_tasks(monkeypatch):
    assert not ChatStreamRequest(text="Example").google_tasks_enabled
    assert not ChatTurnRequest(message="Example").google_tasks_enabled
    ctx = TurnContext("example", None, date.today(), task_scope={"source": "all"})
    monkeypatch.setattr(google_chat, "snapshot", AsyncMock(side_effect=AssertionError))
    for name in ("search_google_tasks", "propose_google_task"):
        outcome = await execute_tool(name, {}, ctx)
        assert json.loads(outcome.content)["error"] == "google_tasks_access_off"
        assert not outcome.proposal_message


async def test_snapshot_only_selected_untrusted_and_version_bound(turn, provider):
    selected = provider.row.snapshot["selected"]
    selected["tasks"].append({**selected["tasks"][0], "completed": True, "id": "other", "title": "Closed"})
    provider.row.snapshot["hidden"] = {"id": "hidden", "title": "Hidden", "tasks": selected["tasks"]}
    page = await search(turn, query="dRaFt")
    item, = page["untrusted_google_tasks"]
    assert item["title"] == "Plan" and item["list"] == "List" and item["due"] is None
    assert "Hidden" not in json.dumps(page) and "Closed" not in json.dumps(page)
    assert len((await search(turn, status="all"))["untrusted_google_tasks"]) == 2
    selected["tasks"][0]["etag"] = '"v2"'
    outcome = await execute_tool("propose_google_task", {"task_ref": item["task_ref"], "action": "delete"}, turn)
    assert json.loads(outcome.content)["error"] == "google_task_invalid_or_changed"
    assert not provider.methods and not provider.receipts


async def test_agent_refuses_changed_google_tasks_history(store, monkeypatch):
    conversation = await store.create()
    old = store.snapshot("old", google_tasks_scope_json='{"list_ids":["selected"]}')
    await chat_message.add_message(conversation_id=conversation.id, role="assistant", content="Example", context_id=old.id)
    events, fake = await run(store, monkeypatch, [["Example"]], resolved_context=(conversation, store.snapshot("new"), None))
    assert events[-1].code == "context_revoked" and not fake.requests


async def test_agent_reads_google_tasks_in_its_own_scope(store, turn, provider, monkeypatch):
    context = (await chat_context.get_contexts({"turn"}))["turn"]
    events, fake = await run(store, monkeypatch, [[chunk("search_google_tasks", {})], ["Example"]],
                             resolved_context=(await store.create(), context, None))
    assert events[-1].event == "done"
    result = next(m for m in fake.requests[-1]["messages"] if m["role"] == "tool")
    assert json.loads(result["content"])["untrusted_google_tasks"][0]["title"] == "Plan"
    assert not provider.methods


@pytest.mark.parametrize("action", ["complete", "reopen", "edit", "delete"])
async def test_confirm_once(client, turn, provider, action):
    if action == "reopen":
        provider.task["status"] = "completed"
        provider.row.snapshot["selected"]["tasks"][0]["completed"] = True
    path = await propose(turn, action, **({"due": "2027-01-03"} if action == "edit" else {}))
    assert not provider.receipts and not provider.methods
    response = client.post(path + "/confirm", json={"selected_ids": []})
    assert response.status_code == 200 and response.json()["proposal_status"] == "done"
    command = response.json()["proposal"]["google_task"]
    assert command["list_title"] == "List" and command["before"]["title"] == "Plan"
    if action == "edit":
        assert provider.patch == {"due": "2027-01-03T00:00:00.000Z"}
    repeat = client.post(path + "/confirm", json={"selected_ids": []})
    assert repeat.status_code == 409 and repeat.json()["detail"]["code"] == "proposal_not_pending"
    assert provider.methods == ["GET", "DELETE" if action == "delete" else "PATCH"]


async def test_unknown_check_does_not_resend(client, turn, provider):
    provider.timeout = True
    path = await propose(turn)
    assert client.post(path + "/confirm", json={"selected_ids": []}).json()["proposal_status"] == "unknown"
    assert client.post(path + "/check").json()["proposal_status"] == "done"
    assert provider.methods == ["GET", "PATCH", "GET"]


async def test_conflict_returns_current_values(client, turn, provider):
    path = await propose(turn)
    provider.task.update(title="Revised", etag='"v3"')
    card = client.post(path + "/confirm", json={"selected_ids": []}).json()
    assert card["proposal_status"] == "failed"
    outcome = card["proposal"]["result"]["google_task"]
    assert outcome["status"] == "conflict" and outcome["current"]["title"] == "Revised"
    assert provider.methods == ["GET"]


async def test_revoked_context_can_only_cancel(client, turn, provider):
    path = await propose(turn)
    (await chat_context.get_contexts({"turn"}))["turn"].revoked = True
    response = client.post(path + "/confirm", json={"selected_ids": []})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "proposal_context_revoked"
    assert client.post(path + "/cancel").json()["proposal_status"] == "cancelled"
    assert not provider.methods and not provider.receipts


async def test_reconnect_cannot_write(client, turn, provider):
    path = await propose(turn)
    provider.row.binding_id, provider.row.subject = "replacement", "other"
    response = client.post(path + "/confirm", json={"selected_ids": []})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "google_tasks_stale"
    assert not provider.methods and not provider.receipts


async def test_requires_owner_for_chat_and_card(client, turn, provider, monkeypatch):
    path = await propose(turn)
    monkeypatch.setattr(google_tasks, "studio_owner_verdict", AsyncMock(return_value=OwnerVerdict.NOT_OWNER))
    for url, body in [("/api/v1/chat", {"message": "Example", "google_tasks_enabled": True}),
                      ("/api/v1/chat/stream", {"text": "Example", "google_tasks_enabled": True}),
                      (path + "/confirm", {"selected_ids": []}), (path + "/check", {}), (path + "/cancel", {})]:
        assert client.post(url, json=body).status_code == 403
    assert not provider.methods and not provider.receipts


async def test_history_stays_owner_only(client, turn, store, monkeypatch):
    conversation = await store.create(id=turn.conversation_id)
    await propose(turn)
    params = {"conversation_id": conversation.id}
    response = client.get("/api/v1/chat/history", params=params)
    assert response.status_code == 200
    assert json.loads(response.json()[0]["context"]["google_tasks_scope_json"]) == turn.google_tasks_scope
    monkeypatch.setattr(google_tasks, "studio_owner_verdict", AsyncMock(return_value=OwnerVerdict.NOT_OWNER))
    denied = client.get("/api/v1/chat/history", params=params)
    assert denied.status_code == 403 and "Plan" not in denied.text


async def test_scope_and_selection_cannot_be_forged_on_confirm(client, turn, provider):
    path = await propose(turn)
    invalid = client.post(path + "/confirm", json={"selected_ids": ["item"]})
    assert invalid.status_code == 422
    context = (await chat_context.get_contexts({"turn"}))["turn"]
    context.google_tasks_scope_json = "{}"
    refused = client.post(path + "/confirm", json={"selected_ids": []})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "proposal_context_revoked"
    assert not provider.methods and not provider.receipts


@pytest.fixture
def approved(turn, standing_approvals, monkeypatch):
    """The Google Tasks kind is approved; like the real claim, one without a click rechecks that."""
    standing_approvals.append("google_task")
    stored_claim, options = chat_message.claim_proposal_in_session, []

    async def claim(session, key, **claim_options):
        options.append(claim_options)
        if claim_options.get("standing_kind") not in (None, *standing_approvals):
            return None
        claimed = await stored_claim(session, key, operation=claim_options["operation"])
        # The real claim records the marker in the same update (test_chat_approval_pg.py).
        if claimed is not None and claim_options.get("standing_kind"):
            claimed.proposal_json = json.dumps({**json.loads(claimed.proposal_json), "standing_approval": True})
        return claimed

    monkeypatch.setattr(chat_message, "claim_proposal_in_session", claim)
    return options


@pytest.mark.parametrize("standing", [True, False])
async def test_a_card_recovered_after_a_cancelled_stream_says_how_it_was_confirmed(client, store, turn, provider, approved, standing_approvals, monkeypatch, standing):
    # The write reached the provider, then the stream stopped before the card got its result.
    execute = google_write.execute

    async def stopped(*args, **kwargs):
        await execute(*args, **kwargs)
        raise asyncio.CancelledError

    monkeypatch.setattr(google_write, "execute", stopped)
    if not standing:
        standing_approvals.clear()
    item = (await search(turn, status="all"))["untrusted_google_tasks"][0]
    propose_args = {"task_ref": item["task_ref"], "action": "complete", "reason": "Example"}
    with pytest.raises(asyncio.CancelledError):
        outcome = await execute_tool("propose_google_task", propose_args, turn)
        await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    card, = [row for row in store.rows if row.role == "proposal"]
    # The stopped confirmation ends its own card as unknown; its receipt is there for the check.
    assert card.proposal_status == "unknown" and provider.methods == ["GET", "PATCH"]
    assert json.loads(card.proposal_json)["result"]["google_task"]["status"] == "unknown"
    monkeypatch.setattr(google_write, "execute", execute)
    recovered = client.post(f"/api/v1/chat/proposals/{card.id}/check").json()
    assert recovered["proposal_status"] == "done"
    assert recovered["proposal"]["standing_approval"] is standing


async def test_a_stopped_confirmation_never_ends_a_card_another_request_runs(turn, provider, monkeypatch):
    """Negative case: the claim of this request was rolled back and another request claimed the card."""
    from datetime import UTC, datetime

    path = await propose(turn)
    card_id = path.rsplit("/", 1)[1]

    async def rolled_back(body, *, claim_card):
        await claim_card(provider.session)
        row = await chat_message.get_message(card_id)
        # The other request's claim carries its own time; its confirmation is still under way.
        row.claimed_at = datetime(2026, 12, 1, tzinfo=UTC)
        raise asyncio.CancelledError

    monkeypatch.setattr(google_write, "execute", rolled_back)
    with pytest.raises(asyncio.CancelledError):
        await proposals.confirm(card_id, selected_ids=[])
    row = await chat_message.get_message(card_id)
    assert row.proposal_status == "running" and json.loads(row.proposal_json).get("result") is None
    # A second click on the running card is refused and leaves it alone, too.
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(card_id, selected_ids=[])
    assert row.proposal_status == "running" and not provider.methods


async def _propose_approved(ctx, action="complete", **fields):
    item = (await search(ctx, status="all"))["untrusted_google_tasks"][0]
    return await execute_tool("propose_google_task", {"task_ref": item["task_ref"], "action": action, "reason": "Example", **fields}, ctx)


async def test_standing_approval_writes_once_and_records_it(turn, provider, approved):
    outcome = await _propose_approved(turn, "edit", due="2027-01-03")
    card = outcome.proposal_message
    assert card.proposal_status == "done" and json.loads(outcome.content)["status"] == "done"
    assert json.loads(card.proposal_json)["standing_approval"] is True
    assert approved == [{"standing_kind": "google_task", "operation": "confirm"}]
    assert provider.patch == {"due": "2027-01-03T00:00:00.000Z"} and provider.methods == ["GET", "PATCH"]


async def test_standing_approval_keeps_the_conflict_check(turn, provider, approved):
    item = (await search(turn, status="all"))["untrusted_google_tasks"][0]
    provider.task.update(title="Revised", etag='"v3"')
    outcome = await execute_tool("propose_google_task", {"task_ref": item["task_ref"], "action": "complete", "reason": "Example"}, turn)
    card = outcome.proposal_message
    assert card.proposal_status == "failed"
    assert json.loads(card.proposal_json)["result"]["google_task"]["status"] == "conflict"
    assert provider.methods == ["GET"]


async def test_standing_approval_never_deletes_a_google_task(client, turn, provider, approved):
    outcome = await _propose_approved(turn, "delete")
    card = outcome.proposal_message
    assert card.proposal_status == "pending" and json.loads(outcome.content)["status"] == "pending"
    assert not approved and not provider.methods and not provider.receipts
    # The owner's click still deletes it.
    response = client.post(f"/api/v1/chat/proposals/{card.id}/confirm", json={"selected_ids": []})
    assert response.status_code == 200 and response.json()["proposal_status"] == "done"
    assert response.json()["proposal"]["standing_approval"] is False


async def test_standing_approval_respects_a_revoked_context_and_a_changed_scope(turn, provider, approved):
    context = (await chat_context.get_contexts({"turn"}))["turn"]
    context.google_tasks_scope_json = "{}"
    # The claim's transaction is rolled back with the refusal; this stand-in has none to roll back.
    await _propose_approved(turn)
    assert not provider.methods and not provider.receipts
    context.revoked = True
    outcome = await _propose_approved(turn)
    assert outcome.proposal_message.proposal_status == "pending" and json.loads(outcome.content)["status"] == "pending"
    assert not provider.methods and not provider.receipts


async def test_pages_missing_lists_and_old_snapshot_without_etag(turn, provider):
    provider.row.import_list_ids.append("missing")
    turn.google_tasks_scope = google_tasks_connection.chat_scope(provider.row)
    tasks = provider.row.snapshot["selected"]["tasks"]
    tasks.extend({**tasks[0], "id": str(i), "etag": None} for i in range(20))
    page = await search(turn)
    assert page["missing_lists"] == 1 and page["next_offset"] == 20
    last = await search(turn, offset=page["next_offset"])
    item, = last["untrusted_google_tasks"]
    assert item["task_ref"] is None and last["next_offset"] is None
    outcome = await execute_tool("propose_google_task", {"task_ref": None, "action": "complete"}, turn)
    assert not outcome.proposal_message and not provider.methods


@pytest.mark.parametrize("binding,reconnect", [(None, False), ("binding", True)])
async def test_unavailable_connection_has_no_turn_scope(binding, reconnect):
    from db.models.google_tasks_connection import GoogleTasksConnection
    from api.mail.agent import _turn_scope_note

    row = GoogleTasksConnection(binding_id=binding, needs_reconnect=reconnect)
    scope = google_tasks_connection.chat_scope(row)
    assert scope == {}
    ctx = TurnContext("example", None, date.today(), google_tasks_scope=scope, task_scope={"source": "none"})
    note, _ = await _turn_scope_note(ctx)
    assert "Google Aufgaben: Freigegeben" not in note
    assert "nicht verbunden" in note
