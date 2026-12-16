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
from os.path import commonprefix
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
_CLOSE_SECONDS = 3
# Bounds the matching of the final text with the streamed words: at most 16 * 32 * 64 comparisons.
_MATCH_PARTS, _MATCH_WORDS = 16, 32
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


async def _close(socket: Any) -> None:
    """Close within a bound: the library's own limit starts only once the server has read everything sent."""
    try:
        async with asyncio.timeout(_CLOSE_SECONDS + 1):
            await socket.close()
    except Exception:
        pass  # the turn's own result counts
    finally:
        socket.transport.abort()  # does nothing to a closed connection


def _url() -> str:
    parts = urlsplit(server.realtime_base_url())
    query = urlencode({"intent": "transcription", "model": realtime_env.audio_realtime_model})
    scheme = "wss" if parts.scheme == "https" else "ws"
    return urlunsplit((scheme, parts.netloc, parts.path.rstrip("/") + "/realtime", query, ""))


def _letters(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())


def _change(word: str, other: str) -> float:
    """The cost of ``word`` becoming ``other``: 0 for the same word, 2 for an unrelated one."""
    if word == other:
        return 0
    if word.isdigit() != other.isdigit():
        return 1  # a number, once spelled out and once in digits
    start = len(commonprefix([word, other]))
    end = len(commonprefix([word[start:][::-1], other[start:][::-1]]))
    return min(2, 3 * (1 - 2 * (start + end) / (len(word) + len(other))))


def _covered(heard: list[str], words: list[str]) -> int:
    """How many of the first ``words`` the ``heard`` ones stand for, by edit distance over whole words."""
    # ``row[n]`` is the cost of turning the streamed words into the first n of ``words``. Dropping a
    # streamed word (1.5) costs less than changing it into an unrelated one, which then counts as not
    # streamed, but more than a word added (1) or changed into a similar one.
    row = [float(n) for n in range(len(words) + 1)]
    for word in heard:
        above, row = row, [row[0] + 1.5]
        for n, other in enumerate(words, 1):
            row.append(min(above[n] + 1.5, row[n - 1] + 1, above[n - 1] + _change(word, other)))
    # Of equally good ends the first one counts: repeating a word is better than losing one.
    return row.index(min(row))


def _spoken_letters(streamed: str, final: str) -> int:
    """How many letters of ``final`` the words of ``streamed`` already cover, though some differ."""
    heard = [letters for word in streamed.split() if (letters := _letters(word))]
    words = [letters for word in final.split() if (letters := _letters(word))]
    at = end = 0  # the first ``at`` streamed words cover the first ``end`` words of ``final``
    for _ in range(_MATCH_PARTS):
        while at < len(heard) and end < len(words) and heard[at] == words[end]:
            at, end = at + 1, end + 1
        # Only what follows a difference is compared, a short part at a time.
        end += _covered(heard[at:at + _MATCH_WORDS], words[end:end + 2 * _MATCH_WORDS])
        at += _MATCH_WORDS
        if at >= len(heard):
            break
    # Streamed words beyond the last part cover nothing: repeating words is better than losing one.
    if at >= len(heard) and end and heard and words[end - 1].startswith(heard[-1]):
        return sum(map(len, words[:end - 1])) + len(heard[-1])  # the last word may have been streamed in part
    return sum(map(len, words[:end]))


def _unstreamed(streamed: str, final: str) -> str:
    """What ``final`` adds to ``streamed``, also when both differ in spaces, capitals, punctuation or a word."""
    if final.startswith(streamed):
        return final[len(streamed):]
    heard = _letters(streamed)
    missing = len(heard) if _letters(final).startswith(heard) else _spoken_letters(streamed, final)
    cut = 0
    while missing > 0 and cut < len(final):
        missing -= len(_letters(final[cut]))
        cut += 1
    rest = final[cut:]
    start = next((index for index, char in enumerate(rest) if char.isalnum()), len(rest))
    gap, words = rest[:start], rest[start:]
    if streamed and not streamed[-1].isalnum():
        # The streamed text already ends with its own punctuation or space.
        gap = " " if words and not streamed[-1].isspace() and any(map(str.isspace, gap)) else ""
    return gap + words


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
            if not isinstance(text, str) or len(text) > MAX_TURN_CHARACTERS or (completed and not self._finished):
                raise LiveAudioError()
            if completed:
                # The whole text once more; a server that sent no deltas delivers it only here.
                text = _unstreamed(seen, text)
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
            socket = await _Connect(
                url, additional_headers=headers, compression=None, proxy=None if is_loopback(url) else True,
                max_size=128_000, open_timeout=_CONNECT_SECONDS, close_timeout=_CLOSE_SECONDS, logger=_SILENT,
            )
            try:
                turn = _RealtimeTurn(socket)
                async with asyncio.timeout(_CONNECT_SECONDS):
                    await turn.start(locale)
                yield turn
            finally:
                await _close(socket)
        except (LiveAudioError, TimeoutError):
            raise
        except Exception:
            # Connection and configuration errors can name the URL: only the fixed error leaves.
            raise LiveAudioError() from None


def get_recognizer() -> Recognizer:
    return RealtimeRecognizer()
