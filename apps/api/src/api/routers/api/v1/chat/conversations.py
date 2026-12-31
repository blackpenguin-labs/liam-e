"""List chat conversations."""

from db.accessors import chat_conversation as conversation_access
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from db.accessors import chat_context, routine_run
from db.accessors.prompt_template import StaleVersion
from api.errors import refuse
from api.mail import chat_turns
from api.mail.models_catalog import list_chat_models, require_available_model
from api.mcp.exposure import agent_caller

from . import schemas

router = APIRouter()


@router.get(
    "",
    operation_id="chat_conversations_list",
    summary="List all chat conversations, newest first",
)
async def list_conversations(request: Request = None) -> list[schemas.ConversationOut]:
    """List all chat conversations, most recently updated first."""
    conversations = await conversation_access.list_conversations()
    # Routines are browser-only (#304): an agent caller sees neither a routine's name (the title)
    # nor the id that would open its conversation.
    external = request is not None and agent_caller(request)
    if external:
        conversations = [c for c in conversations if getattr(c, "routine_id", None) is None]
    running = {} if external else await routine_run.running_requests(
        [c.id for c in conversations if getattr(c, "routine_id", None) is not None])
    return [schemas.ConversationOut.from_model(c, running_user_message_id=(
        None if external else running.get(c.id) or chat_turns.running_message(c.id))) for c in conversations]


class StopTurn(BaseModel):
    user_message_id: str


@router.post("/{conversation_id}/stop", operation_id="chat_turn_stop", summary="Stop a specific typed chat turn")
async def stop_turn(conversation_id: str, body: StopTurn) -> bool:
    """Return true only when this turn was stopped and its partial answer saved."""
    return await chat_turns.stop(conversation_id, body.user_message_id)


class ChatConversationUpdateIn(BaseModel):
    expected_version: int = Field(ge=1)
    prompt_revision_id: str | None = None
    model: str | None = None
    title: str | None = None


@router.patch('/{conversation_id}', operation_id='chat_conversation_update', summary='Update a chat conversation')
async def update_conversation(conversation_id: str, body: ChatConversationUpdateIn) -> schemas.ConversationOut:
    """Change the title or the model used for future turns."""
    if await conversation_access.get_conversation(conversation_id) is None:
        raise refuse(404, 'conversation_not_found', 'Diese Unterhaltung gibt es nicht mehr. Starte eine neue Unterhaltung.')
    model = None
    title = None
    if 'model' in body.model_fields_set:
        model = body.model if body.model is not None else ''
        if body.model is not None:
            require_available_model(model, await list_chat_models())
    if 'title' in body.model_fields_set and body.title is not None:
        title = body.title.strip()[:120]
        if not title:
            raise refuse(422, 'title_empty', 'Gib einen Titel für die Unterhaltung ein.')
    try:
        conversation = await chat_context.configure(conversation_id, body.expected_version,
            model=model, title=title, revision_id=body.prompt_revision_id,
            change_revision='prompt_revision_id' in body.model_fields_set)
    except StaleVersion:
        raise refuse(409, 'version_conflict', 'Die Unterhaltung wurde inzwischen geändert. Lade sie neu.') from None
    except chat_context.ContextUnavailable:
        raise refuse(404, 'context_unavailable', 'Die Unterhaltung oder Vorlage ist nicht verfügbar. Lade die Übersicht neu.') from None
    if conversation is None:
        raise refuse(404, 'conversation_not_found', 'Diese Unterhaltung gibt es nicht mehr. Starte eine neue Unterhaltung.')
    running = await routine_run.running_requests([conversation.id]) if conversation.routine_id is not None else {}
    return schemas.ConversationOut.from_model(conversation, running_user_message_id=(
        running.get(conversation.id) or chat_turns.running_message(conversation.id)))
