"""Write classifications while the caller holds the live mail row lock."""

from collections.abc import Collection

from sqlalchemy import delete, exists
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from db.models.mail_classification import MailClassification
from db.models.mail_message import MailMessage


async def store_if_missing(session: AsyncSession, message_id: str, *, category: str, tags: list[str], model: str) -> None:
    row = MailClassification(message_id=message_id, category=category, tags=tags, model=model)
    await session.execute(insert(MailClassification).values(**row.model_dump()).on_conflict_do_nothing(
        index_elements=[MailClassification.message_id]))


async def delete_for_messages(session: AsyncSession, ids: Collection[str] | Select) -> None:
    await session.execute(delete(MailClassification).where(MailClassification.message_id.in_(ids)))


async def delete_orphans(session: AsyncSession) -> None:
    await session.execute(delete(MailClassification).where(
        ~exists().where(MailMessage.id == MailClassification.message_id)))
