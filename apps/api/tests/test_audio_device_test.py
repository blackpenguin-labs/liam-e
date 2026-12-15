"""The device check uses the owner boundary, has no expiry, and stores only codes, models and limits;
only its explicit model probe runs inference."""

from contextlib import asynccontextmanager
from datetime import datetime
import json
import logging

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from api.audio.access import get_audio_owner_verifier
from api.audio.errors import audio_error
from api.audio.provider import get_audio_provider
from api.routers.api.v1.audio.device_test import route as device_route
from api.routers.api.v1.audio.transcriptions import get_transcription_slot
from conftest import build_app
from env.audio import env
from support.audio_store import STT_LIMITS, TTS_LIMITS
from test_audio_transcriptions import REQUEST_ID, recording

PATH = "/api/v1/audio/device-test"


@pytest.fixture
def owner(monkeypatch) -> TestClient:
    async def verified_owner(request):
        return True

    @asynccontextmanager
    async def available():
        yield True

    def forbidden_provider():
        pytest.fail("The device test must not use the live audio provider")

    monkeypatch.setattr(env, "audio_stt_model", "voxtral-mini-transcribe-3")
    monkeypatch.setattr(env, "audio_tts_model", "voxtral-mini-tts-3-0")
    app = build_app()
    app.dependency_overrides[get_audio_owner_verifier] = lambda: verified_owner
    app.dependency_overrides[get_transcription_slot] = lambda: available
    app.dependency_overrides[get_audio_provider] = forbidden_provider
    return TestClient(app)


def test_the_device_check_is_open_and_does_not_release_regular_audio(owner) -> None:
    response = owner.get(PATH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "sample_text": "Eine gelbe Ente schwimmt im Teich.", "format": "audio/webm;codecs=opus", "app_limits": STT_LIMITS,
    }
    capabilities = owner.get("/api/v1/audio/capabilities").json()
    assert capabilities["stt"]["status"] == capabilities["tts"]["status"] == "unavailable"


@pytest.mark.parametrize("until", ["2026-01-01T00:00:00Z", "invalid", ""])
def test_a_leftover_expiry_variable_is_ignored(owner, monkeypatch, until) -> None:
    """The removed `AUDIO_DEVICE_TEST_UNTIL` neither closes nor opens anything (#228)."""
    from env.audio import Env

    monkeypatch.setenv("AUDIO_DEVICE_TEST_UNTIL", until)
    assert not hasattr(Env(), "audio_device_test_until")
    assert owner.get(PATH).status_code == 200
    assert owner.get(PATH + "/sample").status_code == 200


def test_device_check_routes_reject_unverified_callers(client) -> None:
    assert client.get(PATH).status_code == 401
    assert client.get(PATH + "/sample").status_code == 401
    assert client.post(PATH + "/recording", content=b"ignored").status_code == 401
    with respx.mock() as outbound:
        assert client.post(PATH + "/inference").status_code == 401
    assert not outbound.calls


def test_recording_uses_real_validation_but_returns_only_the_fixed_sample(owner, recording) -> None:
    with respx.mock(assert_all_mocked=True) as outbound:
        response = owner.post(
            PATH + "/recording", files={"file": ("sample.webm", recording, "audio/webm")},
            data={"request_id": REQUEST_ID, "language": "de"},
        )
    assert response.status_code == 200
    assert response.json() == {"request_id": REQUEST_ID, "text": "Eine gelbe Ente schwimmt im Teich."}
    assert response.headers["cache-control"] == "no-store"
    assert not outbound.calls


def test_invalid_recording_is_rejected_on_the_device_path(owner) -> None:
    response = owner.post(
        PATH + "/recording", files={"file": ("invalid.webm", b"not media", "audio/webm")},
        data={"request_id": REQUEST_ID},
    )
    assert response.status_code == 415
    assert response.json()["detail"]["code"] == "audio_format_unsupported"


def test_sample_download_serves_local_mpeg_audio(owner) -> None:
    with respx.mock(assert_all_mocked=True) as outbound:
        response = owner.get(PATH + "/sample")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"] == "audio/mpeg"
    assert 1000 < len(response.content) < 32 * 1024
    assert not outbound.calls


SAMPLE = "Eine gelbe Ente schwimmt im Teich."
ONE_WORD_OFF = "Eine gelbe Ente schwingt im Teich."
TRANSCRIPT = "eine gelbe Ente schwimmt im Teich"
MP3 = b"ID3" + b"\x00" * 2045


class FakeAudio:
    """Records the smoke's provider calls. Mistral is never contacted."""

    def __init__(self, *, transcript=TRANSCRIPT, stt_error=None, tts_error=None):
        self.transcript, self.stt_error, self.tts_error = transcript, stt_error, tts_error
        self.transcriptions: list[dict] = []
        self.syntheses: list[dict] = []

    async def transcribe(self, data, *, kind, model, language):
        self.transcriptions.append({"data": data, "kind": kind, "model": model, "language": language})
        if self.stt_error:
            raise audio_error(self.stt_error)
        return self.transcript, "voxtral-mini-transcribe-3-0"

    async def synthesize(self, text, *, model, limits, locale="en", pace="normal", voice=None):
        self.syntheses.append({"text": text, "model": model, "limits": limits.model_dump(), "locale": locale,
                               "pace": pace, "voice": voice})
        if self.tts_error:
            raise audio_error(self.tts_error)
        return MP3


@pytest.fixture
def smoke(owner, monkeypatch):
    """The owner client with a fake provider. The validator is stubbed; one test runs the real one."""

    def install(audio: FakeAudio, *, report=None) -> FakeAudio:
        monkeypatch.setattr(device_route, "check_recording",
                            lambda kind, file: report or {"status": "accepted", "probe": kind})
        owner.app.dependency_overrides[get_audio_provider] = lambda: audio
        return audio

    return install


def run_smoke(owner):
    with respx.mock() as outbound:
        response = owner.post(PATH + "/inference")
    assert not outbound.calls
    return response


def test_inference_smoke_sends_only_the_bundled_fixtures_and_returns_no_content(owner, smoke, caplog, audio_store) -> None:
    audio = smoke(FakeAudio())
    caplog.set_level(logging.DEBUG)
    response = run_smoke(owner)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["stt"] == {
        "outcome": "passed", "code": None, "model": "voxtral-mini-transcribe-3",
        "elapsed_ms": body["stt"]["elapsed_ms"], "reported_model": "voxtral-mini-transcribe-3-0",
        "matches_sample": True, "locales": None,
    }
    assert body["tts"] == {
        "outcome": "passed", "code": None, "model": "voxtral-mini-tts-3-0",
        "elapsed_ms": body["tts"]["elapsed_ms"], "audio_bytes": len(MP3), "locales": None,
    }
    assert body["stt"]["elapsed_ms"] >= 0 and body["tts"]["elapsed_ms"] >= 0
    assert datetime.fromisoformat(body["checked_at"]).utcoffset() is not None
    # Neither the transcript nor the sample sentence leaves the server or reaches the logs.
    for text in (TRANSCRIPT, SAMPLE, "gelbe"):
        assert text not in response.text
        assert text not in caplog.text

    fixture = device_route._SAMPLE_RECORDING.read_bytes()
    assert audio.transcriptions == [
        {"data": fixture, "kind": "webm", "model": "voxtral-mini-transcribe-3", "language": "de"},
    ]
    assert audio.syntheses == [{
        "text": SAMPLE, "model": "voxtral-mini-tts-3-0", "locale": "de", "pace": "normal", "voice": None,
        "limits": {"max_input_characters": 500, "max_response_bytes": 1_000_000, "timeout_seconds": 20},
    }]
    assert body["stored"] is True
    # The stored results carry models, time, outcome, formats and limits, never text or audio.
    stored = audio_store.row
    assert stored.stt_probe == {
        "model": "voxtral-mini-transcribe-3", "resolved_model": "voxtral-mini-transcribe-3-0",
        "checked_at": stored.stt_probe["checked_at"], "outcome": "passed", "code": None,
        "formats": ["audio/webm;codecs=opus"], "app_limits": STT_LIMITS,
    }
    assert stored.tts_probe == {
        "model": "voxtral-mini-tts-3-0", "resolved_model": None, "checked_at": stored.tts_probe["checked_at"],
        "outcome": "passed", "code": None, "formats": ["audio/mpeg"], "app_limits": TTS_LIMITS,
    }
    assert datetime.fromisoformat(stored.stt_probe["checked_at"]) == datetime.fromisoformat(body["checked_at"])
    for text in (TRANSCRIPT, SAMPLE, "gelbe"):
        assert text not in repr(stored.model_dump())
    # A passed probe never switches anything on.
    assert (stored.voice_mode, stored.dictation, stored.read_aloud, stored.revision) == (False, False, False, 1)
    capabilities = owner.get("/api/v1/audio/capabilities").json()
    assert capabilities["stt"]["reason"] == capabilities["tts"]["reason"] == "switched_off"


def test_a_different_transcript_is_reported_without_its_text(owner, smoke, audio_store) -> None:
    smoke(FakeAudio(transcript="Ein grüner Frosch quakt synthetisch."))
    response = run_smoke(owner)
    assert response.json()["stt"]["outcome"] == "passed"
    assert response.json()["stt"]["matches_sample"] is False
    assert "Frosch" not in response.text
    # A transcript that does not match the sample is not a passed probe.
    stored = audio_store.row.stt_probe
    assert (stored["outcome"], stored["code"], stored["formats"]) == ("failed", "transcript_mismatch", [])
    assert "Frosch" not in repr(audio_store.row.model_dump())


def test_mistral_still_needs_the_exact_words(owner, smoke, audio_store) -> None:
    smoke(FakeAudio(transcript=ONE_WORD_OFF))
    assert run_smoke(owner).json()["stt"]["matches_sample"] is False
    assert audio_store.row.stt_probe["outcome"] == "failed" and "locales" not in audio_store.row.stt_probe


@pytest.mark.parametrize(("transcript", "passes"), [
    (SAMPLE, True),
    (ONE_WORD_OFF, True),
    ("Eine gelbe Ende schwingt im Teich.", False),
    ("Eine gelbe Ente im Teich.", False),
    ("Eine gelbe Ente schwimmt im im Teich.", False),
    ("A yellow duck swims in the pond.", False),
    ("", False),
])
def test_an_own_server_passes_german_with_at_most_one_misheard_word(
    owner, smoke, monkeypatch, audio_store, transcript, passes,
) -> None:
    from env.audio_server import env as server_env

    monkeypatch.setattr(server_env, "audio_provider", "openai_compatible")
    monkeypatch.setattr(server_env, "audio_base_url", "https://audio.example.test/v1")
    monkeypatch.setattr(env, "audio_stt_model", "whisper-test")
    monkeypatch.setattr(env, "audio_tts_model", "voice-test")
    audio = smoke(FakeAudio())

    async def transcribe(data, *, kind, model, language):
        return transcript if language == "de" else "unrelated", model

    monkeypatch.setattr(audio, "transcribe", transcribe)
    stt = run_smoke(owner).json()["stt"]
    locales = ["de"] if passes else []
    assert (stt["matches_sample"], stt["locales"]) == (passes, locales)
    stored = audio_store.row.stt_probe
    assert (stored["outcome"], stored["locales"]) == ("passed" if passes else "failed", locales)
    # The settings can name the languages of a failed check too.
    assert owner.get("/api/v1/settings/audio").json()["stt"]["locales"] == locales


@pytest.mark.parametrize(("stt_error", "tts_error"), [
    ("audio_timeout", None),
    (None, "audio_unavailable"),
    ("audio_rate_limited", "audio_timeout"),
])
def test_each_capability_fails_independently(owner, smoke, audio_store, stt_error, tts_error) -> None:
    audio = smoke(FakeAudio(stt_error=stt_error, tts_error=tts_error))
    response = run_smoke(owner)
    assert response.status_code == 200
    stt, tts = response.json()["stt"], response.json()["tts"]
    assert (stt["outcome"], stt["code"]) == (("failed", stt_error) if stt_error else ("passed", None))
    assert (tts["outcome"], tts["code"]) == (("failed", tts_error) if tts_error else ("passed", None))
    if stt_error:
        assert stt["reported_model"] is None and stt["matches_sample"] is None
    if tts_error:
        assert tts["audio_bytes"] is None
    assert len(audio.transcriptions) == len(audio.syntheses) == 1
    stored = audio_store.row
    assert (stored.stt_probe["outcome"], stored.stt_probe["code"]) == (stt["outcome"], stt["code"])
    assert (stored.tts_probe["outcome"], stored.tts_probe["code"]) == (tts["outcome"], tts["code"])


def test_invalid_model_configuration_skips_only_that_provider_call(owner, smoke, monkeypatch, audio_store) -> None:
    audio = smoke(FakeAudio())
    monkeypatch.setattr(env, "audio_stt_model", "not-a-voxtral-model")
    body = run_smoke(owner).json()
    assert body["stt"] == {
        "outcome": "failed", "code": "invalid_model_configuration", "model": None, "elapsed_ms": 0,
        "reported_model": None, "matches_sample": None, "locales": None,
    }
    assert body["tts"]["outcome"] == "passed"
    assert not audio.transcriptions and len(audio.syntheses) == 1
    # Without a valid model there is nothing to store for speech recognition.
    assert audio_store.row.stt_probe is None and audio_store.row.tts_probe["outcome"] == "passed"


def test_a_rejected_fixture_is_never_sent(owner, smoke) -> None:
    audio = smoke(FakeAudio(), report={"status": "rejected", "reason": "tool_unavailable"})
    body = run_smoke(owner).json()
    assert (body["stt"]["outcome"], body["stt"]["code"], body["stt"]["elapsed_ms"]) == ("failed", "recording_rejected", 0)
    assert body["tts"]["outcome"] == "passed"
    assert not audio.transcriptions


def test_a_busy_or_unavailable_slot_stops_before_any_provider_call(owner, smoke, audio_store) -> None:
    audio = smoke(FakeAudio())

    @asynccontextmanager
    async def busy():
        yield False

    owner.app.dependency_overrides[get_transcription_slot] = lambda: busy
    response = run_smoke(owner)
    assert response.status_code == 429
    assert response.json()["detail"]["code"] == "audio_rate_limited"

    @asynccontextmanager
    async def broken():
        raise OSError("lock unavailable")
        yield True

    owner.app.dependency_overrides[get_transcription_slot] = lambda: broken
    response = run_smoke(owner)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "audio_unavailable"
    assert not audio.transcriptions and not audio.syntheses
    assert audio_store.row is None


def test_results_that_cannot_be_stored_are_still_returned(owner, smoke, audio_store, caplog) -> None:
    from sqlalchemy.exc import OperationalError

    smoke(FakeAudio())
    audio_store.failure = OperationalError("INSERT", {}, Exception("test-only"))
    response = run_smoke(owner)
    assert response.status_code == 200
    assert (response.json()["stored"], response.json()["stt"]["outcome"]) == (False, "passed")
    assert "probe=not_stored" in caplog.text


def _upload(owner, size: int):
    return owner.post(
        PATH + "/recording", files={"file": ("limit.webm", bytes(size), "audio/webm;codecs=opus")},
        data={"request_id": REQUEST_ID},
    )


def test_a_full_size_upload_stores_a_passed_upload_limit_check(owner, audio_store) -> None:
    from api.audio.containers import MAX_BYTES

    for size, status, code in ((MAX_BYTES, 415, "audio_format_unsupported"), (MAX_BYTES + 1, 413, "audio_too_large")):
        audio_store.row = None
        response = _upload(owner, size)
        assert (response.status_code, response.json()["detail"]["code"]) == (status, code)
        stored = audio_store.row.upload_limit
        assert stored == {"checked_at": stored["checked_at"], "app_limits": STT_LIMITS}
        assert audio_store.row.revision == 1 and not audio_store.row.dictation


def test_a_smaller_upload_stores_no_upload_limit_check(owner, audio_store) -> None:
    from api.audio.containers import MAX_BYTES

    response = _upload(owner, MAX_BYTES - 1)
    assert response.status_code == 415
    assert audio_store.row is None
    assert owner.get("/api/v1/settings/audio").json()["upload_limit"]["status"] == "not_run"


def test_an_upload_limit_check_that_cannot_be_stored_keeps_the_app_answer(owner, audio_store, caplog) -> None:
    from sqlalchemy.exc import OperationalError

    from api.audio.containers import MAX_BYTES

    audio_store.failure = OperationalError("INSERT", {}, Exception("test-only"))
    response = _upload(owner, MAX_BYTES)
    assert (response.status_code, response.json()["detail"]["code"]) == (415, "audio_format_unsupported")
    assert "upload_limit=not_stored" in caplog.text


def test_bundled_recording_passes_the_production_validator(recording) -> None:
    # `recording` is requested only for its skip: the validator needs FFmpeg with the fd protocol.
    with device_route._SAMPLE_RECORDING.open("rb") as fixture:
        report = device_route.check_recording("webm", fixture)
    assert report["status"] == "accepted"
    assert 1 < report["decoded_seconds"] < 5
    assert report["bytes"] < 32 * 1024


def test_device_check_passes_against_an_openai_compatible_speech_server(owner, monkeypatch, audio_store) -> None:
    """#257: the real provider against a fake server stores passed probes for non-Voxtral model IDs."""
    from api.audio.provider import OpenAICompatibleAudio
    from env.audio_server import env as server_env

    stt, tts = "Systran/faster-whisper-small", "speaches-ai/Kokoro-82M-v1.0-ONNX"
    monkeypatch.setattr(server_env, "audio_provider", "openai_compatible")
    monkeypatch.setattr(server_env, "audio_base_url", "https://audio.example.test/v1")
    # Both voices explicitly, so a local AUDIO_TTS_VOICE_EN cannot change which languages are checked (#307).
    monkeypatch.setattr(server_env, "audio_tts_voice_de", "de_voice")
    monkeypatch.setattr(server_env, "audio_tts_voice_en", "en_voice")
    monkeypatch.setattr(env, "audio_stt_model", stt)
    monkeypatch.setattr(env, "audio_tts_model", tts)
    monkeypatch.setattr(device_route, "check_recording", lambda kind, file: {"status": "accepted", "probe": kind})
    owner.app.dependency_overrides[get_audio_provider] = lambda: OpenAICompatibleAudio()
    with respx.mock(assert_all_called=True) as server:
        server.post("https://audio.example.test/v1/audio/transcriptions").mock(
            return_value=httpx.Response(200, json={"text": SAMPLE}))
        speech = server.post("https://audio.example.test/v1/audio/speech").mock(return_value=httpx.Response(200, content=MP3))
        response = owner.post(PATH + "/inference")

    assert response.status_code == 200
    body = response.json()
    assert (body["stt"]["outcome"], body["stt"]["model"], body["stt"]["matches_sample"]) == ("passed", stt, True)
    assert (body["tts"]["outcome"], body["tts"]["model"]) == ("passed", tts)
    assert [json.loads(call.request.content)["voice"] for call in speech.calls] == ["de_voice", "en_voice"]
    assert audio_store.row.tts_probe["locales"] == ["de", "en"]
    assert audio_store.row.stt_probe["model"] == stt and audio_store.row.stt_probe["outcome"] == "passed"
    assert audio_store.row.tts_probe["model"] == tts and audio_store.row.tts_probe["outcome"] == "passed"
    capabilities = owner.get("/api/v1/audio/capabilities").json()
    assert capabilities["stt"]["model"] == stt and capabilities["tts"]["model"] == tts
    assert capabilities["stt"]["reason"] == capabilities["tts"]["reason"] == "switched_off"


def test_an_english_only_speech_server_passes_the_speech_check(owner, monkeypatch, audio_store) -> None:
    """#296: a server with no German voice (Kokoro) is probed in English."""
    from api.audio.provider import OpenAICompatibleAudio
    from api.audio.voices import SAMPLES
    from env.audio_server import env as server_env

    monkeypatch.setattr(server_env, "audio_provider", "openai_compatible")
    monkeypatch.setattr(server_env, "audio_base_url", "https://audio.example.test/v1")
    monkeypatch.setattr(server_env, "audio_tts_voice_de", "")
    monkeypatch.setattr(server_env, "audio_tts_voice_en", "en_voice")
    monkeypatch.setattr(env, "audio_stt_model", "Systran/faster-whisper-small")
    monkeypatch.setattr(env, "audio_tts_model", "speaches-ai/Kokoro-82M-v1.0-ONNX")
    monkeypatch.setattr(device_route, "check_recording", lambda kind, file: {"status": "accepted", "probe": kind})
    owner.app.dependency_overrides[get_audio_provider] = lambda: OpenAICompatibleAudio()
    with respx.mock(assert_all_called=True) as server:
        # An English-only recognizer (#298): the German sample is not recognized, the English one is.
        stt = server.post("https://audio.example.test/v1/audio/transcriptions").mock(side_effect=[
            httpx.Response(200, json={"text": "a jello dark"}),
            httpx.Response(200, json={"text": "A yellow duck swims in the pond."})])
        speech = server.post("https://audio.example.test/v1/audio/speech").mock(return_value=httpx.Response(200, content=MP3))
        response = owner.post(PATH + "/inference")

    body = response.json()
    assert body["tts"]["outcome"] == "passed" and body["tts"]["locales"] == ["en"]
    assert body["stt"]["matches_sample"] is True and body["stt"]["locales"] == ["en"]
    assert [call.request.content.count(b'name="language"') for call in stt.calls] == [1, 1]
    assert speech.call_count == 1
    sent = json.loads(speech.calls.last.request.content)
    assert (sent["voice"], sent["input"]) == ("en_voice", SAMPLES["en"])
    assert audio_store.row.tts_probe["server"].startswith("openai_compatible:")
    assert "example" not in audio_store.row.tts_probe["server"]
    assert audio_store.row.tts_probe["locales"] == ["en"] and audio_store.row.stt_probe["locales"] == ["en"]
    assert owner.get("/api/v1/audio/capabilities").json()["tts"]["reason"] == "switched_off"
