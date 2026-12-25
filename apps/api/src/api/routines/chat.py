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

**Request.** A card needs the owner's own request in the stored user message of the turn
(:func:`requested`): the message mentions a routine or a repetition, or names the routine a change
is about. Who wrote the message is checked by the caller.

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

# What the stored user message must say before a routine card is stored. The server does not parse
# sentences: it looks for the word ("Routine", "Routinen", "routines", also at the end of a
# compound) or for a repetition, which is what "summarise my new mail every weekday at 7" asks
# for. Whether a message that passes is a request, a question or a refusal is the model's decision
# (system prompt), as for mail rules. Every alternative is a literal or reads at most one word
# ahead, so the search stays linear.
_ROUTINE_WORD = re.compile(r"routine[ns]?\b", re.IGNORECASE)
_DE_UNIT = (r"(?:tag|morgen|vormittag|mittag|nachmittag|abend|nacht|woche|monat|stunde|werktag|wochentag|arbeitstag"
            r"|montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonnabend|sonntag)")
_EN_UNIT = (r"(?:day|morning|noon|afternoon|evening|night|week|workday|month|hour"
            r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday)")
_REPETITION = re.compile(
    r"\b(?:täglich|taeglich|wöchentlich|woechentlich|monatlich|stündlich|stuendlich|werktags|wochentags"
    r"|regelmäßig|regelmässig|regelmaessig|wiederkehrend"
    r"|montags|dienstags|mittwochs|donnerstags|freitags|samstags|sonntags"
    r"|morgens|vormittags|mittags|nachmittags|abends|nachts"
    r"|daily|weekly|monthly|hourly|weekdays|recurring|regularly"
    r"|mondays|tuesdays|wednesdays|thursdays|fridays|saturdays|sundays)"
    rf"|\bjede[nmrs]?\s+(?:\w+\s+)?{_DE_UNIT}"
    r"|\balle\s+(?:\w+\s+)?(?:stunden|tage|wochen|monate)\b"
    r"|\bimmer\s+(?:um|am)\b"
    rf"|\b(?:every|each)\s+(?:\w+\s+)?{_EN_UNIT}",
    re.IGNORECASE)
# A name shorter than this says too little to stand for a request.
_MIN_NAME = 3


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
    """Whether the stored user message mentions a routine or a repetition at all."""
    return bool(_ROUTINE_WORD.search(text) or _REPETITION.search(text))


def names(text: str, name: str) -> bool:
    """Whether the message contains the routine's whole name as words of its own."""
    wanted = " ".join(name.split()).casefold()
    if len(wanted) < _MIN_NAME:
        return False
    return bool(re.search(rf"(?<!\w){re.escape(wanted)}(?!\w)", " ".join(text.split()).casefold()))


async def requested(text: str, arguments: dict, ctx) -> bool:
    """Whether the owner's message of this turn asks for what the card would do.

    A new routine needs the word or a repetition in the message. A change, pause, resume or
    deletion may instead name the routine it is about, for a routine this turn may see.
    """
    if not isinstance(text, str):
        return False
    if mentions_routine(text):
        return True
    routine_id = arguments.get("routine_id")
    if arguments.get("action", "create") == "create" or not _text(routine_id):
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
        # the chat could: a focused account, or fewer calendars than are readable.
        values: dict = {"account_ids": sorted(held.account_ids),
                        "calendar_source_ids": None if held.every_calendar else sorted(held.calendar_ids),
                        "task_source": "none", "task_source_account_id": None, "skill_id": None, "is_active": True} | edits
        if not held.account_ids and "account_ids" not in edits:
            raise RoutineRefused("routine_account_required")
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
    # empty account list names nothing to read and is no selection.
    if command.account_ids is not None and not command.account_ids:
        raise RoutineRefused("routine_invalid")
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
