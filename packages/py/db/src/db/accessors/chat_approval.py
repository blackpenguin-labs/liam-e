"""The owner's standing approvals: read before an automatic confirmation, changed by the owner.

A missing row means no kind is approved, and reading never creates one, so a fresh or migrated
installation starts with every proposal needing its click. There is deliberately no cache: every
automatic confirmation reads the one row, so a change committed here applies to the next proposal
on every app instance.

Turning a kind off takes no revision check, like the agent access switch
(:mod:`db.accessors.agent_access`): it always succeeds and always advances the revision under the
row lock, even when the kind is already off or no row exists yet, so a turn-on still holding an
older revision can never undo it. Turning a kind on is a compare-and-swap on ``revision`` under
the same row lock. :func:`permits_in_session` reads the row with a shared lock inside a proposal
claim, so a turn-off committed before the claim stops the automatic confirmation, and one that
arrives during the claim waits for it. Which kinds may be approved is the caller's rule; this
module stores what it is given.
"""

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.chat_approval import ChatApproval
from db.models.prompt_template import OWNER_SCOPE


class StaleRevision(Exception):
    """The caller's expected revision no longer matches the stored one."""


def _kind(kind: str) -> str:
    if not isinstance(kind, str) or not kind:
        raise ValueError("kind must be a non-empty string")
    return kind


async def state() -> ChatApproval:
    """The current row, or the default without approvals (revision 1) when no row exists yet."""
    async with get_session_maker()() as session:
        return await session.get(ChatApproval, OWNER_SCOPE) or ChatApproval()


async def permits_in_session(session: AsyncSession, kind: str) -> bool:
    """Whether ``kind`` is approved right now; holds a shared row lock until the caller's transaction ends."""
    row = await session.get(ChatApproval, OWNER_SCOPE, with_for_update={"read": True}, populate_existing=True)
    return row is not None and kind in row.kinds


async def _locked_row(session: AsyncSession) -> ChatApproval:
    await session.execute(
        insert(ChatApproval).values(owner_scope=OWNER_SCOPE, kinds=[], revision=1).on_conflict_do_nothing()
    )
    return await session.get(ChatApproval, OWNER_SCOPE, with_for_update=True, populate_existing=True)


async def disable(kind: str) -> ChatApproval:
    """Withdraw one kind's approval and advance the revision. No revision check; it always succeeds.

    A missing row is created without approvals and ends at revision 2, one past the implicit
    revision 1 a page shows before any row exists, so a turn-on still expecting revision 1 fails.
    """
    _kind(kind)
    async with get_session_maker().begin() as session:
        row = await _locked_row(session)
        if kind in row.kinds:
            row.kinds = [item for item in row.kinds if item != kind]
            row.changed_at = utcnow()
        row.revision += 1
        return row


async def enable(kind: str, expected_revision: int) -> ChatApproval:
    """Approve one kind while the caller still holds the current revision.

    A missing row is created without approvals and revision 1 first, so the first turn-on expects
    revision 1. Approving a kind that is already approved with the current revision changes nothing.
    """
    _kind(kind)
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("expected_revision must be a positive integer")
    async with get_session_maker().begin() as session:
        row = await _locked_row(session)
        if row.revision != expected_revision:
            raise StaleRevision(expected_revision)
        if kind not in row.kinds:
            row.kinds = sorted({*row.kinds, kind})
            row.revision += 1
            row.changed_at = utcnow()
        return row
