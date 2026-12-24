"""Accessor for ``push_subscription`` rows. Payloads arrive and leave already encrypted.

A row is found by the hash of its endpoint, never by the endpoint itself. Subscribing an endpoint
again replaces its payload and keeps its ``details`` choice. The table is bounded: storing a
subscription drops the ones that were confirmed longest ago beyond ``keep``, so a browser that
never comes back cannot grow the fan-out of every notification.
"""

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.push_subscription import PushSubscription


async def store(endpoint_hash: str, encrypted_payload: str, *, keep: int) -> PushSubscription:
    """Insert the subscription or replace its payload, then keep only the ``keep`` newest rows."""
    now = utcnow()
    row = PushSubscription(endpoint_hash=endpoint_hash, encrypted_payload=encrypted_payload, created_at=now, updated_at=now)
    stmt = insert(PushSubscription).values(**row.model_dump())
    stmt = stmt.on_conflict_do_update(
        index_elements=[PushSubscription.endpoint_hash],
        set_={"encrypted_payload": stmt.excluded.encrypted_payload, "updated_at": stmt.excluded.updated_at},
    ).returning(PushSubscription)
    async with get_session_maker().begin() as session:
        stored = (await session.execute(stmt)).scalar_one()
        newest = select(PushSubscription.id).order_by(PushSubscription.updated_at.desc(), PushSubscription.id.desc()).limit(max(keep, 1))
        await session.execute(delete(PushSubscription).where(PushSubscription.id != stored.id, PushSubscription.id.not_in(newest)))
        return stored


async def get(endpoint_hash: str) -> PushSubscription | None:
    async with get_session_maker()() as session:
        return (await session.scalars(select(PushSubscription).where(PushSubscription.endpoint_hash == endpoint_hash))).one_or_none()


async def list_all() -> list[PushSubscription]:
    async with get_session_maker()() as session:
        return list((await session.scalars(select(PushSubscription).order_by(PushSubscription.created_at, PushSubscription.id))).all())


async def count() -> int:
    async with get_session_maker()() as session:
        return int(await session.scalar(select(func.count()).select_from(PushSubscription)) or 0)


async def set_details(endpoint_hash: str, details: bool) -> PushSubscription | None:
    """Store the device's lock screen choice; ``None`` when the device is not subscribed."""
    stmt = (update(PushSubscription).where(PushSubscription.endpoint_hash == endpoint_hash)
            .values(details=details, updated_at=utcnow()).returning(PushSubscription))
    async with get_session_maker().begin() as session:
        return (await session.execute(stmt)).scalar_one_or_none()


async def remove(endpoint_hash: str) -> bool:
    """Remove the subscription of one endpoint; ``False`` when there was none."""
    async with get_session_maker().begin() as session:
        return (await session.execute(delete(PushSubscription).where(PushSubscription.endpoint_hash == endpoint_hash))).rowcount > 0


async def remove_by_id(subscription_id: str) -> bool:
    """Remove a subscription the push service reported as gone."""
    async with get_session_maker().begin() as session:
        return (await session.execute(delete(PushSubscription).where(PushSubscription.id == subscription_id))).rowcount > 0
