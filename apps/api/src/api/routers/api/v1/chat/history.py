"""The message history of one conversation."""

from typing import Annotated

from db.accessors import chat_conversation as conversation_access
from db.accessors import chat_message as message_access
from db.accessors import chat_context as context_access
from fastapi import APIRouter, Query, Request

from api.errors import refuse
from api.mail.agent import visible_messages
from api.mail.chat_schemas import ContextOut, to_message_out
from api.mcp.exposure import agent_caller, agent_operation_refused
from api.routers.api.v1.google_tasks import require_google_tasks_owner

from . import schemas

router = APIRouter()


@router.get(
    "",
    operation_id="chat_history",
    summary="All messages of one conversation, in order",
)
async def history(
    conversation_id: Annotated[str, Query()],
    request: Request = None,
) -> list[schemas.ChatMessageOut]:
    """Return every message of one conversation in conversation order.

    ``conversation_id`` selects the conversation; an unknown id answers 404.
    """
    conversation = await conversation_access.get_conversation(conversation_id)
    if conversation is None:
        raise refuse(404, "conversation_not_found", "Diese Unterhaltung gibt es nicht mehr. Starte eine neue Unterhaltung.")
    external = request is not None and agent_caller(request)
    # A routine conversation holds the routine's stored prompt, its name and its scopes, and
    # routines are browser-only (#304). It stays so after the owner continued it.
    if external and getattr(conversation, "routine_id", None) is not None:
        raise agent_operation_refused()
    rows = await message_access.list_messages(conversation_id)
    # Assistant replies can quote the private inventory even when tool rows are hidden.
    # Routines are browser-only (#304, #305): their names and prompts are the owner's private text.
    if external and any(row.tool_name in {"list_rules", "propose_rule", "list_routines", "propose_routine"} for row in rows):
        raise agent_operation_refused()
    messages = visible_messages(rows)
    contexts = await context_access.get_contexts({m.context_id for m in messages if m.context_id})
    if any(getattr(context, "google_tasks_scope_json", "{}") != "{}" for context in contexts.values()):
        await require_google_tasks_owner(request)
    replaced = await context_access.replaced_feed_contexts(contexts)
    result = []
    for message in messages:
        output = to_message_out(message)
        if external and output.proposal and output.proposal.kind in {"rule", "routine"}:
            raise agent_operation_refused()
        context = contexts.get(message.context_id)
        if context:
            output.context = ContextOut.model_validate(context, from_attributes=True)
            output.context.calendar_sources_replaced = context.id in replaced
        result.append(output)
    return result
