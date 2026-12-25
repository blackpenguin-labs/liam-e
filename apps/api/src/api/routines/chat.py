"""Chat reads and proposals for routines (#305): ``list_routines`` and ``propose_routine``.

A routine is the owner's own stored prompt that the worker runs on a schedule, so the chat only
prepares a card; nothing exists before the owner's click, and no standing approval ever covers it.
The scopes a card may name stay inside what this turn reads: accounts of the turn, its calendars
and its task scope. A routine run never gets these tools (``UNATTENDED_EXCLUDED_TOOLS``), so a run
cannot set up another one. Routine names and prompts reach the model as untrusted data.
"""

from datetime import UTC, datetime
from typing import Any

from db.accessors import routine, routine_run, skill_definition
from fastapi import HTTPException
from pydantic import ValidationError

from api.routines import service
from api.routines.command import RoutineCommand, RoutineSnapshot

_EDITABLE = ("name", "prompt", "account_ids", "calendar_source_ids", "task_source", "task_source_account_id",
             "start_local", "timezone", "rrule")
_ALLOWED = frozenset(_EDITABLE) | {"action", "routine_id", "expected_version", "skill", "reason"}


class RoutineRefused(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _visible(row, account_ids: list[str]) -> bool:
    """A routine the turn may see: it follows the whole grant, or names only accounts of the turn."""
    return row.account_ids is None or set(row.account_ids) <= set(account_ids)


async def list_routines(account_ids: list[str]) -> list[dict]:
    rows = [row for row in await routine.list_routines() if _visible(row, account_ids)]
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


async def prepare(arguments: dict, ctx) -> RoutineCommand:
    """Build the card's command from the model's arguments, inside the turn's own scopes."""
    if set(arguments) - _ALLOWED:
        raise RoutineRefused("routine_invalid")
    action = arguments.get("action", "create")
    if action not in ("create", "update", "pause", "resume", "delete"):
        raise RoutineRefused("routine_invalid")
    edits = {name: arguments[name] for name in _EDITABLE if name in arguments}
    skill_slug = arguments.get("skill")
    previous = None
    if action == "create":
        if arguments.keys() & {"routine_id", "expected_version"}:
            raise RoutineRefused("routine_invalid")
        values: dict = {"account_ids": list(ctx.account_ids), "calendar_source_ids": None, "task_source": "none",
                        "task_source_account_id": None, "skill_id": None, "is_active": True} | edits
        if not ctx.account_ids and "account_ids" not in edits:
            raise RoutineRefused("routine_account_required")
        values.setdefault("timezone", ctx.calendar_timezone)
    else:
        routine_id, version = arguments.get("routine_id"), arguments.get("expected_version")
        if not _text(routine_id) or type(version) is not int or version < 1:
            raise RoutineRefused("routine_invalid")
        row = await routine.get(routine_id)
        if row is None or not _visible(row, ctx.account_ids):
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
    # Scopes the card names must stay inside what this turn reads; the run checks them again.
    if action in ("create", "update"):
        accounts = values.get("account_ids")
        if accounts is not None and (not isinstance(accounts, list) or not accounts
                                     or not all(isinstance(item, str) for item in accounts)
                                     or not set(accounts) <= set(ctx.account_ids)):
            raise RoutineRefused("account_out_of_scope" if isinstance(accounts, list) and accounts else "routine_invalid")
        calendars = values.get("calendar_source_ids")
        if "calendar_source_ids" in edits and calendars is not None and (
                not isinstance(calendars, list) or not set(calendars) <= set(ctx.calendar_source_ids)):
            raise RoutineRefused("calendar_out_of_scope")
        if "task_source" in edits or "task_source_account_id" in edits:
            if values.get("task_source", "none") != "none" and ctx.task_scope.get("source", "none") == "none":
                raise RoutineRefused("task_scope_unavailable")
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
