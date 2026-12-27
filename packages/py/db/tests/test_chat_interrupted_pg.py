"""Live Postgres contract: a proposal card whose confirming process is gone is ended."""

import asyncio
import json
import os

import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_card_of_a_gone_process_is_ended_and_a_live_one_is_not(pg_db):
    async def run():
        from sqlalchemy import text, update
        from db.engine import get_session_maker, open_lock_connection
        from db.accessors import chat_context
        from db.accessors import chat_message as m
        from db.models.chat_message import ChatMessage
        conversation, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None,
            revision_id=None, account_id=None, app_prompt_version='test')

        async def claimed(kind, claim_kind=None, **extra):
            row = await m.add_message(conversation_id=conversation.id, context_id=context.id, role="proposal",
                proposal_status="pending", proposal_json=json.dumps({"kind": kind, **extra}))
            assert (await m.claim_proposal(row.id, claim_kind=claim_kind)).claim_owner == m.PROCESS_ID
            # Only one card may be pending at a time, so each is claimed before the next is stored.
            return row.id

        async def owned_by(card, owner):
            async with get_session_maker().begin() as session:
                await session.execute(update(ChatMessage).where(ChatMessage.id == card).values(claim_owner=owner))

        archive = await claimed("archive")
        send = await claimed("send")
        draft = await claimed("send", claim_kind="draft_save")
        calendar = await claimed("calendar")
        search = await claimed("archive", search={"query": "x"})
        live = await claimed("archive")
        elsewhere = await claimed("archive")
        legacy = await claimed("send")

        # The confirming process holds its lock: nothing is touched, however long the work runs.
        assert await m.end_interrupted_proposals() == 0

        # Another API process, alive: it holds the lock of its own id on a connection of its own.
        other = await open_lock_connection()
        await other.execute(text("SELECT pg_advisory_lock(hashtextextended(:o, 0))"), {"o": "other-process"})
        await owned_by(elsewhere, "other-process")

        # These cards belong to processes that are gone: nobody holds their lock.
        for card in (archive, send, draft, calendar, search):
            await owned_by(card, "gone-process")
        await owned_by(legacy, None)  # claimed before the process was recorded
        assert await m.end_interrupted_proposals() == 4
        for card, code in ((archive, "interrupted"), (send, "send_unconfirmed"), (draft, "draft_save_unconfirmed"),
                           (legacy, "send_or_draft_unconfirmed")):
            row = await m.get_message(card)
            assert row.proposal_status == "failed"
            assert [item["code"] for item in json.loads(row.proposal_json)["result"]["failed"]] == [code]
        for card in (calendar, search, live, elsewhere):
            assert (await m.get_message(card)).proposal_status == "running"
        assert await m.end_interrupted_proposals() == 0

        # The other process dies: its connection closes and the lock goes with it.
        await other.close()
        assert await m.end_interrupted_proposals() == 1
        assert (await m.get_message(elsewhere)).proposal_status == "failed"
        assert (await m.get_message(live)).proposal_status == "running"
        await m.release_process_lock()
    asyncio.run(run())
