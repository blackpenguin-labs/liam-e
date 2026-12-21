"""Revision-checked default task access for new chat conversations, shared across devices."""
from sqlalchemy.dialects.postgresql import insert

from db.accessors import chat_settings
from db.accessors.prompt_template import StaleVersion
from db.engine import get_session_maker
from db.models.chat_task_settings import ChatTaskSettings
from db.models.prompt_template import OWNER_SCOPE


class AccountNotAvailable(ValueError):
    pass


async def get() -> ChatTaskSettings:
    async with get_session_maker()() as session:
        return await session.get(ChatTaskSettings, OWNER_SCOPE) or ChatTaskSettings()


async def update(
    expected_version: int, task_source: str, task_source_account_id: str | None, google_tasks_enabled: bool
) -> ChatTaskSettings:
    async with get_session_maker().begin() as session:
        await session.execute(insert(ChatTaskSettings).values(**ChatTaskSettings().model_dump()).on_conflict_do_nothing())
        row = await session.get(ChatTaskSettings, OWNER_SCOPE, with_for_update=True)
        if row.version != expected_version:
            raise StaleVersion
        if task_source_account_id is not None:
            # The same accounts a turn may name: active and granted to the chat.
            grants = await chat_settings.in_session(session)
            if task_source_account_id not in await chat_settings.active_ids(session, grants.account_ids):
                raise AccountNotAvailable
        values = (task_source, task_source_account_id, google_tasks_enabled)
        if (row.task_source, row.task_source_account_id, row.google_tasks_enabled) != values:
            row.task_source, row.task_source_account_id, row.google_tasks_enabled = values
            row.version += 1
        return row
