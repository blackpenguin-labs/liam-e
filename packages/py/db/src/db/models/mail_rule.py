"""Versioned owner-defined mail classification rules.

Provider actions beyond read marks: ``trash`` moves to the provider trash, ``flag`` stars the mail,
``provider_folder`` moves to a named provider folder (Outlook, IMAP; the key is
``PROVIDER:`` + the provider's own folder id) and ``provider_label_id`` sets one Gmail label on a
Gmail OAuth account. A rule with a provider folder or label is bound to exactly one account
(``account_id``), because those destinations belong to that account. At most one moving action
(``archive``, ``trash``, ``provider_folder``) per rule; with several matching rules the first in
priority order decides where the mail moves. The durable action identity in ``mail_rule_action``
is the action kind, not the destination: changing the destination never re-runs an action for mail
the rule already handled.
"""

from datetime import datetime

from sqlalchemy import Column, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow

CONDITION_FIELDS = ("sender_address", "sender_domain", "subject_contains", "recipient")


def condition_values(value):
    """A legacy scalar is a single literal, even when it contains punctuation."""
    if isinstance(value, str):
        return [value] if value else []
    return value


def _list_field():
    return Field(default_factory=list, sa_column=Column(JSONB, nullable=False, server_default=text("'[]'::jsonb")))


class MailRule(SQLModel, table=True):
    __tablename__ = "mail_rule"

    id: str = Field(default_factory=new_id, primary_key=True)
    name: str
    account_id: str | None = None
    sender_address: list[str] = _list_field()
    sender_domain: list[str] = _list_field()
    subject_contains: list[str] = _list_field()
    recipient: list[str] = _list_field()
    except_sender_address: list[str] = _list_field()
    except_sender_domain: list[str] = _list_field()
    except_subject_contains: list[str] = _list_field()
    except_recipient: list[str] = _list_field()
    newsletter: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    folder_id: str | None = None
    label_ids: list[str] = _list_field()
    mark_read: bool = False
    mark_unread: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    archive: bool = False
    trash: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    flag: bool = Field(default=False, sa_column_kwargs={"server_default": "false"})
    provider_folder: str | None = None
    provider_folder_name: str = ""
    provider_label_id: str | None = None
    provider_label_name: str = ""
    position: int = 0
    is_active: bool = True
    version: int = 1
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
    updated_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())

    def model_post_init(self, context):
        # SQLModel table construction bypasses Pydantic validators.
        for key in CONDITION_FIELDS:
            value = getattr(self, key)
            if isinstance(value, str):
                setattr(self, key, condition_values(value))
