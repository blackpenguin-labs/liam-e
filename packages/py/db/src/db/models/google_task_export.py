"""One durable Google Tasks create intent per account, list and local occurrence."""

from datetime import datetime

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel

from db.models._common import utc_datetime_column, utcnow


class GoogleTaskExport(SQLModel, table=True):
    __tablename__ = "google_task_export"
    __table_args__ = (
        UniqueConstraint("account_key", "list_id", "occurrence_id", name="uq_google_task_export_occurrence"),
    )

    write_id: str = Field(primary_key=True)
    account_key: str
    list_id: str
    occurrence_id: str
    occurrence_version: int
    series_version: int
    title: str
    due: str
    provider_task_id: str | None = None
    status: str = "running"
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
