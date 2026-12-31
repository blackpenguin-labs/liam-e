"""Model-generated classification for one indexed message."""

from datetime import datetime

from sqlalchemy import Index, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import Field, SQLModel

from db.models._common import utc_datetime_column, utcnow


class MailClassification(SQLModel, table=True):
    __tablename__ = "mail_classification"
    __table_args__ = (Index("ix_mail_classification_tags", "tags", postgresql_using="gin"),)

    message_id: str = Field(primary_key=True)
    category: str = Field(index=True)
    tags: list[str] = Field(sa_type=ARRAY(String))
    model: str
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
