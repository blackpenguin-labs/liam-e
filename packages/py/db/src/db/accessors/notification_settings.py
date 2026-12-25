"""Revision-checked switches for the kinds of notification the owner wants.

Every kind is off until the owner turns it on. Turning one on stores that moment (``*_since``); a
producer reports only what happened after it. Nothing here reads mail or tasks.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from db.accessors import notification
from db.accessors.prompt_template import StaleVersion
from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.notification_settings import NotificationSettings
from db.models.prompt_template import OWNER_SCOPE

__all__ = ["StaleVersion", "get", "store_due_summary", "update"]


async def get() -> NotificationSettings:
    """The stored switches, or the all-off defaults while the owner never saved any."""
    async with get_session_maker()() as session:
        return await session.get(NotificationSettings, OWNER_SCOPE) or NotificationSettings()


async def update(
    expected_version: int, *, important_mail: bool | None = None, due_tasks: bool | None = None,
    timezone: str | None = None, now: datetime | None = None,
) -> NotificationSettings:
    """Apply a change while the caller holds the current version; ``StaleVersion`` otherwise.

    A switch that is already in the requested state keeps its moment. The version advances only
    when something changed.
    """
    stamp = now or utcnow()
    async with get_session_maker().begin() as session:
        await session.execute(insert(NotificationSettings).values(**NotificationSettings().model_dump()).on_conflict_do_nothing())
        row = await session.get(NotificationSettings, OWNER_SCOPE, with_for_update=True)
        if row.version != expected_version:
            raise StaleVersion
        changed = False
        for field, wanted in (("important_mail_since", important_mail), ("due_tasks_since", due_tasks)):
            if wanted is None or (getattr(row, field) is not None) == wanted:
                continue
            setattr(row, field, stamp if wanted else None)
            changed = True
        if timezone is not None and row.timezone != timezone:
            row.timezone, changed = timezone, True
        if changed:
            row.version += 1
        return row


async def store_due_summary(
    entry: notification.Entry, *, expected_since: datetime, now: datetime | None = None,
) -> bool:
    """Store the daily task summary while the same activation is still on; ``True`` when a new entry was written.

    The switch is read under a shared lock in the entry's own transaction and compared to
    ``expected_since``, the activation moment read before the tasks were counted. A summary is
    therefore never stored after the owner turned the kind off, nor under a newer activation after
    turning it off and on again while the count ran, however close the two are. The entry is never
    dated before the moment the kind was turned on: delivery tells by the date which activation an
    entry belongs to (``notification.unread_of_kind``).
    """
    switch = select(NotificationSettings.due_tasks_since).where(NotificationSettings.owner_scope == OWNER_SCOPE).with_for_update(read=True)
    async with get_session_maker().begin() as session:
        since = await session.scalar(switch)
        if since is None or since != expected_since:
            return False
        return await notification.create_in_session(session, *entry, now=max(now or utcnow(), since)) is not None
