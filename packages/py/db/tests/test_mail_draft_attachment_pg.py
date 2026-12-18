"""Browser uploads of an open send card: released on every cancel path, stored atomically."""

import asyncio
import os
from datetime import timedelta

import pytest
from sqlalchemy import text

from db.accessors import chat_message, mail_draft_attachment
from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.chat_message import ChatMessage
from db.models.mail_draft_attachment import MailDraftAttachment

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')


def _card(conversation_id: str = "c", status: str = "pending") -> ChatMessage:
    return ChatMessage(conversation_id=conversation_id, role="proposal", content="",
                       proposal_json="{}", proposal_status=status, extras_json="")


def test_cancel_proposal_releases_uploads_in_the_same_transaction(pg_db):
    async def run():
        async with get_session_maker()() as session:
            card = _card()
            session.add(card)
            await session.commit()
        await mail_draft_attachment.add(proposal_id=card.id, name="Notiz.txt", content_type="text/plain", content=b"hallo")
        assert await mail_draft_attachment.total_bytes_for_proposal(card.id) == 5
        cancelled = await chat_message.cancel_proposal(card.id)
        assert cancelled is not None and cancelled.proposal_status == "cancelled"
        assert await mail_draft_attachment.list_for_proposal(card.id) == []
    asyncio.run(run())


def test_cancel_open_proposals_only_releases_uploads_in_that_conversation(pg_db):
    async def run():
        card, other = _card(), _card("other")
        async with get_session_maker().begin() as session:
            session.add_all([card, other])
        for row in (card, other):
            await mail_draft_attachment.add(proposal_id=row.id, name="Note.txt", content_type="text/plain", content=b"hello")
        assert await chat_message.cancel_open_proposals("c") == 1
        assert await mail_draft_attachment.list_for_proposal(card.id) == []
        assert await mail_draft_attachment.total_bytes_for_proposal(other.id) == 5
    asyncio.run(run())


def test_sweep_keeps_old_uploads_until_the_card_finishes(pg_db):
    async def run():
        pending, running, closed = _card(), _card("sending", "running"), _card("closed", "cancelled")
        async with get_session_maker().begin() as session:
            session.add_all([pending, running, closed])
            for proposal_id in (pending.id, running.id, closed.id, "orphan"):
                session.add(MailDraftAttachment(proposal_id=proposal_id, name="Note.txt", size=5, content=b"hello",
                                                created_at=utcnow() - timedelta(days=2)))
        assert await mail_draft_attachment.sweep_expired() == 2
        for card in (pending, running):
            assert await mail_draft_attachment.total_bytes_for_proposal(card.id) == 5
        assert await chat_message.cancel_proposal(pending.id) is not None
        assert await mail_draft_attachment.list_for_proposal(pending.id) == []
        assert await chat_message.cancel_proposal(running.id) is None
        assert await mail_draft_attachment.total_bytes_for_proposal(running.id) == 5
    asyncio.run(run())


async def _send_card():
    from api.mail import proposals

    draft = proposals.SendDraft(account_id="a", mode="new", to=["user@example.org"], cc=[],
                                subject="Example", body="Text", quote="", reply_to_message_id=None)
    return await proposals.create_proposal("c", proposals.Proposal(kind="send", reason="", items=[], draft=draft))


def test_refused_batch_rolls_back_the_first_file_and_card(pg_db, monkeypatch):
    from api.mail import attachments, proposals

    monkeypatch.setattr(attachments, "limits", lambda: (5, 2, 5))

    async def run():
        card = await _send_card()
        with pytest.raises(proposals.UploadRefused) as refused:
            await proposals.add_uploads(card.id, [("a.txt", "text/plain", b"12345"), ("b.txt", "text/plain", b"6")])
        assert refused.value.code == "attachment_too_large"
        assert await mail_draft_attachment.list_for_proposal(card.id) == []
        assert (await chat_message.get_message(card.id)).proposal_json == card.proposal_json
    asyncio.run(run())


def test_failed_card_update_rolls_back_the_flushed_upload(pg_db, monkeypatch):
    from api.mail import proposals

    update = chat_message.set_proposal_in_session

    async def lose_claim(session, message_id, **changes):
        assert await mail_draft_attachment.total_bytes_for_proposal_in_session(session, message_id) == 3
        # Force the conditional UPDATE to miss after the insert, leaving rollback to the real transaction.
        changes["expected_statuses"] = ("running",)
        return await update(session, message_id, **changes)

    monkeypatch.setattr(chat_message, "set_proposal_in_session", lose_claim)

    async def run():
        card = await _send_card()
        with pytest.raises(proposals.ProposalStateError):
            await proposals.add_uploads(card.id, [("a.txt", "text/plain", b"123")])
        assert await mail_draft_attachment.list_for_proposal(card.id) == []
        assert (await chat_message.get_message(card.id)).proposal_json == card.proposal_json
    asyncio.run(run())


def test_concurrent_uploads_serialize_before_checking_the_total(pg_db, monkeypatch):
    from api.mail import attachments, proposals

    monkeypatch.setattr(attachments, "limits", lambda: (5, 2, 5))

    async def run():
        card = await _send_card()
        inserted = asyncio.Event()
        second_pid = asyncio.get_running_loop().create_future()
        lock = chat_message.pending_send_card_in_session
        add = mail_draft_attachment.add_in_session

        async def observe_lock(session, proposal_id):
            if inserted.is_set():
                second_pid.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            return await lock(session, proposal_id)

        async def pause_first_insert(session, **fields):
            assert fields["name"] == "a.txt", "second upload bypassed the card lock"
            row = await add(session, **fields)
            inserted.set()
            # Hold the first transaction open until Postgres reports the other
            # uploader waiting for this transaction, before either card UPDATE.
            pid = await second_pid
            blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
            while not await session.scalar(blocked, {"pid": pid}):
                await asyncio.sleep(0.01)
            return row

        async def competing_upload():
            with pytest.raises(proposals.UploadRefused) as refused:
                await proposals.add_uploads(card.id, [("b.txt", "text/plain", b"456")])
            assert refused.value.code == "attachment_too_large"

        monkeypatch.setattr(chat_message, "pending_send_card_in_session", observe_lock)
        monkeypatch.setattr(mail_draft_attachment, "add_in_session", pause_first_insert)
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            first = group.create_task(proposals.add_uploads(card.id, [("a.txt", "text/plain", b"123")]))
            await inserted.wait()
            group.create_task(competing_upload())
        stored = await chat_message.get_message(card.id)
        assert stored.proposal_json == first.result().proposal_json
        uploads = await mail_draft_attachment.list_for_proposal(card.id)
        assert [row.content for row in uploads] == [b"123"]
        assert [item.upload_id for item in proposals.proposal_view(stored).draft.attachments] == [uploads[0].id]
    asyncio.run(run())


def test_pending_card_lock_and_in_session_upload_helpers(pg_db):
    async def run():
        async with get_session_maker()() as session:
            card = _card()
            session.add(card)
            await session.commit()
        async with get_session_maker()() as session:
            async with session.begin():
                locked = await chat_message.pending_send_card_in_session(session, card.id)
                assert locked is not None and locked.id == card.id
                await mail_draft_attachment.add_in_session(
                    session, proposal_id=card.id, name="a.txt", content_type="text/plain", content=b"12345")
                assert await mail_draft_attachment.total_bytes_for_proposal_in_session(session, card.id) == 5
                updated = await chat_message.set_proposal_in_session(
                    session, card.id, proposal_json='{"kind":"send"}', proposal_status="pending", expected_statuses=("pending",))
                assert updated is not None
        assert await mail_draft_attachment.total_bytes_for_proposal(card.id) == 5
        async with get_session_maker()() as session:
            async with session.begin():
                await chat_message.set_proposal_in_session(session, card.id, proposal_json='{}', proposal_status="cancelled")
        async with get_session_maker()() as session:
            async with session.begin():
                assert await chat_message.pending_send_card_in_session(session, card.id) is None
                assert await chat_message.set_proposal_in_session(
                    session, card.id, proposal_json='{}', proposal_status="pending", expected_statuses=("pending",)) is None
    asyncio.run(run())
