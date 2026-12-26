"""Live Postgres contract: a proposal card left running by an earlier process is ended."""

import asyncio
import json
import os
from datetime import timedelta

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_card_left_running_by_an_earlier_process_is_ended(pg_db):
    async def run():
        from db.accessors import chat_context
        from db.accessors import chat_message as m
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None,
            revision_id=None, account_id=None, app_prompt_version='test')

        async def claimed(kind, claim_kind=None, **extra):
            row = await m.add_message(conversation_id=conversation.id, context_id=context.id, role="proposal",
                proposal_status="pending", proposal_json=json.dumps({"kind": kind, **extra}))
            assert (await m.claim_proposal(row.id, claim_kind=claim_kind)).claimed_at is not None
            # Only one card may be pending at a time, so each is claimed before the next is stored.
            return row.id

        archive = await claimed("archive")
        send = await claimed("send")
        draft = await claimed("send", claim_kind="draft_save")
        calendar = await claimed("calendar")
        search = await claimed("archive", search={"query": "x"})
        boot = m.utcnow() + timedelta(seconds=1)

        # A confirmation of this process, however long it has run, is claimed after the boot time.
        assert await m.end_interrupted_proposals(claimed_before=boot - timedelta(hours=1)) == 0
        assert (await m.get_message(archive)).proposal_status == "running"

        assert await m.end_interrupted_proposals(claimed_before=boot) == 3
        for card, code in ((archive, "interrupted"), (send, "send_unconfirmed"), (draft, "draft_save_unconfirmed")):
            row = await m.get_message(card)
            assert row.proposal_status == "failed"
            assert [item["code"] for item in json.loads(row.proposal_json)["result"]["failed"]] == [code]
        assert (await m.get_message(calendar)).proposal_status == "running"
        assert (await m.get_message(search)).proposal_status == "running"
        assert await m.end_interrupted_proposals(claimed_before=boot) == 0
    asyncio.run(run())
