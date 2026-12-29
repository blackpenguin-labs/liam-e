"""One in-app notification of the owner: something happened while they were not looking.

``params_json`` holds only IDs and counts, never mail text; the readable text is rendered from
current data when the list is read, so a removed mail or account shows a neutral entry. ``target``
is the in-app path the entry leads to. ``dedupe_key`` is unique, so a producer that reports the
same event twice stores it once. ``read_at`` and ``dismissed_at`` stay empty until the owner acts.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Column, Index, UniqueConstraint, text
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow


class Notification(SQLModel, table=True):
    __tablename__ = "notification"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_notification_dedupe_key"),
        Index("ix_notification_created", "created_at", "id"),
    )

    id: str = Field(default_factory=new_id, primary_key=True)
    kind: str
    params_json: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False, server_default=text("'{}'")))
    target: str
    dedupe_key: str
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
    read_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    dismissed_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
