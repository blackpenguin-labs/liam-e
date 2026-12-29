"""Check what the owner stores on a routine, before it is stored.

The scopes of a routine are a ceiling for its runs, so they are checked twice: here against what
the chat may read now, which tells the owner about a mistake at once, and again by every run
(``chat_context.resolve``), which is the check that counts. Nothing stored here can widen a run.
"""

from datetime import datetime

from db.accessors import calendar_source, chat_settings, skill_definition

from api.errors import refuse
from api.routines.schedule import Schedule, ScheduleError, parse
from api.skills import ensure_builtin_skills
from api.skills.types import SKILL_CREATOR_SLUG

MAX_NAME = 80
MAX_PROMPT = 4000
TASK_SOURCES = ("none", "all", "unlinked", "account")
FIELDS = ("name", "prompt", "skill_id", "account_ids", "calendar_source_ids", "task_source", "task_source_account_id",
          "start_local", "timezone", "rrule")
# The fields checked against what the chat may read now.
SCOPE_FIELDS = frozenset({"skill_id", "account_ids", "calendar_source_ids", "task_source_account_id"})


def checked_schedule(start_local: str, timezone: str, rrule: str) -> Schedule:
    try:
        return parse(start_local, timezone, rrule)
    except ScheduleError as error:
        if error.code == "schedule_too_frequent":
            raise refuse(422, "schedule_too_frequent", "Eine Routine läuft höchstens einmal pro Stunde. Wähle einen größeren Abstand.") from None
        raise refuse(422, "schedule_invalid", "Der Zeitplan ist ungültig. Prüfe Startzeit, Zeitzone und Wiederholung.") from None


async def checked(values: dict, *, now: datetime, verify: frozenset[str] = SCOPE_FIELDS, stored=None) -> tuple[dict, datetime | None]:
    """Normalize and check a complete set of routine fields; returns them with the next planned time.

    ``verify`` names the scope fields to check against the current grant, calendars and skills: all
    of them for a new routine, the changed ones for an update, so renaming a routine does not fail
    on an account that lost its grant since (its runs leave that account out anyway).

    ``stored`` is the routine an update starts from. An account or calendar it already names is
    not checked again when the selection changes: taking one calendar off must not fail on, or
    drop, another one that is paused at the moment. Keeping it widens nothing, because a run reads
    a stored account or calendar only while it is granted or readable; anything the update adds is
    checked as before.
    """
    name = " ".join(values["name"].split())
    prompt = values["prompt"].strip()
    if not name or len(name) > MAX_NAME or not prompt or len(prompt) > MAX_PROMPT:
        raise refuse(422, "routine_invalid", "Gib der Routine einen Namen und einen Auftrag.")
    schedule = checked_schedule(values["start_local"], values["timezone"], values["rrule"])
    account_ids = values["account_ids"]
    task_source, task_account = values["task_source"], values["task_source_account_id"]
    if task_source not in TASK_SOURCES or (task_source == "account") != bool(task_account):
        raise refuse(422, "routine_invalid", "Die Aufgabenauswahl ist ungültig.")
    account_ids = sorted(set(account_ids)) if account_ids is not None else None
    if task_account and account_ids is not None and task_account not in account_ids:
        raise refuse(422, "routine_invalid", "Die Aufgabenauswahl ist ungültig.")
    kept_accounts = set(getattr(stored, "account_ids", None) or ())
    named = (set(account_ids or ()) - kept_accounts if "account_ids" in verify else set()) | (
        {task_account} if task_account and "task_source_account_id" in verify else set())
    if named:
        if not named <= set(await chat_settings.granted_ids()):
            raise refuse(403, "chat_account_not_granted", "Dieses Mailkonto ist für den Chat nicht freigegeben. Prüfe die Chat-Einstellungen.")
    calendar_ids = values["calendar_source_ids"]
    calendar_ids = sorted(set(calendar_ids)) if calendar_ids is not None else None
    if calendar_ids is not None and "calendar_source_ids" in verify:
        added = sorted(set(calendar_ids) - set(getattr(stored, "calendar_source_ids", None) or ()))
        if added != sorted(await calendar_source.readable_ids(None, added)):
            raise refuse(422, "routine_calendar_unavailable", "Ein gewählter Kalender ist für den Chat nicht lesbar. Prüfe die Auswahl.")
    skill_id = values["skill_id"]
    if skill_id is not None and "skill_id" in verify:
        await ensure_builtin_skills()
        skill = await skill_definition.get_skill(skill_id)
        if skill is None:
            raise refuse(404, "skill_not_found", "Dieser Skill existiert nicht mehr. Wähle einen anderen.")
        if skill.status != "active":
            raise refuse(409, "skill_disabled", "Dieser Skill ist deaktiviert. Aktiviere ihn zuerst oder wähle einen anderen.")
        if skill.origin == "builtin" and skill.slug == SKILL_CREATOR_SLUG:
            # The creator drafts from the owner's own words in a live conversation.
            raise refuse(422, "routine_skill_unsupported", "Dieser Skill lässt sich nicht in einer Routine verwenden.")
        skill_id = skill.id
    return {
        "name": name, "prompt": prompt, "skill_id": skill_id, "account_ids": account_ids,
        "calendar_source_ids": calendar_ids, "task_source": task_source, "task_source_account_id": task_account or None,
        "start_local": values["start_local"], "timezone": values["timezone"], "rrule": values["rrule"],
    }, schedule.next_after(now)
