"""PostgreSQL contracts for classification storage and invalidation."""

import asyncio
import json
import os
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from api.mail import insights
from db.accessors import dev_seed, mail_account, mail_insight, mail_message
from db.engine import get_session_maker
from db.models.mail_classification import MailClassification
from db.models.mail_message import MailMessage

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


async def _classification(message_id):
    async with get_session_maker()() as session:
        return await session.get(MailClassification, message_id)


def test_summary_and_classification_are_stored_together(pg_db, monkeypatch):
    async def run():
        response = dict(points=["Summary"], deadline=None, needs_reply=False, followups=[])
        provider = SimpleNamespace(prepare=AsyncMock(), complete=AsyncMock(side_effect=[
            json.dumps(dict(response, category="invoice", tags=["receipt", "unknown", "receipt", "tax"])),
            json.dumps(dict(response, category="unknown", tags=["receipt"])),
            json.dumps(response),
        ]))
        monkeypatch.setattr(insights, "chat_provider", lambda *_: provider)
        monkeypatch.setattr(insights, "insight_model", lambda: "synthetic-model")
        for uid, body in enumerate(("Payment received.", "The letter arrived.", "See below.", " \n")):
            message = await mail_message.upsert_message(
                account_id="account", folder="INBOX", provider_uid=str(uid), body_text=body)
            row = await insights.compute_insight(message, today=date(2026, 2, 1))
            stored = await mail_insight.get(message.id)
            assert stored.id == row.id
            assert json.loads(stored.points_json) == (["Summary"] if body.strip() else [])
            classification = await _classification(message.id)
            if uid == 0:
                assert (classification.category, classification.tags, classification.model) == (
                    "invoice", ["receipt", "tax"], "synthetic-model")
                async with get_session_maker()() as session:
                    assert await session.scalar(select(MailClassification.message_id).where(
                        MailClassification.category == "invoice",
                        MailClassification.tags.contains(["tax"]),
                    )) == message.id
            else:
                assert classification is None
        assert provider.complete.await_count == 3

    asyncio.run(run())


@pytest.mark.parametrize("operation", [
    "refresh", "reread", "invalidate", "trash", "provider_missing", "index_reset", "clear_insights", "seed_replace",
])
def test_mail_classification_cleanup(pg_db, operation):
    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="mail@example.org")
        params = dict(account_id=account.id, folder="TRASH" if operation == "trash" else "INBOX", provider_uid="1")
        message = await mail_message.upsert_message(**params, body_text="Original")
        summary = dict(points=["Original"], deadline=None, needs_reply=False, followups=[],
                       model="synthetic", summarized="Original", category="work", tags=[])
        await mail_insight.store_if_missing(message.id, **summary)
        first = await _classification(message.id)
        await mail_insight.store_if_missing(message.id, **dict(summary, category="other", locale="en"))
        current = await _classification(message.id)
        assert (current.category, current.created_at) == ("work", first.created_at)

        if operation == "refresh":
            await mail_message.upsert_message(**params, body_text="Original", subject="Updated metadata")
            assert (await _classification(message.id)).created_at == first.created_at
            await mail_message.upsert_message(**params, body_text="Replaced")
        elif operation == "reread":
            await mail_message.set_body(message.id, body_version=1, body_text="Replaced")
        elif operation == "invalidate":
            await mail_message.set_body(message.id, body_version=1, drop_insight=True)
        elif operation == "trash":
            assert await mail_message.delete_message(message)
        elif operation == "provider_missing":
            async with get_session_maker().begin() as session:
                (await session.get(MailMessage, message.id)).backfilled = True
            async with get_session_maker().begin() as session:
                assert await mail_message.drop_gone(session, message.account_id, ["INBOX"], ["1"]) == 1
        elif operation == "index_reset":
            await mail_message.delete_for_account(message.account_id)
        elif operation == "clear_insights":
            await mail_insight.delete_for_account(message.account_id)
        else:
            await dev_seed.replace_mail_data([], [], [message], [], [])
        assert await _classification(message.id) is None

        if operation in ("refresh", "reread", "trash", "provider_missing", "index_reset"):
            assert await mail_insight.store_if_missing(message.id, **summary) is None
            assert await _classification(message.id) is None

    asyncio.run(run())
