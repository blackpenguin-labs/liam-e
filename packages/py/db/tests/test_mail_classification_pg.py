"""PostgreSQL contracts for classification storage and invalidation."""

import asyncio
import json
import os
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from api.mail import classification, insights
from api.mail.seed_ids import SEED_ACCOUNT_IDS
from db.accessors import dev_seed, mail_account, mail_classification, mail_insight, mail_job, mail_message
from db.engine import get_session_maker
from db.models.mail_account import MailAccount
from db.models.mail_classification import MailClassification
from db.models.mail_message import IMAP_RETIRED, MailMessage
from db.models.notification import Notification

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


async def _classification(message_id):
    async with get_session_maker()() as session:
        return await session.get(MailClassification, message_id)


def test_background_batches_drain_read_and_backfilled_mail(pg_db, monkeypatch):
    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="mail@example.org")
        seed = MailAccount(id=next(iter(SEED_ACCOUNT_IDS)), provider="imap", auth_type="imap_password",
                           email_address="sample@example.org")
        inactive = MailAccount(provider="imap", auth_type="imap_password", email_address="inactive@example.org", is_active=False)
        async with get_session_maker().begin() as session:
            session.add_all([seed, inactive])

        old = datetime(2020, 1, 1, tzinfo=UTC)

        async def add(uid, folder="INBOX", **overrides):
            values = dict(account_id=account.id, internal_date=old + timedelta(days=uid), body_text=f"Message {uid}")
            return await mail_message.upsert_message(provider_uid=str(uid), folder=folder, **(values | overrides))

        last = await add(1, IMAP_RETIRED, internal_date=None)
        archived = await add(2, "ARCHIVE")
        read = await add(3, is_read=True)
        classified = await add(4)
        for uid, folder in enumerate(("SENT", "SPAM", "TRASH", "CUSTOM"), start=5):
            await add(uid, folder)
        await add(9, body_text="\t\n\u00a0")
        await add(10, account_id=seed.id)
        await add(11, account_id=inactive.id)
        await add(12, unverified_connector=True)
        await add(13, body_text="")
        async with get_session_maker().begin() as session:
            (await session.get(MailMessage, archived.id)).backfilled = True
            await mail_classification.store_if_missing(session, classified.id, category="travel", tags=[], model="synthetic")

        provider = SimpleNamespace(prepare=AsyncMock(), complete=AsyncMock(return_value='{"category":"work","tags":[]}'))
        monkeypatch.setattr(classification, "chat_provider", lambda *_: provider)
        monkeypatch.setattr(classification.classification_env, "mail_classification_enabled", True)
        monkeypatch.setattr(classification, "BATCH_LIMIT", 2)
        batch, stop = classification.ClassificationBatch(), asyncio.Event()

        assert await mail_classification.pending_ids(
            limit=2, exclude_account_ids=SEED_ACCOUNT_IDS, exclude_ids=[read.id],
        ) == [archived.id, last.id]
        await batch.run(stop)
        assert (await _classification(read.id)).category == (await _classification(archived.id)).category == "work"
        assert await _classification(last.id) is None
        await batch.run(stop)
        await batch.run(stop)
        calls = provider.complete.await_args_list
        assert len(calls) == 3
        assert all(f"Message {uid}" in call.kwargs["messages"][1]["content"] for uid, call in zip((3, 2, 1), calls))
        async with get_session_maker()() as session:
            assert set(await session.scalars(select(MailClassification.message_id))) == {read.id, archived.id, last.id, classified.id}
            assert (await session.get(MailClassification, classified.id)).category == "travel"
            assert not (await session.scalars(select(Notification.id))).all()
        assert await mail_insight.get_for_messages([read.id, archived.id, last.id, classified.id]) == {}

    asyncio.run(run())


def test_parallel_batch_rechecks_pending_and_preserves_a_summary_write(pg_db, monkeypatch):
    async def run():
        account = await mail_account.create_account(
            provider="imap", auth_type="imap_password", email_address="mail@example.org",
        )
        indexed = {
            name: await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid=name,
                                                   subject=name, body_text="Original")
            for name in ("before-dispatch", "during-request", "changed-body")
        }
        summary = dict(points=["Summary"], deadline=None, needs_reply=False, followups=[], model="synthetic",
                       summarized="Original", category="travel")
        pending_ids = mail_classification.pending_ids

        async def list_pending(**kwargs):
            ids = await pending_ids(**kwargs)
            # This mail was selected for the batch, but a summary classifies it before dispatch.
            await mail_insight.store_if_missing(indexed["before-dispatch"].id, **summary)
            return ids

        requested = set()
        both_started = asyncio.Event()
        updated = asyncio.Event()

        async def complete(*, messages: list[dict], **_):
            subject = messages[1]["content"].splitlines()[1].removeprefix("Betreff: ")
            assert subject in ("during-request", "changed-body") and subject not in requested
            requested.add(subject)
            if len(requested) == 2:
                both_started.set()
            await both_started.wait()
            if subject == "during-request":
                await mail_insight.store_if_missing(indexed["during-request"].id, **summary)
                await mail_message.set_body(indexed["changed-body"].id, body_version=1, body_text="Updated")
                updated.set()
            await updated.wait()
            return '{"category":"work","tags":[]}'

        provider = SimpleNamespace(prepare=AsyncMock(), complete=AsyncMock(side_effect=complete))
        monkeypatch.setattr(classification, "chat_provider", lambda *_: provider)
        monkeypatch.setattr(classification.classification_env, "mail_classification_enabled", True)
        monkeypatch.setattr(classification.concurrency_env, "mail_classification_concurrency", "2")
        monkeypatch.setattr(mail_classification, "pending_ids", list_pending)
        batch, stop = classification.ClassificationBatch(), asyncio.Event()

        await asyncio.wait_for(batch.run(stop), timeout=5)

        assert requested == {"during-request", "changed-body"}
        for name in ("before-dispatch", "during-request"):
            assert (await _classification(indexed[name].id)).category == "travel"
        assert await _classification(indexed["changed-body"].id) is None

        provider.complete.reset_mock(side_effect=True)
        provider.complete.return_value = '{"category":"work","tags":[]}'
        await batch.run(stop)
        assert "Updated" in provider.complete.await_args.kwargs["messages"][1]["content"]
        provider.complete.assert_awaited_once()
        assert (await _classification(indexed["changed-body"].id)).category == "work"

    asyncio.run(run())


@pytest.mark.parametrize("change", ["text", "TRASH", "IMPORTED_SPAM", "IMPORTED_TRASH", "removed", "classified"])
def test_background_write_rechecks_live_mail(pg_db, change):
    async def run():
        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="mail@example.org")
        message = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="1", body_text="Original")
        if change == "text":
            await mail_message.set_body(message.id, body_version=1, body_text="Updated")
        elif change in ("TRASH", "IMPORTED_SPAM", "IMPORTED_TRASH"):
            async with get_session_maker().begin() as session:
                (await session.get(MailMessage, message.id)).folder = change
            assert await mail_classification.pending_message(message.id, exclude_account_ids=[]) is None
        elif change == "removed":
            await mail_message.delete_for_account(account.id)
        else:
            await mail_insight.store_if_missing(message.id, points=["Original"], deadline=None, needs_reply=False,
                                                followups=[], model="synthetic", summarized="Original", category="travel")
        await mail_classification.store_background(message, category="work", tags=[], model="synthetic")
        saved = await _classification(message.id)
        assert (saved.category if saved else None) == ("travel" if change == "classified" else None)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["sync", "insights", mail_job.VERIFIED_INSIGHTS])
def test_classification_yields_to_due_and_running_jobs(pg_db, kind):
    async def run():
        now = datetime.now(UTC)
        due = now + timedelta(minutes=1)
        if kind == mail_job.VERIFIED_INSIGHTS:
            async with get_session_maker().begin() as session:
                mail_job.queue_verified_insights(session, "account", ["message"], limit=1)
            due = now + timedelta(seconds=1)
            now -= timedelta(seconds=1)
        else:
            await mail_job.enqueue(kind, {}, dedupe_key=kind, run_after=due)
        assert not await mail_job.classification_should_yield(now)
        assert await mail_job.classification_should_yield(due)
        claimed = await mail_job.claim_next(due, stale_after=timedelta(minutes=10))
        assert await mail_job.classification_should_yield(due)
        await mail_job.finish(claimed.id, claimed.attempts)
        assert not await mail_job.classification_should_yield(due)

    asyncio.run(run())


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
