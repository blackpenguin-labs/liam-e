"""Select pending mail and write classifications under the live mail row lock."""

from collections.abc import Collection

from sqlalchemy import String, any_, delete, exists, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from sqlalchemy.sql import Select

from db.engine import get_session_maker
from db.models.mail_account import MailAccount
from db.models.mail_classification import MailClassification
from db.models.mail_message import IMAP_RETIRED, MailMessage

# Match Python's str.strip() for stored text regardless of PostgreSQL's locale.
_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _pending():
    return select(MailMessage.id).where(
        MailMessage.folder.in_(("INBOX", "ARCHIVE", IMAP_RETIRED)),
        MailMessage.unverified_connector.is_(False),
        func.btrim(MailMessage.body_text, _WHITESPACE) != "",
        exists(select(MailAccount.id).where(MailAccount.id == MailMessage.account_id, MailAccount.is_active.is_(True))),
        ~exists(select(MailClassification.message_id).where(MailClassification.message_id == MailMessage.id)),
    )


async def pending_ids(*, limit: int, exclude_account_ids: Collection[str], exclude_ids: Collection[str]) -> list[str]:
    stmt = _pending().where(MailMessage.account_id.not_in(exclude_account_ids))
    if exclude_ids:
        stmt = stmt.where(~(MailMessage.id == any_(literal(list(exclude_ids), type_=ARRAY(String)))))
    stmt = stmt.order_by(MailMessage.internal_date.desc().nulls_last(), MailMessage.id.desc()).limit(limit)
    async with get_session_maker()() as session:
        return list(await session.scalars(stmt))


async def pending_message(message_id: str, *, exclude_account_ids: Collection[str]) -> MailMessage | None:
    stmt = _pending().where(MailMessage.id == message_id, MailMessage.account_id.not_in(exclude_account_ids))
    message = select(MailMessage).where(MailMessage.id.in_(stmt)).options(load_only(
        MailMessage.id, MailMessage.account_id, MailMessage.body_text,
        MailMessage.subject, MailMessage.sender, MailMessage.internal_date,
    ))
    async with get_session_maker()() as session:
        return await session.scalar(message)


async def store_background(message: MailMessage, *, category: str, tags: list[str], model: str) -> None:
    """Keep the first classification and discard answers for changed or ineligible mail."""
    stmt = _pending().where(
        MailMessage.id == message.id, MailMessage.account_id == message.account_id,
        MailMessage.body_text == message.body_text, MailMessage.subject == message.subject,
        MailMessage.sender == message.sender, MailMessage.internal_date == message.internal_date,
    ).with_for_update(read=True)
    async with get_session_maker().begin() as session:
        if await session.scalar(stmt) is not None:
            await store_if_missing(session, message.id, category=category, tags=tags, model=model)


async def store_if_missing(session: AsyncSession, message_id: str, *, category: str, tags: list[str], model: str) -> None:
    row = MailClassification(message_id=message_id, category=category, tags=tags, model=model)
    await session.execute(insert(MailClassification).values(**row.model_dump()).on_conflict_do_nothing(
        index_elements=[MailClassification.message_id]))


async def delete_for_messages(session: AsyncSession, ids: Collection[str] | Select) -> None:
    await session.execute(delete(MailClassification).where(MailClassification.message_id.in_(ids)))


async def delete_orphans(session: AsyncSession) -> None:
    await session.execute(delete(MailClassification).where(
        ~exists().where(MailMessage.id == MailClassification.message_id)))
