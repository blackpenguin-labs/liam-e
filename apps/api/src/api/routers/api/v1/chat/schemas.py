"""Shared response models for the chat routers. Private module: not a route."""

from datetime import datetime

from db.models.chat_conversation import ChatConversation
from api.mail.chat_schemas import ChatExtrasOut, ChatMessageOut, to_message_out  # noqa: F401
from pydantic import BaseModel


class ConversationOut(BaseModel):
    id: str
    title: str
    model: str
    prompt_revision_id: str | None
    version: int
    account_scope_json: str | None
    # Set on a conversation a routine run started (#304); it is removed after retention unless the
    # owner continued it.
    routine_id: str | None = None
    running_user_message_id: str | None = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_model(cls, conversation: ChatConversation, *, running_user_message_id: str | None = None) -> "ConversationOut":
        return cls(
            id=conversation.id,
            running_user_message_id=running_user_message_id,
            title=conversation.title,
            model=conversation.model,
            prompt_revision_id=conversation.prompt_revision_id,
            version=conversation.version,
            account_scope_json=conversation.account_scope_json,
            routine_id=getattr(conversation, "routine_id", None),
            created_at=conversation.created_at,
            updated_at=conversation.updated_at,
        )


class ChatTurnResponse(BaseModel):
    conversation_id: str
    messages: list[ChatMessageOut]
