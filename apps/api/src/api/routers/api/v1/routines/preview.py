"""Preview the next planned times of a schedule before a routine is saved (#305).

Reads and stores nothing: it only runs the same schedule check a save does and lists the first
planned times after now, so the editor can show what "every weekday at 7" will mean.
"""

from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from api.routines import service

from .schemas import QuietRoute

router = APIRouter(route_class=QuietRoute, responses={422: {"description": "Invalid schedule; user content is not echoed"}})


class RoutinePreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_local: str = Field(min_length=16, max_length=16)
    timezone: str = Field(min_length=1, max_length=64)
    rrule: str = Field(min_length=1, max_length=200)
    count: int = Field(default=5, ge=1, le=10)


class RoutinePreviewOut(BaseModel):
    # The next planned times in UTC, earliest first; fewer than asked for if the schedule ends.
    times: list[datetime]


@router.post("", operation_id="routine_preview", summary="Preview the next planned times of a routine schedule")
async def routine_preview(body: RoutinePreviewIn) -> RoutinePreviewOut:
    schedule = service.checked_schedule(body.start_local, body.timezone, body.rrule)
    times: list[datetime] = []
    moment = datetime.now(UTC)
    while len(times) < body.count and (moment := schedule.next_after(moment)) is not None:
        times.append(moment)
    return RoutinePreviewOut(times=times)
