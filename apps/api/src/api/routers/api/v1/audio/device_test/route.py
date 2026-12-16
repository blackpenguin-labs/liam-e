"""The owner's device check validates recordings, serves a bundled speech sample, checks the
upload limit and runs an explicit synthetic model probe.

It is open whenever the bound owner's own browser session calls it (the parent audio guard); there
is no expiry. Recording and playback never call an audio model. Only the model probe does: it sends
the bundled synthetic recording to speech recognition and the fixed sample sentence to speech
synthesis with the app's own inference credential, exactly as the regular routes would. With a
configured streaming recognizer (:mod:`env.audio_realtime`) the recordings also run through a live
session as in voice mode, pause detection included, and the spoken samples are decoded as for live playback.

The results are stored in ``audio_settings`` and decide whether dictation, read-aloud and voice mode
on own servers can be turned on (:mod:`api.audio.capabilities`). The probe stores per capability the configured model,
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
from env.audio_realtime import env as realtime_env
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from api.audio import recording
from api.audio.capabilities import (
    MODEL_PATTERN,
    SPEECH_PROBE_LIMITS,
    TRANSCRIPTION_APP_LIMITS,
    LiveProbe,
    SpeechProbe,
    TranscriptionLimitsOut,
    TranscriptionProbe,
    UploadLimitCheck,
)
from api.audio.containers import MAX_BYTES, check_recording
from api.audio.errors import NO_STORE, audio_error
from api.audio.live_own import playable, recognize_recording
from api.audio.live_provider import LiveAudioError
from api.audio.provider import AudioProvider, get_audio_provider
from api.audio import server
from api.audio.server import valid_model
from api.audio.voices import SAMPLES

_LOG = logging.getLogger(__name__)
_WEBM: Literal["audio/webm;codecs=opus"] = "audio/webm;codecs=opus"
_MP3: Literal["audio/mpeg"] = "audio/mpeg"
_SAMPLE_TEXT = "Eine gelbe Ente schwimmt im Teich."
_SAMPLE_FILE = Path(recording.__file__).with_name("device-sample.mp3")
# The same synthetic utterance as the MP3 (Piper, voice `de_DE-thorsten-medium`, CC0; see NOTICE),
# encoded once to WebM/Opus with bit-exact FFmpeg flags.
_SAMPLE_RECORDING = _SAMPLE_FILE.with_suffix(".webm")
# The English counterpart (#298), synthesized with Flite (CMU US SLT) and transcoded the same way.
_SAMPLE_TEXT_EN = "A yellow duck swims in the pond."
_SAMPLE_RECORDING_EN = _SAMPLE_FILE.with_name("device-sample-en.webm")
_RECORDINGS: dict[str, tuple[Path, str]] = {"de": (_SAMPLE_RECORDING, _SAMPLE_TEXT), "en": (_SAMPLE_RECORDING_EN, _SAMPLE_TEXT_EN)}
Locale = Literal["de", "en"]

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
    # Whether the transcript matches the sample sentence (`_matches_sample`). The text itself is not returned.
    matches_sample: bool | None = None
    # Own speech server only (#298): the languages whose sample was recognized; none for Mistral.
    locales: list[Locale] | None = None


class SpeechCheckOut(InferenceCheckOut):
    audio_bytes: int | None = None
    # Own speech server only (#298): the languages whose voice produced speech; none for Mistral.
    locales: list[Locale] | None = None


class LiveCheckOut(InferenceCheckOut):
    matches_sample: bool | None = None
    # The languages whose sample was recognized in a live session.
    locales: list[Locale]
    # The languages whose speech sample live playback could decode.
    playable_locales: list[Locale]


class DeviceInferenceOut(BaseModel):
    checked_at: datetime
    stt: TranscriptionCheckOut
    tts: SpeechCheckOut
    # The own streaming recognizer behind voice mode; none with Mistral or while none is configured.
    live: LiveCheckOut | None = None
    # Whether the results were stored; false when the database could not take them.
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


def _own_server() -> bool:
    return server.provider_name() != "mistral"


def _matches_sample(text: str, expected: str) -> bool:
    """Whether the normalized transcript counts as the sample sentence.

    Mistral's check needs the exact words. On an own speech server one word may differ while the
    number of words stays the same: the samples are synthetic voices, and a recognizer that knows
    the language can still mishear one word ("schwingt" for "schwimmt"). A recognizer that does not
    know the language misses more than one.
    """
    heard, sample = _normalized(text).split(), _normalized(expected).split()
    if not _own_server():
        return heard == sample
    return len(heard) == len(sample) and sum(a != b for a, b in zip(heard, sample)) <= 1


async def _transcribe_sample(provider: AudioProvider, model: str, locale: Locale) -> TranscriptionCheckOut:
    path, expected = _RECORDINGS[locale]
    with path.open("rb") as fixture:
        # The production validator, so the deployed image's FFmpeg tools are part of the smoke.
        report = await run_in_threadpool(check_recording, "webm", fixture)
        fixture.seek(0)
        audio = fixture.read()
    if report["status"] != "accepted":
        return TranscriptionCheckOut(outcome="failed", code="recording_rejected", model=model, elapsed_ms=0)
    # Durations cover the provider call only.
    started = time.monotonic()
    try:
        text, reported_model = await provider.transcribe(audio, kind="webm", model=model, language=locale)
    except HTTPException as exc:
        return TranscriptionCheckOut(
            outcome="failed", code=_refusal_code(exc), model=model, elapsed_ms=_elapsed_ms(started),
        )
    return TranscriptionCheckOut(
        outcome="passed", model=model, elapsed_ms=_elapsed_ms(started), reported_model=reported_model,
        matches_sample=_matches_sample(text, expected),
    )


async def _check_transcription(provider: AudioProvider) -> TranscriptionCheckOut:
    model = env.audio_stt_model
    if not _valid_model(model):
        return TranscriptionCheckOut(outcome="failed", code="invalid_model_configuration", model=None, elapsed_ms=0)
    if not _own_server():
        return await _transcribe_sample(provider, model, "de")
    # An own recognizer may know one language only, so each language has its own sample (#298).
    checks = {locale: await _transcribe_sample(provider, model, locale) for locale in ("de", "en")}
    matched: list[Locale] = [locale for locale, check in checks.items() if check.matches_sample]
    passed = [check for check in checks.values() if check.outcome == "passed"]
    first = (passed or list(checks.values()))[0]
    return TranscriptionCheckOut(
        outcome="passed" if passed else "failed", code=None if passed else first.code, model=model,
        elapsed_ms=sum(check.elapsed_ms for check in checks.values()), reported_model=first.reported_model,
        matches_sample=bool(matched) if passed else None, locales=matched,
    )


async def _speak_sample(provider: AudioProvider, model: str, locale: Locale) -> tuple[SpeechCheckOut, bytes]:
    text = _SAMPLE_TEXT if locale == "de" else SAMPLES["en"]
    started = time.monotonic()
    try:
        audio = await provider.synthesize(text, model=model, limits=SPEECH_PROBE_LIMITS, locale=locale)
    except HTTPException as exc:
        return SpeechCheckOut(outcome="failed", code=_refusal_code(exc), model=model, elapsed_ms=_elapsed_ms(started)), b""
    return SpeechCheckOut(outcome="passed", model=model, elapsed_ms=_elapsed_ms(started), audio_bytes=len(audio)), audio


async def _check_speech(provider: AudioProvider) -> tuple[SpeechCheckOut, list[Locale]]:
    """The speech check, and the languages live playback could decode, which counts for voice mode only."""
    model = env.audio_tts_model
    if not _valid_model(model):
        return SpeechCheckOut(outcome="failed", code="invalid_model_configuration", model=None, elapsed_ms=0), []
    if not _own_server():
        return (await _speak_sample(provider, model, "de"))[0], []
    # Each configured language is checked with its own voice (#298); a server may have voices for
    # one language only (Kokoro has no German one).
    voices = server.default_voices()
    locales: list[Locale] = [locale for locale in ("de", "en") if voices[locale]] or ["de"]
    samples = {locale: await _speak_sample(provider, model, locale) for locale in locales}
    checks = {locale: check for locale, (check, _) in samples.items()}
    spoken: list[Locale] = [locale for locale, check in checks.items() if check.outcome == "passed"]
    first = checks[spoken[0]] if spoken else next(iter(checks.values()))
    return SpeechCheckOut(
        outcome="passed" if spoken else "failed", code=None if spoken else first.code, model=model,
        elapsed_ms=sum(check.elapsed_ms for check in checks.values()), audio_bytes=first.audio_bytes,
        locales=spoken,
    ), [locale for locale in spoken if _checks_live() and await playable(samples[locale][1])]


def _checks_live() -> bool:
    return _own_server() and server.live_voice_supported()


async def _check_live(playable_locales: list[Locale]) -> LiveCheckOut | None:
    if not _checks_live():
        return None
    started = time.monotonic()
    heard: dict[Locale, bool] = {}
    codes: list[str] = []
    for locale in ("de", "en"):
        path, expected = _RECORDINGS[locale]
        try:
            text = await recognize_recording(path.read_bytes(), locale)
        except TimeoutError:
            codes.append("audio_timeout")
        except (LiveAudioError, OSError):
            codes.append("audio_unavailable")
        else:
            if text:
                heard[locale] = _matches_sample(text, expected)
            else:
                codes.append("audio_empty")
    matched = [locale for locale, matches in heard.items() if matches]
    return LiveCheckOut(
        outcome="passed" if heard else "failed", code=None if heard else codes[0],
        model=realtime_env.audio_realtime_model, elapsed_ms=_elapsed_ms(started),
        matches_sample=bool(matched) if heard else None, locales=matched, playable_locales=playable_locales,
    )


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
        # Empty when an own server failed in every language, so the settings can name them.
        locales=tuple(check.locales) if check.locales is not None else None,
    )


def _speech_probe(check: SpeechCheckOut, checked_at: datetime) -> SpeechProbe | None:
    if check.model is None:
        return None
    passed = check.outcome == "passed"
    return SpeechProbe(
        model=check.model, checked_at=checked_at, outcome="passed" if passed else "failed",
        code=None if passed else check.code, formats=(_MP3,) if passed else (), app_limits=SPEECH_PROBE_LIMITS,
        server=_server(), locales=tuple(check.locales) if check.locales is not None else None,
    )


def _live_probe(check: LiveCheckOut, checked_at: datetime) -> LiveProbe:
    """Passed only for the languages whose sample was recognized, like the recognition check."""
    passed = bool(check.locales)
    return LiveProbe(
        model=check.model, checked_at=checked_at, outcome="passed" if passed else "failed",
        code=None if passed else check.code or "transcript_mismatch", server=server.realtime_fingerprint(),
        locales=tuple(check.locales), playable_locales=tuple(check.playable_locales),
    )


def _stored(probe: TranscriptionProbe | SpeechProbe | LiveProbe) -> dict:
    """The stored form; a probe against Mistral keeps its earlier shape without ``server`` and ``locales``."""
    stored = probe.model_dump(mode="json")
    for key in ("server", "locales"):
        if stored.get(key) is None:
            stored.pop(key, None)
    return stored


async def _store_probes(
    stt: TranscriptionCheckOut, tts: SpeechCheckOut, live: LiveCheckOut | None, checked_at: datetime,
) -> bool:
    try:
        stt_probe, tts_probe = _transcription_probe(stt, checked_at), _speech_probe(tts, checked_at)
        await audio_settings.record_probes(
            stt=_stored(stt_probe) if stt_probe else None,
            tts=_stored(tts_probe) if tts_probe else None,
            live=_stored(_live_probe(live, checked_at)) if live else None,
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
            tts, playable_locales = await _check_speech(provider)
            live = await _check_live(playable_locales)
    except (SQLAlchemyError, OSError):
        raise audio_error("audio_unavailable") from None
    checked_at = datetime.now(timezone.utc)
    # Stored after the transcription slot is released; the provider calls have already happened.
    stored = await _store_probes(stt, tts, live, checked_at)
    response.headers.update(NO_STORE)
    return DeviceInferenceOut(checked_at=checked_at, stt=stt, tts=tts, live=live, stored=stored)


@router.get(
    "/sample", operation_id="audio_device_test_sample", response_class=Response,
    responses={200: {"content": {"audio/mpeg": {"schema": {"type": "string", "format": "binary"}}}}},
)
def sample() -> Response:
    return Response(_SAMPLE_FILE.read_bytes(), media_type="audio/mpeg", headers=NO_STORE)
