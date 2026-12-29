"""Read, replace and delete the one-click display verdict for an indexed mail."""

from collections.abc import Collection
from datetime import datetime, timedelta
from itertools import batched

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.mail_message import MailMessage
from db.models.mail_unsubscribe_verdict import MailUnsubscribeVerdict as Verdict


async def get(account_id: str, message_id: str, fingerprint: str, rule_version: int) -> bool | None:
    async with get_session_maker()() as session:
        return await session.scalar(select(Verdict.passed).where(
            Verdict.account_id == account_id, Verdict.message_id == message_id,
            Verdict.fingerprint == fingerprint, Verdict.rule_version == rule_version,
            Verdict.expires_at > utcnow(),
        ))


async def put(account_id: str, message_id: str, fingerprint: str, rule_version: int, *,
              passed: bool, checked_at: datetime) -> None:
    async with get_session_maker().begin() as session:
        # A check may finish after a deletion. Hold the same row lock as the delete paths
        # so they either remove this verdict or leave no message for it to be attached to.
        current = await session.scalar(select(MailMessage.id).where(
            MailMessage.id == message_id, MailMessage.account_id == account_id,
            MailMessage.folder == "INBOX", MailMessage.unverified_connector.is_(False),
        ).with_for_update())
        if current is None:
            return
        stmt = insert(Verdict).values(
            account_id=account_id, message_id=message_id, fingerprint=fingerprint,
            rule_version=rule_version, passed=passed, checked_at=checked_at,
            expires_at=checked_at + timedelta(days=7 if passed else 1),
        )
        await session.execute(stmt.on_conflict_do_update(
            index_elements=[Verdict.message_id],
            set_={field: stmt.excluded[field] for field in
                  ("account_id", "fingerprint", "rule_version", "passed", "checked_at", "expires_at")},
            where=Verdict.checked_at <= stmt.excluded.checked_at,
        ))


async def delete_for_messages(session: AsyncSession, message_ids: Collection[str]) -> None:
    for chunk in batched(message_ids, 1_000):
        await session.execute(delete(Verdict).where(Verdict.message_id.in_(chunk)))


async def delete_for_account(session: AsyncSession, account_id: str) -> None:
    await session.execute(delete(Verdict).where(Verdict.account_id == account_id))
