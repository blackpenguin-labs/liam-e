"""One message in a chat conversation.

``role`` is ``user``, ``continuation``, ``assistant``, ``tool`` or ``proposal``; legacy rows may use
``draft`` and ``draft_json``. Assistant messages that called tools carry their calls in
``tool_payload_json``. Proposals are stored in ``proposal_json`` with ``proposal_status``;
their actions are executed only after ``POST /api/v1/chat/proposals/{proposal_id}/confirm``.
"""

from datetime import datetime

from sqlalchemy import Index, text
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow


class ChatMessage(SQLModel, table=True):
    __tablename__ = "chat_message"
    __table_args__ = (
        Index("ix_chat_message_conversation_created", "conversation_id", "created_at"),
        Index("uq_chat_message_open_proposal", "conversation_id", unique=True,
              postgresql_where=text("proposal_status = 'pending'")),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    conversation_id: str = Field(index=True)
    role: str
    # Only a click starting a continuation fills this. Each card can start at most one turn.
    continues_proposal_id: str | None = Field(default=None, unique=True, index=True)
    context_id: str | None = None
    content: str = ""
    tool_name: str = ""
    tool_payload_json: str = ""
    draft_json: str = ""
    proposal_json: str = ""
    # Published cards move from pending to running and a result, or to cancelled.
    # Unpublished cards are queued, skipped or superseded.
    proposal_status: str = ""
    stopped: bool = False
    extras_json: str = ""  # mails, suggestions and model
    # When the card was claimed (set with ``proposal_status = 'running'``); empty on older rows.
    claimed_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    created_at: datetime = Field(
        default_factory=utcnow, sa_column=utc_datetime_column()
    )
