"""Accessor for ``mail_draft_attachment`` rows: browser uploads of one open send card.

Rows are bound to their proposal and deleted when the card is confirmed or cancelled; a sweep of
rows older than a day only cleans up after a process that died with a card still open.
"""

from datetime import timedelta

from sqlalchemy import delete, select

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.mail_draft_attachment import MailDraftAttachment

MAX_AGE_HOURS = 24


async def add(*, proposal_id: str, name: str, content_type: str, content: bytes) -> MailDraftAttachment:
    row = MailDraftAttachment(proposal_id=proposal_id, name=name, content_type=content_type, size=len(content), content=content)
    async with get_session_maker()() as session:
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return row


async def get(upload_id: str) -> MailDraftAttachment | None:
    async with get_session_maker()() as session:
        return await session.get(MailDraftAttachment, upload_id)


async def list_for_proposal(proposal_id: str) -> list[MailDraftAttachment]:
    async with get_session_maker()() as session:
        result = await session.execute(select(MailDraftAttachment).where(MailDraftAttachment.proposal_id == proposal_id))
        return list(result.scalars().all())


async def total_bytes_for_proposal(proposal_id: str) -> int:
    rows = await list_for_proposal(proposal_id)
    return sum(row.size for row in rows)


async def delete_for_proposal(proposal_id: str) -> None:
    """Drop every upload of a card; called when the card leaves the pending state."""
    async with get_session_maker()() as session:
        await session.execute(delete(MailDraftAttachment).where(MailDraftAttachment.proposal_id == proposal_id))
        await session.commit()


async def sweep_expired() -> int:
    """Delete rows older than MAX_AGE_HOURS; a leftover only exists after a crashed process."""
    cutoff = utcnow() - timedelta(hours=MAX_AGE_HOURS)
    async with get_session_maker()() as session:
        result = await session.execute(delete(MailDraftAttachment).where(MailDraftAttachment.created_at < cutoff))
        await session.commit()
        return result.rowcount or 0
