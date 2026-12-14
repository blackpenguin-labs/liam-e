"""The self-hosted Google Calendar sign-in is visible only to the bound owner's browser (#259)."""

from fastapi import Depends, Request

from api.errors import refuse
from api.owner_access import OwnerVerdict, studio_owner_verdict

segment = "google-account"


async def require_google_calendar_owner(request: Request) -> None:
    verdict = await studio_owner_verdict(request)
    if verdict is OwnerVerdict.UNVERIFIED:
        raise refuse(503, "caller_identity_unavailable", "The owner session could not be verified.")
    if verdict is not OwnerVerdict.OWNER:
        raise refuse(403, "google_calendar_owner_required", "Use the bound owner's browser to manage Google Calendar.")


dependencies = (Depends(require_google_calendar_owner),)
