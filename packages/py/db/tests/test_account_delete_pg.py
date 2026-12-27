"""Live Postgres contract: deleting an account removes all its rows in one transaction."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from db.accessors import mail_account, mail_insight, mail_message
from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.mail_account import MailAccount
from db.models.mail_action import MailAction
from db.models.mail_credential import MailCredential
from db.models.mail_filing import MailFiling
from db.models.mail_insight import MailInsight
from db.models.mail_job import MailJob
from db.models.mail_label_assignment import MailLabelAssignment
from db.models.mail_message import MailMessage
from db.models.mail_oauth_intent import MailOAuthIntent
from db.models.mail_reference_snapshot import MailReferenceSnapshot
from db.models.mail_rule import MailRule
from db.models.mail_rule_action import MailRuleAction
from db.models.mail_rule_run import MailRuleRun
from db.models.mail_sync_state import MailSyncState
from db.models.mail_unsubscribe_attempt import MailUnsubscribeAttempt

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


async def _count(model, *conditions) -> int:
    async with get_session_maker()() as session:
        result = await session.execute(select(func.count()).select_from(model).where(*conditions))
        return result.scalar_one()


def _of_account(account_id: str, message_id: str) -> dict:
    """Every table that holds rows of one account, with the condition that selects them."""
    return {
        MailRuleAction: MailRuleAction.message_id == message_id,
        MailRuleRun: MailRuleRun.account_id == account_id,
        MailRule: MailRule.account_id == account_id,
        MailUnsubscribeAttempt: MailUnsubscribeAttempt.account_id == account_id,
        MailInsight: MailInsight.message_id == message_id,
        MailFiling: MailFiling.message_id == message_id,
        MailLabelAssignment: MailLabelAssignment.message_id == message_id,
        MailMessage: MailMessage.account_id == account_id,
        MailAction: MailAction.account_id == account_id,
        MailJob: MailJob.payload_json.contains(account_id),
        MailCredential: MailCredential.account_id == account_id,
        MailSyncState: MailSyncState.account_id == account_id,
        MailOAuthIntent: MailOAuthIntent.account_id == account_id,
        MailReferenceSnapshot: MailReferenceSnapshot.account_id == account_id,
        MailAccount: MailAccount.id == account_id,
    }


async def _populate(account_id: str) -> str:
    """Store one row in every table of ``_of_account`` and return the mail's ID."""
    async with get_session_maker().begin() as session:
        message = MailMessage(account_id=account_id, provider_uid="1")
        rule = MailRule(account_id=account_id, name="rule")
        run = MailRuleRun(rule_id=rule.id, rule_version=rule.version, message_id=message.id, account_id=account_id)
        session.add_all([
            message,
            rule,
            run,
            MailRuleAction(rule_id=rule.id, message_id=message.id, kind="archive", run_id=run.id),
            MailUnsubscribeAttempt(account_id=account_id, sender_address="news@example.org", method="mailto"),
            MailInsight(message_id=message.id, model="test-only"),
            MailFiling(message_id=message.id, folder_id=None),
            MailLabelAssignment(message_id=message.id, label_id="label"),
            MailAction(message_id=message.id, account_id=account_id, kind="archive", previous_json="{}"),
            MailJob(kind="sync", payload_json=json.dumps({"account_id": account_id}), dedupe_key=f"sync:{account_id}"),
            MailCredential(account_id=account_id, kind="imap_password", encrypted_payload="test-only"),
            MailSyncState(account_id=account_id),
            MailOAuthIntent(state_digest=f"digest-{account_id}", provider="google", redirect_uri="https://app.example/callback",
                            account_id=account_id, encrypted_verifier="test-only", expires_at=utcnow() + timedelta(minutes=10)),
            MailReferenceSnapshot(id=f"snapshot-{account_id}", account_id=account_id, content_json="{}"),
        ])
        return message.id


async def _rows(account_id: str, message_id: str) -> dict[str, int]:
    return {model.__tablename__: await _count(model, condition) for model, condition in _of_account(account_id, message_id).items()}


@asynccontextmanager
async def _failing_delete(table: str):
    """Let the database refuse every DELETE on ``table`` for as long as the block runs."""
    async with get_session_maker().begin() as session:
        await session.execute(text(
            "CREATE OR REPLACE FUNCTION injected_failure() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'injected failure'; END $$"
        ))
        await session.execute(text(
            f'CREATE TRIGGER injected_failure BEFORE DELETE ON "{table}" FOR EACH STATEMENT EXECUTE FUNCTION injected_failure()'
        ))
    try:
        yield
    finally:
        async with get_session_maker().begin() as session:
            await session.execute(text(f'DROP TRIGGER injected_failure ON "{table}"'))


def test_failed_delete_changes_nothing_and_a_retry_removes_every_row(pg_db):
    async def run():
        from api.routers.api.v1.mail import accounts as routes

        # One account per step: the delete fails once on each table that holds rows of the account.
        for index, table in enumerate(model.__tablename__ for model in _of_account("", "")):
            account = await mail_account.create_account(
                provider="imap", auth_type="imap_password", email_address=f"delete-{index}@example.org"
            )
            message_id = await _populate(account.id)
            before = await _rows(account.id, message_id)
            assert set(before.values()) == {1}, table

            async with _failing_delete(table):
                with pytest.raises(DBAPIError, match="injected failure"):
                    await routes.delete_account(account.id)
            assert await _rows(account.id, message_id) == before, table

            # The account is still there, so the same call can be repeated and removes every row.
            await routes.delete_account(account.id)
            assert set((await _rows(account.id, message_id)).values()) == {0}, table

    asyncio.run(run())


def test_unknown_account_answers_404_and_changes_nothing(pg_db):
    async def run():
        from api.routers.api.v1.mail import accounts as routes

        account = await mail_account.create_account(
            provider="imap", auth_type="imap_password", email_address="keep-me@example.org"
        )
        message_id = await _populate(account.id)
        before = await _rows(account.id, message_id)
        assert set(before.values()) == {1}

        with pytest.raises(HTTPException) as refused:
            await routes.delete_account("unknown-account")
        assert refused.value.status_code == 404
        assert await _rows(account.id, message_id) == before

        # A delete that already succeeded answers the same way when it is repeated.
        await routes.delete_account(account.id)
        with pytest.raises(HTTPException) as repeated:
            await routes.delete_account(account.id)
        assert repeated.value.status_code == 404

    asyncio.run(run())


def test_shared_rule_stays_and_keeps_the_other_accounts_actions(pg_db):
    async def run():
        first = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        second = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="b@example.org")
        async with get_session_maker().begin() as session:
            rule = MailRule(account_id=None, name="shared")
            first_message = MailMessage(account_id=first.id, provider_uid="1")
            second_message = MailMessage(account_id=second.id, provider_uid="1")
            session.add_all([rule, first_message, second_message])
            session.add(MailRuleAction(rule_id=rule.id, message_id=first_message.id, kind="archive", run_id="run"))
            session.add(MailRuleAction(rule_id=rule.id, message_id=second_message.id, kind="archive", run_id="run"))
            # A second mail of the first account was deleted earlier; its run and action remain.
            gone_message_id = "deleted-message"
            run = MailRuleRun(rule_id=rule.id, rule_version=1, message_id=gone_message_id, account_id=first.id)
            session.add(run)
            session.add(MailRuleAction(rule_id=rule.id, message_id=gone_message_id, kind="archive", run_id=run.id))
            ids = (rule.id, first_message.id, second_message.id)

        assert await mail_account.delete_account(first.id) is True
        assert await _count(MailRuleAction, MailRuleAction.message_id == gone_message_id) == 0
        assert await _count(MailRuleRun, MailRuleRun.account_id == first.id) == 0
        assert await _count(MailRule, MailRule.id == ids[0]) == 1
        assert await _count(MailRuleAction, MailRuleAction.message_id == ids[1]) == 0
        assert await _count(MailRuleAction, MailRuleAction.message_id == ids[2]) == 1

    asyncio.run(run())


def test_insight_of_mail_an_inbox_rebuild_removed_goes_with_the_account(pg_db):
    async def run():
        from api.routers.api.v1.mail import accounts as routes

        account = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="a@example.org")
        other = await mail_account.create_account(provider="imap", auth_type="imap_password", email_address="b@example.org")
        removed = await mail_message.upsert_message(account_id=account.id, folder="INBOX", provider_uid="1")
        indexed = await mail_message.upsert_message(account_id=account.id, folder="ARCHIVE", provider_uid="2")
        kept = await mail_message.upsert_message(account_id=other.id, folder="INBOX", provider_uid="1")
        for message in (removed, indexed, kept):
            await mail_insight.store_if_missing(message.id, points=["point"], deadline=None, needs_reply=False,
                                                followups=[], model="test-only")

        # An inbox rebuild removes the mail and leaves its insight, which then names no account.
        assert await mail_message.delete_folder(account.id, "INBOX") == 1
        assert await _count(MailMessage, MailMessage.id == removed.id) == 0
        assert await _count(MailInsight, MailInsight.message_id == removed.id) == 1

        await routes.delete_account(account.id)
        assert await _count(MailInsight, MailInsight.message_id.in_([removed.id, indexed.id])) == 0
        # The other account's mail is still in the index and keeps its insight.
        assert await _count(MailInsight, MailInsight.message_id == kept.id) == 1

    asyncio.run(run())
