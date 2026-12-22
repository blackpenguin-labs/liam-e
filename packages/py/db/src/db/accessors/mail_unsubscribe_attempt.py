"""Unsubscribe receipts and the latest verified delivery for each tracked sender."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from db.models.mail_unsubscribe_attempt import MailUnsubscribeAttempt as Attempt


async def begin(account_id: str, address: str, method: str) -> str:
    """Persist before dispatch. A process interrupted during delivery leaves an unknown result."""
    async with get_session_maker().begin() as session:
        if await session.get(MailAccount, account_id, with_for_update=True) is None:
            raise LookupError
        row = Attempt(account_id=account_id, sender_address=address, method=method)
        session.add(row)
        return row.id


async def finish(attempt_id: str, outcome: Literal["done", "manual", "failed"]) -> None:
    async with get_session_maker().begin() as session:
        await session.execute(update(Attempt).where(
            Attempt.id == attempt_id, Attempt.outcome == "pending",
        ).values(outcome=outcome, completed_at=utcnow() if outcome == "done" else None))


async def complete_link(session: AsyncSession, attempt_id: str, account_id: str, address: str) -> bool:
    """Consume only this sender's waiting link, in the same transaction as the card claim."""
    changed = await session.scalar(update(Attempt).where(
        Attempt.id == attempt_id, Attempt.account_id == account_id, Attempt.sender_address == address,
        Attempt.method == "link", Attempt.outcome == "manual",
    ).values(outcome="done", completed_at=utcnow()).returning(Attempt.id))
    return changed is not None


@dataclass(frozen=True)
class SenderHistory:
    outcome: str
    completed_at: datetime | None
    latest_mail_at: datetime | None
    message_id: str | None


async def history(account_ids: list[str]) -> dict[tuple[str, str], SenderHistory]:
    """A failed retry must not hide a prior success. Archiving must not hide later deliveries."""
    sender = (Attempt.account_id, Attempt.sender_address)
    attempts = select(
        *sender, Attempt.outcome, func.max(Attempt.completed_at).over(partition_by=sender).label("completed_at"),
    ).where(Attempt.account_id.in_(account_ids)).ext(distinct_on(*sender)).order_by(
        *sender, Attempt.attempted_at.desc(), Attempt.id.desc(),
    ).subquery()
    key = (attempts.c.account_id, attempts.c.sender_address)
    statement = select(
        *key, attempts.c.outcome, attempts.c.completed_at, MailMessage.internal_date, MailMessage.id,
    ).outerjoin(MailMessage, (MailMessage.account_id == attempts.c.account_id)
        & (MailMessage.sender_address == attempts.c.sender_address)
        & MailMessage.folder.in_(("INBOX", "ARCHIVE"))
        & MailMessage.unverified_connector.is_(False)
    ).ext(distinct_on(*key)).order_by(*key, MailMessage.internal_date.desc().nulls_last(), MailMessage.id.desc())
    async with get_session_maker()() as session:
        return {(account, address): SenderHistory(*values)
                for account, address, *values in await session.execute(statement)}
