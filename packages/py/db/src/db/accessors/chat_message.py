"""Chat history and proposal bookkeeping.

Proposals are confirmed via ``POST /api/v1/chat/proposals/{proposal_id}/confirm``.
"""

import asyncio
from collections.abc import Collection
import json

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlmodel.ext.asyncio.session import AsyncSession

from db.accessors import calendar_proposal_queue, calendar_source, chat_approval, chat_context, chat_settings, mail_message, user_preference
from db.engine import get_session_maker, open_lock_connection
from db.models._common import new_id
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
    await _hold_process_lock()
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
        ).values(proposal_status="running", claim_owner=PROCESS_ID, claim_kind=claim_kind, **marker).returning(ChatMessage)
    )
    return result.scalar_one_or_none()


# These kinds settle through their own recheck or progress record (#458, #439 stay out of scope).
_OWN_RECOVERY_KINDS = frozenset({"calendar", "google_task", "unsubscribe"})
# Each API process holds a session-level advisory lock named after its id on a connection of its
# own, for as long as it lives. A card claimed by a process whose lock nobody holds was left
# running by a process that is gone. No timer is involved, so a confirmation that runs long or
# misses database writes is never mistaken for a dead one.
PROCESS_ID = new_id()
_lock_conn: AsyncConnection | None = None
_lock_guard = asyncio.Lock()
_LOCK_KEY = "hashtextextended(:owner, 0)"


async def _hold_process_lock() -> None:
    """Make sure this process holds its lock; call before a claim stores ``PROCESS_ID``."""
    global _lock_conn
    async with _lock_guard:
        if _lock_conn is not None:
            try:
                await _lock_conn.execute(text("SELECT 1"))
                return
            except Exception:  # the connection is gone, and with it the lock
                _lock_conn = None
        conn = await open_lock_connection()
        try:
            await conn.execute(text(f"SELECT pg_advisory_lock({_LOCK_KEY})"), {"owner": PROCESS_ID})
        except BaseException:
            await conn.close()
            raise
        _lock_conn = conn


async def release_process_lock() -> None:
    """Give the lock up at a clean shutdown."""
    global _lock_conn
    async with _lock_guard:
        conn, _lock_conn = _lock_conn, None
    if conn is not None:
        await conn.close()


async def end_interrupted_proposals() -> int:
    """Mark ``running`` cards whose claiming process is gone as failed; return how many.

    A card is left alone while another database session holds the advisory lock of the process
    that claimed it (this process included), however long the confirmation has run, and a row
    another session still holds locked is skipped. A card with no recorded process was claimed
    before the process was recorded and counts as gone. The failure code is ``interrupted``;
    ``send_unconfirmed`` for a send claim and ``draft_save_unconfirmed`` for a Save Draft claim,
    because the provider may hold the result. Search cards (stored ``search`` field) and the
    kinds in ``_OWN_RECOVERY_KINDS`` are left. A confirmation that ends without storing a result
    inside a live process is not recovered until that process ends.
    """
    ended = 0
    held: list[str] = []
    gone: dict[str, bool] = {}
    async with get_session_maker()() as session:
        try:
            rows = (await session.execute(select(ChatMessage).where(
                ChatMessage.role == "proposal", ChatMessage.proposal_status == "running",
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
                owner = row.claim_owner
                if owner is not None:
                    if owner not in gone:
                        # Taking the lock proves nobody holds it; keep it until this pass is done.
                        gone[owner] = bool((await session.execute(
                            text(f"SELECT pg_try_advisory_lock({_LOCK_KEY})"), {"owner": owner})).scalar())
                        if gone[owner]:
                            held.append(owner)
                    if not gone[owner]:
                        continue
                if row.claim_kind == "draft_save":
                    item = {"id": "draft", "code": "draft_save_unconfirmed"}
                elif stored.get("kind") == "send" and owner is None:
                    # Claimed before the claim kind was recorded: a send or a draft save.
                    item = {"id": "draft", "code": "send_or_draft_unconfirmed"}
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
            await session.commit()
        finally:
            await session.rollback()
            for owner in held:
                await session.execute(text(f"SELECT pg_advisory_unlock({_LOCK_KEY})"), {"owner": owner})
            await session.commit()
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
