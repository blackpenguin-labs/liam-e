"""One durable receipt per owner action on an existing Google task."""

from sqlalchemy import JSON, Column, Index, text
from sqlmodel import Field, SQLModel


class GoogleTaskWrite(SQLModel, table=True):
    __tablename__ = "google_task_write"
    __table_args__ = (
        Index("uq_google_task_write_pending", "account_key", "list_id", "task_id", unique=True,
              postgresql_where=text("status IN ('running', 'unknown')")),
    )

    write_id: str = Field(primary_key=True)
    account_key: str
    list_id: str
    task_id: str
    request_hash: str
    expected_etag: str
    # A null target means deletion. Read-back compares a digest of all editable fields.
    target_hash: str | None
    status: str = "running"
    conflict: dict | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
