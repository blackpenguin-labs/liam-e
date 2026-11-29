"""The owner's Google Tasks binding, selected lists and last complete snapshot."""

from datetime import datetime

from sqlalchemy import JSON, Column, text
from sqlmodel import Field, SQLModel

from db.models._common import utc_datetime_column
from db.models.prompt_template import OWNER_SCOPE


class GoogleTasksConnection(SQLModel, table=True):
    __tablename__ = "google_tasks_connection"

    owner_scope: str = Field(default=OWNER_SCOPE, primary_key=True)
    revision: int = 1
    subject: str | None = None
    binding_id: str | None = None
    encrypted_grant: str | None = None
    needs_reconnect: bool = False
    export_list_id: str | None = None
    export_list_title: str | None = None
    import_list_ids: list[str] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False, server_default=text("'[]'::json")),
    )
    snapshot: dict = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, server_default=text("'{}'::json")),
    )
    refreshed_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
