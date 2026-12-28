"""OAuth discovery through the native transport and the self-hosted owner boundary."""

import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
import json
import re
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider, TokenStorage
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientMetadata
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from api.mail import netguard
from api.mcp import oauth, oauth_clients, oauth_grants
from api.mcp.registry import OPERATIONS
from conftest import build_app
from db.accessors import agent_access, mail_account, mail_message, mail_sync_state, mcp_client, mcp_settings
from db.models.agent_access import AgentAccess
from db.models.mail_message import MailMessage
from db.models.mcp_client import McpClient
from env.deployment import env as deployment
from env.selfhost import env

ORIGIN = "https://mail.example.test"
RESOURCE = ORIGIN + "/api/mcp"
SETTINGS = "/api/v1/settings/mcp"
CALLBACK = "http://localhost:3456/callback"


@pytest.fixture
def store(monkeypatch):
    """Run the actual ORM queries against two isolated tables without a live database."""
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for table in (AgentAccess, McpClient):
        table.__table__.create(engine)

    @asynccontextmanager
    async def session():
        with Session(engine, expire_on_commit=False) as db, db.begin():
            yield SimpleNamespace(add=db.add, **{
                name: AsyncMock(wraps=getattr(db, name)) for name in ("get", "delete", "scalar", "scalars")
            })

    session.begin = session
    monkeypatch.setattr(mcp_client, "get_session_maker", lambda: session)
    monkeypatch.setattr(agent_access, "get_session_maker", lambda: session)

    async def enabled():
        return (await agent_access.state()).enabled

    monkeypatch.setattr(agent_access, "is_enabled", enabled)
    with Session(engine) as db, db.begin():
        db.add(AgentAccess(enabled=True))
    yield engine
    engine.dispose()


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.setattr(deployment, "deployment_profile", "selfhosted")
    monkeypatch.setattr(env, "selfhost_owner", json.dumps({"subject": "owner", "origin": ORIGIN}))
    monkeypatch.setattr(env, "selfhost_proxy_secret", secrets.token_urlsafe(32))
    monkeypatch.setattr(env, "selfhost_proxy_addresses", "")
    return {env.selfhost_user_header: "owner", env.selfhost_proxy_secret_header: env.selfhost_proxy_secret, "Origin": ORIGIN}


@pytest.fixture
def browser(owner, store):
    with TestClient(build_app(), base_url=ORIGIN, follow_redirects=False) as client:
        yield client


def discover(client):
    challenge = client.post(RESOURCE)
    assert challenge.status_code == 401
    metadata = re.search(r'resource_metadata="([^"]+)"', challenge.headers["www-authenticate"])[1]
    protected = client.get(metadata).json()
    assert protected["resource"] == RESOURCE
    issuer, = protected["authorization_servers"]
    server = client.get(issuer + "/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == ORIGIN
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["authorization_response_iss_parameter_supported"]
    assert server["client_id_metadata_document_supported"]
    return server


def request_params(client, client_id=None):
    server = discover(client)
    if not client_id:
        result = client.post(server["registration_endpoint"], json={
            "client_name": "Test CLI", "redirect_uris": ["http://localhost:1234/callback", "https://app.example.test/a"],
            "token_endpoint_auth_method": "none",
        })
        assert result.status_code == 201
        client_id = result.json()["client_id"]
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    common = dict(client_id=client_id, resource=RESOURCE, redirect_uri=CALLBACK)
    return (
        dict(common, response_type="code", code_challenge_method="S256", code_challenge=challenge, state="test-only"),
        dict(common, grant_type="authorization_code", code_verifier=verifier),
    )


def consent(client, owner, params, decision="allow"):
    response = client.get(oauth.AUTHORIZE, headers=owner, params=params)
    assert response.status_code == 303
    page = urlsplit(response.headers["location"])
    assert page.path == "/mcp-consent"
    preview = client.get(SETTINGS + "/consent", params={"request_id": page.fragment}, headers=owner)
    foreign = {**owner, "Origin": "https://other.example.test"}
    assert client.get(SETTINGS + "/consent", params={"request_id": page.fragment}, headers=foreign).status_code == 403
    assert preview.json()["redirect_host"] == urlsplit(params["redirect_uri"]).netloc
    assert preview.json()["name"] == "Test CLI"
    form = {"request_id": page.fragment, "decision": decision}
    without_origin = {k: v for k, v in owner.items() if k != "Origin"}
    for headers in ({}, without_origin, {**owner, env.selfhost_user_header: "other"}, foreign):
        assert client.post(oauth.AUTHORIZE, data=form, headers=headers).status_code in (401, 403)
    result = client.post(oauth.AUTHORIZE, data=form, headers=owner)
    assert result.status_code == 303
    assert client.post(oauth.AUTHORIZE, data=form, headers=owner).status_code == 400
    assert result.headers["location"].startswith(params["redirect_uri"] + "?")
    query = parse_qs(urlsplit(result.headers["location"]).query)
    assert query["iss"] == [ORIGIN] and query["state"] == [params["state"]]
    return query


def exchange(client, owner):
    params, token = request_params(client)
    token["code"] = consent(client, owner, params)["code"][0]
    response = client.post(oauth.TOKEN, data=token)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert client.post(oauth.TOKEN, data=token).status_code == 400
    return token, response.json()


def bearer(tokens):
    return {"Authorization": "Bearer " + tokens["access_token"]}


def refresh(request, tokens):
    return dict(client_id=request["client_id"], grant_type="refresh_token", resource=RESOURCE, refresh_token=tokens["refresh_token"])


@pytest.mark.anyio
async def test_sdk_reads_only_after_consent(browser, owner, monkeypatch, store, caplog):
    account = str(uuid4())
    row = MailMessage(id=str(uuid4()), account_id=account, provider_uid="1", subject="Example", body_text="test-only")
    monkeypatch.setattr(mcp_settings, "effective_account_ids", AsyncMock(return_value=frozenset({account})))
    monkeypatch.setattr(mail_account, "list_for_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(mail_sync_state, "list_for_accounts", AsyncMock(return_value=[]))
    monkeypatch.setattr(mail_message, "inbox_counts", AsyncMock(return_value={}))
    monkeypatch.setattr(mail_message, "list_page", AsyncMock(return_value=[row]))
    monkeypatch.setattr(mail_message, "get_scoped_message", AsyncMock(return_value=row))
    storage = AsyncMock(spec=TokenStorage)
    storage.get_tokens.return_value = storage.get_client_info.return_value = None
    callback = {}

    async def open_browser(url):
        assert urlsplit(url).path == oauth.AUTHORIZE
        params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        callback.update(consent(browser, owner, params))

    async def receive_callback():
        return AuthorizationCodeResult(**{k: v[0] for k, v in callback.items()})

    auth = OAuthClientProvider(
        RESOURCE,
        OAuthClientMetadata.model_validate({
            "client_name": "Test CLI", "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none",
        }),
        storage, open_browser, receive_callback,
    )
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=browser.app), auth=auth) as http:
        async with Client(streamable_http_client(RESOURCE, http_client=http, terminate_on_close=False)) as client:
            tools = (await client.list_tools()).tools
            assert len(tools) == 4 and [t.name for t in tools] == [op.operation_id for op in OPERATIONS]
            for tool in tools:
                args = {"message_id": row.id} if tool.name == "liam_mail_read" else {}
                result = await client.call_tool(tool.name, args)
                assert not result.is_error
                assert result.structured_content["scope"] == [account]
    tokens = storage.set_tokens.await_args.args[0].model_dump()
    with Session(store) as db:
        saved = db.query(McpClient).one().model_dump_json()
    for value in (callback["code"][0], tokens["access_token"], tokens["refresh_token"]):
        assert value not in saved and value not in caplog.text
    for path in (SETTINGS, SETTINGS + "/clients", "/api/agent-read/v1/mail/accounts", oauth.AUTHORIZE):
        for headers in (bearer(tokens), {**owner, **bearer(tokens)}):
            assert browser.get(path, headers=headers).status_code in (401, 403)
    assert browser.post(RESOURCE, headers={"Authorization": "Bearer " + tokens["refresh_token"]}).status_code == 401


def test_redirect_pkce_resource_and_consent(browser, owner):
    params, token = request_params(browser)
    for change in ({"resource": None}, {"resource": ORIGIN}, {"code_challenge_method": "plain"},
                   {"code_challenge_method": None}, {"redirect_uri": CALLBACK + "?extra"},
                   {"redirect_uri": "https://app.example.test/a/"}, {"redirect_uri": "https://app.example.test:443/a"}):
        assert browser.get(oauth.AUTHORIZE, headers=owner, params={**params, **change}).status_code == 400
    assert browser.get(oauth.AUTHORIZE, headers=owner, params={**params, "redirect_uri": "https://app.example.test/a"}).status_code == 303
    assert browser.get(oauth.AUTHORIZE, params=params).status_code == 401
    assert consent(browser, owner, params, "deny")["error"] == ["access_denied"]
    token["code"] = consent(browser, owner, params)["code"][0]
    for change in ({"code_verifier": secrets.token_urlsafe(32)}, {"resource": ORIGIN}, {"resource": ""},
                   {"client_id": "other"}, {"redirect_uri": "http://localhost:1234/callback"}):
        assert browser.post(oauth.TOKEN, data={**token, **change}).status_code == 400
    assert browser.post(oauth.TOKEN, data={k: v for k, v in token.items() if k != "resource"}).status_code == 400


def test_rotation_expiry_replay_and_revocation(browser, owner, store):
    request, tokens = exchange(browser, owner)
    with Session(store) as db, db.begin():
        db.get(McpClient, request["client_id"]).access_until = 1
    assert browser.post(RESOURCE, headers=bearer(tokens)).status_code == 401
    first = refresh(request, tokens)
    assert browser.post(oauth.TOKEN, data={**first, "resource": ORIGIN}).status_code == 400
    rotated = browser.post(oauth.TOKEN, data=first).json()
    assert tokens["refresh_token"] != rotated["refresh_token"]
    assert browser.post(oauth.TOKEN, data=first).status_code == 400
    assert browser.post(oauth.TOKEN, data=refresh(request, rotated)).status_code == 400
    assert browser.post(RESOURCE, headers=bearer(rotated)).status_code == 401
    request, tokens = exchange(browser, owner)
    listed, = browser.get(SETTINGS + "/clients", headers=owner).json()
    assert listed["client_id"] == request["client_id"]
    for _ in range(2):
        assert browser.post(SETTINGS + "/revoke", headers=owner, json={"client_id": listed["client_id"]}).is_success
    assert browser.post(RESOURCE, headers=bearer(tokens)).status_code == 401
    assert browser.post(oauth.TOKEN, data=refresh(request, tokens)).status_code == 400


def test_switch_revokes_even_after_reenable(browser, owner, store):
    request, tokens = exchange(browser, owner)
    with Session(store) as db, db.begin():
        switch = db.get(AgentAccess, "installation")
        switch.enabled = False
        switch.revision += 1
    for method in ("GET", "DELETE", "OPTIONS", "POST"):
        response = browser.request(method, RESOURCE, headers=bearer(tokens))
        assert response.status_code == 403 and response.json()["detail"] == "agent_access_disabled"
    preflight = browser.options(RESOURCE, headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"})
    assert preflight.status_code == 403 and preflight.json()["detail"] == "agent_access_disabled"
    assert browser.post(oauth.TOKEN, data=refresh(request, tokens)).status_code == 403
    with Session(store) as db, db.begin():
        switch = db.get(AgentAccess, "installation")
        switch.enabled = True
        switch.revision += 1
    assert browser.post(RESOURCE, headers=bearer(tokens)).status_code == 401
    assert browser.post(oauth.TOKEN, data=refresh(request, tokens)).status_code == 400


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_cimd_portless_loopback_and_document_checks(browser, owner, monkeypatch, host):
    url = "https://client.example.test/client.json"
    params, token = request_params(browser, url)
    registered = f"http://{host}/callback"
    params["redirect_uri"] = token["redirect_uri"] = f"http://{host}:3456/callback"
    data = {"client_id": url, "client_name": "Test CLI", "redirect_uris": [registered]}
    resolver = AsyncMock(return_value=["127.0.0.1"])
    monkeypatch.setattr(netguard, "resolve_public", resolver)
    assert browser.get(oauth.AUTHORIZE, params=params, headers=owner).status_code == 400
    resolver.assert_awaited_once()

    async def stalled(host):
        await asyncio.sleep(10)

    with monkeypatch.context() as patch:
        patch.setattr(oauth_clients, "DOCUMENT_TIMEOUT", 0.01)
        patch.setattr(netguard, "resolve_public", stalled)
        assert browser.get(oauth.AUTHORIZE, params=params, headers=owner).status_code == 503
    resolver.return_value = ["192.0.2.1"]
    monkeypatch.setattr(netguard, "is_public_ip", lambda ip: ip == "192.0.2.1")

    async def get_document(self, request):
        assert request.method == "GET" and str(request.url) == url
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(data).encode()), headers={"Content-Type": "application/json"})

    monkeypatch.setattr(netguard.PinnedStreamingTransport, "handle_async_request", get_document)
    token["code"] = consent(browser, owner, params)["code"][0]
    assert browser.post(oauth.TOKEN, data={**token, "redirect_uri": registered}).status_code == 400
    assert browser.post(oauth.TOKEN, data=token).status_code == 200
    data["client_id"] += "/other"
    assert browser.get(oauth.AUTHORIZE, params=params, headers=owner).status_code == 400
    data.update(client_id=url, extra="x" * oauth_clients.MAX_BYTES)
    assert browser.get(oauth.AUTHORIZE, params=params, headers=owner).status_code == 400


def test_portless_loopback_registration_only_allows_the_port_to_change(browser, owner):
    registration = browser.post(oauth.REGISTER, json={
        "client_name": "Test CLI",
        "redirect_uris": ["http://localhost/return?cli=1", "https://localhost/callback", "http://localhost:1234/fixed"],
    })
    assert registration.status_code == 201
    params, _ = request_params(browser, registration.json()["client_id"])

    def authorize(uri):
        return browser.get(oauth.AUTHORIZE, headers=owner, params={**params, "redirect_uri": uri}).status_code

    for port in (3456, 65535):
        assert authorize(f"http://localhost:{port}/return?cli=1") == 303
    for uri in ("http://127.0.0.1:3456/return?cli=1", "http://localhost:3456/other?cli=1",
                "http://localhost:3456/return?cli=2", "https://localhost:3456/return?cli=1",
                "https://localhost:3456/callback", "http://localhost:3456/fixed",
                "http://localhost:0/return?cli=1", "http://localhost:65536/return?cli=1"):
        assert authorize(uri) == 400


def test_expired_consent_code_and_refresh(browser, owner, store):
    params, token = request_params(browser)
    page = browser.get(oauth.AUTHORIZE, headers=owner, params=params)
    with Session(store) as db, db.begin():
        db.get(McpClient, params["client_id"]).pending_until = 1
    form = {"request_id": urlsplit(page.headers["location"]).fragment, "decision": "allow"}
    assert browser.post(oauth.AUTHORIZE, data=form, headers=owner).status_code == 400
    token["code"] = consent(browser, owner, params)["code"][0]
    with Session(store) as db, db.begin():
        db.get(McpClient, params["client_id"]).pending_until = 1
    assert browser.post(oauth.TOKEN, data=token).status_code == 400
    request, tokens = exchange(browser, owner)
    with Session(store) as db, db.begin():
        db.get(McpClient, request["client_id"]).refresh_until = 1
    assert browser.post(oauth.TOKEN, data=refresh(request, tokens)).status_code == 400


def test_registration_rejects_ambiguous_destinations_and_never_echoes_credentials(browser, caplog):
    for uri in ("http://app.example.test/a", "https://*.example.test/a", "https://app.example.test/a#b",
                "https://app.example.test/a?code=x", "https://app.example.test@other.example.test/a"):
        assert browser.post(oauth.REGISTER, json={"client_name": "Client", "redirect_uris": [uri]}).status_code == 400
    value = secrets.token_urlsafe(32)
    response = browser.post(oauth.REGISTER, json={"client_name": "Client", "redirect_uris": [CALLBACK], "client_secret": value})
    assert response.status_code == 400 and value not in response.text and value not in caplog.text
    assert browser.post(oauth.TOKEN, content=b"resource=a&resource=b",
                        headers={"Content-Type": "application/x-www-form-urlencoded"}).status_code == 400


def test_limits(browser, monkeypatch, store):
    monkeypatch.setattr(mcp_client, "MAX_CLIENTS", 2)
    for _ in range(3):
        request_params(browser)
    with Session(store) as db:
        assert db.query(McpClient).count() == 2
    for path, limit in ((oauth.REGISTER, 20), (oauth.TOKEN, 120)):
        for _ in range(limit + 1):
            response = browser.post(path)
        assert response.status_code == 429 and "retry-after" in response.headers


def test_studio_does_not_mount_selfhosted_oauth():
    with TestClient(build_app()) as client:
        for path in (oauth.SERVER, oauth_grants.PROTECTED, oauth.AUTHORIZE, oauth.REGISTER, oauth.TOKEN, SETTINGS + "/clients"):
            assert client.get(path).status_code == 404
        assert client.post(SETTINGS + "/revoke", json={"client_id": "test-only"}).status_code == 404
