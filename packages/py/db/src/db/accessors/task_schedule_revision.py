"""Transactional access to task schedule revisions."""

from sqlalchemy import exists, select
from sqlalchemy.orm import aliased
from sqlmodel.ext.asyncio.session import AsyncSession

from db.models.task_schedule_revision import TaskScheduleRevision
from db.models.task_series import TaskSeries


async def add(session: AsyncSession, revision: TaskScheduleRevision) -> None:
    session.add(revision)
    await session.flush()


async def get_by_version(session: AsyncSession, series_id: str, version: int) -> TaskScheduleRevision | None:
    query = select(TaskScheduleRevision).where(
        TaskScheduleRevision.series_id == series_id, TaskScheduleRevision.version == version
    )
    return (await session.execute(query)).scalar_one_or_none()


async def list_for_series(session: AsyncSession, series_id: str) -> list[TaskScheduleRevision]:
    query = select(TaskScheduleRevision).where(TaskScheduleRevision.series_id == series_id).order_by(TaskScheduleRevision.version)
    return list((await session.execute(query)).scalars().all())


async def current(session: AsyncSession, series_id: str) -> TaskScheduleRevision | None:
    query = select(TaskScheduleRevision).where(TaskScheduleRevision.series_id == series_id).order_by(TaskScheduleRevision.version.desc()).limit(1).execution_options(populate_existing=True)
    return (await session.execute(query)).scalar_one_or_none()


async def open_ended(session: AsyncSession, *, scope: str, starts_before: str) -> list[TaskScheduleRevision]:
    """The current revision of every live series that can still produce occurrences.

    Only a current revision without an end is listed: an ended one is materialized up to its end.
    ``starts_before`` leaves out schedules whose local start sorts at or after it.
    """
    newer = aliased(TaskScheduleRevision)
    query = select(TaskScheduleRevision).join(TaskSeries, TaskSeries.id == TaskScheduleRevision.series_id).where(
        TaskSeries.scope == scope, TaskSeries.archived.is_(False), TaskScheduleRevision.end_key.is_(None),
        TaskScheduleRevision.start_local < starts_before,
        ~exists(select(newer.id).where(newer.series_id == TaskScheduleRevision.series_id, newer.version > TaskScheduleRevision.version)),
    ).order_by(TaskScheduleRevision.id)
    return list((await session.execute(query)).scalars().all())


async def get(session: AsyncSession, revision_id: str, *, lock: bool = False) -> TaskScheduleRevision | None:
    query = select(TaskScheduleRevision).where(TaskScheduleRevision.id == revision_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalar_one_or_none()
