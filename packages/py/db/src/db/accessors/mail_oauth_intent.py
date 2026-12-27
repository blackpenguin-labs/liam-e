"""Accessor for ``mail_oauth_intent``: bounded inserts and one-time consumption."""

from datetime import datetime

from sqlalchemy import delete, func, select

from db.accessors.mail_account import lock_for_write
from db.engine import get_session_maker
from db.models.mail_oauth_intent import MailOAuthIntent


async def add(row: MailOAuthIntent, *, now: datetime, keep: int) -> None:
    """Store a new intent after dropping expired ones and all but the ``keep - 1`` newest open ones."""
    async with get_session_maker()() as session:
        if row.account_id is not None:
            await lock_for_write(session, row.account_id)
        await session.execute(delete(MailOAuthIntent).where(MailOAuthIntent.expires_at <= now))
        newest = select(MailOAuthIntent.state_digest).order_by(MailOAuthIntent.expires_at.desc()).limit(max(keep - 1, 0))
        await session.execute(delete(MailOAuthIntent).where(MailOAuthIntent.state_digest.not_in(newest)))
        session.add(row)
        await session.commit()


async def consume(state_digest: str) -> MailOAuthIntent | None:
    """Remove and return the intent; of competing callers, at most one receives it."""
    async with get_session_maker()() as session:
        # DELETE RETURNING serializes competing consumers without a read/write gap.
        row = (await session.execute(
            delete(MailOAuthIntent).where(MailOAuthIntent.state_digest == state_digest).returning(MailOAuthIntent)
        )).scalar_one_or_none()
        await session.commit()
        return row


async def count() -> int:
    async with get_session_maker()() as session:
        return int(await session.scalar(select(func.count()).select_from(MailOAuthIntent)) or 0)
