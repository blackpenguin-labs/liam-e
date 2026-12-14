"""Sign-in in the ``selfhosted`` profile through a trusted OIDC proxy (#253).

The app, the ``/api/v1`` caller gate and the owner check are the real code; the proxy is played by
the test client's headers, and the switch and prompt store are in-memory stand-ins. No request
reaches a Users API: any outbound call fails the test.
"""

from collections.abc import Iterator
import json
import logging
from types import SimpleNamespace

from env.deployment import env as deployment_env
from env.selfhost import env as selfhost_env
from fastapi.testclient import TestClient
import pytest
import respx
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocketDisconnect

from api.owner_access import OwnerVerdict, owner_binding, studio_owner_verdict
from api.selfhost_auth import ProxyVerdict, proxy_verdict
from db.accessors import agent_access, prompt_template

ORIGIN = "https://mail.example.test"
SUBJECT = "owner-subject-test-only"
OTHER_SUBJECT = "someone-else-test-only"
SECRET = "proxy-secret-test-only-0123456789abcdef"
SECRET_HEADER = "x-liam-proxy-secret"
USER_HEADER = "x-auth-request-user"
BINDING = json.dumps({"subject": SUBJECT, "origin": ORIGIN})
PROXIED = {SECRET_HEADER: SECRET, USER_HEADER: SUBJECT}
OWNER_WRITE = {**PROXIED, "origin": ORIGIN}

READ = "/api/v1/prompts"
WRITE = "/api/v1/prompts"  # POST; an empty body answers 422 once past the gate
SETTINGS = "/api/v1/settings/agent-access"
ENABLE = "/api/v1/settings/agent-access/enable"
DISABLE = "/api/v1/settings/agent-access/disable"


class Switch:
    def __init__(self) -> None:
        self.enabled = False
        self.revision = 1

    async def is_enabled(self) -> bool:
        return self.enabled

    async def state(self):
        return SimpleNamespace(enabled=self.enabled, revision=self.revision, changed_at=None)

    async def enable(self, expected_revision: int):
        self.enabled, self.revision = True, self.revision + 1
        return await self.state()

    async def disable(self):
        self.enabled, self.revision = False, self.revision + 1
        return await self.state()


@pytest.fixture
def selfhosted(monkeypatch) -> None:
    monkeypatch.setattr(deployment_env, "deployment_profile", "selfhosted")
    monkeypatch.setattr(selfhost_env, "selfhost_owner", BINDING)
    monkeypatch.setattr(selfhost_env, "selfhost_proxy_secret", SECRET)
    monkeypatch.setattr(selfhost_env, "selfhost_proxy_secret_header", SECRET_HEADER)
    monkeypatch.setattr(selfhost_env, "selfhost_user_header", USER_HEADER)
    monkeypatch.setattr(selfhost_env, "selfhost_proxy_addresses", "")


@pytest.fixture
def switch(monkeypatch) -> Switch:
    fake = Switch()
    for name in ("is_enabled", "state", "enable", "disable"):
        monkeypatch.setattr(agent_access, name, getattr(fake, name))

    async def no_prompts():
        return []

    monkeypatch.setattr(prompt_template, "list_templates", no_prompts)
    return fake


@pytest.fixture
def client(selfhosted, switch) -> Iterator[TestClient]:
    from api.main import create_app

    with respx.mock(assert_all_called=False):  # any outbound request fails the test
        yield TestClient(create_app())


def _refused(response, status: int, detail: str) -> None:
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    assert response.headers["cache-control"] == "no-store"


def test_the_proxied_owner_reaches_reads_writes_and_owner_actions(client, switch):
    assert client.get(READ, headers=PROXIED).status_code == 200
    assert client.post(WRITE, headers=OWNER_WRITE, json={}).status_code == 422
    settings = client.get(SETTINGS, headers=PROXIED)
    assert settings.status_code == 200
    assert settings.json()["owner_bound"] is True
    response = client.post(ENABLE, headers=OWNER_WRITE, json={"expected_revision": 1})
    assert response.status_code == 200
    assert switch.enabled is True


@pytest.mark.parametrize("headers", [
    {},
    {USER_HEADER: SUBJECT},
    {SECRET_HEADER: "wrong-secret-test-only-0123456789abcdef", USER_HEADER: SUBJECT},
    {SECRET_HEADER: SECRET},
    {SECRET_HEADER: SECRET, USER_HEADER: ""},
    {SECRET_HEADER: SECRET, USER_HEADER: "has space"},
], ids=["nothing", "no-secret", "wrong-secret", "no-identity", "empty-identity", "malformed-identity"])
@pytest.mark.parametrize("method,path", [("GET", READ), ("GET", SETTINGS), ("POST", WRITE), ("POST", DISABLE)])
def test_requests_that_did_not_come_through_the_proxy_get_401_everywhere(client, switch, headers, method, path):
    response = client.request(method, path, headers={**headers, "origin": ORIGIN}, json={})
    _refused(response, 401, "unauthenticated")
    assert switch.revision == 1


def test_a_repeated_identity_or_secret_header_is_refused(client):
    repeated_user = [(SECRET_HEADER, SECRET), (USER_HEADER, SUBJECT), (USER_HEADER, SUBJECT)]
    repeated_secret = [(SECRET_HEADER, SECRET), (SECRET_HEADER, SECRET), (USER_HEADER, SUBJECT)]
    _refused(client.get(READ, headers=repeated_user), 401, "unauthenticated")
    _refused(client.get(READ, headers=repeated_secret), 401, "unauthenticated")


@pytest.mark.parametrize("method,path", [("GET", READ), ("GET", SETTINGS), ("POST", WRITE), ("POST", ENABLE)])
def test_another_signed_in_user_gets_403(client, switch, method, path):
    headers = {SECRET_HEADER: SECRET, USER_HEADER: OTHER_SUBJECT, "origin": ORIGIN}
    _refused(client.request(method, path, headers=headers, json={"expected_revision": 1}), 403, "owner_required")
    assert switch.enabled is False


@pytest.mark.parametrize("binding", [None, "", "not json", json.dumps({"subject": SUBJECT}),
                                     json.dumps({"subject": SUBJECT, "origin": "http://mail.example.test"}),
                                     json.dumps({"subject": "a b", "origin": ORIGIN})])
def test_a_missing_or_malformed_binding_refuses_everything(client, monkeypatch, binding):
    monkeypatch.setattr(selfhost_env, "selfhost_owner", binding)
    assert owner_binding() is None
    _refused(client.get(READ, headers=PROXIED), 403, "owner_required")
    _refused(client.post(WRITE, headers=OWNER_WRITE, json={}), 403, "owner_required")


@pytest.mark.parametrize("secret", [None, "", "short-test-only"])
def test_a_missing_or_short_configured_secret_refuses_everything(client, monkeypatch, secret):
    monkeypatch.setattr(selfhost_env, "selfhost_proxy_secret", secret)
    headers = {SECRET_HEADER: secret or "", USER_HEADER: SUBJECT}
    _refused(client.get(READ, headers=headers), 401, "unauthenticated")


def test_outside_agents_stay_refused(client, switch):
    switch.enabled = True
    _refused(client.get(READ, headers={**PROXIED, "x-api-key": "key-test-only"}), 403, "agent_access_unavailable")


@pytest.mark.parametrize("origin", [None, "https://evil.example.test"])
def test_writes_and_websockets_need_the_bound_origin(client, switch, origin):
    headers = {**PROXIED, **({"origin": origin} if origin else {})}
    _refused(client.post(WRITE, headers=headers, json={}), 403, "origin_refused")
    _refused(client.post(DISABLE, headers=headers), 403, "origin_refused")
    assert switch.revision == 1
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/v1/audio/live/transcription", headers=headers):
            pass


def test_proxy_addresses_limit_the_peers(client, monkeypatch):
    monkeypatch.setattr(selfhost_env, "selfhost_proxy_addresses", "10.0.0.0/8, 192.0.2.7")
    # The test client's peer is "testclient", which is no IP address: refused.
    _refused(client.get(READ, headers=PROXIED), 401, "unauthenticated")


def _connection(headers: dict[str, str], client_host: str = "192.0.2.7", method: str = "GET") -> HTTPConnection:
    raw = [(name.encode(), value.encode()) for name, value in headers.items()]
    return HTTPConnection({"type": "http", "method": method, "path": "/", "headers": raw, "client": (client_host, 1234)})


def test_proxy_verdict_checks_the_peer_address(selfhosted, monkeypatch):
    monkeypatch.setattr(selfhost_env, "selfhost_proxy_addresses", "10.0.0.0/8, 192.0.2.7")
    assert proxy_verdict(_connection(PROXIED, "192.0.2.7")) is ProxyVerdict.OWNER
    assert proxy_verdict(_connection(PROXIED, "10.1.2.3")) is ProxyVerdict.OWNER
    assert proxy_verdict(_connection(PROXIED, "198.51.100.1")) is ProxyVerdict.UNAUTHENTICATED


def test_header_names_are_configurable(selfhosted, monkeypatch):
    monkeypatch.setattr(selfhost_env, "selfhost_user_header", "X-Forwarded-User")
    monkeypatch.setattr(selfhost_env, "selfhost_proxy_secret_header", "X-Proxy-Token")
    assert proxy_verdict(_connection({"x-proxy-token": SECRET, "x-forwarded-user": SUBJECT})) is ProxyVerdict.OWNER
    assert proxy_verdict(_connection(PROXIED)) is ProxyVerdict.UNAUTHENTICATED


async def test_the_owner_verdict_uses_the_proxy_and_the_bound_origin(selfhosted):
    assert await studio_owner_verdict(_connection(PROXIED)) is OwnerVerdict.OWNER
    assert await studio_owner_verdict(_connection({**PROXIED, "origin": ORIGIN}, method="POST")) is OwnerVerdict.OWNER
    assert await studio_owner_verdict(_connection(PROXIED, method="POST")) is OwnerVerdict.NOT_OWNER
    assert await studio_owner_verdict(_connection({**PROXIED, "x-api-key": "k"})) is OwnerVerdict.NOT_OWNER
    other = {SECRET_HEADER: SECRET, USER_HEADER: OTHER_SUBJECT}
    assert await studio_owner_verdict(_connection(other)) is OwnerVerdict.NOT_OWNER


def test_the_studio_profile_ignores_the_proxy_headers(monkeypatch, selfhosted):
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    from env.audio import env as audio_env

    monkeypatch.setattr(audio_env, "audio_studio_owner", None)
    assert owner_binding() is None  # the Studio binding is AUDIO_STUDIO_OWNER, not SELFHOST_OWNER


def test_no_secret_or_subject_in_logs_or_bodies(client, caplog):
    caplog.set_level(logging.DEBUG)
    bodies = [
        client.get(READ, headers={SECRET_HEADER: "wrong-" + SECRET, USER_HEADER: SUBJECT}).text,
        client.get(READ, headers={SECRET_HEADER: SECRET, USER_HEADER: OTHER_SUBJECT}).text,
        client.post(WRITE, headers=PROXIED, json={}).text,
    ]
    text = caplog.text + "".join(bodies)
    for value in (SECRET, SUBJECT, OTHER_SUBJECT):
        assert value not in text
