"""Accessor for ``mail_draft_attachment`` rows: browser uploads of one open send card.

Rows are bound to their proposal and deleted when the card is confirmed or cancelled; a sweep of
old rows only cleans up orphaned uploads or leftovers of settled cards.
"""

from datetime import timedelta
from collections.abc import Iterable, Sequence

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.chat_message import ChatMessage
from db.models.mail_draft_attachment import MailDraftAttachment

MAX_AGE_HOURS = 24


async def add_in_session(session: AsyncSession, *, proposal_id: str, name: str, content_type: str, content: bytes) -> MailDraftAttachment:
    """Insert one upload inside the caller's transaction; the caller commits."""
    row = MailDraftAttachment(proposal_id=proposal_id, name=name, content_type=content_type, size=len(content), content=content)
    session.add(row)
    await session.flush()
    return row


async def add(*, proposal_id: str, name: str, content_type: str, content: bytes) -> MailDraftAttachment:
    async with get_session_maker()() as session:
        row = await add_in_session(session, proposal_id=proposal_id, name=name, content_type=content_type, content=content)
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


async def total_bytes_for_proposal_in_session(session: AsyncSession, proposal_id: str) -> int:
    result = await session.execute(
        select(MailDraftAttachment.size).where(MailDraftAttachment.proposal_id == proposal_id)
    )
    return sum(size for (size,) in result.all())


async def total_bytes_for_proposal(proposal_id: str) -> int:
    async with get_session_maker()() as session:
        return await total_bytes_for_proposal_in_session(session, proposal_id)


async def delete_for_proposal_in_session(session: AsyncSession, proposal_id: str) -> None:
    await session.execute(delete(MailDraftAttachment).where(MailDraftAttachment.proposal_id == proposal_id))


async def delete_for_proposals_in_session(session: AsyncSession, proposal_ids: Iterable[str]) -> None:
    ids = list(proposal_ids)
    if ids:
        await session.execute(delete(MailDraftAttachment).where(MailDraftAttachment.proposal_id.in_(ids)))


async def delete_for_proposal(proposal_id: str) -> None:
    """Drop every upload of a card; called when the card leaves the pending state."""
    async with get_session_maker()() as session:
        await delete_for_proposal_in_session(session, proposal_id)
        await session.commit()


async def delete_for_proposals(proposal_ids: Sequence[str]) -> None:
    """Drop the uploads of several cards at once (a replacement proposal cancels the old ones)."""
    async with get_session_maker()() as session:
        await delete_for_proposals_in_session(session, proposal_ids)
        await session.commit()


async def sweep_expired() -> int:
    """Keep pending cards and in-flight confirmations intact regardless of upload age."""
    cutoff = utcnow() - timedelta(hours=MAX_AGE_HOURS)
    async with get_session_maker()() as session:
        active_card = select(ChatMessage.id).where(
            ChatMessage.id == MailDraftAttachment.proposal_id,
            ChatMessage.proposal_status.in_(("pending", "running")),
        ).exists()
        result = await session.execute(delete(MailDraftAttachment).where(
            MailDraftAttachment.created_at < cutoff, ~active_card,
        ))
        await session.commit()
        return result.rowcount or 0
