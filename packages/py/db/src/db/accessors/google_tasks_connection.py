"""Transactions for the singleton Google Tasks connection."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.google_tasks_connection import GoogleTasksConnection
from db.models.prompt_template import OWNER_SCOPE


async def get(session: AsyncSession, *, lock: bool = False) -> GoogleTasksConnection:
    query = select(GoogleTasksConnection).where(GoogleTasksConnection.owner_scope == OWNER_SCOPE)
    if lock:
        await session.execute(insert(GoogleTasksConnection).values(owner_scope=OWNER_SCOPE, revision=1, needs_reconnect=False)
                              .on_conflict_do_nothing(index_elements=["owner_scope"]))
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalar_one_or_none() or GoogleTasksConnection()
