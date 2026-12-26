"""The owner's audio switches: voice mode, dictation and read-aloud (#228).

They replace the Studio variables that used to open audio for a limited time. Browser-only.
Reading passes the ``/api/v1`` caller gate like any browser read (:mod:`api.mcp.exposure`).

Turning a switch off needs nothing beyond the gateway, like ``agent_access_disable``: it passes the
caller gate for every caller, takes no revision, makes no identity lookup and always succeeds. It
always advances the revision, also when the switch is already off, so a turn-on confirmed earlier,
for example in another tab, fails as stale instead of reopening the switch.

Turning a switch on needs the bound owner's own browser session (:mod:`api.owner_access`: no
workspace key, the bound origin, the matching Studio identity) and the current revision. While the
Users API gives no answer, it answers 503 ``caller_identity_unavailable``, never a pass. Dictation
and read-aloud also need the device check's stored results for the models configured now
(:mod:`api.audio.capabilities`). Voice mode needs none with Mistral. On the owner's own servers it
needs the streaming recognizer's settings, otherwise turning it on answers 409
``audio_voice_mode_unsupported``, and a passed live transcription and speech check in a common
language. The audio routes read the switches on every request, so a change applies to the next
request. Every answer is ``Cache-Control: no-store``.
"""

from collections.abc import Callable
from datetime import datetime
import logging
from typing import Annotated

from db.accessors import audio_settings
from db.accessors.audio_settings import AudioFeature
from db.models.audio_settings import AudioSettings
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from api.audio.server import live_voice_supported
from api.audio.capabilities import (
    LiveProbeOut,
    ProbeOut,
    UploadLimitOut,
    dictation_ready,
    live_probe,
    read_aloud_ready,
    speech_probe,
    transcription_probe,
    upload_limit,
    voice_mode_ready,
)
from api.errors import refuse
from api.owner_access import OwnerCheck, OwnerVerdict, owner_binding, studio_owner_verdict

_LOG = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}
_READY: dict[str, Callable[[AudioSettings], bool]] = {
    "voice_mode": voice_mode_ready,
    "dictation": dictation_ready,
    "read_aloud": read_aloud_ready,
}


def _refuse(status: int, code: str, message: str) -> HTTPException:
    error = refuse(status, code, message)
    error.headers = _NO_STORE
    return error


class AudioSettingsRoute(APIRoute):
    """No echo of a rejected body, fail closed on storage errors, never cached."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request):
            try:
                response = await handler(request)
            except RequestValidationError:
                raise _refuse(422, "audio_settings_invalid", "Send a known feature and, to turn it on, the current expected_revision.") from None
            except (SQLAlchemyError, OSError):
                _LOG.warning("audio_settings=unavailable")
                raise _refuse(503, "audio_settings_unavailable", "The audio switches are unavailable; audio stays off.") from None
            response.headers.update(_NO_STORE)
            return response

        return guarded


router = APIRouter(route_class=AudioSettingsRoute, responses={
    503: {"description": "The switches cannot be read or changed; audio stays off"},
})


class AudioSwitchOut(BaseModel):
    enabled: bool
    # Whether the stored device check allows turning the switch on; Mistral's voice mode needs no check.
    ready: bool


class AudioSettingsOut(BaseModel):
    revision: int
    changed_at: datetime | None
    # Whether an owner is bound at all; without one no switch can be turned on.
    owner_bound: bool
    # Whether the settings offer live voice mode: Mistral's, or one on an own streaming recognizer.
    voice_mode_supported: bool
    voice_mode: AudioSwitchOut
    dictation: AudioSwitchOut
    read_aloud: AudioSwitchOut
    stt: ProbeOut
    tts: ProbeOut
    # The own streaming recognizer's check; null with Mistral and while none is configured.
    live: LiveProbeOut | None
    upload_limit: UploadLimitOut


class AudioSwitchEnable(BaseModel):
    """Turning one switch on; the owner scope and identity are not part of the contract."""

    model_config = ConfigDict(extra="forbid")

    feature: AudioFeature
    expected_revision: Annotated[int, Field(ge=1, strict=True)]


class AudioSwitchDisable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feature: AudioFeature


class AudioSwitchDisabled(BaseModel):
    feature: AudioFeature
    revision: int


def get_audio_settings_owner_verifier() -> OwnerCheck:
    return studio_owner_verdict


def _out(row: AudioSettings) -> AudioSettingsOut:
    return AudioSettingsOut(
        revision=row.revision,
        changed_at=row.changed_at,
        owner_bound=owner_binding() is not None,
        voice_mode_supported=live_voice_supported(),
        voice_mode=AudioSwitchOut(enabled=row.voice_mode, ready=voice_mode_ready(row)),
        dictation=AudioSwitchOut(enabled=row.dictation, ready=dictation_ready(row)),
        read_aloud=AudioSwitchOut(enabled=row.read_aloud, ready=read_aloud_ready(row)),
        stt=transcription_probe(row)[0],
        tts=speech_probe(row)[0],
        live=live_probe(row)[0],
        upload_limit=upload_limit(row),
    )


@router.get("", operation_id="audio_settings_get")
async def get_audio_settings() -> AudioSettingsOut:
    """The switches and the stored device-check results; everything off when never switched."""
    return _out(await audio_settings.state())


@router.post("/disable", operation_id="audio_settings_disable", responses={
    422: {"description": "Unknown feature; the rejected payload is not echoed"},
})
async def disable_audio_switch(body: AudioSwitchDisable) -> AudioSwitchDisabled:
    """Turn one switch off at once. No revision or identity check; always advances the revision."""
    row = await audio_settings.disable(body.feature)
    _LOG.info("audio_switch=disabled feature=%s", body.feature)
    return AudioSwitchDisabled(feature=body.feature, revision=row.revision)


@router.post("/enable", operation_id="audio_settings_enable", responses={
    403: {"description": "Not the bound owner's own browser session"},
    409: {"description": "No owner binding, a stale expected revision, the device check has not passed, or the speech server offers no voice mode"},
    422: {"description": "Invalid body; the rejected payload is not echoed"},
})
async def enable_audio_switch(
    body: AudioSwitchEnable,
    request: Request,
    verify: Annotated[OwnerCheck, Depends(get_audio_settings_owner_verifier)],
) -> AudioSettingsOut:
    """Turn one switch on, for the verified owner holding the current revision."""
    if owner_binding() is None:
        raise _refuse(409, "audio_settings_owner_unbound", "No owner is bound to this app, so audio cannot be turned on.")
    if body.feature == "voice_mode" and not live_voice_supported():
        raise _refuse(409, "audio_voice_mode_unsupported", "Voice mode needs Mistral's realtime speech or an own streaming recognizer (AUDIO_REALTIME_BASE_URL and AUDIO_REALTIME_MODEL).")
    verdict = await verify(request)
    if verdict is OwnerVerdict.UNVERIFIED:
        raise HTTPException(503, detail="caller_identity_unavailable", headers={**_NO_STORE, "Retry-After": "5"})
    if verdict is not OwnerVerdict.OWNER:
        raise _refuse(403, "audio_settings_owner_required", "Only the owner's own signed-in browser can turn audio on.")
    try:
        row = await audio_settings.enable(body.feature, body.expected_revision, _READY[body.feature])
    except audio_settings.StaleRevision:
        raise _refuse(409, "audio_settings_conflict", "The audio switches were changed in the meantime. Reload and check the current state.") from None
    except audio_settings.NotReady:
        raise _refuse(409, "audio_check_required", "Run the device check for the configured model first.") from None
    _LOG.info("audio_switch=enabled feature=%s", body.feature)
    return _out(row)
