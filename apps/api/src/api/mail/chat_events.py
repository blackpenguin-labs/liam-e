"""Typed events emitted during a chat turn."""
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from api.mail.chat_schemas import ChatMessageOut, CalendarRefOut


class EventModel(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


class StartEvent(EventModel):
    event: Literal['start'] = 'start'
    conversation_id: str
    user_message_id: str
    model: str


class StatusEvent(EventModel):
    event: Literal['status'] = 'status'
    code: Literal['thinking', 'searching', 'reading', 'checking_deadlines', 'finding_newsletters', 'preparing_proposal']
    count: int | None = None


class DeltaEvent(EventModel):
    event: Literal['delta'] = 'delta'
    text: str


class MailRefOut(EventModel):
    id: str
    account_id: str
    color_index: int
    subject: str
    sender_name: str
    snippet: str
    internal_date: datetime | None
    deadline: date | None
    is_flagged: bool


class MailsEvent(EventModel):
    event: Literal['mails'] = 'mails'
    mails: list[MailRefOut]


class CalendarsEvent(EventModel):
    event: Literal['calendars'] = 'calendars'
    calendars: list[CalendarRefOut]


class ProposalEvent(EventModel):
    event: Literal['proposal'] = 'proposal'
    message: ChatMessageOut


class SuggestionsEvent(EventModel):
    event: Literal['suggestions'] = 'suggestions'
    items: list[str] = Field(max_length=3)


class DoneEvent(EventModel):
    event: Literal['done'] = 'done'
    conversation_id: str
    message_id: str
    stopped: bool


class ErrorEvent(EventModel):
    """`model_access`: the Mistral API refused the call (401, 402 or 403), so a retry cannot help until
    access or credit is restored in the Mistral account. `model_server_access`: the same refusal from
    an OpenAI-compatible model server, fixed on that server. `model_unknown`: the conversation's model is
    no longer configured (LLM_CHAT_MODELS). `conversation_recipient_change_requires_new`: an earlier turn
    loaded preferences for another model recipient, so its history needs a new conversation.
    `context_too_large`: the current round exceeds the configured context even after trimming history.
    `model_unavailable`: any other model failure."""
    event: Literal['error'] = 'error'
    code: Literal['model_unavailable', 'model_access', 'model_server_access', 'model_unknown', 'context_too_large', 'aborted', 'internal', 'context_revoked', 'conversation_recipient_change_requires_new', 'calendar_reference_unavailable', 'preferences_unavailable', 'continuation_unavailable', 'continuation_limit']


ChatEvent = Annotated[StartEvent | StatusEvent | DeltaEvent | MailsEvent | CalendarsEvent | ProposalEvent | SuggestionsEvent | DoneEvent | ErrorEvent, Field(discriminator='event')]
