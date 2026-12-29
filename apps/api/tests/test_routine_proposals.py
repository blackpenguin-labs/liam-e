"""The routine card (#305): what the chat may propose, what the card holds, and what never runs it.

Nothing exists before the owner's click, a standing approval never covers the card, a turn whose
message asks for no routine stores none, and a routine the chat lists, proposes or confirms never
reads more than the turn does. A routine run is offered neither the tool that proposes a routine
nor the one that lists them.

The cards are stored through the real ``proposals.create_proposal`` and confirmed through the real
``proposals.confirm`` on in-memory message rows (``test_chat_proposals.store``); the claim and the
finish of the card's own transaction are stand-ins that roll an uncommitted claim back.
"""

import json
from datetime import UTC, date, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import build_app
from db.accessors import calendar_source, chat_context, chat_message, chat_settings, skill_definition
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from support.routine_store import RoutineStore
from test_chat_proposals import store  # noqa: F401

from api.mail import agent_tools, proposals
from api.mail.agent_tools import TurnContext, execute_tool, tools_for_context
from api.routines import chat as routine_chat
from api.routines import service
from api.routines.command import RoutineCommand, RoutineSnapshot

DAY = date(2027, 3, 26)
REQUEST = "Fasse meine neuen Mails jeden Werktag um 7 zusammen"
CREATE = {"name": "Morgenlage", "prompt": "Fasse neue Mails zusammen.", "start_local": "2027-03-29T07:00", "timezone": "Europe/Berlin",
          "rrule": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "reason": "Jeden Werktag um 7"}
FIELDS = {key: value for key, value in CREATE.items() if key != "reason"}
GRANT = ["granted", "other"]


@pytest.fixture
def routines(monkeypatch):
    """The stored routines, the chat grant and the calendars the chat can read (``readable``)."""
    routine_store = RoutineStore(monkeypatch)
    routine_store.readable = []
    monkeypatch.setattr(chat_settings, "granted_ids", AsyncMock(return_value=list(GRANT)))
    monkeypatch.setattr(calendar_source, "readable_ids", AsyncMock(
        side_effect=lambda session, ids=None: [item for item in routine_store.readable if ids is None or item in ids]))
    skills = {
        "daily_briefing": NS(id="skill-briefing", name="Tagesbriefing", status="active", origin="builtin", slug="daily_briefing"),
        "skill-briefing": NS(id="skill-briefing", name="Tagesbriefing", status="active", origin="builtin", slug="daily_briefing"),
    }
    monkeypatch.setattr(skill_definition, "get_skill", AsyncMock(side_effect=skills.get))
    monkeypatch.setattr(service, "ensure_builtin_skills", AsyncMock())
    return routine_store


@pytest.fixture
def stored(store, monkeypatch):  # noqa: F811
    """The cards the turn stores, as real pending proposal rows."""
    cards = []
    create = proposals.create_proposal

    async def create_proposal(conversation_id, proposal, **kwargs):
        row = await create(conversation_id, proposal, **kwargs)
        cards.append((proposal, row))
        return row

    monkeypatch.setattr(proposals, "create_proposal", create_proposal)
    monkeypatch.setattr(chat_context, "is_live", AsyncMock(return_value=True))
    return cards


def scope(*, selection=None, account_ids=GRANT, calendars=(), tasks=None):
    """A stored turn context with its account, calendar and task scope."""
    account_scope = {"account_ids": [selection] if selection else list(account_ids), "selection": selection}
    return NS(conversation_id="chat", revoked=False, account_scope_json=json.dumps(account_scope),
              calendar_scope_json=json.dumps(list(calendars)), task_scope_json=json.dumps(tasks or {"source": "none"}))


class Transaction:
    """The session of one confirmation: a claim that is not committed is rolled back."""

    def __init__(self):
        self.claimed, self.committed = None, False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *error):
        if self.claimed is not None and not self.committed:
            self.claimed.proposal_status = "pending"

    async def commit(self):
        self.committed = True


@pytest.fixture
def contexts(stored, monkeypatch):
    """The stored turn contexts by id, and every claim a confirmation made with its options."""
    held = NS(rows={"context": scope()}, claims=[])

    async def claim(session, proposal_id, **options):
        held.claims.append(options)
        row = await chat_message.get_message(proposal_id)
        if row is None or row.proposal_status != "pending":
            return None
        row.proposal_status, session.claimed = "running", row
        return row

    async def finish(session, proposal_id, *, proposal_json):
        row = await chat_message.get_message(proposal_id)
        row.proposal_json, row.proposal_status = proposal_json, "done"
        return row

    monkeypatch.setattr(proposals, "get_session_maker", lambda: Transaction)
    monkeypatch.setattr(chat_message, "claim_proposal_in_session", claim)
    monkeypatch.setattr(chat_message, "finish_proposal_in_session", finish)
    monkeypatch.setattr(chat_context, "get_context_in_session", AsyncMock(side_effect=lambda session, context_id: held.rows.get(context_id)))
    return held


def owner(**kwargs) -> TurnContext:
    """A turn that follows the whole chat grant."""
    options = dict(account_ids=list(GRANT), context_id="context", calendar_timezone="Europe/Berlin")
    return TurnContext("chat", None, DAY, **(options | kwargs))


def focused(**kwargs) -> TurnContext:
    """A turn of a chat that is focused on one account."""
    return TurnContext("chat", "granted", DAY, **(dict(account_ids=["granted"], context_id="context", calendar_timezone="Europe/Berlin") | kwargs))


async def said(text: str, ctx: TurnContext) -> TurnContext:
    """Store ``text`` as the owner's message of this turn."""
    message = await chat_message.add_message(conversation_id=ctx.conversation_id, role="user", content=text, context_id=ctx.context_id)
    ctx.source_message_id = message.id
    return ctx


async def propose(arguments, text=REQUEST, ctx=None, **kwargs):
    outcome = await execute_tool("propose_routine", arguments, await said(text, ctx or owner(**kwargs)))
    return json.loads(outcome.content), outcome


async def listed(ctx) -> list[str]:
    return [item["name"] for item in json.loads((await execute_tool("list_routines", {}, ctx)).content)["untrusted_routines"]]


def snapshot_of(row) -> RoutineSnapshot:
    return RoutineSnapshot.model_validate(row, from_attributes=True)


def card(action="create", previous=None, **values):
    """A routine card as the server stores it: a new routine, or a change of ``previous``."""
    base = previous.model_dump(exclude={"id", "version"}) if previous is not None else {**FIELDS, "account_ids": ["granted"]}
    command = RoutineCommand.model_validate({**base, **values, "action": action, "previous": previous})
    return proposals.Proposal(kind="routine", reason="x", items=[], routine=command)


async def test_a_request_makes_one_pending_card_with_the_complete_values_and_nothing_exists_yet(routines, stored):
    answer, outcome = await propose({**CREATE, "skill": "daily_briefing"})
    assert answer["status"] == "pending" and outcome.proposal_message is not None
    (proposal, _), = stored
    command = proposal.routine
    assert (proposal.kind, command.action, command.previous) == ("routine", "create", None)
    assert (command.name, command.timezone, command.rrule, command.account_ids) == ("Morgenlage", "Europe/Berlin", CREATE["rrule"], GRANT)
    assert (command.skill_id, command.skill_name, command.calendar_source_ids, command.task_source) == ("skill-briefing", "Tagesbriefing", None, "none")
    assert not routines.routines


async def test_the_time_zone_defaults_to_the_calendar_time_zone(routines, stored):
    answer, _ = await propose({key: value for key, value in CREATE.items() if key != "timezone"}, calendar_timezone="Europe/Paris")
    assert answer["status"] == "pending" and stored[0][0].routine.timezone == "Europe/Paris"


async def test_a_stored_standing_approval_never_confirms_a_routine_card(routines, stored, contexts, standing_approvals):
    # The settings route refuses to store this approval; the execution path must not depend on it.
    standing_approvals.extend(["routine", *sorted(proposals.APPROVABLE_KINDS)])
    answer, outcome = await propose(CREATE)
    # The turn ran the real automatic path (``confirm_by_standing_approval``) on the stored card.
    row = outcome.proposal_message
    assert answer["status"] == "pending" and "standing_approval" not in answer
    assert row.proposal_status == "pending" and proposals.proposal_view(row).standing_approval is False
    assert contexts.claims == [] and not routines.routines
    # Asked directly for a standing confirmation, the confirm path refuses before any claim.
    with pytest.raises(proposals.StandingApprovalRefused):
        await proposals.confirm(row.id, selected_ids=[], standing=True)
    assert (await proposals.confirm_by_standing_approval(row)).proposal_status == "pending"
    assert contexts.claims == [] and not routines.routines
    # Only the owner's click creates it, and that claim names no standing approval.
    done = await proposals.confirm(row.id, selected_ids=[])
    assert done.proposal_status == "done" and proposals.proposal_view(done).standing_approval is False
    assert contexts.claims == [{}] and [item.name for item in routines.routines.values()] == ["Morgenlage"]


@pytest.mark.parametrize("action", ["update", "pause", "resume", "delete"])
async def test_a_stored_standing_approval_never_changes_a_routine(routines, stored, contexts, standing_approvals, action):
    standing_approvals.extend(["routine", *sorted(proposals.APPROVABLE_KINDS)])
    row = routines.add(account_ids=["granted"], is_active=action != "resume")
    before = row.model_dump()
    answer, outcome = await propose({"action": action, "routine_id": row.id, "expected_version": row.version, "reason": "x",
                                     **({"name": "Abendlage"} if action == "update" else {})})
    assert answer["status"] == "pending" and "standing_approval" not in answer
    assert outcome.proposal_message.proposal_status == "pending" and contexts.claims == []
    assert routines.routines[row.id].model_dump() == before


@pytest.mark.parametrize("change,expected", [
    ({"account_ids": ["granted", "stranger"]}, "account_out_of_scope"),
    ({"account_ids": "granted"}, "routine_invalid"),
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


async def test_the_card_needs_the_owners_own_message_of_this_turn(routines, stored):
    for role, conversation_id, context_id in (("tool", "chat", "context"), ("assistant", "chat", "context"),
                                               ("user", "elsewhere", "context"), ("user", "chat", "earlier")):
        message = await chat_message.add_message(conversation_id=conversation_id, role=role, content=REQUEST, context_id=context_id)
        outcome = await execute_tool("propose_routine", CREATE, owner(source_message_id=message.id))
        assert json.loads(outcome.content) == {"error": "explicit_routine_request_required"} and not stored
    for source in (None, "unknown"):
        outcome = await execute_tool("propose_routine", CREATE, owner(source_message_id=source))
        assert json.loads(outcome.content) == {"error": "explicit_routine_request_required"} and not stored


# The gate's contract (``routine_chat.requested``): the stored user message holds a word from a
# fixed list. It is a word gate like the one for mail rules, so these tests name words, never
# sentences whose meaning the model has to judge.
ROUTINE_WORDS = ["Routine", "Routinen", "routine", "routines", "ROUTINE", "Morgenroutine"]
RECURRENCE_WORDS = [
    # German
    "jede", "jeden", "jedem", "jeder", "jedes", "immer", "stets", "täglich", "taeglich", "tägliche", "wöchentlich", "woechentlich", "monatlich",
    "stündlich", "stuendlich", "regelmäßig", "regelmässig", "regelmaessig", "wiederkehrend", "wiederkehrende", "wiederhole", "Wiederholung",
    "Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonnabend", "Sonntag", "montags", "freitags",
    "Werktag", "werktags", "Werktagen", "werktäglich", "Wochentag", "wochentags", "Arbeitstage", "Wochenende", "Wochenenden",
    "morgens", "vormittags", "mittags", "nachmittags", "abends", "nachts",
    "alle 2 Stunden", "alle paar Tage", "alle Wochen", "alle drei Monate",
    # A weekday with a time of day, a frequency with a count, and a count per period
    "montagmorgens", "Sonntagabends", "werktagmorgens", "Wochenendabends", "zweiwöchentlich", "vierzehntäglich", "14-täglich", "jährlich",
    "einmal pro Woche", "einmal die Woche", "zweimal im Monat", "dreimal am Tag", "2 mal pro Tag",
    # English
    "every", "each", "always", "daily", "weekly", "monthly", "hourly", "nightly", "regularly", "recurring", "repeat", "repeating",
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday", "Mondays", "fridays",
    "weekday", "weekdays", "workday", "workdays", "business day", "business days", "weekend", "weekends",
    "mornings", "afternoons", "evenings", "nights",
    "once a week", "twice a day", "once per month", "3 times a week", "two times a day", "biweekly", "fortnightly", "quarterly", "yearly", "annually",
]
ACTION_WORDS = [
    # German, with the prefixes the verbs take
    "pausiere", "pausieren", "Pause", "stoppe", "anhalten", "halte", "abschalten", "schalte", "ausschalten", "einschalten", "fortsetzen", "setze",
    "starte", "aktiviere", "deaktivieren", "reaktiviere", "ändere", "aendere", "ändern", "lösche", "loesche", "löschen", "entferne",
    "umbenennen", "benenne", "bearbeite", "aktualisiere", "verschiebe", "verlege", "stelle", "umstellen",
    # Ending and continuing
    "beende", "beenden", "aufhören", "aufhoeren", "weitermachen", "fortführen", "weiterführen", "aufnehmen", "wiederaufnehmen", "fort",
    # English
    "pause", "pausing", "stop", "halt", "resume", "continue", "continuing", "start", "restart", "activate", "deactivate", "reactivate", "enable", "disable",
    "turn", "switch", "change", "update", "edit", "rename", "move", "reschedule", "delete", "remove", "cancel", "set",
    "end", "ending", "ended", "finish", "quit", "kill",
]
# Messages that hold no routine word, no recurrence word and no action word, also where a word
# only looks like one ("jedenfalls", "immerhin", "everyone", "Montagabend", "alle Mails").
NO_GATE_WORD = [
    "Was ist neu im Posteingang?",
    "Fasse meine neuen Mails zusammen",
    "Summarise my new mail",
    "Zeig mir alle Termine morgen",
    "Jedenfalls danke, immerhin etwas",
    "Tell everyone everything about it",
    "Was steht am Montagabend an?",
    "Antworte auf alle Mails der letzten Tage",
    "What happened today?",
    "Leg eine Regel für Newsletter an",
    "Ja, mach das",
    "Mach das. Wie geht es weiter?",
    "Was steht weiter unten?",
    "Führe die Gründe an",
    "Bis zum Ende des Monats, ich sende das",
    "Send me the offer once I know",
    "Ich höre dir zu",
    "",
]


def change_of(row, action):
    return {"action": action, "routine_id": row.id, "expected_version": row.version, "reason": "x", **({"name": "Neu"} if action == "update" else {})}


@pytest.mark.parametrize("word", ROUTINE_WORDS + RECURRENCE_WORDS)
def test_a_routine_word_or_a_recurrence_word_passes_the_gate(word):
    for text in (word, word.upper(), f"Bitte {word} um 7", f"({word})", f"at seven on {word}."):
        assert routine_chat.mentions_routine(text), text
    # The word itself counts, never a longer word that only starts or ends with it.
    assert not routine_chat.mentions_routine(f"x{word}x")


@pytest.mark.parametrize("word", ACTION_WORDS)
def test_an_action_word_is_recognised_as_one_and_is_no_routine_or_recurrence_word(word):
    for text in (word, word.capitalize(), f"Bitte {word}.", f"{word} it"):
        assert routine_chat.mentions_action(text) and not routine_chat.mentions_routine(text), text


@pytest.mark.parametrize("text", NO_GATE_WORD)
def test_a_message_without_any_of_the_words_passes_no_part_of_the_gate(text):
    assert not routine_chat.mentions_routine(text) and not routine_chat.mentions_action(text)


@pytest.mark.parametrize("text", ["Routine", "Morgenroutine", "jeden", "Montag", "werktags", "alle 2 Stunden", "every", "daily", "business days"])
@pytest.mark.parametrize("action", routine_chat.ACTIONS)
async def test_a_message_with_a_routine_or_recurrence_word_gets_the_card_of_every_action(routines, stored, text, action):
    row = routines.add(name="Wochenbericht", account_ids=["granted"], is_active=action != "resume")
    answer, _ = await propose(CREATE if action == "create" else change_of(row, action), text)
    assert answer["status"] == "pending" and stored[-1][0].routine.action == action


@pytest.mark.parametrize("text", NO_GATE_WORD + ["Bitte anhalten", "Delete it", "Mach bitte weiter"])
@pytest.mark.parametrize("action", routine_chat.ACTIONS)
async def test_a_turn_whose_message_holds_none_of_the_words_stores_no_card(routines, stored, text, action):
    """An action word alone is not enough either: it needs the name of the saved routine beside it."""
    row = routines.add(name="Wochenbericht", account_ids=["granted"], is_active=action != "resume")
    before = row.model_dump()
    answer, outcome = await propose(CREATE if action == "create" else change_of(row, action), text)
    assert answer == {"error": "explicit_routine_request_required"} and outcome.proposal_message is None and not stored
    assert routines.routines[row.id].model_dump() == before and len(routines.routines) == 1


@pytest.mark.parametrize("action", ["update", "pause", "resume", "delete"])
async def test_the_name_of_the_saved_routine_with_an_action_word_gets_the_card_of_every_change(routines, stored, action):
    # A name of two letters is one the editor accepts, so it counts.
    for name, text in (("Lage  im Büro", "Bitte die lage im   BÜRO anhalten."), ("AI", "Pause AI")):
        row = routines.add(name=name, account_ids=["granted"], is_active=action != "resume")
        answer, _ = await propose(change_of(row, action), text)
        assert answer["status"] == "pending" and stored[-1][0].routine.previous.id == row.id


@pytest.mark.parametrize("action,text", [
    ("delete", "Beende die Morgenlage"), ("pause", "Höre mit der Morgenlage auf"), ("pause", "Morgenlage aufhören"),
    ("resume", "Führe die Morgenlage fort"), ("resume", "Morgenlage weitermachen"), ("resume", "Morgenlage wiederaufnehmen"),
    ("resume", "Mach mit der Morgenlage weiter"), ("resume", "Führe die Morgenlage bitte weiter"),
    ("delete", "End the Morgenlage"), ("resume", "Continue the Morgenlage"), ("pause", "Ending the Morgenlage for now"),
])
async def test_ending_and_continuing_a_routine_by_its_name_gets_the_card(routines, stored, action, text):
    row = routines.add(name="Morgenlage", account_ids=["granted"], is_active=action != "resume")
    answer, _ = await propose(change_of(row, action), text)
    assert answer["status"] == "pending" and stored[-1][0].routine.previous.id == row.id


async def test_a_name_passes_the_gate_only_whole_with_an_action_word_and_for_the_routine_it_is_about(routines, stored):
    row = routines.add(name="Lage im Büro", account_ids=["granted"])
    other = routines.add(name="Abendlage", account_ids=["granted"])
    foreign = routines.add(name="Nachtlage", account_ids=["stranger"])

    def pause(target):
        return {"action": "pause", "routine_id": target.id, "expected_version": target.version, "reason": "x"}

    refused = {"error": "explicit_routine_request_required"}
    for arguments, text in (
        (pause(row), "Lage im Büro"),  # the name without an action word
        (pause(row), "Was ist mit Lage im Büro?"),
        (pause(row), "Bitte die Lage anhalten"),  # only a part of the name
        (pause(row), "Die Lage im Bürohaus anhalten"),  # the name inside another word
        (pause(row), "Bitte die Abendlage anhalten"),  # the name of another routine
        (CREATE, "Bitte die Lage im Büro anhalten"),  # a new routine has no saved name to go by
        # A routine this turn may not see says nothing, not even that its name was used.
        (pause(foreign), "Bitte die Nachtlage anhalten"),
        (change_of(foreign, "update"), "Mach mit der Nachtlage weiter"),
        ({**pause(row), "routine_id": "unknown"}, "Bitte die Lage im Büro anhalten"),
        ({**pause(row), "routine_id": None}, "Bitte die Lage im Büro anhalten"),
    ):
        answer, _ = await propose(arguments, text)
        assert answer == refused, text
    assert not stored and all(item.is_active for item in (row, other, foreign))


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


def narrow() -> TurnContext:
    """A chat focused on one account that reads one of two readable calendars and that account's tasks."""
    return focused(calendar_source_ids=["a"], task_scope={"source": "account", "account_id": "granted"})


def scoped_routines(routines) -> dict[str, object]:
    routines.readable = ["a", "b"]
    inside = {"account_ids": ["granted"], "calendar_source_ids": ["a"]}
    return {name: routines.add(name=name, **{**inside, **values}) for name, values in (
        ("inside", {}),
        ("inside with tasks", {"task_source": "account", "task_source_account_id": "granted"}),
        ("whole grant", {"account_ids": None}),
        ("another account", {"account_ids": ["other"]}),
        ("two accounts", {"account_ids": ["granted", "other"]}),
        ("every calendar", {"calendar_source_ids": None}),
        ("another calendar", {"calendar_source_ids": ["a", "b"]}),
        ("every task", {"task_source": "all"}),
        ("tasks without mail", {"task_source": "unlinked"}),
    )}


async def test_a_turn_lists_only_routines_that_read_no_more_than_it_does(routines, stored):
    rows = scoped_routines(routines)
    assert await listed(narrow()) == ["inside", "inside with tasks"]
    # A focused chat alone already hides a routine that follows the whole grant.
    assert "whole grant" not in await listed(focused(calendar_source_ids=["a", "b"], task_scope={"source": "all"}))
    # Fewer calendars than the chat can read hide a routine that follows every calendar.
    assert await listed(owner(calendar_source_ids=["a"], task_scope={"source": "all"})) == [
        name for name in rows if name not in ("every calendar", "another calendar")]
    # The turn that follows the whole grant, every readable calendar and every task lists them all.
    assert await listed(owner(calendar_source_ids=["a", "b"], task_scope={"source": "all"})) == list(rows)
    listing = json.loads((await execute_tool("list_routines", {}, narrow())).content)["untrusted_routines"]
    assert {"id", "version", "rrule", "timezone", "is_active", "next_run_at", "last_run"} <= set(listing[0])


async def test_a_routine_outside_the_turns_scopes_cannot_be_changed_from_it(routines, stored):
    rows = scoped_routines(routines)
    for name, row in rows.items():
        for action, extra in (("update", {"name": "Umbenannt"}), ("pause", {}), ("delete", {})):
            answer, _ = await propose({"action": action, "routine_id": row.id, "expected_version": row.version, "reason": "x", **extra},
                                      "Ändere die Routine", narrow())
            if name in ("inside", "inside with tasks"):
                assert answer["status"] == "pending", (name, action)
            else:
                assert answer == {"error": "routine_not_found"}, (name, action)
    assert {proposal.routine.previous.name for proposal, _ in stored} == {"inside", "inside with tasks"}
    assert all((row.name, row.is_active) == (name, True) for name, row in rows.items())


async def test_a_new_routine_defaults_to_the_turns_own_scopes(routines, stored):
    routines.readable = ["a", "b"]
    answer, _ = await propose(CREATE, ctx=narrow())
    command = stored[-1][0].routine
    assert answer["status"] == "pending"
    assert (command.account_ids, command.calendar_source_ids, command.task_source) == (["granted"], ["a"], "none")
    # A turn that reads every readable calendar keeps following them.
    await propose(CREATE, ctx=focused(calendar_source_ids=["b", "a"]))
    assert stored[-1][0].routine.calendar_source_ids is None


@pytest.mark.parametrize("change,expected", [
    ({"account_ids": None}, "account_out_of_scope"),
    ({"account_ids": ["granted", "other"]}, "account_out_of_scope"),
    ({"calendar_source_ids": None}, "calendar_out_of_scope"),
    ({"calendar_source_ids": ["a", "b"]}, "calendar_out_of_scope"),
    ({"task_source": "all"}, "task_scope_unavailable"),
    ({"task_source": "unlinked"}, "task_scope_unavailable"),
    ({"task_source": "account", "task_source_account_id": "other"}, "task_scope_unavailable"),
])
@pytest.mark.parametrize("action", ["create", "update"])
async def test_a_card_cannot_widen_a_routine_beyond_the_turns_scopes(routines, stored, change, expected, action):
    row = scoped_routines(routines)["inside"]
    arguments = {**CREATE, **change} if action == "create" else {"action": "update", "routine_id": row.id, "expected_version": row.version, "reason": "x", **change}
    answer, outcome = await propose(arguments, ctx=narrow())
    assert answer == {"error": expected} and outcome.proposal_message is None and not stored


async def test_a_turn_of_the_whole_grant_may_name_every_account_calendar_and_task(routines, stored):
    routines.readable = ["a"]
    answer, _ = await propose({**CREATE, "account_ids": None, "calendar_source_ids": None, "task_source": "all"},
                              ctx=owner(calendar_source_ids=["a"], task_scope={"source": "all"}))
    command = stored[-1][0].routine
    assert answer["status"] == "pending" and (command.account_ids, command.calendar_source_ids, command.task_source) == (None, None, "all")


async def test_a_click_creates_exactly_what_the_card_names_and_only_once(routines, stored, contexts):
    _, outcome = await propose({**CREATE, "skill": "daily_briefing"})
    done = await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    row, = routines.routines.values()
    assert (done.proposal_status, proposals.proposal_view(done).result.routine_id) == ("done", row.id)
    assert (row.name, row.prompt, row.account_ids, row.calendar_source_ids, row.task_source, row.skill_id, row.is_active) == (
        "Morgenlage", CREATE["prompt"], GRANT, None, "none", "skill-briefing", True)
    assert (row.start_local, row.timezone, row.rrule) == (CREATE["start_local"], "Europe/Berlin", CREATE["rrule"]) and row.next_run_at is not None
    with pytest.raises(proposals.ProposalStateError):
        await proposals.confirm(done.id, selected_ids=[])
    assert len(routines.routines) == 1


async def test_a_click_changes_pauses_resumes_and_deletes_the_version_the_card_showed(routines, stored, contexts):
    row = routines.add(account_ids=["granted"], next_run_at=datetime(2027, 3, 29, 6, tzinfo=UTC))

    async def click(action, **extra):
        _, outcome = await propose({"action": action, "routine_id": row.id, "expected_version": row.version, "reason": "x", **extra})
        return outcome.proposal_message.id

    await proposals.confirm(await click("update", name="Abendlage"), selected_ids=[])
    assert (row.name, row.version) == ("Abendlage", 2)
    stale = await click("pause")
    # The owner changes the routine before the click: the card is refused and stays pending.
    row.version += 1
    with pytest.raises(HTTPException) as refused:
        await proposals.confirm(stale, selected_ids=[])
    assert refused.value.detail["code"] == "routine_version_conflict"
    assert (await chat_message.get_message(stale)).proposal_status == "pending" and row.is_active
    await proposals.confirm(await click("pause"), selected_ids=[])
    assert (row.is_active, row.next_run_at) == (False, None)
    await proposals.confirm(await click("resume"), selected_ids=[])
    assert row.is_active and row.next_run_at is not None
    await proposals.confirm(await click("delete"), selected_ids=[])
    assert not routines.routines


async def test_a_chat_without_a_mail_account_creates_changes_pauses_resumes_and_deletes_a_routine_without_one(routines, stored, contexts, monkeypatch):
    """An empty chat grant leaves tasks and calendars: a routine for them names no mail account."""
    monkeypatch.setattr(chat_settings, "granted_ids", AsyncMock(return_value=[]))
    routines.readable = ["a"]
    contexts.rows["context"] = scope(account_ids=[], calendars=["a"], tasks={"source": "all"})

    def turn():
        return owner(account_ids=[], calendar_source_ids=["a"], task_scope={"source": "all"})

    async def click(arguments):
        answer, outcome = await propose(arguments, ctx=turn())
        assert answer["status"] == "pending", answer
        return await proposals.confirm(outcome.proposal_message.id, selected_ids=[])

    # The default of a turn without an account is a routine without one; the list may be named too.
    for accounts in ({}, {"account_ids": []}):
        await click({**CREATE, **accounts, "task_source": "all"})
    first, second = routines.routines.values()
    for row in (first, second):
        assert (row.account_ids, row.calendar_source_ids, row.task_source, row.is_active) == ([], None, "all", True)
    assert await listed(turn()) == ["Morgenlage", "Morgenlage"]

    def change(action, **extra):
        return {"action": action, "routine_id": first.id, "expected_version": first.version, "reason": "x", **extra}

    # A change that keeps the empty account scope, and one that turns a calendar-only routine out of it.
    await click(change("update", name="Aufgabenlage"))
    await click(change("update", task_source="none", calendar_source_ids=["a"]))
    assert (first.name, first.account_ids, first.calendar_source_ids, first.task_source) == ("Aufgabenlage", [], ["a"], "none")
    await click(change("pause"))
    assert not first.is_active
    await click(change("resume"))
    assert first.is_active and first.next_run_at is not None
    await click(change("delete"))
    assert list(routines.routines.values()) == [second]
    # An account is still refused while the grant holds none, as is a task account without mail.
    for arguments, expected in (({**CREATE, "account_ids": ["granted"]}, "account_out_of_scope"),
                                ({**CREATE, "task_source": "account", "task_source_account_id": "granted"}, "task_scope_unavailable")):
        answer, _ = await propose(arguments, ctx=turn())
        assert answer == {"error": expected}


async def test_a_turn_with_mail_accounts_may_still_propose_a_routine_without_one(routines, stored, contexts):
    _, outcome = await propose({**CREATE, "account_ids": []})
    assert stored[-1][0].routine.account_ids == []
    await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    row, = routines.routines.values()
    assert row.account_ids == []
    # Its task account would have to be one of its accounts, and it has none.
    answer, _ = await propose({**CREATE, "account_ids": [], "task_source": "account", "task_source_account_id": "granted"},
                              ctx=owner(task_scope={"source": "all"}))
    assert answer == {"error": "routine_invalid"}


INSIDE = {"account_ids": ["granted"], "calendar_source_ids": ["a"], "task_source": "account", "task_source_account_id": "granted"}


@pytest.mark.parametrize("values", [
    {"account_ids": None},
    {"account_ids": ["granted", "other"]},
    {"calendar_source_ids": None},
    {"calendar_source_ids": ["a", "b"]},
    {"task_source": "all", "task_source_account_id": None},
    {"task_source": "unlinked", "task_source_account_id": None},
])
async def test_a_click_confirms_no_routine_beyond_the_scopes_of_the_cards_own_turn(routines, stored, contexts, values):
    routines.readable = ["a", "b"]
    contexts.rows["context"] = scope(selection="granted", calendars=["a"], tasks={"source": "account", "account_id": "granted"})
    # Inside the turn's scopes the click creates the routine.
    fits = await proposals.create_proposal("chat", card(**INSIDE), context_id="context")
    assert (await proposals.confirm(fits.id, selected_ids=[])).proposal_status == "done" and len(routines.routines) == 1
    saved, = routines.routines.values()
    before = saved.model_dump()
    # A card that names more than its turn read is refused: as a new routine, as a change that
    # widens one, and as a pause or deletion of one that reads more.
    wider = {**INSIDE, **values}
    outside = routines.add(name="Draußen", **wider)
    for proposal in (card(**wider), card("update", snapshot_of(saved), **wider),
                     card("pause", snapshot_of(outside), is_active=False), card("delete", snapshot_of(outside))):
        row = await proposals.create_proposal("chat", proposal, context_id="context")
        with pytest.raises(proposals.ProposalContextRevokedError):
            await proposals.confirm(row.id, selected_ids=[])
        assert (await chat_message.get_message(row.id)).proposal_status == "pending"
    assert len(routines.routines) == 2 and saved.model_dump() == before and outside.is_active and outside.version == 1


async def test_a_card_for_every_calendar_is_refused_once_the_chat_can_read_more_than_its_turn_did(routines, stored, contexts):
    routines.readable = ["a"]
    contexts.rows["context"] = scope(calendars=["a"])
    _, outcome = await propose(CREATE, ctx=owner(calendar_source_ids=["a"]))
    assert stored[-1][0].routine.calendar_source_ids is None
    # Another calendar becomes readable before the click: "every calendar" now reaches past the turn.
    routines.readable = ["a", "b"]
    with pytest.raises(proposals.ProposalContextRevokedError):
        await proposals.confirm(outcome.proposal_message.id, selected_ids=[])
    assert not routines.routines
    routines.readable = ["a"]
    assert (await proposals.confirm(outcome.proposal_message.id, selected_ids=[])).proposal_status == "done"


def test_a_routines_task_scope_is_inside_a_turns_only_where_it_reads_no_other_task():
    def inside(source, account, turn, accounts=("granted",)):
        held = routine_chat.scopes({"account_ids": list(accounts), "selection": None}, [], [], turn)
        values = NS(account_ids=list(accounts), calendar_source_ids=[], task_source=source, task_source_account_id=account)
        return routine_chat.scope_refusal(values, held) is None

    every, unlinked, own = {"source": "all"}, {"source": "unlinked"}, {"source": "account", "account_id": "granted"}
    both = {"source": "account_and_unlinked", "account_id": "granted"}
    assert all(inside("none", None, turn) for turn in ({"source": "none"}, every, unlinked, own, both, {}))
    assert [inside("all", None, turn) for turn in ({"source": "none"}, every, unlinked, own, both)] == [False, True, False, False, False]
    assert [inside("unlinked", None, turn) for turn in ({"source": "none"}, every, unlinked, own, both)] == [False, True, True, False, True]
    assert [inside("account", "granted", turn) for turn in ({"source": "none"}, every, unlinked, own, both)] == [False, True, False, True, True]
    # The tasks of an account the turn does not read, whatever its task scope says.
    assert not inside("account", "other", every) and not inside("account", "other", {"source": "account", "account_id": "other"})
    # The turn of a routine run holds a ceiling of its own and never counts as the whole grant.
    limited = routine_chat.scopes({"account_ids": ["granted"], "selection": None, "limit": ["granted"]}, [], [], every)
    assert routine_chat.scope_refusal(NS(account_ids=None, calendar_source_ids=[], task_source="none", task_source_account_id=None), limited) == "account_out_of_scope"


async def test_a_routine_run_can_neither_list_nor_propose_a_routine(routines, stored):
    ctx = await said(REQUEST, owner(unattended=True))
    assert not {"propose_routine", "list_routines"} & {tool["function"]["name"] for tool in tools_for_context(ctx)}
    for name, arguments in (("propose_routine", CREATE), ("list_routines", {})):
        outcome = await execute_tool(name, arguments, ctx)
        assert json.loads(outcome.content) == {"error": "tool_unavailable_in_routine"} and outcome.proposal_message is None
    assert not stored and not routines.routines
    # The card itself is refused where every card is stored, whatever tool built it.
    proposal = card()
    assert not proposals.routine_may_propose(proposal)
    assert json.loads((await agent_tools._proposal(ctx, proposal)).content)["error"] == "proposal_unavailable_in_routine"
    assert not stored


async def test_the_owners_own_turn_is_offered_both_tools(routines):
    names = {tool["function"]["name"] for tool in tools_for_context(owner())}
    assert {"propose_routine", "list_routines"} <= names
    # A follow-up chip never leads to a routine.
    assert "propose_routine" not in agent_tools._step_tools(tools_for_context(owner()), owner())


def test_the_command_checks_that_a_change_carries_exactly_its_edits():
    snapshot = RoutineSnapshot(id="r1", version=2, is_active=True, **FIELDS)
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
