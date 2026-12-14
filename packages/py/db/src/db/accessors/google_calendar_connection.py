"""Transactions for the singleton Google Calendar OAuth connection (#259)."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.google_calendar_connection import GoogleCalendarConnection
from db.models.prompt_template import OWNER_SCOPE


async def get(session: AsyncSession, *, lock: bool = False) -> GoogleCalendarConnection:
    query = select(GoogleCalendarConnection).where(GoogleCalendarConnection.owner_scope == OWNER_SCOPE)
    if lock:
        await session.execute(insert(GoogleCalendarConnection).values(owner_scope=OWNER_SCOPE, revision=1, needs_reconnect=False)
                              .on_conflict_do_nothing(index_elements=["owner_scope"]))
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalar_one_or_none() or GoogleCalendarConnection()
