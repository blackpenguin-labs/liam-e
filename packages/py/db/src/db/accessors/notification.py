"""Accessor for ``notification`` rows: the owner's in-app notification list.

The unique ``dedupe_key`` is the only guard against a producer reporting one event twice; the
insert is ``ON CONFLICT DO NOTHING``, so two racing producers store one row. Nothing here reads
mail or account data: rendering text from current data belongs to the API layer.
"""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.notification import Notification

# A read or dismissed entry stays this long, then the worker cleanup removes it. Unread entries stay.
RETENTION = timedelta(days=30)
# `release` appends this and the entry's ID to a key, so a released key never equals a live one.
RELEASED_MARK = "#"


async def create(kind: str, params: dict[str, Any], target: str, dedupe_key: str, *, now: datetime | None = None) -> Notification | None:
    """Store one notification; ``None`` when the dedupe key already exists."""
    row = Notification(kind=kind, params_json=params, target=target, dedupe_key=dedupe_key, created_at=now or utcnow())
    stmt = insert(Notification).values(**row.model_dump()).on_conflict_do_nothing(index_elements=[Notification.dedupe_key]).returning(Notification)
    async with get_session_maker()() as session:
        result = (await session.execute(stmt)).scalar_one_or_none()
        await session.commit()
        return result


async def release(dedupe_key: str) -> int:
    """Free a dedupe key for the next event by renaming the stored entry's key; the entry stays listed.

    The new key carries the entry's ID, so it is as unique as the row and never collides. A key
    that holds an ongoing event is one without :data:`RELEASED_MARK`; :func:`cleanup` keeps those.
    """
    stmt = update(Notification).where(Notification.dedupe_key == dedupe_key).values(dedupe_key=Notification.dedupe_key + RELEASED_MARK + Notification.id)
    async with get_session_maker().begin() as session:
        return (await session.execute(stmt)).rowcount


async def page(cursor: tuple[datetime, str] | None, limit: int) -> tuple[list[Notification], bool]:
    """Newest first, without dismissed entries; the flag says whether older entries follow."""
    query = select(Notification).where(Notification.dismissed_at.is_(None)).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit + 1)
    if cursor is not None:
        created_at, row_id = cursor
        query = query.where(or_(Notification.created_at < created_at, and_(Notification.created_at == created_at, Notification.id < row_id)))
    async with get_session_maker()() as session:
        rows = list((await session.scalars(query)).all())
    return rows[:limit], len(rows) > limit


async def unread_count() -> int:
    query = select(func.count()).select_from(Notification).where(Notification.read_at.is_(None), Notification.dismissed_at.is_(None))
    async with get_session_maker()() as session:
        return (await session.execute(query)).scalar_one()


async def mark_read(notification_id: str, *, now: datetime | None = None) -> bool:
    """Mark one entry read (a second call keeps the first time); ``False`` when it does not exist."""
    stamp = now or utcnow()
    async with get_session_maker().begin() as session:
        row = (await session.scalars(select(Notification).where(Notification.id == notification_id).with_for_update())).one_or_none()
        if row is None or row.dismissed_at is not None:
            return False
        if row.read_at is None:
            row.read_at = stamp
        return True


async def mark_all_read(*, now: datetime | None = None) -> int:
    """Mark every unread entry read and return how many changed."""
    stmt = update(Notification).where(Notification.read_at.is_(None), Notification.dismissed_at.is_(None)).values(read_at=now or utcnow())
    async with get_session_maker().begin() as session:
        return (await session.execute(stmt)).rowcount


async def cleanup(now: datetime | None = None, *, held_prefixes: tuple[str, ...] = ()) -> int:
    """Remove read and dismissed entries older than the retention period.

    An entry whose key starts with one of ``held_prefixes`` and has not been released is the only
    record that its event is still going on. Removing it would let the producer report that event
    again, so it stays until :func:`release` frees its key.
    """
    limit = (now or utcnow()) - RETENTION
    stmt = delete(Notification).where(or_(Notification.read_at <= limit, Notification.dismissed_at <= limit))
    for prefix in held_prefixes:
        stmt = stmt.where(or_(~Notification.dedupe_key.startswith(prefix, autoescape=True), Notification.dedupe_key.contains(RELEASED_MARK, autoescape=True)))
    async with get_session_maker().begin() as session:
        return (await session.execute(stmt)).rowcount
