"""Version-checked persistence of routines and the atomic step that plans their runs.

The row lock of a routine serializes everything that may open a run for it: the scheduler's
:func:`plan_run` and the owner's :func:`run_now`. Together with the partial unique index on open
runs, a routine therefore has one run at a time, whichever replica plans it.

The scheduler works in two steps so that no lock is held while a schedule is computed: it reads
the due routines (:func:`due`), computes the planned time and the next one outside the database,
and then calls :func:`plan_run`, which advances ``next_run_at`` only if the routine still holds the
planned time and the version that were read. Two workers that read the same due routine thus queue
one run, and times computed from a schedule the owner has changed meanwhile are dropped, also when
the new schedule has the same next occurrence.

Advisory lock ``380304`` serializes the changes that count active routines (create, update,
resume), so the limit holds under concurrent requests. Pausing takes no version check, like the
other turn-off operations: it always succeeds and always advances the version, so an update or a
resume that read the earlier state goes stale. It also settles the routine's queued scheduled runs
as ``skipped`` (``routine_paused``), so a resume before they are claimed does not execute them.
"""

from datetime import datetime

from sqlalchemy import case, delete, func, select, text, update as sql_update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.routine import Routine
from db.models.routine_run import RoutineRun

MAX_ACTIVE = 20
OPEN_STATUSES = ("queued", "running")
_LIMIT_LOCK_KEY = 380304
_FIELDS = frozenset({"name", "prompt", "skill_id", "account_ids", "calendar_source_ids", "task_source",
                     "task_source_account_id", "start_local", "timezone", "rrule"})


class VersionConflict(Exception):
    """The caller's expected version no longer matches the stored one."""


class ActiveLimit(Exception):
    """The installation already has the maximum number of active routines."""


class RunActive(Exception):
    """The routine already has a queued or running run."""


async def _check_limit(session: AsyncSession, *, exclude: str | None = None) -> None:
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LIMIT_LOCK_KEY})
    query = select(func.count()).select_from(Routine).where(Routine.is_active.is_(True))
    if exclude is not None:
        query = query.where(Routine.id != exclude)
    if (await session.execute(query)).scalar_one() >= MAX_ACTIVE:
        raise ActiveLimit


async def _locked(session: AsyncSession, routine_id: str) -> Routine:
    row = (await session.scalars(select(Routine).where(Routine.id == routine_id).with_for_update())).one_or_none()
    if row is None:
        raise LookupError("Routine not found")
    return row


async def list_routines() -> list[Routine]:
    async with get_session_maker()() as session:
        return list((await session.scalars(select(Routine).order_by(Routine.created_at, Routine.id))).all())


async def get(routine_id: str) -> Routine | None:
    async with get_session_maker()() as session:
        return await session.get(Routine, routine_id)


async def create_in_session(session: AsyncSession, *, next_run_at: datetime | None, **values) -> Routine:
    """Store an active routine in the caller's transaction; raises :class:`ActiveLimit` at the maximum."""
    row = Routine(**values, next_run_at=next_run_at)
    await _check_limit(session)
    session.add(row)
    await session.flush()
    return row


async def create(*, next_run_at: datetime | None, **values) -> Routine:
    """Store an active routine; raises :class:`ActiveLimit` at the maximum."""
    async with get_session_maker().begin() as session:
        return await create_in_session(session, next_run_at=next_run_at, **values)


async def update_in_session(session: AsyncSession, routine_id: str, expected_version: int, *,
                            next_run_at: datetime | None = None, reschedule: bool = True, **values) -> Routine:
    """Change the given fields in the caller's transaction. With ``reschedule``, ``next_run_at`` is
    the next planned time under the new schedule and is stored only while the routine is active (a
    paused routine keeps none); without it the planned time stays as it is, so a change of the name
    alone drops no due run."""
    if not set(values) <= _FIELDS:
        raise ValueError("Unknown routine field")
    row = await _locked(session, routine_id)
    if row.version != expected_version:
        raise VersionConflict
    for key, value in values.items():
        setattr(row, key, value)
    if reschedule:
        row.next_run_at = next_run_at if row.is_active else None
    row.version += 1
    row.updated_at = utcnow()
    await session.flush()
    return row


async def update(routine_id: str, expected_version: int, *, next_run_at: datetime | None = None,
                 reschedule: bool = True, **values) -> Routine:
    """Change the given fields; see :func:`update_in_session`."""
    async with get_session_maker().begin() as session:
        row = await update_in_session(session, routine_id, expected_version, next_run_at=next_run_at,
                                      reschedule=reschedule, **values)
        session.expunge(row)
        return row


async def pause_in_session(session: AsyncSession, routine_id: str, *, expected_version: int | None = None) -> Routine:
    """Stop planning runs in the caller's transaction. The owner's own pause names no version and
    always advances it; a confirmed chat card names the version it showed."""
    row = await _locked(session, routine_id)
    if expected_version is not None and row.version != expected_version:
        raise VersionConflict
    row.is_active = False
    row.next_run_at = None
    row.version += 1
    row.updated_at = utcnow()
    # Settle queued scheduled runs and mark running ones so a later deferral skips them, even
    # after a resume. A claim can change queued to running while the pause holds the routine lock,
    # so decide which action to take in the same update. Manual runs are the owner's own request.
    queued = RoutineRun.status == "queued"
    await session.execute(sql_update(RoutineRun).where(
        RoutineRun.routine_id == routine_id, RoutineRun.status.in_(OPEN_STATUSES), RoutineRun.origin == "schedule",
    ).values(status=case((queued, "skipped"), else_=RoutineRun.status), error_code="routine_paused",
             finished_at=case((queued, row.updated_at), else_=RoutineRun.finished_at)))
    await session.flush()
    return row


async def pause(routine_id: str) -> Routine:
    """Stop planning runs. No version check; the version always advances."""
    async with get_session_maker().begin() as session:
        row = await pause_in_session(session, routine_id)
        session.expunge(row)
        return row


async def resume_in_session(session: AsyncSession, routine_id: str, expected_version: int, *,
                            next_run_at: datetime | None) -> Routine:
    await _check_limit(session, exclude=routine_id)
    row = await _locked(session, routine_id)
    if row.version != expected_version:
        raise VersionConflict
    row.is_active = True
    row.next_run_at = next_run_at
    row.version += 1
    row.updated_at = utcnow()
    await session.flush()
    return row


async def resume(routine_id: str, expected_version: int, *, next_run_at: datetime | None) -> Routine:
    async with get_session_maker().begin() as session:
        row = await resume_in_session(session, routine_id, expected_version, next_run_at=next_run_at)
        session.expunge(row)
        return row


async def delete_in_session(session: AsyncSession, routine_id: str, expected_version: int) -> None:
    row = await _locked(session, routine_id)
    if row.version != expected_version:
        raise VersionConflict
    await session.execute(delete(RoutineRun).where(RoutineRun.routine_id == routine_id))
    await session.delete(row)
    await session.flush()


async def delete_routine(routine_id: str, expected_version: int) -> None:
    """Remove the routine and its runs. Conversations its runs produced stay until retention."""
    async with get_session_maker().begin() as session:
        await delete_in_session(session, routine_id, expected_version)


async def due(now: datetime, *, limit: int = 50) -> list[Routine]:
    """Active routines whose planned time has passed, earliest first."""
    query = (select(Routine).where(Routine.is_active.is_(True), Routine.next_run_at <= now)
             .order_by(Routine.next_run_at, Routine.id).limit(limit))
    async with get_session_maker()() as session:
        return list((await session.scalars(query)).all())


async def plan_run(routine_id: str, *, expected_next_run_at: datetime, expected_version: int, planned_at: datetime,
                   next_run_at: datetime | None) -> RoutineRun | None:
    """Advance the routine to ``next_run_at`` and record the run for ``planned_at``, in one commit.

    ``None`` when another worker planned the routine first, it was paused, changed or removed
    meanwhile, or a run for that planned time exists already. ``expected_version`` is the version
    the schedule was read at: every stored change advances it, so times computed from an
    earlier recurrence are never stored. Planning itself leaves the version alone. While an earlier
    run of the routine is still open, the new one is recorded as ``skipped``
    (``previous_run_active``) instead of queued.
    """
    async with get_session_maker().begin() as session:
        claimed = (await session.execute(sql_update(Routine).where(
            Routine.id == routine_id, Routine.is_active.is_(True), Routine.next_run_at == expected_next_run_at,
            Routine.version == expected_version,
        ).values(next_run_at=next_run_at).returning(Routine.id))).scalar_one_or_none()
        if claimed is None:
            return None
        busy = (await session.execute(select(RoutineRun.id).where(
            RoutineRun.routine_id == routine_id, RoutineRun.status.in_(OPEN_STATUSES)).limit(1))).first() is not None
        row = RoutineRun(routine_id=routine_id, origin="schedule", planned_at=planned_at)
        if busy:
            row.status, row.error_code, row.finished_at = "skipped", "previous_run_active", utcnow()
        statement = insert(RoutineRun).values(**row.model_dump()).on_conflict_do_nothing().returning(RoutineRun)
        return (await session.execute(statement)).scalar_one_or_none()


async def run_now(routine_id: str, *, now: datetime | None = None) -> RoutineRun:
    """Queue a manual run; raises :class:`RunActive` while the routine has an open run."""
    async with get_session_maker().begin() as session:
        await _locked(session, routine_id)
        busy = (await session.execute(select(RoutineRun.id).where(
            RoutineRun.routine_id == routine_id, RoutineRun.status.in_(OPEN_STATUSES)).limit(1))).first() is not None
        if busy:
            raise RunActive
        row = RoutineRun(routine_id=routine_id, origin="manual", planned_at=now or utcnow())
        session.add(row)
        await session.flush()
        session.expunge(row)
        return row
