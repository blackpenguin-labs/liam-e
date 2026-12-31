"""The routine lane: planning, the unattended turn, limits, the access pause and the notification.

The turn runs through ``run_turn_events`` with a fake chat provider; the accessors are the
in-memory ``support.routine_store``. The claim, the scope ceiling and the refused standing claim
have live contracts in ``packages/py/db/tests/test_routine_pg.py``.
"""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from db.accessors import chat_message, mail_insight, mail_message
from db.models.mail_classification import MailClassification
from db.models.mail_insight import MailInsight
from db.models.mail_message import MailMessage
from db.models.routine_run import RoutineRun
from mistralai.client.errors import SDKError
from env.chat_context import Env
from support.fake_mistral import FakeMistral
from support.routine_store import RoutineStore
from test_chat_agent import assert_budget_and_pairs, chunk, store  # noqa: F401

from api.errors import refuse
from api.mail import agent, chat_search, context_resolver, jobs
from api.mail.agent_tools import UNATTENDED_EXCLUDED_TOOLS, TurnContext, execute_tool, tools_for_context
from api.notifications import push, subjects_of
from api.routines import worker
from api.routines.schedule import parse

pytestmark = pytest.mark.anyio


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.fixture(autouse=True)
def forget_routine_access_pause():
    worker.clear_access_pause()
    yield
    worker.clear_access_pause()


@pytest.fixture
def lane(store, fake_store, monkeypatch):  # noqa: F811
    """Routines in memory, a clock the test moves, and a resolver that marks the turn like the real one."""
    routines = RoutineStore(monkeypatch)
    state = NS(routines=routines, now=utc("2027-03-26T00:00"), stop=asyncio.Event(), resolved=[], refusal=None,
               notifications=fake_store.notifications, chat=store)

    async def resolve(**kw):
        state.resolved.append(kw)
        if state.refusal is not None:
            raise state.refusal
        routine_id, run_id, account_ids = kw["routine"]
        conversation = await store.create(title=kw["title"], model="", routine_id=routine_id)
        snapshot = store.snapshot(f"context-{run_id}-{len(state.resolved)}", routine_run_id=run_id)
        attempt, request = kw["routine_request"]
        if not await worker.routine_run.set_conversation(run_id, attempt, conversation.id):
            del store.conversations[conversation.id]
            raise worker.routine_run.ClaimLost
        request.conversation_id, request.context_id = conversation.id, snapshot.id
        store.rows.append(request)
        return conversation, snapshot, None

    monkeypatch.setattr(context_resolver, "resolve_context", resolve)
    state.clock = lambda: state.now

    def model(streams):
        fake = FakeMistral(streams=streams)
        monkeypatch.setattr(agent, "mistral_client", lambda: fake)
        return fake

    async def tick():
        await worker.plan_due(state.now)
        return await worker.run_next(state.stop, clock=state.clock)

    state.model, state.tick = model, tick
    return state


def daily(lane, **values):
    """A routine every day at 07:00 Berlin time, planned from the lane's clock."""
    row = lane.routines.add(**values)
    row.next_run_at = parse(row.start_local, row.timezone, row.rrule).next_after(lane.now)
    return row


async def test_a_daily_routine_runs_once_at_its_local_time_across_a_clock_change(lane):
    row = daily(lane)
    lane.model([["Guten Morgen."]] * 4)
    while lane.now < utc("2027-03-30T00:00"):
        await lane.tick()
        lane.now += timedelta(minutes=30)

    runs = sorted(lane.routines.runs.values(), key=lambda run: run.planned_at)
    assert [run.planned_at for run in runs] == [utc("2027-03-26T06:00"), utc("2027-03-27T06:00"), utc("2027-03-28T05:00"), utc("2027-03-29T05:00")]
    assert [(run.status, run.error_code, run.origin) for run in runs] == [("done", "", "schedule")] * 4
    # One conversation and one notification per run; the notification opens the conversation.
    conversations = [run.conversation_id for run in runs]
    assert len(set(conversations)) == 4 and set(conversations) == set(lane.chat.conversations)
    assert all(lane.chat.conversations[id].routine_id == row.id and lane.chat.conversations[id].title == "Morgenlage" for id in conversations)
    entries = list(lane.notifications.values())
    assert sorted(entry.dedupe_key for entry in entries) == sorted(f"routine_run:{run.id}" for run in runs)
    assert {entry.kind for entry in entries} == {"routine_run_done"}
    assert sorted(entry.target for entry in entries) == sorted(f"/chat/{id}" for id in conversations)
    assert set((await subjects_of(entries)).values()) == {"Morgenlage"}


async def test_three_missed_days_give_one_run(lane):
    row = daily(lane)
    fake = lane.model([["Guten Morgen."]])
    lane.now = utc("2027-03-29T12:00")  # the worker was down since the 26th

    assert await lane.tick() is True
    assert await lane.tick() is False
    run, = lane.routines.runs.values()
    assert (run.status, run.planned_at) == ("done", utc("2027-03-29T05:00"))
    assert row.next_run_at == utc("2027-03-30T05:00")
    assert len(fake.requests) == 1 and len(lane.notifications) == 1


async def test_a_planned_time_during_an_open_run_is_recorded_as_skipped(lane):
    row = daily(lane)
    await lane.routines.run_now(row.id, now=lane.now)
    lane.now = utc("2027-03-26T06:30")
    assert await worker.plan_due(lane.now) == 0
    assert sorted((run.origin, run.status, run.error_code) for run in lane.routines.runs.values()) == [
        ("manual", "queued", ""), ("schedule", "skipped", "previous_run_active")]


@pytest.mark.parametrize("origin", ["manual", "schedule"])
async def test_a_planned_time_that_arrives_while_the_lane_runs_the_routine_is_skipped(lane, origin):
    """The lane plans nothing during a turn: without the planning before the settlement the
    planned time would be queued as a second run right behind the one that spans it."""
    row = daily(lane)
    fake = lane.model([["Guten Morgen."]])
    lane.now = utc("2027-03-26T05:59")
    if origin == "manual":
        await lane.routines.run_now(row.id, now=lane.now)
    else:
        # A run that waited in the queue since the day before and is claimed just before 07:00.
        lane.routines.runs["late"] = RoutineRun(id="late", routine_id=row.id, origin="schedule", planned_at=utc("2027-03-25T06:00"))
    # The claim reads 05:59; the turn ends at 06:01, after the planned time of 06:00 (07:00 in Berlin).
    times = iter([utc("2027-03-26T05:59")])
    lane.clock = lambda: next(times, utc("2027-03-26T06:01"))
    assert await lane.tick() is True

    spanning, planned = sorted(lane.routines.runs.values(), key=lambda run: run.planned_at)
    assert (spanning.origin, spanning.status, spanning.finished_at) == (origin, "done", utc("2027-03-26T06:01"))
    assert (planned.origin, planned.status, planned.error_code, planned.planned_at) == (
        "schedule", "skipped", "previous_run_active", utc("2027-03-26T06:00"))
    assert row.next_run_at == utc("2027-03-27T06:00")
    # Nothing is left to run, and the skipped time is not reported: one run, one notification.
    lane.now = utc("2027-03-26T06:02")
    lane.clock = lambda: lane.now
    assert await lane.tick() is False
    assert len(fake.requests) == 1 and len(lane.notifications) == 1


@pytest.mark.parametrize("origin", ["manual", "schedule"])
async def test_a_planned_time_that_arrives_while_the_lane_plans_before_the_settlement_is_skipped(lane, monkeypatch, origin):
    """The settlement takes its time from a read after the planning. Settled at the time read before
    it, the run would be closed "before" 06:00 and the next tick would queue 06:00 right behind it."""
    row = daily(lane)
    fake = lane.model([["Guten Morgen."]])
    lane.now = utc("2027-03-26T05:59")
    if origin == "manual":
        await lane.routines.run_now(row.id, now=lane.now)
    else:
        lane.routines.runs["late"] = RoutineRun(id="late", routine_id=row.id, origin="schedule", planned_at=utc("2027-03-25T06:00"))
    run = await lane.routines.claim_next(lane.now)
    plan_due, planned_for = worker.plan_due, []

    async def plan(now):
        planned_for.append(now)
        queued = await plan_due(now)
        # The turn ended at 05:59; 06:00 (07:00 in Berlin) passes while the lane plans.
        lane.now = utc("2027-03-26T06:00:30")
        return queued

    monkeypatch.setattr(worker, "plan_due", plan)
    await worker.execute(run, lane.stop, clock=lane.clock)

    assert planned_for == [utc("2027-03-26T05:59"), utc("2027-03-26T06:00:30")]
    spanning, planned = sorted(lane.routines.runs.values(), key=lambda run: run.planned_at)
    assert (spanning.origin, spanning.status, spanning.finished_at) == (origin, "done", utc("2027-03-26T06:00:30"))
    assert (planned.origin, planned.status, planned.error_code, planned.planned_at) == (
        "schedule", "skipped", "previous_run_active", utc("2027-03-26T06:00"))
    assert row.next_run_at == utc("2027-03-27T06:00")
    # Nothing is left to run: one turn, one notification.
    assert await lane.tick() is False
    assert len(fake.requests) == 1 and len(lane.notifications) == 1


async def test_a_run_without_a_planned_time_during_it_plans_once_and_is_settled_at_the_later_read(lane, monkeypatch):
    row = daily(lane)
    lane.model([["Guten Morgen."]])
    await lane.routines.run_now(row.id, now=lane.now)
    run = await lane.routines.claim_next(lane.now)
    plan_due, planned_for = worker.plan_due, []

    async def plan(now):
        planned_for.append(now)
        lane.now += timedelta(seconds=5)
        return await plan_due(now)

    monkeypatch.setattr(worker, "plan_due", plan)
    await worker.execute(run, lane.stop, clock=lane.clock)
    assert planned_for == [utc("2027-03-26T00:00")]
    assert [(run.status, run.finished_at) for run in lane.routines.runs.values()] == [("done", utc("2027-03-26T00:00:05"))]


async def test_planning_that_does_not_advance_the_routine_still_settles_the_run(lane, monkeypatch):
    row = daily(lane)
    lane.model([["Guten Morgen."]])
    lane.now = utc("2027-03-26T06:30")  # the planned time of 06:00 is due and stays due
    await lane.routines.run_now(row.id, now=lane.now)
    run = await lane.routines.claim_next(lane.now)
    plan = AsyncMock(return_value=0)
    monkeypatch.setattr(worker, "plan_due", plan)
    await worker.execute(run, lane.stop, clock=lane.clock)
    assert plan.await_count == worker.SETTLE_PLANS
    assert (lane.routines.runs[run.id].status, len(lane.notifications)) == ("done", 1)


@pytest.mark.parametrize("origin", ["manual", "schedule"])
async def test_a_planned_time_that_arrives_between_the_last_clock_read_and_the_commit_is_skipped(lane, monkeypatch, origin):
    """The settlement reads its own time inside its transaction. A time that arrives after the
    lane's last read but before the commit is refused there and planned first, so one due time
    never gives a second run right behind the one that spans it."""
    from db.accessors import routine_run

    row = daily(lane)
    fake = lane.model([["Guten Morgen."]])
    lane.now = utc("2027-03-26T05:59")
    if origin == "manual":
        await lane.routines.run_now(row.id, now=lane.now)
    else:
        lane.routines.runs["late"] = RoutineRun(id="late", routine_id=row.id, origin="schedule", planned_at=utc("2027-03-25T06:00"))
    run = await lane.routines.claim_next(lane.now)
    finish, attempts = routine_run.finish, []

    async def finish_later(*args, **kwargs):
        # 06:00 (07:00 in Berlin) passes after every read the lane made and before the commit.
        attempts.append(kwargs.get("settle_clock") is not None)
        lane.now = utc("2027-03-26T06:00:30")
        return await finish(*args, **kwargs)

    monkeypatch.setattr(routine_run, "finish", finish_later)
    await worker.execute(run, lane.stop, clock=lane.clock)

    assert attempts == [True, True]  # refused once, planned, settled
    spanning, planned = sorted(lane.routines.runs.values(), key=lambda item: item.planned_at)
    assert (spanning.origin, spanning.status, spanning.finished_at) == (origin, "done", utc("2027-03-26T06:00:30"))
    assert (planned.origin, planned.status, planned.error_code, planned.planned_at) == (
        "schedule", "skipped", "previous_run_active", utc("2027-03-26T06:00"))
    assert row.next_run_at == utc("2027-03-27T06:00")
    assert await lane.tick() is False
    assert len(fake.requests) == 1 and len(lane.notifications) == 1


async def test_a_planning_failure_before_the_settlement_leaves_no_run_unsettled(lane, monkeypatch):
    row = daily(lane)
    lane.model([["Guten Morgen."]])
    await lane.routines.run_now(row.id, now=lane.now)
    run = await lane.routines.claim_next(lane.now)
    monkeypatch.setattr(worker, "plan_due", AsyncMock(side_effect=RuntimeError("test-only")))
    await worker.execute(run, lane.stop, clock=lane.clock)
    assert (lane.routines.runs[run.id].status, len(lane.notifications)) == ("done", 1)


async def test_two_workers_that_read_the_same_due_routine_queue_one_run(lane):
    row = daily(lane)
    lane.now = utc("2027-03-26T06:30")
    due = row.next_run_at
    first = await lane.routines.plan_run(row.id, expected_next_run_at=due, expected_version=1, planned_at=due, next_run_at=utc("2027-03-27T06:00"))
    second = await lane.routines.plan_run(row.id, expected_next_run_at=due, expected_version=1, planned_at=due, next_run_at=utc("2027-03-27T06:00"))
    assert first is not None and second is None


async def test_the_routine_turn_is_marked_and_sends_the_stored_prompt_with_its_scopes(lane):
    row = daily(lane, prompt="Fasse den Posteingang zusammen.", account_ids=["a", "b"], calendar_source_ids=["c"],
                task_source="unlinked", skill_id="skill-1")
    fake = lane.model([["Fertig."]])
    await lane.routines.run_now(row.id, now=lane.now)
    assert await lane.tick() is True

    run, = lane.routines.runs.values()
    request, = lane.resolved
    assert request["routine"] == (row.id, run.id, ["a", "b"])
    assert (request["text"], request["title"], request["skill_id"]) == ("Fasse den Posteingang zusammen.", "Morgenlage", "skill-1")
    assert (request["calendar_source_ids"], request["calendar_timezone"], request["task_source"]) == (["c"], "Europe/Berlin", "unlinked")
    # No focused account, no existing conversation and never Google Tasks.
    assert not {"conversation_id", "account_id", "google_tasks_enabled", "context_message_id"} & set(request)
    system = fake.requests[0]["messages"][0]["content"]
    # The marker note is there; the message ID a preference proposal would need is not handed out.
    assert "geplanter Lauf einer Routine" in system and "Nachricht für propose_preference:" not in system
    offered = {tool["function"]["name"] for tool in fake.requests[0]["tools"]}
    assert offered and not offered & UNATTENDED_EXCLUDED_TOOLS
    last = fake.requests[0]["messages"][-1]
    assert last["role"] == "user" and last["content"].startswith("Fasse den Posteingang zusammen.")


async def test_a_routine_turn_never_runs_a_card_a_standing_approval_covers(lane, standing_approvals, monkeypatch):
    """The smallest fixture: one routine and a provider that returns one ``propose_action`` call."""
    from api.mail import proposals

    standing_approvals.append("archive")
    claim, archive = AsyncMock(return_value=None), AsyncMock(return_value=NS(id="undo-test"))
    monkeypatch.setattr(chat_message, "claim_proposal", claim)
    monkeypatch.setattr(proposals.actions, "apply_action", archive)
    mail = MailMessage(account_id=lane.chat.account.id, provider_uid="1", subject="Termin", folder="INBOX")
    lane.chat.mail.messages[mail.id] = mail
    row = daily(lane, prompt="Räum den Posteingang auf.")
    fake = lane.model([[chunk("propose_action", {"kind": "archive", "message_ids": [mail.id], "reason": "Aufräumen"})], ["Ich schlage vor, die Mail zu archivieren."]])
    await lane.routines.run_now(row.id, now=lane.now)
    assert await lane.tick() is True

    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("done", "")
    card, = [message for message in lane.chat.rows if message.role == "proposal"]
    assert card.proposal_status == "pending" and card.conversation_id == run.conversation_id
    assert proposals.proposal_view(card).standing_approval is False
    # Neither the action nor even a claim: the approval is not consulted for this turn.
    claim.assert_not_awaited()
    archive.assert_not_awaited()
    told = json.loads(next(m for m in fake.requests[-1]["messages"] if m["role"] == "tool")["content"])
    assert told["status"] == "pending" and "standing_approval" not in told
    assert mail.folder == "INBOX"


async def test_the_same_card_in_the_owners_own_turn_does_run(lane, standing_approvals, monkeypatch):
    """The control for the test above: without the routine marker the approval applies."""
    from api.mail import proposals

    standing_approvals.append("archive")
    confirm = AsyncMock(side_effect=lambda row: row)
    monkeypatch.setattr(proposals, "confirm_by_standing_approval", confirm)
    mail = MailMessage(account_id=lane.chat.account.id, provider_uid="1", subject="Termin", folder="INBOX")
    lane.chat.mail.messages[mail.id] = mail
    arguments = {"kind": "archive", "message_ids": [mail.id], "reason": "Aufräumen"}
    for unattended, expected in ((True, 0), (False, 1)):
        ctx = TurnContext("chat", None, date(2027, 3, 26), account_ids=[lane.chat.account.id], unattended=unattended)
        await execute_tool("propose_action", arguments, ctx)
        assert confirm.await_count == expected


async def test_a_routine_turn_gets_no_preference_or_google_tasks_tool_and_no_extraction(lane, monkeypatch):
    from api.preferences import extraction

    schedule = Mock()
    monkeypatch.setattr(extraction, "schedule", schedule)
    row = daily(lane)
    lane.model([["Fertig."]])
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()
    schedule.assert_not_called()

    ctx = TurnContext("chat", None, date(2027, 3, 26), unattended=True, google_tasks_scope={"connection": "x"})
    assert not {tool["function"]["name"] for tool in tools_for_context(ctx)} & UNATTENDED_EXCLUDED_TOOLS
    for name in sorted(UNATTENDED_EXCLUDED_TOOLS):
        assert json.loads((await execute_tool(name, {}, ctx)).content) == {"error": "tool_unavailable_in_routine"}
    attended = {tool["function"]["name"] for tool in tools_for_context(TurnContext("chat", None, date(2027, 3, 26)))}
    # propose_skill belongs to the skill creator alone and is no base tool of any turn.
    assert UNATTENDED_EXCLUDED_TOOLS - {"propose_skill"} <= attended


# Every card kind is in exactly one of these two sets. A new kind fails the test below until
# someone decides whether its effect stays inside the scopes of a routine run.
ROUTINE_KINDS = {"archive", "trash", "mark_read", "mark_unread", "spam", "restore", "move", "label", "flag", "unflag",
                 "delete", "empty_trash", "send", "unsubscribe", "filing", "task", "calendar",
                 "provider_destination", "provider_destination_rename", "provider_destination_delete"}
INSTALLATION_WIDE_KINDS = {"destination_rename", "destination_delete", "rule", "routine", "preference", "skill", "google_task"}


def test_the_kinds_a_routine_run_may_propose_are_one_list_that_names_every_kind():
    from typing import get_args

    from api.mail import proposals
    from api.mail.agent_tools import PROPOSAL_TOOL_KINDS
    from api.skills.registry import TOOL_REGISTRY

    every = set(get_args(proposals.ProposalKind))
    assert proposals.ROUTINE_PROPOSAL_KINDS == ROUTINE_KINDS
    assert every == ROUTINE_KINDS | INSTALLATION_WIDE_KINDS and not ROUTINE_KINDS & INSTALLATION_WIDE_KINDS
    for kind in sorted(every):
        card = proposals.Proposal.model_construct(kind=kind, filing=None)
        assert proposals.routine_may_propose(card) is (kind in ROUTINE_KINDS)
    # Every proposing tool is mapped to the kinds it stores, and the map leaves no kind out.
    assert set(PROPOSAL_TOOL_KINDS) == {tool.name for tool in TOOL_REGISTRY.list_tools() if tool.kind == "propose"}
    assert set().union(*PROPOSAL_TOOL_KINDS.values()) == every
    # The tools whose cards are all outside the list, the read that needs the owner, and the read of
    # the owner's routines: a routine run cannot see or set up another routine (#305).
    assert UNATTENDED_EXCLUDED_TOOLS == {
        "propose_destination_rename", "propose_destination_delete", "propose_rule", "propose_routine", "propose_preference",
        "propose_skill", "propose_google_task", "search_google_tasks", "list_routines"}


async def test_a_routine_turn_is_refused_an_installation_wide_tool_before_anything_is_read(lane, monkeypatch):
    """Deleting a shared app folder would unassign mail of other accounts and disable their rules."""
    from api.mail import proposals
    from db.accessors import mail_filing, mail_rule, skill_definition

    reads = [AsyncMock(return_value=[NS(id="f1", name="Steuer", kind="folder")]), AsyncMock(return_value=None), AsyncMock(return_value=None)]
    monkeypatch.setattr(mail_filing, "list_destinations", reads[0])
    monkeypatch.setattr(mail_rule, "get", reads[1])
    monkeypatch.setattr(skill_definition, "creation_conflicts", reads[2])
    stored = AsyncMock()
    monkeypatch.setattr(proposals, "create_proposal", stored)
    calls = {
        "propose_destination_delete": {"destination_id": "f1", "reason": "Aufräumen"},
        "propose_destination_rename": {"destination_id": "f1", "name": "Neu", "reason": "Aufräumen"},
        "propose_rule": {"action": "delete", "rule_id": "r1", "expected_version": 1, "reason": "Aufräumen"},
        "propose_routine": {"name": "Briefing", "prompt": "Fasse zusammen", "start_local": "2027-03-29T07:00",
                            "timezone": "Europe/Berlin", "rrule": "FREQ=DAILY", "reason": "Täglich"},
        "list_routines": {},
        "propose_skill": {"slug": "neu", "name": "Neu", "description": "Test", "instructions": "Test", "allowed_tools": []},
        "propose_preference": {"reason": "Test"},
        "propose_google_task": {"reason": "Test"},
    }
    day, account = date(2027, 3, 26), lane.chat.account.id
    # With and without a skill that names the tool: the answer is the same.
    for allowed in (None, tuple(calls)):
        ctx = TurnContext("chat", None, day, account_ids=[account], context_id="context", source_message_id="m", unattended=True,
                          allowed_tools=allowed)
        assert not {tool["function"]["name"] for tool in tools_for_context(ctx)} & set(calls)
        for name, arguments in calls.items():
            outcome = await execute_tool(name, arguments, ctx)
            assert json.loads(outcome.content) == {"error": "tool_unavailable_in_routine"} and outcome.proposal_message is None
    stored.assert_not_awaited()
    for read in reads:
        read.assert_not_awaited()
    # Negative case: the owner's own turn still reaches the app folder.
    owner = TurnContext("chat", None, day, account_ids=[account], context_id="context")
    assert json.loads((await execute_tool("propose_destination_delete", {"destination_id": "unknown", "reason": "x"}, owner)).content) == {
        "error": "destination_not_found"}
    reads[0].assert_awaited_once()


async def test_no_tool_of_a_routine_turn_can_store_a_card_outside_the_list(lane, monkeypatch):
    """The card itself is checked where every card of a turn is stored, whatever tool built it."""
    from api.mail import agent_tools, proposals

    stored = AsyncMock(side_effect=lambda conversation_id, proposal, **kw: NS(
        id="card", role="proposal", proposal_status="pending", proposal_json=proposal.model_dump_json()))
    monkeypatch.setattr(proposals, "create_proposal", stored)
    item = proposals.ProposalItem(id="m1", kind="mail", title="Rechnung", subtitle="")
    shared_delete = proposals.Proposal(kind="destination_delete", reason="", items=[], destination_delete=proposals.DestinationDelete(
        destination_id="f1", kind="folder", name="Steuer"))
    new_folder = proposals.Proposal(kind="filing", reason="", items=[item], filing=proposals.FilingCommand(
        set_folder=False, new_destination={"kind": "folder", "name": "Neu"}))
    existing_folder = proposals.Proposal(kind="filing", reason="", items=[item], filing=proposals.FilingCommand(folder_id="f1"))
    routine_turn = TurnContext("chat", None, date(2027, 3, 26), unattended=True)
    for card in (shared_delete, new_folder):
        outcome = await agent_tools._proposal(routine_turn, card)
        assert json.loads(outcome.content)["error"] == "proposal_unavailable_in_routine" and outcome.proposal_message is None
    stored.assert_not_awaited()
    # Negative cases: filing into an existing folder is inside the run's accounts, and the owner's
    # own turn stores all three.
    assert (await agent_tools._proposal(routine_turn, existing_folder)).proposal_message is not None
    monkeypatch.setattr(proposals, "confirm_by_standing_approval", AsyncMock(side_effect=lambda row: row))
    for card in (shared_delete, new_folder, existing_folder):
        assert (await agent_tools._proposal(TurnContext("chat", None, date(2027, 3, 26)), card)).proposal_message is not None
    assert stored.await_count == 4


async def test_a_routine_run_that_asks_to_delete_an_app_folder_stores_no_card(lane, monkeypatch):
    """Through the lane, with a mail account in scope: neither the shared folder nor a new one."""
    from db.accessors import mail_filing

    listing = AsyncMock(return_value=[NS(id="f1", name="Steuer", kind="folder")])
    monkeypatch.setattr(mail_filing, "list_destinations", listing)
    mail = MailMessage(account_id=lane.chat.account.id, provider_uid="1", subject="Rechnung", folder="INBOX")
    lane.chat.mail.messages[mail.id] = mail
    row = daily(lane, prompt="Räum die Ordner auf.")
    fake = lane.model([
        [chunk("propose_destination_delete", {"destination_id": "f1", "reason": "Leer"})],
        [chunk("propose_filing", {"message_ids": [mail.id], "new_destination": {"kind": "folder", "name": "Neu"}, "reason": "Ablage"})],
        ["Das kann nur der Nutzer selbst im Chat anstoßen."]])
    await lane.routines.run_now(row.id, now=lane.now)
    assert await lane.tick() is True

    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("done", "")
    assert not [message for message in lane.chat.rows if message.role == "proposal"]
    told = [json.loads(m["content"])["error"] for m in fake.requests[-1]["messages"] if m["role"] == "tool"]
    assert told == ["tool_unavailable_in_routine", "proposal_unavailable_in_routine"]
    listing.assert_not_awaited()
    filing = next(tool for tool in fake.requests[0]["tools"] if tool["function"]["name"] == "propose_filing")
    assert "new_destination" not in filing["function"]["parameters"]["properties"]


def unreadable_calendars(monkeypatch, *, default):
    """Three calendars the chat cannot read. The lane's resolver gives the turn no readable one."""
    from db.models.calendar_source import CalendarSource

    from api.mail import calendar_tools

    def source(id, **fields):
        values = {"provider": "ics", "connection_ref": "test-only", "external_id": id, "name": f"Name {id}", "timezone": "UTC",
                  "capabilities_json": '["read"]', **fields}
        return CalendarSource(id=id, **values), None

    catalog = [source("paused-own", is_active=False), source("paused-other", is_active=False), source("cut-other", connection_ref="")]
    monkeypatch.setattr(calendar_tools.calendar_source, "catalog", AsyncMock(return_value=catalog))
    monkeypatch.setattr(calendar_tools.calendar_settings, "get", AsyncMock(return_value=NS(default_source_id=default)))


@pytest.mark.parametrize("stored,counts,default", [
    (["paused-own"], {"paused": 1}, "missing"),
    # Zero selected calendars: the turn learns nothing about the installation's calendars.
    ([], {}, "missing"),
    # Negative case: a routine that follows every calendar reads what the owner's own turn reads.
    (None, {"paused": 2, "disconnected": 1}, "unavailable"),
])
async def test_a_routine_turn_learns_nothing_about_calendars_its_routine_does_not_store(lane, monkeypatch, stored, counts, default):
    unreadable_calendars(monkeypatch, default="paused-other")
    row = daily(lane, calendar_source_ids=stored)
    fake = lane.model([[chunk("search_calendar", {"from": "2027-03-26", "to": "2027-03-27"})], ["Keine Termine."]])
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()

    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("done", "")
    told = json.loads(next(m for m in fake.requests[-1]["messages"] if m["role"] == "tool")["content"])
    assert (told["source_count"], told["unavailable_source_counts"]) == (0, counts)
    assert (told["write_default_status"], told["write_default_source_id"]) == (default, None)
    # Nothing the model is sent names a calendar outside the stored selection.
    assert "-other" not in json.dumps(fake.requests[-1]["messages"])


async def test_the_calendar_ceiling_and_the_event_scope_come_from_one_read_of_the_routine(lane, monkeypatch):
    """The owner saves another selection after the lane read the routine: the turn keeps the
    selection its calendar scope was resolved from, and never reads the routine a second time."""
    unreadable_calendars(monkeypatch, default="paused-other")
    row = daily(lane, calendar_source_ids=["paused-own"])
    resolve = context_resolver.resolve_context

    async def resolve_then_save(**kw):
        resolved = await resolve(**kw)
        # What a second read would return from here on: a new row with the newer selection.
        lane.routines.routines[row.id] = row.model_copy(update={"calendar_source_ids": ["paused-other", "cut-other"], "version": row.version + 1})
        return resolved

    monkeypatch.setattr(context_resolver, "resolve_context", resolve_then_save)
    fake = lane.model([[chunk("search_calendar", {"from": "2027-03-26", "to": "2027-03-27"})], ["Keine Termine."]])
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()

    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("done", "")
    assert lane.resolved[0]["calendar_source_ids"] == ["paused-own"]
    told = json.loads(next(m for m in fake.requests[-1]["messages"] if m["role"] == "tool")["content"])
    assert (told["unavailable_source_counts"], told["write_default_status"]) == ({"paused": 1}, "missing")
    assert "-other" not in json.dumps(fake.requests[-1]["messages"])


def test_a_routine_turn_without_the_row_of_its_own_routine_learns_about_no_calendar(lane):
    row, every, other = (lane.routines.add(calendar_source_ids=ids) for ids in (["c"], None, ["d"]))
    assert agent._routine_calendar_limit(NS(routine_id=row.id), row) == ["c"]
    assert agent._routine_calendar_limit(NS(routine_id=every.id), every) is None
    # Not None: without its routine nothing says the turn may learn about every calendar.
    assert agent._routine_calendar_limit(NS(routine_id=row.id), None) == []
    assert agent._routine_calendar_limit(NS(routine_id=row.id), every) == []
    assert agent._routine_calendar_limit(NS(routine_id=None), other) == []


@pytest.mark.parametrize("limited", [True, False])
async def test_a_routine_run_is_told_no_rule_for_every_account(lane, monkeypatch, limited):
    """Through the lane: the marker of the run reaches the rule tools, whether the routine stores
    accounts or follows the whole chat grant."""
    from db.accessors import mail_rule
    from db.models.mail_rule import MailRule

    account_id = lane.chat.account.id
    monkeypatch.setattr(mail_rule, "list_rules", AsyncMock(return_value=[
        MailRule(id="shared", name="Alle Konten", sender_domain="example.test", folder_id="f1"),
        MailRule(id="own", account_id=account_id, name="Eigenes Konto", sender_domain="example.org", folder_id="f1")]))
    row = daily(lane, account_ids=[account_id] if limited else None)
    resolve = context_resolver.resolve_context

    async def resolve_with_scope(**kw):
        conversation, snapshot, template = await resolve(**kw)
        scope = {"account_ids": [account_id], "selection": None}
        if kw["routine"][2] is not None:
            scope["limit"] = kw["routine"][2]
        snapshot.account_scope_json = json.dumps(scope)
        return conversation, snapshot, template

    monkeypatch.setattr(context_resolver, "resolve_context", resolve_with_scope)
    fake = lane.model([[chunk("list_rules", {})], ["Fertig."]])
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()

    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("done", "")
    told = json.loads(next(m for m in fake.requests[-1]["messages"] if m["role"] == "tool")["content"])
    # Here the turn's account is the only active one, so the owner's own turn would be told the
    # rule for every account. No routine run is: with another active account outside the grant
    # it would not be told either, and the two answers must not differ.
    assert [rule["id"] for rule in told["untrusted_rules"]] == ["own"]


async def test_a_routine_turn_without_a_mail_account_cannot_tell_an_app_folder_from_a_missing_one(lane, monkeypatch):
    """Filing is refused before a destination id is read, so the answer says nothing about folders."""
    from api.mail import agent_tools
    from db.accessors import mail_filing

    listing = AsyncMock(return_value=[NS(id="f1", name="Steuer", kind="folder"), NS(id="l1", name="Wichtig", kind="label")])
    monkeypatch.setattr(mail_filing, "list_destinations", listing)
    monkeypatch.setattr(agent_tools.chat_context, "is_live", AsyncMock(return_value=True))
    day = date(2027, 3, 26)
    ctx = TurnContext("chat", None, day, unattended=True, context_id="context")
    answers = set()
    for destination in ({"folder_id": "f1"}, {"folder_id": "unknown"}, {"add_labels": ["l1"]}, {"add_labels": ["unknown"]},
                        {"folder_id": "l1"}, {"new_destination": {"kind": "folder", "name": "Neu"}}):
        answers.add((await execute_tool("propose_filing", {"search": {"query": "Rechnung"}, **destination}, ctx)).content)
    assert answers == {json.dumps({"error": "no_valid_items"})}
    listing.assert_not_awaited()
    # Negative case: the owner's own turn still checks the destination it names.
    owner = TurnContext("chat", None, day, context_id="context")
    assert json.loads((await execute_tool("propose_filing", {"search": {"query": "Rechnung"}, "folder_id": "unknown"}, owner)).content) == {"error": "filing_invalid"}
    listing.assert_awaited_once()


async def test_a_routine_turn_without_a_mail_account_learns_no_app_folder_or_label(lane, monkeypatch):
    """App folders and labels belong to no account, so the account scope alone does not hide them."""
    from db.accessors import mail_filing

    listing = AsyncMock(return_value=[NS(id="f1", name="Steuer", kind="folder")])
    monkeypatch.setattr(mail_filing, "list_destinations", listing)
    day = date(2027, 3, 26)
    ctx = TurnContext("chat", None, day, unattended=True, context_id="context")
    assert json.loads((await execute_tool("list_folders", {}, ctx)).content) == {"untrusted_folders": [], "mail_scope_empty": True}
    listing.assert_not_awaited()
    # Negative cases: with a mail account in scope the app-wide folders are part of what it reads,
    # and the owner's own turn is unchanged.
    for other in (TurnContext("chat", None, day, unattended=True, account_ids=[lane.chat.account.id]), TurnContext("chat", None, day)):
        assert json.loads((await execute_tool("list_folders", {}, other)).content) == {"untrusted_folders": [{"id": "f1", "name": "Steuer", "kind": "folder"}]}


@pytest.mark.parametrize("code,target", [("chat_account_not_granted", "/settings/chat"), ("skill_disabled", "/settings/skills")])
async def test_a_run_whose_scope_is_gone_fails_with_the_code_and_calls_no_model(lane, code, target):
    row = daily(lane, account_ids=["revoked"])
    fake = lane.model([])
    lane.refusal = refuse(403, code, "Text, der nicht gespeichert wird.")
    await lane.routines.run_now(row.id, now=lane.now)
    assert await lane.tick() is True

    run, = lane.routines.runs.values()
    assert (run.status, run.error_code, run.conversation_id) == ("failed", code, None)
    assert not fake.requests and not lane.chat.conversations
    entry, = lane.notifications.values()
    assert (entry.kind, entry.target, entry.params_json["error_code"]) == ("routine_run_failed", target, code)


async def test_a_grant_revoked_during_the_run_ends_it_as_context_revoked(lane, monkeypatch):
    row = daily(lane)
    fake = lane.model([["Nie gesendet."]])
    monkeypatch.setattr(agent.chat_context, "is_live", AsyncMock(return_value=False))
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()

    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("failed", "context_revoked")
    assert not fake.requests
    entry, = lane.notifications.values()
    assert (entry.kind, entry.target) == ("routine_run_failed", f"/chat/{run.conversation_id}")


def access_error(status):
    return SDKError("test-only", httpx.Response(status, request=httpx.Request("POST", "https://api.example.test/v1/chat")), "")


@pytest.mark.parametrize("status", [401, 402, 403])
async def test_a_model_access_error_pauses_the_lane_and_keeps_the_run(lane, status):
    row = daily(lane)
    fake = lane.model([access_error(status), access_error(status), ["Guten Morgen."]])
    await lane.routines.run_now(row.id, now=lane.now)

    assert await lane.tick() is True
    run, = lane.routines.runs.values()
    # Back in the queue without the attempt's conversation, and nothing is reported yet.
    assert (run.status, run.conversation_id, run.error_code) == ("queued", None, "")
    assert len(lane.routines.removed_conversations) == 1 and not lane.notifications
    # Paused for five minutes: no claim, no model call.
    lane.now += timedelta(minutes=4)
    assert await lane.tick() is False and len(fake.requests) == 1
    # A second access error doubles the wait.
    lane.now += timedelta(minutes=2)
    assert await lane.tick() is True and len(fake.requests) == 2
    lane.now += timedelta(minutes=9)
    assert await lane.tick() is False
    lane.now += timedelta(minutes=2)
    assert await lane.tick() is True
    assert (run.status, run.attempts) == ("done", 3)
    assert not worker.access_paused(lane.now + timedelta(seconds=1))
    assert [entry.kind for entry in lane.notifications.values()] == ["routine_run_done"]


async def test_a_scheduled_routine_answers_after_a_full_mail_search(lane, monkeypatch):
    monkeypatch.delenv("MAIL_CHAT_CONTEXT_TOKENS", raising=False)
    budget = Env()
    monkeypatch.setattr(agent.chat_budget, "env", budget)
    row = daily(lane)
    mails = [MailMessage(account_id=lane.chat.account.id, provider_uid=str(i), subject=f"Planning {i}",
                         sender="team@example.org", snippet=("Meeting notes for the team. " * 20)[:400])
             for i in range(51)]
    mail_message.list_chat_page.return_value = [(mail, None) for mail in mails]
    fake = lane.model([[chunk("search_messages", {"limit": 50})], ["Here is the mail summary."]])
    lane.now = utc("2027-03-26T06:00")
    assert await lane.tick()

    run, = lane.routines.runs.values()
    assert (run.status, run.error_code, run.origin) == ("done", "", "schedule")
    assert lane.chat.rows[-1].content == "Here is the mail summary."
    for request in fake.requests:
        assert_budget_and_pairs(request, budget.mail_chat_context_tokens)
    result = json.loads(fake.requests[-1]["messages"][-1]["content"])
    assert result["shortened"] and result["has_more"]
    assert result["next_cursor"] == chat_search.next_cursor(mails[49], None)
    assert [m["id"] for m in result["untrusted_mails"]] == [m.id for m in mails[:50]]
    assert all("snippet" not in m for m in result["untrusted_mails"])
    stored = next(json.loads(m.content) for m in lane.chat.rows if m.role == "tool")
    assert [m["snippet"] for m in stored["untrusted_mails"]] == [m.snippet for m in mails[:50]]


@pytest.mark.parametrize("window", [None, 28000], ids=["default", "shorten"])
async def test_a_scheduled_routine_fits_a_mail_digest(lane, monkeypatch, record_property, window):
    monkeypatch.delenv("MAIL_CHAT_CONTEXT_TOKENS", raising=False)
    if window is not None:
        monkeypatch.setenv("MAIL_CHAT_CONTEXT_TOKENS", str(window))
    budget = Env()
    budgeting = agent.chat_budget
    monkeypatch.setattr(budgeting, "env", budget)
    assert budget.mail_chat_context_tokens == (window or 32768)
    daily(lane)
    mails = [MailMessage(account_id=lane.chat.account.id, provider_uid=str(i), subject=f"Planning {i}",
                         sender="team@example.org", internal_date=lane.now,
                         snippet=("Meeting notes for the team. " * 20)[:400])
             for i in range(51)]
    points = ["Review the agenda.", "Confirm the meeting time.", "Send the updated notes."]
    mail_message.list_chat_page.return_value = [
        (mail, MailClassification(message_id=mail.id, category="appointment", tags=["booking"], model="test-only"))
        for mail in mails
    ]
    mail_insight.get_for_messages.return_value = {
        mail.id: MailInsight(message_id=mail.id, points_json=json.dumps(points), needs_reply=True,
                             followups_json='["add_to_calendar"]', model="test-only")
        for mail in mails[:50]
    }
    fake = lane.model([[chunk("search_messages", {"digest": True, "limit": 50})], ["Here is the mail digest."]])
    lane.now = utc("2027-03-26T06:00")
    assert await lane.tick()

    run, = lane.routines.runs.values()
    assert (run.status, run.error_code, run.origin) == ("done", "", "schedule")
    assert len(fake.requests) == 2
    request = fake.requests[-1]
    assert_budget_and_pairs(request, budget.mail_chat_context_tokens)
    result = json.loads(request["messages"][-1]["content"])
    assert result["digest"] and result["missing_insight_count"] == 0 and result["has_more"]
    assert result["next_cursor"] == chat_search.next_cursor(mails[49], None)
    assert [mail["id"] for mail in result["untrusted_mails"]] == [mail.id for mail in mails[:50]]
    stored = next(json.loads(m.content) for m in lane.chat.rows if m.role == "tool")
    assert all(mail["points"] == points and "snippet" not in mail for mail in stored["untrusted_mails"])
    if window is None:
        # The full request estimates about 30,200 tokens, including the reply reserve.
        estimated = (budgeting._cost({**request, "messages": []}, prose=True)
                     + sum(budgeting._message_cost(m) for m in request["messages"]) + budgeting.REPLY_RESERVE)
        record_property("estimated_request_tokens_with_reply_reserve", estimated)
        assert estimated <= budget.mail_chat_context_tokens
        assert "shortened" not in result and result == stored
    else:
        assert result["shortened"]
        assert all("points" not in mail and "followups" not in mail for mail in result["untrusted_mails"])


def unread_mails(lane):
    """Three mails of the chat's account without a stored insight."""
    mails = [MailMessage(id=f"m{index}", account_id=lane.chat.account.id, provider_uid=str(index), subject="Termin",
                         body_text="Bitte bis Dienstag antworten.") for index in (1, 2, 3)]
    lane.chat.mail.messages.update({mail.id: mail for mail in mails})
    return mails


@pytest.mark.parametrize("status", [401, 402, 403])
async def test_an_insight_access_error_in_a_routine_turn_pauses_the_lane_and_keeps_the_run(lane, monkeypatch, status):
    """The chat model answers and the insight model refuses: as a tool result the run would end as done."""
    from api.mail import insights

    mail = unread_mails(lane)[0]
    monkeypatch.setattr(insights.chat_settings, "mail_preview", AsyncMock(return_value=(mail, None)))
    summaries = FakeMistral(responses=[access_error(status)] * 3)
    monkeypatch.setattr(insights, "mistral_client", lambda: summaries)
    row = daily(lane)
    fake = lane.model([[chunk("get_insights", {"message_ids": ["m1", "m2", "m3"]})], ["Nie gesendet."]])
    await lane.routines.run_now(row.id, now=lane.now)

    assert await lane.tick() is True
    run, = lane.routines.runs.values()
    # Like a refused chat call: back in the queue without the attempt's conversation, nothing reported.
    assert (run.status, run.conversation_id, run.error_code) == ("queued", None, "")
    assert len(lane.routines.removed_conversations) == 1 and not lane.notifications
    # One refused call, not one per mail, and no round that hands the refusal to the chat model.
    assert len(summaries.requests) == 1 and len(fake.requests) == 1
    assert worker.access_paused(lane.now + timedelta(minutes=4))
    assert await lane.tick() is False and len(fake.requests) == 1


async def test_the_same_refusal_in_the_owners_own_turn_stays_a_tool_result(lane, monkeypatch):
    """The control for the test above: the owner reads the answer, so the mail is only unavailable."""
    from api.mail import insights
    from api.mail.agent_tools import ModelAccessRefused

    unread_mails(lane)
    monkeypatch.setattr(insights, "get_or_compute", AsyncMock(side_effect=insights.InsightModelAccess("test-only")))
    scope = {"account_ids": [lane.chat.account.id], "context_id": "context"}
    outcome = await execute_tool("get_insights", {"message_ids": ["m1"]}, TurnContext("chat", None, date(2027, 3, 26), **scope))
    assert json.loads(outcome.content) == {"untrusted_insights": [{"message_id": "m1", "error": "unavailable"}]}
    with pytest.raises(ModelAccessRefused):
        await execute_tool("get_insights", {"message_ids": ["m1"]}, TurnContext("chat", None, date(2027, 3, 26), unattended=True, **scope))


async def test_another_insight_failure_in_a_routine_turn_stays_a_tool_result(lane, monkeypatch):
    from api.mail import insights

    unread_mails(lane)
    monkeypatch.setattr(insights, "get_or_compute", AsyncMock(side_effect=insights.InsightError("test-only")))
    row = daily(lane)
    fake = lane.model([[chunk("get_insights", {"message_ids": ["m1"]})], ["Die Zusammenfassung fehlt."]])
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()
    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("done", "") and not worker.access_paused(lane.now)
    told = json.loads(next(m for m in fake.requests[-1]["messages"] if m["role"] == "tool")["content"])
    assert told == {"untrusted_insights": [{"message_id": "m1", "error": "unavailable"}]}


def assert_turn_error(lane, run, code):
    request, = [message for message in lane.chat.rows if message.conversation_id == run.conversation_id and message.role == "user"]
    assert json.loads(request.extras_json)["turn_error"] == code


async def test_another_model_failure_fails_the_run_without_a_pause(lane):
    row = daily(lane)
    lane.model([access_error(500)])
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()
    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("failed", "model_unavailable")
    assert run.conversation_id is not None and not worker.access_paused(lane.now)
    assert_turn_error(lane, run, "model_unavailable")


async def test_oversized_turn_fails_without_pausing_the_next_routine(lane, monkeypatch):
    row = daily(lane)
    fake = lane.model([["Fertig."]])
    await lane.routines.run_now(row.id, now=lane.now)
    with monkeypatch.context() as patch:
        patch.setattr(agent.chat_budget.env, "mail_chat_context_tokens", 4096)
        await lane.tick()
    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("failed", "context_too_large")
    assert not fake.requests and not worker.access_paused(lane.now)
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()
    assert [r.status for r in lane.routines.runs.values()] == ["failed", "done"]


async def test_a_run_past_its_time_limit_fails_as_time_limit(lane, monkeypatch):
    class Hanging:
        chat = None

        def __init__(self):
            self.chat = self

        async def stream_async(self, **_):
            await asyncio.Event().wait()

    monkeypatch.setattr(agent, "mistral_client", Hanging)
    monkeypatch.setattr(worker, "RUN_TIME_LIMIT", timedelta(seconds=0.05))
    row = daily(lane)
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()
    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("failed", "time_limit")
    assert_turn_error(lane, run, "time_limit")
    entry, = lane.notifications.values()
    assert (entry.kind, entry.target) == ("routine_run_failed", f"/chat/{run.conversation_id}")


async def test_an_exception_before_the_model_starts_is_recorded_on_the_request(lane, monkeypatch):
    monkeypatch.setattr(agent, "resolve_locale", AsyncMock(side_effect=RuntimeError))
    row = daily(lane)
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.tick()
    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("failed", "internal")
    assert_turn_error(lane, run, "internal")


@pytest.mark.parametrize("origin", ["schedule", "manual"])
@pytest.mark.parametrize("pause_state", ["unpaused", "paused", "resumed"])
async def test_a_run_the_shutdown_interrupts_is_requeued_unless_it_was_scheduled_and_paused(lane, monkeypatch, origin, pause_state):
    started = asyncio.Event()

    class Hanging:
        def __init__(self):
            self.chat = self

        async def stream_async(self, **_):
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(agent, "mistral_client", Hanging)
    row = daily(lane)
    if origin == "schedule":
        lane.now = row.next_run_at
    else:
        await lane.routines.run_now(row.id, now=lane.now)
    ticking = asyncio.create_task(lane.tick())
    await asyncio.wait_for(started.wait(), 5)
    if pause_state != "unpaused":
        lane.now += timedelta(minutes=1)
        paused = await lane.routines.pause(row.id)
        if pause_state == "resumed":
            await lane.routines.resume(row.id, paused.version, next_run_at=lane.now + timedelta(days=1))
    lane.stop.set()
    await asyncio.wait_for(ticking, 5)

    run, = lane.routines.runs.values()
    assert (run.conversation_id, run.locked_at) == (None, None)
    assert len(lane.routines.removed_conversations) == 1 and not lane.notifications
    if pause_state != "unpaused" and origin == "schedule":
        assert (run.status, run.error_code) == ("skipped", "routine_paused")
        assert run.finished_at is not None
        if pause_state == "paused":
            await lane.routines.resume(row.id, row.version, next_run_at=lane.now + timedelta(days=1))
        assert await lane.routines.claim_next(lane.now) is None
    else:
        assert (run.status, run.error_code, run.finished_at) == ("queued", "", None)


async def test_a_claim_whose_worker_died_fails_as_interrupted_and_is_reported_once(lane):
    row = daily(lane)
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.routines.claim_next(lane.now)
    lane.now += worker.STALE_AFTER - timedelta(seconds=1)
    assert await worker.sweep_stale(lane.now) == 0
    lane.now += timedelta(seconds=2)
    assert await worker.sweep_stale(lane.now) == 1
    assert await worker.sweep_stale(lane.now) == 0
    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("failed", "interrupted")
    assert [entry.kind for entry in lane.notifications.values()] == ["routine_run_failed"]


async def test_a_run_is_never_settled_without_its_notification(lane, fake_store):
    """Settling and the notification are one transaction: while the entry cannot be stored the run
    stays open, and the sweep reports it under the same key once it can."""
    row = daily(lane)
    lane.model([["Guten Morgen."]])
    await lane.routines.run_now(row.id, now=lane.now)
    fake_store.notification_failure = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await lane.tick()
    run, = lane.routines.runs.values()
    assert (run.status, run.finished_at) == ("running", None) and not lane.notifications
    # The sweep cannot settle it without the entry either; it tries again at its next turn.
    lane.now += worker.STALE_AFTER + timedelta(seconds=1)
    with pytest.raises(RuntimeError):
        await worker.sweep_stale(lane.now)
    assert run.status == "running" and not lane.notifications
    fake_store.notification_failure = None
    assert await worker.sweep_stale(lane.now) == 1
    assert (run.status, run.error_code) == ("failed", "interrupted")
    assert_turn_error(lane, run, "interrupted")
    entry, = lane.notifications.values()
    assert (entry.kind, entry.dedupe_key, entry.target) == ("routine_run_failed", f"routine_run:{run.id}", f"/chat/{run.conversation_id}")


async def test_the_lane_goes_on_after_a_settlement_that_failed(lane, fake_store):
    row, other = daily(lane), daily(lane, name="Abendlage")
    lane.model([["Guten Morgen."], ["Guten Abend."]])
    first = await lane.routines.run_now(row.id, now=lane.now)
    second = await lane.routines.run_now(other.id, now=lane.now + timedelta(seconds=1))
    fake_store.notification_failure = RuntimeError("down")
    stop = asyncio.Event()

    async def wait(stop, timeout):
        if fake_store.notification_failure is None:
            stop.set()
        fake_store.notification_failure = None

    await worker.routine_loop(stop, clock=lane.clock, wait=wait)
    assert (lane.routines.runs[first.id].status, lane.routines.runs[second.id].status) == ("running", "done")
    assert [entry.dedupe_key for entry in lane.notifications.values()] == [f"routine_run:{second.id}"]


async def test_a_schedule_changed_while_it_was_planned_is_not_advanced_with_the_old_recurrence(lane, monkeypatch):
    """The owner makes a daily routine weekly just before it is due. Friday's run is the next one
    under both recurrences, so the planned time alone would not notice the edit."""
    row = daily(lane, start_local="2027-03-05T07:00")  # a Friday, like the 26th
    lane.now = due = row.next_run_at
    read = lane.routines.due

    async def read_then_edit(now, **kw):
        rows = [item.model_copy() for item in await read(now, **kw)]
        await lane.routines.update(row.id, row.version, next_run_at=due, rrule="FREQ=WEEKLY")
        return rows

    monkeypatch.setattr(worker.routine, "due", read_then_edit)
    assert await worker.plan_due(lane.now) == 0
    # Neither a run nor the daily successor of the old recurrence.
    assert not lane.routines.runs and (row.next_run_at, row.rrule, row.version) == (due, "FREQ=WEEKLY", 2)
    monkeypatch.setattr(worker.routine, "due", read)
    assert await worker.plan_due(lane.now) == 1
    run, = lane.routines.runs.values()
    assert (run.status, run.planned_at) == ("queued", utc("2027-03-26T06:00"))
    assert row.next_run_at == utc("2027-04-02T05:00") and row.version == 2


async def test_pausing_settles_the_queued_scheduled_run_so_resuming_before_a_claim_runs_nothing(lane):
    row = daily(lane)
    fake = lane.model([["Fertig."]])
    lane.now = utc("2027-03-26T06:30")
    await worker.plan_due(lane.now)
    planned, = lane.routines.runs.values()
    assert planned.status == "queued"
    paused = await lane.routines.pause(row.id)
    assert (planned.status, planned.error_code) == ("skipped", "routine_paused") and planned.finished_at is not None
    await lane.routines.resume(row.id, paused.version, next_run_at=utc("2027-03-27T06:00"))
    # The run planned before the pause is not executed once the routine is active again.
    assert await worker.run_next(lane.stop, clock=lane.clock) is False
    assert not fake.requests and not lane.notifications
    # Negative case: a manual run that is queued survives the pause and still executes.
    await lane.routines.run_now(row.id, now=lane.now)
    await lane.routines.pause(row.id)
    assert await worker.run_next(lane.stop, clock=lane.clock) is True
    manual, = [run for run in lane.routines.runs.values() if run.origin == "manual"]
    assert (manual.status, len(fake.requests)) == ("done", 1)


async def test_a_scheduled_run_claimed_before_the_routine_was_paused_is_skipped_but_a_manual_one_runs(lane):
    row = daily(lane)
    fake = lane.model([["Fertig."]])
    lane.now = utc("2027-03-26T06:30")
    await worker.plan_due(lane.now)
    claimed = await lane.routines.claim_next(lane.now)
    await lane.routines.pause(row.id)
    await worker.execute(claimed, lane.stop, clock=lane.clock)
    run, = lane.routines.runs.values()
    assert (run.status, run.error_code) == ("skipped", "routine_paused")
    assert not fake.requests and not lane.notifications
    # Paused routines are not planned, but the owner may still start one.
    lane.now = utc("2027-03-27T06:30")
    assert await worker.plan_due(lane.now) == 0
    await lane.routines.run_now(row.id, now=lane.now)
    assert await lane.tick() is True
    assert sorted(run.status for run in lane.routines.runs.values()) == ["done", "skipped"]


async def test_a_run_of_a_deleted_routine_ends_without_a_turn(lane):
    row = daily(lane)
    fake = lane.model([])
    run = await lane.routines.run_now(row.id, now=lane.now)
    del lane.routines.routines[row.id]
    assert await lane.tick() is True
    assert (lane.routines.runs[run.id].status, lane.routines.runs[run.id].error_code) == ("failed", "routine_missing")
    assert not fake.requests and not lane.notifications


async def test_an_attempt_whose_claim_was_lost_keeps_no_conversation_and_reports_nothing(lane, monkeypatch):
    row = daily(lane)
    fake = lane.model([])
    await lane.routines.run_now(row.id, now=lane.now)
    monkeypatch.setattr(worker.routine_run, "set_conversation", AsyncMock(return_value=False))
    monkeypatch.setattr(worker.routine_run, "finish", AsyncMock(return_value=False))
    assert await lane.tick() is True
    assert not lane.chat.conversations and not lane.chat.rows
    assert not fake.requests and not lane.notifications


async def test_a_stored_schedule_that_no_longer_parses_pauses_the_routine(lane):
    row = daily(lane)
    row.timezone = "Europe/Nowhere"
    lane.now = utc("2027-03-26T06:30")
    assert await worker.plan_due(lane.now) == 0
    assert row.is_active is False and not lane.routines.runs


async def test_mail_jobs_keep_running_while_a_routine_run_waits_for_the_model(lane, fake_store, monkeypatch):
    """Two loops: the mail worker finishes its job while the routine lane is still inside the model call."""
    waiting, release, synced = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Slow(FakeMistral):
        async def stream_async(self, **kwargs):
            waiting.set()
            await release.wait()
            return await super().stream_async(**kwargs)

    fake = Slow(streams=[["Guten Morgen."]])
    monkeypatch.setattr(agent, "mistral_client", lambda: fake)
    monkeypatch.setattr(jobs.mail_env, "mail_worker_poll_seconds", 0.01)
    monkeypatch.setattr(jobs.mail_env, "mail_sync_interval_minutes", 0)

    async def sync(payload):
        synced.set()

    jobs.register_handler("test_sync", sync)
    row = daily(lane)
    await lane.routines.run_now(row.id)
    stop = asyncio.Event()
    loops = [asyncio.create_task(worker.routine_loop(stop)), asyncio.create_task(jobs.worker_loop(stop))]
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        await fake_store.enqueue("test_sync", {"account_id": "a"}, dedupe_key="test_sync:a")
        await asyncio.wait_for(synced.wait(), 5)
        run, = lane.routines.runs.values()
        assert run.status == "running" and not release.is_set()
        request, = lane.chat.rows
        assert await worker.routine_run.running_requests([run.conversation_id]) == {run.conversation_id: request.id}
        release.set()
        for _ in range(500):
            if run.status == "done":
                break
            await asyncio.sleep(0.01)
        assert run.status == "done"
        assert await worker.routine_run.running_requests([run.conversation_id]) == {}
    finally:
        stop.set()
        release.set()
        await asyncio.wait_for(asyncio.gather(*loops), 5)


async def test_the_lane_removes_old_routine_conversations_and_runs_hourly(lane, monkeypatch):
    removed = []

    async def delete(before):
        removed.append(before)
        return 0

    monkeypatch.setattr(worker.chat_conversation, "delete_routine_conversations", delete)
    t0 = lane.now
    stop = asyncio.Event()

    async def wait(stop, timeout):
        if lane.now == t0:
            lane.now = t0 + timedelta(minutes=30)
        elif lane.now == t0 + timedelta(minutes=30):
            lane.now = t0 + timedelta(minutes=60)
        else:
            stop.set()

    await worker.routine_loop(stop, clock=lane.clock, wait=wait)
    assert removed == [t0 - worker.RETENTION, t0 + timedelta(minutes=60) - worker.RETENTION]
    assert lane.routines.retention_calls == removed


async def test_a_routine_notification_queues_its_push_job(lane, fake_store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(push, "job_kind", lambda: push.JOB_KIND)
    daily(lane)
    lane.model([["Guten Morgen."]])
    lane.now = utc("2027-03-26T07:00")
    await lane.tick()

    (entry,) = lane.notifications.values()
    assert [json.loads(job.payload_json) for job in fake_store.jobs.values() if job.kind == push.JOB_KIND] == [{"notification_id": entry.id}]
