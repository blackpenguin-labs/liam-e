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
