"""Relay bounded PCM frames to Mistral after the inherited owner check, while voice mode is on.

The voice-mode switch is checked before the socket is accepted, every few seconds from the accept
on (also while the provider connection is still being set up), and once more after the provider
handshake before the first queued frame is forwarded. Turning it off ends the session, and the
provider connection with it, with close code 1008.

Each session logs one line with a fixed end code, the close code and, after a failure, the error
class (#232); never the close reason text, transcripts or identifiers.
"""
import asyncio
import logging
from collections.abc import Coroutine
from contextlib import suppress
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from api.audio.live_access import live_voice_allowed
from api.audio.live_provider import mistral_live
from api.audio.voices import prewarm as prewarm_voices
from api.locales import resolve_locale
from api.mail.models_catalog import prewarm_catalog

router = APIRouter()
_LOG = logging.getLogger(__name__)
_slot = asyncio.Semaphore(1)
_MAX_SESSION_SECONDS = 600
_SLOT_WAIT_SECONDS = 4
_SWITCH_RECHECK_SECONDS = 5


class _VoiceModeOff(Exception):
    """The owner turned voice mode off while the session was running."""


def _log_end(end: str, close: object, error: BaseException | None = None) -> None:
    _LOG.info('voice_transcription_end=%s close=%s class=%s', end, close if isinstance(close, int) else 'none',
              type(error).__name__ if error is not None else 'none')


async def _first_completed(*steps: Coroutine[Any, Any, None]) -> None:
    """Run ``steps`` until the first one ends, re-raise its error, and cancel the rest."""
    tasks = [asyncio.create_task(step) for step in steps]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket('')
async def transcribe(websocket: WebSocket) -> None:
    # A test client cancels the surrounding scope the moment the connect block is left, while this
    # handler can still be unwinding the provider session. A cancellation arriving inside that
    # cleanup then surfaces as a CancelledError that escapes the session future. Running the
    # session as its own task keeps the cancellation out of the cleanup: it is forwarded (a
    # session really cut short still logs ``failed``), the cleanup always runs to completion, and
    # only then does the cancellation propagate to the caller.
    session = asyncio.create_task(_transcribe(websocket))
    try:
        await asyncio.shield(session)
    except asyncio.CancelledError:
        session.cancel()
        while not session.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(session)
        raise


async def _transcribe(websocket: WebSocket) -> None:
    if not await live_voice_allowed(websocket):
        await websocket.close(code=1008)
        _log_end('refused', 1008)
        return
    try:
        # A prior browser socket can close before its upstream provider session has released the slot.
        await asyncio.wait_for(_slot.acquire(), timeout=_SLOT_WAIT_SECONDS)
    except TimeoutError:
        await websocket.close(code=1013)
        _log_end('busy', 1013)
        return
    async def upload(session):
        while True:
            frame = await websocket.receive_bytes()
            await session.append(frame)

    async def download(session):
        while True:
            await websocket.send_json(await session.receive())

    async def watch():
        while True:
            await asyncio.sleep(_SWITCH_RECHECK_SECONDS)
            if not await live_voice_allowed(websocket):
                raise _VoiceModeOff

    async def relay(locale):
        async with mistral_live('transcription', locale=locale) as session:
            # The handshake can outlast a recheck interval; never forward a frame the browser
            # queued meanwhile once voice mode is off.
            if not await live_voice_allowed(websocket):
                raise _VoiceModeOff
            await _first_completed(upload(session), download(session))

    end, close, failure, limit = 'failed', 1011, None, None
    try:
        hint = getattr(websocket, "query_params", {}).get("locale")
        if hint not in {None, "de", "en"}:
            end, close = 'locale_invalid', 1008
            await websocket.close(code=1008)
            return
        locale = await resolve_locale(hint)
        if not await live_voice_allowed(websocket):
            end, close = 'refused', 1008
            await websocket.close(code=1008)
            return
        await websocket.accept()
        prewarm_catalog()
        prewarm_voices()
        # The watcher runs beside the provider connection from the start, so turning voice mode
        # off while the provider is still connecting closes the socket within one interval.
        async with asyncio.timeout(_MAX_SESSION_SECONDS) as limit:
            await _first_completed(relay(locale), watch())
        end, close = 'ended', None
    except _VoiceModeOff:
        end, close = 'switch_off', 1008
        with suppress(Exception):
            await websocket.close(code=1008)
    except WebSocketDisconnect as error:
        # The browser closed the socket, as it does when a voice turn starts.
        end, close = 'client_closed', error.code
    except Exception as error:
        if isinstance(error, TimeoutError) and limit is not None and limit.expired():
            end = 'session_limit'
        failure = error
        with suppress(Exception):
            await websocket.close(code=1011)
    finally:
        _slot.release()
        _log_end(end, close, failure)
