"""Chat history and proposal bookkeeping.

Proposals are confirmed via ``POST /api/v1/chat/proposals/{proposal_id}/confirm``.
"""

import asyncio
from collections.abc import Collection
from datetime import datetime
import json

from sqlalchemy import func, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from db.accessors import calendar_proposal_queue, calendar_source, chat_approval, chat_context, chat_settings, mail_message, user_preference
from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.chat_message import ChatMessage
from db.models.chat_context import ChatContext
from db.models.mail_account import MailAccount, ProviderActionPermissionMissing, ProviderActionUnsupported
from db.models import mail_account as account_model
from db.models.mail_message import MailMessage
from db.models.mail_sync_state import MailSyncState


async def add_message(
    *,
    conversation_id: str,
    role: str,
    content: str = "",
    tool_name: str = "",
    tool_payload_json: str = "",
    draft_json: str = "",
    proposal_json: str = "",
    proposal_status: str = "",
    stopped: bool = False,
    extras_json: str = "",
    context_id: str | None = None,
) -> ChatMessage:
    async with get_session_maker()() as session:
        message = ChatMessage(
            conversation_id=conversation_id,
            context_id=context_id,
            role=role,
            content=content,
            tool_name=tool_name,
            tool_payload_json=tool_payload_json,
            draft_json=draft_json,
            proposal_json=proposal_json,
            proposal_status=proposal_status,
            stopped=stopped,
            extras_json=extras_json,
        )
        session.add(message)
        await session.commit()
        return message


async def claim_proposal(message_id: str, *, required_accounts: Collection[str] = (),
                         mail_ids: Collection[str] = (), label_write: str | None = None,
                         standing_kind: str | None = None, claim_kind: str | None = None) -> ChatMessage | None:
    async with get_session_maker()() as session:
        message = await claim_proposal_in_session(session, message_id, standing_kind=standing_kind,
                                                  claim_kind=claim_kind)
        if message is not None and (required_accounts or mail_ids):
            context = await session.get(ChatContext, message.context_id)
            permitted = set(json.loads(context.account_scope_json)['account_ids'])
            targets = set(required_accounts)
            if mail_ids:
                rows = (await session.execute(select(MailMessage.account_id, MailMessage.unverified_connector).where(
                    mail_message.matches_ids(mail_ids)).distinct())).all()
                if any(unverified for _, unverified in rows):
                    raise chat_settings.AccountNotGranted
                targets.update(account for account, _ in rows)
            if not targets.issubset(permitted):
                raise chat_settings.AccountNotGranted
            if label_write and targets:
                accounts = await session.execute(select(MailAccount, MailSyncState)
                    .outerjoin(MailSyncState, MailSyncState.account_id == MailAccount.id)
                    .where(MailAccount.id.in_(targets)))
                for account, state in accounts:
                    outcome = account_model.provider_action_state(account, state, label_write)
                    if outcome == "blocked":
                        raise ProviderActionPermissionMissing
                    if outcome == "unsupported":
                        raise ProviderActionUnsupported
        await session.commit()
        if message is not None:
            _start_beat(message.id)
        return message


async def claim_manual_unsubscribe(message: ChatMessage, attempt_id: str, account_id: str, address: str) -> bool:
    """Claim the result and its exact waiting attempt together before any archive action."""
    from db.accessors import mail_unsubscribe_attempt

    async with get_session_maker()() as session:
        claimed = await claim_proposal_in_session(session, message.id, manual_result=message.proposal_json)
        if claimed is None:
            return False
        context = await session.get(ChatContext, claimed.context_id)
        if account_id not in json.loads(context.account_scope_json)["account_ids"]:
            raise chat_settings.AccountNotGranted
        if not await mail_unsubscribe_attempt.complete_link(session, attempt_id, account_id, address):
            return False
        await session.commit()
        return True


async def claim_proposal_in_session(session: AsyncSession, message_id: str, *,
                                    standing_kind: str | None = None,
                                    manual_result: str | None = None,
                                    claim_kind: str | None = None) -> ChatMessage | None:
    """Claim a local mutation without committing; UPDATE holds the row lock.

    The caller must keep claim, domain mutation and finish in one transaction.
    A rollback restores pending. Provider actions must keep using claim_proposal.
    The context predicate deliberately matches the existing claim boundary.

    ``standing_kind`` marks a claim made without the owner's click: it succeeds only while that
    kind still has a standing approval, read under a shared row lock in this transaction, so a
    turn-off committed before the claim leaves the card pending. The same UPDATE records
    ``standing_approval`` in the card, so a card recovered after an interrupted run keeps it.
    A card from the turn of a routine run is never claimed that way: the owner was not there, so
    it waits for a click whatever is approved.
    """
    # A second owner click can consume a waiting unsubscribe link on a settled card.
    # Compare the exact result so parallel clicks cannot overwrite one another's progress.
    eligible = ChatMessage.proposal_status == "pending"
    if manual_result is not None:
        if standing_kind is not None:
            return None
        eligible = ChatMessage.proposal_status.in_(("done", "partial")) & (ChatMessage.proposal_json == manual_result)
    await user_preference.lock(session)
    context = (await session.execute(select(ChatContext).join(ChatMessage,
        (ChatMessage.context_id == ChatContext.id) & (ChatMessage.conversation_id == ChatContext.conversation_id)
    ).where(ChatMessage.id == message_id, eligible))).scalar_one_or_none()
    if not await chat_settings.permits_context(session, context):
        return None
    if not await chat_context.permits_skill_in_session(session, context):
        return None
    if not await calendar_source.permits_context(session, context):
        return None
    marker: dict[str, str] = {}
    if standing_kind is not None:
        if context.routine_run_id is not None:
            return None
        if not await chat_approval.permits_in_session(session, standing_kind):
            return None
        stored = (await session.execute(select(ChatMessage.proposal_json).where(
            ChatMessage.id == message_id).with_for_update())).scalar_one()
        marker["proposal_json"] = json.dumps({**json.loads(stored), "standing_approval": True}, ensure_ascii=False)
    result = await session.execute(
        update(ChatMessage).where(
            ChatMessage.id == message_id, ChatMessage.role == "proposal",
            eligible,
            select(ChatContext.id).where(
                ChatContext.id == ChatMessage.context_id, ChatContext.revoked.is_(False)
            ).exists(),
        ).values(proposal_status="running", claim_alive_at=utcnow(), claim_kind=claim_kind, **marker).returning(ChatMessage)
    )
    return result.scalar_one_or_none()


# These kinds settle through their own recheck or progress record (#458, #439 stay out of scope).
_OWN_RECOVERY_KINDS = frozenset({"calendar", "google_task", "unsubscribe"})
# The process confirming a card renews its sign of life this often; recovery waits much longer.
HEARTBEAT_SECONDS = 30
STALE_AFTER_SECONDS = 300
_beats: set[asyncio.Task] = set()


async def _beat(message_id: str) -> None:
    """Renew the sign of life of a running card until it leaves ``running``."""
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            async with get_session_maker().begin() as session:
                result = await session.execute(update(ChatMessage).where(
                    ChatMessage.id == message_id, ChatMessage.proposal_status == "running",
                ).values(claim_alive_at=utcnow()))
                if result.rowcount == 0:
                    return
        except Exception:  # a database hiccup must not end the sign of life; the next beat retries
            continue


def _start_beat(message_id: str) -> None:
    task = asyncio.get_running_loop().create_task(_beat(message_id))
    _beats.add(task)
    task.add_done_callback(_beats.discard)


async def end_interrupted_proposals(*, alive_before: datetime) -> int:
    """Mark ``running`` cards without a sign of life since ``alive_before`` as failed; return how many.

    The process confirming a card renews ``claim_alive_at`` every ``HEARTBEAT_SECONDS``. A card
    whose last sign is older than ``STALE_AFTER_SECONDS`` belongs to a process that is gone; a
    live confirmation, in this or in another API process, keeps its sign fresh however long it
    runs, and a row another session still holds locked is skipped. The failure code is
    ``interrupted``; ``send_unconfirmed`` for a send claim and ``draft_save_unconfirmed`` for a
    Save Draft claim, because the provider may hold the result. Search cards (stored ``search``
    field) and the kinds in ``_OWN_RECOVERY_KINDS`` are left.
    """
    ended = 0
    async with get_session_maker().begin() as session:
        rows = (await session.execute(select(ChatMessage).where(
            ChatMessage.role == "proposal", ChatMessage.proposal_status == "running",
            func.coalesce(ChatMessage.claim_alive_at, ChatMessage.created_at) < alive_before,
        ).with_for_update(skip_locked=True))).scalars().all()
        for row in rows:
            try:
                stored = json.loads(row.proposal_json)
            except ValueError:
                stored = {}
            if not isinstance(stored, dict):
                stored = {}
            result = stored.get("result")
            result = result if isinstance(result, dict) else {}
            if stored.get("kind") in _OWN_RECOVERY_KINDS or stored.get("search") or result.get("search_progress"):
                continue
            if row.claim_kind == "draft_save":
                item = {"id": "draft", "code": "draft_save_unconfirmed"}
            elif stored.get("kind") == "send":
                item = {"id": "draft", "code": "send_unconfirmed"}
            else:
                item = {"id": "card", "code": "interrupted"}
            failed = [entry for entry in result.get("failed") or [] if isinstance(entry, dict)]
            failed.append(item)
            stored["result"] = {**result, "failed": failed}
            row.proposal_json = json.dumps(stored, ensure_ascii=False)
            row.proposal_status = "failed"
            ended += 1
    return ended


async def finish_proposal_in_session(
    session: AsyncSession, message_id: str, *, proposal_json: str,
) -> ChatMessage:
    """Finish a claimed local mutation; never commit independently of its effect."""
    result = await session.execute(
        update(ChatMessage).where(
            ChatMessage.id == message_id, ChatMessage.role == "proposal",
            ChatMessage.proposal_status == "running",
        ).values(proposal_json=proposal_json, proposal_status="done").returning(ChatMessage)
    )
    return result.scalar_one()


async def cancel_proposal(message_id: str) -> ChatMessage | None:
    """Cancel only a pending proposal; never interrupt an executing confirmation.

    The card's browser uploads are deleted in the same transaction, so a cancelled card leaves no rows.
    """
    from db.accessors import mail_draft_attachment
    async with get_session_maker()() as session:
        result = await session.execute(
            update(ChatMessage)
            .where(ChatMessage.id == message_id, ChatMessage.proposal_status == "pending")
            .values(proposal_status="cancelled")
            .returning(ChatMessage)
        )
        message = result.scalar_one_or_none()
        if message is not None:
            await mail_draft_attachment.delete_for_proposal_in_session(session, message_id)
        await calendar_proposal_queue.release(session, message)
        await session.commit()
        return message


async def set_proposal_in_session(
    session: AsyncSession, message_id: str, *, proposal_json: str, proposal_status: str, expected_statuses: tuple[str, ...] | None = None,
) -> ChatMessage | None:
    """Update a card inside the caller's transaction; the caller commits."""
    statement = update(ChatMessage).where(ChatMessage.id == message_id)
    if expected_statuses is not None:
        statement = statement.where(ChatMessage.proposal_status.in_(expected_statuses))
    result = await session.execute(
        statement.values(proposal_json=proposal_json, proposal_status=proposal_status).returning(ChatMessage)
    )
    return result.scalar_one_or_none()


async def set_proposal(
    message_id: str, *, proposal_json: str, proposal_status: str, expected_statuses: tuple[str, ...] | None = None,
) -> ChatMessage | None:
    async with get_session_maker()() as session:
        message = await set_proposal_in_session(
            session, message_id, proposal_json=proposal_json, proposal_status=proposal_status, expected_statuses=expected_statuses,
        )
        await calendar_proposal_queue.release(session, message)
        await session.commit()
        return message


async def pending_send_card_in_session(session: AsyncSession, proposal_id: str) -> ChatMessage | None:
    """Lock a pending proposal row; the lock serializes uploads against a concurrent confirm."""
    result = await session.execute(
        select(ChatMessage).where(
            ChatMessage.id == proposal_id, ChatMessage.role == "proposal", ChatMessage.proposal_status == "pending",
        ).with_for_update()
    )
    return result.scalar_one_or_none()


async def open_proposal(conversation_id: str) -> ChatMessage | None:
    async with get_session_maker()() as session:
        result = await session.execute(select(ChatMessage).where(
            ChatMessage.conversation_id == conversation_id, ChatMessage.proposal_status == "pending"
        ))
        return result.scalar_one_or_none()


async def _cancel_open_proposals(session: AsyncSession, conversation_id: str) -> int:
    from db.accessors import mail_draft_attachment, preference_candidate
    from db.models.preference_candidate import PreferenceCandidate
    await user_preference.lock(session)
    candidates = (await session.execute(select(PreferenceCandidate).where(
        PreferenceCandidate.conversation_id == conversation_id,
        PreferenceCandidate.status == 'pending', PreferenceCandidate.proposal_id.is_not(None),
    ))).scalars()
    for candidate in candidates:
        # Leave the candidate available for a later review.
        await preference_candidate.detach(session, candidate)
    result = await session.execute(
        update(ChatMessage).where(ChatMessage.conversation_id == conversation_id, ChatMessage.proposal_status == "pending")
        .values(proposal_status="cancelled").returning(ChatMessage.id)
    )
    cancelled = list(result.scalars().all())
    # A replaced card is cancelled here; its browser uploads go with it in the same transaction.
    if cancelled:
        await mail_draft_attachment.delete_for_proposals_in_session(session, cancelled)
    return len(cancelled)


async def cancel_open_proposals(conversation_id: str) -> int:
    async with get_session_maker().begin() as session:
        return await _cancel_open_proposals(session, conversation_id)


async def replace_with_calendar_proposal(card: ChatMessage, source_id: str, connection_ref: str) -> ChatMessage:
    async with get_session_maker().begin() as session:
        await _cancel_open_proposals(session, card.conversation_id)
        if not await calendar_proposal_queue.can_offer(session, card.conversation_id, card.context_id, source_id, connection_ref):
            raise calendar_proposal_queue.TargetUnavailable
        session.add(card)
        return card


async def get_message(message_id: str) -> ChatMessage | None:
    async with get_session_maker()() as session:
        return await session.get(ChatMessage, message_id)


async def list_messages(conversation_id: str) -> list[ChatMessage]:
    """The history in order."""
    async with get_session_maker()() as session:
        result = await session.execute(
            select(ChatMessage)
            .where(ChatMessage.conversation_id == conversation_id)
            .order_by(ChatMessage.created_at)
        )
        return list(result.scalars().all())
