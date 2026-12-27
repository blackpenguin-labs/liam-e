"""Live Postgres contract: a claim records when the card started running, and nothing else moves it on."""

import asyncio
import json
import os

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_claim_stores_its_time_and_a_running_card_is_left_alone(pg_db):
    async def run():
        from db.accessors import chat_context
        from db.accessors import chat_message as m
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None,
            revision_id=None, account_id=None, app_prompt_version='test')
        card = await m.add_message(conversation_id=conversation.id, context_id=context.id, role="proposal",
            proposal_status="pending", proposal_json=json.dumps({"kind": "archive"}))
        assert card.claimed_at is None
        claimed = await m.claim_proposal(card.id)
        assert claimed.proposal_status == "running" and claimed.claimed_at is not None
        # Nothing ends a running card behind its confirmation's back, and cancelling never touches it.
        assert await m.cancel_proposal(card.id) is None
        assert await m.claim_proposal(card.id) is None
        stored = await m.get_message(card.id)
        assert stored.proposal_status == "running" and stored.claimed_at == claimed.claimed_at
        assert [row.proposal_status for row in await m.list_messages(conversation.id)] == ["running"]
    asyncio.run(run())


def test_a_claim_that_is_rolled_back_leaves_no_time_and_the_next_claim_has_its_own(pg_db):
    """A confirmation whose claim commits with its effect, or not at all, knows its own claim by its time."""
    async def run():
        from db.accessors import chat_context
        from db.accessors import chat_message as m
        from db.engine import get_session_maker
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None,
            revision_id=None, account_id=None, app_prompt_version='test')
        card = await m.add_message(conversation_id=conversation.id, context_id=context.id, role="proposal",
            proposal_status="pending", proposal_json=json.dumps({"kind": "google_task"}))
        async with get_session_maker()() as session:
            lost = await m.claim_proposal_in_session(session, card.id)
            assert lost.proposal_status == "running" and lost.claimed_at is not None
            lost_time = lost.claimed_at
            await session.rollback()
        stored = await m.get_message(card.id)
        assert stored.proposal_status == "pending" and stored.claimed_at is None
        async with get_session_maker()() as session:
            kept = await m.claim_proposal_in_session(session, card.id)
            kept_time = kept.claimed_at
            await session.commit()
        stored = await m.get_message(card.id)
        # The card another request claimed later carries that request's time, not the lost one.
        assert stored.proposal_status == "running" and stored.claimed_at == kept_time != lost_time
    asyncio.run(run())
