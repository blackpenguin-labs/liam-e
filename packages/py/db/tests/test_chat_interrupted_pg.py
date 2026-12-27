"""Live Postgres contract: a proposal card whose confirming process is gone is ended."""

import asyncio
import json
import os
from datetime import timedelta

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_card_without_a_sign_of_life_is_ended_and_a_live_one_is_not(pg_db):
    async def run():
        from sqlalchemy import select, update
        from db.engine import get_session_maker
        from db.accessors import chat_context
        from db.accessors import chat_message as m
        from db.models.chat_message import ChatMessage
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None,
            revision_id=None, account_id=None, app_prompt_version='test')

        async def claimed(kind, claim_kind=None, **extra):
            row = await m.add_message(conversation_id=conversation.id, context_id=context.id, role="proposal",
                proposal_status="pending", proposal_json=json.dumps({"kind": kind, **extra}))
            assert (await m.claim_proposal(row.id, claim_kind=claim_kind)).claim_alive_at is not None
            # Only one card may be pending at a time, so each is claimed before the next is stored.
            return row.id

        async def age(card, **delta):
            async with get_session_maker().begin() as session:
                await session.execute(update(ChatMessage).where(ChatMessage.id == card)
                                      .values(claim_alive_at=m.utcnow() - timedelta(**delta)))

        stale = timedelta(seconds=m.STALE_AFTER_SECONDS)
        archive = await claimed("archive")
        send = await claimed("send")
        draft = await claimed("send", claim_kind="draft_save")
        calendar = await claimed("calendar")
        search = await claimed("archive", search={"query": "x"})
        live = await claimed("archive")

        # Every card has just shown a sign of life, however long its confirmation will run.
        assert await m.end_interrupted_proposals(alive_before=m.utcnow() - stale) == 0

        # The processes of these cards are gone: their last sign is older than the stale window.
        for card in (archive, send, draft, calendar, search):
            await age(card, hours=1)
        assert await m.end_interrupted_proposals(alive_before=m.utcnow() - stale) == 3
        for card, code in ((archive, "interrupted"), (send, "send_unconfirmed"), (draft, "draft_save_unconfirmed")):
            row = await m.get_message(card)
            assert row.proposal_status == "failed"
            assert [item["code"] for item in json.loads(row.proposal_json)["result"]["failed"]] == [code]
        assert (await m.get_message(calendar)).proposal_status == "running"
        assert (await m.get_message(search)).proposal_status == "running"
        assert (await m.get_message(live)).proposal_status == "running"
        assert await m.end_interrupted_proposals(alive_before=m.utcnow() - stale) == 0

        # A confirmation held open in one session is not touched by a recovery in another,
        # even when its sign of life looks stale.
        await age(live, hours=1)
        async with get_session_maker().begin() as holder:
            await holder.execute(select(ChatMessage).where(ChatMessage.id == live).with_for_update())
            assert await m.end_interrupted_proposals(alive_before=m.utcnow() - stale) == 0
        assert (await m.get_message(live)).proposal_status == "running"
        assert await m.end_interrupted_proposals(alive_before=m.utcnow() - stale) == 1
    asyncio.run(run())
