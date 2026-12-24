"""Which kinds of notification the owner turned on, and the owner's time zone for the daily summary.

One row for the installation. A kind is off while its ``*_since`` stays empty. Turning a kind on
stores that moment; a producer reports only what happened after it, so switching a kind on never
floods the list with old mail or old tasks. ``timezone`` is the owner's IANA zone as the browser
reported it, used to find the local day of the task summary. ``version`` guards against lost updates
from two devices.
"""

from datetime import datetime

from sqlmodel import Field, SQLModel

from db.models._common import utc_datetime_column
from db.models.prompt_template import OWNER_SCOPE


class NotificationSettings(SQLModel, table=True):
    __tablename__ = "notification_settings"

    owner_scope: str = Field(default=OWNER_SCOPE, primary_key=True)
    important_mail_since: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    due_tasks_since: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    timezone: str | None = None
    version: int = 1
