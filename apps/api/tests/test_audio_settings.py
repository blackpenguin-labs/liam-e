"""HTTP contracts of the owner's audio switches (#228).

Turning a switch off needs nothing beyond the gateway and no identity lookup. Reading passes the
``/api/v1`` caller gate like every browser read. Turning a switch on needs the bound owner's own
browser session and the current revision, and dictation and read-aloud also need the device
check's stored results for the configured models. Storage is the in-memory stand-in from
``support.audio_store``, whose live contracts are in ``packages/py/db/tests/test_audio_settings_pg.py``.
The caller gate and the owner check are the real code; only the Studio Users API (``users_api``) and
the identity cache's clock are stand-ins.
"""

from collections.abc import Iterator
from datetime import datetime
import json
import logging

from env.audio import env
from fastapi.testclient import TestClient
import httpx
from mistralai_capabilities.apps import credentials as gateway_credentials
import pytest
import respx
from sqlalchemy.exc import OperationalError
from utils.mistral import install_caller_credentials

import api.caller_identity as identity_module
from support.audio_store import CHANGED, STT_LIMITS, stt_probe, tts_probe, upload_check

PATH = "/api/v1/settings/audio"
CAPABILITIES = "/api/v1/audio/capabilities"
ORIGIN = "https://app.example.test"
PROXY = "https://gateway.example.test/mistral"
OWNER = "11111111-1111-4111-8111-111111111111"
ORGANIZATION = "33333333-3333-4333-8333-333333333333"
WORKSPACE = "44444444-4444-4444-8444-444444444444"
OTHER = "22222222-2222-4222-8222-222222222222"
TOKEN = "forwarded-user-session-test-only"
HEADERS = {"x-apps-token": TOKEN}
OWNER_POST = {**HEADERS, "origin": ORIGIN}
IDENTITY = {"id": OWNER, "organization": {"id": ORGANIZATION}, "workspace": {"id": WORKSPACE}, "api_key": None}
BINDING = json.dumps({"user_id": OWNER, "organization_id": ORGANIZATION, "workspace_id": WORKSPACE, "origin": ORIGIN})
FEATURES = ("voice_mode", "dictation", "read_aloud")
OLD_VARIABLES = {
    "AUDIO_DEVICE_TEST_UNTIL": "2099-01-01T00:00:00+00:00",
    "AUDIO_LIVE_TEST_ENABLED": "true",
    "AUDIO_LIVE_TEST_ORIGIN": ORIGIN,
    "AUDIO_LIVE_TEST_UNTIL": "2099-01-01T00:00:00+00:00",
    "AUDIO_STT_VERIFICATION": json.dumps({"model": "voxtral-mini-transcribe-3", "outcome": "verified"}),
    "AUDIO_TTS_VERIFICATION": json.dumps({"model": "voxtral-mini-tts-3-0", "outcome": "verified"}),
}


@pytest.fixture
def store(audio_store):
    return audio_store


@pytest.fixture
def users_api() -> Iterator[respx.MockRouter]:
    """The Studio Users API; it answers as the bound owner unless a test says otherwise."""
    with respx.mock(assert_all_called=False) as router:
        router.get(PROXY + "/v1/users/me", name="who").mock(return_value=httpx.Response(200, json=IDENTITY))
        yield router


@pytest.fixture
def who(users_api) -> respx.Route:
    return users_api.routes["who"]


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(identity_module, "_now", lambda: now[0])
    return now


@pytest.fixture
def client(monkeypatch, store, users_api) -> Iterator[TestClient]:
    from api.main import create_app

    monkeypatch.setattr(env, "audio_studio_owner", BINDING)
    monkeypatch.setattr(env, "audio_stt_model", "voxtral-mini-transcribe-3")
    monkeypatch.setattr(env, "audio_tts_model", "voxtral-mini-tts-3-0")
    monkeypatch.setattr(gateway_credentials.env, "apps_proxy_url", PROXY)
    app = create_app()
    try:
        yield TestClient(app)
    finally:
        install_caller_credentials(None)


def _code(response) -> str:
    return response.json()["detail"]["code"]


def _enable(client, feature: str, revision: int = 1, headers=OWNER_POST):
    return client.post(PATH + "/enable", headers=headers, json={"feature": feature, "expected_revision": revision})


def test_get_reports_everything_off_by_default_without_creating_a_row(client, store, monkeypatch):
    monkeypatch.setattr(env, "audio_studio_owner", None)
    response = client.get(PATH, headers=HEADERS)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "revision": 1, "changed_at": None, "owner_bound": False, "voice_mode_supported": True,
        "voice_mode": {"enabled": False, "ready": True},
        "dictation": {"enabled": False, "ready": False},
        "read_aloud": {"enabled": False, "ready": False},
        "stt": {"status": "not_run", "model": "voxtral-mini-transcribe-3", "probed_model": None, "resolved_model": None,
                "checked_at": None, "code": None, "locales": None},
        "tts": {"status": "not_run", "model": "voxtral-mini-tts-3-0", "probed_model": None, "resolved_model": None,
                "checked_at": None, "code": None, "locales": None},
        "live": None,
        "upload_limit": {"status": "not_run", "max_upload_bytes": STT_LIMITS["max_upload_bytes"], "checked_at": None},
    }
    assert store.row is None


def test_get_reports_stored_results_and_binding_presence_but_no_values(client, store):
    store.passed(on=("dictation",), revision=4, changed_at=CHANGED,
                 stt_probe=stt_probe(resolved_model="voxtral-mini-transcribe-3-0"),
                 tts_probe=tts_probe(outcome="failed"))
    response = client.get(PATH, headers=HEADERS)
    body = response.json()
    assert (body["revision"], body["owner_bound"]) == (4, True)
    assert datetime.fromisoformat(body["changed_at"]) == CHANGED
    assert body["dictation"] == {"enabled": True, "ready": True}
    assert body["read_aloud"] == {"enabled": False, "ready": False}
    assert (body["stt"]["status"], body["stt"]["resolved_model"]) == ("passed", "voxtral-mini-transcribe-3-0")
    assert (body["tts"]["status"], body["tts"]["code"]) == ("failed", "audio_unavailable")
    assert body["upload_limit"]["status"] == "passed"
    for secret in (OWNER, ORGANIZATION, WORKSPACE, ORIGIN):
        assert secret not in response.text


def test_get_says_when_a_changed_model_needs_a_new_probe(client, store, monkeypatch):
    store.passed()
    monkeypatch.setattr(env, "audio_tts_model", "voxtral-mini-tts-4")
    body = client.get(PATH, headers=HEADERS).json()
    assert body["tts"] | {"checked_at": None} == {
        "status": "model_changed", "model": "voxtral-mini-tts-4", "probed_model": "voxtral-mini-tts-3-0",
        "resolved_model": None, "checked_at": None, "code": None, "locales": None,
    }
    # The switch stays as the owner left it; it just no longer works until the probe passes again.
    assert body["read_aloud"] == {"enabled": True, "ready": False}
    assert body["dictation"] == {"enabled": True, "ready": True}


@pytest.mark.parametrize("feature", FEATURES)
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("headers", [
    HEADERS,
    {"x-api-key": "workspace-key-test-only"},
    {**HEADERS, "origin": "https://other.example.test"},
])
def test_turning_off_needs_no_identity_revision_binding_or_check(client, store, users_api, monkeypatch, feature, bound, headers):
    from api.routers.api.v1.settings.audio.route import get_audio_settings_owner_verifier

    def refuse_lookup():
        raise AssertionError("turning audio off must not look up an identity")

    if not bound:
        monkeypatch.setattr(env, "audio_studio_owner", None)
    client.app.dependency_overrides[get_audio_settings_owner_verifier] = refuse_lookup
    store.passed(revision=4, upload_limit=None, stt_probe=None)
    first = client.post(PATH + "/disable", headers=headers, json={"feature": feature})
    second = client.post(PATH + "/disable", headers=headers, json={"feature": feature})
    assert not users_api.calls
    assert first.status_code == second.status_code == 200
    assert (first.json()[feature]["enabled"], first.json()["revision"]) == (False, 5)
    assert first.json()["changed_at"] is not None
    assert (second.json()["revision"], second.json()["changed_at"]) == (6, first.json()["changed_at"])
    assert first.headers["cache-control"] == "no-store"
    others = [name for name in FEATURES if name != feature]
    assert all(getattr(store.row, name) for name in others)


def test_turning_off_works_while_the_users_api_is_down(client, store, who):
    who.mock(side_effect=httpx.TimeoutException("slow"))
    store.passed()
    response = client.post(PATH + "/disable", headers=HEADERS, json={"feature": "voice_mode"})
    assert response.status_code == 200
    assert not who.calls
    assert store.row.voice_mode is False


def test_turning_off_without_a_row_stays_off_and_advances_past_the_default(client, store):
    response = client.post(PATH + "/disable", headers=HEADERS, json={"feature": "dictation"})
    assert response.status_code == 200
    assert (response.json()["dictation"]["enabled"], response.json()["revision"], response.json()["changed_at"]) == (False, 2, None)


def test_voice_mode_turns_on_without_any_window_and_ignores_old_variables(client, store, who, monkeypatch):
    for name, value in OLD_VARIABLES.items():
        monkeypatch.setenv(name, value)
    from env.audio import Env

    fresh = Env()
    for name in OLD_VARIABLES:
        assert not hasattr(fresh, name.lower())
    # The old variables open nothing.
    assert client.post("/api/v1/audio/live/status", headers=OWNER_POST).json() == {"available": False}
    assert client.get(CAPABILITIES, headers=HEADERS).json()["stt"]["status"] == "unavailable"

    response = _enable(client, "voice_mode")
    assert response.status_code == 200
    assert (response.json()["voice_mode"], response.json()["revision"]) == ({"enabled": True, "ready": True}, 2)
    assert response.headers["cache-control"] == "no-store"
    assert who.calls.last.request.headers["authorization"] == "Bearer " + TOKEN
    assert client.post("/api/v1/audio/live/status", headers=OWNER_POST).json() == {"available": True}


@pytest.mark.parametrize("feature", ["dictation", "read_aloud"])
def test_a_feature_turns_on_after_its_checks_passed_and_off_applies_to_the_next_request(client, store, feature):
    store.passed(on=())
    capability = "stt" if feature == "dictation" else "tts"
    response = _enable(client, feature)
    assert response.status_code == 200
    assert response.json()[feature] == {"enabled": True, "ready": True}
    assert client.get(CAPABILITIES, headers=HEADERS).json()[capability]["status"] == "available"

    assert client.post(PATH + "/disable", headers=HEADERS, json={"feature": feature}).status_code == 200
    after = client.get(CAPABILITIES, headers=HEADERS).json()[capability]
    assert (after["status"], after["reason"]) == ("unavailable", "switched_off")


@pytest.mark.parametrize(("feature", "arrange"), [
    pytest.param("dictation", lambda store: None, id="dictation-nothing-run"),
    pytest.param("dictation", lambda store: store.passed(on=(), stt_probe=stt_probe(outcome="failed")), id="dictation-probe-failed"),
    pytest.param("dictation", lambda store: store.passed(on=(), stt_probe=stt_probe("voxtral-mini-transcribe-2")), id="dictation-other-model"),
    pytest.param("dictation", lambda store: store.passed(on=(), upload_limit=None), id="dictation-upload-not-checked"),
    pytest.param("dictation", lambda store: store.passed(on=(), upload_limit=upload_check(app_limits={**STT_LIMITS, "max_upload_bytes": 1})), id="dictation-other-limits"),
    pytest.param("dictation", lambda store: store.passed(on=(), stt_probe=stt_probe(checked_at="2999-01-01T00:00:00Z")), id="dictation-future-probe"),
    pytest.param("read_aloud", lambda store: None, id="read-aloud-nothing-run"),
    pytest.param("read_aloud", lambda store: store.passed(on=(), tts_probe=tts_probe(outcome="failed")), id="read-aloud-probe-failed"),
    pytest.param("read_aloud", lambda store: store.passed(on=(), tts_probe=tts_probe("voxtral-mini-tts-2603")), id="read-aloud-other-model"),
    pytest.param("read_aloud", lambda store: store.passed(on=(), tts_probe={"model": "voxtral-mini-tts-3-0"}), id="read-aloud-malformed"),
])
def test_a_feature_cannot_turn_on_without_a_passed_check_for_the_current_model(client, store, feature, arrange):
    arrange(store)
    before = store.row.revision if store.row else 1
    response = _enable(client, feature, before)
    assert response.status_code == 409
    assert _code(response) == "audio_check_required"
    assert response.headers["cache-control"] == "no-store"
    assert not (store.row and getattr(store.row, feature))
    assert (store.row.revision if store.row else 1) == before


def test_a_changed_model_stops_a_feature_that_is_already_on(client, store, monkeypatch):
    store.passed()
    assert client.get(CAPABILITIES, headers=HEADERS).json()["stt"]["status"] == "available"
    monkeypatch.setattr(env, "audio_stt_model", "voxtral-mini-transcribe-4")
    stt = client.get(CAPABILITIES, headers=HEADERS).json()["stt"]
    assert (stt["status"], stt["reason"]) == ("unknown", "model_changed")
    assert client.post("/api/v1/audio/transcriptions", headers=OWNER_POST, content=b"ignored").status_code == 503


@pytest.mark.parametrize("change", [{"id": OTHER}, {"organization": {"id": OTHER}}, {"workspace": {"id": OTHER}}])
def test_another_identity_cannot_turn_a_switch_on(client, store, who, change):
    store.passed(on=())
    who.mock(return_value=httpx.Response(200, json={**IDENTITY, **change}))
    response = _enable(client, "dictation")
    assert response.status_code == 403
    assert _code(response) == "audio_settings_owner_required"
    assert response.headers["cache-control"] == "no-store"
    assert store.row.dictation is False


@pytest.mark.parametrize(("agent_access", "detail"), [(False, "agent_access_disabled"), (True, "agent_operation_refused")])
def test_an_api_key_identity_is_refused(client, store, who, monkeypatch, agent_access, detail):
    from unittest.mock import AsyncMock

    from db.accessors import agent_access as agent_access_store

    monkeypatch.setattr(agent_access_store, "is_enabled", AsyncMock(return_value=agent_access))
    store.passed(on=())
    who.mock(return_value=httpx.Response(200, json={**IDENTITY, "api_key": {"id": OWNER}}))
    response = _enable(client, "voice_mode")
    assert response.status_code == 403
    assert response.json() == {"detail": detail}
    assert store.row.voice_mode is False


def test_a_workspace_key_cannot_turn_a_switch_on_and_never_reaches_the_identity_lookup(client, store, users_api):
    response = _enable(client, "voice_mode", headers={**OWNER_POST, "x-api-key": "workspace-key-test-only"})
    assert response.status_code == 403
    assert response.json() == {"detail": "agent_access_disabled"}
    assert not users_api.calls
    assert store.row is None


@pytest.mark.parametrize("headers", [
    HEADERS,
    {**HEADERS, "origin": "null"},
    {**HEADERS, "origin": "https://other.example.test"},
    {**HEADERS, "origin": ORIGIN + "/"},
])
def test_the_owner_identity_without_the_bound_origin_cannot_turn_a_switch_on(client, store, who, headers):
    response = _enable(client, "voice_mode", headers=headers)
    assert response.status_code == 403
    assert _code(response) == "audio_settings_owner_required"
    assert who.call_count == 1  # the caller gate only; the owner check stopped at the origin
    assert store.row is None


def test_a_missing_identity_cannot_turn_a_switch_on(client, store, who):
    who.mock(return_value=httpx.Response(401))
    response = _enable(client, "voice_mode")
    assert response.status_code == 403
    assert store.row is None


_FAILED_LOOKUPS = [
    httpx.Response(500),
    httpx.TimeoutException("slow"),
    httpx.Response(302, headers={"location": "https://other.example.test/"}),
]


def _fail(who: respx.Route, answer) -> None:
    if isinstance(answer, Exception):
        who.mock(side_effect=answer)
    else:
        who.mock(return_value=answer)


# The caller gate refuses first; its Retry-After is the rest of the pause a 5xx or a timeout
# starts, and the 5 s default after a failure that starts none (#229).
@pytest.mark.parametrize(("answer", "retry_after"), list(zip(_FAILED_LOOKUPS, ["10", "10", "5"], strict=True)))
def test_a_failed_identity_lookup_fails_closed(client, store, who, answer, retry_after):
    _fail(who, answer)
    response = _enable(client, "voice_mode")
    assert response.status_code == 503
    assert response.json() == {"detail": "caller_identity_unavailable"}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["retry-after"] == retry_after
    assert store.row is None


@pytest.mark.parametrize("answer", _FAILED_LOOKUPS)
def test_the_owner_check_never_accepts_a_stale_identity(client, store, who, clock, answer):
    """The caller gate may fall back to the last answer; turning a switch on never does."""
    assert client.get(PATH, headers=HEADERS).status_code == 200
    clock[0] += identity_module.FRESH_SECONDS[identity_module.CallerKind.USER] + 1
    _fail(who, answer)
    response = _enable(client, "voice_mode")
    assert response.status_code == 503
    assert response.json() == {"detail": "caller_identity_unavailable"}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["retry-after"] == "5"
    assert who.call_count == 2  # the first read and one failed lookup; the owner check repeats none
    assert store.row is None


@pytest.mark.parametrize("binding", [None, "", "{", json.dumps({"user_id": OWNER})])
def test_without_an_owner_binding_nothing_can_be_turned_on(client, store, who, monkeypatch, binding):
    monkeypatch.setattr(env, "audio_studio_owner", binding)
    response = _enable(client, "voice_mode")
    assert response.status_code == 409
    assert _code(response) == "audio_settings_owner_unbound"
    assert who.call_count == 1  # the caller gate only
    assert store.row is None


def test_a_stale_revision_is_a_conflict(client, store):
    store.passed(on=(), revision=3)
    response = _enable(client, "dictation", 2)
    assert response.status_code == 409
    assert _code(response) == "audio_settings_conflict"
    assert (store.row.dictation, store.row.revision) == (False, 3)


def test_a_turn_off_during_the_identity_lookup_wins_over_the_pending_turn_on(client, store, who, clock):
    page = client.get(PATH, headers=HEADERS).json()

    def turn_off_in_another_tab(request):
        # Runs inside the app's event loop; the in-memory turn-off never awaits, so one step finishes it.
        with pytest.raises(StopIteration):
            store.disable("voice_mode").send(None)
        return httpx.Response(200, json=IDENTITY)

    clock[0] += identity_module.FRESH_SECONDS[identity_module.CallerKind.USER] + 1
    who.mock(side_effect=turn_off_in_another_tab)
    response = _enable(client, "voice_mode", page["revision"])
    assert response.status_code == 409
    assert _code(response) == "audio_settings_conflict"
    assert store.row.voice_mode is False and store.row.revision == page["revision"] + 1


@pytest.mark.parametrize(("path", "body"), [
    ("/enable", {}),
    ("/enable", {"feature": "voice_mode"}),
    ("/enable", {"feature": "everything", "expected_revision": 1}),
    ("/enable", {"feature": "voice_mode", "expected_revision": 0}),
    ("/enable", {"feature": "voice_mode", "expected_revision": "1"}),
    ("/enable", {"feature": "voice_mode", "expected_revision": True}),
    ("/enable", {"feature": "voice_mode", "expected_revision": 1, "owner_scope": "other-scope-test-only"}),
    ("/disable", {}),
    ("/disable", {"feature": "other-scope-test-only"}),
    ("/disable", {"feature": "voice_mode", "owner_scope": "other-scope-test-only"}),
])
def test_an_invalid_body_is_refused_without_echo_or_owner_check(client, store, who, path, body):
    from api.routers.api.v1.settings.audio.route import get_audio_settings_owner_verifier

    async def refuse_check(request):
        raise AssertionError("an invalid body must not reach the owner check")

    client.app.dependency_overrides[get_audio_settings_owner_verifier] = lambda: refuse_check
    response = client.post(PATH + path, headers=OWNER_POST, json=body)
    assert response.status_code == 422
    assert _code(response) == "audio_settings_invalid"
    assert "other-scope-test-only" not in response.text
    assert store.row is None


@pytest.mark.parametrize("call", [
    lambda c: c.get(PATH, headers=HEADERS),
    lambda c: c.post(PATH + "/disable", headers=HEADERS, json={"feature": "voice_mode"}),
    lambda c: _enable(c, "voice_mode"),
])
def test_a_storage_failure_answers_503_and_never_passes(client, store, call):
    store.failure = OperationalError("select", {}, Exception("down"))
    response = call(client)
    assert response.status_code == 503
    assert _code(response) == "audio_settings_unavailable"
    assert response.headers["cache-control"] == "no-store"


def test_switch_logs_carry_no_identity_or_token(client, store, who, clock, caplog):
    caplog.set_level(logging.INFO)
    who.mock(return_value=httpx.Response(200, json={**IDENTITY, "id": OTHER}))
    _enable(client, "voice_mode")
    clock[0] += identity_module.FRESH_SECONDS[identity_module.CallerKind.USER] + 1
    who.mock(return_value=httpx.Response(200, json=IDENTITY))
    _enable(client, "voice_mode")
    client.post(PATH + "/disable", headers=HEADERS, json={"feature": "voice_mode"})
    assert "audio_switch=enabled feature=voice_mode" in caplog.text
    assert "audio_switch=disabled feature=voice_mode" in caplog.text
    for value in (OWNER, OTHER, ORGANIZATION, WORKSPACE, ORIGIN, TOKEN):
        assert value not in caplog.text


def test_voice_mode_cannot_be_turned_on_with_an_openai_compatible_speech_server(client, store, who, monkeypatch):
    from env.audio_server import env as server_env

    monkeypatch.setattr(server_env, "audio_provider", "openai_compatible")
    page = client.get(PATH, headers=HEADERS).json()
    assert page["voice_mode_supported"] is False
    assert page["voice_mode"] == {"enabled": False, "ready": False}

    response = _enable(client, "voice_mode", page["revision"])

    assert response.status_code == 409
    assert _code(response) == "audio_voice_mode_unsupported"
    assert client.get(PATH, headers=HEADERS).json()["voice_mode"]["enabled"] is False


@pytest.mark.anyio
async def test_live_voice_stays_closed_with_an_openai_compatible_speech_server(monkeypatch, store):
    from starlette.requests import Request

    from api.audio import live_access
    from env.audio_server import env as server_env

    monkeypatch.setattr(env, "audio_studio_owner", BINDING)
    store.passed(on=("voice_mode",))
    request = Request({"type": "http", "headers": [(b"origin", ORIGIN.encode())]})
    assert await live_access.live_voice_allowed(request) is True
    monkeypatch.setattr(server_env, "audio_provider", "openai_compatible")
    assert await live_access.live_voice_allowed(request) is False
