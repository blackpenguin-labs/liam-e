"""The owner's standing approvals for chat proposals ("Einstellungen → Chat → Freigaben").

An approved kind lets the owner's own chat turn confirm a proposal of that kind right after
storing its card (:func:`api.mail.proposals.confirm_by_standing_approval`). Browser-only. Reading
passes the ``/api/v1`` caller gate like any browser read (:mod:`api.mcp.exposure`).

Withdrawing an approval needs nothing beyond the gateway, like ``agent_access_disable``: it passes
the caller gate for every caller, takes no revision, makes no identity lookup and always succeeds.
It always advances the revision, also when the kind is not approved, so a turn-on confirmed
earlier, for example in another tab, fails as stale instead of approving the kind again. Because
every caller may withdraw, the answer only repeats the request (:class:`ChatApprovalWithdrawn`):
it names neither the kinds that stay approved nor the revision, and it is the same whether or not
the kind was approved. The owner's browser reads the new state with ``chat_approvals_get``.

Approving a kind needs the bound owner's own browser session (:mod:`api.owner_access`: no
workspace key, the bound origin, the matching identity) and the current revision. While the Users
API gives no answer, it answers 503 ``caller_identity_unavailable``, never a pass. Only the kinds in
:data:`api.mail.proposals.APPROVABLE_KINDS` are accepted: ``send``, ``unsubscribe``, ``rule``,
``preference`` and ``skill`` fail validation, and a calendar or Google Tasks ``delete`` is refused at
execution even while its kind is approved. Every answer is ``Cache-Control: no-store``.
"""

from datetime import datetime
import logging
from typing import Annotated, Literal, get_args

from db.accessors import chat_approval
from db.models.chat_approval import ChatApproval
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from api.errors import refuse
from api.mail.proposals import APPROVABLE_KINDS, ApprovableKind
from api.owner_access import OwnerCheck, OwnerVerdict, owner_binding, studio_owner_verdict

_LOG = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}
_ORDER: tuple[str, ...] = get_args(ApprovableKind)


def _refuse(status: int, code: str, message: str) -> HTTPException:
    error = refuse(status, code, message)
    error.headers = _NO_STORE
    return error


class ChatApprovalRoute(APIRoute):
    """No echo of a rejected body, fail closed on storage errors, never cached."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request):
            try:
                response = await handler(request)
            except RequestValidationError:
                raise _refuse(422, "chat_approval_invalid", "Send an approvable kind and, to approve it, the current expected_revision.") from None
            except (SQLAlchemyError, OSError):
                _LOG.warning("chat_approval=unavailable")
                raise _refuse(503, "chat_approval_unavailable", "The approvals cannot be read or changed right now.") from None
            response.headers.update(_NO_STORE)
            return response

        return guarded


router = APIRouter(route_class=ChatApprovalRoute, responses={
    503: {"description": "The approvals cannot be read or changed right now"},
})


class ChatApprovalsOut(BaseModel):
    # The approved kinds, in the fixed order of the approvable kinds.
    kinds: list[ApprovableKind]
    revision: int
    changed_at: datetime | None
    # Whether an owner is bound at all; without one no kind can be approved.
    owner_bound: bool


class ChatApprovalEnable(BaseModel):
    """Approving one kind; the owner scope and identity are not part of the contract."""

    model_config = ConfigDict(extra="forbid")

    kind: ApprovableKind
    expected_revision: Annotated[int, Field(ge=1, strict=True)]


class ChatApprovalDisable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: ApprovableKind


class ChatApprovalWithdrawn(BaseModel):
    """All a turn-off answers: the kind the caller named, now without approval.

    Nothing here depends on the stored state, so a caller that may only withdraw learns nothing
    about the other kinds, the revision or whether this kind was approved before.
    """

    kind: ApprovableKind
    approved: Literal[False] = False


def get_chat_approval_owner_verifier() -> OwnerCheck:
    return studio_owner_verdict


def _out(row: ChatApproval) -> ChatApprovalsOut:
    # A stored kind outside the approvable set never takes effect and is not reported as approved.
    return ChatApprovalsOut(
        kinds=[kind for kind in _ORDER if kind in row.kinds and kind in APPROVABLE_KINDS],
        revision=row.revision,
        changed_at=row.changed_at,
        owner_bound=owner_binding() is not None,
    )


@router.get("", operation_id="chat_approvals_get")
async def get_chat_approvals() -> ChatApprovalsOut:
    """The approved kinds; none when nothing was ever approved."""
    return _out(await chat_approval.state())


@router.post("/disable", operation_id="chat_approval_disable")
async def disable_chat_approval(body: ChatApprovalDisable) -> ChatApprovalWithdrawn:
    """Withdraw one kind's approval at once. No revision or identity check; always advances the revision.

    The answer is a bare acknowledgement; the current approvals are read with ``chat_approvals_get``.
    """
    await chat_approval.disable(body.kind)
    _LOG.info("chat_approval=disabled kind=%s", body.kind)
    return ChatApprovalWithdrawn(kind=body.kind)


@router.post("/enable", operation_id="chat_approval_enable", responses={
    403: {"description": "Not the bound owner's own browser session"},
    409: {"description": "No owner binding, or the expected revision is stale"},
    422: {"description": "Invalid body or a kind that may never be approved; the rejected payload is not echoed"},
})
async def enable_chat_approval(
    body: ChatApprovalEnable,
    request: Request,
    verify: Annotated[OwnerCheck, Depends(get_chat_approval_owner_verifier)],
) -> ChatApprovalsOut:
    """Approve one kind for all later proposals, for the verified owner holding the current revision."""
    if owner_binding() is None:
        raise _refuse(409, "chat_approval_owner_unbound", "No owner is bound to this app, so no approval can be given.")
    verdict = await verify(request)
    if verdict is OwnerVerdict.UNVERIFIED:
        # The same answer as the caller gate's, so one code has one shape on this endpoint.
        raise HTTPException(503, detail="caller_identity_unavailable", headers={**_NO_STORE, "Retry-After": "5"})
    if verdict is not OwnerVerdict.OWNER:
        raise _refuse(403, "chat_approval_owner_required", "Only the owner's own signed-in browser can give an approval.")
    try:
        row = await chat_approval.enable(body.kind, body.expected_revision)
    except chat_approval.StaleRevision:
        raise _refuse(409, "chat_approval_conflict", "The approvals were changed in the meantime. Reload and check the current state.") from None
    _LOG.info("chat_approval=enabled kind=%s", body.kind)
    return _out(row)
