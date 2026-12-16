"""Relay bounded PCM frames to the recognizer after the inherited owner check, while voice mode is on.

The recognizer is Mistral's or the owner's own server (:mod:`api.audio.live_own`); an own one needs
a passed device check for the session's language.

The voice-mode switch is checked before the socket is accepted, every few seconds from the accept
on (also while the provider connection is still being set up), and once more after the provider
handshake before the first queued frame is forwarded. Turning it off ends the session, and the
provider connection with it, with close code 1008.

Each session logs one line with a fixed end code, the close code and, after a failure, the error
class (#232); never the close reason text, transcripts or identifiers.
"""
import asyncio
import logging
import sys
from collections.abc import Coroutine
from contextlib import AsyncExitStack, suppress
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from api.audio.live_access import live_voice_allowed, live_voice_covers
from api.audio.live_own import own_live
from api.audio.live_provider import mistral_live
from api.audio.server import own_server
from api.audio.voices import prewarm as prewarm_voices
from api.locales import resolve_locale
from api.mail.models_catalog import prewarm_catalog

router = APIRouter()
_LOG = logging.getLogger(__name__)
_slot = asyncio.Semaphore(1)
_sessions: set[asyncio.Task[None]] = set()
_MAX_SESSION_SECONDS = 600
_SLOT_WAIT_SECONDS = 4
# Slightly longer than the provider WebSocket's 3-second close timeout.
_SHUTDOWN_WAIT_SECONDS = 4
_SWITCH_RECHECK_SECONDS = 5


class _VoiceModeOff(Exception):
    """The owner turned voice mode off while the session was running."""


def _log_end(end: str, close: object, error: BaseException | None = None) -> None:
    _LOG.info('voice_transcription_end=%s close=%s class=%s', end, close if isinstance(close, int) else 'none',
              type(error).__name__ if error is not None else 'none')


async def _finish_cleanup(cleanup: asyncio.Future[Any]) -> None:
    try:
        await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        # A caller or timeout may interrupt this wait more than once. Keep
        # cleanup owned by this session and propagate the first cancellation.
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        raise


def _session_done(session: asyncio.Task[None]) -> None:
    _sessions.discard(session)
    if not session.cancelled():
        session.exception()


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
        # Cancelling the gather would cancel its children again, potentially
        # interrupting an already-running provider context exit.
        cleanup = asyncio.gather(*tasks, return_exceptions=True)
        await _finish_cleanup(cleanup)


@router.websocket('')
async def transcribe(websocket: WebSocket) -> None:
    # Keep provider teardown owned by the session, not the caller's cancel scope.
    session = asyncio.create_task(_transcribe(websocket))
    # Keep a reference if cleanup outlasts the caller's grace period.
    _sessions.add(session)
    session.add_done_callback(_session_done)
    try:
        await asyncio.shield(session)
    except asyncio.CancelledError:
        # If the session deadline already started cancellation, don't mask
        # its timeout classification by injecting a second cancellation.
        if not session.cancelling():
            session.cancel()
        deadline = asyncio.get_running_loop().time() + _SHUTDOWN_WAIT_SECONDS
        while not session.done():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                # wait observes completion without cancelling the session at the deadline.
                await asyncio.wait({session}, timeout=remaining)
            except asyncio.CancelledError:
                continue
        # On timeout the session still owns the slot until its provider exits.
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
        stack = AsyncExitStack()
        try:
            live = own_live if own_server() else mistral_live
            session = await stack.enter_async_context(live('transcription', locale=locale))
            # The handshake can outlast a recheck interval; never forward a frame the browser
            # queued meanwhile once voice mode is off.
            if not await live_voice_allowed(websocket):
                raise _VoiceModeOff
            await _first_completed(upload(session), download(session))
        finally:
            # A disconnect can already be closing the provider when the app is
            # cancelled. Let that exit finish before the session releases its slot.
            cleanup = asyncio.create_task(stack.__aexit__(*sys.exc_info()))
            await _finish_cleanup(cleanup)

    end, close, failure, limit = 'failed', 1011, None, None
    try:
        hint = getattr(websocket, "query_params", {}).get("locale")
        if hint not in {None, "de", "en"}:
            end, close = 'locale_invalid', 1008
            await websocket.close(code=1008)
            return
        locale = await resolve_locale(hint)
        if not await live_voice_allowed(websocket) or not await live_voice_covers(locale):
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
