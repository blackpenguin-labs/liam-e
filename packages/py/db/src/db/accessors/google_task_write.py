"""Claims, reads and outcome changes serialize under the Google Tasks connection lock."""

from sqlalchemy import select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from db.models.google_task_write import GoogleTaskWrite


async def get(session: AsyncSession, write_id: str) -> GoogleTaskWrite | None:
    return await session.get(GoogleTaskWrite, write_id)


async def pending(session: AsyncSession, account_key: str, list_ids: list[str]) -> list[GoogleTaskWrite]:
    query = select(GoogleTaskWrite).where(
        GoogleTaskWrite.account_key == account_key, GoogleTaskWrite.list_id.in_(list_ids),
        GoogleTaskWrite.status.in_(("running", "unknown")),
    )
    return list((await session.execute(query)).scalars())


async def clear_conflicts(session: AsyncSession) -> None:
    await session.execute(update(GoogleTaskWrite).where(GoogleTaskWrite.conflict.is_not(None)).values(conflict=None))
