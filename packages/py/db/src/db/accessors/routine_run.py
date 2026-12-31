"""The queue of routine runs: claim, finish, defer, and the sweep of claims that died.

A run is claimed with ``FOR UPDATE SKIP LOCKED``, so two workers never take the same one. The claim
counts ``attempts``; finishing, deferring and attaching the conversation name that count and the
``running`` status, so a claim that was swept as stale, or deferred and claimed again, can change
nothing. A run that stays ``running`` past the caller's limit (the worker died, or was stopped,
in the middle of it) is failed as ``interrupted`` by :func:`fail_stale` and never run again: its
turn may already have stored a conversation.

Settling and the sweep store the run's notification and any request error in the same
transaction as the terminal run status.
"""

from collections.abc import Callable, Collection
from datetime import datetime, timedelta

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from db.accessors.chat_message import set_turn_error
from db.accessors.notification import Entry, create_in_session
from db.accessors.routine import OPEN_STATUSES
from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.chat_context import ChatContext
from db.models.chat_message import ChatMessage
from db.models.routine import Routine
from db.models.routine_run import RoutineRun

FINISHED_STATUSES = ("done", "failed", "skipped")


class PlanDue(Exception):
    """The routine has a planned time at or before the settlement time; plan it first, then settle."""


def _claimed(run_id: str, attempt: int):
    return (RoutineRun.id == run_id, RoutineRun.status == "running", RoutineRun.attempts == attempt)


async def get(run_id: str) -> RoutineRun | None:
    async with get_session_maker()() as session:
        return await session.get(RoutineRun, run_id)


async def claim_next(now: datetime) -> RoutineRun | None:
    """Take the oldest queued run and mark it running."""
    query = (select(RoutineRun).where(RoutineRun.status == "queued")
             .order_by(RoutineRun.planned_at, RoutineRun.id).with_for_update(skip_locked=True).limit(1))
    async with get_session_maker()() as session:
        row = (await session.execute(query)).scalar_one_or_none()
        if row is not None:
            row.status = "running"
            row.attempts += 1
            row.locked_at = now
            row.started_at = now
            await session.commit()
        return row


class ClaimLost(Exception):
    """The routine attempt no longer owns the run."""


async def attach_conversation(session: AsyncSession, run_id: str, attempt: int, conversation_id: str) -> bool:
    statement = (update(RoutineRun).where(*_claimed(run_id, attempt), RoutineRun.conversation_id.is_(None))
                 .values(conversation_id=conversation_id).returning(RoutineRun.id))
    return (await session.execute(statement)).scalar_one_or_none() is not None


async def set_conversation(run_id: str, attempt: int, conversation_id: str) -> bool:
    """Record the conversation the claimed run has just started."""
    async with get_session_maker().begin() as session:
        return await attach_conversation(session, run_id, attempt, conversation_id)


def _requests():
    return (select(ChatMessage).join(ChatContext, ChatContext.id == ChatMessage.context_id)
            .where(ChatMessage.role == "user"))


async def running_requests(conversation_ids: Collection[str]) -> dict[str, str]:
    if not conversation_ids:
        return {}
    query = (_requests().join(RoutineRun, RoutineRun.id == ChatContext.routine_run_id)
             .where(RoutineRun.status == "running", RoutineRun.conversation_id == ChatMessage.conversation_id,
                    RoutineRun.conversation_id.in_(conversation_ids))
             .with_only_columns(ChatMessage.conversation_id, ChatMessage.id))
    async with get_session_maker()() as session:
        return {conversation_id: message_id for conversation_id, message_id in await session.execute(query)}


async def _record_failure(session: AsyncSession, run: RoutineRun) -> None:
    if run.conversation_id is None:
        return
    query = (_requests().where(ChatMessage.conversation_id == run.conversation_id, ChatContext.routine_run_id == run.id)
             .with_for_update(of=ChatMessage))
    request = (await session.scalars(query)).one_or_none()
    if request is not None:
        set_turn_error(request, run.error_code)


async def finish(run_id: str, attempt: int, *, status: str, error_code: str = "", now: datetime | None = None,
                 notification: Entry | None = None, settle_clock: Callable[[], datetime] | None = None) -> bool:
    """Settle the claimed run as ``done``, ``failed`` or ``skipped``; ``False`` when the claim was lost.

    The request error and ``notification`` are stored in the same transaction, after checking
    the claim. If a write fails, the run stays ``running`` and :func:`fail_stale` reports it later.

    With ``settle_clock`` the settlement time is read inside the transaction, after the routine's
    row is locked, and the settlement is refused with :class:`PlanDue` while the routine has a
    planned time at or before it. A planner that wants to queue behind this run waits for that lock,
    so no planned time that was already due when the lock was taken can slip in between the check
    and the commit: whatever is queued behind the run is later than its ``finished_at``.
    """
    if status not in FINISHED_STATUSES:
        raise ValueError("A run ends as done, failed or skipped")
    async with get_session_maker().begin() as session:
        stamp = now or utcnow()
        if settle_clock is not None:
            routine_id = (await session.execute(
                select(RoutineRun.routine_id).where(*_claimed(run_id, attempt)))).scalar_one_or_none()
            if routine_id is None:
                return False
            row = (await session.scalars(select(Routine).where(Routine.id == routine_id).with_for_update())).one_or_none()
            stamp = settle_clock()
            if row is not None and row.is_active and row.next_run_at is not None and row.next_run_at <= stamp:
                raise PlanDue
        statement = (update(RoutineRun).where(*_claimed(run_id, attempt))
                     .values(status=status, error_code=error_code, locked_at=None, finished_at=stamp)
                     .returning(RoutineRun))
        settled = (await session.scalars(statement)).one_or_none()
        if settled is None:
            return False
        if status == "failed":
            await _record_failure(session, settled)
        if notification is not None:
            await create_in_session(session, *notification, now=stamp)
        return True


async def defer(run_id: str, attempt: int) -> bool:
    """Give up the attempt and requeue the run, or skip a scheduled run invalidated by a pause."""
    async with get_session_maker().begin() as session:
        # Take the same routine lock as pause before updating the run. Whichever writes first,
        # either the pause settles the queued run or the deferral sees the pause and skips it.
        active = (await session.execute(
            select(Routine.is_active).join(RoutineRun, RoutineRun.routine_id == Routine.id)
            .where(*_claimed(run_id, attempt), RoutineRun.origin == "schedule")
            .with_for_update(of=Routine))).scalar_one_or_none()
        # Read the run's pause marker in the update, after the routine lock has been acquired.
        skipped = (RoutineRun.origin == "schedule") & or_(active is False, RoutineRun.error_code == "routine_paused")
        statement = (update(RoutineRun).where(*_claimed(run_id, attempt))
                     .values(status=case((skipped, "skipped"), else_="queued"),
                             error_code=case((skipped, "routine_paused"), else_=RoutineRun.error_code),
                             finished_at=case((skipped, utcnow()), else_=RoutineRun.finished_at),
                             locked_at=None, started_at=None, conversation_id=None)
                     .returning(RoutineRun.id))
        return (await session.execute(statement)).scalar_one_or_none() is not None


async def fail_stale(now: datetime, *, stale_after: timedelta,
                     notification: Callable[[RoutineRun], Entry] | None = None) -> list[RoutineRun]:
    """Fail every run whose claim is older than ``stale_after`` and return those runs.

    ``notification`` names the entry for each failed run; all of them are stored in the same
    transaction as the change, so a failure leaves the runs ``running`` for the next sweep.
    """
    statement = (update(RoutineRun).where(RoutineRun.status == "running", RoutineRun.locked_at < now - stale_after)
                 .values(status="failed", error_code="interrupted", locked_at=None, finished_at=now)
                 .returning(RoutineRun))
    async with get_session_maker().begin() as session:
        rows = list((await session.scalars(statement)).all())
        session.expunge_all()
        for row in rows:
            await _record_failure(session, row)
            if notification is not None:
                await create_in_session(session, *notification(row), now=now)
        return rows


def _reported_run(row: RoutineRun) -> RoutineRun:
    # While the claim is still running, the pause marker only decides whether it can be requeued.
    if row.status == "running" and row.error_code == "routine_paused":
        return row.model_copy(update={"error_code": ""})
    return row


async def list_for_routine(routine_id: str, *, limit: int) -> list[RoutineRun]:
    """The routine's runs, newest first."""
    query = (select(RoutineRun).where(RoutineRun.routine_id == routine_id)
             .order_by(RoutineRun.created_at.desc(), RoutineRun.id.desc()).limit(limit))
    async with get_session_maker()() as session:
        return [_reported_run(row) for row in (await session.scalars(query)).all()]


async def latest_by_routine(routine_ids: Collection[str]) -> dict[str, RoutineRun]:
    """The run that says where each given routine stands: its open run, else the one that ended last.

    A routine has at most one open run (``queued`` or ``running``), and that one is returned while
    it exists, whatever was recorded since: a planned time that arrives during a run is stored as a
    newer ``skipped`` row, and the run the owner is waiting for must not disappear behind it. Once
    nothing is open, the run that ended last is returned, which is the run that was open and not
    the planned time skipped while it ran.
    """
    if not routine_ids:
        return {}
    query = (select(RoutineRun).where(RoutineRun.routine_id.in_(sorted(routine_ids)))
             .ext(distinct_on(RoutineRun.routine_id))
             .order_by(RoutineRun.routine_id, RoutineRun.status.in_(OPEN_STATUSES).desc(),
                       func.coalesce(RoutineRun.finished_at, RoutineRun.created_at).desc(),
                       RoutineRun.created_at.desc(), RoutineRun.id.desc()))
    async with get_session_maker()() as session:
        return {row.routine_id: _reported_run(row) for row in (await session.scalars(query)).all()}


async def cleanup(before: datetime) -> int:
    """Remove settled runs that ended before ``before``."""
    statement = delete(RoutineRun).where(RoutineRun.status.in_(FINISHED_STATUSES), RoutineRun.finished_at < before)
    async with get_session_maker().begin() as session:
        return (await session.execute(statement)).rowcount
