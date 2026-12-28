"""Live Postgres contracts for claiming and recovering interrupted proposals."""

import asyncio
import json
import os
import sys
from datetime import timedelta
from unittest.mock import AsyncMock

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


@pytest.mark.parametrize(("operation", "code"), [
    ("confirm", "send_unconfirmed"), ("save_draft", "draft_save_unconfirmed"),
])
def test_recovery_distinguishes_send_from_save_and_leaves_live_and_legacy_claims_alone(
    pg_db, monkeypatch, operation, code,
):
    async def run():
        from db.accessors import chat_context
        from db.accessors import chat_message as m

        conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None,
            revision_id=None, account_id=None, app_prompt_version="test")
        card = await m.add_message(conversation_id=conversation.id, context_id=context.id, role="proposal",
            proposal_status="pending", proposal_json=json.dumps({"kind": "send"}))
        from env.db import env

        # A separate process owns the session. Give it a distinct process domain to
        # model a container whose PID namespace the history reader cannot inspect.
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", """
import asyncio
import json
import sys
from db.accessors import _claim_process, chat_message
from db.engine import dispose_engine
from env.db import env

async def run():
    env.database_url, card_id, operation = json.loads(sys.stdin.readline())
    _claim_process._process_domain = lambda: ["claiming container"]
    await chat_message.claim_proposal(card_id, operation=operation)
    print("claimed", flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    await dispose_engine()
    print("disconnected", flush=True)
    await asyncio.to_thread(sys.stdin.read)

asyncio.run(run())
""", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        try:
            process.stdin.write((json.dumps([env.async_database_url, card.id, operation]) + "\n").encode())
            await process.stdin.drain()
            assert await asyncio.wait_for(process.stdout.readline(), 15) == b"claimed\n"
            claimed = await m.get_message(card.id)
            assert claimed.proposal_status == "running"
            assert (await m.end_interrupted_proposal(claimed)).proposal_status == "running"
            process.stdin.write(b"disconnect\n")
            await process.stdin.drain()
            assert await asyncio.wait_for(process.stdout.readline(), 15) == b"disconnected\n"
            claimed = await m.end_interrupted_proposal(claimed)
            assert "session_missing_since" in json.loads(claimed.extras_json)["confirmation_process"]
            assert (await m.end_interrupted_proposal(claimed)).proposal_status == "running"
            with monkeypatch.context() as patch:
                # When the reader can inspect the live owner, even an elapsed grace cannot settle it.
                patch.setattr(m._claim_process, "_process_domain", lambda: ["claiming container"])
                patch.setattr(m, "_CLAIM_SESSION_LOSS_GRACE", timedelta(0))
                assert (await m.end_interrupted_proposal(claimed)).proposal_status == "running"
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

        legacy = await m.add_message(conversation_id=conversation.id, context_id=context.id, role="proposal",
            proposal_status="pending", proposal_json=card.proposal_json)
        async with m.get_session_maker()() as session:
            legacy = await m.claim_proposal_in_session(session, legacy.id)
            await session.commit()
        assert (await m.end_interrupted_proposal(legacy)).proposal_status == "running"
        # An older process can claim a reused card and leave the prior claim's metadata behind.
        other_claim = claimed.model_copy(update={"claimed_at": claimed.claimed_at + timedelta(seconds=1)})
        assert await m.end_interrupted_proposal(other_claim) is other_claim
        monkeypatch.setattr(m, "_CLAIM_SESSION_LOSS_GRACE", timedelta(0))
        settled, repeated = await asyncio.gather(
            m.end_interrupted_proposal(claimed), m.end_interrupted_proposal(claimed))
        assert settled.proposal_status == repeated.proposal_status == "failed"
        assert settled.claimed_at == claimed.claimed_at
        assert json.loads(settled.proposal_json)["result"]["failed"] == [{"id": "draft", "code": code}]
        assert await m.claim_proposal(card.id) is None

    asyncio.run(run())


@pytest.mark.parametrize("progress", [
    {"done": 1, "undo_action_ids": ["undo-1"], "search_progress": {"processed": 1, "total": 3}},
    {"failed": [{"id": "item-1", "code": "interrupted", "outcome": "partial"}]},
    {"failed": [{"id": "item-1", "code": "interrupted", "outcome": "unconfirmed"}]},
])
def test_recovery_keeps_checkpoint_outcomes_and_uses_the_current_row(pg_db, monkeypatch, progress):
    async def run():
        from db.accessors import chat_context
        from db.accessors import chat_message as m

        conversation, context, _ = await chat_context.resolve(conversation_id=None, title="Test", model=None,
            revision_id=None, account_id=None, app_prompt_version="test")
        card = await m.add_message(conversation_id=conversation.id, context_id=context.id, role="proposal",
            proposal_status="pending", proposal_json=json.dumps({"kind": "archive"}))
        claim = await m.claim_proposal(card.id)
        checkpoint = await m.set_proposal(card.id, proposal_status="running",
            proposal_json=json.dumps({"kind": "archive", "result": progress}))

        monkeypatch.setattr(m._claim_process, "is_gone", AsyncMock(return_value=True))
        # Another transaction has changed the stored progress since the history snapshot.
        current = await m.end_interrupted_proposal(claim)
        assert current.proposal_status == "running" and current.proposal_json == checkpoint.proposal_json
        settled = await m.end_interrupted_proposal(current)
        assert settled.proposal_status == "partial"
        assert json.loads(settled.proposal_json)["result"] == {
            **progress, "failed": [{"id": card.id, "code": "interrupted"}, *progress.get("failed", [])],
        }

    asyncio.run(run())
