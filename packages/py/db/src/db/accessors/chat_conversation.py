"""Accessor for ``chat_conversation`` rows.

Only conversations a routine run started are ever removed here: the one a run gives up when it is
deferred, and those past retention. A conversation the owner started has no ``routine_id`` and is
never touched by these deletes. Nor is a routine conversation the owner continued with a turn of
their own: from then on it holds what they wrote, and it stays like any other conversation.
"""

from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.chat_context import ChatContext
from db.models.chat_conversation import ChatConversation
from db.models.chat_message import ChatMessage
from db.models.routine_run import RoutineRun


async def create_conversation(*, title: str = "", model: str = "") -> ChatConversation:
    async with get_session_maker()() as session:
        conversation = ChatConversation(title=title, model=model)
        session.add(conversation)
        await session.commit()
        return conversation


async def get_conversation(conversation_id: str) -> ChatConversation | None:
    async with get_session_maker()() as session:
        return await session.get(ChatConversation, conversation_id)


async def list_conversations() -> list[ChatConversation]:
    async with get_session_maker()() as session:
        result = await session.execute(
            select(ChatConversation).order_by(ChatConversation.updated_at.desc())
        )
        return list(result.scalars().all())


async def touch_conversation(
    conversation: ChatConversation, *, title: str | None = None
) -> ChatConversation:
    values = {"updated_at": utcnow()}
    if title:
        values["title"] = title
    async with get_session_maker()() as session:
        row = (await session.execute(update(ChatConversation).where(
            ChatConversation.id == conversation.id).values(**values).returning(ChatConversation))).scalar_one()
        await session.commit()
        return row


async def _remove_routine_conversations(session: AsyncSession, *conditions) -> int:
    """Delete the matching routine conversations with their messages, turn contexts, open uploads
    and preference candidates, and clear the reference their runs hold. A conversation the owner
    continued is theirs and is left alone."""
    from db.accessors import mail_draft_attachment, preference_candidate, user_preference

    # The preference lock comes before any conversation lock, as in a turn and a proposal claim.
    await user_preference.lock(session)
    ids = list((await session.scalars(select(ChatConversation.id).where(
        ChatConversation.routine_id.is_not(None), *conditions).order_by(ChatConversation.id).with_for_update())).all())
    if ids:
        # A turn the owner typed has a context that names no routine run. It is stored under the
        # conversation's row lock (``chat_context.resolve``), so reading after the lock sees every
        # such turn that got in first; a later one waits and finds the conversation gone.
        continued = set((await session.scalars(select(ChatContext.conversation_id).where(
            ChatContext.conversation_id.in_(ids), ChatContext.routine_run_id.is_(None)))).all())
        ids = [conversation_id for conversation_id in ids if conversation_id not in continued]
    if not ids:
        return 0
    await preference_candidate.expire_conversations(session, ids)
    await session.flush()
    cards = (await session.scalars(select(ChatMessage.id).where(
        ChatMessage.conversation_id.in_(ids), ChatMessage.role == "proposal"))).all()
    await mail_draft_attachment.delete_for_proposals_in_session(session, cards)
    # Settlement locks the run before writing its request.
    await session.execute(update(RoutineRun).where(RoutineRun.conversation_id.in_(ids)).values(conversation_id=None))
    await session.execute(delete(ChatMessage).where(ChatMessage.conversation_id.in_(ids)))
    await session.execute(delete(ChatContext).where(ChatContext.conversation_id.in_(ids)))
    await session.execute(delete(ChatConversation).where(ChatConversation.id.in_(ids)))
    return len(ids)


async def delete_routine_conversation(conversation_id: str) -> bool:
    """Remove one conversation a routine run started; ``False`` for any other conversation and for
    one the owner continued."""
    async with get_session_maker().begin() as session:
        return await _remove_routine_conversations(session, ChatConversation.id == conversation_id) == 1


async def delete_routine_conversations(before: datetime) -> int:
    """Remove every routine conversation last changed before ``before`` that the owner did not continue."""
    async with get_session_maker().begin() as session:
        return await _remove_routine_conversations(session, ChatConversation.updated_at < before)
