"""Live voice sessions on the owner's own servers, beside :func:`api.audio.live_provider.mistral_live`.

Transcription comes from the streaming recognizer (:mod:`api.audio.turns`). Speech uses the
``/v1/audio/speech`` server that read-aloud uses, one request per sentence, and converts its MP3 to
the 24 kHz float32 PCM the browser plays. Neither contacts Mistral.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress

from fastapi import HTTPException

from api.audio.capabilities import SPEECH_PROBE_LIMITS
from api.audio.live_provider import LiveAudioError
from api.audio.pauses import SAMPLE_RATE
from api.audio.provider import get_audio_provider
from api.audio.recognizer import get_recognizer
from api.audio.turns import TurnTranscription, turn_transcription
from env.audio import env as audio_env

_DECODE_SECONDS = 10
_MAX_DECODED_SECONDS = 120
_PIECE_BYTES = SAMPLE_RATE * 4  # one second of float32
_CHECK_SECONDS = 30
_CHUNK_BYTES = 8192  # about what the browser sends at once

Allowed = Callable[[], Awaitable[bool]]


async def decode(media: bytes, demuxer: str, sample_format: str) -> bytes:
    """``media`` as mono 24 kHz PCM (``f32le`` or ``s16le``), through the image's FFmpeg."""
    width = 4 if sample_format == "f32le" else 2
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-max_alloc", "67108864", "-threads", "1", "-protocol_whitelist", "pipe",
        "-f", demuxer, "-i", "pipe:0", "-map", "0:a:0", "-t", str(_MAX_DECODED_SECONDS + 1),
        "-ar", str(SAMPLE_RATE), "-ac", "1", "-f", sample_format, "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(_DECODE_SECONDS):
            pcm, _ = await process.communicate(media)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode or not pcm or len(pcm) % width or len(pcm) > _MAX_DECODED_SECONDS * SAMPLE_RATE * width:
        raise LiveAudioError()
    return pcm


async def recognize_recording(webm: bytes, locale: str) -> str:
    """The device check: ``webm`` through a live session as in a voice turn, its text joined."""
    pcm = await decode(webm, "matroska", "s16le")
    text = ""
    async with asyncio.timeout(_CHECK_SECONDS), own_live("transcription", locale=locale) as session:
        for offset in range(0, len(pcm), _CHUNK_BYTES):
            await session.append(pcm[offset:offset + _CHUNK_BYTES])
        await session.finish()
        while (event := await session.receive())["type"] != "transcription.done":
            text += event.get("text", "")
    return text.strip()


async def playable(mp3: bytes) -> bool:
    """The device check: whether a spoken sample decodes as :class:`OwnSpeech` decodes every sentence."""
    try:
        await _browser_pcm(mp3)
    except (LiveAudioError, TimeoutError, OSError):
        return False
    return True


async def _browser_pcm(mp3: bytes) -> bytes:
    return await decode(mp3, "mp3", "f32le")


def _parts(text: str, limit: int) -> list[str]:
    """``text`` in pieces of at most ``limit`` characters, cut at spaces where there is one."""
    parts, rest = [], text.strip()
    while len(rest) > limit:
        cut = rest.rfind(" ", 1, limit + 1)
        cut = cut if cut > 0 else limit
        parts.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    # A piece without a letter or digit, such as a lone dash, has nothing to say.
    return [part for part in [*parts, rest] if any(char.isalnum() for char in part)]


class OwnSpeech:
    """The interface of :class:`api.audio.live_provider.LiveSpeech`, one HTTP request per sentence."""

    def __init__(
        self, locale: str = "en", voice: str | None = None, pace: str = "normal", allowed: Allowed | None = None,
    ) -> None:
        if locale not in {"de", "en"}:
            raise LiveAudioError()
        self._locale, self._voice, self._pace, self._allowed = locale, voice, pace, allowed
        self._texts: list[str] = []
        self._pcm = b""

    async def append(self, text: str) -> None:
        if not text or len(text) > 8000:
            raise LiveAudioError()
        self._texts.extend(_parts(text, SPEECH_PROBE_LIMITS.max_input_characters))

    async def finish(self) -> None:
        """Nothing to flush: :meth:`receive` requests each piece when it is due."""

    async def receive(self) -> bytes | None:
        if not self._pcm:
            if not self._texts:
                return None
            if self._allowed is not None and not await self._allowed():
                self._texts.clear()  # the speech ends here; no further text leaves the app
                return None
            self._pcm = await self._speak(self._texts.pop(0))
        piece, self._pcm = self._pcm[:_PIECE_BYTES], self._pcm[_PIECE_BYTES:]
        return piece

    async def _speak(self, text: str) -> bytes:
        try:
            speech = await get_audio_provider().synthesize(
                text, model=audio_env.audio_tts_model, limits=SPEECH_PROBE_LIMITS, locale=self._locale,
                pace=self._pace, voice=self._voice,
            )
            return await _browser_pcm(speech)
        except HTTPException as error:
            if error.status_code == 504:
                raise TimeoutError from None
            raise LiveAudioError() from None
        except (TimeoutError, LiveAudioError):
            raise
        except OSError:
            raise LiveAudioError() from None


@asynccontextmanager
async def own_live(
    kind: str, *, locale: str = "en", voice: str | None = None, pace: str = "normal", allowed: Allowed | None = None,
) -> AsyncIterator[TurnTranscription | OwnSpeech]:
    """A live session; speech asks ``allowed`` before each request to the speech server and ends when it says no."""
    if kind == "transcription":
        async with turn_transcription(get_recognizer(), locale=locale) as session:
            yield session
    elif kind == "speech":
        yield OwnSpeech(locale, voice, pace, allowed)
    else:
        raise LiveAudioError()
