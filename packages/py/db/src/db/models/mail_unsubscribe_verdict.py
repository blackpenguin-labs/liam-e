"""Expiring one-click verification results for newsletter displays."""

from datetime import datetime

from sqlmodel import Field, SQLModel

from db.models._common import utc_datetime_column


class MailUnsubscribeVerdict(SQLModel, table=True):
    __tablename__ = "mail_unsubscribe_verdict"

    message_id: str = Field(primary_key=True)
    account_id: str = Field(index=True)
    fingerprint: str = Field(max_length=64)
    rule_version: int
    passed: bool
    checked_at: datetime = Field(sa_column=utc_datetime_column(nullable=False))
    expires_at: datetime = Field(sa_column=utc_datetime_column(nullable=False))
