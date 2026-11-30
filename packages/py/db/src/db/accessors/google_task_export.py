"""Persistence for export claims and the versioned local occurrences they reference."""

from sqlalchemy import and_, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from db.models.google_task_export import GoogleTaskExport
from db.models.task_occurrence import TaskOccurrence
from db.models.task_schedule_revision import TaskScheduleRevision
from db.models.task_series import TaskSeries


async def get(session: AsyncSession, write_id: str) -> GoogleTaskExport | None:
    return await session.get(GoogleTaskExport, write_id)


async def list_for_destination(
    session: AsyncSession, account_key: str, list_id: str,
) -> dict[str, GoogleTaskExport]:
    query = select(GoogleTaskExport).where(
        GoogleTaskExport.account_key == account_key, GoogleTaskExport.list_id == list_id,
    ).order_by(GoogleTaskExport.attempt)
    rows = await session.execute(query)
    return {row.occurrence_id: row for row in rows.scalars()}


async def for_occurrence(
    session: AsyncSession, account_key: str, list_id: str, occurrence_id: str,
) -> GoogleTaskExport | None:
    query = select(GoogleTaskExport).where(
        GoogleTaskExport.account_key == account_key, GoogleTaskExport.list_id == list_id,
        GoogleTaskExport.occurrence_id == occurrence_id,
    ).order_by(GoogleTaskExport.attempt.desc()).limit(1)
    return (await session.execute(query)).scalar_one_or_none()


async def schedules_to_expand(
    session: AsyncSession, due_before: str, *, after: str | None, limit: int,
) -> list[str]:
    """Only the current, open schedule can need future occurrences."""
    current = (
        select(TaskScheduleRevision.id)
        .where(TaskScheduleRevision.series_id == TaskSeries.id)
        .order_by(TaskScheduleRevision.version.desc())
        .limit(1).correlate(TaskSeries).scalar_subquery()
    )
    materialized = select(TaskOccurrence.id).where(TaskOccurrence.revision_id == TaskScheduleRevision.id).exists()
    query = (
        select(TaskSeries.id)
        .join(TaskScheduleRevision, TaskScheduleRevision.id == current)
        .where(
            TaskSeries.scope == "app", TaskSeries.archived.is_(False),
            TaskScheduleRevision.end_key.is_(None), TaskScheduleRevision.start_local < due_before,
            or_(TaskScheduleRevision.rrule.is_not(None), ~materialized),
        )
    )
    if after is not None:
        query = query.where(TaskSeries.id > after)
    return list((await session.execute(query.order_by(TaskSeries.id).limit(limit))).scalars())


async def occurrences(
    session: AsyncSession, due_before: str,
) -> list[tuple[TaskOccurrence, TaskSeries, TaskScheduleRevision]]:
    query = (
        select(TaskOccurrence, TaskSeries, TaskScheduleRevision)
        .join(TaskSeries, TaskSeries.id == TaskOccurrence.series_id)
        .join(TaskScheduleRevision, and_(TaskScheduleRevision.id == TaskOccurrence.revision_id,
                                        TaskScheduleRevision.series_id == TaskSeries.id))
        .where(TaskSeries.scope == "app", TaskOccurrence.status == "open", TaskOccurrence.due_local < due_before)
        .order_by(TaskOccurrence.due_local, TaskOccurrence.id)
    )
    return [(occurrence, series, revision) for occurrence, series, revision in (await session.execute(query)).all()]
