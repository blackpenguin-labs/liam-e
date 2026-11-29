"""Explicit owner export. The outcome check never sends a second create."""

from uuid import UUID

from fastapi import APIRouter
from pydantic import Field

from api.errors import refuse
from api.routers.api.v1.google_tasks.route import PrivateRoute, Selection
from api.tasks import google_export as service

router = APIRouter(route_class=PrivateRoute)


class Check(Selection):
    write_id: UUID


class Create(Check):
    occurrence_id: UUID
    occurrence_version: int = Field(ge=1)
    series_version: int = Field(ge=1)


def _unavailable():
    return refuse(409, "google_tasks_export_stale", "The selected task or Google Tasks destination changed.")


@router.post("/preview", operation_id="google_tasks_export_preview")
async def preview(body: Selection) -> service.Preview:
    try:
        return await service.preview(body.binding_id, body.revision)
    except service.ExportUnavailable:
        raise _unavailable() from None


@router.post("", operation_id="google_tasks_export_create")
async def create(body: Create) -> service.ExportOut:
    try:
        return await service.execute(
            body.binding_id, body.revision, str(body.write_id), str(body.occurrence_id),
            body.occurrence_version, body.series_version,
        )
    except service.ExportUnavailable:
        raise _unavailable() from None


@router.post("/check", operation_id="google_tasks_export_check")
async def check(body: Check) -> service.ExportOut:
    try:
        return await service.check(body.binding_id, body.revision, str(body.write_id))
    except service.ExportUnavailable:
        raise _unavailable() from None
