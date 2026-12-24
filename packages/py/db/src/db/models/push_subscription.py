"""One browser the owner subscribed to Web Push: where a stored notification is also sent.

``encrypted_payload`` holds the push endpoint, the browser's two keys and the VAPID public key the
browser subscribed with, Fernet-encrypted like a mail credential, so the table never shows where a
device is reached. ``endpoint_hash`` (SHA-256 of the endpoint) is the only plain trace of it: it is
unique, so subscribing the same browser again replaces its row. ``details`` is that device's choice
to show what a notification is about on its lock screen; the default is the generic text.
"""

from datetime import datetime

from sqlalchemy import Boolean, Column, UniqueConstraint, false
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow


class PushSubscription(SQLModel, table=True):
    __tablename__ = "push_subscription"
    __table_args__ = (UniqueConstraint("endpoint_hash", name="uq_push_subscription_endpoint_hash"),)

    id: str = Field(default_factory=new_id, primary_key=True)
    endpoint_hash: str
    encrypted_payload: str
    details: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
    updated_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
