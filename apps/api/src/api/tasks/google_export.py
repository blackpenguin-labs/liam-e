"""Explicit Google export with durable single-dispatch claims and read-only checks."""

import hashlib
import json
from datetime import UTC, datetime, time, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo

from db import get_session_maker
from db.accessors import google_task_export as writes, google_tasks_connection as bindings
from db.accessors import task_occurrence, task_schedule_revision, task_series
from db.models.google_task_export import GoogleTaskExport
from db.models.google_tasks_connection import GoogleTasksConnection
from db.models.task_occurrence import TaskOccurrence
from db.models.task_schedule_revision import TaskScheduleRevision
from pydantic import BaseModel
from sqlmodel.ext.asyncio.session import AsyncSession

from api.tasks import google_connection as connection
from api.tasks import google_provider as google
from api.tasks.reading import complete_in_window
from api.tasks.reconcile import ReconcileConflict, reconcile_current

HORIZON = timedelta(days=30)
RUNNING_TIMEOUT = timedelta(minutes=2)
RETRYABLE = frozenset({"not_applied", "failed"})
MATERIALIZE_LIMIT = 200


class ExportUnavailable(Exception):
    pass


class DestinationChanged(ExportUnavailable):
    pass


class ExportOut(BaseModel):
    write_id: str
    status: Literal["running", "done", "failed", "unknown", "not_applied"]
    title: str
    due: str
    matching_candidates: int | None = None
    gone: bool = False


class Candidate(BaseModel):
    occurrence_id: str
    occurrence_version: int
    series_version: int
    title: str
    due_local: str
    timed: bool
    overdue: bool
    export: ExportOut | None


class Preview(BaseModel):
    binding_id: str
    revision: int
    destination: str
    items: list[Candidate]
    unresolved: list[ExportOut]
    complete: bool


def _out(row: GoogleTaskExport, matches: int | None = None) -> ExportOut:
    gone = row.status == "gone"
    status = cast(Literal["running", "done", "failed", "unknown", "not_applied"], "done" if gone else row.status)
    return ExportOut(write_id=row.write_id, status=status, title=row.title,
                     due=row.due, matching_candidates=matches, gone=gone)


def _target(row: GoogleTasksConnection, binding_id: str, revision: int) -> tuple[str, str]:
    connection.require_current(row, binding_id, revision)
    if not row.subject or not row.export_list_id:
        raise ExportUnavailable()
    return hashlib.sha256(row.subject.encode()).hexdigest(), row.export_list_id


def _within(row: TaskOccurrence, revision: TaskScheduleRevision, now: datetime) -> tuple[bool, bool]:
    local = now.astimezone(ZoneInfo(revision.timezone or "UTC")).date()
    day = row.due_local[:10]
    return day <= (local + HORIZON).isoformat(), day < local.isoformat()


async def _extend_window(session: AsyncSession, now: datetime, before: str) -> bool:
    """Resume the task domain's own materialization, retaining any partial progress."""
    after: str | None = None
    pages = 0
    while True:
        series_page = await writes.schedules_to_expand(session, before, after=after, limit=100)
        for series_id in series_page:
            after = series_id
            locked = await task_series.get(session, "app", series_id, lock=True)
            if locked is None or locked.archived:
                continue
            revision = await task_schedule_revision.current(session, series_id)
            if revision is None or revision.end_key is not None or revision.start_local >= before:
                continue
            zone = ZoneInfo(revision.timezone or "UTC")
            day = now.astimezone(zone).date()
            # Cover the entire final local day even across a daylight-saving change.
            target = datetime.combine(day + HORIZON + timedelta(days=1), time.min, zone).astimezone(UTC)
            run_start = target - HORIZON
            while not complete_in_window([revision], day, day + HORIZON):
                if pages >= MATERIALIZE_LIMIT:
                    return False
                cursor = revision.reconcile_cursor
                end = datetime.fromisoformat(revision.reconcile_target) if revision.reconcile_target else None
                done = bool(cursor and json.loads(cursor)["position"].startswith("done"))
                advance = bool(done and end and end < target)
                try:
                    await reconcile_current(session, series_id=series_id, now=run_start,
                                            cursor=cursor if advance else None, advance=advance)
                except ReconcileConflict:
                    raise ExportUnavailable() from None
                pages += 1
        if len(series_page) < 100:
            return True

async def preview(binding_id: str, revision: int) -> Preview:
    now = datetime.now(UTC)
    # SQL bounds the scan to the outer date window. Each row is then checked in its own zone.
    before = (now.date() + timedelta(days=32)).isoformat()
    async with get_session_maker()() as session:
        row = await bindings.get(session, lock=True, include_snapshot=False)
        account_key, list_id = _target(row, binding_id, revision)
        async with connection.read_access(session, row) as access:
            destination = await google.task_list(access, list_id)
        complete = await _extend_window(session, now, before)
        existing = await writes.list_for_destination(session, account_key, list_id)
        items = []
        covered = set()
        for occurrence, series, schedule in await writes.occurrences(session, before):
            in_range, overdue = _within(occurrence, schedule, now)
            if not in_range:
                continue
            export = existing.get(occurrence.id)
            covered.add(occurrence.id)
            items.append(Candidate(
                occurrence_id=occurrence.id, occurrence_version=occurrence.version, series_version=series.version,
                title=series.title, due_local=occurrence.due_local, timed=occurrence.due_at is not None,
                overdue=overdue, export=_out(export) if export else None,
            ))
        unresolved = [_out(item) for key, item in existing.items()
                      if key not in covered and item.status in {"running", "unknown"}]
        await session.commit()
        return Preview(binding_id=binding_id, revision=revision, destination=destination.title,
                       items=items, unresolved=unresolved, complete=complete)


async def _source(
    session: AsyncSession, occurrence_id: str, occurrence_version: int, series_version: int,
) -> tuple[str, str]:
    occurrence = await task_occurrence.get(session, occurrence_id)
    if occurrence is None:
        raise ExportUnavailable()
    series = await task_series.get(session, "app", occurrence.series_id, lock=True)
    occurrence = await task_occurrence.get(session, occurrence_id)
    if (series is None or series.version != series_version or occurrence is None
            or occurrence.version != occurrence_version or occurrence.status != "open" or occurrence.due_at is not None):
        raise ExportUnavailable()
    schedule = await task_schedule_revision.get(session, occurrence.revision_id)
    if schedule is None or not _within(occurrence, schedule, datetime.now(UTC))[0]:
        raise ExportUnavailable()
    return series.title, occurrence.due_local


async def execute(
    binding_id: str, revision: int, write_id: str, occurrence_id: str,
    occurrence_version: int, series_version: int, *, destination: str, retry_of: str | None = None,
) -> ExportOut:
    # All export claims serialize under the connection lock, including duplicate submissions
    # from a different browser tab using a different client-generated UUID.
    async with get_session_maker()() as session:
        row = await bindings.get(session, lock=True, include_snapshot=False)
        account_key, list_id = _target(row, binding_id, revision)
        claimed = await writes.get(session, write_id)
        if claimed:
            if (claimed.account_key, claimed.list_id, claimed.occurrence_id) != (account_key, list_id, occurrence_id):
                raise ExportUnavailable()
            if (claimed.occurrence_version, claimed.series_version) != (occurrence_version, series_version):
                raise ExportUnavailable()
            return _out(claimed)
        existing = await writes.for_occurrence(session, account_key, list_id, occurrence_id)
        if existing and (existing.status not in RETRYABLE or retry_of != existing.write_id):
            return _out(existing)
        if existing is None and retry_of is not None:
            raise ExportUnavailable()
        if row.needs_reconnect:
            raise google.ReconnectRequired()
        title, due = await _source(session, occurrence_id, occurrence_version, series_version)
        record = GoogleTaskExport(write_id=write_id, account_key=account_key, list_id=list_id,
                                  occurrence_id=occurrence_id, occurrence_version=occurrence_version,
                                  series_version=series_version, title=title, due=due,
                                  attempt=existing.attempt + 1 if existing else 1)
        session.add(record)
        await session.commit()

    async with get_session_maker()() as session:
        row = await bindings.get(session, lock=True, include_snapshot=False)
        record = await writes.get(session, write_id)
        assert record is not None
        if record.status != "running":
            return _out(record)
        try:
            if _target(row, binding_id, revision) != (account_key, list_id):
                raise ExportUnavailable()
            await _source(session, occurrence_id, occurrence_version, series_version)
        except (connection.StaleConnection, ExportUnavailable):
            record.status = "not_applied"
        else:
            try:
                record.status = await _dispatch(row, record, destination)
            except DestinationChanged:
                record.status = "not_applied"
                await session.commit()
                raise
        session.add(record)
        await session.commit()
        return _out(record)


async def _dispatch(
    row: GoogleTasksConnection, item: GoogleTaskExport, destination: str,
) -> str:
    try:
        read_access = await connection.access_for_reads(row)
        current_list = await google.task_list(read_access, item.list_id)
        if current_list.title != destination:
            raise DestinationChanged()
        # Ensure token headroom again immediately before the non-idempotent POST.
        access = await connection.require_live(row)
    except google.ReconnectRequired:
        row.needs_reconnect = True
        return "not_applied"
    except google.ProviderUnavailable:
        return "not_applied"
    try:
        receipt = await google.insert_task(access, item.list_id, item.title, item.due)
    except (google.ReconnectRequired, google.WriteNotSent):
        # The provider refused this request, or it was never sent. A new confirmation may retry.
        return "not_applied"
    except google.WriteRejected:
        return "failed"
    except google.ProviderUnavailable:
        return "unknown"
    item.provider_task_id = receipt.id
    return "done" if receipt.matches(item.title, item.due) else "unknown"


async def check(binding_id: str, revision: int, write_id: str) -> ExportOut:
    async with get_session_maker()() as session:
        row = await bindings.get(session, lock=True, include_snapshot=False)
        account_key, list_id = _target(row, binding_id, revision)
        record = await writes.get(session, write_id)
        if record is None or (record.account_key, record.list_id) != (account_key, list_id):
            raise ExportUnavailable()
        if record.status == "running" and record.created_at + RUNNING_TIMEOUT <= datetime.now(UTC):
            record.status = "unknown"
            await session.commit()
            return _out(record)
        if record.status != "unknown":
            return _out(record)
        matches = None
        try:
            async with connection.read_access(session, row) as access:
                if record.provider_task_id:
                    readback = await google.get_task(access, list_id, record.provider_task_id)
                    if readback.id == record.provider_task_id and readback.matches(record.title, record.due):
                        record.status = "done"
                else:
                    # Without a provider ID, a matching title/date can belong to another writer.
                    matches = sum(task.title == record.title and task.due is not None and task.due.isoformat() == record.due
                                  for task in await google.tasks(access, list_id))
        except google.TaskGone:
            record.status = "gone"
        await session.commit()
        return _out(record, matches)
