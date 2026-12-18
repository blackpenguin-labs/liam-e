"""Browser uploads of an open send card: released on every cancel path, stored atomically."""

import asyncio
import os

import pytest

from db.accessors import chat_message, mail_draft_attachment
from db.engine import get_session_maker
from db.models.chat_message import ChatMessage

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


def test_cancel_open_proposals_releases_every_cards_uploads(pg_db):
    async def run():
        async with get_session_maker()() as session:
            session.add_all([_card(), _card()])
            await session.commit()
        cards = (await chat_message.list_messages("c"))
        for card in cards:
            await mail_draft_attachment.add(proposal_id=card.id, name="Notiz.txt", content_type="text/plain", content=b"hallo")
        assert await chat_message.cancel_open_proposals("c") == 2
        for card in cards:
            assert await mail_draft_attachment.list_for_proposal(card.id) == []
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
