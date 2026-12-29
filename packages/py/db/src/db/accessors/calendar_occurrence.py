"""Calendar occurrence overlap lookups."""

from datetime import UTC, date, datetime, time

from collections.abc import Collection

from sqlalchemy import DateTime, and_, cast, false, func, literal, or_, select, tuple_

from db.engine import get_session_maker
from db.models.calendar_occurrence import CalendarOccurrence
from db.models.calendar_source import CalendarSource


def timed_overlap(start: datetime, end: datetime):
    """Match half-open intervals and points in [start, end), using the end_at index."""
    return and_(CalendarOccurrence.start_at < end, CalendarOccurrence.end_at >= start,
                or_(CalendarOccurrence.end_at > start, CalendarOccurrence.start_at == CalendarOccurrence.end_at))


_ANY = object()


def _google_scope(google_ref, always: Collection[str]):
    """Google sources only of the signed-in connection; others and ``always`` stay visible (#305)."""
    signed_in = CalendarSource.connection_ref == google_ref if google_ref is not None else false()
    return or_(CalendarSource.provider != "google", CalendarSource.id.in_(list(always)), signed_in)


async def get_visible(occurrence_id: str, *, google_ref=_ANY, always: Collection[str] = (),
                      source_ids: Collection[str] | None = None) -> CalendarOccurrence | None:
    """``source_ids`` limits the lookup to those calendars: an occurrence outside them is not
    found, exactly like one that does not exist."""
    if source_ids is not None and not source_ids:
        return None
    stmt = (select(CalendarOccurrence).join(CalendarSource, CalendarOccurrence.source_id == CalendarSource.id)
            .where(CalendarOccurrence.id == occurrence_id, CalendarSource.is_active.is_(True)))
    if source_ids is not None:
        stmt = stmt.where(CalendarOccurrence.source_id.in_(source_ids))
    if google_ref is not _ANY:
        stmt = stmt.where(_google_scope(google_ref, always))
    async with get_session_maker()() as session:
        return (await session.execute(stmt)).scalar_one_or_none()


# Chronological order for both kinds of instance: a timed one by its UTC start, an all-day one by
# midnight UTC of its first day. `sort_key` computes the same value in Python for the cursor.
_SORT = func.coalesce(CalendarOccurrence.start_at,
                      func.timezone("UTC", cast(CalendarOccurrence.start_date, DateTime())))


def sort_key(row: CalendarOccurrence) -> datetime:
    if row.start_at is not None:
        return row.start_at.astimezone(UTC)
    assert row.start_date is not None
    return datetime.combine(row.start_date, time.min, tzinfo=UTC)


async def page_visible(*, start: datetime, end: datetime, start_date: date, end_date: date,
                       source_ids: list[str] | None, after: tuple[datetime, str] | None,
                       limit: int, google_ref=_ANY, always: Collection[str] = ()) -> list[CalendarOccurrence]:
    """One page of instances from active sources that overlap the window, in chronological order.

    `after` is the (sort key, id) of the last row of the previous page; the pair is unique, so
    paging neither repeats nor skips a row that stays in the index between two pages.
    With ``google_ref`` given, Google sources show only for that connection (None: for none).
    """
    stmt = (select(CalendarOccurrence).join(CalendarSource, CalendarOccurrence.source_id == CalendarSource.id)
            .where(CalendarSource.is_active.is_(True),
                   or_(timed_overlap(start, end),
                       and_(CalendarOccurrence.start_date < end_date, CalendarOccurrence.end_date > start_date))))
    if source_ids:
        stmt = stmt.where(CalendarOccurrence.source_id.in_(source_ids))
    if google_ref is not _ANY:
        stmt = stmt.where(_google_scope(google_ref, always))
    if after:
        stmt = stmt.where(tuple_(_SORT, CalendarOccurrence.id)
                          > tuple_(literal(after[0], DateTime(timezone=True)), literal(after[1])))
    stmt = stmt.order_by(_SORT, CalendarOccurrence.id).limit(limit)
    async with get_session_maker()() as session:
        return list((await session.execute(stmt)).scalars())


async def overlapping(source_ids: list[str], *, start: datetime, end: datetime, start_date: date, end_date: date) -> list[CalendarOccurrence]:
    if not source_ids:
        return []
    stmt = select(CalendarOccurrence).where(
        CalendarOccurrence.source_id.in_(source_ids),
        or_(timed_overlap(start, end),
            and_(CalendarOccurrence.start_date < end_date, CalendarOccurrence.end_date > start_date)),
    ).order_by(CalendarOccurrence.id)
    async with get_session_maker()() as session:
        return list((await session.execute(stmt)).scalars())
