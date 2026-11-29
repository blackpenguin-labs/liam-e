"""Google Tasks is visible only to the bound owner's browser."""

from fastapi import Depends, Request

from api.errors import refuse
from api.owner_access import OwnerVerdict, studio_owner_verdict

segment = "google-tasks"


async def require_google_tasks_owner(request: Request) -> None:
    verdict = await studio_owner_verdict(request)
    if verdict is OwnerVerdict.UNVERIFIED:
        raise refuse(503, "caller_identity_unavailable", "The owner session could not be verified.")
    if verdict is not OwnerVerdict.OWNER:
        raise refuse(403, "google_tasks_owner_required", "Use the bound owner's browser to manage Google Tasks.")


dependencies = (Depends(require_google_tasks_owner),)
