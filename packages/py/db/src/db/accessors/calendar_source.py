"""Calendar source storage."""

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert

from db.engine import get_session_maker
from db.accessors._calendar_lock import lock_source
from db.accessors.calendar_feed_sync import STOP_ERRORS
from db.models.calendar_source import CalendarSource
from db.models.calendar_event import CalendarEvent
from db.models.calendar_feed_config import CalendarFeedConfig
from db.models.calendar_occurrence import CalendarOccurrence
from db.models.calendar_sync_state import CalendarSyncState
from db.models.calendar_write import CalendarWrite
from db.models.mail_job import MailJob


ChatAccess = Literal["writable", "read_only", "paused", "disconnected", "unreadable"]
READABLE = {"writable", "read_only"}


def capabilities(source: CalendarSource) -> list[str]:
    try:
        values = json.loads(source.capabilities_json)
    except (TypeError, ValueError):
        return []
    return values if isinstance(values, list) and all(isinstance(value, str) for value in values) else []


def chat_access(source: CalendarSource, state: CalendarSyncState | None) -> ChatAccess:
    if not source.is_active:
        return "paused"
    if not source.connection_ref or (state and (state.access_blocked or state.last_error in STOP_ERRORS)):
        return "disconnected"
    rights = capabilities(source)
    if "read" not in rights:
        return "unreadable"
    return "writable" if source.provider == "google" and "write" in rights else "read_only"


async def catalog(session=None, ids=None) -> list[tuple[CalendarSource, CalendarSyncState | None]]:
    stmt = select(CalendarSource, CalendarSyncState).outerjoin(
        CalendarSyncState, CalendarSyncState.source_id == CalendarSource.id).order_by(CalendarSource.id)
    if ids is not None:
        stmt = stmt.where(CalendarSource.id.in_(ids))
    async with (nullcontext(session) if session is not None else get_session_maker()()) as reader:
        return list((await reader.execute(stmt)).all())


async def readable_ids(session, ids=None) -> list[str]:
    if ids is not None and not ids:
        return []
    return [source.id for source, state in await catalog(session, ids) if chat_access(source, state) in READABLE]


async def configured_names(ids=None) -> set[str]:
    """Display names for recognizing owner-supplied calendar options, including paused sources.

    ``ids`` limits the names to those calendars: the stored selection of a routine, whose turn must
    read its prompt the same whether or not a calendar outside that selection exists (#304).
    """
    if ids is not None and not ids:
        return set()
    stmt = select(CalendarSource.name).distinct()
    if ids is not None:
        stmt = stmt.where(CalendarSource.id.in_(ids))
    async with get_session_maker()() as session:
        names = await session.scalars(stmt)
        return {name.strip().casefold() for name in names if name.strip()}


async def feed_bindings(session, ids) -> dict[str, str]:
    """Fingerprint the stored encrypted configuration, which ordinary syncs never rewrite."""
    if not ids:
        return {}
    fingerprint = func.encode(func.sha256(func.convert_to(CalendarFeedConfig.encrypted_payload, "UTF8")), "hex")
    query = select(CalendarFeedConfig.source_id, fingerprint).where(CalendarFeedConfig.source_id.in_(ids))
    async with (nullcontext(session) if session is not None else get_session_maker()()) as reader:
        return dict((await reader.execute(query)).all())


def stored_feed_bindings(context) -> dict[str, str] | None:
    """Compare the stored mapping independently of how its JSON was formatted."""
    try:
        bindings = json.loads(context.calendar_feed_bindings_json)
    except (TypeError, ValueError):
        return None
    return bindings if isinstance(bindings, dict) and all(isinstance(value, str) for value in bindings.values()) else None


async def permits_context(session, context) -> bool:
    ids = json.loads(context.calendar_scope_json)
    return (set(await readable_ids(session, ids)) == set(ids)
            and await feed_bindings(session, ids) == stored_feed_bindings(context))


async def get(source_id: str) -> CalendarSource | None:
    async with get_session_maker()() as session:
        return await session.get(CalendarSource, source_id)


async def list_all() -> list[CalendarSource]:
    async with get_session_maker()() as session:
        return list((await session.execute(select(CalendarSource).order_by(CalendarSource.id))).scalars())


async def set_active(source_id: str, active: bool) -> CalendarSource | None:
    async with get_session_maker()() as session:
        row = (await session.execute(select(CalendarSource).where(CalendarSource.id == source_id).with_for_update())).scalar_one_or_none()
        if row is not None:
            if row.is_active != active:
                row.revision += 1
            row.is_active = active
            await session.commit()
        return row


async def remove(source_id: str) -> bool:
    async with get_session_maker()() as session:
        await lock_source(session, source_id)
        # Match snapshot lock ordering so deletion cannot deadlock with activation.
        await session.execute(delete(MailJob).where(MailJob.dedupe_key == f"calendar_sync:{source_id}"))
        row = (await session.execute(select(CalendarSource).where(CalendarSource.id == source_id).with_for_update())).scalar_one_or_none()
        if row is None:
            return False
        for model in (CalendarOccurrence, CalendarEvent, CalendarSyncState, CalendarFeedConfig):
            await session.execute(delete(model).where(model.source_id == source_id))
        # The provider may already have applied an open write. Its record stays, without the
        # request text, so a later check reports "unknown" instead of a failure that invites a
        # duplicate; finished records go with the source. An unsent claim can no longer dispatch.
        open_write = CalendarWrite.status.in_(["running", "unknown"])
        await session.execute(update(CalendarWrite).where(CalendarWrite.source_id == source_id, open_write)
                              .values(status="unknown", error_code="calendar_write_unknown", request_json=None))
        await session.execute(delete(CalendarWrite).where(CalendarWrite.source_id == source_id, ~open_write))
        await session.delete(row)
        await session.commit()
        return True


async def list_connection(provider: str, connection_ref: str) -> list[CalendarSource]:
    async with get_session_maker()() as session:
        return list((await session.execute(select(CalendarSource).where(
            CalendarSource.provider == provider, CalendarSource.connection_ref == connection_ref))).scalars())


async def connect_google(connection_ref: str, calendars: list[dict], *, now: datetime,
                         interval: int) -> list[CalendarSource]:
    """Create missing selections and first manual jobs atomically; never re-home sources."""
    async with get_session_maker()() as session:
        rows = await add_google(session, connection_ref, calendars, now=now, interval=interval)
        await session.commit()
    return rows


async def add_google(session, connection_ref: str, calendars: list[dict], *, now: datetime,
                     interval: int) -> list[CalendarSource]:
    """``connect_google`` inside the caller's transaction, which commits it together with its own check."""
    result = {}
    # Stable lock order also makes concurrent requests with reversed selections safe.
    for calendar in sorted(calendars, key=lambda item: item["id"]):
        row = CalendarSource(provider="google", connection_ref=connection_ref,
                             external_id=calendar["id"], name=calendar["name"].strip()[:80],
                             timezone=calendar["timezone"], capabilities_json='["read"]')
        created = (await session.execute(insert(CalendarSource).values(**row.model_dump())
            .on_conflict_do_nothing(constraint="uq_calendar_source_external")
            .returning(CalendarSource.id))).scalar_one_or_none()
        if created is not None:
            job = MailJob(kind="calendar_sync", payload_json=json.dumps({"source_id": created}),
                          dedupe_key=f"calendar_sync:{created}", run_after=now)
            session.add(job)
            session.add(CalendarSyncState(source_id=created, last_checked_at=now,
                                           next_attempt_at=now + timedelta(minutes=interval)))
        stored = (await session.execute(select(CalendarSource).where(
            CalendarSource.provider == "google", CalendarSource.connection_ref == connection_ref,
            CalendarSource.external_id == calendar["id"]).with_for_update())).scalar_one()
        result[stored.external_id] = stored
    return [result[calendar["id"]] for calendar in calendars]


async def list_active() -> list[CalendarSource]:
    async with get_session_maker()() as session:
        return list((await session.execute(select(CalendarSource).where(CalendarSource.is_active.is_(True)).order_by(CalendarSource.id))).scalars())
