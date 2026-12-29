"""List the routines and create one.

A routine is a stored prompt the worker runs as a read-only chat turn on a schedule
(``api.routines``). Creating one starts nothing by itself: the first run comes at the first planned
time after now, and every run checks its scopes again.
"""

from datetime import UTC, datetime

from db.accessors import routine, routine_run
from fastapi import APIRouter

from api.errors import refuse
from api.routines import service

from .schemas import QuietRoute, RoutineCreateIn, RoutineOut

router = APIRouter(route_class=QuietRoute, responses={422: {"description": "Invalid fields; user content is not echoed"}})


def limit_reached():
    return refuse(409, "routine_limit", f"Mehr als {routine.MAX_ACTIVE} aktive Routinen sind nicht möglich. Pausiere oder lösche eine andere.")


@router.get("", operation_id="routines_list", summary="List the routines with their latest run")
async def routines_list() -> list[RoutineOut]:
    rows = await routine.list_routines()
    latest = await routine_run.latest_by_routine([row.id for row in rows])
    return [RoutineOut.from_model(row, latest.get(row.id)) for row in rows]


@router.post("", operation_id="routine_create", summary="Create an active routine", status_code=201,
             responses={403: {"description": "An account is not granted to the chat"},
                        409: {"description": "The maximum number of active routines is reached"}})
async def routine_create(body: RoutineCreateIn) -> RoutineOut:
    values, next_run_at = await service.checked(body.model_dump(), now=datetime.now(UTC))
    try:
        row = await routine.create(next_run_at=next_run_at, **values)
    except routine.ActiveLimit:
        raise limit_reached() from None
    return RoutineOut.from_model(row)
