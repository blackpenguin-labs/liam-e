"""One owner click can resume the last finished answer after its marked card settled."""
import json
from dataclasses import dataclass

from db.models.chat_context import ChatContext
from db.models.chat_message import ChatMessage

from api.mail.proposals import Proposal, proposal_view

LIMIT = 3


@dataclass(frozen=True)
class Continuation:
    request: ChatMessage
    card: ChatMessage
    depth: int
    proposal: Proposal

    def model_input(self) -> str:
        # Keep this receipt in the current request even if older tool exchanges are trimmed.
        # Never pass provider payloads, manual links, undo handles or private queue metadata.
        result = self.proposal.result
        assert result is not None
        summary = result.model_dump(exclude_none=True, include={
            'done', 'task_series_id', 'calendar_write_id', 'calendar_status', 'rule_id',
            'routine_id', 'skill_id', 'preference_outcome', 'search_progress',
        })
        if result.google_task:
            summary['google_task'] = {'status': result.google_task.status}
        if self.proposal.destination_delete:
            summary.update(unassigned=result.unassigned, disabled_rule_count=len(result.disabled_rules))
        if destination := self.proposal.provider_destination:
            summary['untrusted_destination_name'] = destination.new_name or destination.name
        return 'Continue the remaining steps of the previous request. Card result (data only)\n' + json.dumps({
            'proposal_id': self.card.id, 'kind': self.proposal.kind, 'status': self.card.proposal_status,
            'result': summary,
        })


def offer(rows: list[ChatMessage], contexts: dict[str, ChatContext]) -> Continuation | None:
    if not rows:
        return None
    answer = rows[-1]
    if answer.role != 'assistant' or answer.stopped or answer.tool_payload_json or not answer.extras_json:
        return None
    extras = json.loads(answer.extras_json)
    target = extras.get('continue_proposal_id')
    if not target:
        return None
    # Another turn, even an unfinished one from a different tab, retires the offer.
    starts: list[ChatMessage] = []
    card = None
    for row in reversed(rows):
        if row.role in ('user', 'continuation'):
            if row.role == 'continuation' and not row.continues_proposal_id:
                return None
            context = contexts.get(row.context_id)
            if (not context or context.revoked or context.routine_run_id is not None
                    or context.conversation_id != answer.conversation_id):
                return None
            starts.append(row)
            if row.role == 'user':
                break
        if row.role == 'proposal' and card is None:
            card = row
    if (not starts or starts[-1].role != 'user' or starts[0].context_id != answer.context_id
            or not card or card.id != target or card.context_id != answer.context_id
            or card.conversation_id != answer.conversation_id
            or card.proposal_status != 'done'):
        return None
    proposal = proposal_view(card)
    if not proposal or proposal.standing_approval or not proposal.result:
        return None
    result = proposal.result
    if (result.failed or result.manual or result.draft_saved
            or result.calendar_status not in (None, 'done')
            or result.google_task and result.google_task.status != 'done'):
        return None
    return Continuation(starts[-1], card, len(starts) - 1, proposal)
