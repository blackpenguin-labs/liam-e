"""An undoable action and its previous message state."""

from datetime import datetime

from sqlalchemy import Boolean, Column
from sqlalchemy.sql import false
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow


class MailAction(SQLModel, table=True):
    __tablename__ = "mail_action"

    id: str = Field(default_factory=new_id, primary_key=True)
    message_id: str = Field(index=True)
    account_id: str
    kind: str
    previous_json: str
    # Kept outside the state snapshot so older API instances can still undo this move.
    inbox_source_uid: str | None = None
    imap_source_uidvalidity: str | None = None
    # A move is recorded before its provider write and settled by the index commit; sync reconciles
    # only these records, never the records of finished moves. `move_source_uid` names the source row.
    pending_move: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    move_source_uid: str | None = None
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
    undone_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
