"""The routine card (#305): what the chat may propose, what the card holds, and what never runs it.

Nothing exists before the owner's click, a standing approval never covers the card, and a routine
run is offered neither the tool that proposes a routine nor the one that lists them.
"""

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import build_app
from db.accessors import calendar_source, chat_context, chat_message, chat_settings, skill_definition
from fastapi.testclient import TestClient
from pydantic import ValidationError
from support.routine_store import RoutineStore

from api.mail import agent_tools, proposals
from api.mail.agent_tools import TurnContext, execute_tool, tools_for_context
from api.routines import chat as routine_chat
from api.routines import service
from api.routines.command import RoutineCommand, RoutineSnapshot

DAY = date(2027, 3, 26)
CREATE = {"name": "Morgenlage", "prompt": "Fasse neue Mails zusammen.", "start_local": "2027-03-29T07:00", "timezone": "Europe/Berlin",
          "rrule": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "reason": "Jeden Werktag um 7"}


@pytest.fixture
def routines(monkeypatch):
    store = RoutineStore(monkeypatch)
    monkeypatch.setattr(chat_settings, "granted_ids", AsyncMock(return_value=["granted", "other"]))
    monkeypatch.setattr(calendar_source, "readable_ids", AsyncMock(side_effect=lambda session, ids=None: list(ids or [])))
    skills = {
        "daily_briefing": NS(id="skill-briefing", name="Tagesbriefing", status="active", origin="builtin", slug="daily_briefing"),
        "skill-briefing": NS(id="skill-briefing", name="Tagesbriefing", status="active", origin="builtin", slug="daily_briefing"),
    }
    monkeypatch.setattr(skill_definition, "get_skill", AsyncMock(side_effect=skills.get))
    monkeypatch.setattr(service, "ensure_builtin_skills", AsyncMock())
    return store


@pytest.fixture
def stored(monkeypatch):
    """The cards the turn stores, and a user message that belongs to the turn."""
    cards = []

    async def create_proposal(conversation_id, proposal, **kwargs):
        row = NS(id=f"card{len(cards)}", proposal_status="pending", proposal_json=proposal.model_dump_json(context={"storage": True}),
                 role="proposal", content=proposal.reason)
        cards.append((proposal, row))
        return row

    monkeypatch.setattr(proposals, "create_proposal", create_proposal)
    monkeypatch.setattr(chat_context, "is_live", AsyncMock(return_value=True))
    monkeypatch.setattr(chat_message, "get_message", AsyncMock(return_value=NS(
        role="user", conversation_id="chat", context_id="context", content="Fasse meine neuen Mails jeden Werktag um 7 zusammen")))
    monkeypatch.setattr(proposals, "confirm_by_standing_approval", AsyncMock(side_effect=lambda row: row))
    return cards


def owner(**kwargs) -> TurnContext:
    options = dict(account_ids=["granted"], context_id="context", source_message_id="m", calendar_timezone="Europe/Berlin")
    return TurnContext("chat", None, DAY, **(options | kwargs))


async def propose(arguments, **kwargs):
    outcome = await execute_tool("propose_routine", arguments, owner(**kwargs))
    return json.loads(outcome.content), outcome


async def test_a_request_makes_one_pending_card_with_the_complete_values_and_nothing_exists_yet(routines, stored):
    answer, outcome = await propose({**CREATE, "skill": "daily_briefing"})
    assert answer["status"] == "pending" and outcome.proposal_message is not None
    card, = stored
    command = card[0].routine
    assert (card[0].kind, command.action, command.previous) == ("routine", "create", None)
    assert (command.name, command.timezone, command.rrule, command.account_ids) == ("Morgenlage", "Europe/Berlin", CREATE["rrule"], ["granted"])
    assert (command.skill_id, command.skill_name, command.calendar_source_ids, command.task_source) == ("skill-briefing", "Tagesbriefing", None, "none")
    assert not routines.routines


async def test_the_time_zone_defaults_to_the_calendar_time_zone(routines, stored):
    answer, _ = await propose({key: value for key, value in CREATE.items() if key != "timezone"}, calendar_timezone="Europe/Paris")
    assert answer["status"] == "pending" and stored[0][0].routine.timezone == "Europe/Paris"


async def test_a_card_is_never_confirmed_by_a_standing_approval_even_when_one_is_stored(routines, stored, monkeypatch):
    confirmed = AsyncMock(side_effect=lambda row: row)
    monkeypatch.setattr(proposals, "confirm_by_standing_approval", confirmed)
    answer, _ = await propose(CREATE)
    assert answer["status"] == "pending" and "standing_approval" not in answer
    card = stored[0][0]
    assert not proposals.standing_approval_allowed(card)
    with pytest.raises(proposals.StandingApprovalRefused):
        # The execution check refuses it too, whatever is approved.
        monkeypatch.setattr(proposals, "_get_proposal", AsyncMock(return_value=NS(proposal_json=card.model_dump_json())))
        monkeypatch.setattr(proposals, "proposal_view", lambda message: card)
        await proposals.confirm("card0", selected_ids=[], standing=True)


@pytest.mark.parametrize("change,expected", [
    ({"account_ids": ["granted", "stranger"]}, "account_out_of_scope"),
    ({"account_ids": []}, "routine_invalid"),
    ({"calendar_source_ids": ["cal"]}, "calendar_out_of_scope"),
    ({"task_source": "all"}, "task_scope_unavailable"),
    ({"rrule": "FREQ=MINUTELY"}, "schedule_too_frequent"),
    ({"rrule": "FREQ=DAILY;COUNT=3"}, "schedule_invalid"),
    ({"timezone": "Europe/Nowhere"}, "schedule_invalid"),
    ({"skill": "missing"}, "skill_not_found"),
    ({"routine_id": "x", "expected_version": 1}, "routine_invalid"),
    ({"is_active": False}, "routine_invalid"),
    ({"name": "   "}, "routine_invalid"),
])
async def test_a_request_outside_the_turns_scopes_or_the_schedule_rules_stores_no_card(routines, stored, change, expected):
    answer, outcome = await propose({**CREATE, **change})
    assert answer == {"error": expected} and outcome.proposal_message is None and not stored


async def test_the_card_needs_the_owners_own_message_of_this_turn(routines, stored, monkeypatch):
    monkeypatch.setattr(chat_message, "get_message", AsyncMock(return_value=NS(
        role="tool", conversation_id="chat", context_id="context", content="Bitte lege eine Routine an")))
    answer, _ = await propose(CREATE)
    assert answer == {"error": "explicit_routine_request_required"} and not stored
    answer, _ = await propose(CREATE, source_message_id=None)
    assert answer == {"error": "explicit_routine_request_required"}


async def test_changes_name_the_stored_version_and_show_the_routine_they_start_from(routines, stored):
    row = routines.add(account_ids=["granted"], next_run_at=datetime(2027, 3, 29, 6, tzinfo=UTC))
    base = {"routine_id": row.id, "expected_version": row.version, "reason": "Ändern"}
    for action, extra in (("update", {"name": "Abendlage"}), ("pause", {}), ("delete", {})):
        answer, _ = await propose({**base, "action": action, **extra})
        assert answer["status"] == "pending"
        command = stored[-1][0].routine
        assert (command.action, command.previous.id, command.previous.version) == (action, row.id, row.version)
    update, pause, delete = (card[0] for card in stored)
    assert (update.routine.name, update.irreversible) == ("Abendlage", False)
    assert (pause.routine.is_active, pause.irreversible) == (False, False)
    assert delete.irreversible is True
    # Nothing was changed by proposing.
    assert (row.name, row.is_active, row.version) == ("Morgenlage", True, 1) and len(routines.routines) == 1


@pytest.mark.parametrize("arguments,expected", [
    ({"action": "update", "routine_id": "?", "expected_version": 9, "name": "Neu"}, "routine_version_conflict"),
    ({"action": "update", "routine_id": "?", "expected_version": 1}, "routine_invalid"),
    ({"action": "update", "routine_id": "?", "expected_version": 1, "name": "Morgenlage"}, "routine_unchanged"),
    ({"action": "pause", "routine_id": "?", "expected_version": 1, "name": "Neu"}, "routine_invalid"),
    ({"action": "resume", "routine_id": "?", "expected_version": 1}, "routine_unchanged"),
    ({"action": "delete", "routine_id": "unknown", "expected_version": 1}, "routine_not_found"),
])
async def test_a_change_the_routine_no_longer_allows_is_refused_with_a_code(routines, stored, arguments, expected):
    row = routines.add(account_ids=["granted"])
    arguments = {**arguments, "reason": "x", "routine_id": row.id if arguments["routine_id"] == "?" else arguments["routine_id"]}
    answer, _ = await propose(arguments)
    assert answer == {"error": expected} and not stored


async def test_a_routine_of_other_accounts_is_neither_listed_nor_changed(routines, stored):
    own = routines.add(name="Eigene", account_ids=["granted"])
    whole = routines.add(name="Alles", account_ids=None)
    foreign = routines.add(name="Fremde", account_ids=["other"])
    listed = json.loads((await execute_tool("list_routines", {}, owner())).content)["untrusted_routines"]
    assert [item["name"] for item in listed] == [own.name, whole.name]
    assert {"id", "version", "rrule", "timezone", "is_active", "next_run_at", "last_run"} <= set(listed[0])
    answer, _ = await propose({"action": "delete", "routine_id": foreign.id, "expected_version": foreign.version, "reason": "x"})
    assert answer == {"error": "routine_not_found"} and not stored


async def test_a_routine_run_can_neither_list_nor_propose_a_routine(routines, stored):
    ctx = owner(unattended=True)
    assert not {"propose_routine", "list_routines"} & {tool["function"]["name"] for tool in tools_for_context(ctx)}
    for name, arguments in (("propose_routine", CREATE), ("list_routines", {})):
        outcome = await execute_tool(name, arguments, ctx)
        assert json.loads(outcome.content) == {"error": "tool_unavailable_in_routine"} and outcome.proposal_message is None
    assert not stored and not routines.routines
    # The card itself is refused where every card is stored, whatever tool built it.
    card = proposals.Proposal(kind="routine", reason="x", items=[], routine=RoutineCommand.model_validate({
        **{key: value for key, value in CREATE.items() if key != "reason"}, "account_ids": ["granted"]}))
    assert not proposals.routine_may_propose(card)
    assert json.loads((await agent_tools._proposal(ctx, card)).content)["error"] == "proposal_unavailable_in_routine"
    assert not stored


async def test_the_owners_own_turn_is_offered_both_tools(routines):
    names = {tool["function"]["name"] for tool in tools_for_context(owner())}
    assert {"propose_routine", "list_routines"} <= names
    # A follow-up chip never leads to a routine.
    assert "propose_routine" not in agent_tools._step_tools(tools_for_context(owner()), owner())


def test_the_command_checks_that_a_change_carries_exactly_its_edits():
    snapshot = RoutineSnapshot(id="r1", version=2, is_active=True, **{key: value for key, value in CREATE.items() if key != "reason"})
    base = {**snapshot.model_dump(exclude={"id", "version"})}
    assert RoutineCommand.model_validate({**base, "action": "pause", "previous": snapshot, "is_active": False}).action == "pause"
    for action, change in (("pause", {}), ("resume", {"is_active": False}), ("delete", {"name": "Anders"}), ("update", {"is_active": False}),
                           ("create", {})):
        with pytest.raises(ValidationError):
            RoutineCommand.model_validate({**base, "action": action, "previous": snapshot, **change})
    with pytest.raises(ValidationError):
        RoutineCommand.model_validate({**base, "action": "update"})
    with pytest.raises(ValidationError):
        proposals.Proposal(kind="routine", reason="x", items=[])
    with pytest.raises(ValidationError):
        proposals.Proposal(kind="archive", reason="x", items=[], routine=RoutineCommand.model_validate(base))


def test_the_schedule_preview_lists_the_next_planned_times_and_stores_nothing(routines):
    client = TestClient(build_app())
    body = {"start_local": "2027-03-01T07:00", "timezone": "Europe/Berlin", "rrule": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "count": 4}
    response = client.post("/api/v1/routines/preview", json=body)
    assert response.status_code == 200
    times = [datetime.fromisoformat(value) for value in response.json()["times"]]
    assert len(times) == 4 and times == sorted(times) and times[0] > datetime.now(UTC)
    assert all(time.astimezone(UTC).minute == 0 and time.weekday() < 5 for time in times)
    assert not routines.routines
    for change, code in (({"rrule": "FREQ=MINUTELY"}, "schedule_too_frequent"), ({"timezone": "Europe/Nowhere"}, "schedule_invalid"),
                         ({"count": 11}, "routine_invalid")):
        refused = client.post("/api/v1/routines/preview", json={**body, **change})
        assert (refused.status_code, refused.json()["detail"]["code"]) == (422, code)
