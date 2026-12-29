"""Accessor for ``notification`` rows: the owner's in-app notification list.

The unique ``dedupe_key`` is the only guard against a producer reporting one event twice; the
insert is ``ON CONFLICT DO NOTHING``, so two racing producers store one row. A key is never
changed or freed: a producer that may report again puts what tells the events apart into the key.
Nothing here reads mail or account data: rendering text from current data belongs to the API layer.
A job that announces a new entry is written in the entry's own transaction, so a crash between the
two can never leave an entry that is stored but never announced.
"""

from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.accessors import mail_job
from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.notification import Notification
from db.models.notification_settings import NotificationSettings
from db.models.prompt_template import OWNER_SCOPE

# A read or dismissed entry is listed this long. After that it is hidden, and the worker cleanup
# removes it unless its row still guards an ongoing event. Unread entries stay.
RETENTION = timedelta(days=30)


class Entry(NamedTuple):
    """A notification another accessor stores in the transaction of the change it reports."""

    kind: str
    params: dict[str, Any]
    target: str
    dedupe_key: str
    job_kind: str | None = None


async def create_in_session(session: AsyncSession, kind: str, params: dict[str, Any], target: str, dedupe_key: str,
                            job_kind: str | None = None, *, now: datetime | None = None) -> Notification | None:
    """Store one notification in the caller's transaction, so it commits or fails with the change
    it reports; ``None`` when the dedupe key already exists.

    With ``job_kind``, a new entry also adds the ``mail_job`` of that kind that announces it in the
    same transaction: either both exist afterwards or neither. An existing key adds no job.
    """
    row = Notification(kind=kind, params_json=params, target=target, dedupe_key=dedupe_key, created_at=now or utcnow())
    stmt = insert(Notification).values(**row.model_dump()).on_conflict_do_nothing(index_elements=[Notification.dedupe_key]).returning(Notification)
    result = (await session.execute(stmt)).scalar_one_or_none()
    if result is not None and job_kind is not None:
        await mail_job.queue_for_notification(session, job_kind, row.id)
    return result


async def create(
    kind: str, params: dict[str, Any], target: str, dedupe_key: str, *, now: datetime | None = None, job_kind: str | None = None,
) -> Notification | None:
    """Store one notification; ``None`` when the dedupe key already exists. ``job_kind``: see
    :func:`create_in_session`.
    """
    async with get_session_maker()() as session:
        result = await create_in_session(session, kind, params, target, dedupe_key, job_kind, now=now)
        await session.commit()
        return result


async def has_key(dedupe_key: str) -> bool:
    """Whether an entry with this key exists, read or not."""
    async with get_session_maker()() as session:
        return (await session.execute(select(Notification.id).where(Notification.dedupe_key == dedupe_key))).first() is not None


async def listing(cursor: tuple[datetime, str] | None, limit: int, *, now: datetime | None = None) -> tuple[list[Notification], bool, int]:
    """One page, whether older entries follow, and the unread count, all from one snapshot.

    Newest first. Dismissed entries and entries read longer ago than the retention period are not
    listed, also while the cleanup keeps their row. The count covers every page; an unread entry is
    always listed, so the count never exceeds what paging through the list shows.
    """
    visible = and_(Notification.dismissed_at.is_(None), or_(Notification.read_at.is_(None), Notification.read_at > (now or utcnow()) - RETENTION))
    query = select(Notification).where(visible).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit + 1)
    if cursor is not None:
        created_at, row_id = cursor
        query = query.where(or_(Notification.created_at < created_at, and_(Notification.created_at == created_at, Notification.id < row_id)))
    count = select(func.count()).select_from(Notification).where(Notification.read_at.is_(None), Notification.dismissed_at.is_(None))
    async with get_session_maker()() as session:
        # Both statements must see the same rows, whatever is marked read or stored in between.
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        rows = list((await session.scalars(query)).all())
        unread = (await session.execute(count)).scalar_one()
    return rows[:limit], len(rows) > limit, unread


async def unread_of_kind(notification_id: str, *, switches: Mapping[str, str] | None = None) -> tuple[Notification, int] | None:
    """One unread entry and how many unread entries of its kind exist; ``None`` once it is read or gone.

    A push message announces an entry by its kind and this count, so both come from one snapshot.

    ``switches`` names, for each kind the owner can turn off, the ``notification_settings`` column
    that holds the moment the kind was last turned on. An entry of such a kind belongs to the
    activation that stored it: the answer is ``None`` while the kind is off and also once the kind
    was turned off and on again after the entry was stored, and the count leaves out the entries of
    earlier activations. The switch is read in the same snapshot.
    """
    async with get_session_maker()() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        row = (await session.scalars(select(Notification).where(Notification.id == notification_id))).one_or_none()
        if row is None or row.read_at is not None or row.dismissed_at is not None:
            return None
        count = select(func.count()).select_from(Notification).where(
            Notification.kind == row.kind, Notification.read_at.is_(None), Notification.dismissed_at.is_(None))
        column = (switches or {}).get(row.kind)
        if column is not None:
            since = await session.scalar(select(getattr(NotificationSettings, column)).where(NotificationSettings.owner_scope == OWNER_SCOPE))
            if since is None or row.created_at < since:
                return None
            count = count.where(Notification.created_at >= since)
        return row, (await session.execute(count)).scalar_one()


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


async def cleanup(now: datetime | None = None, *, keep_keys: Collection[str] = ()) -> int:
    """Remove read and dismissed entries older than the retention period.

    A row whose key is in ``keep_keys`` stays: it is the only record that its event was reported
    and is still going on, so removing it would let the producer report the same event again.
    :func:`listing` hides such a row like any other entry past retention.
    """
    limit = (now or utcnow()) - RETENTION
    stmt = delete(Notification).where(or_(Notification.read_at <= limit, Notification.dismissed_at <= limit))
    if keep_keys:
        stmt = stmt.where(Notification.dedupe_key.not_in(sorted(keep_keys)))
    async with get_session_maker().begin() as session:
        return (await session.execute(stmt)).rowcount
