"""Durable Google Tasks create intents, with at most one live or effective intent per occurrence."""

from datetime import datetime

from sqlalchemy import Index, text
from sqlmodel import Field, SQLModel

from db.models._common import utc_datetime_column, utcnow


class GoogleTaskExport(SQLModel, table=True):
    __tablename__ = "google_task_export"
    __table_args__ = (
        Index("uq_google_task_export_active", "account_key", "list_id", "occurrence_id", unique=True,
              postgresql_where=text("status NOT IN ('failed', 'not_applied')")),
        Index("uq_google_task_export_attempt", "account_key", "list_id", "occurrence_id", "attempt", unique=True),
    )

    write_id: str = Field(primary_key=True)
    account_key: str
    list_id: str
    occurrence_id: str
    occurrence_version: int
    series_version: int
    attempt: int = Field(default=1, sa_column_kwargs={"server_default": text("1")})
    title: str
    due: str
    provider_task_id: str | None = None
    status: str = "running"
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
