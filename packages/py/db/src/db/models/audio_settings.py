"""The owner's audio switches and the stored results of the audio device check.

One row per installation, keyed by the fixed server-side ``OWNER_SCOPE`` like the other
singletons. A missing row means every switch is off and no check has run: the migration creates no
row, and nothing creates one on read.

``voice_mode``, ``dictation`` and ``read_aloud`` are the three switches. ``revision`` increases with
every turn-on and with every turn-off, even when the switch was already off, and guards turning a
switch on against a stale page or a confirmation that a later turn-off overtook. ``changed_at``
records the last change of a switch.

``stt_probe``, ``tts_probe`` and ``upload_limit`` hold the last result of the device check's model
probe for speech recognition and speech synthesis and of its upload-limit check: models, time,
outcome, a fixed failure code, formats and limits. They never hold audio, transcript text or
request data, and writing them leaves ``revision`` unchanged. The API validates them on every read
(``api.audio.capabilities``), so a malformed value counts as a check that has not run. ``live_probe``
is the same for the streaming recognizer behind voice mode on the owner's own servers.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, Column, false
from sqlmodel import Field, SQLModel

from db.models._common import utc_datetime_column
from db.models.prompt_template import OWNER_SCOPE


class AudioSettings(SQLModel, table=True):
    __tablename__ = "audio_settings"

    owner_scope: str = Field(default=OWNER_SCOPE, primary_key=True)
    voice_mode: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    dictation: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    read_aloud: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    revision: int = 1
    changed_at: datetime | None = Field(default=None, sa_column=utc_datetime_column(nullable=True))
    stt_probe: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    tts_probe: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    live_probe: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    upload_limit: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
