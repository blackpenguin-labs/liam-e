"""One routine: change, pause, resume, delete, run now, and list its runs.

Updating, resuming and deleting name the version the caller read. Pausing takes none, like the
other turn-off operations of the app: it always succeeds and advances the version, so a change
that read the earlier state goes stale. "Run now" queues one run for the routine lane; it never
runs in the request, and it is refused while the routine already has an open run.
"""

from datetime import UTC, datetime
from typing import Annotated

from db.accessors import routine, routine_run
from fastapi import APIRouter, Path, Query, Response

from api.errors import refuse
from api.routines import service

from .route import limit_reached
from .schemas import QuietRoute, RoutineOut, RoutineRunOut, RoutineUpdateIn, RoutineVersionIn

router = APIRouter(route_class=QuietRoute, responses={
    404: {"description": "Routine not found"},
    422: {"description": "Invalid fields; user content is not echoed"},
})
RoutineId = Annotated[str, Path(max_length=100)]
_SCHEDULE_FIELDS = frozenset({"start_local", "timezone", "rrule"})
# Fields a PATCH may set to ``null``; for every other field ``null`` means "not sent".
_NULLABLE = frozenset({"skill_id", "account_ids", "calendar_source_ids", "task_source_account_id"})


def _not_found():
    return refuse(404, "routine_not_found", "Diese Routine gibt es nicht mehr.")


def _conflict():
    return refuse(409, "routine_version_conflict", "Die Routine wurde geändert. Lade sie noch einmal.")


async def _out(row) -> RoutineOut:
    return RoutineOut.from_model(row, (await routine_run.latest_by_routine([row.id])).get(row.id))


@router.patch("", operation_id="routine_update", summary="Change a routine",
              responses={403: {"description": "An account is not granted to the chat"}, 409: {"description": "The routine changed meanwhile"}})
async def routine_update(routine_id: RoutineId, body: RoutineUpdateIn) -> RoutineOut:
    current = await routine.get(routine_id)
    if current is None:
        raise _not_found()
    if current.version != body.expected_version:
        raise _conflict()
    sent = {name: value for name, value in body.model_dump(exclude={"expected_version"}, exclude_unset=True).items()
            if value is not None or name in _NULLABLE}
    merged = {name: sent.get(name, getattr(current, name)) for name in service.FIELDS}
    now = datetime.now(UTC)
    # Accounts and calendars the routine already stores are kept as they are; only added ones are checked.
    values, next_run_at = await service.checked(merged, now=now, verify=service.SCOPE_FIELDS & set(sent), stored=current)
    try:
        row = await routine.update(routine_id, body.expected_version, next_run_at=next_run_at,
                                   reschedule=bool(_SCHEDULE_FIELDS & set(sent)), **values)
    except LookupError:
        raise _not_found() from None
    except routine.VersionConflict:
        raise _conflict() from None
    return await _out(row)


@router.delete("", operation_id="routine_delete", summary="Delete a routine and its runs", status_code=204,
               responses={409: {"description": "The routine changed meanwhile"}})
async def routine_delete(routine_id: RoutineId, body: RoutineVersionIn) -> Response:
    try:
        await routine.delete_routine(routine_id, body.expected_version)
    except LookupError:
        raise _not_found() from None
    except routine.VersionConflict:
        raise _conflict() from None
    return Response(status_code=204)


@router.post("/pause", operation_id="routine_pause", summary="Pause a routine; no version needed")
async def routine_pause(routine_id: RoutineId) -> RoutineOut:
    try:
        return await _out(await routine.pause(routine_id))
    except LookupError:
        raise _not_found() from None


@router.post("/resume", operation_id="routine_resume", summary="Resume a paused routine",
             responses={409: {"description": "The routine changed meanwhile, or the maximum of active routines is reached"}})
async def routine_resume(routine_id: RoutineId, body: RoutineVersionIn) -> RoutineOut:
    current = await routine.get(routine_id)
    if current is None:
        raise _not_found()
    schedule = service.checked_schedule(current.start_local, current.timezone, current.rrule)
    try:
        row = await routine.resume(routine_id, body.expected_version, next_run_at=schedule.next_after(datetime.now(UTC)))
    except LookupError:
        raise _not_found() from None
    except routine.VersionConflict:
        raise _conflict() from None
    except routine.ActiveLimit:
        raise limit_reached() from None
    return await _out(row)


@router.post("/run", operation_id="routine_run_now", summary="Queue one run of the routine now", status_code=202,
             responses={409: {"description": "The routine already has a queued or running run"}})
async def routine_run_now(routine_id: RoutineId) -> RoutineRunOut:
    try:
        return RoutineRunOut.from_model(await routine.run_now(routine_id))
    except LookupError:
        raise _not_found() from None
    except routine.RunActive:
        raise refuse(409, "routine_run_active", "Diese Routine läuft gerade oder wartet schon auf ihren Lauf.") from None


@router.get("/runs", operation_id="routine_runs_list", summary="List the runs of a routine, newest first")
async def routine_runs_list(routine_id: RoutineId, limit: Annotated[int, Query(ge=1, le=100)] = 20) -> list[RoutineRunOut]:
    if await routine.get(routine_id) is None:
        raise _not_found()
    return [RoutineRunOut.from_model(row) for row in await routine_run.list_for_routine(routine_id, limit=limit)]
