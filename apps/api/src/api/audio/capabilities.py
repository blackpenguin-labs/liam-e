"""Audio availability from the owner's switches and the device check's stored results.

Nothing here contacts Mistral. Dictation (speech recognition) and read-aloud (speech synthesis)
are available only while their switch is on and the device check's stored model probe passed for
the model configured right now; dictation also needs a stored upload-limit check for the current
application limits. A changed model or changed limits make the stored result count as not run.
Every stored result is validated on read, so a malformed one also counts as not run.

Voice mode needs no check with Mistral. On the owner's own servers it is available only in the app
languages that both the live transcription check and the speech check passed for, and whose speech
sample live playback could decode.

The switches and results live in ``audio_settings`` (:mod:`db.accessors.audio_settings`); the
device check writes the results (:mod:`api.routers.api.v1.audio.device_test.route`) and the owner
turns the switches on and off in the settings (:mod:`api.routers.api.v1.settings.audio.route`).
"""

from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from db.accessors import audio_settings
from db.models.audio_settings import AudioSettings
from env.audio import env
from env.audio_realtime import env as realtime_env
from sqlalchemy.exc import SQLAlchemyError
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    StringConstraints,
    ValidationError,
    model_validator,
)

from api.audio.containers import MAX_BYTES, MAX_SECONDS
from api.audio.errors import audio_error
from api.audio.server import (
    MODEL_PATTERN,
    AudioProviderName,
    fingerprint,
    live_voice_supported,
    own_server,
    provider_name,
    realtime_fingerprint,
    valid_model,
)

AudioModelId = Annotated[str, StringConstraints(pattern=MODEL_PATTERN)]
# A fixed refusal or outcome code, never provider text.
ProbeCode = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z_]{0,63}$")]
TranscriptionFormat = Literal["audio/webm;codecs=opus", "audio/mp4;codecs=mp4a.40.2"]
SpeechFormat = Literal["audio/mpeg"]
# The largest speech limits a stored speech probe may carry; the device check probes with them.
MAX_SPEECH_CHARACTERS, MAX_SPEECH_BYTES, MAX_SPEECH_SECONDS = 500, 1_000_000, 20


class TranscriptionLimitsOut(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    max_upload_bytes: int
    max_duration_seconds: int
    max_concurrent_requests: int


TRANSCRIPTION_APP_LIMITS = TranscriptionLimitsOut(
    max_upload_bytes=MAX_BYTES, max_duration_seconds=MAX_SECONDS, max_concurrent_requests=1,
)


class SpeechLimitsOut(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    max_input_characters: PositiveInt
    max_response_bytes: PositiveInt
    timeout_seconds: PositiveInt


SPEECH_PROBE_LIMITS = SpeechLimitsOut(
    max_input_characters=MAX_SPEECH_CHARACTERS, max_response_bytes=MAX_SPEECH_BYTES, timeout_seconds=MAX_SPEECH_SECONDS,
)


class _StoredProbe(BaseModel):
    """One stored model probe: models, time, outcome and a fixed code; never audio or text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: AudioModelId
    resolved_model: AudioModelId | None = None
    checked_at: AwareDatetime
    outcome: Literal["passed", "failed"]
    code: ProbeCode | None = None
    # The speech server it ran against (:func:`api.audio.server.fingerprint`); none means Mistral,
    # which is where every probe stored before #296 ran.
    server: Annotated[str, StringConstraints(max_length=300)] | None = None
    # The app languages the check passed for (#298); none means every language, which is how
    # Mistral probes and every probe stored before #298 count. Empty on a failed own-server check.
    locales: tuple[Literal["de", "en"], ...] | None = Field(default=None, max_length=2)


class TranscriptionProbe(_StoredProbe):
    formats: tuple[TranscriptionFormat, ...] = Field(default=(), max_length=2)
    app_limits: TranscriptionLimitsOut

    @model_validator(mode="after")
    def require_formats(self):
        if self.outcome == "passed" and not self.formats:
            raise ValueError("a passed transcription probe names its checked formats")
        return self


class SpeechProbe(_StoredProbe):
    formats: tuple[SpeechFormat, ...] = Field(default=(), max_length=1)
    app_limits: SpeechLimitsOut

    @model_validator(mode="after")
    def require_bounded_limits(self):
        limits = self.app_limits
        if (
            limits.max_input_characters > MAX_SPEECH_CHARACTERS or limits.max_response_bytes > MAX_SPEECH_BYTES
            or limits.timeout_seconds > MAX_SPEECH_SECONDS
        ):
            raise ValueError("speech limits must fit the application's bounded speech path")
        if self.outcome == "passed" and not self.formats:
            raise ValueError("a passed speech probe names its checked formats")
        return self


class LiveProbe(_StoredProbe):
    """The streaming recognizer's check; ``server`` is :func:`api.audio.server.realtime_fingerprint`."""

    # The languages whose spoken sample from the same device check decoded as live playback needs it.
    # Dictation and read-aloud do not depend on it: the browser plays their MP3 itself.
    playable_locales: tuple[Literal["de", "en"], ...] = Field(default=(), max_length=2)


class UploadLimitCheck(BaseModel):
    """A full upload of the application limit reached the app; stored only when it did."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    checked_at: AwareDatetime
    app_limits: TranscriptionLimitsOut


class ProbeOut(BaseModel):
    """The stored model probe as it counts for the model configured now."""

    status: Literal["not_run", "passed", "failed", "model_changed", "server_changed", "invalid_model_configuration"]
    # The configured model, omitted when it is not a valid Voxtral ID.
    model: str | None
    # The model of the stored probe, which differs from `model` after a model change.
    probed_model: str | None = None
    resolved_model: str | None = None
    checked_at: AwareDatetime | None = None
    code: str | None = None
    # The app languages the check passed for; none means it was not run per language.
    locales: tuple[Literal["de", "en"], ...] | None = None


class LiveProbeOut(ProbeOut):
    # The languages whose speech sample live playback could decode.
    playable_locales: tuple[Literal["de", "en"], ...] = ()


class UploadLimitOut(BaseModel):
    status: Literal["not_run", "passed", "limits_changed"]
    max_upload_bytes: int
    checked_at: AwareDatetime | None = None


class _CapabilityState(BaseModel):
    status: Literal["available", "unavailable", "unknown"]
    reason: Literal[
        "invalid_model_configuration", "switched_off", "probe_not_run", "probe_failed", "model_changed",
        "server_changed", "upload_limit_not_checked",
    ] | None
    model: str | None
    resolved_model: str | None = None
    checked_at: AwareDatetime | None = None
    # The app languages an available capability covers; none means every language (#307).
    locales: tuple[Literal["de", "en"], ...] | None = None


class TranscriptionCapabilityOut(_CapabilityState):
    formats: tuple[TranscriptionFormat, ...]
    app_limits: TranscriptionLimitsOut


class SpeechCapabilityOut(_CapabilityState):
    formats: tuple[SpeechFormat, ...]
    app_limits: SpeechLimitsOut | None


class AudioCapabilitiesOut(BaseModel):
    # The speech service recordings and texts go to, so notices can name exactly that one (#298).
    provider: AudioProviderName
    stt: TranscriptionCapabilityOut
    tts: SpeechCapabilityOut


def _stored[T: _StoredProbe | UploadLimitCheck](raw: Any, schema: type[T]) -> T | None:
    if not isinstance(raw, dict):
        return None
    try:
        stored = schema.model_validate(raw)
    except ValidationError:
        return None
    return stored if stored.checked_at <= datetime.now(timezone.utc) else None


def _probe[T: _StoredProbe](
    configured: str, raw: Any, schema: type[T], *, valid: bool, server: str,
) -> tuple[ProbeOut, T | None]:
    """The probe's state for ``configured`` and the stored probe when it passed for that model."""
    if not valid:
        return ProbeOut(status="invalid_model_configuration", model=None), None
    stored = _stored(raw, schema)
    if stored is None:
        return ProbeOut(status="not_run", model=configured), None
    details = {
        "model": configured, "probed_model": stored.model, "resolved_model": stored.resolved_model,
        "checked_at": stored.checked_at, "code": stored.code, "locales": stored.locales,
    }
    if stored.model != configured:
        return ProbeOut(status="model_changed", **details), None
    if (stored.server or "mistral") != server:
        return ProbeOut(status="server_changed", **details), None
    if stored.outcome != "passed":
        return ProbeOut(status="failed", **details), None
    return ProbeOut(status="passed", **details), stored


def transcription_probe(row: AudioSettings) -> tuple[ProbeOut, TranscriptionProbe | None]:
    model = env.audio_stt_model
    return _probe(model, row.stt_probe, TranscriptionProbe, valid=valid_model(model), server=fingerprint())


def speech_probe(row: AudioSettings) -> tuple[ProbeOut, SpeechProbe | None]:
    model = env.audio_tts_model
    return _probe(model, row.tts_probe, SpeechProbe, valid=valid_model(model), server=fingerprint())


def live_probe(row: AudioSettings) -> tuple[LiveProbeOut | None, LiveProbe | None]:
    """The streaming recognizer's check; nothing with Mistral or while the recognizer is not configured."""
    if not own_server() or not live_voice_supported():
        return None, None
    out, passed = _probe(realtime_env.audio_realtime_model, row.live_probe, LiveProbe, valid=True, server=realtime_fingerprint())
    stored = _stored(row.live_probe, LiveProbe)
    return LiveProbeOut(**out.model_dump(), playable_locales=stored.playable_locales if stored else ()), passed


def upload_limit(row: AudioSettings) -> UploadLimitOut:
    stored = _stored(row.upload_limit, UploadLimitCheck)
    if stored is None:
        return UploadLimitOut(status="not_run", max_upload_bytes=MAX_BYTES)
    status = "passed" if stored.app_limits == TRANSCRIPTION_APP_LIMITS else "limits_changed"
    return UploadLimitOut(status=status, max_upload_bytes=MAX_BYTES, checked_at=stored.checked_at)


def covers(probe: _StoredProbe, locale: str) -> bool:
    """Whether a passed check counts for ``locale``; a check without languages counts for all."""
    return probe.locales is None or locale in probe.locales


def dictation_ready(row: AudioSettings) -> bool:
    """Whether the stored checks allow dictation: the current model's probe and the upload limit passed."""
    return transcription_probe(row)[1] is not None and upload_limit(row).status == "passed"


def read_aloud_ready(row: AudioSettings) -> bool:
    """Whether the stored checks allow read-aloud: the current model's speech probe passed."""
    return speech_probe(row)[1] is not None


def voice_mode_covers(row: AudioSettings, locale: str) -> bool:
    """Whether the settings and stored checks allow a voice turn in ``locale``."""
    if not own_server():
        return live_voice_supported()
    live, speech = live_probe(row)[1], speech_probe(row)[1]
    if live is None or speech is None:
        return False
    return covers(live, locale) and covers(speech, locale) and locale in live.playable_locales


def voice_mode_ready(row: AudioSettings) -> bool:
    """Whether the settings and stored checks allow voice mode in at least one app language."""
    return any(voice_mode_covers(row, locale) for locale in ("de", "en"))


_PROBE_REASONS = {
    "not_run": "probe_not_run", "failed": "probe_failed", "model_changed": "model_changed", "server_changed": "server_changed",
    "invalid_model_configuration": "invalid_model_configuration",
}


def _capability(enabled: bool, probe: ProbeOut, stored: _StoredProbe | None, *, upload: UploadLimitOut | None = None) -> dict:
    details = {"model": probe.model, "resolved_model": probe.resolved_model, "checked_at": probe.checked_at}
    if not enabled:
        return {"status": "unavailable", "reason": "switched_off", **details}
    if stored is None:
        reason = _PROBE_REASONS[probe.status]
        return {"status": "unavailable" if reason == "probe_failed" else "unknown", "reason": reason, **details}
    if upload is not None and upload.status != "passed":
        return {"status": "unknown", "reason": "upload_limit_not_checked", **details}
    return {"status": "available", "reason": None, **details, "locales": stored.locales}


def capabilities_from(row: AudioSettings) -> AudioCapabilitiesOut:
    stt_probe, stt = transcription_probe(row)
    tts_probe, tts = speech_probe(row)
    stt_state = _capability(row.dictation, stt_probe, stt, upload=upload_limit(row))
    tts_state = _capability(row.read_aloud, tts_probe, tts)
    return AudioCapabilitiesOut(
        provider=provider_name(),
        stt=TranscriptionCapabilityOut(
            **stt_state,
            formats=stt.formats if stt and stt_state["status"] == "available" else (),
            app_limits=TRANSCRIPTION_APP_LIMITS,
        ),
        tts=SpeechCapabilityOut(
            **tts_state,
            formats=tts.formats if tts and tts_state["status"] == "available" else (),
            app_limits=tts.app_limits if tts and tts_state["status"] == "available" else None,
        ),
    )


async def current_settings() -> AudioSettings:
    """The switches and stored results; 503 ``audio_unavailable`` when they cannot be read."""
    try:
        return await audio_settings.state()
    except (SQLAlchemyError, OSError):
        raise audio_error("audio_unavailable") from None


async def audio_capabilities() -> AudioCapabilitiesOut:
    """The current availability; one read of the switches and stored results per call."""
    return capabilities_from(await current_settings())
