"""One browser-uploaded file of an open send proposal.

A row lives only until its proposal card is confirmed or cancelled (``api.mail.proposals`` deletes
it then); it is never a mail store. ``content`` holds the raw bytes the owner picked in the browser,
bounded by ``MAIL_ATTACHMENT_*`` limits, so a confirmed send can attach them without a second
upload. Nothing here is ever sent to a provider on its own.
"""

from datetime import datetime

from sqlalchemy import Column, LargeBinary
from sqlmodel import Field, SQLModel

from db.models._common import new_id, utc_datetime_column, utcnow


class MailDraftAttachment(SQLModel, table=True):
    __tablename__ = "mail_draft_attachment"

    id: str = Field(default_factory=new_id, primary_key=True)
    proposal_id: str = Field(index=True)
    name: str
    content_type: str = ""
    size: int = 0
    content: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    created_at: datetime = Field(default_factory=utcnow, sa_column=utc_datetime_column())
