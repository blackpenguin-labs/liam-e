"""How many Users API calls browsing costs through the real app, and what a 429 does (#229).

The deployment on 1 Dec 2026 made one ``/v1/users/me`` call per served ``/api/v1`` request, then
the Users API answered 429 and the caller gate refused every request. The token cache was not at
fault: one token is looked up once, however many requests carry it at once. The gateway forwards
a new token on (almost) every request, so the web app's per-tab caller pass is what keeps the
count down, and the pause is what stops the app from calling a rate-limited Users API.

The app, the gate and the identity lookup are the real code; the Users API and the prompt store
are stand-ins. Tokens and passes are synthetic.
"""

import asyncio
from collections.abc import Iterator
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from mistralai_capabilities.apps import credentials as gateway_credentials
import pytest
import respx

import api.caller_identity as identity_module
from api.caller_identity import CALLER_PASS_HEADER, FRESH_SECONDS, MAX_PAUSE_SECONDS, STALE_SECONDS, CallerKind
from db.accessors import prompt_template

PROXY = "https://gateway.example.test/mistral"
USER = {
    "id": "11111111-1111-4111-8111-111111111111",
    "organization": {"id": "33333333-3333-4333-8333-333333333333"},
    "workspace": {"id": "44444444-4444-4444-8444-444444444444"},
    "api_key": None,
}
KEY = {**USER, "api_key": {"id": "55555555-5555-4555-8555-555555555555"}}
READ = "/api/v1/prompts"
MUTATION = "/api/v1/prompts"  # POST; an empty body answers 422 once past the gate
ENABLE = "/api/v1/settings/agent-access/enable"
PASS = "P" * 43  # the shape of 32 random bytes in base64url
OTHER_PASS = "Q" * 43
USER_MINUTE = FRESH_SECONDS[CallerKind.USER]


@pytest.fixture
def app(monkeypatch) -> FastAPI:
    from api.main import create_app

    async def no_prompts():
        return []

    monkeypatch.setattr(prompt_template, "list_templates", no_prompts)
    monkeypatch.setattr(gateway_credentials.env, "apps_proxy_url", PROXY)
    return create_app()


def _answer(request: httpx.Request) -> httpx.Response:
    """Tokens named ``key-…`` belong to a workspace key, ``refused-…`` are refused, the rest to a user."""
    token = request.headers["authorization"].removeprefix("Bearer ")
    if token.startswith("key-"):
        return httpx.Response(200, json=KEY)
    if token.startswith("refused-"):
        return httpx.Response(401)
    return httpx.Response(200, json=USER)


@pytest.fixture
def who() -> Iterator[respx.Route]:
    with respx.mock(assert_all_called=False) as router:
        yield router.get(PROXY + "/v1/users/me").mock(side_effect=_answer)


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(identity_module, "_now", lambda: now[0])
    return now


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


_tokens = iter(range(10**9))


def _headers(caller_pass: str | None = PASS, prefix: str = "user") -> dict[str, str]:
    """A request as the gateway forwards it: a token never seen before, plus the tab's pass."""
    headers = {"x-apps-token": f"{prefix}-{next(_tokens)}-test-only"}
    if caller_pass is not None:
        headers[CALLER_PASS_HEADER] = caller_pass
    return headers


def _unavailable(response, retry_after: str) -> None:
    assert response.status_code == 503
    assert response.json() == {"detail": "caller_identity_unavailable"}
    assert response.headers["retry-after"] == retry_after


def _async_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.example.test")


# Root cause: the token cache works.


async def test_one_token_on_many_requests_costs_one_lookup(app, who):
    async with _async_client(app) as client:
        for _ in range(5):
            assert (await client.get(READ, headers={"x-apps-token": "same-token-test-only"})).status_code == 200
    assert who.call_count == 1


async def test_concurrent_requests_with_one_token_share_one_lookup(app, who):
    release = asyncio.Event()

    async def slow(request):
        await release.wait()
        return httpx.Response(200, json=USER)

    who.mock(side_effect=slow)
    async with _async_client(app) as client:
        requests = [
            asyncio.create_task(client.get(READ, headers={"x-apps-token": "same-token-test-only"})) for _ in range(8)
        ]
        await asyncio.sleep(0.05)
        release.set()
        answers = await asyncio.gather(*requests)
    assert [a.status_code for a in answers] == [200] * 8
    assert who.call_count == 1


def test_without_a_pass_a_new_token_on_every_request_costs_one_lookup_each(client, who):
    """What the deployment did: one lookup per request. Requests without a pass (an agent, a
    websocket) still work this way."""
    for _ in range(10):
        assert client.get(READ, headers=_headers(caller_pass=None)).status_code == 200
    assert who.call_count == 10


# The fix: a tab's pass.


def test_a_tab_browsing_for_ten_minutes_costs_at_most_eleven_lookups(client, who, clock):
    """About one request a second for ten minutes, each with a new gateway token: one lookup to
    accept the pass, then one re-check a minute. N = 11 bounds any phase of the clock."""
    for second in range(600):
        clock[0] = 1000.0 + second
        assert client.get(READ, headers=_headers()).status_code == 200
    assert who.call_count == 10
    assert who.call_count <= 1 + 600 / USER_MINUTE


def test_two_tabs_cost_their_own_lookups(client, who, clock):
    for second in range(120):
        clock[0] = 1000.0 + second
        assert client.get(READ, headers=_headers(PASS)).status_code == 200
        assert client.get(READ, headers=_headers(OTHER_PASS)).status_code == 200
    assert who.call_count == 4


async def test_concurrent_requests_due_for_a_re_check_share_one_lookup(app, who, clock):
    async with _async_client(app) as client:
        assert (await client.get(READ, headers=_headers())).status_code == 200
        clock[0] += USER_MINUTE
        release = asyncio.Event()

        async def slow(request):
            await release.wait()
            return httpx.Response(200, json=USER)

        who.mock(side_effect=slow)
        requests = [asyncio.create_task(client.get(READ, headers=_headers())) for _ in range(8)]
        await asyncio.sleep(0.05)
        release.set()
        answers = await asyncio.gather(*requests)
    assert [a.status_code for a in answers] == [200] * 8
    assert who.call_count == 2


def test_a_malformed_pass_is_ignored(client, who):
    for value in ("short", "P" * 42, "P" * 129, "P" * 42 + "=", "P" * 42 + "/"):
        assert client.get(READ, headers=_headers(value)).status_code == 200
        assert client.get(READ, headers=_headers(value)).status_code == 200
    assert who.call_count == 10


# The pause.


def test_a_429_pauses_every_lookup_for_its_retry_after(client, who, clock, caplog):
    caplog.set_level(logging.INFO)
    who.mock(return_value=httpx.Response(429, headers={"Retry-After": "30"}))
    _unavailable(client.get(READ, headers=_headers()), "30")
    assert who.call_count == 1
    clock[0] += 10
    for _ in range(20):
        _unavailable(client.get(READ, headers=_headers()), "20")
    _unavailable(client.post(MUTATION, headers=_headers(), json={}), "20")
    assert who.call_count == 1
    clock[0] += 20
    who.mock(side_effect=_answer)
    assert client.get(READ, headers=_headers()).status_code == 200
    assert who.call_count == 2
    assert "caller_identity=paused seconds=30" in caplog.text


@pytest.mark.parametrize(("answer", "pause"), [
    (httpx.Response(429), 30),
    (httpx.Response(429, headers={"Retry-After": "0"}), 30),
    (httpx.Response(429, headers={"Retry-After": "soon"}), 30),
    (httpx.Response(429, headers={"Retry-After": "86400"}), int(MAX_PAUSE_SECONDS)),
    (httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}), 30),  # in the past
    (httpx.Response(503, headers={"Retry-After": "7"}), 7),
    (httpx.Response(500), 10),
    (httpx.ConnectTimeout("down"), 10),
])
def test_the_pause_honours_retry_after_within_bounds(client, who, clock, answer, pause):
    if isinstance(answer, Exception):
        who.mock(side_effect=answer)
    else:
        who.mock(return_value=answer)
    _unavailable(client.get(READ, headers=_headers()), str(pause))
    clock[0] += pause - 1
    _unavailable(client.get(READ, headers=_headers()), "1")
    assert who.call_count == 1
    clock[0] += 1
    who.mock(side_effect=_answer)
    assert client.get(READ, headers=_headers()).status_code == 200
    assert who.call_count == 2


def test_an_http_date_retry_after_is_honoured(client, who, clock):
    from email.utils import format_datetime
    from datetime import UTC, datetime, timedelta

    when = format_datetime(datetime.now(UTC) + timedelta(seconds=45), usegmt=True)
    who.mock(return_value=httpx.Response(429, headers={"Retry-After": when}))
    response = client.get(READ, headers=_headers())
    assert response.status_code == 503
    assert 40 <= int(response.headers["retry-after"]) <= 45


def test_a_failure_that_starts_no_pause_keeps_the_default_retry_after(client, who):
    who.mock(return_value=httpx.Response(200, content=b"not json"))
    _unavailable(client.get(READ, headers=_headers()), "5")
    who.mock(side_effect=_answer)
    assert client.get(READ, headers=_headers()).status_code == 200


def test_an_open_tab_keeps_working_through_a_429_within_the_user_grace(client, who, clock, caplog):
    assert client.get(READ, headers=_headers()).status_code == 200
    clock[0] += USER_MINUTE
    who.mock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
    caplog.set_level(logging.INFO)
    calls = who.call_count
    for second in range(int(STALE_SECONDS[CallerKind.USER] - USER_MINUTE)):
        clock[0] = 1000.0 + USER_MINUTE + second
        assert client.get(READ, headers=_headers()).status_code == 200
    # One re-check a pause: at most one call a minute while the Users API keeps answering 429.
    assert who.call_count - calls <= (STALE_SECONDS[CallerKind.USER] - USER_MINUTE) / 60 + 1
    assert "caller_identity=stale kind=user source=pass" in caplog.text
    assert "caller_pass_outcome=accepted" in caplog.text
    clock[0] = 1000.0 + STALE_SECONDS[CallerKind.USER]
    assert client.get(READ, headers=_headers()).status_code == 503


# Negative cases.


def test_an_unknown_pass_with_a_new_token_is_refused_during_an_outage(client, who):
    who.mock(return_value=httpx.Response(429, headers={"Retry-After": "30"}))
    _unavailable(client.get(READ, headers=_headers()), "30")
    _unavailable(client.post(MUTATION, headers=_headers(OTHER_PASS), json={}), "30")


def test_a_pass_whose_tab_was_never_a_user_counts_for_nothing(client, who):
    """A key holder's own pass is looked up with its key token every time and never accepted."""
    for _ in range(3):
        refused = client.get(READ, headers=_headers(OTHER_PASS, prefix="key"))
        assert refused.status_code == 403
        assert refused.json() == {"detail": "agent_access_disabled"}
    assert who.call_count == 3


@pytest.mark.parametrize(("prefix", "detail"), [("key", "agent_access_disabled"), ("refused", "agent_access_disabled")])
def test_a_key_or_refused_token_due_for_a_re_check_revokes_the_pass(client, who, clock, caplog, prefix, detail):
    assert client.get(READ, headers=_headers()).status_code == 200
    clock[0] += USER_MINUTE
    caplog.set_level(logging.INFO)
    refused = client.get(READ, headers=_headers(prefix=prefix))
    assert refused.status_code == 403
    assert refused.json() == {"detail": detail}
    kind = "api_key" if prefix == "key" else "rejected"
    assert f"caller_pass=revoked kind={kind}" in caplog.text
    # The pass now counts for nothing: the next request bearing it is looked up again.
    calls = who.call_count
    assert client.get(READ, headers=_headers()).status_code == 200
    assert who.call_count == calls + 1


def test_a_token_known_as_a_key_is_never_lifted_by_a_fresh_pass(client, who):
    key_headers = {"x-apps-token": "key-known-test-only"}
    assert client.get(READ, headers=key_headers).status_code == 403
    assert client.get(READ, headers=_headers()).status_code == 200  # the tab's pass is fresh
    refused = client.get(READ, headers={**key_headers, CALLER_PASS_HEADER: PASS})
    assert refused.status_code == 403
    # And the pass that came with a known key is revoked.
    calls = who.call_count
    assert client.get(READ, headers=_headers()).status_code == 200
    assert who.call_count == calls + 1


def test_an_outage_never_lets_a_key_pass(client, who, clock):
    """A known key stays refused through a pause, with or without a pass."""
    key_headers = {"x-apps-token": "key-known-test-only"}
    assert client.get(READ, headers=key_headers).status_code == 403
    clock[0] += FRESH_SECONDS[CallerKind.API_KEY] + 1
    who.mock(return_value=httpx.Response(429))
    assert client.get(READ, headers=key_headers).status_code == 403
    assert client.get(READ, headers={**key_headers, CALLER_PASS_HEADER: OTHER_PASS}).status_code == 403


def test_a_known_key_behind_a_pass_revokes_it_during_an_outage(client, who, clock):
    key_headers = {"x-apps-token": "key-known-test-only"}
    assert client.get(READ, headers=key_headers).status_code == 403
    assert client.get(READ, headers=_headers()).status_code == 200
    # The key's answer is stale, the pass's still within its grace.
    clock[0] += FRESH_SECONDS[CallerKind.API_KEY] + 1
    who.mock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
    assert client.get(READ, headers={**key_headers, CALLER_PASS_HEADER: PASS}).status_code == 403
    # Revoked: the tab's next request with a new token has nothing to stand in for it.
    _unavailable(client.get(READ, headers=_headers()), "60")


@pytest.mark.parametrize("token, kind", [("key-known-test-only", CallerKind.API_KEY), ("refused-known-test-only", CallerKind.REJECTED)])
def test_a_token_known_past_its_fresh_period_is_never_lifted_by_a_fresh_pass(client, who, clock, token, kind):
    """Review on #230: a key or refusal older than its fresh period but within its grace still
    wins over a pass the owner's tab refreshed a moment ago. The token is asked about again on its
    own, and the pass it came with is revoked."""
    known = {"x-apps-token": token}
    assert client.get(READ, headers=known).status_code == 403
    clock[0] += FRESH_SECONDS[kind] + 1
    assert client.get(READ, headers=_headers()).status_code == 200  # the tab's pass is fresh
    calls = who.call_count
    assert client.get(READ, headers={**known, CALLER_PASS_HEADER: PASS}).status_code == 403
    assert who.call_count == calls + 1
    assert client.get(READ, headers=_headers()).status_code == 200
    assert who.call_count == calls + 2


@pytest.mark.parametrize("token, kind", [("key-known-test-only", CallerKind.API_KEY), ("refused-known-test-only", CallerKind.REJECTED)])
def test_a_token_known_past_its_fresh_period_stays_refused_behind_a_fresh_pass_during_an_outage(client, who, clock, token, kind):
    known = {"x-apps-token": token}
    assert client.get(READ, headers=known).status_code == 403
    clock[0] += FRESH_SECONDS[kind] + 1
    assert client.get(READ, headers=_headers()).status_code == 200  # the tab's pass is fresh
    who.mock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
    assert client.get(READ, headers={**known, CALLER_PASS_HEADER: PASS}).status_code == 403
    # Revoked: the tab's next request with a new token has nothing to stand in for it.
    _unavailable(client.get(READ, headers=_headers()), "60")


async def test_a_known_key_never_joins_a_shared_pass_re_check(app, who, clock):
    """The owner's re-check of the pass is in flight when a token known as a key arrives with the
    same pass: it asks about its own token instead of sharing the owner's user verdict."""
    key_headers = {"x-apps-token": "key-known-test-only", CALLER_PASS_HEADER: PASS}
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_for_users(request):
        if request.headers["authorization"].removeprefix("Bearer ").startswith("user-"):
            started.set()
            await release.wait()
        return _answer(request)

    async with _async_client(app) as client:
        assert (await client.get(READ, headers=_headers())).status_code == 200
        assert (await client.get(READ, headers={"x-apps-token": key_headers["x-apps-token"]})).status_code == 403
        clock[0] += FRESH_SECONDS[CallerKind.API_KEY] + 1  # the key past fresh, the pass due
        who.mock(side_effect=slow_for_users)
        owner = asyncio.create_task(client.get(READ, headers=_headers()))
        await started.wait()
        key = asyncio.create_task(client.get(READ, headers=key_headers))
        await asyncio.sleep(0.05)
        release.set()
        assert (await owner).status_code == 200
        assert (await key).status_code == 403


def test_the_owner_check_never_accepts_a_pass(client, who, monkeypatch):
    """Turning outside access on looks up the request's own token even when the gate let the
    request in on a fresh pass: a key token behind the owner's pass is no owner."""
    import json
    from types import SimpleNamespace

    from db.accessors import agent_access
    from env.audio import env as audio_env

    origin = "https://app.example.test"
    binding = {
        "user_id": USER["id"], "organization_id": USER["organization"]["id"],
        "workspace_id": USER["workspace"]["id"], "origin": origin,
    }
    monkeypatch.setattr(audio_env, "audio_studio_owner", json.dumps(binding))

    async def state():
        return SimpleNamespace(enabled=False, revision=1, changed_at=None)

    async def enable(_revision):
        raise AssertionError("never enabled")

    monkeypatch.setattr(agent_access, "state", state)
    monkeypatch.setattr(agent_access, "enable", enable)
    assert client.get(READ, headers=_headers()).status_code == 200
    calls = who.call_count
    response = client.post(ENABLE, headers={**_headers(prefix="key"), "origin": origin}, json={"expected_revision": 1})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "agent_access_owner_required"
    assert who.call_count == calls + 1


def test_each_gate_request_logs_the_class_of_its_pass(client, who, clock, caplog):
    """Counted on the test app, these classes show whether the header crosses the gateway and how
    often the pass saves a lookup."""
    caplog.set_level(logging.INFO)
    assert client.get(READ, headers=_headers(None)).status_code == 200
    assert client.get(READ, headers=_headers("short")).status_code == 200
    assert client.get(READ, headers=_headers()).status_code == 200  # the tab's first request
    assert client.get(READ, headers=_headers()).status_code == 200  # held: no lookup
    assert client.get(READ, headers=_headers(OTHER_PASS, prefix="key")).status_code == 403
    clock[0] += USER_MINUTE
    assert client.get(READ, headers=_headers(prefix="refused")).status_code == 403
    who.mock(return_value=httpx.Response(429))
    _unavailable(client.get(READ, headers=_headers(OTHER_PASS)), "30")
    outcomes = [
        record.getMessage().removeprefix("caller_pass_outcome=")
        for record in caplog.records
        if record.getMessage().startswith("caller_pass_outcome=")
    ]
    assert outcomes == ["absent", "malformed", "unknown", "accepted", "rejected", "rejected", "unknown"]
    assert who.call_count == 6


def test_logs_carry_no_token_pass_hash_or_id(client, who, clock, caplog):
    caplog.set_level(logging.DEBUG)
    first = _headers()
    assert client.get(READ, headers=first).status_code == 200
    clock[0] += USER_MINUTE
    assert client.get(READ, headers=_headers(prefix="key")).status_code == 403
    who.mock(return_value=httpx.Response(429))
    client.get(READ, headers=_headers())
    cache = client.app.state.caller_identity_cache
    secrets = [first["x-apps-token"], PASS, USER["id"], USER["organization"]["id"], USER["workspace"]["id"]]
    secrets += list(cache._passes) + list(cache._entries)
    for value in secrets:
        assert value not in caplog.text
    assert PASS not in "".join(cache._passes)


def test_the_pass_store_is_bounded(client, who, monkeypatch):
    monkeypatch.setattr(identity_module, "_MAX_PASSES", 2)
    for value in ("A" * 43, "B" * 43, "C" * 43):
        assert client.get(READ, headers=_headers(value)).status_code == 200
    assert len(client.app.state.caller_identity_cache._passes) == 2
