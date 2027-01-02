"""Legacy Gmail history body recovery against PostgreSQL and a synthetic Gmail API."""

import asyncio
import base64
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select, update

from api.mail import backfill, service, sync, sync_gmail
from api.mail.sync_types import BODY_VERSION, HTML_MAX_CHARS, HTML_VERSION
from db import engine
from db.accessors import mail_account, mail_message, mail_sync_state
from db.models.mail_account import MailAccount
from db.models.mail_classification import MailClassification
from db.models.mail_insight import MailInsight
from db.models.mail_job import MailJob
from db.models.mail_message import MailMessage
from db.models.mail_sync_state import MailSyncState

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")

HTML = "<p>Recovered meeting notes</p>"


@pytest.fixture
def gmail(monkeypatch):
    class Gmail:
        def __init__(self):
            self.full = []
            self.parts = []
            self.labels = ["SENT"]
            self.part_status = {}
            self.full_update = {}
            self.minimal_id = {}
            self.during_part = AsyncMock()

        async def respond(self, request):
            path = request.url.path.rsplit("/", 1)[-1]
            if path == "history":
                return httpx.Response(200, json={"historyId": "next"})
            if path == "messages":
                return httpx.Response(200, json={"messages": [{"id": uid} for uid in self.part_status]})
            if path == "body":
                uid = request.url.path.split("/")[-3]
                self.parts.append(uid)
                await self.during_part(uid)
                status = self.part_status.get(uid, 200)
                data = base64.urlsafe_b64encode(HTML.encode()).decode()
                return httpx.Response(status, json={"data": data})
            if request.url.params["format"] == "minimal":
                return httpx.Response(200, json={"id": self.minimal_id.get(path, path), "labelIds": self.labels})
            self.full.append(path)
            return httpx.Response(200, json={
                "id": path, "threadId": "thread", "labelIds": self.labels, "snippet": "Recovered meeting notes",
                "payload": {
                    "headers": [{"name": "Message-ID", "value": "<notes@example.test>"}],
                    "mimeType": "text/html", "body": {"attachmentId": "body", "size": len(HTML)},
                },
                **self.full_update.get(path, {}),
            })

    fake = Gmail()
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(fake.respond), **kw))
    monkeypatch.setattr(service, "load_credentials", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "valid_access_token", AsyncMock(return_value=""))
    monkeypatch.setattr(backfill.env, "mail_backfill_days", 30)
    monkeypatch.setattr(backfill, "PAGE_DELAY", timedelta())
    return fake


async def _account():
    account = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="owner@example.test")
    await mail_sync_state.save_state(account_id=account.id, cursor="live")
    return account


async def _legacy(account_id, uid, folder="SENT", **overrides):
    values = dict(id=uid, account_id=account_id, provider_uid=uid, folder=folder, backfilled=True,
                  rfc_message_id="<notes@example.test>", thread_id="thread", body_version=BODY_VERSION)
    async with mail_message.writing() as session:
        session.add(MailMessage(**(values | overrides)))


async def _schedule_check(account, folder, *, listing=False):
    now = datetime.now(UTC)
    stamp = int(now.timestamp())
    progress = backfill.Progress(30, stamp - 30 * 86400, stamp, {folder: ""} if listing else {},
                                 checks={folder: ""}, checked=stamp, swept=stamp, started=stamp, includes_imports=True)
    async with mail_message.writing() as session:
        state = await session.scalar(select(MailSyncState).where(MailSyncState.account_id == account.id))
        state.backfill_cursor = progress.encode()
        state.backfill_after = now


def test_gmail_history_recovers_and_settles_only_legacy_rows(pg_db, gmail, caplog):
    async def run():
        account = await _account()
        refused, recovered, limited = "a-refused", "b-recovered", "c-limited"
        gmail.part_status = {refused: 400, recovered: 200, limited: 429}
        for uid in gmail.part_status:
            await _legacy(account.id, uid)
        async with mail_message.writing() as session:
            session.add(MailInsight(message_id=recovered, model="synthetic"))
            session.add(MailClassification(message_id=recovered, category="other", tags=[], model="synthetic"))
        await _legacy(account.id, "inbox", folder="INBOX")
        await _legacy(account.id, "has-text", body_text="Already indexed")
        await _legacy(account.id, "live-archive", backfilled=False)
        await _legacy(account.id, "finished", html_status="unavailable", html_version=HTML_VERSION)
        await _legacy(account.id, "alias", provider_uid="archive:remembered")
        other = await mail_account.create_account(provider="google", auth_type="oauth2", email_address="other@example.test")
        await _legacy(other.id, "other-account", provider_uid=recovered)

        assert await mail_message.stale_bodies(account.id, "SENT", BODY_VERSION, limit=10) == []
        assert recovered not in {row.id for row in await mail_message.stale_html_bodies(account.id, HTML_VERSION, limit=10)}
        await _schedule_check(account, "SENT", listing=True)
        await backfill.run_page(account)
        assert gmail.full == []
        await backfill.run_page(account)
        assert gmail.full == gmail.parts == [refused, recovered, limited]

        row = await mail_message.get_message(recovered, include_html=True)
        assert (row.body_text, row.body_html, row.html_status) == ("Recovered meeting notes", HTML, "available")
        assert (row.folder, row.body_version, row.html_version, row.backfilled) == ("SENT", BODY_VERSION, HTML_VERSION, True)
        assert row.snippet == "Recovered meeting notes"
        assert not row.body_complete
        assert [mail.id for mail in await mail_message.list_page(query="meeting notes", folder="SENT")] == [recovered]
        async with mail_message.writing() as session:
            assert (await session.scalars(select(MailInsight))).all() == []
            assert (await session.scalars(select(MailClassification))).all() == []
        row = await mail_message.get_message(refused, include_html=True)
        assert (row.body_text, row.body_html, row.html_status, row.html_version) == ("", None, "unavailable", HTML_VERSION)
        assert (await mail_message.get_message(limited)).html_status == "pending"
        assert (await mail_message.get_message("other-account")).html_status == "pending"
        state = await mail_sync_state.get_state(account.id)
        failed = backfill.Progress.load(state.backfill_cursor)
        assert state.status == "ok" and state.cursor == "live"
        assert failed.checks == {"SENT": ""} and failed.failures == {"check:SENT": 1}
        assert "body unavailable after reread (HTTPStatusError 400)" in caplog.text
        assert "Mail history step deferred: HTTPStatusError" in caplog.text

        # A fresh connection and another check still skip the settled rows. The account-wide
        # refusal left the last row eligible and did not stop the live poll.
        await engine.dispose_engine()
        result = await sync.sync_account(account.id)
        assert result.status == "ok" and result.cursor == "next"
        gmail.full.clear()
        gmail.parts.clear()
        gmail.part_status[limited] = 200
        await _schedule_check(account, "SENT")
        await backfill.run_page(account)
        assert gmail.full == gmail.parts == [limited]
        state = await mail_sync_state.get_state(account.id)
        complete = backfill.Progress.load(state.backfill_cursor)
        assert not complete.checks and not complete.failures
        async with mail_message.writing() as session:
            assert (await session.scalars(select(MailJob))).all() == []
        await engine.dispose_engine()

    asyncio.run(run())


def test_gmail_history_settles_a_body_the_index_refuses(pg_db, gmail, monkeypatch, caplog):
    parse = sync_gmail.parse_message

    def too_large(message, **options):
        parsed = parse(message, **options)
        return {**parsed, "body_html": "x" * (HTML_MAX_CHARS + 1)}

    monkeypatch.setattr(sync_gmail, "parse_message", too_large)

    async def run():
        account = await _account()
        await _legacy(account.id, "refused-by-index")
        for _ in range(2):
            await _schedule_check(account, "SENT")
            await backfill.run_page(account)
        assert gmail.full == gmail.parts == ["refused-by-index"]
        row = await mail_message.get_message("refused-by-index", include_html=True)
        assert (row.body_text, row.body_html, row.html_status) == ("", None, "unavailable")
        assert "body unavailable after reread (22001)" in caplog.text
        state = await mail_sync_state.get_state(account.id)
        progress = backfill.Progress.load(state.backfill_cursor)
        assert not progress.checks and not progress.failures
        await engine.dispose_engine()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["move", "account", "row_identity"])
def test_gmail_history_rejects_late_body(pg_db, gmail, change):
    async def run():
        account = await _account()
        uid = "archived"
        gmail.labels = []
        await _legacy(account.id, uid, folder="ARCHIVE")
        await _schedule_check(account, "ARCHIVE")

        async def change_while_reading(_):
            async with mail_message.writing() as session:
                if change == "move":
                    await mail_sync_state.fence_folder_change(session, account.id)
                    await session.execute(update(MailMessage).where(MailMessage.id == uid).values(folder="INBOX"))
                elif change == "account":
                    await session.execute(update(MailAccount).where(MailAccount.id == account.id)
                                          .values(email_address="changed@example.test"))
                else:
                    await session.execute(update(MailMessage).where(MailMessage.id == uid)
                                          .values(provider_uid="other-message"))

        gmail.during_part.side_effect = change_while_reading
        await backfill.run_page(account)
        assert gmail.full == gmail.parts == [uid]
        row = await mail_message.get_message(uid, include_html=True)
        assert (row.body_text, row.body_html, row.html_status, row.html_version) == ("", None, "pending", 0)
        assert row.folder == ("INBOX" if change == "move" else "ARCHIVE")
        assert row.provider_uid == ("other-message" if change == "row_identity" else uid)
        await engine.dispose_engine()

    asyncio.run(run())


def test_gmail_history_requires_provider_identity_before_part_fetch(pg_db, gmail):
    async def run():
        account = await _account()
        gmail.minimal_id["minimal-mismatch"] = "different"
        gmail.full_update = {
            "folder-mismatch": {"labelIds": ["INBOX"]},
            "uid-mismatch": {"id": "different"},
            "thread-mismatch": {"threadId": "different"},
            "message-id-mismatch": {"payload": {"headers": [{"name": "Message-ID", "value": "<other@example.test>"}]}},
        }
        ids = ["minimal-mismatch", *gmail.full_update]
        for uid in ids:
            await _legacy(account.id, uid)
        await _schedule_check(account, "SENT")
        await backfill.run_page(account)
        assert set(gmail.full) == set(gmail.full_update)
        assert gmail.parts == []
        for uid in ids:
            row = await mail_message.get_message(uid, include_html=True)
            assert (row.body_text, row.body_html, row.html_status) == ("", None, "pending")
        await engine.dispose_engine()

    asyncio.run(run())
