"""Dictation and read-aloud against a fake OpenAI-compatible speech server (#257).

The provider sends only the configured models and voices, keeps the existing size and time bounds,
answers with the same refusal codes as Mistral and never logs audio, text or the key. The Studio
default stays Mistral.
"""

import json
import logging

from fastapi import HTTPException
import httpx
import pytest
import respx

from api.audio import provider, server, voices
from api.audio.capabilities import SpeechLimitsOut
from env.audio import env as audio_env
import env.audio_server as audio_server_settings
from env.audio_server import env as server_env
from env.deployment import env as deployment_env

BASE = "https://audio.example.test/v1"
STT = "Systran/faster-whisper-small"
TTS = "speaches-ai/Kokoro-82M-v1.0-ONNX"
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00synthetic-media-fixture"
LIMITS = SpeechLimitsOut(max_input_characters=500, max_response_bytes=1000, timeout_seconds=20)
SECRET_TEXT = "synthetic-transcript-marker"
KEY = "test-only-audio-key"


@pytest.fixture(autouse=True)
def speech_server(monkeypatch):
    monkeypatch.setattr(server_env, "audio_provider", "openai_compatible")
    monkeypatch.setattr(server_env, "audio_base_url", BASE)
    monkeypatch.setattr(server_env, "audio_allow_insecure_http", False)
    monkeypatch.setattr(server_env, "audio_tts_voice_de", "de_voice")
    monkeypatch.setattr(server_env, "audio_tts_voice_en", "en_voice")
    monkeypatch.setattr(audio_env, "audio_stt_model", STT)
    monkeypatch.setattr(audio_env, "audio_tts_model", TTS)
    monkeypatch.setattr(audio_server_settings, "_found_key", None)
    monkeypatch.delenv("AUDIO_API_KEY", raising=False)
    voices.reset_cache()
    yield
    voices.reset_cache()


def _code(error: pytest.ExceptionInfo[HTTPException]) -> str:
    return error.value.detail["code"]


def test_provider_follows_the_profile_unless_set(monkeypatch):
    monkeypatch.setattr(server_env, "audio_provider", None)
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    assert server.provider_name() == "mistral"
    assert isinstance(provider.get_audio_provider(), provider.MistralAudio)
    assert server.live_voice_supported()
    monkeypatch.setattr(deployment_env, "deployment_profile", "selfhosted")
    assert server.provider_name() == "openai_compatible"
    assert isinstance(provider.get_audio_provider(), provider.OpenAICompatibleAudio)
    assert not server.live_voice_supported()
    monkeypatch.setattr(server_env, "audio_provider", "mistral")
    assert server.provider_name() == "mistral"


def test_models_are_checked_per_provider(monkeypatch):
    assert server.valid_model(STT) and server.valid_model(TTS)
    assert not server.valid_model("some-other/model")
    assert not server.valid_model("model with spaces")
    monkeypatch.setattr(server_env, "audio_provider", "mistral")
    assert not server.valid_model(STT)
    assert server.valid_model("voxtral-mini-transcribe-3")


@pytest.mark.anyio
async def test_transcription_sends_the_configured_model_and_returns_it(monkeypatch, caplog):
    monkeypatch.setenv("AUDIO_API_KEY", KEY)
    caplog.set_level(logging.DEBUG)
    with respx.mock(assert_all_called=True) as router:
        route = router.post(BASE + "/audio/transcriptions").mock(
            return_value=httpx.Response(200, json={"text": f"  {SECRET_TEXT}  "}))
        text, model = await provider.OpenAICompatibleAudio().transcribe(b"webm-bytes", kind="webm", model=STT, language="de")

    assert (text, model) == (SECRET_TEXT, STT)
    sent = route.calls.last.request
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    body = sent.content
    assert b'name="model"\r\n\r\n' + STT.encode() in body
    assert b'name="language"\r\n\r\nde' in body
    assert b'name="response_format"\r\n\r\njson' in body
    assert b'filename="recording.webm"' in body
    assert SECRET_TEXT not in caplog.text and KEY not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(("answer", "code"), [
    (httpx.Response(200, json={"text": "   "}), "audio_empty"),
    (httpx.Response(200, json={"words": []}), "audio_unavailable"),
    (httpx.Response(200, content=b"not json"), "audio_unavailable"),
    (httpx.Response(429), "audio_rate_limited"),
    (httpx.Response(504), "audio_timeout"),
    (httpx.Response(500, text=SECRET_TEXT), "audio_unavailable"),
    (httpx.Response(200, json={"text": "x" * (300 * 1024)}), "audio_unavailable"),
])
async def test_transcription_failures_use_the_fixed_codes(answer, code):
    with respx.mock() as router:
        router.post(BASE + "/audio/transcriptions").mock(return_value=answer)
        with pytest.raises(HTTPException) as error:
            await provider.OpenAICompatibleAudio().transcribe(b"webm", kind="webm", model=STT, language=None)
    assert _code(error) == code
    assert SECRET_TEXT not in json.dumps(error.value.detail)


@pytest.mark.anyio
async def test_speech_sends_voice_and_speed_but_no_pace_tags():
    with respx.mock(assert_all_called=True) as router:
        route = router.post(BASE + "/audio/speech").mock(return_value=httpx.Response(200, content=MP3))
        audio = await provider.OpenAICompatibleAudio().synthesize("Hallo", model=TTS, limits=LIMITS, locale="de", pace="slow")

    assert audio == MP3
    sent = json.loads(route.calls.last.request.content)
    assert sent == {"model": TTS, "input": "Hallo", "voice": "de_voice", "response_format": "mp3", "speed": 0.85}
    assert "authorization" not in route.calls.last.request.headers


@pytest.mark.anyio
async def test_speech_uses_the_selected_voice_and_normal_pace_sends_no_speed():
    with respx.mock() as router:
        route = router.post(BASE + "/audio/speech").mock(return_value=httpx.Response(200, content=b"\xff\xfb" + b"\x00" * 20))
        await provider.OpenAICompatibleAudio().synthesize("Hi", model=TTS, limits=LIMITS, locale="en", voice="en_voice")
    assert json.loads(route.calls.last.request.content) == {"model": TTS, "input": "Hi", "voice": "en_voice", "response_format": "mp3"}


@pytest.mark.anyio
@pytest.mark.parametrize(("answer", "code"), [
    (httpx.Response(200, content=b"RIFF....WAVE"), "audio_unavailable"),
    (httpx.Response(200, content=b"ID3" + b"\x00" * 1000), "audio_unavailable"),
    (httpx.Response(429), "audio_rate_limited"),
    (httpx.Response(408), "audio_timeout"),
])
async def test_speech_failures_use_the_fixed_codes(answer, code):
    with respx.mock() as router:
        router.post(BASE + "/audio/speech").mock(return_value=answer)
        with pytest.raises(HTTPException) as error:
            await provider.OpenAICompatibleAudio().synthesize("Hallo", model=TTS, limits=LIMITS, locale="de")
    assert _code(error) == code


@pytest.mark.anyio
async def test_nothing_is_sent_for_an_unconfigured_model_voice_or_overlong_text(monkeypatch):
    audio = provider.OpenAICompatibleAudio()
    with respx.mock(assert_all_called=False) as router:
        route = router.post(url__startswith=BASE)
        with pytest.raises(HTTPException) as error:
            await audio.transcribe(b"webm", kind="webm", model="other-model", language=None)
        assert _code(error) == "audio_unavailable"
        with pytest.raises(HTTPException) as error:
            await audio.synthesize("x" * 501, model=TTS, limits=LIMITS)
        assert _code(error) == "audio_text_too_long"
        monkeypatch.setattr(server_env, "audio_tts_voice_de", "")
        with pytest.raises(HTTPException) as error:
            await audio.synthesize("Hallo", model=TTS, limits=LIMITS, locale="de")
        assert _code(error) == "audio_unavailable"
        assert not route.called


@pytest.mark.anyio
@pytest.mark.parametrize("url", [
    "", "http://speech.example.test/v1", "https://user:pw@audio.example.test/v1", "https://audio.example.test/v1?x=1",
])
async def test_an_unsafe_or_missing_base_url_sends_nothing(monkeypatch, url):
    monkeypatch.setattr(server_env, "audio_base_url", url)
    with respx.mock(assert_all_called=False) as router:
        route = router.route()
        with pytest.raises(HTTPException) as error:
            await provider.OpenAICompatibleAudio().synthesize("Hallo", model=TTS, limits=LIMITS)
        assert not route.called
    assert _code(error) == "audio_unavailable"


@pytest.mark.anyio
async def test_plain_http_to_another_host_needs_the_opt_in(monkeypatch):
    monkeypatch.setattr(server_env, "audio_base_url", "http://speech.example.test:8000/v1")
    monkeypatch.setattr(server_env, "audio_allow_insecure_http", True)
    with respx.mock(assert_all_called=True) as router:
        router.post("http://speech.example.test:8000/v1/audio/speech").mock(return_value=httpx.Response(200, content=MP3))
        assert await provider.OpenAICompatibleAudio().synthesize("Hallo", model=TTS, limits=LIMITS) == MP3


@pytest.mark.anyio
async def test_voice_catalogue_is_the_configured_voices(monkeypatch):
    catalogue = await voices.list_voices()
    assert catalogue.verified
    assert [(voice.id, voice.languages) for voice in catalogue.voices] == [("de_voice", ["de"]), ("en_voice", ["en"])]
    assert await voices.effective_voice("en_voice", "de") == "en_voice"
    assert await voices.effective_voice("voice_481", "de") == "de_voice"
    monkeypatch.setattr(server_env, "audio_tts_voice_en", "de_voice")
    assert [(voice.id, voice.languages) for voice in (await voices.list_voices()).voices] == [("de_voice", ["de", "en"])]
    monkeypatch.setattr(server_env, "audio_tts_voice_en", "bad voice")
    assert voices.default_voice("en") == ""


def test_live_voice_stays_off_in_the_selfhosted_profile_even_with_mistral(monkeypatch):
    monkeypatch.setattr(server_env, "audio_provider", "mistral")
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    assert server.live_voice_supported()
    monkeypatch.setattr(deployment_env, "deployment_profile", "selfhosted")
    assert not server.live_voice_supported()


def test_the_fingerprint_names_the_server_without_credentials_or_query(monkeypatch):
    import hashlib

    def digest(canonical: str) -> str:
        return "openai_compatible:" + hashlib.sha256(canonical.encode()).hexdigest()

    first = server.fingerprint()
    assert first == digest("https://audio.example.test/v1") and "example" not in first
    monkeypatch.setattr(server_env, "audio_base_url", "HTTPS://user:pw@Audio.Example.test:8443/v1/?token=x")
    assert server.fingerprint() == digest("https://audio.example.test:8443/v1")
    # #298: a fixed-length digest, so a long path or a routing token never reaches the stored probe.
    monkeypatch.setattr(server_env, "audio_base_url", "https://audio.example.test/" + "a" * 400 + "/route-secret")
    long_one = server.fingerprint()
    monkeypatch.setattr(server_env, "audio_base_url", "https://audio.example.test/" + "a" * 400 + "/other")
    assert len(long_one) == len(first) and long_one != server.fingerprint() and "route-secret" not in long_one
    monkeypatch.setattr(server_env, "audio_provider", "mistral")
    assert server.fingerprint() == "mistral"


@pytest.mark.anyio
async def test_the_http_stack_logs_nothing_about_speech_requests(caplog):
    caplog.set_level(logging.DEBUG)
    with respx.mock() as router:
        router.post(BASE + "/audio/speech").mock(return_value=httpx.Response(200, content=MP3))
        await provider.OpenAICompatibleAudio().synthesize("Hallo", model=TTS, limits=LIMITS, locale="de")
    assert not [record for record in caplog.records if record.name.startswith(("httpx", "httpcore"))]
    assert "audio.example.test" not in caplog.text


@pytest.mark.anyio
async def test_the_catalogue_names_the_configured_defaults(monkeypatch):
    catalogue = await voices.list_voices()
    assert catalogue.defaults.model_dump() == {"de": "de_voice", "en": "en_voice"}
    monkeypatch.setattr(server_env, "audio_tts_voice_de", "")
    assert (await voices.list_voices()).defaults.model_dump() == {"de": "", "en": "en_voice"}


def test_a_probe_counts_only_for_the_server_it_ran_against(monkeypatch):
    from datetime import datetime, timezone

    from api.audio.capabilities import SPEECH_PROBE_LIMITS, SpeechProbe, speech_probe
    from db.models.audio_settings import AudioSettings

    stored = SpeechProbe(model=TTS, checked_at=datetime(2026, 1, 1, tzinfo=timezone.utc), outcome="passed",
                         formats=("audio/mpeg",), app_limits=SPEECH_PROBE_LIMITS, server=server.fingerprint())
    row = AudioSettings(tts_probe=stored.model_dump(mode="json"))
    assert speech_probe(row)[0].status == "passed"
    monkeypatch.setattr(server_env, "audio_base_url", "https://other.example.test/v1")
    out, passed = speech_probe(row)
    assert (out.status, passed) == ("server_changed", None)
    # A probe stored before #296 carries no server and counts as Mistral's.
    legacy = AudioSettings(tts_probe={key: value for key, value in stored.model_dump(mode="json").items() if key != "server"})
    assert speech_probe(legacy)[0].status == "server_changed"
