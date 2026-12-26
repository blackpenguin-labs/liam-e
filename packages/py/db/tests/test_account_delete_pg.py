"""Live Postgres contract: deleting an account removes all its rows in one transaction."""

import asyncio
import json
import os

import pytest
from sqlalchemy import func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from db.accessors import mail_account
from db.engine import get_session_maker
from db.models.mail_account import MailAccount
from db.models.mail_action import MailAction
from db.models.mail_credential import MailCredential
from db.models.mail_filing import MailFiling
from db.models.mail_insight import MailInsight
from db.models.mail_job import MailJob
from db.models.mail_message import MailMessage
from db.models.mail_rule import MailRule
from db.models.mail_sync_state import MailSyncState

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


async def _count(model, *conditions) -> int:
    async with get_session_maker()() as session:
        result = await session.execute(select(func.count()).select_from(model).where(*conditions))
        return result.scalar_one()


async def _populate(account_id: str) -> str:
    async with get_session_maker().begin() as session:
        message = MailMessage(account_id=account_id, provider_uid="1")
        session.add(message)
        session.add(MailInsight(message_id=message.id, summary="summary"))
        session.add(MailFiling(message_id=message.id, folder_id=None))
        session.add(MailAction(message_id=message.id, account_id=account_id, kind="archive", previous_json="{}"))
        session.add(MailJob(kind="sync", payload_json=json.dumps({"account_id": account_id}), dedupe_key=f"sync:{account_id}"))
        session.add(MailCredential(account_id=account_id, kind="imap_password", encrypted_payload="test-only"))
        session.add(MailSyncState(account_id=account_id))
        session.add(MailRule(account_id=account_id, name="rule"))
        return message.id


async def _rows(account_id: str, message_id: str) -> dict[str, int]:
    return {
        "account": await _count(MailAccount, MailAccount.id == account_id),
        "message": await _count(MailMessage, MailMessage.account_id == account_id),
        "insight": await _count(MailInsight, MailInsight.message_id == message_id),
        "filing": await _count(MailFiling, MailFiling.message_id == message_id),
        "action": await _count(MailAction, MailAction.account_id == account_id),
        "job": await _count(MailJob, MailJob.payload_json.contains(account_id)),
        "credential": await _count(MailCredential, MailCredential.account_id == account_id),
        "sync_state": await _count(MailSyncState, MailSyncState.account_id == account_id),
        "rule": await _count(MailRule, MailRule.account_id == account_id),
    }


def test_failed_delete_changes_nothing_and_a_retry_removes_every_row(pg_db, monkeypatch):
    async def run():
        account = await mail_account.create_account(
            provider="imap", auth_type="imap_password", email_address="delete-me@example.org"
        )
        message_id = await _populate(account.id)
        assert all(count == 1 for count in (await _rows(account.id, message_id)).values())

        # Fail on the last step, after every other delete statement already ran.
        original = AsyncSession.delete
        failures = []

        async def failing_delete(self, instance, *args, **kwargs):
            if isinstance(instance, MailAccount) and not failures:
                failures.append(instance.id)
                raise RuntimeError("injected failure")
            return await original(self, instance, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "delete", failing_delete)
        with pytest.raises(RuntimeError, match="injected failure"):
            await mail_account.delete_account(account.id)
        assert all(count == 1 for count in (await _rows(account.id, message_id)).values())

        # The retry finds the account and removes every row.
        assert await mail_account.delete_account(account.id) is True
        assert all(count == 0 for count in (await _rows(account.id, message_id)).values())

        # Deleting an unknown account answers False and leaves other accounts alone.
        other = await mail_account.create_account(
            provider="imap", auth_type="imap_password", email_address="keep-me@example.org"
        )
        other_message = await _populate(other.id)
        assert await mail_account.delete_account(account.id) is False
        assert all(count == 1 for count in (await _rows(other.id, other_message)).values())

    asyncio.run(run())
