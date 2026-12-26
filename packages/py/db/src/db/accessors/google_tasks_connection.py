"""Transactions for the singleton Google Tasks connection."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import defer, load_only
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.google_tasks_connection import GoogleTasksConnection
from db.models.prompt_template import OWNER_SCOPE


async def get(session: AsyncSession, *, lock: bool = False, include_snapshot: bool = True) -> GoogleTasksConnection:
    query = select(GoogleTasksConnection).where(GoogleTasksConnection.owner_scope == OWNER_SCOPE)
    if lock:
        await session.execute(insert(GoogleTasksConnection).values(owner_scope=OWNER_SCOPE, revision=1, needs_reconnect=False)
                              .on_conflict_do_nothing(index_elements=["owner_scope"]))
        query = query.with_for_update().execution_options(populate_existing=True)
    if not include_snapshot:
        query = query.options(defer(GoogleTasksConnection.snapshot, raiseload=True))
    return (await session.execute(query)).scalar_one_or_none() or GoogleTasksConnection()


async def summary(session: AsyncSession) -> GoogleTasksConnection:
    query = select(GoogleTasksConnection).where(GoogleTasksConnection.owner_scope == OWNER_SCOPE).options(load_only(
        GoogleTasksConnection.binding_id, GoogleTasksConnection.revision, GoogleTasksConnection.needs_reconnect,
        GoogleTasksConnection.import_list_ids, GoogleTasksConnection.export_list_id, raiseload=True,
    ))
    return (await session.execute(query)).scalar_one_or_none() or GoogleTasksConnection()


def chat_scope(row: GoogleTasksConnection) -> dict:
    """Pin the selected lists and binding without copying provider text or credentials."""
    if not row.binding_id or row.needs_reconnect:
        return {}
    return {"binding_id": row.binding_id, "revision": row.revision, "list_ids": sorted(row.import_list_ids)}
