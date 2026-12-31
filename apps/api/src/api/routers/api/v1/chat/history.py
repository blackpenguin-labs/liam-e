"""The message history of one conversation."""

import json
from typing import Annotated

from db.accessors import calendar_proposal_queue, routine_run
from db.accessors import chat_conversation as conversation_access
from db.accessors import chat_message as message_access
from db.accessors import chat_context as context_access
from fastapi import APIRouter, Query, Request

from api.errors import refuse
from api.mail.agent import visible_messages
from api.mail import continuations
from api.mail.chat_schemas import ContextOut, to_message_out
from api.mcp.exposure import agent_caller, agent_operation_refused
from api.mail.proposals import MAIL_ACTION_FOLDERS, TRASH_DELETE_KINDS
from api.routers.api.v1.google_tasks import require_google_tasks_owner

from . import schemas

router = APIRouter()

# Proposal fields an agent caller may read in a card. Every other field is covered by a browser-only
# read (skill drafts, provider folders, labels and destinations, filing, preferences, rules, routines,
# Google Tasks, bulk unsubscribe progress) and is reset for an agent caller. A new ``Proposal`` field must be listed in one of the
# two sets; ``test_chat_history_agent_view`` fails until it is.
AGENT_READABLE_PROPOSAL_FIELDS = frozenset({
    "kind", "reason", "items", "draft", "task", "calendar", "excluded_accounts", "irreversible",
    "standing_approval", "result",
})
BROWSER_ONLY_PROPOSAL_FIELDS = frozenset({
    "search", "unsubscribe_page", "google_task", "preference", "filing", "rule", "routine", "skill", "provider_changes",
    "provider_folders", "provider_destination", "destination_rename", "destination_delete",
})
# Kinds whose whole card is browser-only data: the conversation is refused, as for rules and routines.
BROWSER_ONLY_PROPOSAL_KINDS = frozenset({
    "rule", "routine", "skill", "preference", "filing", "google_task", "provider_destination",
    "provider_destination_rename", "provider_destination_delete", "destination_rename", "destination_delete",
})
# Kinds whose free-text reason can name provider folders and labels.
_FREE_TEXT_ACTION_KINDS = frozenset(MAIL_ACTION_FOLDERS) | TRASH_DELETE_KINDS
# Result and item fields that name browser-only objects or provider folders.
_BROWSER_ONLY_RESULT_FIELDS = ("google_task", "rule_id", "routine_id", "skill_id")


def _agent_proposal(proposal):
    """The card as an agent caller may read it: browser-only fields reset to their defaults."""
    if proposal.kind in BROWSER_ONLY_PROPOSAL_KINDS:
        raise agent_operation_refused()
    fields = type(proposal).model_fields
    update = {name: fields[name].get_default(call_default_factory=True) for name in BROWSER_ONLY_PROPOSAL_FIELDS}
    update["items"] = [item.model_copy(update={"source_folder": None}) for item in proposal.items]
    if proposal.kind in _FREE_TEXT_ACTION_KINDS:
        # The model's free-text reason of a mail action can name provider folders and labels.
        update["reason"] = ""
    if proposal.result is not None:
        result_fields = type(proposal.result).model_fields
        result = proposal.result.model_copy(
            update={name: result_fields[name].get_default(call_default_factory=True) for name in _BROWSER_ONLY_RESULT_FIELDS})
        # The in-flight ID can identify a search match outside the published preview.
        if result.search_progress:
            result.search_progress = result.search_progress.model_copy(update={"current_id": None})
        if result.item_progress:
            result.item_progress = result.item_progress.model_copy(update={"current_id": None})
        update["result"] = result
    return proposal.model_copy(update=update)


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
    routine_conversation = getattr(conversation, "routine_id", None) is not None
    if external and routine_conversation:
        raise agent_operation_refused()
    rows = await message_access.list_messages(conversation_id)
    # Assistant replies can quote the private inventory even when tool rows are hidden.
    # Routines are browser-only (#304, #305): their names and prompts are the owner's private text.
    if external and any(row.tool_name in {"list_rules", "propose_rule", "list_routines", "propose_routine"} for row in rows):
        raise agent_operation_refused()
    if external:
        # Hiding an unpublished card must not expose the surrounding answer
        # when the kind itself makes the conversation browser-only.
        for row in rows:
            if row.proposal_status in message_access.UNPUBLISHED:
                try:
                    kind = json.loads(row.proposal_json)["kind"]
                except (ValueError, KeyError, TypeError):
                    raise agent_operation_refused() from None
                if not isinstance(kind, str) or kind in BROWSER_ONLY_PROPOSAL_KINDS:
                    raise agent_operation_refused()

    async def authorized_messages(rows):
        messages = visible_messages(rows)
        contexts = await context_access.get_contexts({m.context_id for m in messages if m.context_id})
        if any(getattr(context, "google_tasks_scope_json", "{}") != "{}" for context in contexts.values()):
            await require_google_tasks_owner(request)
        return messages, contexts

    messages, contexts = await authorized_messages(rows)
    if not external:
        advanced = False
        for index, row in enumerate(messages):
            if row.role == "proposal" and row.proposal_status == "running":
                messages[index] = await message_access.end_interrupted_proposal(row)
                if messages[index].proposal_status in ("failed", "partial", "done") and message_access.queue_progress(row)[1]:
                    advanced = True
            elif row.role == "proposal" and calendar_proposal_queue.waiting(row):
                # The request that settled this card may have ended before publication.
                await calendar_proposal_queue.publish_after_commit(row)
                advanced = True
        if advanced:
            # Recovery may have published another card from a calendar clarification.
            rows = await message_access.list_messages(conversation_id)
            messages, contexts = await authorized_messages(rows)
    replaced = await context_access.replaced_feed_contexts(contexts)
    offer = None
    if not external and not routine_conversation:
        offer = continuations.offer(rows, contexts)
    result = []
    for message in messages:
        output = to_message_out(message)
        if external:
            output.extras.turn_error = None
        if external and output.proposal:
            output.proposal = _agent_proposal(output.proposal)
            # The stored message text of a mail action card is its reason; it follows the stripped card.
            if output.proposal.kind in _FREE_TEXT_ACTION_KINDS:
                output.content = output.proposal.reason
        context = contexts.get(message.context_id)
        if context:
            # Older workers stored the failure only on the run. Match its original request
            # even if the owner has since continued the conversation.
            run_id = getattr(context, "routine_run_id", None)
            if routine_conversation and run_id and message.role == "user" and output.extras.turn_error is None:
                run = await routine_run.get(run_id)
                if run and run.conversation_id == conversation_id and run.status == "failed":
                    output.extras.turn_error = run.error_code
            output.context = ContextOut.model_validate(context, from_attributes=True)
            output.context.calendar_sources_replaced = context.id in replaced
            if offer and message.id == offer.card.id and context.id not in replaced:
                output.continuation = "limit" if offer.depth >= continuations.LIMIT else "available"
        result.append(output)
    return result
