"""The installation owner's default task access for new chat conversations.

One row per installation, keyed by the fixed server-side ``OWNER_SCOPE`` like the other
singletons. A missing row means no task access and Google Tasks off. The row is only a default
that the browser sends with the first turn of a new conversation: the turn's own scope is stored
in ``chat_context`` and checked there, so changing this row never changes an existing conversation.
"""
from sqlalchemy import Boolean, Column, String, false
from sqlmodel import Field, SQLModel

from db.models.prompt_template import OWNER_SCOPE


class ChatTaskSettings(SQLModel, table=True):
    __tablename__ = "chat_task_settings"

    owner_scope: str = Field(default=OWNER_SCOPE, primary_key=True)
    # none | all | unlinked | account. A conversation focused on one mail account narrows it.
    task_source: str = Field(default="none", sa_column=Column(String, nullable=False, server_default="none"))
    # Keep the choice visible if the account goes away; new conversations then start without tasks.
    task_source_account_id: str | None = None
    google_tasks_enabled: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    version: int = 1
