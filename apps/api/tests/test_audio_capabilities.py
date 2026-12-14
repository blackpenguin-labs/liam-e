"""The owner-only capability contract: switches plus stored device-check results, no provider calls."""

from typing import Any

from fastapi.testclient import TestClient
import pytest
import respx

from conftest import build_app
from support.audio_store import CHECKED_AT, STT_LIMITS, TTS_LIMITS, stt_probe, tts_probe, upload_check

PATH = "/api/v1/audio/capabilities"


@pytest.mark.parametrize(
    ("headers", "expected_status", "expected_detail"),
    [
        ({}, 401, "unauthorized"),
        ({"x-apps-token": "unverified-test-only", "x-api-key": "unverified-test-only"}, 403, "agent_access_disabled"),
        # A gateway token on an app without a configured gateway cannot be checked: fail closed.
        ({"authorization": "Bearer unverified-test-only", "x-space-token": "unverified-test-only"}, 503, "caller_identity_unavailable"),
    ],
)
def test_audio_capabilities_rejects_unverified_owner(
    client: TestClient, headers: dict[str, str], expected_status: int, expected_detail: str
) -> None:
    response = client.get(PATH, headers=headers, params={"owner": "true"})
    assert response.status_code == expected_status
    assert response.json() == {"detail": expected_detail}


@pytest.fixture
def owner_client() -> TestClient:
    from api.audio.access import get_audio_owner_verifier

    async def verified_owner(request):
        return True

    app = build_app()
    app.dependency_overrides[get_audio_owner_verifier] = lambda: verified_owner
    return TestClient(app)


@pytest.fixture
def models(monkeypatch):
    from env.audio import env

    monkeypatch.setattr(env, "audio_stt_model", "voxtral-mini-transcribe-3")
    monkeypatch.setattr(env, "audio_tts_model", "voxtral-mini-tts-3-0")
    return env


def test_audio_capabilities_default_to_switched_off_without_provider_traffic(
    owner_client: TestClient, models, monkeypatch
) -> None:
    from env.mistral import env as mistral_settings

    monkeypatch.setattr(mistral_settings, "mistral_api_key", "provider-secret-test-only")
    with respx.mock(assert_all_mocked=True) as outbound:
        response = owner_client.get(PATH)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "provider-secret-test-only" not in response.text
    assert not outbound.calls
    assert response.json() == {
        "provider": "mistral",
        "stt": {
            "status": "unavailable",
            "reason": "switched_off",
            "model": "voxtral-mini-transcribe-3",
            "resolved_model": None,
            "formats": [],
            "app_limits": STT_LIMITS,
            "checked_at": None,
            "locales": None,
        },
        "tts": {
            "status": "unavailable",
            "reason": "switched_off",
            "model": "voxtral-mini-tts-3-0",
            "resolved_model": None,
            "formats": [],
            "app_limits": None,
            "checked_at": None,
            "locales": None,
        },
    }


def test_switched_on_with_passed_checks_is_available(owner_client: TestClient, models, audio_store) -> None:
    audio_store.passed(stt_probe=stt_probe(resolved_model="voxtral-mini-transcribe-3-test"))

    body = owner_client.get(PATH).json()

    assert body["stt"] | {"app_limits": None} == {
        "status": "available", "reason": None, "model": "voxtral-mini-transcribe-3",
        "resolved_model": "voxtral-mini-transcribe-3-test", "checked_at": CHECKED_AT,
        "formats": ["audio/webm;codecs=opus"], "app_limits": None, "locales": None,
    }
    assert body["tts"] == {
        "status": "available", "reason": None, "model": "voxtral-mini-tts-3-0", "resolved_model": None,
        "checked_at": CHECKED_AT, "formats": ["audio/mpeg"], "app_limits": TTS_LIMITS, "locales": None,
    }


def test_passed_checks_alone_do_not_switch_anything_on(owner_client: TestClient, models, audio_store) -> None:
    audio_store.passed(on=())

    body = owner_client.get(PATH).json()

    assert [(body[name]["status"], body[name]["reason"]) for name in ("stt", "tts")] == [("unavailable", "switched_off")] * 2
    assert body["stt"]["formats"] == [] and body["tts"]["app_limits"] is None


def test_a_failed_tts_probe_does_not_disable_passed_stt(owner_client: TestClient, models, audio_store) -> None:
    audio_store.passed(tts_probe=tts_probe(outcome="failed"))

    body = owner_client.get(PATH).json()

    assert body["stt"]["status"] == "available"
    assert (body["tts"]["status"], body["tts"]["reason"], body["tts"]["formats"]) == ("unavailable", "probe_failed", [])
    assert body["tts"]["checked_at"] == CHECKED_AT


def test_a_failed_stt_probe_does_not_disable_passed_tts(owner_client: TestClient, models, audio_store) -> None:
    audio_store.passed(stt_probe=stt_probe(outcome="failed"))

    body = owner_client.get(PATH).json()

    assert (body["stt"]["status"], body["stt"]["reason"]) == ("unavailable", "probe_failed")
    assert body["tts"]["status"] == "available"
    assert body["tts"]["app_limits"] == TTS_LIMITS


def test_a_changed_model_invalidates_its_stored_probe(owner_client: TestClient, models, audio_store) -> None:
    audio_store.passed()
    models.audio_stt_model = "voxtral-mini-transcribe-4"

    body = owner_client.get(PATH).json()

    assert (body["stt"]["status"], body["stt"]["reason"], body["stt"]["model"]) == ("unknown", "model_changed", "voxtral-mini-transcribe-4")
    assert body["stt"]["formats"] == []
    assert body["tts"]["status"] == "available"


def test_dictation_also_needs_the_upload_limit_check(owner_client: TestClient, models, audio_store) -> None:
    audio_store.passed(upload_limit=None)

    body = owner_client.get(PATH).json()

    assert (body["stt"]["status"], body["stt"]["reason"]) == ("unknown", "upload_limit_not_checked")
    assert body["tts"]["status"] == "available"


def test_an_upload_check_for_other_limits_does_not_count(owner_client: TestClient, models, audio_store) -> None:
    audio_store.passed(upload_limit=upload_check(app_limits={**STT_LIMITS, "max_upload_bytes": 1_000_000}))

    assert owner_client.get(PATH).json()["stt"]["reason"] == "upload_limit_not_checked"


@pytest.mark.parametrize(
    "overrides",
    [
        {"model": "voxtral-mini-transcribe-3-test"},
        {"formats": []},
        {"formats": ["audio/anything"]},
        {"reason": "private-probe-notes-test-only"},
        {"code": "Private Probe Notes test-only"},
        {"checked_at": "2999-01-01T00:00:00Z"},
        {"checked_at": "2026-01-01T10:00:00"},
        {"outcome": "verified"},
        {"app_limits": None},
        {"app_limits": {}},
        {"resolved_model": "not a model"},
    ],
)
def test_unbound_or_malformed_results_do_not_enable_stt(
    owner_client: TestClient, models, audio_store, overrides: dict[str, Any]
) -> None:
    audio_store.passed(stt_probe=stt_probe() | overrides)

    response = owner_client.get(PATH)

    assert response.status_code == 200
    assert "private-probe-notes-test-only" not in response.text.lower()
    assert response.json()["stt"]["status"] == "unknown"
    assert response.json()["stt"]["formats"] == []


@pytest.mark.parametrize(
    "limits",
    [
        {**TTS_LIMITS, "max_input_characters": 501},
        {**TTS_LIMITS, "max_response_bytes": 1_000_001},
        {**TTS_LIMITS, "timeout_seconds": 21},
        {**TTS_LIMITS, "timeout_seconds": 0},
        None,
    ],
)
def test_unbounded_speech_results_cannot_enable_tts(owner_client: TestClient, models, audio_store, limits) -> None:
    audio_store.passed(tts_probe=tts_probe(app_limits=limits))

    body = owner_client.get(PATH).json()

    assert (body["tts"]["status"], body["tts"]["reason"]) == ("unknown", "probe_not_run")
    assert body["tts"]["app_limits"] is None


def test_bad_model_configuration_is_not_reflected(owner_client: TestClient, models, audio_store) -> None:
    audio_store.passed()
    models.audio_tts_model = "provider-secret-test-only damaged model"

    response = owner_client.get(PATH)

    assert "provider-secret-test-only" not in response.text
    assert response.json()["tts"]["model"] is None
    assert response.json()["tts"]["status"] == "unknown"
    assert response.json()["tts"]["reason"] == "invalid_model_configuration"


def test_unreadable_switches_fail_closed(owner_client: TestClient, models, audio_store) -> None:
    from sqlalchemy.exc import OperationalError

    audio_store.passed()
    audio_store.failure = OperationalError("SELECT", {}, Exception("test-only"))

    response = owner_client.get(PATH)

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "audio_unavailable"


def test_available_capabilities_name_the_languages_their_checks_covered(owner_client: TestClient, models, audio_store) -> None:
    """#307: an English-only recognizer stays available, but only for English, so the composer can hide it."""
    audio_store.passed(stt_probe=stt_probe(locales=["en"]), tts_probe=tts_probe(locales=["de", "en"]))

    body = owner_client.get(PATH).json()

    assert (body["stt"]["status"], body["stt"]["locales"]) == ("available", ["en"])
    assert (body["tts"]["status"], body["tts"]["locales"]) == ("available", ["de", "en"])
