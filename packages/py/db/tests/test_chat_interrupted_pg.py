"""Live Postgres contract: a proposal card left running is ended."""

import asyncio
import json
import os
from datetime import timedelta

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_card_left_running_is_ended_after_the_limit(pg_db):
    async def run():
        from db.accessors import chat_context
        from db.accessors import chat_message as m
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None,
            revision_id=None, account_id=None, app_prompt_version='test')

        async def claimed(kind, **extra):
            row = await m.add_message(conversation_id=conversation.id, context_id=context.id, role="proposal",
                proposal_status="pending", proposal_json=json.dumps({"kind": kind, **extra}))
            assert (await m.claim_proposal(row.id)).claimed_at is not None
            # Only one card may be pending at a time, so each is claimed before the next is stored.
            return row.id

        archive = await claimed("archive")
        send = await claimed("send")
        calendar = await claimed("calendar")
        search = await claimed("archive", result={"search_progress": {"total": 3}})
        # A live request still executing the cards is not touched.
        assert await m.end_interrupted_proposals() == 0
        assert (await m.get_message(archive)).proposal_status == "running"

        later = m.utcnow() + m.RUNNING_LIMIT + timedelta(minutes=1)
        assert await m.end_interrupted_proposals(now=later) == 2
        for card, code in ((archive, "interrupted"), (send, "send_unconfirmed")):
            row = await m.get_message(card)
            assert row.proposal_status == "failed"
            assert [item["code"] for item in json.loads(row.proposal_json)["result"]["failed"]] == [code]
        assert (await m.get_message(calendar)).proposal_status == "running"
        assert (await m.get_message(search)).proposal_status == "running"
        assert await m.end_interrupted_proposals(now=later) == 0
    asyncio.run(run())
