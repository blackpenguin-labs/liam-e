"""The owner's standing approvals: action kinds the chat may execute without a click.

One row per installation, keyed by the fixed server-side ``OWNER_SCOPE`` like the other
singletons. A missing row means no kind is approved: the migration creates no row, and nothing
creates one on read. ``kinds`` lists the approved proposal kinds; which kinds may be approved at
all is decided by the API (``api.mail.proposals.APPROVABLE_KINDS``), on writing and again on every
execution, so a stored kind outside that set never takes effect. ``revision`` increases with every
turn-on and with every turn-off, even when the kind was already off, and guards turning a kind on
against a stale page or a confirmation that a later turn-off overtook. ``changed_at`` records the
last change of ``kinds``. The row stores no identity, reason or request data.
"""

from datetime import datetime

from sqlalchemy import JSON, Column, text
from sqlmodel import Field, SQLModel

from db.models._common import utc_datetime_column
from db.models.prompt_template import OWNER_SCOPE


class ChatApproval(SQLModel, table=True):
    __tablename__ = "chat_approval"

    owner_scope: str = Field(default=OWNER_SCOPE, primary_key=True)
    kinds: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default=text("'[]'::json")))
    revision: int = 1
    changed_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
