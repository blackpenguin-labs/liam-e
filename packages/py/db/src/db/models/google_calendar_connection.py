"""The owner's own Google Calendar OAuth grant for the self-hosted profile (#259).

Studio reads and writes Google calendars through its connector; self-hosted, this single row holds
the Fernet-encrypted grant instead. Calendars themselves stay in ``calendar_source``.
"""

from sqlmodel import Field, SQLModel

from db.models.prompt_template import OWNER_SCOPE


class GoogleCalendarConnection(SQLModel, table=True):
    __tablename__ = "google_calendar_connection"

    owner_scope: str = Field(default=OWNER_SCOPE, primary_key=True)
    revision: int = 1
    subject: str | None = None
    encrypted_grant: str | None = None
    needs_reconnect: bool = False
