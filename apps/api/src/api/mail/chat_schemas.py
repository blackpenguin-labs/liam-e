"""Chat response models shared by the domain and HTTP routes."""

import json
from datetime import datetime
from typing import Literal

from db.accessors import chat_message
from db.models.chat_message import ChatMessage
from pydantic import BaseModel, Field, ValidationError

from api.mail.newsletters import NewsletterView
from api.mail.proposals import Proposal, proposal_view
from api.skills.types import SkillExecutionRef


class CalendarRefOut(BaseModel):
    source_id: str
    occurrence_id: str


class SkippedUnsubscribeOut(BaseModel):
    reason: Literal['no_usable_route', 'item_limit', 'sender_not_found', 'proposal_not_pending']
    address: str | None = Field(default=None, max_length=320)


ChatErrorCode = Literal['model_unavailable', 'model_access', 'model_server_access', 'model_unknown', 'context_too_large', 'aborted', 'internal', 'context_revoked', 'conversation_recipient_change_requires_new', 'calendar_reference_unavailable', 'preferences_unavailable', 'continuation_unavailable', 'continuation_limit']


class ChatExtrasOut(BaseModel):
    # Stored routine failures can also carry codes outside the chat stream contract.
    turn_error: str | None = None
    newsletters: list[NewsletterView] = Field(default_factory=list)
    mails: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    model: str = ""
    calendars: list[CalendarRefOut] = Field(default_factory=list)
    skill: SkillExecutionRef | None = None
    skipped_unsubscribes: list[SkippedUnsubscribeOut] = Field(default_factory=list)


class ContextOut(BaseModel):
    id: str
    prompt_revision_id: str | None
    prompt_hash: str | None
    app_prompt_version: str
    account_scope_json: str
    mail_scope_version: int | None = None
    calendar_scope_json: str = '[]'
    calendar_sources_replaced: bool = False
    google_tasks_scope_json: str = "{}"
    task_scope_json: str = '{"source":"none"}'
    preference_revision_id: str | None
    preference_revision_ids_json: str = '[]'
    preference_resolver_version: str = '1'
    preferences_enabled: bool = False
    skill_id: str | None = None
    skill_revision_id: str | None = None
    skill_hash: str | None = None
    # Set on the turn of a routine run (#304). Its calendar scope is the routine's stored selection,
    # which may be fewer calendars than the chat can read.
    routine_run_id: str | None = None
    revoked: bool


class ChatMessageOut(BaseModel):
    id: str
    conversation_id: str
    role: str
    content: str
    tool_name: str
    created_at: datetime
    # When a proposal card was last claimed. The app hints at a card that has run for a long time,
    # and tells an answer it still holds from a claim that came after it.
    claimed_at: datetime | None = None
    proposal: Proposal | None
    proposal_status: str
    continuation: Literal['available', 'limit'] | None = None
    queue_position: int | None = None
    queue_total: int | None = None
    skipped_proposals: int = 0
    discarded_proposals: int = 0
    stopped: bool
    extras: ChatExtrasOut
    context: ContextOut | None = None


def to_message_out(message: ChatMessage) -> ChatMessageOut:
    proposal = proposal_view(message)
    status = ""
    if message.role == "proposal":
        status = "replaced" if chat_message.proposal_replacement(message) is not None else message.proposal_status
    elif message.role == "draft":
        status = {"sent": "done", "failed": "failed", "cancelled": "cancelled", "pending": "cancelled"}.get(json.loads(message.draft_json).get("status"), "cancelled")
    try:
        extras = ChatExtrasOut.model_validate_json(message.extras_json) if message.extras_json else ChatExtrasOut()
    except ValidationError:
        if not proposal:
            raise
        # The confirmed command lives in proposal_json. A damaged queue cannot hide the card.
        extras = ChatExtrasOut()
    position, total, skipped = chat_message.queue_progress(message)
    return ChatMessageOut(
        id=message.id, conversation_id=message.conversation_id, role=message.role,
        content=message.content, tool_name=message.tool_name, created_at=message.created_at,
        claimed_at=message.claimed_at,
        proposal=proposal, proposal_status=status, stopped=message.stopped,
        queue_position=position, queue_total=total, skipped_proposals=skipped,
        discarded_proposals=chat_message.discarded_proposals(message),
        extras=extras,
    )
