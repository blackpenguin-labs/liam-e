"""Live Postgres contracts for removing indexed messages."""

import asyncio
import os

import pytest
from sqlalchemy import select

from db.accessors import mail_account, mail_message
from db.engine import get_session_maker
from db.models.mail_insight import MailInsight
from db.models.mail_message import MailMessage

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_inbox_rebuild_removes_only_discarded_messages_and_their_insights(pg_db):
    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        other = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="b@example.org")
        discarded = MailMessage(account_id=account.id, folder="INBOX", provider_uid="1")
        retained = [
            MailMessage(account_id=account.id, folder="INBOX", provider_uid="2"),
            MailMessage(account_id=account.id, folder="ARCHIVE", provider_uid="1"),
            MailMessage(account_id=other.id, folder="INBOX", provider_uid="1"),
        ]
        retained_ids = {message.id for message in retained}
        orphan_id = "older-orphan"
        async with get_session_maker().begin() as session:
            session.add_all([discarded, *retained])
            session.add_all([
                MailInsight(message_id=message_id, model="synthetic")
                for message_id in retained_ids | {discarded.id, orphan_id}
            ])

        async def verify(session, expected_ids):
            assert set(await session.scalars(select(MailMessage.id))) == expected_ids
            assert set(await session.scalars(select(MailInsight.message_id))) == expected_ids | {orphan_id}

        async with get_session_maker()() as session:
            assert await mail_message.delete_folder(account.id, "INBOX", session=session, exclude_uids={"2"}) == 1
            await verify(session, retained_ids)
            await session.rollback()

        async with get_session_maker()() as session:
            await verify(session, retained_ids | {discarded.id})

        assert await mail_message.delete_folder(account.id, "INBOX", exclude_uids={"2"}) == 1
        assert await mail_message.delete_folder(account.id, "INBOX", exclude_uids={"2"}) == 0
        async with get_session_maker()() as session:
            await verify(session, retained_ids)

    asyncio.run(run())
