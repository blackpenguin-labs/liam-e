"""Accessor for ``mail_account`` rows: the only place that reads or writes them."""

from sqlalchemy import cast, delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel.ext.asyncio.session import AsyncSession

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.mail_account import MailAccount


class AccountGone(LookupError):
    pass


async def lock_for_write(session: AsyncSession, account_id: str) -> MailAccount:
    """Keep the account alive until the transaction storing its dependent rows ends."""
    account = await session.get(MailAccount, account_id, with_for_update=True)
    if account is None:
        raise AccountGone("Mail account no longer exists")
    return account


async def list_accounts(session: AsyncSession | None = None) -> list[MailAccount]:
    async def run(s: AsyncSession) -> list[MailAccount]:
        result = await s.execute(select(MailAccount).order_by(MailAccount.created_at))
        return list(result.scalars().all())

    if session is not None:
        return await run(session)
    async with get_session_maker()() as s:
        return await run(s)


async def list_for_ids(account_ids: list[str]) -> list[MailAccount]:
    """Read only the accounts included in an already authorized scope."""
    async with get_session_maker()() as session:
        result = await session.execute(select(MailAccount).where(MailAccount.id.in_(account_ids)).order_by(MailAccount.id))
        return list(result.scalars().all())


async def get_account(account_id: str, session: AsyncSession | None = None) -> MailAccount | None:
    if session is not None:
        return await session.get(MailAccount, account_id)
    async with get_session_maker()() as session:
        return await session.get(MailAccount, account_id)


async def get_account_by_email(email_address: str) -> MailAccount | None:
    async with get_session_maker()() as session:
        result = await session.execute(
            select(MailAccount)
            .where(func.lower(MailAccount.email_address) == email_address.lower())
            .order_by(MailAccount.created_at, MailAccount.id)
            .limit(1)
        )
        return result.scalar_one_or_none()


async def create_account(
    *, provider: str, auth_type: str, email_address: str, display_name: str = ""
) -> MailAccount:
    async with get_session_maker()() as session:
        account = MailAccount(
            provider=provider,
            auth_type=auth_type,
            email_address=email_address,
            display_name=display_name,
        )
        session.add(account)
        await session.commit()
        return account


async def touch_account(account: MailAccount) -> MailAccount:
    account.updated_at = utcnow()
    async with get_session_maker()() as session:
        session.add(account)
        await session.commit()
        return account


async def update_display_name(account_id: str, display_name: str) -> MailAccount | None:
    async with get_session_maker()() as session:
        account = await session.get(MailAccount, account_id)
        if account is None:
            return None
        account.display_name = display_name
        account.updated_at = utcnow()
        session.add(account)
        await session.commit()
        return account


async def update_backfill(account_id: str, *, enabled: bool, span: str | None) -> MailAccount | None:
    """Keep the live cursor, history checkpoints and provider cooldowns across edits."""
    async with get_session_maker().begin() as session:
        account = await session.get(MailAccount, account_id, with_for_update=True)
        if account is not None:
            account.backfill_enabled = enabled
            account.backfill_span = span
            account.updated_at = utcnow()
        return account


async def delete_account(account_id: str) -> bool:
    from db.accessors import chat_settings, mail_classification, mail_unsubscribe_verdict, mcp_settings, user_preference
    from db.models.mail_action import MailAction
    from db.models.mail_credential import MailCredential
    from db.models.mail_filing import MailFiling
    from db.models.mail_insight import MailInsight
    from db.models.mail_job import MailJob
    from db.models.mail_label_assignment import MailLabelAssignment
    from db.models.mail_message import MailMessage
    from db.models.mail_oauth_intent import MailOAuthIntent
    from db.models.mail_reference_snapshot import MailReferenceSnapshot
    from db.models.mail_sync_state import MailSyncState
    from db.models.mail_rule import MailRule
    from db.models.mail_rule_action import MailRuleAction
    from db.models.mail_rule_run import MailRuleRun
    from db.models.mail_unsubscribe_attempt import MailUnsubscribeAttempt
    async with get_session_maker()() as session:
        await user_preference.lock(session)
        account = await session.get(MailAccount, account_id, with_for_update=True)
        if account is None:
            return False
        await chat_settings.remove_account(session, account_id)
        await mcp_settings.remove_account(session, account_id)
        await user_preference.remove_account_in_session(session, account_id)
        rule_ids = select(MailRule.id).where(MailRule.account_id == account_id)
        message_ids = select(MailMessage.id).where(MailMessage.account_id == account_id)
        removed_runs = or_(MailRuleRun.account_id == account_id, MailRuleRun.rule_id.in_(rule_ids))
        run_ids = select(MailRuleRun.id).where(removed_runs)
        # Filing and insight writers already lock their message. Wait for them before the
        # dependent sweeps, and hold the locks until those messages are gone.
        await session.execute(message_ids.order_by(MailMessage.id).with_for_update())
        # Match the order of message merges, including for historical runs on other accounts.
        await session.execute(run_ids.order_by(
            MailRuleRun.rule_id, MailRuleRun.rule_version, MailRuleRun.id).with_for_update())
        # A rule that applies across accounts stays; only its actions on this account's mail or
        # claimed by this account's runs go (a run's action outlives its indexed message).
        removed_actions = or_(MailRuleAction.rule_id.in_(rule_ids), MailRuleAction.message_id.in_(message_ids),
                              MailRuleAction.run_id.in_(run_ids))
        await session.execute(select(MailRuleAction.id).where(removed_actions).order_by(MailRuleAction.id).with_for_update())
        await session.execute(delete(MailRuleAction).where(removed_actions))
        await session.execute(delete(MailRuleRun).where(removed_runs))
        await session.execute(delete(MailRule).where(MailRule.account_id == account_id))
        await session.execute(delete(MailUnsubscribeAttempt).where(MailUnsubscribeAttempt.account_id == account_id))
        # Everything below belongs to the account too. It goes in this one transaction, so a failure
        # leaves the account and all its rows in place and the delete can simply be repeated.
        await session.execute(delete(MailInsight).where(MailInsight.message_id.in_(message_ids)))
        # An insight names only its mail, and an inbox rebuild removes a mail without its insight.
        # Such a row can no longer be matched to an account, and no insight is stored without its
        # mail, so every insight whose mail is gone is removed here as well.
        await session.execute(delete(MailInsight).where(~exists().where(MailMessage.id == MailInsight.message_id)))
        await mail_classification.delete_for_messages(session, message_ids)
        await mail_classification.delete_orphans(session)
        # A mail kept only as a reference snapshot has left the index and may still hold a filing and
        # labels. Its snapshot goes with the account row (ON DELETE CASCADE), so its ID is read here.
        snapshot_ids = select(MailReferenceSnapshot.id).where(MailReferenceSnapshot.account_id == account_id)
        await session.execute(delete(MailFiling).where(
            or_(MailFiling.message_id.in_(message_ids), MailFiling.message_id.in_(snapshot_ids))))
        await session.execute(delete(MailLabelAssignment).where(
            or_(MailLabelAssignment.message_id.in_(message_ids), MailLabelAssignment.message_id.in_(snapshot_ids))))
        await session.execute(delete(MailMessage).where(MailMessage.account_id == account_id))
        await mail_unsubscribe_verdict.delete_for_account(session, account_id)
        await session.execute(delete(MailAction).where(MailAction.account_id == account_id))
        await session.execute(delete(MailJob).where(cast(MailJob.payload_json, JSONB)["account_id"].astext == account_id))
        await session.execute(delete(MailCredential).where(MailCredential.account_id == account_id))
        await session.execute(delete(MailSyncState).where(MailSyncState.account_id == account_id))
        await session.execute(delete(MailOAuthIntent).where(MailOAuthIntent.account_id == account_id))
        await session.delete(account)
        await session.commit()
        return True
