"""The owner's device check validates recordings, serves a bundled speech sample, checks the
upload limit and runs an explicit synthetic model probe.

It is open whenever the bound owner's own browser session calls it (the parent audio guard); there
is no expiry. Recording and playback never call an audio model. Only the model probe does: it sends
the bundled synthetic recording to speech recognition and the fixed sample sentence to speech
synthesis with the app's own inference credential, exactly as the regular routes would.

The results are stored in ``audio_settings`` and decide whether dictation and read-aloud can be
turned on (:mod:`api.audio.capabilities`). The probe stores per capability the configured model,
the reported model, the time, the outcome, a fixed failure code, the checked format and the limits;
a recording upload whose file reached the app with the full upload limit stores a passed
upload-limit check. Nothing stored contains transcript text or audio, and the check never changes
chat history or a switch.
"""

import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from db.accessors import audio_settings
from env.audio import env
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from api.audio import recording
from api.audio.capabilities import (
    MODEL_PATTERN,
    SPEECH_PROBE_LIMITS,
    TRANSCRIPTION_APP_LIMITS,
    SpeechProbe,
    TranscriptionLimitsOut,
    TranscriptionProbe,
    UploadLimitCheck,
)
from api.audio.containers import MAX_BYTES, check_recording
from api.audio.errors import NO_STORE, audio_error
from api.audio.provider import AudioProvider, get_audio_provider
from api.audio import server
from api.audio.server import valid_model
from api.audio.voices import SAMPLES

_LOG = logging.getLogger(__name__)
_WEBM: Literal["audio/webm;codecs=opus"] = "audio/webm;codecs=opus"
_MP3: Literal["audio/mpeg"] = "audio/mpeg"
_SAMPLE_TEXT = "Eine gelbe Ente schwimmt im Teich."
_SAMPLE_FILE = Path(recording.__file__).with_name("device-sample.mp3")
# The same eSpeak NG utterance as the MP3, transcoded once to WebM/Opus with bit-exact FFmpeg flags.
_SAMPLE_RECORDING = _SAMPLE_FILE.with_suffix(".webm")

router = APIRouter()


class DeviceTestOut(BaseModel):
    sample_text: str
    format: Literal["audio/webm;codecs=opus"]
    app_limits: TranscriptionLimitsOut


class DeviceRecordingOut(BaseModel):
    request_id: UUID
    text: str


class InferenceCheckOut(BaseModel):
    outcome: Literal["passed", "failed"]
    # A fixed refusal code (`audio_*`), `invalid_model_configuration` or `recording_rejected`.
    code: str | None = None
    # The configured model ID, omitted when it is not a valid Voxtral ID.
    model: str | None
    # Duration of the provider call; 0 when the check stopped before calling the provider.
    elapsed_ms: int


class TranscriptionCheckOut(InferenceCheckOut):
    reported_model: str | None = None
    # Whether the normalized transcript equals the sample sentence. The text itself is not returned.
    matches_sample: bool | None = None


class SpeechCheckOut(InferenceCheckOut):
    audio_bytes: int | None = None


class DeviceInferenceOut(BaseModel):
    checked_at: datetime
    stt: TranscriptionCheckOut
    tts: SpeechCheckOut
    # Whether both results were stored; false when the database could not take them.
    stored: bool


def _normalized(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())


def _elapsed_ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def _refusal_code(exc: HTTPException) -> str:
    detail = exc.detail
    return detail["code"] if isinstance(detail, dict) and isinstance(detail.get("code"), str) else "audio_unavailable"


def _valid_model(model: str) -> bool:
    return valid_model(model)


async def _check_transcription(provider: AudioProvider) -> TranscriptionCheckOut:
    model = env.audio_stt_model
    if not _valid_model(model):
        return TranscriptionCheckOut(outcome="failed", code="invalid_model_configuration", model=None, elapsed_ms=0)
    with _SAMPLE_RECORDING.open("rb") as fixture:
        # The production validator, so the deployed image's FFmpeg tools are part of the smoke.
        report = await run_in_threadpool(check_recording, "webm", fixture)
        fixture.seek(0)
        audio = fixture.read()
    if report["status"] != "accepted":
        return TranscriptionCheckOut(outcome="failed", code="recording_rejected", model=model, elapsed_ms=0)
    # Durations cover the provider call only.
    started = time.monotonic()
    try:
        text, reported_model = await provider.transcribe(audio, kind="webm", model=model, language="de")
    except HTTPException as exc:
        return TranscriptionCheckOut(
            outcome="failed", code=_refusal_code(exc), model=model, elapsed_ms=_elapsed_ms(started),
        )
    return TranscriptionCheckOut(
        outcome="passed", model=model, elapsed_ms=_elapsed_ms(started), reported_model=reported_model,
        matches_sample=_normalized(text) == _normalized(_SAMPLE_TEXT),
    )


async def _check_speech(provider: AudioProvider) -> SpeechCheckOut:
    model = env.audio_tts_model
    if not _valid_model(model):
        return SpeechCheckOut(outcome="failed", code="invalid_model_configuration", model=None, elapsed_ms=0)
    # A speech server may have voices for one language only (Kokoro has no German one): probe the
    # first language with a configured voice, German if both are (#296).
    locale = "de" if server.default_voices()["de"] or not server.default_voices()["en"] else "en"
    text = _SAMPLE_TEXT if locale == "de" else SAMPLES["en"]
    started = time.monotonic()
    try:
        audio = await provider.synthesize(text, model=model, limits=SPEECH_PROBE_LIMITS, locale=locale)
    except HTTPException as exc:
        return SpeechCheckOut(outcome="failed", code=_refusal_code(exc), model=model, elapsed_ms=_elapsed_ms(started))
    return SpeechCheckOut(outcome="passed", model=model, elapsed_ms=_elapsed_ms(started), audio_bytes=len(audio))


def _server() -> str | None:
    fingerprint = server.fingerprint()
    return None if fingerprint == "mistral" else fingerprint


def _transcription_probe(check: TranscriptionCheckOut, checked_at: datetime) -> TranscriptionProbe | None:
    """The stored form of one recognition check: passed only when the transcript matched the sample."""
    if check.model is None:
        return None
    passed = check.outcome == "passed" and check.matches_sample is True
    reported = check.reported_model
    return TranscriptionProbe(
        model=check.model,
        resolved_model=reported if reported and re.fullmatch(MODEL_PATTERN, reported) else None,
        checked_at=checked_at,
        outcome="passed" if passed else "failed",
        code=None if passed else check.code or "transcript_mismatch",
        formats=(_WEBM,) if passed else (),
        app_limits=TRANSCRIPTION_APP_LIMITS,
        server=_server(),
    )


def _speech_probe(check: SpeechCheckOut, checked_at: datetime) -> SpeechProbe | None:
    if check.model is None:
        return None
    passed = check.outcome == "passed"
    return SpeechProbe(
        model=check.model, checked_at=checked_at, outcome="passed" if passed else "failed",
        code=None if passed else check.code, formats=(_MP3,) if passed else (), app_limits=SPEECH_PROBE_LIMITS,
        server=_server(),
    )


def _stored(probe: TranscriptionProbe | SpeechProbe) -> dict:
    """The stored form; a probe against Mistral keeps its earlier shape without ``server``."""
    stored = probe.model_dump(mode="json")
    if stored.get("server") is None:
        stored.pop("server", None)
    return stored


async def _store_probes(stt: TranscriptionCheckOut, tts: SpeechCheckOut, checked_at: datetime) -> bool:
    try:
        stt_probe, tts_probe = _transcription_probe(stt, checked_at), _speech_probe(tts, checked_at)
        await audio_settings.record_probes(
            stt=_stored(stt_probe) if stt_probe else None,
            tts=_stored(tts_probe) if tts_probe else None,
        )
    except (SQLAlchemyError, OSError, ValidationError):
        _LOG.warning("audio_device_test probe=not_stored")
        return False
    return True


async def _upload_received(size: int) -> None:
    """Store a passed upload-limit check once a file of the full limit got through to the app."""
    if size < MAX_BYTES:
        return
    check = UploadLimitCheck(checked_at=datetime.now(timezone.utc), app_limits=TRANSCRIPTION_APP_LIMITS)
    try:
        await audio_settings.record_upload_limit(check.model_dump(mode="json"))
    except (SQLAlchemyError, OSError):
        _LOG.warning("audio_device_test upload_limit=not_stored")


@router.get("", operation_id="audio_device_test_get")
async def status(response: Response) -> DeviceTestOut:
    response.headers.update(NO_STORE)
    return DeviceTestOut(sample_text=_SAMPLE_TEXT, format=_WEBM, app_limits=TRANSCRIPTION_APP_LIMITS)


@router.post(
    "/recording", operation_id="audio_device_test_record",
    openapi_extra={"requestBody": recording.RECORDING_REQUEST_BODY},
)
async def validate(
    request: Request, response: Response,
    slot: Annotated[recording.Slot, Depends(recording.get_transcription_slot)],
) -> DeviceRecordingOut:
    try:
        async with slot() as acquired:
            if not acquired:
                raise audio_error("audio_rate_limited")
            async with recording.validated_recording(request, (_WEBM,), received=_upload_received) as (_, _, request_id, _):
                response.headers.update(NO_STORE)
                return DeviceRecordingOut(request_id=request_id, text=_SAMPLE_TEXT)
    except (SQLAlchemyError, OSError):
        raise audio_error("audio_unavailable") from None


@router.post(
    "/inference", operation_id="audio_device_test_inference",
    summary="Run the synthetic speech recognition and speech synthesis probe once and store its results",
    responses={
        401: {"description": "Owner access or browser origin could not be verified"},
        429: {"description": "Another audio request holds the transcription slot"},
        503: {"description": "The transcription slot is unavailable"},
    },
)
async def inference(
    response: Response,
    provider: Annotated[AudioProvider, Depends(get_audio_provider)],
    slot: Annotated[recording.Slot, Depends(recording.get_transcription_slot)],
) -> DeviceInferenceOut:
    try:
        async with slot() as acquired:
            if not acquired:
                raise audio_error("audio_rate_limited")
            # One after the other, so each duration measures one provider call. A failure of one
            # capability is reported and never stops the other.
            stt = await _check_transcription(provider)
            tts = await _check_speech(provider)
    except (SQLAlchemyError, OSError):
        raise audio_error("audio_unavailable") from None
    checked_at = datetime.now(timezone.utc)
    # Stored after the transcription slot is released; the provider calls have already happened.
    stored = await _store_probes(stt, tts, checked_at)
    response.headers.update(NO_STORE)
    return DeviceInferenceOut(checked_at=checked_at, stt=stt, tts=tts, stored=stored)


@router.get(
    "/sample", operation_id="audio_device_test_sample", response_class=Response,
    responses={200: {"content": {"audio/mpeg": {"schema": {"type": "string", "format": "binary"}}}}},
)
def sample() -> Response:
    return Response(_SAMPLE_FILE.read_bytes(), media_type="audio/mpeg", headers=NO_STORE)
