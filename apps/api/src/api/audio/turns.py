"""Live transcription for self-hosted voice mode, in the events the browser knows from Mistral.

:class:`TurnTranscription` has the interface of :class:`api.audio.live_provider.LiveTranscription`.
The pause detector (:mod:`api.audio.pauses`) splits the microphone stream into turns, and each turn
gets its own recognizer session (:mod:`api.audio.recognizer`), so no word can move from one turn to
the next. ``turn.end`` follows the turn's last text, because the browser submits what it has shortly
after it. Audio spoken while the last turn is still being recognized waits in a bounded queue.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from api.audio.live_provider import LiveAudioError
from api.audio.pauses import SAMPLE_RATE, PauseDetector, silero
from api.audio.recognizer import Recognizer, RecognizerTurn
from env.audio_realtime import env as realtime_env

# The rest of a turn's text is due within this time after its end.
_LAST_TEXT_SECONDS = 15
# Audio waiting for the recognizer: ten seconds, then the session fails instead of growing.
_MAX_WAITING_BYTES = 10 * SAMPLE_RATE * 2


class TurnTranscription:
    def __init__(self, recognizer: Recognizer, pauses: PauseDetector, locale: str) -> None:
        if locale not in {"de", "en"}:
            raise LiveAudioError()
        self._recognizer, self._pauses, self._locale = recognizer, pauses, locale
        # (kind, audio, seconds) from the pause detector, and a last "closed".
        self._waiting: asyncio.Queue[tuple[str, bytes, float]] = asyncio.Queue()
        self._waiting_bytes = 0
        self._events: asyncio.Queue[dict | Exception] = asyncio.Queue()
        self._has_text = False

    async def append(self, audio: bytes) -> None:
        if not audio or len(audio) > 24_000 or len(audio) % 2:
            raise LiveAudioError()
        self._put(self._pauses.feed(audio))

    async def finish(self) -> None:
        """End the input; ``transcription.done`` follows the last turn's events."""
        self._put(self._pauses.finish())
        self._waiting.put_nowait(("closed", b"", 0))

    async def receive(self) -> dict:
        event = await self._events.get()
        if isinstance(event, Exception):
            raise event
        return event

    def _put(self, found: list) -> None:
        for item in found:
            self._waiting_bytes += len(item.audio)
            if self._waiting_bytes > _MAX_WAITING_BYTES:
                raise LiveAudioError()
            self._waiting.put_nowait(tuple(item))

    async def _take(self) -> tuple[str, bytes, float]:
        item = await self._waiting.get()
        self._waiting_bytes -= len(item[1])
        return item

    async def run(self) -> None:
        """Recognize turn after turn; a failure ends the session and reaches :meth:`receive`."""
        try:
            while True:
                kind, _, seconds = await self._take()
                if kind == "closed":
                    self._events.put_nowait({"type": "transcription.done", "text": ""})
                    return
                if kind == "start":
                    await self._turn(seconds)
        except (LiveAudioError, TimeoutError) as error:
            self._events.put_nowait(error)
        except Exception:
            self._events.put_nowait(LiveAudioError())

    async def _turn(self, started: float) -> None:
        async with self._recognizer.turn(self._locale) as turn, asyncio.timeout(None) as limit:
            # Only now: a recognizer that cannot be reached must not look like a turn to the browser.
            self._events.put_nowait({"type": "turn.start", "time_s": started})
            sending = asyncio.create_task(self._send(turn, limit))
            reading = asyncio.create_task(self._read(turn))
            try:
                done, _ = await asyncio.wait({sending, reading}, return_when=asyncio.FIRST_EXCEPTION)
                for task in done:
                    task.result()
                self._events.put_nowait({"type": "turn.end", "time_s": sending.result()})
            finally:
                sending.cancel()
                reading.cancel()
                await asyncio.gather(sending, reading, return_exceptions=True)

    async def _send(self, turn: RecognizerTurn, limit: asyncio.Timeout) -> float:
        while True:
            kind, audio, seconds = await self._take()
            if kind == "audio":
                await turn.append(audio)
            else:
                await turn.finish()
                limit.reschedule(asyncio.get_running_loop().time() + _LAST_TEXT_SECONDS)
                return seconds

    async def _read(self, turn: RecognizerTurn) -> None:
        first = True
        async for text in turn.texts():
            # The browser joins turns that follow each other closely into one message.
            if first and self._has_text and not text[0].isspace():
                text = " " + text
            first, self._has_text = False, True
            self._events.put_nowait({"type": "transcription.text.delta", "text": text})


@asynccontextmanager
async def turn_transcription(recognizer: Recognizer, *, locale: str) -> AsyncIterator[TurnTranscription]:
    # A server that cannot be reached fails here, before the browser says it is listening.
    async with recognizer.turn(locale):
        pass
    pauses = PauseDetector(realtime_env.audio_realtime_silence_ms, await asyncio.to_thread(silero))
    session = TurnTranscription(recognizer, pauses, locale)
    running = asyncio.create_task(session.run())
    try:
        yield session
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
