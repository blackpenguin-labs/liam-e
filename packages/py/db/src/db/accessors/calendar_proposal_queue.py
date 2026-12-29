"""Keep prepared proposals behind the conversation's single confirmation card."""

import json
import logging
from collections.abc import Awaitable, Callable, Sequence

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


# The API supplies the typed command checks. The DB package does not import the API.
validate_command: Callable[[AsyncSession, ChatContext, dict, str], Awaitable[bool]] | None = None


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
    # Before queues covered every kind, appointments were embedded in the preceding card.
    payload = entry.get("proposal")
    if (isinstance(payload, dict) and payload.get("kind") == "calendar"
            and isinstance(payload.get("calendar"), dict) and payload["calendar"].get("action") == "create"
            and isinstance(payload.get("reason"), str)):
        return ChatMessage(conversation_id=previous.conversation_id, context_id=entry["context_id"],
            role="proposal", content=payload["reason"], proposal_json=json.dumps(payload))
    return None


async def _publish_next(session: AsyncSession, previous: ChatMessage, extras: dict) -> ChatMessage | None:
    followups = extras.pop("calendar_followups")
    position = extras.get("queue_position", 1)
    if not isinstance(position, int) or position < 1:
        position = 1
    skipped = 0
    for offset, entry in enumerate(followups, 1):
        card = None
        try:
            async with session.begin_nested():
                card = await _candidate(session, previous, entry)
                eligible = card and await _eligible(session, card)
            if eligible:
                remaining = followups[offset:]
                card.proposal_status = "pending"
                card.extras_json = json.dumps({"calendar_followups": remaining, "queue_position": position + offset})
                session.add(card)
                extras["next_calendar_proposal_id"] = card.id
                return card
        except Exception as error:
            # A bad command or a failed provider lookup cannot undo the previous
            # decision. Log only the class and report the omission on that card.
            logging.getLogger(__name__).warning("proposal_queue=skipped error=%s", type(error).__name__)
        if card:
            card.proposal_status = "skipped"
            # A skipped preference has no owner decision. Keep it reviewable.
            if _metadata(card.proposal_json).get("kind") == "preference":
                await session.execute(update(PreferenceCandidate).where(
                    PreferenceCandidate.proposal_id == card.id, PreferenceCandidate.status == "pending",
                ).values(proposal_id=None))
        skipped += 1
        extras["skipped_proposals"] = skipped
    extras["calendar_followups"] = []
    return None


async def release(session: AsyncSession, card: ChatMessage | None) -> None:
    """Advance once, in the settlement transaction. An unknown write still needs its check."""
    if card is None or not card.extras_json or card.proposal_status not in {"cancelled", "done", "partial", "failed"}:
        return
    extras = _metadata(card.extras_json)
    if not isinstance(extras.get("calendar_followups"), list) or extras.get("calendar_sequence_closed"):
        return
    extras["calendar_sequence_closed"] = True
    if extras["calendar_followups"]:
        # Autoflush is off. A just-deleted folder or changed rule must already
        # be visible to the checks in this transaction.
        await session.flush()
        await _publish_next(session, card, extras)
    card.extras_json = json.dumps(extras)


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
        if not isinstance(extras.get("calendar_followups"), list) or (not closed and card.proposal_status not in {"pending", "running", "unknown"}):
            raise SequenceReplaced
        target = payload["calendar"]
        if not await can_offer(session, conversation_id, context_id, target["source_id"], target["connection_ref"]):
            raise TargetUnavailable
        following = ChatMessage(conversation_id=conversation_id, context_id=context_id, role="proposal",
                                content=payload["reason"], proposal_json=json.dumps(payload))
        if closed:
            if await session.scalar(select(ChatMessage.id).where(ChatMessage.conversation_id == conversation_id,
                    ChatMessage.proposal_status == "pending")):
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
