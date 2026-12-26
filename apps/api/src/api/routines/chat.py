"""Chat reads and proposals for routines (#305): ``list_routines`` and ``propose_routine``.

A routine is the owner's own stored prompt that the worker runs on a schedule, so the chat only
prepares a card; nothing exists before the owner's click, and no standing approval ever covers it.

**Scopes.** A turn reads its accounts, its calendars and its task scope, and a routine it lists,
proposes or confirms never reaches further (:class:`TurnScopes`, :func:`scope_refusal`). A routine
outside them is neither listed nor changed, as if it did not exist. "Every account of the chat
grant" (``account_ids`` ``None``) is inside a turn only when the turn follows the whole grant
itself, and "every readable calendar" (``calendar_source_ids`` ``None``) only when the turn reads
every calendar the chat can read. The same check runs when the card is confirmed, against the
scopes stored on the turn context (``proposals._confirm_routine``).

**Request.** A card needs a word of the owner's own in the stored user message of the turn
(:func:`requested`), as a mail rule does: a routine word, a recurrence word, or the name of the
saved routine a change is about together with an action word. The server reads no sentence; what
the message asks for is the model's decision, and the card does nothing before the owner's click.
Who wrote the message is checked by the caller.

**No mail account.** A routine may name no mail account at all (``account_ids`` ``[]``): it reads
tasks or calendars only. That is inside every turn, so such a routine can be proposed, changed,
paused, resumed and deleted while the chat grant is empty.

A routine run never gets these tools (``UNATTENDED_EXCLUDED_TOOLS``), so a run cannot set up
another one. Routine names and prompts reach the model as untrusted data.
"""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from db.accessors import calendar_source, routine, routine_run, skill_definition
from fastapi import HTTPException
from pydantic import ValidationError

from api.routines import service
from api.routines.command import RoutineCommand, RoutineSnapshot

_EDITABLE = ("name", "prompt", "account_ids", "calendar_source_ids", "task_source", "task_source_account_id",
             "start_local", "timezone", "rrule")
_ALLOWED = frozenset(_EDITABLE) | {"action", "routine_id", "expected_version", "skill", "reason"}
ACTIONS = ("create", "update", "pause", "resume", "delete")

# What the stored user message must hold before a routine card is stored: one word from the fixed
# lists below, as a mail rule needs "Regel" or "rule" (``agent_tools._RULE_WORD``). The server
# parses no sentence. Whether a message that passes is a request, a question or a refusal is the
# model's decision (system prompt), and the card it may then store does nothing before the owner's
# click. The gate only keeps a turn whose message holds none of these words, such as one that
# reads a mail, from storing a routine card at all.
#
# The routine word: "Routine", "Routinen", "routines", also at the end of a compound.
_ROUTINE_WORD = re.compile(r"routine[ns]?\b", re.IGNORECASE)
_DAY_DE = r"montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonnabend|sonntag"
_DAY_EN = r"monday|tuesday|wednesday|thursday|friday|saturday|sunday"
# A recurrence word: a frequency ("täglich", "weekly", "zweiwöchentlich", "biweekly"), "jeden",
# "every" or "each", "immer" or "always", a weekday, the working week or the weekend, a time of day
# said as a habit ("morgens", "evenings", "montagmorgens"), a count per period ("einmal pro
# Woche", "once a week", "twice per month"), and the German interval "alle … Stunden", "Tage",
# "Wochen" or "Monate".
_RECURRENCE_WORD = re.compile(
    r"\b(?:"
    r"jede[mnrs]?|immer|stets"
    r"|(?:(?:\d+-?|zwei|drei|vier|vierzehn|halb|viertel)?(?:t(?:ä|ae)glich|w(?:ö|oe)chentlich|monatlich|j(?:ä|ae)hrlich)"
    r"|st(?:ü|ue)ndlich|regelm(?:ä|ae)(?:ß|ss)ig|wiederkehrend)(?:e[mnrs]?)?"
    r"|wiederhol(?:e|en|t|ung|ungen)"
    rf"|(?:{_DAY_DE})s?"
    r"|(?:werk|wochen|arbeits)tag(?:s|e|en)?|werkt(?:ä|ae)glich|wochenenden?"
    r"|morgens|vormittags|mittags|nachmittags|abends|nachts"
    rf"|(?:{_DAY_DE}|werktag|wochenende?)(?:morgen|vormittag|mittag|nachmittag|abend|nacht)s"
    r"|(?:ein|zwei|drei|vier|\d+)\s?mal\s+(?:pro|je|die|im|am|in\s+der|jede[mnrs]?)\s+(?:tag|woche|monat|stunde)"
    r"|alle\s+(?:\w+\s+)?(?:stunden|tage|wochen|monate)"
    r"|every|each|always"
    r"|(?:bi|semi)?(?:daily|weekly|monthly|hourly)|fortnightly|quarterly|yearly|annually|nightly|regularly|recurring|repeat(?:s|ed|ing|edly)?"
    rf"|(?:{_DAY_EN})s?"
    r"|weekdays?|workdays?|business\s+days?|weekends?"
    r"|mornings|afternoons|evenings|nights"
    r"|(?:once|twice|\d+\s+times|(?:two|three|four)\s+times)\s+(?:a|an|per|each|every)\s+(?:day|week|month|hour)"
    r")\b",
    re.IGNORECASE)
# An action word, for a message that names a saved routine without calling it one ("Pause AI",
# "Benenne die Morgenlage um"). German verbs come with the prefixes they take ("anhalten" and
# "halte … an", "fortsetzen", "umbenennen"); any ending counts. Ending and continuing a routine
# are covered too ("beende", "höre … auf", "mach weiter", "führe … fort", "ending", "continue").
_ACTION_WORD = re.compile(
    r"\b(?:"
    r"(?:an|ab|aus|ein|um|fort|weiter|de|re)?"
    r"(?:paus|stopp|halt|schalt|setz|stell|start|aktivier|(?:ä|ae)nder|l(?:ö|oe)sch|entfern|benenn|bearbeit|aktualisier|verschieb|verleg)"
    r"|(?:weiter|fort)(?:mach|f(?:ü|ue)hr)|aufh(?:ö|oe)r|beend|(?:wieder)?aufnehm|fort\b|h(?:ö|oe)re?\b(?=[^.!?]*\bauf\b)"
    r"|stop|resum|continu|activat|deactivat|reactivat|enabl|disabl|turn|switch|chang|updat|edit|renam|mov|reschedul|delet|remov|cancel|set"
    r"|end(?:s|ed|ing)?\b|finish|quit|kill"
    r")\w*",
    re.IGNORECASE)
_CONTINUE_VERB = re.compile(r"\b(?:mach|f(?:ü|ue)hr)(?:e|en|st|t)?\b", re.IGNORECASE)
_CONTINUE_PARTICLE = re.compile(r"\bweiter\b", re.IGNORECASE)


class RoutineRefused(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class TurnScopes:
    """What one turn reads: the ceiling for a routine it lists, proposes or confirms."""

    account_ids: frozenset[str]
    # The turn follows the whole chat grant: no focused account and no stored ceiling.
    whole_grant: bool
    calendar_ids: frozenset[str]
    # The turn reads every calendar the chat can read at this moment.
    every_calendar: bool
    task_scope: dict = field(default_factory=lambda: {"source": "none"})


def scopes(account_scope: dict, calendar_ids, readable_calendar_ids, task_scope: dict) -> TurnScopes:
    """The scopes of a turn from its stored account scope, calendars and task scope.

    ``account_scope`` is the ``account_scope_json`` of the turn context: ``selection`` names a
    focused account, ``limit`` the ceiling of a routine run. ``readable_calendar_ids`` are the
    calendars the chat can read now.
    """
    calendars = frozenset(calendar_ids)
    return TurnScopes(
        account_ids=frozenset(account_scope.get("account_ids") or ()),
        whole_grant=account_scope.get("selection") is None and "limit" not in account_scope,
        calendar_ids=calendars, every_calendar=set(readable_calendar_ids) <= calendars,
        task_scope=task_scope if isinstance(task_scope, dict) else {"source": "none"})


async def turn_scopes(ctx) -> TurnScopes:
    account_scope: dict = {"account_ids": list(ctx.account_ids), "selection": ctx.account_id}
    if ctx.unattended:
        # A routine run holds a ceiling of its own and never follows the grant as such.
        account_scope["limit"] = list(ctx.account_ids)
    return scopes(account_scope, ctx.calendar_source_ids, await calendar_source.readable_ids(None), ctx.task_scope)


def _tasks_inside(source: str, account_id: str | None, held: TurnScopes) -> bool:
    """Whether a routine's task scope reads no task the turn's task scope leaves out."""
    turn = held.task_scope.get("source", "none")
    if source == "none":
        return True
    if source == "account" and account_id not in held.account_ids:
        return False
    if turn == "all":
        return True
    if source == "unlinked":
        return turn in ("unlinked", "account_and_unlinked")
    if source == "account":
        return turn in ("account", "account_and_unlinked") and held.task_scope.get("account_id") == account_id
    return False


def scope_refusal(values, held: TurnScopes) -> str | None:
    """The code that refuses a routine reaching beyond the turn, or ``None`` when it stays inside.

    ``values`` is a routine row, a snapshot or a command: anything with the four scope fields.
    """
    accounts = values.account_ids
    if (not held.whole_grant) if accounts is None else (not set(accounts) <= held.account_ids):
        return "account_out_of_scope"
    calendars = values.calendar_source_ids
    if (not held.every_calendar) if calendars is None else (not set(calendars) <= held.calendar_ids):
        return "calendar_out_of_scope"
    if not _tasks_inside(values.task_source, values.task_source_account_id, held):
        return "task_scope_unavailable"
    return None


async def list_routines(ctx) -> list[dict]:
    held = await turn_scopes(ctx)
    rows = [row for row in await routine.list_routines() if scope_refusal(row, held) is None]
    latest = await routine_run.latest_by_routine([row.id for row in rows])
    listed = []
    for row in rows:
        data = {name: getattr(row, name) for name in ("id", "version", "name", "prompt", "skill_id", "account_ids",
                                                       "calendar_source_ids", "task_source", "task_source_account_id",
                                                       "start_local", "timezone", "rrule", "is_active")}
        data["next_run_at"] = row.next_run_at.isoformat() if row.next_run_at else None
        last = latest.get(row.id)
        data["last_run"] = {"status": last.status, "error_code": last.error_code,
                            "planned_at": last.planned_at.isoformat()} if last else None
        listed.append(data)
    return listed


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def mentions_routine(text: str) -> bool:
    """Whether the stored user message holds a routine word or a recurrence word."""
    return bool(_ROUTINE_WORD.search(text) or _RECURRENCE_WORD.search(text))


def mentions_action(text: str) -> bool:
    """Whether the stored user message holds an action word."""
    if _ACTION_WORD.search(text):
        return True
    # A separated "weiter" belongs with a preceding verb in the same sentence.
    for sentence in re.split(r"[.!?\r\n]", text):
        verb = _CONTINUE_VERB.search(sentence)
        if verb and _CONTINUE_PARTICLE.search(sentence, verb.end()):
            return True
    return False


def names(text: str, name: str) -> bool:
    """Whether the message contains the routine's whole name as words of its own.

    Any name the editor accepts counts, however short: the action word beside it is the second
    half of the gate.
    """
    wanted = " ".join(name.split()).casefold()
    return bool(wanted) and bool(re.search(rf"(?<!\w){re.escape(wanted)}(?!\w)", " ".join(text.split()).casefold()))


async def requested(text: str, arguments: dict, ctx) -> bool:
    """Whether the owner's message of this turn holds the word a routine card needs.

    A routine word or a recurrence word admits every action. Without one, a change, pause, resume
    or deletion passes when the message names the saved routine it is about, for a routine this
    turn may see, together with an action word. What the message asks for is not read here.
    """
    if not isinstance(text, str):
        return False
    if mentions_routine(text):
        return True
    routine_id = arguments.get("routine_id")
    if arguments.get("action", "create") == "create" or not _text(routine_id) or not mentions_action(text):
        return False
    row = await routine.get(routine_id)
    return row is not None and scope_refusal(row, await turn_scopes(ctx)) is None and names(text, row.name)


async def prepare(arguments: dict, ctx) -> RoutineCommand:
    """Build the card's command from the model's arguments, inside the turn's own scopes."""
    if set(arguments) - _ALLOWED:
        raise RoutineRefused("routine_invalid")
    action = arguments.get("action", "create")
    if action not in ACTIONS:
        raise RoutineRefused("routine_invalid")
    edits = {name: arguments[name] for name in _EDITABLE if name in arguments}
    skill_slug = arguments.get("skill")
    held = await turn_scopes(ctx)
    previous = None
    if action == "create":
        if arguments.keys() & {"routine_id", "expected_version"}:
            raise RoutineRefused("routine_invalid")
        # The defaults are the turn's own scopes, named one by one where the turn reads less than
        # the chat could: a focused account, or fewer calendars than are readable. A turn without
        # a mail account (an empty chat grant) gets a routine without one, for tasks or calendars.
        values: dict = {"account_ids": sorted(held.account_ids),
                        "calendar_source_ids": None if held.every_calendar else sorted(held.calendar_ids),
                        "task_source": "none", "task_source_account_id": None, "skill_id": None, "is_active": True} | edits
        values.setdefault("timezone", ctx.calendar_timezone)
    else:
        routine_id, version = arguments.get("routine_id"), arguments.get("expected_version")
        if not _text(routine_id) or type(version) is not int or version < 1:
            raise RoutineRefused("routine_invalid")
        row = await routine.get(routine_id)
        # A routine that reads more than this turn does not exist for it, whatever the change.
        if row is None or scope_refusal(row, held) is not None:
            raise RoutineRefused("routine_not_found")
        if row.version != version:
            raise RoutineRefused("routine_version_conflict")
        previous = RoutineSnapshot.model_validate(row, from_attributes=True)
        if action == "update":
            if not edits and skill_slug is None:
                raise RoutineRefused("routine_invalid")
        elif edits or skill_slug is not None:
            raise RoutineRefused("routine_invalid")
        values = previous.model_dump(exclude={"id", "version"})
        values |= edits
        if action in ("pause", "resume"):
            values["is_active"] = action == "resume"
    skill_name = None
    if skill_slug is not None and action in ("create", "update"):
        skill = await skill_definition.get_skill(skill_slug) if _text(skill_slug) else None
        if skill is None:
            raise RoutineRefused("skill_not_found")
        values["skill_id"] = skill.id
    if values.get("skill_id"):
        skill = await skill_definition.get_skill(values["skill_id"])
        skill_name = skill.name if skill else None
    try:
        command = RoutineCommand.model_validate(dict(values, action=action, previous=previous, skill_name=skill_name), strict=True)
    except ValidationError:
        raise RoutineRefused("routine_invalid") from None
    # The complete values the card names must stay inside what this turn reads, whether the model
    # supplied them, a default filled them in or the stored routine carried them forward. An
    # empty account list is a selection like any other: the routine reads no mail, which is
    # inside every turn, also one whose chat grant is empty.
    if (code := scope_refusal(command, held)) is not None:
        raise RoutineRefused(code)
    if action in ("create", "update", "resume"):
        # The complete values the card shows must be storable: schedule, scopes and skill.
        try:
            await service.checked(command.values(), now=datetime.now(UTC),
                                  verify=service.SCOPE_FIELDS if action == "create" else service.SCOPE_FIELDS & set(edits) | ({"skill_id"} if skill_slug is not None else set()))
        except HTTPException as error:
            detail = error.detail if isinstance(error.detail, dict) else {}
            raise RoutineRefused(detail.get("code") or "routine_invalid") from None
    if previous is not None and action == "update" and command.values() == previous.values():
        raise RoutineRefused("routine_unchanged")
    if action == "pause" and not previous.is_active or action == "resume" and previous.is_active:
        raise RoutineRefused("routine_unchanged")
    return command
