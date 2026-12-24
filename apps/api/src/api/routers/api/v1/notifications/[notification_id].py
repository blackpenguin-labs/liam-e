"""One notification: mark it read."""

from db.accessors import notification
from fastapi import APIRouter, Path, Response

from api.errors import quiet_validation_route, refuse

router = APIRouter(route_class=quiet_validation_route("notification_invalid", "Diese Anfrage ist ungültig."))


@router.post("/read", operation_id="notification_read", summary="Mark one notification read", status_code=204)
async def notification_read(notification_id: str = Path(max_length=100)) -> Response:
    if not await notification.mark_read(notification_id):
        raise refuse(404, "notification_not_found", "Diese Benachrichtigung gibt es nicht mehr.")
    return Response(status_code=204)
