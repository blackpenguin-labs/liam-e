"""Chat history and proposal bookkeeping.

Proposals are confirmed via ``POST /api/v1/chat/proposals/{proposal_id}/confirm``.
"""

from collections.abc import Collection
import json
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from db.accessors import _claim_process, calendar_proposal_queue, calendar_source, chat_approval, chat_context, chat_settings, mail_message, user_preference
from db.engine import get_session_maker, proposal_claim_lock
from db.models._common import utcnow
from db.models.chat_message import ChatMessage
from db.models.chat_context import ChatContext
from db.models.chat_conversation import ChatConversation
from db.models.mail_account import MailAccount, ProviderActionPermissionMissing, ProviderActionUnsupported
from db.models import mail_account as account_model
from db.models.mail_message import MailMessage
from db.models.mail_sync_state import MailSyncState

# Start this window at the first observation of a missing session, even for an old claim.
_CLAIM_SESSION_LOSS_GRACE = timedelta(seconds=30)

# These rows have never been offered. They carry the tool result identity only
# until publication and cannot be returned as confirmation cards.
UNPUBLISHED = frozenset({"queued", "skipped", "superseded"})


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
        if role == "user":
            # Serialize a new request with a click on the preceding answer in another tab.
            await session.get(ChatConversation, conversation_id, with_for_update=True)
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


async def record_turn_error(message_id: str, code: str) -> None:
    """Keep the terminal code on the request, including a continuation without answer text."""
    async with get_session_maker().begin() as session:
        row = await session.get(ChatMessage, message_id, with_for_update=True)
        if row is not None and row.role in ("user", "continuation"):
            set_turn_error(row, code)


def set_turn_error(row: ChatMessage, code: str) -> None:
    row.extras_json = json.dumps({**_json_object(row.extras_json), "turn_error": code})


async def start_continuation(card: ChatMessage, *, answer_id: str, context_id: str) -> ChatMessage | None:
    """Compare the history and result again while claiming the click. Never claim the card."""
    async with get_session_maker().begin() as session:
        await user_preference.lock(session)
        conversation = await session.get(ChatConversation, card.conversation_id, with_for_update=True)
        if conversation is None or conversation.routine_id is not None:
            return None
        latest = await session.scalar(select(ChatMessage.id).where(
            ChatMessage.conversation_id == conversation.id
        ).order_by(ChatMessage.created_at.desc()).limit(1))
        if latest != answer_id:
            return None
        source = await session.get(ChatContext, card.context_id)
        if (source is None or source.revoked or source.routine_run_id is not None
                or source.conversation_id != conversation.id):
            return None
        current = await session.get(ChatMessage, card.id, with_for_update=True)
        if (current is None or current.context_id != source.id or current.conversation_id != conversation.id
                or current.proposal_status != "done" or current.proposal_json != card.proposal_json):
            return None
        click = ChatMessage(conversation_id=conversation.id, context_id=context_id,
                            role="continuation", continues_proposal_id=card.id)
        session.add(click)
        return click


async def claim_proposal(message_id: str, *, required_accounts: Collection[str] = (),
                         mail_ids: Collection[str] = (), label_write: str | None = None,
                         standing_kind: str | None = None, operation: str = "confirm") -> ChatMessage | None:
    async with get_session_maker()() as session:
        message = await claim_proposal_in_session(session, message_id, standing_kind=standing_kind, operation=operation)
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


async def claim_manual_unsubscribe(message: ChatMessage, attempt_id: str, account_id: str, address: str, completed_json: str) -> ChatMessage | None:
    """Claim the result and its exact waiting attempt together before any archive action."""
    from db.accessors import mail_unsubscribe_attempt

    async with get_session_maker()() as session:
        claimed = await claim_proposal_in_session(session, message.id, manual_result=message.proposal_json, operation="confirm")
        if claimed is None:
            return None
        context = await session.get(ChatContext, claimed.context_id)
        if account_id not in json.loads(context.account_scope_json)["account_ids"]:
            raise chat_settings.AccountNotGranted
        if not await mail_unsubscribe_attempt.complete_link(session, attempt_id, account_id, address):
            return None
        # Recovery must never offer a link whose receipt was already consumed.
        claimed.proposal_json = completed_json
        await session.commit()
        return claimed


async def claim_proposal_in_session(session: AsyncSession, message_id: str, *,
                                    standing_kind: str | None = None,
                                    manual_result: str | None = None, operation: str | None = None) -> ChatMessage | None:
    """Claim a local mutation without committing; UPDATE holds the row lock.

    A local mutation that keeps claim, effect and finish in one transaction rolls back to pending.
    Callers committing the claim before a provider action or filing batches supply the operation
    so the claim records the owning process. Most provider actions use claim_proposal for this.
    The context predicate deliberately matches the existing claim boundary.

    ``standing_kind`` marks a claim made without the owner's click: it succeeds only while that
    kind still has a standing approval, read under a shared row lock in this transaction, so a
    turn-off committed before the claim leaves the card pending. The same UPDATE records
    ``standing_approval`` in the card, so a card recovered after an interrupted run keeps it.
    Routine runs and continuations always leave their cards for the owner's click.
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
        if context.routine_run_id is not None or await session.scalar(select(ChatMessage.id).where(
            ChatMessage.conversation_id == context.conversation_id, ChatMessage.context_id == context.id,
            ChatMessage.role == "continuation",
        ).limit(1)):
            return None
        if not await chat_approval.permits_in_session(session, standing_kind):
            return None
        stored = (await session.execute(select(ChatMessage.proposal_json).where(
            ChatMessage.id == message_id).with_for_update())).scalar_one()
        marker["proposal_json"] = json.dumps({**json.loads(stored), "standing_approval": True}, ensure_ascii=False)
    claimed_at = utcnow()
    if operation is not None:
        extras = (await session.execute(select(ChatMessage.extras_json).where(
            ChatMessage.id == message_id, eligible).with_for_update())).scalar_one_or_none()
        if extras is None:
            return None
        metadata = _json_object(extras)
        metadata.pop("item_checkpoint", None)
        marker["extras_json"] = json.dumps({
            **metadata,
            "confirmation_process": {
                **_claim_process.current(), "operation": operation,
                "session_lock": await proposal_claim_lock(), "claimed_at": claimed_at.isoformat(),
            },
        })
    result = await session.execute(
        update(ChatMessage).where(
            ChatMessage.id == message_id, ChatMessage.role == "proposal",
            eligible,
            select(ChatContext.id).where(
                ChatContext.id == ChatMessage.context_id, ChatContext.revoked.is_(False)
            ).exists(),
        ).values(proposal_status="running", claimed_at=claimed_at, **marker).returning(ChatMessage)
    )
    return result.scalar_one_or_none()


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
    message = result.scalar_one()
    await calendar_proposal_queue.release(session, message)
    return message


async def commit_and_publish(session: AsyncSession, message: ChatMessage) -> ChatMessage:
    """Commit settlement before any provider reads needed by the next card."""
    await session.commit()
    return await calendar_proposal_queue.publish_after_commit(message)


async def cancel_proposal(message_id: str) -> ChatMessage | None:
    """Cancel only a pending proposal; never interrupt an executing confirmation.

    The card's browser uploads are deleted in the same transaction, so a cancelled card leaves no rows.
    """
    from db.accessors import mail_draft_attachment
    async with get_session_maker()() as session:
        await user_preference.lock(session)
        result = await session.execute(
            update(ChatMessage)
            .where(ChatMessage.id == message_id, ChatMessage.proposal_status == "pending")
            .values(proposal_status="cancelled")
            .returning(ChatMessage)
        )
        message = result.scalar_one_or_none()
        if message is None:
            return None
        await mail_draft_attachment.delete_for_proposal_in_session(session, message_id)
        await calendar_proposal_queue.release(session, message)
        return await commit_and_publish(session, message)


async def set_proposal_in_session(
    session: AsyncSession, message_id: str, *, proposal_json: str, proposal_status: str, expected_statuses: tuple[str, ...] | None = None,
    expected_claimed_at: datetime | None = None,
) -> ChatMessage | None:
    """Update a card inside the caller's transaction; the caller commits."""
    statement = update(ChatMessage).where(ChatMessage.id == message_id)
    if expected_statuses is not None:
        statement = statement.where(ChatMessage.proposal_status.in_(expected_statuses))
    if expected_claimed_at is not None:
        statement = statement.where(ChatMessage.proposal_status == "running", ChatMessage.claimed_at == expected_claimed_at)
    result = await session.execute(
        statement.values(proposal_json=proposal_json, proposal_status=proposal_status).returning(ChatMessage)
    )
    return result.scalar_one_or_none()


async def set_proposal(
    message_id: str, *, proposal_json: str, proposal_status: str, expected_statuses: tuple[str, ...] | None = None,
    expected_claimed_at: datetime | None = None,
) -> ChatMessage | None:
    async with get_session_maker()() as session:
        if proposal_status != "running":
            await user_preference.lock(session)
        if proposal_status == "pending" and expected_statuses == ("running",):
            # A refused draft save may reopen only while no later turn has
            # replaced it, even if the successor has already settled.
            row = await session.get(ChatMessage, message_id, with_for_update=True)
            if row and _json_object(row.extras_json).get("replacement"):
                proposal_status = "cancelled"
        message = await set_proposal_in_session(
            session, message_id, proposal_json=proposal_json, proposal_status=proposal_status, expected_statuses=expected_statuses,
            expected_claimed_at=expected_claimed_at,
        )
        if message is None:
            return None
        if expected_claimed_at is not None and proposal_status != "running":
            extras = _json_object(message.extras_json)
            if extras.pop("item_checkpoint", None) is not None:
                message.extras_json = json.dumps(extras)
        await calendar_proposal_queue.release(session, message)
        return await commit_and_publish(session, message)


async def checkpoint_items(message_id: str, claimed_at: datetime, result: dict, *, initial: str | None = None) -> bool:
    """Keep the changing result on the same row without rewriting up to 10,000 mail previews.

    Lock only for the merge so concurrent queue changes and process evidence survive. The
    selection is written once. Settlement folds the latest result back into proposal_json.
    """
    async with get_session_maker().begin() as session:
        owner = (ChatMessage.id == message_id, ChatMessage.role == "proposal",
                 ChatMessage.proposal_status == "running", ChatMessage.claimed_at == claimed_at)
        raw = await session.scalar(select(ChatMessage.extras_json).where(*owner).with_for_update())
        if raw is None:
            return False
        extras = _json_object(raw)
        # Progress is fresh evidence of life even after a lost advisory-lock session.
        claim = extras.get("confirmation_process")
        if isinstance(claim, dict):
            claim.pop("session_missing_since", None)
        extras["item_checkpoint"] = result
        fields = {"extras_json": json.dumps(extras, ensure_ascii=False)}
        if initial is not None:
            fields["proposal_json"] = initial
        await session.execute(update(ChatMessage).where(*owner).values(**fields))
        return True


def proposal_payload(message: ChatMessage) -> dict:
    proposal = _json_object(message.proposal_json)
    if message.proposal_status == "running":
        checkpoint = _json_object(message.extras_json).get("item_checkpoint")
        if isinstance(checkpoint, dict):
            proposal["result"] = checkpoint
    return proposal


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


async def _cancel_open_proposals(
    session: AsyncSession, conversation_id: str, *, replacement: ChatMessage | None = None,
) -> int:
    from db.accessors import mail_draft_attachment, preference_candidate
    from db.models.preference_candidate import PreferenceCandidate
    candidates = (await session.execute(select(PreferenceCandidate).where(
        PreferenceCandidate.conversation_id == conversation_id,
        PreferenceCandidate.status == 'pending', PreferenceCandidate.proposal_id.is_not(None),
    ))).scalars()
    for candidate in candidates:
        # Leave the candidate available for a later review.
        await preference_candidate.detach(session, candidate)
    # Keep any running or unknown receipt. A settled card may also still have
    # a tail waiting for a provider check when the new turn takes the slot.
    outstanding = (await session.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == conversation_id,
        ChatMessage.proposal_status.in_(("queued", "running", "unknown")) | calendar_proposal_queue.waiting_clause(),
    ).with_for_update())).all()
    result = await session.execute(
        update(ChatMessage).where(ChatMessage.conversation_id == conversation_id, ChatMessage.proposal_status == "pending")
        .values(proposal_status="cancelled").returning(ChatMessage)
    )
    cancelled = result.scalars().all()
    cancelled_ids = {card.id for card in cancelled}
    discarded = 0
    for card in [*cancelled, *outstanding]:
        already_settled = card.proposal_status in calendar_proposal_queue.SETTLED and card.id not in cancelled_ids
        if already_settled and not calendar_proposal_queue.waiting(card):
            continue
        extras = _json_object(card.extras_json)
        discarded += calendar_proposal_queue.embedded_count(extras)
        if card.proposal_status == "queued":
            card.proposal_status = "superseded"
            discarded += 1
        if replacement is not None and not already_settled:
            extras["replacement"] = {"context_id": replacement.context_id}
        if "calendar_followups" in extras:
            extras.pop("calendar_followups")
            extras["calendar_sequence_closed"] = True
        card.extras_json = json.dumps(extras)
    if replacement is not None and discarded:
        replacement.extras_json = json.dumps({**_json_object(replacement.extras_json), "discarded_proposals": discarded})
    # A replaced card is cancelled here; its browser uploads go with it in the same transaction.
    if cancelled_ids:
        await mail_draft_attachment.delete_for_proposals_in_session(session, cancelled_ids)
    return len(cancelled)


async def cancel_open_proposals(conversation_id: str) -> int:
    async with get_session_maker().begin() as session:
        await user_preference.lock(session)
        return await _cancel_open_proposals(session, conversation_id)


async def enqueue_in_turn(session: AsyncSession, card: ChatMessage) -> ChatMessage | None:
    """The same lock serializes replacement, publication and claims, including across replicas."""
    if not card.context_id:
        return None
    head = await calendar_proposal_queue.open_head(session, card.conversation_id)
    if not head:
        return None
    # A calendar clarification can continue an earlier context's sequence.
    followups = _json_object(head.extras_json).get("calendar_followups")
    if head.context_id != card.context_id and not any(
        isinstance(entry, dict) and entry.get("context_id") == card.context_id
        for entry in (followups if isinstance(followups, list) else [])
    ):
        return None
    calendar_proposal_queue.enqueue(session, head, card)
    return head


async def replace_with_calendar_proposal(card: ChatMessage, source_id: str, connection_ref: str) -> ChatMessage:
    return await replace_with_proposal(card, calendar_target=(source_id, connection_ref))


async def replace_with_proposal(card: ChatMessage, *, calendar_target: tuple[str, str] | None = None,
                                followups: tuple[ChatMessage, ...] = ()) -> ChatMessage:
    async with get_session_maker().begin() as session:
        await user_preference.lock(session)
        if calendar_target and not await calendar_proposal_queue.can_offer(session, card.conversation_id, card.context_id, *calendar_target):
            raise calendar_proposal_queue.TargetUnavailable
        head = await enqueue_in_turn(session, card)
        if head is None:
            await _cancel_open_proposals(session, card.conversation_id, replacement=card)
            session.add(card)
            head = card
        for following in followups:
            calendar_proposal_queue.enqueue(session, head, following)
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


def _json_object(raw: str) -> dict:
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def queue_progress(message: ChatMessage) -> tuple[int | None, int | None, int]:
    """Only public counters. Follow-up commands and private bindings stay in storage."""
    if message.role != "proposal":
        return None, None, 0
    extras = _json_object(message.extras_json)
    skipped = extras.get("skipped_proposals", 0)
    skipped = skipped if isinstance(skipped, int) and skipped > 0 else 0
    position = extras.get("queue_position", 1)
    following = extras.get("calendar_followups", [])
    if (message.proposal_status in ("pending", "running", "unknown") and isinstance(following, list)
            and isinstance(position, int) and position > 0 and position + len(following) > 1):
        return position, position + len(following), skipped
    return None, None, skipped


def discarded_proposals(message: ChatMessage) -> int:
    if message.role != "proposal":
        return 0
    count = _json_object(message.extras_json).get("discarded_proposals")
    return count if type(count) is int and count > 0 else 0


def proposal_replacement(message: ChatMessage) -> dict | None:
    """An inserted successor marks a replaced card. Older cards have no recorded cause."""
    replacement = _json_object(message.extras_json).get("replacement")
    return replacement if message.proposal_status == "cancelled" and isinstance(replacement, dict) else None


async def end_interrupted_proposal(message: ChatMessage) -> ChatMessage:
    """Settle only the exact running claim whose owner is gone."""
    from db.accessors import mail_draft_attachment

    if message.role != "proposal" or message.proposal_status != "running" or message.claimed_at is None:
        return message
    extras = _json_object(message.extras_json)
    claim = extras.get("confirmation_process")
    # An older server may have claimed the card again without replacing the process marker.
    if not isinstance(claim, dict) or claim.get("claimed_at") != message.claimed_at.isoformat():
        return message
    # Read a separate snapshot. Handling an uncertain session below must preserve the
    # entire checkpoint, including the in-flight ID, throughout the grace period.
    proposal = proposal_payload(message)
    kind = proposal.get("kind")
    if not isinstance(kind, str):
        return message
    result = proposal.get("result") or {}
    if not isinstance(result, dict) or not isinstance(result.get("failed", []), list):
        return message

    if kind in {"calendar", "google_task"}:
        # Keep the existing provider receipt check available.
        status = "unknown"
    elif kind == "send" and claim.get("operation") == "attachment_reread":
        # A reread cannot send or save a draft. Keep its selection and uploads available.
        status = "cancelled" if extras.get("replacement") else "pending"
    else:
        code = "interrupted"
        item_id = message.id
        if kind == "send":
            item_id = "draft"
            code = "draft_save_unconfirmed" if claim.get("operation") == "save_draft" else "send_unconfirmed"
        progress = result.get("item_progress") or result.get("search_progress")
        problem = {"id": item_id, "code": code}
        if isinstance(progress, dict) and (current := progress.pop("current_id", None)):
            # Only this item could have reached the provider. The tail was never started.
            problem.update(id=current, outcome="unconfirmed")
        proposal["result"] = {**result, "failed": [problem, *result.get("failed", [])]}
        has_item_outcome = any(isinstance(item, dict) and item.get("outcome") in ("partial", "unconfirmed")
                               for item in proposal["result"]["failed"])
        status = "partial" if (
            result.get("done") or result.get("undo_action_ids") or result.get("manual") or has_item_outcome
        ) else "failed"

    async with get_session_maker().begin() as session:
        await user_preference.lock(session)
        gone = await _claim_process.is_gone(session, claim)
        if gone is False:
            return message
        observed = update(ChatMessage).where(
            ChatMessage.id == message.id, ChatMessage.role == "proposal",
            ChatMessage.proposal_status == "running",
            ChatMessage.claimed_at == message.claimed_at,
            ChatMessage.extras_json == message.extras_json,
            ChatMessage.proposal_json == message.proposal_json,
        ).returning(ChatMessage)
        if gone is None:
            now = await session.scalar(select(func.clock_timestamp()))
            try:
                missing_since = datetime.fromisoformat(claim.get("session_missing_since", ""))
                grace_elapsed = now - missing_since >= _CLAIM_SESSION_LOSS_GRACE
            except (TypeError, ValueError):
                extras["confirmation_process"] = {**claim, "session_missing_since": now.isoformat()}
                marked = (await session.execute(
                    observed.values(extras_json=json.dumps(extras))
                )).scalar_one_or_none()
                return marked or await session.get(ChatMessage, message.id) or message
            if not grace_elapsed:
                return message
        extras.pop("item_checkpoint", None)
        settled = (await session.execute(observed.values(
            proposal_status=status, proposal_json=json.dumps(proposal), extras_json=json.dumps(extras)
        ))).scalar_one_or_none()
        if settled is not None and kind == "send" and status != "pending":
            await mail_draft_attachment.delete_for_proposal_in_session(session, settled.id)
        await calendar_proposal_queue.release(session, settled)
        current = settled or await session.get(ChatMessage, message.id) or message
    return await calendar_proposal_queue.publish_after_commit(current)
