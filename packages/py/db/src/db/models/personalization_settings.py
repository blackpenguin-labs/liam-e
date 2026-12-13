"""Independent server-owned opt-ins and the latest suggestion activation boundary.

``preferences_recipient`` and ``suggestion_recipient`` name the model recipient the owner was shown
when turning each opt-in on (``api.llm.model_recipient()``). An opt-in counts only while its
recipient is still the configured one; a changed recipient needs the opt-in turned on again.

The recipient columns are the grants (None = off). ``use_preferences`` and ``suggest_preferences``
are legacy flags that stay false: the code before the recipient binding reads them alone, with
whatever endpoint it is configured for. A database trigger keeps them false and ends every grant
when such older code writes the row during a rolling upgrade (migration 41d0babf1b41).
"""
from datetime import datetime
from db.models._common import utc_datetime_column
from sqlmodel import Field, SQLModel
from db.models.prompt_template import OWNER_SCOPE


class PersonalizationSettings(SQLModel, table=True):
    __tablename__ = 'personalization_settings'
    owner_scope: str = Field(default=OWNER_SCOPE, primary_key=True)
    use_preferences: bool = False
    suggest_preferences: bool = False
    version: int = 1
    suggestion_activation: str | None = None
    suggestion_activated_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    preferences_recipient: str | None = None
    suggestion_recipient: str | None = None
