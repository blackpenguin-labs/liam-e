"""Voice mode on the owner's own servers: a fake streaming recognizer and a fake speech server.

The recognizer runs on loopback (``support.realtime_server``); the speech server is answered by
respx, which refuses every other outgoing HTTP request. Mistral's realtime API is replaced by a
failure, so a test that reached it would not pass.

Only the tests of the decoding itself run FFmpeg, through the ``ffmpeg`` fixture, and skip without it.
Every test has a time limit: the test client waits for a WebSocket message without one.
"""

import asyncio
from array import array
import json
import logging
from pathlib import Path
import shutil
import signal
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import httpx
import pytest
import respx
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from api.audio import live_own, live_provider, recording, server, turns
from api.audio import recognizer as recognizer_module
from api.audio.live_own import decode, own_live
from api.audio.live_provider import LiveAudioError
from api.audio.recognizer import RealtimeRecognizer, _unstreamed
from conftest import build_app
from env.audio import env as audio_env
import env.audio_realtime as realtime_settings
from env.audio_realtime import env as realtime_env
import env.audio_server as audio_server_settings
from env.audio_server import env as server_env
from env.deployment import env as deployment_env
from env.selfhost import env as selfhost_env
from support.audio_store import CHECKED_AT, tts_probe
from support.realtime_server import MARKER, RealtimeServer

ORIGIN = "https://test.example"
SUBJECT, SECRET = "owner-subject-test-only", "proxy-secret-test-only-0123456789abcdef"
# What the sign-in proxy of the self-hosted stack sends with the owner's requests.
HEADERS = {"origin": ORIGIN, "x-liam-proxy-secret": SECRET, "x-auth-request-user": SUBJECT}
SPEECH_BASE = "https://audio.example.test/v1"
MODEL, TTS = "voxtral-realtime-test", "voice-test"
KEY = "test-only-realtime-key"
SAMPLES = Path(recording.__file__).parent
SPOKEN = array("h", [12_000] * (640 * 24)).tobytes()
PAUSE = bytes(800 * 48)
# Passes the speech provider's checks (an ID3 header, enough bytes) but holds no audio.
UNDECODABLE = b"ID3" + bytes(2000)
TRANSCRIPTION, TURN = "/api/v1/audio/live/transcription", "/api/v1/audio/live/turn"
STATUS, SETTINGS = "/api/v1/audio/live/status", "/api/v1/settings/audio"


@pytest.fixture(autouse=True)
def time_limit():
    """Fails a test that waits for something that never comes, such as a WebSocket message."""
    def stop(*_):
        raise TimeoutError("the test waited too long")

    before = signal.signal(signal.SIGALRM, stop)
    # Again after a while, in case leaving the test's context managers waits as well.
    signal.setitimer(signal.ITIMER_REAL, 30, 5)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


@pytest.fixture
def ffmpeg():
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is needed to decode the bundled samples")


@pytest.fixture
def decoded(monkeypatch):
    """Replaces FFmpeg: speech becomes a steady tone of 1.5 seconds, a recording loud samples."""
    from api.routers.api.v1.audio.device_test import route

    async def fake(media, demuxer, sample_format):
        if media == UNDECODABLE:
            raise LiveAudioError()
        return array("f", [0.25] * 36_000).tobytes() if sample_format == "f32le" else SPOKEN * 2

    monkeypatch.setattr(live_own, "decode", fake)
    monkeypatch.setattr(route, "check_recording", lambda kind, file: {"status": "accepted", "probe": kind})


@pytest.fixture(autouse=True)
def own_servers(monkeypatch):
    monkeypatch.setattr(deployment_env, "deployment_profile", "selfhosted")
    monkeypatch.setattr(server_env, "audio_provider", "openai_compatible")
    monkeypatch.setattr(server_env, "audio_base_url", SPEECH_BASE)
    monkeypatch.setattr(server_env, "audio_tts_voice_de", "de_voice")
    monkeypatch.setattr(server_env, "audio_tts_voice_en", "en_voice")
    monkeypatch.setattr(audio_env, "audio_stt_model", "whisper-test")
    monkeypatch.setattr(audio_env, "audio_tts_model", TTS)
    monkeypatch.setattr(selfhost_env, "selfhost_owner", json.dumps({"subject": SUBJECT, "origin": ORIGIN}))
    monkeypatch.setattr(selfhost_env, "selfhost_proxy_secret", SECRET)
    monkeypatch.setattr(selfhost_env, "selfhost_proxy_addresses", "")
    monkeypatch.setattr(audio_server_settings, "api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(realtime_settings, "api_key", AsyncMock(return_value=KEY))
    monkeypatch.setattr(realtime_env, "audio_realtime_base_url", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(realtime_env, "audio_realtime_model", MODEL)
    monkeypatch.setattr(realtime_env, "audio_realtime_allow_insecure_http", False)
    monkeypatch.setattr(realtime_env, "audio_realtime_silence_ms", 500)

    def no_mistral(*_args, **_kwargs):
        raise AssertionError("Mistral's realtime API must not be reached")

    monkeypatch.setattr(live_provider, "connect", no_mistral)
    monkeypatch.setattr(live_provider, "mistral_app_token", no_mistral)


@pytest.fixture
def recognizer(monkeypatch):
    """Starts a fake recognizer and points the settings at it."""
    running = []

    def start(*texts: str, fault: str | None = None, finals: list[str] | None = None) -> RealtimeServer:
        fake = RealtimeServer(list(texts), fault=fault, finals=finals).__enter__()
        running.append(fake)
        monkeypatch.setattr(realtime_env, "audio_realtime_base_url", fake.url)
        return fake

    yield start
    for fake in running:
        fake.__exit__()


@pytest.fixture
def loud_is_speech(monkeypatch):
    """Replaces Silero, so constant samples can stand for speech."""
    monkeypatch.setattr(turns, "silero", lambda: lambda samples: 0.9 if max(map(abs, samples)) > 0.1 else 0.1)


async def _send(session, *parts: bytes) -> None:
    audio = b"".join(parts)
    for offset in range(0, len(audio), 8192):
        await session.append(audio[offset:offset + 8192])


async def _until(session, kind: str) -> list[dict]:
    events = []
    async with asyncio.timeout(10):
        while not events or events[-1]["type"] != kind:
            events.append(await session.receive())
    return events


def _text(events: list[dict]) -> str:
    return "".join(event.get("text", "") for event in events)


# --- Transcription -------------------------------------------------------------------------------


async def test_words_arrive_while_the_owner_is_still_speaking(recognizer, loud_is_speech):
    fake = recognizer("Eine gelbe Ente")
    async with own_live("transcription", locale="de") as session:
        await _send(session, SPOKEN)
        assert (await session.receive())["type"] == "turn.start"
        assert _text([await session.receive(), await session.receive()]) == " Eine gelbe"
        assert fake.commits == [[]]  # no pause yet: the turn is open


async def test_a_full_turn_ends_after_its_last_word(recognizer, loud_is_speech):
    fake = recognizer("Eine gelbe Ente schwimmt")
    async with own_live("transcription", locale="de") as session:
        await _send(session, SPOKEN, PAUSE)
        events = await _until(session, "turn.end")
    assert [event["type"] for event in events] == ["turn.start", *["transcription.text.delta"] * 4, "turn.end"]
    assert _text(events) == " Eine gelbe Ente schwimmt"
    assert events[0]["time_s"] < events[-1]["time_s"]
    assert fake.commits == [[{"type": "input_audio_buffer.commit", "final": True}]]
    assert fake.audio[0].startswith(SPOKEN)
    # One connection to check the server, one for the turn; the key only in the header.
    assert fake.queries == [{"intent": ["transcription"], "model": [MODEL]}] * 2
    assert all(headers["Authorization"] == f"Bearer {KEY}" for headers in fake.headers)
    assert fake.sessions[-1] == {"type": "transcription", "audio": {"input": {
        "format": {"type": "audio/pcm", "rate": 24000}, "transcription": {"language": "de"}}}}


async def test_no_word_moves_between_two_turns_in_a_row(recognizer, loud_is_speech):
    fake = recognizer("Was steht heute an", "Und morgen frueh")
    async with own_live("transcription", locale="de") as session:
        await _send(session, SPOKEN, PAUSE, SPOKEN, PAUSE)
        first, second = await _until(session, "turn.end"), await _until(session, "turn.end")
    assert _text(first) == " Was steht heute an"
    assert _text(second) == " Und morgen frueh"
    assert second[0]["type"] == "turn.start"
    assert len(fake.audio) == 2 and all(audio.count(SPOKEN) == 1 for audio in fake.audio)


async def test_resumed_speech_is_announced_before_a_slow_recognizer_answers(recognizer, loud_is_speech):
    """The browser submits 480 ms after ``turn.end`` unless the next ``turn.start`` is there by then."""
    fake = recognizer("Was steht heute an", "und morgen frueh")
    async with own_live("transcription", locale="de") as session:
        fake.handshake_seconds = 0.7  # each turn connects anew
        await _send(session, SPOKEN, PAUSE, SPOKEN)
        first = await _until(session, "turn.end")
        async with asyncio.timeout(0.3):
            start = await session.receive()
        assert start["type"] == "turn.start" and start["time_s"] > first[-1]["time_s"]
        assert len(fake.sessions) == 2  # the check and the first turn: the second is still connecting
        await _send(session, PAUSE)
        second = await _until(session, "turn.end")
    assert _text(first) == " Was steht heute an"
    assert [event["type"] for event in second] == [*["transcription.text.delta"] * 3, "turn.end"]
    assert _text(second) == " und morgen frueh"


async def test_speech_that_resumes_after_the_turn_end_is_announced_at_once(recognizer, loud_is_speech):
    fake = recognizer("Was steht heute an", "und morgen")
    async with own_live("transcription", locale="de") as session:
        await _send(session, SPOKEN, PAUSE)
        await _until(session, "turn.end")
        fake.handshake_seconds = 0.7
        await _send(session, SPOKEN)
        async with asyncio.timeout(0.3):
            assert (await session.receive())["type"] == "turn.start"


async def test_a_recognizer_that_becomes_unreachable_still_ends_the_session(recognizer, loud_is_speech):
    fake = recognizer("Was steht heute an")
    async with own_live("transcription", locale="de") as session:
        fake.fault = "refused"
        await _send(session, SPOKEN, PAUSE)
        with pytest.raises(LiveAudioError):
            await session.receive()  # the first turn never looked like one to the browser
    fake.fault = None
    async with own_live("transcription", locale="de") as session:
        await _send(session, SPOKEN, PAUSE)
        await _until(session, "turn.end")
        fake.fault = "refused"
        await _send(session, SPOKEN, PAUSE)
        assert (await session.receive())["type"] == "turn.start"
        with pytest.raises(LiveAudioError):
            await session.receive()


async def test_the_final_text_adds_the_words_that_were_not_streamed(recognizer, loud_is_speech):
    recognizer("was steht heute an", finals=["Was steht heute an?"])
    async with own_live("transcription", locale="de") as session:
        await _send(session, SPOKEN, PAUSE)
        assert _text(await _until(session, "turn.end")) == " was steht heute an?"


@pytest.mark.parametrize(("streamed", "final", "rest"), [
    ("", "Was steht an", "Was steht an"),
    (" Was steht", " Was steht heute an", " heute an"),
    (" Was steht", "Was steht heute an", " heute an"),
    ("was steht", " Was  steht heute an?", " heute an?"),
    ("Was steht ", "was steht heute an", "heute an"),
    ("Was steht heu", " was steht heute an", "te an"),  # a word streamed in part
    ("Guten Morgen.", " guten Morgen. Was steht an", " Was steht an"),
    ("Guten Morgen", " guten Morgen. Was steht an", ". Was steht an"),
    ("Die Email kam", " die E-Mail kam gestern", " gestern"),
    (" Eine gelbe Ende", "Eine gelbe Ente schwimmt im Teich", " schwimmt im Teich"),  # a corrected word
    (" Wir treffen uns um neun", "Wir treffen uns um 9 Uhr", " Uhr"),
    ("Please call him him", "Please call him now", " now"),  # a word streamed twice
    ("Turn on light", "Turn on the light now", " now"),  # a word added before the last one
    ("Guten Morgan", "Guten Morgen Linus", " Linus"),
    ("one two", "one two three", " three"),
    ("Please call him Bob", "Please call him now", " now"),  # unclear: rather a word too many
    (" Was steht an", "was steht an", ""),
    (" Was steht heute an.", "was steht heute an?", ""),
    (" Was steht heute an", "Was steht", ""),
    (" Was steht heute an", "", ""),
])
def test_a_differing_final_text_neither_loses_nor_repeats_words(streamed, final, rest):
    assert _unstreamed(streamed, final) == rest


@pytest.mark.parametrize("shared", [0, 1000])
def test_matching_long_different_texts_takes_a_bounded_number_of_comparisons(monkeypatch, shared):
    # 4,000 one-letter words on each side, all different after the shared beginning.
    letters = [chr(0x4E00 + n) for n in range(8000)]
    added = letters[4000:8000 - shared]
    streamed, final = " ".join(letters[:4000]), " ".join(letters[:shared] + added)
    change, compared = recognizer_module._change, 0

    def counted(word, other):
        nonlocal compared
        compared += 1
        return change(word, other)

    monkeypatch.setattr(recognizer_module, "_change", counted)
    assert _unstreamed(streamed, final).split() == added  # no word is lost
    assert 0 < compared <= 16 * 32 * 64


def test_a_long_turn_with_corrected_words_repeats_nothing():
    words = [chr(0x4E00 + n) * 2 for n in range(1200)]
    final = [word for n, word in enumerate(words) if n % 100 != 50]  # some words streamed by mistake
    final[3:3] = ["added"]
    final[400] = "other"
    assert _unstreamed(" ".join(words), " ".join([*final, "and", "more"])) == " and more"


async def test_the_end_of_the_input_finishes_an_open_turn(recognizer, loud_is_speech):
    recognizer("Eine gelbe Ente")
    async with own_live("transcription", locale="de") as session:
        await _send(session, SPOKEN)
        await session.finish()
        events = await _until(session, "transcription.done")
    assert _text(events) == " Eine gelbe Ente"
    assert events[-2]["type"] == "turn.end"


async def test_silence_never_reaches_the_recognizer(recognizer, loud_is_speech):
    fake = recognizer()
    async with own_live("transcription", locale="de") as session:
        await _send(session, bytes(48_000 * 2))
        await session.finish()
        assert await _until(session, "transcription.done") == [{"type": "transcription.done", "text": ""}]
    assert fake.audio == []


@pytest.mark.parametrize("fault", ["error", "dropped", "not_json", "untyped", "bad_delta", "early_completed"])
async def test_a_failing_recognizer_ends_the_session_with_a_fixed_error(recognizer, loud_is_speech, caplog, fault):
    caplog.set_level(logging.DEBUG)
    recognizer("Eine gelbe Ente", fault=fault)
    with pytest.raises(LiveAudioError) as error:
        async with own_live("transcription", locale="de") as session:
            await _send(session, SPOKEN)  # the owner is still speaking
            await _until(session, "turn.end")
    assert str(error.value) == "audio_unavailable"
    for private in (MARKER, KEY, "127.0.0.1", MODEL):
        assert private not in caplog.text


async def test_a_recognizer_that_never_completes_a_turn_times_out(recognizer, loud_is_speech, monkeypatch):
    monkeypatch.setattr(turns, "_LAST_TEXT_SECONDS", 0.1)
    recognizer("Eine gelbe Ente", fault="silent_end")
    async with own_live("transcription", locale="de") as session:
        await _send(session, SPOKEN, PAUSE)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(5) as outer:  # shorter than the limit in _until
                await _until(session, "turn.end")
        assert not outer.expired()  # the session's own deadline ended it


@pytest.mark.parametrize(("stuck", "limit"), [("append", "_WRITE_SECONDS"), ("finish", "_LAST_TEXT_SECONDS")])
async def test_a_recognizer_that_stops_reading_ends_the_session(loud_is_speech, monkeypatch, stuck, limit):
    from contextlib import asynccontextmanager

    class Turn:
        async def append(self, audio):
            await self._write("append")

        async def finish(self):
            await self._write("finish")

        async def _write(self, step):
            if step == stuck:
                await asyncio.Event().wait()

        async def texts(self):
            await asyncio.Event().wait()
            yield ""

    class Stuck:
        @asynccontextmanager
        async def turn(self, locale):
            yield Turn()

    monkeypatch.setattr(turns, limit, 0.1)
    async with turns.turn_transcription(Stuck(), locale="de") as session:
        await _send(session, SPOKEN, PAUSE)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(5) as outer:
                while True:
                    await session.receive()
        assert not outer.expired()


async def test_a_connection_whose_server_stopped_reading_closes_within_its_limit(recognizer, monkeypatch):
    monkeypatch.setattr(recognizer_module, "_CLOSE_SECONDS", 0.1)
    recognizer("Eine gelbe Ente", fault="stops_reading")
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        async with RealtimeRecognizer().turn("de") as turn:
            async with asyncio.timeout(1):
                while True:  # until the buffers of both ends are full
                    await turn.append(bytes(24_000))
                    await asyncio.sleep(0)
    assert time.monotonic() - started < 10


async def test_a_server_that_refuses_or_is_not_there_fails_before_listening(recognizer, monkeypatch):
    recognizer(fault="refused")
    with pytest.raises(LiveAudioError):
        async with own_live("transcription", locale="de"):
            pytest.fail("the session must not open")
    monkeypatch.setattr(realtime_env, "audio_realtime_base_url", "http://127.0.0.1:9/v1")
    with pytest.raises(LiveAudioError):
        async with own_live("transcription", locale="de"):
            pytest.fail("the session must not open")


async def test_a_redirect_is_not_followed():
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    from api.audio.recognizer import _Connect

    refused = InvalidStatus(Response(307, "Temporary Redirect", Headers({"Location": "ws://other.example.test/"})))
    assert _Connect("ws://127.0.0.1:9/").process_redirect(refused) is refused


@pytest.mark.parametrize("frame", [b"", b"x", b"x" * 24_002])
async def test_frames_keep_the_bounds_of_the_mistral_session(recognizer, loud_is_speech, frame):
    recognizer()
    async with own_live("transcription", locale="de") as session:
        with pytest.raises(LiveAudioError):
            await session.append(frame)


async def test_audio_waiting_for_a_slow_recognizer_is_bounded(recognizer, loud_is_speech, monkeypatch):
    monkeypatch.setattr(turns, "_MAX_WAITING_BYTES", 20_000)
    recognizer("Eine")
    async with own_live("transcription", locale="de") as session:
        with pytest.raises(LiveAudioError):
            session._put(session._pauses.feed(SPOKEN))


async def test_another_recognizer_needs_only_the_interface(loud_is_speech):
    """The turn logic works with any object that opens turns, here one without a server."""
    from contextlib import asynccontextmanager

    class Turn:
        def __init__(self):
            self.finished = asyncio.Event()

        async def append(self, audio):
            pass

        async def finish(self):
            self.finished.set()

        async def texts(self):
            yield "Hallo"
            await self.finished.wait()
            yield " Welt"

    class Other:
        @asynccontextmanager
        async def turn(self, locale):
            assert locale == "en"
            yield Turn()

    async with turns.turn_transcription(Other(), locale="en") as session:
        await _send(session, SPOKEN, PAUSE, SPOKEN, PAUSE)
        assert _text(await _until(session, "turn.end")) == "Hallo Welt"
        assert _text(await _until(session, "turn.end")) == " Hallo Welt"  # joined by the browser


@pytest.mark.parametrize(("url", "insecure", "supported"), [
    ("", False, False),
    ("not a url", False, False),
    ("ws://127.0.0.1:8080/v1", False, False),
    ("http://127.0.0.1:8080/v1", False, True),
    ("http://audio.example.test/v1", False, False),
    ("http://audio.example.test/v1", True, True),
    ("https://audio.example.test/v1", False, True),
    ("https://key@audio.example.test/v1", False, False),
    ("https://audio.example.test/v1?key=x", False, False),
])
def test_the_realtime_url_follows_the_rules_of_the_speech_server(monkeypatch, url, insecure, supported):
    monkeypatch.setattr(realtime_env, "audio_realtime_base_url", url)
    monkeypatch.setattr(realtime_env, "audio_realtime_allow_insecure_http", insecure)
    assert server.live_voice_supported() is supported
    monkeypatch.setattr(realtime_env, "audio_realtime_model", "")
    assert server.live_voice_supported() is False


async def test_an_unsafe_url_sends_neither_audio_nor_the_key(monkeypatch):
    from api.audio import recognizer as module

    monkeypatch.setattr(realtime_env, "audio_realtime_base_url", "http://audio.example.test/v1")
    monkeypatch.setattr(module, "_Connect", lambda *_a, **_k: pytest.fail("no connection may open"))
    with pytest.raises(LiveAudioError):
        async with RealtimeRecognizer().turn("de"):
            pass


# --- Speech --------------------------------------------------------------------------------------


async def _speak(session, text: str) -> bytes:
    await session.append(text)
    await session.finish()
    pcm = b""
    while (piece := await session.receive()) is not None:
        assert len(piece) <= 96_000
        pcm += piece
    return pcm


async def test_speech_comes_from_the_own_server_as_browser_pcm(ffmpeg):
    mp3 = (SAMPLES / "device-sample.mp3").read_bytes()
    with respx.mock() as router:
        route = router.post(SPEECH_BASE + "/audio/speech").mock(return_value=httpx.Response(200, content=mp3))
        async with own_live("speech", locale="de", pace="slow") as session:
            first, second = await _speak(session, "Guten Morgen."), await _speak(session, "Es ist neun Uhr.")
    samples = array("f", first)
    assert 1.8 < len(samples) / 24_000 < 2.0 and 0.1 < max(map(abs, samples)) <= 1.1
    assert second == first
    assert [json.loads(call.request.content) for call in route.calls] == [
        {"model": TTS, "input": text, "voice": "de_voice", "response_format": "mp3", "speed": 0.85}
        for text in ("Guten Morgen.", "Es ist neun Uhr.")]


async def test_a_long_sentence_is_split_at_spaces_within_the_request_limit(decoded):
    text = " ".join(["Beispielwort"] * 60) + "."
    with respx.mock() as router:
        route = router.post(SPEECH_BASE + "/audio/speech").mock(
            return_value=httpx.Response(200, content=(SAMPLES / "device-sample.mp3").read_bytes()))
        async with own_live("speech", locale="de") as session:
            await _speak(session, text)
            assert await _speak(session, " - ") == b""  # nothing to say
    sent = [json.loads(call.request.content)["input"] for call in route.calls]
    assert len(sent) == 2 and all(len(part) <= 500 for part in sent)
    assert " ".join(sent) == text


@pytest.mark.parametrize(("answer", "error"), [
    (httpx.Response(500, text=MARKER), LiveAudioError),
    (httpx.Response(504), TimeoutError),
    (httpx.Response(200, content=UNDECODABLE), LiveAudioError),
    (httpx.Response(200, content=MARKER.encode()), LiveAudioError),
])
async def test_a_failing_speech_server_ends_with_a_fixed_error(answer, error, decoded, caplog):
    caplog.set_level(logging.DEBUG)
    with respx.mock() as router:
        router.post(SPEECH_BASE + "/audio/speech").mock(return_value=answer)
        async with own_live("speech", locale="de") as session:
            with pytest.raises(error):
                await _speak(session, "Guten Morgen.")
    assert MARKER not in caplog.text and "Guten Morgen" not in caplog.text


async def test_decoding_refuses_media_without_audio(ffmpeg):
    with pytest.raises(LiveAudioError):
        await decode(UNDECODABLE, "mp3", "f32le")


async def test_the_bundled_recordings_pass_decoding_and_pause_detection(ffmpeg, recognizer):
    """The device check's samples with the real decoder and the real detector; only the text is scripted."""
    texts = {"de": "Eine gelbe Ente", "en": "A yellow duck"}
    fake = recognizer(*texts.values())
    for locale, name in (("de", "device-sample.webm"), ("en", "device-sample-en.webm")):
        assert await live_own.recognize_recording((SAMPLES / name).read_bytes(), locale) == texts[locale]
    assert len(fake.audio) == 2 and all(len(audio) > 48_000 for audio in fake.audio)


async def test_decoding_stops_at_the_duration_limit(ffmpeg, monkeypatch):
    monkeypatch.setattr(live_own, "_MAX_DECODED_SECONDS", 0.5)
    with pytest.raises(LiveAudioError):
        await decode((SAMPLES / "device-sample.mp3").read_bytes(), "mp3", "f32le")


# --- Availability --------------------------------------------------------------------------------


def _live_probe(*locales: str, **values) -> dict:
    return {"model": MODEL, "checked_at": CHECKED_AT, "outcome": "passed", "code": None,
            "server": server.realtime_fingerprint(), "locales": list(locales), "playable_locales": ["de", "en"], **values}


def _checked(store, *live: str, speech: tuple[str, ...] = ("de", "en"), on: bool = True) -> None:
    store.put(voice_mode=on, live_probe=_live_probe(*live),
              tts_probe=tts_probe(TTS, server=server.fingerprint(), locales=list(speech)))


@pytest.fixture
def app(monkeypatch):
    """The real app behind its sign-in proxy, without the model catalogue and the database's slot lock."""
    from contextlib import asynccontextmanager

    from api.routers.api.v1.audio.live import transcription

    @asynccontextmanager
    async def free():
        yield True

    monkeypatch.setattr(transcription, "prewarm_catalog", lambda: None)
    application = build_app()
    application.dependency_overrides[recording.get_transcription_slot] = lambda: free
    return application


def _status(client, locale: str) -> dict:
    return client.post(STATUS, params={"locale": locale}, headers=HEADERS).json()


def test_voice_mode_is_offered_only_in_the_languages_both_checks_passed_for(app, audio_store):
    with TestClient(app) as client:
        _checked(audio_store, "de")
        assert _status(client, "de") == {"available": True, "shows_words": True}
        assert _status(client, "en") == {"available": False}
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(TRANSCRIPTION + "?locale=en", headers=HEADERS):
                pass
        assert refused.value.code == 1008
        # The speech check counts as well.
        _checked(audio_store, "de", "en", speech=("en",))
        assert _status(client, "de") == {"available": False}
        assert _status(client, "en") == {"available": True, "shows_words": True}
        # And live playback must be able to decode the speech.
        _checked(audio_store, "de", "en")
        audio_store.put(live_probe=_live_probe("de", "en", playable_locales=["de"]))
        assert _status(client, "de") == {"available": True, "shows_words": True}
        assert _status(client, "en") == {"available": False}


@pytest.mark.parametrize("change", [
    pytest.param({"voice_mode": False}, id="switched-off"),
    pytest.param({"live_probe": None}, id="not-run"),
    pytest.param({"live_probe": {"outcome": "failed", "code": "transcript_mismatch", "locales": []}}, id="failed"),
    pytest.param({"live_probe": {"model": "another-model"}}, id="other-model"),
    pytest.param({"live_probe": {"server": "openai_compatible:" + "0" * 64}}, id="other-server"),
    pytest.param({"live_probe": {"playable_locales": []}}, id="speech-not-playable"),
    pytest.param({"tts_probe": None}, id="speech-not-run"),
])
def test_voice_mode_stays_off_without_a_passed_check(app, audio_store, change):
    _checked(audio_store, "de")
    if change.get("live_probe"):
        change = {"live_probe": _live_probe("de") | change["live_probe"]}
    audio_store.put(**change)
    with TestClient(app) as client:
        assert _status(client, "de") == {"available": False}
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(TRANSCRIPTION + "?locale=de", headers=HEADERS):
                pass
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(TURN, headers=HEADERS):
                pass


def test_the_settings_say_what_voice_mode_is_missing(app, audio_store, monkeypatch):
    with TestClient(app) as client:
        body = client.get(SETTINGS, headers=HEADERS).json()
        assert body["voice_mode_supported"] is True and body["voice_mode"]["ready"] is False
        assert (body["live"]["status"], body["live"]["model"]) == ("not_run", MODEL)
        audio_store.put(live_probe=_live_probe(outcome="failed", code="transcript_mismatch"))
        assert client.get(SETTINGS, headers=HEADERS).json()["live"] | {"checked_at": None} == {
            "status": "failed", "model": MODEL, "probed_model": MODEL, "resolved_model": None, "checked_at": None,
            "code": "transcript_mismatch", "locales": [], "playable_locales": ["de", "en"]}
        _checked(audio_store, "de", on=False)
        body = client.get(SETTINGS, headers=HEADERS).json()
        assert body["voice_mode"]["ready"] is True and body["live"]["locales"] == ["de"]
        monkeypatch.setattr(realtime_env, "audio_realtime_model", "")
        body = client.get(SETTINGS, headers=HEADERS).json()
        assert (body["voice_mode_supported"], body["voice_mode"]["ready"], body["live"]) == (False, False, None)


async def test_turning_voice_mode_on_needs_the_settings_and_the_check(audio_store, monkeypatch):
    from db.accessors import audio_settings

    from api.routers.api.v1.settings.audio.route import _READY

    with pytest.raises(audio_settings.NotReady):
        await audio_settings.enable("voice_mode", 1, _READY["voice_mode"])
    _checked(audio_store, "de", on=False)
    assert (await audio_settings.enable("voice_mode", 1, _READY["voice_mode"])).voice_mode is True


# --- Device check --------------------------------------------------------------------------------


@pytest.mark.parametrize(("texts", "locales", "code"), [
    (("Eine gelbe Ente schwimmt im Teich.", "A yellow duck swims in the pond."), ["de", "en"], None),
    (("A yellow duck swims in the pond.", "A yellow duck swims in the pond."), ["en"], None),
    (("Etwas ganz anderes hier.", "Something else entirely here."), [], "transcript_mismatch"),
])
def test_the_device_check_runs_both_samples_through_a_live_session(
    app, audio_store, recognizer, decoded, loud_is_speech, texts, locales, code,
):
    fake = recognizer(*texts)
    mp3 = (SAMPLES / "device-sample.mp3").read_bytes()
    with TestClient(app) as client, respx.mock() as router:
        router.post(SPEECH_BASE + "/audio/speech").mock(return_value=httpx.Response(200, content=mp3))
        router.post(SPEECH_BASE + "/audio/transcriptions").mock(return_value=httpx.Response(200, json={"text": "x"}))
        body = client.post("/api/v1/audio/device-test/inference", headers=HEADERS).json()
    assert body["stored"] is True
    assert (body["live"]["outcome"], body["live"]["matches_sample"], body["live"]["locales"]) == ("passed", bool(locales), locales)
    assert [session["audio"]["input"]["transcription"]["language"] for session in fake.sessions] == ["de", "de", "en", "en"]
    assert all(len(audio) > 48_000 for audio in fake.audio)
    stored = audio_store.row.live_probe
    assert (stored["outcome"], stored["code"], stored["locales"]) == ("passed" if locales else "failed", code, locales)
    assert stored["model"] == MODEL and "127.0.0.1" not in json.dumps(stored)
    assert body["live"]["playable_locales"] == stored["playable_locales"] == ["de", "en"]


def test_speech_that_live_playback_cannot_decode_keeps_only_voice_mode_off(
    app, audio_store, recognizer, decoded, loud_is_speech,
):
    recognizer("Eine gelbe Ente schwimmt im Teich.", "A yellow duck swims in the pond.")
    mp3 = (SAMPLES / "device-sample.mp3").read_bytes()
    with TestClient(app) as client, respx.mock() as router:
        # The German voice returns something MP3-shaped without audio.
        router.post(SPEECH_BASE + "/audio/speech").mock(
            side_effect=[httpx.Response(200, content=UNDECODABLE), httpx.Response(200, content=mp3)])
        router.post(SPEECH_BASE + "/audio/transcriptions").mock(return_value=httpx.Response(200, json={"text": "x"}))
        body = client.post("/api/v1/audio/device-test/inference", headers=HEADERS).json()
        # Read-aloud keeps its rule: the browser plays that MP3 itself.
        assert (body["tts"]["outcome"], body["tts"]["locales"]) == ("passed", ["de", "en"])
        assert (body["live"]["locales"], body["live"]["playable_locales"]) == (["de", "en"], ["en"])
        settings = client.get(SETTINGS, headers=HEADERS).json()
        assert settings["read_aloud"]["ready"] is True and settings["tts"]["locales"] == ["de", "en"]
        assert settings["live"]["playable_locales"] == ["en"]
        audio_store.put(voice_mode=True)
        assert _status(client, "de") == {"available": False}
        assert _status(client, "en") == {"available": True, "shows_words": True}


def test_a_device_check_with_a_dead_recognizer_reports_only_a_code(app, audio_store, decoded):
    with TestClient(app) as client, respx.mock() as router:
        router.post(url__startswith=SPEECH_BASE).mock(return_value=httpx.Response(500))
        body = client.post("/api/v1/audio/device-test/inference", headers=HEADERS).json()
    assert body["live"] | {"elapsed_ms": 0} == {
        "outcome": "failed", "code": "audio_unavailable", "model": MODEL, "elapsed_ms": 0, "matches_sample": None, "locales": [],
        "playable_locales": []}
    assert audio_store.row.live_probe["outcome"] == "failed"


# --- A complete voice turn -----------------------------------------------------------------------


def _wait(condition) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "the expected state did not come"
        time.sleep(0.01)


def _hang_up(ws, ended) -> None:
    """Close like a browser. Leaving the test client's context cancels a route that is still cleaning up."""
    ws.close()
    _wait(ended)
    time.sleep(0.05)


def _acknowledge(ws) -> None:
    """Report the reply as played; the turn then saves it and closes the socket."""
    ws.send_json({"event": "playback_finished", "playback": "complete"})
    assert ws.receive_json()["message_id"] == "m"
    with pytest.raises(WebSocketDisconnect):
        ws.receive_json()


@pytest.fixture
def chat(app, monkeypatch):
    """The chat behind a turn: it answers with ``replies`` and then waits while ``hold`` is set."""
    from api.audio import voice_turn
    from api.mail.chat_events import DeltaEvent, DoneEvent, StartEvent
    from api.routers.api.v1.audio.live import turn

    state = SimpleNamespace(replies=["Du hast zwei Termine. ", "Der erste ist um neun."], hold=False, asked=[], closed=False)

    async def events(**options):
        state.asked.append(options["text"])
        try:
            yield StartEvent(conversation_id="c", user_message_id="u", model="test")
            for text in state.replies:
                yield DeltaEvent(text=text)
            if state.hold:
                await asyncio.Event().wait()
            yield DoneEvent(conversation_id="c", message_id="m", stopped=False)
        finally:
            state.closed = True

    monkeypatch.setattr(turn.chat_conversation, "get_conversation", AsyncMock(return_value=object()))
    monkeypatch.setattr(turn, "resolve_context", AsyncMock(return_value=(object(), SimpleNamespace(id="ctx"), None)))
    monkeypatch.setattr(turn, "run_turn_events", events)
    monkeypatch.setattr(voice_turn.chat_context, "is_live", AsyncMock(return_value=True))
    return state


@pytest.fixture
def speech_server(decoded):
    with respx.mock(assert_all_called=False) as router:
        yield router.post(SPEECH_BASE + "/audio/speech").mock(
            return_value=httpx.Response(200, content=(SAMPLES / "device-sample.mp3").read_bytes()))


def _events(ws, last: str) -> list[dict]:
    """The turn's events up to ``last``; failed speech or an early end fails at once."""
    events = [ws.receive_json()]
    while events[-1]["event"] != last:
        assert events[-1]["event"] not in ("error", "voice_audio_error", "voice_audio_end"), events[-1]
        events.append(ws.receive_json())
    return events


def _ask(client, text: str):
    socket = client.websocket_connect(TURN, headers=HEADERS)
    return socket, {"conversation_id": "c", "text": text, "voice_response": True, "locale": "de"}


def test_a_complete_turn_from_spoken_words_to_spoken_sentences(
    app, audio_store, recognizer, loud_is_speech, chat, speech_server, caplog,
):
    from api.routers.api.v1.audio.live import transcription

    caplog.set_level(logging.DEBUG)
    question = "Was steht heute an"
    fake = recognizer(question)
    _checked(audio_store, "de")
    pcm = SPOKEN + PAUSE
    with TestClient(app) as client:
        with client.websocket_connect(TRANSCRIPTION + "?locale=de", headers=HEADERS) as ws:
            for offset in range(0, len(pcm), 8192):
                ws.send_bytes(pcm[offset:offset + 8192])
            heard = [ws.receive_json()]
            while heard[-1]["type"] != "turn.end":
                heard.append(ws.receive_json())
            _hang_up(ws, lambda: not transcription._slot.locked())
        assert _text(heard).strip() == question

        socket, request = _ask(client, _text(heard).strip())
        with socket as ws:
            ws.send_json(request)
            events = _events(ws, "voice_audio_end")
            _acknowledge(ws)
    assert chat.asked == [question]
    assert len(fake.audio) == 1
    spoken = [json.loads(call.request.content)["input"].strip() for call in speech_server.calls]
    assert spoken == ["Du hast zwei Termine.", "Der erste ist um neun."]
    assert sum(event["event"] == "voice_audio" for event in events) > 2
    for private in (question, "zwei Termine", KEY, fake.url, "audio.example.test", MODEL):
        assert private not in caplog.text


def test_interrupting_a_reply_stops_the_chat_and_the_speech(app, audio_store, recognizer, chat, speech_server):
    """The browser interrupts by closing the turn socket; the next turn starts right away."""
    recognizer()
    _checked(audio_store, "de")
    chat.hold = True
    with TestClient(app) as client:
        socket, request = _ask(client, "Was steht an")
        with socket as ws:
            ws.send_json(request)
            _events(ws, "voice_audio")
            _hang_up(ws, lambda: chat.closed)
        sent = len(speech_server.calls)
        chat.hold = False
        socket, request = _ask(client, "Und morgen")
        with socket as ws:
            ws.send_json(request)
            _events(ws, "voice_audio_end")
            _acknowledge(ws)
    assert sent <= 2 and len(speech_server.calls) == sent + 2
    assert chat.asked == ["Was steht an", "Und morgen"]


def test_turning_voice_mode_off_ends_a_running_reply(app, audio_store, recognizer, chat, speech_server):
    recognizer()
    _checked(audio_store, "de")
    chat.hold = True
    with TestClient(app) as client:
        socket, request = _ask(client, "Was steht an")
        with socket as ws:
            ws.send_json(request)
            _events(ws, "voice_audio")
            audio_store.put(voice_mode=False)
            event = ws.receive_json()
            while event["event"] == "voice_audio":
                event = ws.receive_json()
            assert (event["event"], event["code"]) == ("error", "context_revoked")
        _wait(lambda: chat.closed)


def test_turning_voice_mode_off_stops_reading_a_saved_reply_aloud(app, audio_store, decoded, monkeypatch):
    """``audio_live_speech`` sends a saved reply in pieces; none follows once voice mode is off."""
    from api.routers.api.v1.audio.live import speech

    _checked(audio_store, "de")
    monkeypatch.setattr(speech, "_visible_reply", AsyncMock(return_value=" ".join(["Beispielwort"] * 120)))
    body = {"conversation_id": "c", "message_id": "m", "locale": "de"}
    sent, turn_off = [], True

    def answer(request):
        sent.append(json.loads(request.content)["input"])
        if turn_off:
            audio_store.put(voice_mode=False)
        return httpx.Response(200, content=(SAMPLES / "device-sample.mp3").read_bytes())

    with TestClient(app) as client, respx.mock() as router:
        router.post(SPEECH_BASE + "/audio/speech").mock(side_effect=answer)
        stopped = client.post("/api/v1/audio/live/speech", json=body, headers=HEADERS)
        assert stopped.status_code == 200 and len(stopped.content) == 36_000 * 4  # the piece already requested
        assert len(sent) == 1
        turn_off = False
        audio_store.put(voice_mode=True)
        whole = client.post("/api/v1/audio/live/speech", json=body, headers=HEADERS)
    pieces = len(sent) - 1
    assert pieces > 2 and len(whole.content) == pieces * 36_000 * 4


def test_turning_voice_mode_off_ends_a_running_transcription(app, audio_store, recognizer, loud_is_speech, monkeypatch):
    from api.routers.api.v1.audio.live import transcription

    monkeypatch.setattr(transcription, "_SWITCH_RECHECK_SECONDS", 0.05)
    recognizer("Was steht heute an")
    _checked(audio_store, "de")
    with TestClient(app) as client:
        with client.websocket_connect(TRANSCRIPTION + "?locale=de", headers=HEADERS) as ws:
            for offset in range(0, len(SPOKEN), 8192):
                ws.send_bytes(SPOKEN[offset:offset + 8192])
            assert ws.receive_json()["type"] == "turn.start"
            audio_store.put(voice_mode=False)
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    ws.receive_json()
    assert closed.value.code == 1008


def test_the_own_path_keeps_the_owner_and_origin_checks(app, audio_store, recognizer):
    fake = recognizer()
    _checked(audio_store, "de")
    with TestClient(app) as client:
        for path in (TRANSCRIPTION, TURN):
            for change in ({"origin": "https://other.example"}, {"x-auth-request-user": "someone-else-test-only"},
                           {"x-liam-proxy-secret": "wrong-test-only"}):
                with pytest.raises((WebSocketDisconnect, WebSocketDenialResponse)):
                    with client.websocket_connect(path, headers=HEADERS | change):
                        pass
    assert fake.queries == []
