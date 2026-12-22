"""One confirmed unsubscribe per account and sender. Never store the route here."""

from datetime import datetime

from sqlalchemy import Index
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow


class MailUnsubscribeAttempt(SQLModel, table=True):
    __tablename__ = "mail_unsubscribe_attempt"
    __table_args__ = (Index("ix_mail_unsubscribe_sender", "account_id", "sender_address", "attempted_at"),)

    id: str = Field(default_factory=new_id, primary_key=True)
    account_id: str
    sender_address: str
    method: str
    attempted_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
    outcome: str = "pending"
    completed_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
