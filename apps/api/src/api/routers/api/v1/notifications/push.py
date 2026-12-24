"""Web Push for the owner's own browsers: subscribe this device, turn it off, test it.

Browser-only like the notification list: the read is in ``BROWSER_ONLY_GET_OPERATIONS`` and every
change is in ``MUTATING_OPERATIONS``, so the ``/api/v1`` caller gate refuses agent callers, and
``/api/mcp`` serves only its four mail tools. A device is named by its push endpoint, which only
its own browser knows; it travels in the request body, never in a URL, and no answer repeats it.

Without the VAPID configuration ``push_get`` answers ``available: false`` and subscribing or
testing answers 409 ``push_unavailable`` (:mod:`api.notifications.push`). Turning a device off
always works. A subscription belongs to the key its browser subscribed with: subscribing names
that key and answers 409 ``push_key_changed`` when it is not the configured one, and a device
stored for an earlier key reads as not subscribed. The endpoint is untrusted: one that is not
``https``, carries credentials or does not resolve to public addresses only is refused with 422
``push_endpoint_refused`` and nothing is stored. Every successful answer is
``Cache-Control: no-store``.
"""

from typing import Annotated

from db.accessors import push_subscription
from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field

from api.errors import quiet_validation_route, refuse
from api.mail.crypto import TokenEncryptionNotConfiguredError
from api.notifications import push

_NO_STORE = {"Cache-Control": "no-store"}
QuietRoute = quiet_validation_route("push_invalid", "Diese Anfrage ist ungültig.")


class PushRoute(QuietRoute):
    """No echo of a rejected body (it holds the endpoint and keys), and never cached."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def uncached(request):
            response = await handler(request)
            response.headers.update(_NO_STORE)
            return response

        return uncached


router = APIRouter(route_class=PushRoute)


class PushOut(BaseModel):
    available: bool
    # The application server key the browser subscribes with; null while push is not set up.
    public_key: str | None


class DeviceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint: Annotated[str, Field(min_length=1, max_length=push.MAX_ENDPOINT)]


class KeysIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    p256dh: Annotated[str, Field(min_length=1, max_length=200)]
    auth: Annotated[str, Field(min_length=1, max_length=100)]


class SubscribeIn(DeviceIn):
    keys: KeysIn
    # The application server key the browser subscribed with, as `push_get` gave it.
    public_key: Annotated[str, Field(min_length=1, max_length=200)]


class DetailsIn(DeviceIn):
    details: Annotated[bool, Field(strict=True)]


class DeviceOut(BaseModel):
    subscribed: bool
    # Whether this device shows what a notification is about on its lock screen.
    details: bool


def _unavailable():
    return refuse(409, "push_unavailable", "Benachrichtigungen auf Geräten sind auf diesem Server nicht eingerichtet.")


def _not_subscribed():
    return refuse(404, "push_not_subscribed", "Auf diesem Gerät sind die Benachrichtigungen nicht eingeschaltet. Schalte sie hier ein.")


@router.get("", operation_id="push_get", summary="Whether Web Push is set up, and the key to subscribe with")
async def push_get() -> PushOut:
    config = push.configuration()
    return PushOut(available=config is not None, public_key=config.public_key if config else None)


@router.post("/subscribe", operation_id="push_subscribe", summary="Subscribe this browser to Web Push", responses={
    409: {"description": "Web Push is not set up, or the browser subscribed with another key than the configured one"},
    422: {"description": "Invalid keys or a refused endpoint; the rejected payload is not echoed"},
})
async def push_subscribe(body: SubscribeIn) -> DeviceOut:
    config = push.configuration()
    if config is None:
        raise _unavailable()
    try:
        row = await push.subscribe(config, body.endpoint, body.keys.p256dh, body.keys.auth, body.public_key)
    except push.KeyChanged:
        raise refuse(409, "push_key_changed", "Die Benachrichtigungen dieser App wurden neu eingerichtet. Lade die Seite neu und schalte sie noch einmal ein.") from None
    except push.SubscriptionInvalid:
        raise refuse(422, "push_invalid", "Diese Anfrage ist ungültig.") from None
    except push.EndpointRefused:
        raise refuse(422, "push_endpoint_refused", "Dieser Browser nennt eine Adresse, an die liam-e nichts senden darf. Benachrichtigungen lassen sich hier nicht einschalten.") from None
    except TokenEncryptionNotConfiguredError:
        raise _unavailable() from None
    return DeviceOut(subscribed=True, details=row.details)


@router.post("/check", operation_id="push_subscription_check", summary="Whether this browser is subscribed, and its lock screen choice")
async def push_subscription_check(body: DeviceIn) -> DeviceOut:
    row = await push.enrolled(body.endpoint)
    return DeviceOut(subscribed=row is not None, details=bool(row and row.details))


@router.post("/details", operation_id="push_details_update", summary="Show or hide details on this device's lock screen", responses={
    404: {"description": "This browser is not subscribed"},
})
async def push_details_update(body: DetailsIn) -> DeviceOut:
    row = await push_subscription.set_details(push.endpoint_hash(body.endpoint), body.details) if await push.enrolled(body.endpoint) else None
    if row is None:
        raise _not_subscribed()
    return DeviceOut(subscribed=True, details=row.details)


@router.post("/unsubscribe", operation_id="push_unsubscribe", summary="Stop Web Push for this browser", status_code=204)
async def push_unsubscribe(body: DeviceIn) -> Response:
    await push_subscription.remove(push.endpoint_hash(body.endpoint))
    return Response(status_code=204)


@router.post("/test", operation_id="push_test", summary="Send a test message to this browser", status_code=204, responses={
    404: {"description": "This browser is not subscribed"},
    409: {"description": "Web Push is not set up"},
    410: {"description": "The push service no longer knows this browser; its subscription was removed"},
    502: {"description": "The push service refused the message or cannot be reached"},
})
async def push_test(body: DeviceIn) -> Response:
    if push.configuration() is None:
        raise _unavailable()
    outcome = await push.send_test(body.endpoint)
    if outcome is None:
        raise _not_subscribed()
    if outcome is push.Outcome.GONE:
        raise refuse(410, "push_subscription_gone", "Der Browser nimmt für dieses Gerät keine Benachrichtigungen mehr an. Schalte sie hier noch einmal ein.")
    if outcome is push.Outcome.RETRY:
        raise refuse(502, "push_unreachable", "Der Benachrichtigungsdienst des Browsers antwortet gerade nicht. Versuch es gleich noch mal.")
    if outcome is not push.Outcome.SENT:
        raise refuse(502, "push_rejected", "Der Benachrichtigungsdienst des Browsers hat die Benachrichtigung abgelehnt. Schalte die Benachrichtigungen auf diesem Gerät aus und wieder ein.")
    return Response(status_code=204)
