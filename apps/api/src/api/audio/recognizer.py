"""Streaming recognizers for self-hosted voice mode: one connection per turn, text as it comes.

:class:`Recognizer` is all the turn logic (:mod:`api.audio.turns`) knows. Another streaming server
needs its own class here and a choice in :func:`get_recognizer`, nothing else.

:class:`RealtimeRecognizer` speaks the OpenAI-style ``/v1/realtime?intent=transcription`` WebSocket
of llama.cpp's ``llama-server``. Words the model still holds back at a plain commit would move to
the next item, so a turn ends with ``"final": true`` and every turn has its own connection.

Only fixed errors leave this module: neither audio, text, the URL nor the key is logged, and the
WebSocket library gets a logger that drops everything.
"""

import asyncio
import base64
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit, urlunsplit

from websockets.asyncio.client import connect

from api.audio import server
from api.audio.live_provider import LiveAudioError, _event, _send
from api.audio.pauses import SAMPLE_RATE
from api.llm import is_loopback
from api.llm.openai_compatible import _checked_key
import env.audio_realtime as realtime_settings
from env.audio_realtime import env as realtime_env

MAX_TURN_CHARACTERS = 8000  # the browser's bound for one voice turn
_CONNECT_SECONDS = 10
_DELTA = "conversation.item.input_audio_transcription.delta"
_COMPLETED = "conversation.item.input_audio_transcription.completed"

# Outside the logging tree: at debug level the library would log headers and frames.
_SILENT = logging.Logger("api.audio.recognizer.websocket", logging.CRITICAL + 1)


class RecognizerTurn(Protocol):
    async def append(self, audio: bytes) -> None:
        """Send 16-bit little-endian mono PCM at 24 kHz."""

    async def finish(self) -> None:
        """No more audio follows: the rest of the turn's text is due."""

    def texts(self) -> AsyncIterator[str]:
        """New text as it is recognized; ends with the turn's last word, only after :meth:`finish`."""


class Recognizer(Protocol):
    def turn(self, locale: str) -> AbstractAsyncContextManager[RecognizerTurn]:
        """A ready session for one turn. It raises LiveAudioError or TimeoutError, nothing else."""


class _Connect(connect):
    def process_redirect(self, exc: Exception) -> Exception | str:
        # The configured server only: audio and the key never follow a redirect.
        return exc


def _url() -> str:
    parts = urlsplit(server.realtime_base_url())
    query = urlencode({"intent": "transcription", "model": realtime_env.audio_realtime_model})
    scheme = "wss" if parts.scheme == "https" else "ws"
    return urlunsplit((scheme, parts.netloc, parts.path.rstrip("/") + "/realtime", query, ""))


class _RealtimeTurn:
    def __init__(self, socket: Any) -> None:
        self._socket = socket
        self._finished = False

    async def _receive(self) -> dict:
        event = await _event(self._socket)
        if not isinstance(event.get("type"), str):
            raise LiveAudioError()
        return event

    async def start(self, locale: str) -> None:
        if (await self._receive())["type"] != "session.created":
            raise LiveAudioError()
        await _send(self._socket, {"type": "session.update", "session": {"type": "transcription", "audio": {"input": {
            "format": {"type": "audio/pcm", "rate": SAMPLE_RATE},
            # A hint for servers that use one; llama.cpp documents none for Voxtral Realtime.
            "transcription": {"language": locale},
        }}}})
        event = await self._receive()
        try:
            accepted = event["type"] == "session.updated" and event["session"]["audio"]["input"]["format"]["rate"] == SAMPLE_RATE
        except (KeyError, TypeError):
            accepted = False
        if not accepted:
            raise LiveAudioError()

    async def append(self, audio: bytes) -> None:
        await _send(self._socket, {"type": "input_audio_buffer.append", "audio": base64.b64encode(audio).decode("ascii")})

    async def finish(self) -> None:
        self._finished = True
        await _send(self._socket, {"type": "input_audio_buffer.commit", "final": True})

    async def texts(self) -> AsyncIterator[str]:
        seen = ""
        while True:
            event = await self._receive()
            if event["type"] not in (_DELTA, _COMPLETED):
                continue  # OpenAI-style servers report more than the text, such as the committed item
            completed = event["type"] == _COMPLETED
            text = event.get("transcript" if completed else "delta")
            if not isinstance(text, str) or (completed and not self._finished):
                raise LiveAudioError()
            if completed:
                # The whole text once more; a server that sent no deltas delivers it only here.
                text = text[len(seen):] if text.startswith(seen) else ""
            seen += text
            if len(seen) > MAX_TURN_CHARACTERS:
                raise LiveAudioError()
            if text:
                yield text
            if completed:
                return


class RealtimeRecognizer:
    @asynccontextmanager
    async def turn(self, locale: str) -> AsyncIterator[RecognizerTurn]:
        try:
            url, headers = _url(), {}
            key = await realtime_settings.api_key()
            if key:
                headers["Authorization"] = f"Bearer {_checked_key(key)}"
            async with _Connect(
                url, additional_headers=headers, compression=None, proxy=None if is_loopback(url) else True,
                max_size=128_000, open_timeout=_CONNECT_SECONDS, close_timeout=3, logger=_SILENT,
            ) as socket:
                turn = _RealtimeTurn(socket)
                async with asyncio.timeout(_CONNECT_SECONDS):
                    await turn.start(locale)
                yield turn
        except (LiveAudioError, TimeoutError):
            raise
        except Exception:
            # Connection and configuration errors can name the URL: only the fixed error leaves.
            raise LiveAudioError() from None


def get_recognizer() -> Recognizer:
    return RealtimeRecognizer()
