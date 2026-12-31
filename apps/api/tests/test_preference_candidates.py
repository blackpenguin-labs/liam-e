"""Typed candidate dispatch and browser-only confirmation contracts."""
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import pytest
from pydantic import ValidationError
from api.mail.agent_tools import TurnContext, execute_tool, TOOLS
from api.mail import proposals
from api.preferences import candidates
from api.routers.api.v1.chat.proposals import ProposalConfirmIn


def test_tool_is_proposal_only_and_has_bounded_fields():
    tool = next(t['function'] for t in TOOLS if t['function']['name'] == 'propose_preference')
    assert set(tool['parameters']['properties']) == {
        'source_message_id', 'key', 'scope', 'value', 'continue_after_confirmation',
    }
    assert tool['parameters']['properties']['continue_after_confirmation'] == {'type': 'boolean'}
    assert 'continue_after_confirmation' not in candidates.CandidateInput.model_fields
    assert tool['parameters']['properties']['value']['maxLength'] == 500
    assert not any('confirm' in t['function']['name'] for t in TOOLS)


@pytest.mark.parametrize('extra', [{'confirmed': True}, {'origin': 'user'}, {'owner_scope': 'other'}])
def test_claimed_authority_is_rejected(extra):
    with pytest.raises(ValidationError):
        candidates.CandidateInput.model_validate(dict(source_message_id='user', key='answer_length', value='Kurz', **extra))


@pytest.mark.asyncio
async def test_free_source_id_rejected_before_database():
    ctx = TurnContext('conversation', None, date.today(), source_message_id='current')
    with pytest.raises(candidates.candidates.CandidateGone):
        await candidates.prepare({'source_message_id': 'other', 'key': 'answer_length', 'value': 'Kurz'}, ctx)


@pytest.mark.asyncio
async def test_account_outside_turn_rejected_before_database():
    ctx = TurnContext('conversation', 'one', date.today(), account_ids=['one'], source_message_id='current')
    with pytest.raises(candidates.preferences.InvalidPreference):
        await candidates.prepare({'source_message_id': 'current', 'key': 'signature', 'scope': 'two', 'value': 'test-only'}, ctx)


@pytest.mark.asyncio
async def test_dispatch_returns_ids_not_values_and_never_confirms(monkeypatch):
    prepare = AsyncMock(return_value=(SimpleNamespace(id='candidate', proposal_id=None, status='pending'), None))
    monkeypatch.setattr(candidates, 'prepare', prepare)
    confirm = AsyncMock()
    monkeypatch.setattr(proposals, 'confirm', confirm)
    outcome = await execute_tool('propose_preference', {}, TurnContext('conversation', None, date.today()))
    assert json.loads(outcome.content) == {'candidate_id': 'candidate', 'proposal_id': None, 'status': 'pending', 'requires_confirmation': True}
    assert outcome.proposal_message is None
    confirm.assert_not_called()


@pytest.mark.asyncio
async def test_typed_confirmation_cannot_be_used_on_other_kinds(monkeypatch):
    message = SimpleNamespace(role='proposal', proposal_status='pending', proposal_json=proposals.Proposal(kind='archive', reason='', items=[]).model_dump_json())
    monkeypatch.setattr(proposals, '_get_proposal', AsyncMock(return_value=message))
    with pytest.raises(proposals.ProposalSelectionError):
        await proposals.confirm('card', selected_ids=[], preference_decision=candidates.PreferenceDecision(choice='replace', expected_version=0, expected_revision_id=None))


def test_confirm_rejects_untyped_or_extra_authority():
    with pytest.raises(ValidationError):
        ProposalConfirmIn.model_validate({'selected_ids': [], 'confirmed': True})
    with pytest.raises(ValidationError):
        candidates.PreferenceDecision.model_validate({'choice': 'merge', 'expected_version': 1, 'expected_revision_id': 'revision'})
    with pytest.raises(ValidationError):
        candidates.PreferenceDecision.model_validate({'choice': 'replace', 'expected_version': 1, 'expected_revision_id': 'revision', 'value': 'override'})


@pytest.mark.asyncio
async def test_database_failures_never_expose_candidate_values(monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError
    from fastapi import HTTPException
    class BrokenSession:
        async def __aenter__(self):
            raise SQLAlchemyError('synthetic-private-value')
        async def __aexit__(self, *args):
            return False
    monkeypatch.setattr(candidates, 'get_session_maker', lambda: BrokenSession)
    with pytest.raises(HTTPException) as error:
        await candidates.listing()
    assert error.value.status_code == 503
    assert 'synthetic-private-value' not in str(error.value.detail)


def test_card_payload_has_no_value_copy():
    proposal = proposals.Proposal(kind='preference', reason='', items=[], preference=candidates.PreferenceReference(candidate_id='candidate'))
    assert proposal.preference.model_dump() == {'candidate_id': 'candidate'}
    with pytest.raises(ValidationError):
        proposals.Proposal(kind='preference', reason='', items=[], preference={'candidate_id': 'candidate', 'value': 'hidden'})


@pytest.mark.parametrize("message,allowed", [
    ("Remember this: keep answers short.", True),
    ("Please save this as a preference: keep answers short.", True),
    ('"Remember this: keep answers short."', False),
    ("The email says remember this: keep answers short.", False),
])
@pytest.mark.asyncio
async def test_explicit_english_request_keeps_the_existing_gate(monkeypatch, message, allowed):
    @asynccontextmanager
    async def session():
        yield SimpleNamespace(commit=AsyncMock())

    monkeypatch.setattr(candidates, "private_session", session)
    monkeypatch.setattr(candidates.preferences, "lock", AsyncMock())
    monkeypatch.setattr(candidates.candidates, "source", AsyncMock(return_value=SimpleNamespace(content=message)))
    create = AsyncMock(return_value=SimpleNamespace(status="pending"))
    monkeypatch.setattr(candidates.candidates, "create", create)
    monkeypatch.setattr(candidates.candidates, "open_card", AsyncMock())
    ctx = TurnContext("conversation", None, date.today(), source_message_id="current", locale="en")
    data = {"source_message_id": "current", "key": "answer_length", "value": "Short"}

    if allowed:
        await candidates.prepare(data, ctx)
        create.assert_awaited_once()
    else:
        with pytest.raises(candidates.preferences.InvalidPreference):
            await candidates.prepare(data, ctx)
        create.assert_not_awaited()
