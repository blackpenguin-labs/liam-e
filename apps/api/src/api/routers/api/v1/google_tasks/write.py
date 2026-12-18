"""Browser-only changes to existing tasks and read-only outcome verification."""

from fastapi import APIRouter

from api.routers.api.v1.google_tasks.export import Check
from api.routers.api.v1.google_tasks.route import PrivateRoute
from api.tasks import google_write as service

router = APIRouter(route_class=PrivateRoute)


@router.post("", operation_id="google_tasks_write")
async def write(body: service.TaskWriteRequest) -> service.TaskWriteOut:
    return await service.execute(body)


@router.post("/check", operation_id="google_tasks_write_check")
async def check(body: Check) -> service.TaskWriteOut:
    return await service.check(body.binding_id, body.revision, str(body.write_id))
