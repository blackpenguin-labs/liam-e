"""In-memory stand-in for ``db.accessors.audio_settings``; installed for every API test.

It reproduces the accessor's observable behaviour (no row means all off, free turn-off that always
advances the revision, compare-and-swap turn-on with ``ready`` checked on the current row, result
writes that keep switches and revision). The live contracts are in
``packages/py/db/tests/test_audio_settings_pg.py``.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from db.accessors import audio_settings
from db.models.audio_settings import AudioSettings

CHANGED = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
CHECKED_AT = "2026-01-01T10:00:00Z"
STT_MODEL = "voxtral-mini-transcribe-3"
TTS_MODEL = "voxtral-mini-tts-3-0"
STT_LIMITS = {"max_upload_bytes": 10_485_760, "max_duration_seconds": 120, "max_concurrent_requests": 1}
TTS_LIMITS = {"max_input_characters": 500, "max_response_bytes": 1_000_000, "timeout_seconds": 20}


def stt_probe(model: str = STT_MODEL, *, outcome: str = "passed", **values: Any) -> dict[str, Any]:
    passed = outcome == "passed"
    return {
        "model": model, "resolved_model": None, "checked_at": CHECKED_AT, "outcome": outcome,
        "code": None if passed else "audio_unavailable", "formats": ["audio/webm;codecs=opus"] if passed else [],
        "app_limits": STT_LIMITS, **values,
    }


def tts_probe(model: str = TTS_MODEL, *, outcome: str = "passed", **values: Any) -> dict[str, Any]:
    passed = outcome == "passed"
    return {
        "model": model, "resolved_model": None, "checked_at": CHECKED_AT, "outcome": outcome,
        "code": None if passed else "audio_unavailable", "formats": ["audio/mpeg"] if passed else [],
        "app_limits": TTS_LIMITS, **values,
    }


def upload_check(**values: Any) -> dict[str, Any]:
    return {"checked_at": CHECKED_AT, "app_limits": STT_LIMITS, **values}


class AudioStore:
    def __init__(self, monkeypatch=None):
        self.row: AudioSettings | None = None
        self.failure: Exception | None = None
        if monkeypatch is not None:
            for name in ("state", "is_enabled", "disable", "enable", "record_probes", "record_upload_limit"):
                monkeypatch.setattr(audio_settings, name, getattr(self, name))

    def _check(self) -> None:
        if self.failure is not None:
            raise self.failure

    def _current(self, **update: Any) -> AudioSettings:
        return AudioSettings(**{**(self.row or AudioSettings()).model_dump(), **update})

    def put(self, **values: Any) -> AudioSettings:
        """Set stored columns directly, as a test arrangement."""
        self.row = self._current(**values)
        return self.row

    def passed(self, *, on: tuple[str, ...] = ("voice_mode", "dictation", "read_aloud"), **values: Any) -> AudioSettings:
        """Every check passed for the default models and the given switches on."""
        stored = {"stt_probe": stt_probe(), "tts_probe": tts_probe(), "upload_limit": upload_check()}
        return self.put(**(stored | {feature: True for feature in on} | values))

    async def state(self) -> AudioSettings:
        self._check()
        return self._current()

    async def is_enabled(self, feature: str) -> bool:
        self._check()
        if feature not in audio_settings.FEATURES:
            raise ValueError("unknown audio feature")
        return bool(self.row and getattr(self.row, feature))

    async def disable(self, feature: str) -> AudioSettings:
        self._check()
        if feature not in audio_settings.FEATURES:
            raise ValueError("unknown audio feature")
        current = self._current()
        changed_at = CHANGED if getattr(current, feature) else current.changed_at
        self.row = self._current(**{feature: False, "revision": current.revision + 1, "changed_at": changed_at})
        return self._current()

    async def enable(self, feature: str, expected_revision: int, ready: Callable[[AudioSettings], bool]) -> AudioSettings:
        self._check()
        if feature not in audio_settings.FEATURES:
            raise ValueError("unknown audio feature")
        current = self._current()
        if current.revision != expected_revision:
            raise audio_settings.StaleRevision(expected_revision)
        if not ready(current):
            raise audio_settings.NotReady(feature)
        if not getattr(current, feature):
            current = self._current(**{feature: True, "revision": current.revision + 1, "changed_at": CHANGED})
        self.row = current
        return self._current()

    async def record_probes(
        self, *, stt: dict[str, Any] | None, tts: dict[str, Any] | None, live: dict[str, Any] | None = None,
    ) -> AudioSettings:
        self._check()
        self.row = self._current(stt_probe=stt, tts_probe=tts, live_probe=live)
        return self._current()

    async def record_upload_limit(self, result: dict[str, Any]) -> AudioSettings:
        self._check()
        self.row = self._current(upload_limit=result)
        return self._current()
