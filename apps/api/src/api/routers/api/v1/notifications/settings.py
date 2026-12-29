"""Which notifications the owner wants: important mail and the daily summary of due tasks.

Browser-only like the notification list: the read is in ``BROWSER_ONLY_GET_OPERATIONS`` and the
change is in ``MUTATING_OPERATIONS``, so the ``/api/v1`` caller gate refuses agent callers, and
``/api/mcp`` serves only its four mail tools. Both kinds are off until the owner turns them on.
Turning one on stores that moment: nothing older is reported afterwards. The change is guarded by
the version the caller read, and a concurrent change answers 409. The owner's time zone comes from
the browser with the change; the daily summary needs it to find the local day, so turning that kind
on without a known zone is refused. Every answer is ``Cache-Control: no-store``.
"""

from typing import Annotated

from db.accessors import notification_settings
from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from api.errors import quiet_validation_route, refuse
from api.notifications.triggers import zone_of

_NO_STORE = {"Cache-Control": "no-store"}
router = APIRouter(route_class=quiet_validation_route("notification_settings_invalid", "Diese Anfrage ist ungültig."), responses={
    409: {"description": "Expected version is stale"},
    422: {"description": "Invalid fields; the rejected payload is not echoed"},
})


class NotificationSettingsOut(BaseModel):
    important_mail: bool
    due_tasks: bool
    # The owner's time zone as the browser last reported it; null until the owner saved once.
    timezone: str | None
    version: int


class NotificationSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: Annotated[int, Field(ge=1)]
    important_mail: Annotated[bool | None, Field(strict=True)] = None
    due_tasks: Annotated[bool | None, Field(strict=True)] = None
    # An IANA zone name such as Europe/Berlin, from the browser.
    timezone: Annotated[str | None, Field(min_length=1, max_length=100)] = None


def _out(row) -> NotificationSettingsOut:
    return NotificationSettingsOut(important_mail=row.important_mail_since is not None, due_tasks=row.due_tasks_since is not None,
                                   timezone=row.timezone, version=row.version)


@router.get("", operation_id="notification_settings_get", summary="Which notifications are turned on")
async def notification_settings_get(response: Response) -> NotificationSettingsOut:
    response.headers.update(_NO_STORE)
    try:
        return _out(await notification_settings.get())
    except SQLAlchemyError:
        raise refuse(503, "notification_settings_unavailable", "Die Einstellungen sind gerade nicht erreichbar. Versuch es gleich noch einmal.") from None


@router.patch("", operation_id="notification_settings_update", summary="Turn a kind of notification on or off")
async def notification_settings_update(body: NotificationSettingsUpdate, response: Response) -> NotificationSettingsOut:
    response.headers.update(_NO_STORE)
    if body.important_mail is None and body.due_tasks is None and body.timezone is None and "timezone" not in body.model_fields_set:
        raise refuse(422, "notification_settings_invalid", "Gib mindestens eine Einstellung an.")
    if "timezone" in body.model_fields_set and (body.timezone is None or zone_of(body.timezone) is None):
        raise refuse(422, "notification_settings_invalid", "Diese Zeitzone ist unbekannt.")
    try:
        if body.due_tasks and body.timezone is None and zone_of((await notification_settings.get()).timezone) is None:
            raise refuse(422, "notification_settings_invalid", "Für die Zusammenfassung braucht liam-e deine Zeitzone.")
        row = await notification_settings.update(body.expected_version, important_mail=body.important_mail, due_tasks=body.due_tasks, timezone=body.timezone)
    except notification_settings.StaleVersion:
        raise refuse(409, "notification_settings_conflict", "Die Einstellungen wurden inzwischen geändert. Lade sie neu und wähle dann noch einmal.") from None
    except SQLAlchemyError:
        raise refuse(503, "notification_settings_unavailable", "Die Einstellungen sind gerade nicht erreichbar. Versuch es gleich noch einmal.") from None
    return _out(row)
