"""Keep prepared proposals behind the conversation's single confirmation card."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import NamedTuple

from sqlalchemy import select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from db.accessors import calendar_source, chat_context, chat_settings, user_preference
from db.engine import get_session_maker
from db.models.calendar_source import CalendarSource
from db.models.calendar_sync_state import CalendarSyncState
from db.models.chat_context import ChatContext
from db.models.chat_message import ChatMessage
from db.models.preference_candidate import PreferenceCandidate


class SequenceReplaced(ValueError):
    """Another proposal superseded this appointment sequence."""


class TargetUnavailable(ValueError):
    """The prepared calendar no longer permits this proposal."""


async def can_offer(session: AsyncSession, conversation_id: str, context_id: str | None,
                    source_id: str, connection_ref: str) -> bool:
    if not context_id:
        return False
    context = await session.get(ChatContext, context_id, with_for_update={"read": True}, populate_existing=True)
    if (context is None or context.revoked or context.conversation_id != conversation_id
            or source_id not in json.loads(context.calendar_scope_json)):
        return False
    # Sync and source lifecycle writers lock this row before changing capabilities
    # or sync state. Keep a shared lock until the card or queue entry commits.
    source = await session.get(CalendarSource, source_id, with_for_update={"read": True}, populate_existing=True)
    if source is None or source.connection_ref != connection_ref:
        return False
    state = await session.get(CalendarSyncState, source_id, populate_existing=True)
    return (calendar_source.chat_access(source, state) == "writable"
            and await chat_settings.permits_context(session, context)
            and await calendar_source.permits_context(session, context))


def sequence_extras(followups: Sequence[dict] = ()) -> str:
    return json.dumps({"calendar_followups": list(followups)})


def _metadata(raw: str) -> dict:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


SETTLED = ("cancelled", "done", "partial", "failed")
ACTIVE = ("pending", "running", "unknown")


def waiting_clause():
    # The JSON is stored as text and older rows can contain malformed JSON.
    return (ChatMessage.proposal_status.in_(SETTLED)
            & ChatMessage.extras_json.contains('"calendar_followups"')
            & ~ChatMessage.extras_json.contains('"calendar_sequence_closed": true'))


def waiting(card: ChatMessage) -> bool:
    if card.proposal_status not in SETTLED:
        return False
    extras = _metadata(card.extras_json)
    return (isinstance(extras.get("calendar_followups"), list)
            and bool(extras["calendar_followups"]) and not extras.get("calendar_sequence_closed"))


async def open_head(session, conversation_id: str) -> ChatMessage | None:
    """The card occupying the slot, including a settled head waiting for provider checks."""
    rows = await session.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.role == "proposal",
        ChatMessage.proposal_status.in_(ACTIVE) | waiting_clause(),
    ).order_by(ChatMessage.created_at.desc()).with_for_update())
    return next((row for row in rows if not _metadata(row.extras_json).get("replacement")
                 and (row.proposal_status in ACTIVE or waiting(row))), None)


ProviderCheck = Callable[[], Awaitable[bool]]
CommandCheck = bool | ProviderCheck


class DeferredCheck(NamedTuple):
    card_id: str
    payload: str
    run: ProviderCheck


# The API supplies the typed command checks. The DB package does not import the API.
validate_command: Callable[[AsyncSession, ChatContext, dict, str], Awaitable[CommandCheck]] | None = None


async def _eligible(session, card):
    if not card.context_id or validate_command is None:
        return False
    context = await session.get(ChatContext, card.context_id, with_for_update={"read": True}, populate_existing=True)
    if (not context or context.revoked or context.conversation_id != card.conversation_id
            or not await chat_context.permits_skill_in_session(session, context)):
        return False
    payload = json.loads(card.proposal_json)
    if target := payload.get("calendar"):
        if not await can_offer(session, card.conversation_id, card.context_id, target["source_id"], target["connection_ref"]):
            return False
    elif not await chat_settings.permits_context(session, context) or not await calendar_source.permits_context(session, context):
        return False
    return await validate_command(session, context, payload, card.id)


def enqueue(session, head: ChatMessage, card: ChatMessage) -> None:
    """Keep the original calendar queue key so previously prepared appointments stay in order."""
    extras = _metadata(head.extras_json)
    entries = extras.setdefault("calendar_followups", [])
    if not isinstance(entries, list) or extras.get("calendar_sequence_closed") or extras.get("replacement"):
        raise SequenceReplaced
    entries.append({"id": card.id, "context_id": card.context_id})
    head.extras_json = json.dumps(extras)
    card.proposal_status = "queued"
    card.extras_json = json.dumps({"queued_behind": head.id})
    session.add(card)


async def _candidate(session, previous, entry):
    if not isinstance(entry, dict) or not isinstance(entry.get("context_id"), str):
        return None
    if "id" in entry:
        if not isinstance(entry["id"], str):
            return None
        card = await session.get(ChatMessage, entry["id"], with_for_update=True)
        if (card and card.role == "proposal" and card.proposal_status == "queued"
                and card.conversation_id == previous.conversation_id and card.context_id == entry["context_id"]):
            return card
        return None
    if payload := _legacy_payload(entry):
        return ChatMessage(conversation_id=previous.conversation_id, context_id=entry["context_id"],
            role="proposal", content=payload["reason"], proposal_json=json.dumps(payload))
    return None


def _legacy_payload(entry):
    # Before queues covered every kind, appointments were embedded in the preceding card.
    if not isinstance(entry, dict) or "id" in entry or not isinstance(entry.get("context_id"), str):
        return None
    payload = entry.get("proposal")
    if (isinstance(payload, dict) and payload.get("kind") == "calendar"
            and isinstance(payload.get("calendar"), dict) and payload["calendar"].get("action") == "create"
            and isinstance(payload.get("reason"), str)):
        return payload
    return None


def embedded_count(extras: dict) -> int:
    entries = extras.get("calendar_followups")
    return sum(bool(_legacy_payload(entry)) for entry in entries) if isinstance(entries, list) else 0


async def release(session: AsyncSession, previous: ChatMessage | None, *,
                  checked: tuple[str, str, bool] | None = None) -> DeferredCheck | None:
    """Advance with local checks under the lock, pausing for any required provider read."""
    if previous is None or previous.proposal_status not in SETTLED:
        return None
    extras = _metadata(previous.extras_json)
    followups = extras.get("calendar_followups")
    if not isinstance(followups, list) or extras.get("calendar_sequence_closed"):
        return None
    position = extras.get("queue_position", 1)
    if not isinstance(position, int) or position < 1:
        position = 1
    skipped = extras.get("skipped_proposals", 0)
    if not isinstance(skipped, int) or skipped < 0:
        skipped = 0
    # Autoflush is off. The preceding command's writes must be visible to local checks.
    if followups:
        await session.flush()
        # Older calendar follow-ups could take the pending slot beside an unknown
        # card. Preserve that decision and resume its predecessor's queue afterwards.
        if await session.scalar(select(ChatMessage.id).where(
            ChatMessage.conversation_id == previous.conversation_id,
            ChatMessage.proposal_status == "pending",
        )):
            return None
    for offset, entry in enumerate(followups):
        card = None
        try:
            async with session.begin_nested():
                card = await _candidate(session, previous, entry)
                eligible = await _eligible(session, card) if card else False
            if callable(eligible):
                if checked is None or checked[:2] != (card.id, card.proposal_json):
                    extras["calendar_followups"] = followups[offset:]
                    previous.extras_json = json.dumps(extras)
                    return DeferredCheck(card.id, card.proposal_json, eligible)
                eligible = checked[2]
            if eligible:
                card.proposal_status = "pending"
                card.extras_json = json.dumps({
                    "calendar_followups": followups[offset + 1:], "queue_position": position + skipped + 1,
                })
                session.add(card)
                extras["next_calendar_proposal_id"] = card.id
                break
        except Exception as error:
            # A damaged local command cannot undo the previous decision.
            logging.getLogger(__name__).warning("proposal_queue=skipped error=%s", type(error).__name__)
        if card:
            card.proposal_status = "skipped"
            if _metadata(card.proposal_json).get("kind") == "preference":
                await session.execute(update(PreferenceCandidate).where(
                    PreferenceCandidate.proposal_id == card.id, PreferenceCandidate.status == "pending",
                ).values(proposal_id=None))
        skipped += 1
        extras["skipped_proposals"] = skipped
    extras["calendar_followups"] = []
    extras["calendar_sequence_closed"] = True
    previous.extras_json = json.dumps(extras)
    return None


async def publish_after_commit(previous: ChatMessage) -> ChatMessage:
    """Resume a settled queue. The provider result only applies to the exact card checked."""
    checked = None
    while waiting(previous):
        async with get_session_maker().begin() as session:
            await user_preference.lock(session)
            current = await session.get(ChatMessage, previous.id, with_for_update=True)
            if current is None:
                break
            deferred = await release(session, current, checked=checked)
        previous = current
        if deferred is None:
            break
        try:
            async with asyncio.timeout(5):
                eligible = await deferred.run()
        except Exception as error:
            # Verification was inconclusive. The owner can still decide, and
            # confirmation runs its own checks before making any change.
            logging.getLogger(__name__).warning("proposal_queue=check_deferred error=%s", type(error).__name__)
            eligible = True
        checked = (deferred.card_id, deferred.payload, eligible)
    return previous


async def append(first_id: str, *, conversation_id: str, context_id: str | None, payload: dict) -> ChatMessage | None:
    """An owner in another tab may already have advanced the sequence by one or more cards."""
    async with get_session_maker().begin() as session:
        await user_preference.lock(session)
        card_id = first_id
        seen = set()
        while True:
            if card_id in seen:
                raise SequenceReplaced
            seen.add(card_id)
            card = await session.get(ChatMessage, card_id, with_for_update=True)
            if card is None or card.conversation_id != conversation_id:
                raise SequenceReplaced
            extras = _metadata(card.extras_json)
            card_id = extras.get("next_calendar_proposal_id")
            if not card_id:
                break
            if not isinstance(card_id, str):
                raise SequenceReplaced
        closed = extras.get("calendar_sequence_closed")
        if not isinstance(extras.get("calendar_followups"), list):
            raise SequenceReplaced
        if not closed and card.proposal_status not in ACTIVE and not waiting(card):
            raise SequenceReplaced
        target = payload["calendar"]
        if not await can_offer(session, conversation_id, context_id, target["source_id"], target["connection_ref"]):
            raise TargetUnavailable
        following = ChatMessage(conversation_id=conversation_id, context_id=context_id, role="proposal",
                                content=payload["reason"], proposal_json=json.dumps(payload))
        if closed:
            if await open_head(session, conversation_id):
                raise SequenceReplaced
            following.proposal_status = "pending"
            following.extras_json = sequence_extras()
            session.add(following)
            extras["next_calendar_proposal_id"] = following.id
            card.extras_json = json.dumps(extras)
        else:
            enqueue(session, card, following)
        return following


async def current_targets(session, *, previous_rule=None, previous_routine=None, occurrence=None,
                          folder_id=None, labels=(), destination=None) -> bool:
    """Read the state left by the preceding command, including uncommitted local changes."""
    from db.models.calendar_occurrence import CalendarOccurrence
    from db.models.mail_folder import MailFolder
    from db.models.mail_rule import MailRule
    from db.models.routine import Routine

    for model, previous in ((MailRule, previous_rule), (Routine, previous_routine)):
        if previous:
            row = await session.get(model, previous.id, with_for_update={"read": True}, populate_existing=True)
            if not row or row.version != previous.version:
                return False
    if occurrence:
        row = await session.get(CalendarOccurrence, occurrence.occurrence_id, with_for_update={"read": True})
        if not row or row.source_id != occurrence.source_id or not row.editable:
            return False
    if destination:
        row = await session.get(MailFolder, destination.destination_id, with_for_update={"read": True})
        if not row or row.kind != destination.kind or row.name != getattr(destination, "current_name", destination.name):
            return False
        if hasattr(destination, "current_name"):
            names = await session.scalars(select(MailFolder.name).where(
                MailFolder.kind == row.kind, MailFolder.id != row.id))
            if any(name.casefold() == destination.name.casefold() for name in names):
                return False
    targets = {key: "label" for key in labels}
    if folder_id:
        targets[folder_id] = "folder"
    if targets:
        rows = await session.scalars(select(MailFolder).where(MailFolder.id.in_(targets)).with_for_update(read=True))
        if {row.id: row.kind for row in rows} != targets:
            return False
    return True


async def mail_targets(session, ids):
    """Only the identity, scope and folder are needed, even for an entire trash folder."""
    from db.accessors import mail_message
    from db.models.mail_message import MailMessage

    rows = await session.execute(select(MailMessage.id, MailMessage.connector_alias_ids,
        MailMessage.account_id, MailMessage.folder).where(
            mail_message.matches_ids(ids), MailMessage.unverified_connector.is_(False)))
    return {key: (account, folder) for mid, aliases, account, folder in rows for key in (mid, *aliases)}
