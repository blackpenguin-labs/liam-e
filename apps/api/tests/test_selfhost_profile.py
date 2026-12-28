"""The selfhosted profile reaches no Studio service (#255): connectors, telemetry, MCP and secrets.

Every test denies the network: an ``httpx`` client or a socket connection fails the test, so a
pass means no request left the process, even with a Mistral key configured for the chat model.
"""

from __future__ import annotations

import hashlib
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
import requests
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api.calendar import google, google_write
from api.mail import connectors, sync
from api.mcp import access
from api.mcp.access import DenyReadAccess, get_read_access_verifier
from api.mcp.transport import MCP_MOUNT_PATH
from api.routers.api.v1.calendar.connections import google as google_routes
from api.routers.api.v1.mail import accounts as account_routes
from api.routers.api.v1.mail import connectors as connector_routes
from conftest import build_app
from db.accessors import agent_access
from env import telemetry
from env.deployment import env as deployment_env
import utils.mistral as mistral_utils


@pytest.fixture
def selfhosted(monkeypatch):
    monkeypatch.setattr(deployment_env, "deployment_profile", "selfhosted")
    monkeypatch.setattr(mistral_utils.env, "mistral_api_key", "test-only-key")

    def refuse(*args, **kwargs):
        pytest.fail("no network request may leave the selfhosted app")

    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    # The outside-access switch is on, so a refusal can only come from the profile.
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))


@pytest.mark.anyio
@pytest.mark.parametrize("call", [
    lambda: connectors.list_connectors(),
    lambda: connectors.list_tools("gmail"),
    lambda: connectors.call_read_tool("gmail", "search_threads", {}),
])
async def test_connector_calls_raise_before_any_request(selfhosted, call):
    with pytest.raises(connectors.ConnectorsUnavailableError):
        await call()


def test_connectors_unavailable_is_a_missing_mistral_credential():
    assert issubclass(connectors.ConnectorsUnavailableError, mistral_utils.MistralNotConfiguredError)


def test_sync_reports_a_final_connector_error():
    from api.mail import jobs

    code = sync._error_code(connectors.ConnectorsUnavailableError("x"))
    assert code == "connectors_unavailable"
    assert code in jobs._SYNC_FINAL_ERRORS


# A fresh process, because the workspace source caches its reader per process: the guard is
# installed before the import, so a lookup the profile should have prevented ends the child with
# a non-zero status instead of degrading to unset values behind a warning.
SECRETS_CHILD = """
import socket


def refused(*args, **kwargs):
    raise SystemExit(2)


socket.socket.connect = refused
from typing import Annotated

from env import BaseEnv, WorkspaceSecret


class Settings(BaseEnv):
    liam_test_secret: Annotated[str | None, WorkspaceSecret()] = None


print(Settings().liam_test_secret or "unset")
"""


@pytest.mark.parametrize("profile,expected", [
    ("selfhosted", (0, "unset")),
    ("studio", (2, "")),
])
@pytest.mark.parametrize("name", ["DEPLOYMENT_PROFILE", "deployment_profile"])
def test_workspace_secrets_follow_the_deployment_profile_in_a_fresh_process(name, profile, expected):
    """``MISTRAL_SECRETS_ENABLED`` is ignored when self-hosted, whatever case the settings accept;
    the studio profile asks as before."""
    result = subprocess.run(
        [sys.executable, "-c", SECRETS_CHILD], capture_output=True, text=True, timeout=30, check=False,
        env={name: profile, "MISTRAL_SECRETS_ENABLED": "true", "MISTRAL_API_KEY": "test-only-key",
             "MISTRAL_BASE_URL": "http://127.0.0.1:9"},
    )
    assert (result.returncode, result.stdout.strip()) == expected


def test_workspace_secrets_follow_the_deployment_profile_from_the_env_file(tmp_path):
    """The profile in the ``.env`` file binds the secrets source the same way it binds the settings,
    in either case of the name: the source must see the profile the settings see."""
    root = tmp_path / "fake-root"
    shutil.copytree(Path(__file__).resolve().parents[3] / "packages/py/env/src/env", root / "env",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (root / "package.json").write_text('{"name": "fake-root"}', encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'fake-root'\n", encoding="utf-8")
    for name in ("DEPLOYMENT_PROFILE", "deployment_profile"):
        (root / ".env").write_text(f"{name}=selfhosted\n", encoding="utf-8")
        # The guard inside the child proves the copy is the loaded one: a wrong import fails loudly.
        child = SECRETS_CHILD + (
            "\nimport env._base\n"
            f"assert env._base.__file__.startswith({str(root)!r}), env._base.__file__\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", child], capture_output=True, text=True, timeout=30, check=False,
            env={"MISTRAL_SECRETS_ENABLED": "true", "MISTRAL_API_KEY": "test-only-key",
                 "MISTRAL_BASE_URL": "http://127.0.0.1:9", "PYTHONPATH": str(root)},
        )
        assert (result.returncode, result.stdout.strip()) == (0, "unset"), result.stderr


# The chat key fallback over a service-account token, also in a fresh process with the guard before
# the import: without the profile check it asks Studio for ``llm_api_key`` and the child ends with 2.
SA_CHILD = """
import asyncio
import socket


def refused(*args, **kwargs):
    raise SystemExit(2)


socket.socket.connect = refused
from env import llm

print(asyncio.run(llm.api_key()) or "unset")
"""


@pytest.mark.parametrize("name", ["DEPLOYMENT_PROFILE", "deployment_profile"])
def test_the_service_account_chat_key_fallback_is_closed_when_selfhosted(name, tmp_path):
    """Without a local chat key and with a service-account token, self-hosted never asks Studio for
    ``llm_api_key``, whatever case the settings accept; the studio profile asks as before."""
    token = tmp_path / "sa-token"
    token.write_text("test-only-token", encoding="utf-8")
    for profile, expected in (("selfhosted", (0, "unset")), ("studio", (2, ""))):
        result = subprocess.run(
            [sys.executable, "-c", SA_CHILD], capture_output=True, text=True, timeout=30, check=False,
            env={name: profile, "MISTRAL_SECRETS_ENABLED": "true", "MISTRAL_SA_TOKEN_PATH": str(token),
                 "MISTRAL_BASE_URL": "http://127.0.0.1:9"},
        )
        assert (result.returncode, result.stdout.strip()) == expected, result.stderr


@pytest.mark.anyio
@pytest.mark.parametrize("route", [
    lambda: connector_routes.list_connectors(),
    lambda: connector_routes.list_tools("gmail"),
    lambda: connector_routes.connect_connector("gmail"),
])
async def test_connector_routes_answer_a_defined_refusal(selfhosted, route):
    with pytest.raises(HTTPException) as caught:
        await route()
    assert caught.value.status_code == 503
    assert caught.value.detail["code"] == "connectors_unavailable"


@pytest.mark.anyio
async def test_account_options_hide_connectors(selfhosted, monkeypatch):
    listing = AsyncMock()
    monkeypatch.setattr(connectors, "list_connectors", listing)
    options = await account_routes.account_options()
    assert options.studio_connectors is False
    assert options.gmail_connector is False and options.outlook_connector is False
    listing.assert_not_called()


@pytest.mark.anyio
async def test_account_options_studio_unchanged(monkeypatch):
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    monkeypatch.setattr(connectors, "list_connectors", AsyncMock(return_value=[{"name": "gmail", "id": "1"}]))
    options = await account_routes.account_options()
    assert options.studio_connectors is True and options.gmail_connector is True


@pytest.fixture
def no_google_client(monkeypatch):
    from env.mail import env as mail_env

    monkeypatch.setattr(mail_env, "mail_oauth_google_client_id", None)
    monkeypatch.setattr(mail_env, "mail_oauth_google_client_secret", None)


@pytest.mark.anyio
async def test_google_calendar_routes_answer_a_defined_refusal(selfhosted, no_google_client):
    # Self-hosted, Google Calendar needs the app's own OAuth client (#259); without it, as before.
    with pytest.raises(HTTPException) as caught:
        await google_routes.calendars()
    assert (caught.value.status_code, caught.value.detail) == (503, "connectors_unavailable")
    with pytest.raises(google.GoogleError) as error:
        await google.live_call("list_calendars", {})
    assert error.value.code == "connectors_unavailable"
    options = await account_routes.account_options()
    assert options.google_calendar_oauth is False


@pytest.mark.anyio
async def test_google_calendar_write_certainly_not_applied(selfhosted, no_google_client):
    result = await google_write.call("create_event", {"calendarId": "primary"})
    assert (result.kind, result.reason) == ("failed", "connectors_unavailable")


@pytest.mark.anyio
async def test_a_refused_google_calendar_write_answers_503_over_http(selfhosted, no_google_client, monkeypatch):
    """A write proposal on a Google source left in the database answers the connector refusal as
    503 ``connectors_unavailable`` over HTTP, not a definite 404 ``calendar_unavailable``.

    The proxy is played by the client's headers, as in the sign-in tests."""
    import json

    from db.accessors import calendar_source, calendar_write
    from db.models.calendar_source import CalendarSource
    from env.selfhost import env as selfhost_env

    origin = "https://mail.example.test"
    secret = "proxy-secret-test-only-0123456789abcdef"
    subject = "owner-subject-test-only"
    for name, value in (("selfhost_owner", json.dumps({"subject": subject, "origin": origin})),
                       ("selfhost_proxy_secret", secret), ("selfhost_proxy_secret_header", "x-liam-proxy-secret"),
                       ("selfhost_user_header", "x-auth-request-user"), ("selfhost_proxy_addresses", "")):
        monkeypatch.setattr(selfhost_env, name, value)
    ref = "google_calendar#" + hashlib.sha256(b"google_calendar:synthetic-primary").hexdigest()[:16]
    source = CalendarSource(id="synthetic-source", provider="google", connection_ref=ref,
        external_id="synthetic-calendar", name="Example", timezone="UTC", capabilities_json='["read","write"]')
    records: dict = {}

    async def get(_): return source

    async def claim(row):
        records[row.id] = row
        return row, True

    async def finish(identifier, **values):
        row = records[identifier]
        for key, value in values.items(): setattr(row, key, value)
        return row

    monkeypatch.setattr(calendar_source, "get", get)
    monkeypatch.setattr(calendar_write, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(calendar_write, "claim", claim)
    monkeypatch.setattr(calendar_write, "finish", finish)
    with TestClient(build_app(), base_url="http://localhost:3000") as client:
        response = client.post("/api/v1/calendar/events", headers={"x-liam-proxy-secret": secret,
            "x-auth-request-user": subject, "origin": origin}, json={"write_id": str(uuid4()),
            "source_id": "synthetic-source", "title": "Example", "start_local": "2026-12-05T09:00",
            "end_local": "2026-12-05T10:00", "timezone": "UTC"})
    assert response.status_code == 503
    assert response.json()["detail"]["error_code"] == "connectors_unavailable"


@pytest.mark.parametrize("profile,setting,expected", [
    ("studio", None, True), ("selfhosted", None, False), ("selfhosted", True, True), ("studio", False, False),
])
def test_telemetry_follows_the_profile_unless_set(monkeypatch, profile, setting, expected):
    monkeypatch.setattr(deployment_env, "deployment_profile", profile)
    monkeypatch.setattr(telemetry.env, "telemetry_enabled", setting)
    assert telemetry.export_enabled() is expected


def test_only_the_mistral_api_origin_over_https_counts_as_mistral_telemetry_endpoint(monkeypatch):
    monkeypatch.setattr(telemetry.mistral_env, "mistral_base_url", None)
    assert telemetry.is_mistral_endpoint(telemetry.env.telemetry_endpoint) is True
    assert telemetry.is_mistral_endpoint("https://collector.example/v1/logs") is False
    # The key may go out only over https and when scheme, host and port all match the API origin,
    # so another scheme, port or explicit default port never receives it.
    assert telemetry.is_mistral_endpoint("http://api.mistral.ai/telemetry/v1/logs") is False
    assert telemetry.is_mistral_endpoint("https://api.mistral.ai:8443/telemetry/v1/logs") is False
    assert telemetry.is_mistral_endpoint("https://api.mistral.ai:443/telemetry/v1/logs") is True
    monkeypatch.setattr(telemetry.mistral_env, "mistral_base_url", "https://models.example")
    assert telemetry.is_mistral_endpoint("https://models.example/telemetry/v1/logs") is True
    assert telemetry.is_mistral_endpoint("https://models.example:8443/telemetry/v1/logs") is False
    assert telemetry.is_mistral_endpoint("http://models.example/telemetry/v1/logs") is False
    # The public API origin always counts as Mistral's, so the default endpoint keeps the key
    # even with `MISTRAL_BASE_URL` set to another origin.
    assert telemetry.is_mistral_endpoint("https://api.mistral.ai/telemetry/v1/logs") is True
    assert telemetry.is_mistral_endpoint("https://api.mistral.ai:8443/telemetry/v1/logs") is False


def test_a_backslash_ambiguous_telemetry_endpoint_counts_as_nowhere(monkeypatch):
    """``urlsplit`` and the exporter's HTTP client read different hosts from one ambiguous URL
    (#291 follow-up): a backslash is user info to the first and a path separator to the second,
    so a naive host comparison would pass while the request goes to another host. The decision
    follows the request the client itself prepares, checked here without any network."""
    monkeypatch.setattr(telemetry.mistral_env, "mistral_base_url", None)
    url = "https://evil.com\\@api.mistral.ai/telemetry/v1/logs"
    assert urlsplit(url).hostname == "api.mistral.ai"  # the naive comparison would attach the key
    prepared = requests.PreparedRequest()
    prepared.prepare(method="POST", url=url, data=b"")  # what the exporter's client would send
    assert urlsplit(prepared.url).hostname == "evil.com"  # where the request actually goes
    assert telemetry.is_mistral_endpoint(url) is False


@pytest.mark.parametrize("url", [
    "https://user@api.mistral.ai/telemetry/v1/logs",  # user info
    "https://evil.com\t@api.mistral.ai/telemetry/v1/logs",  # a tab some parsers strip
    "https://api.mistral.ai\t/telemetry/v1/logs",
    " https://api.mistral.ai/telemetry/v1/logs",  # leading whitespace
    # A control character. Split so that the source text holds no local part before the "@"
    # (an escape such as \x01 directly before it reads like a personal mail address).
    "https://api.mistral.ai\x01" + "@api.mistral.ai/telemetry/v1/logs",
])
def test_an_ambiguous_telemetry_endpoint_is_refused_whatever_the_client_prepares(monkeypatch, url):
    """Spellings that ``urlsplit`` reads as Mistral's origin are refused (#291 follow-up): the
    exporter's HTTP client may prepare a request to another host, to the right host or to none,
    and whatever it prepares, the key is attached nowhere."""
    monkeypatch.setattr(telemetry.mistral_env, "mistral_base_url", None)
    assert urlsplit(url).hostname == "api.mistral.ai"  # without the refusal each one would count
    prepared = requests.PreparedRequest()
    try:
        prepared.prepare(method="POST", url=url, data=b"")  # the request the client would send
        destination = urlsplit(prepared.url).hostname
    except ValueError:  # the client refuses the URL itself and would send nowhere
        destination = None
    assert telemetry.is_mistral_endpoint(url) is False, f"the client would send to {destination!r}"


@pytest.mark.parametrize("endpoint,key,expected", [
    ("https://api.mistral.ai/telemetry/v1/logs", "test-only-key", "test-only-key"),
    ("https://collector.example/v1/logs", "test-only-key", None),
    ("https://api.mistral.ai/telemetry/v1/logs", None, "inert"),
    ("https://collector.example/v1/logs", None, None),
])
def test_telemetry_sends_the_mistral_key_only_to_mistral(selfhosted, monkeypatch, endpoint, key, expected):
    """A collector of your own never receives the Mistral key and needs no credential; Mistral's
    endpoint keeps requiring the key, so without one export stays inert."""
    from api import main

    calls = []
    monkeypatch.setattr(telemetry.env, "telemetry_enabled", True)
    monkeypatch.setattr(telemetry.env, "telemetry_endpoint", endpoint)
    monkeypatch.setattr(main, "configure_telemetry", lambda **kwargs: calls.append(kwargs) or True)
    monkeypatch.setattr(main.mistral_env, "mistral_api_key", key)
    main.create_app()
    if expected == "inert":
        assert calls == []
    else:
        assert calls[0]["api_key"] is expected


@pytest.mark.parametrize("key,expected", [("test-only-key", "test-only-key"), (None, "inert")])
def test_the_default_telemetry_endpoint_keeps_the_key_with_another_base_url(selfhosted, monkeypatch, key, expected):
    """With ``MISTRAL_BASE_URL`` set to another origin, the default endpoint still counts as
    Mistral's (#291 follow-up): the key goes there as before this pull request, and without a
    key the export stays idle."""
    from api import main

    calls = []
    monkeypatch.setattr(telemetry.env, "telemetry_enabled", True)
    monkeypatch.setattr(telemetry.mistral_env, "mistral_base_url", "https://models.example")
    monkeypatch.setattr(main, "configure_telemetry", lambda **kwargs: calls.append(kwargs) or True)
    monkeypatch.setattr(main.mistral_env, "mistral_api_key", key)
    main.create_app()
    if expected == "inert":
        assert calls == []
    else:
        assert calls[0]["api_key"] is expected


@pytest.mark.parametrize("setting", ["telemetry_endpoint", "mistral_base_url"])
def test_an_unmatched_ipv6_bracket_in_a_setting_does_not_stop_the_app(selfhosted, monkeypatch, setting):
    """``urlsplit`` raises ``ValueError`` for an unmatched IPv6 bracket, so a mistyped optional
    setting must not keep the API from starting (#291 follow-up): such a URL is simply not
    Mistral's, no key is attached, and ``create_app`` starts."""
    bad = "https://[::1"
    assert telemetry.is_mistral_endpoint(bad) is False
    from api import main

    calls = []
    monkeypatch.setattr(telemetry.env, "telemetry_enabled", True)
    monkeypatch.setattr(main, "configure_telemetry", lambda **kwargs: calls.append(kwargs) or True)
    if setting == "telemetry_endpoint":
        monkeypatch.setattr(telemetry.env, "telemetry_endpoint", bad)
    else:
        monkeypatch.setattr(telemetry.mistral_env, "mistral_base_url", bad)
        monkeypatch.setattr(telemetry.env, "telemetry_endpoint", "https://collector.example/v1/logs")
    main.create_app()
    assert calls[0]["api_key"] is None


def test_the_exporter_sends_no_authorization_header_without_a_key(monkeypatch):
    from utils import telemetry as telemetry_utils

    captured = {}

    class Exporter:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    class Processor:
        def __init__(self, exporter, **kwargs):
            pass

    class Provider:
        def __init__(self, resource=None):
            pass

        def add_log_record_processor(self, processor):
            pass

        def shutdown(self):
            pass

    monkeypatch.setattr(telemetry_utils, "OTLPLogExporter", Exporter)
    monkeypatch.setattr(telemetry_utils, "BatchLogRecordProcessor", Processor)
    monkeypatch.setattr(telemetry_utils, "LoggerProvider", Provider)
    monkeypatch.setattr(telemetry_utils, "set_logger_provider", lambda provider: None)
    telemetry_utils.shutdown_telemetry()
    try:
        configured = telemetry_utils.configure_telemetry(
            endpoint="https://collector.example/v1/logs", api_key=None, service_name="app-test")
        assert configured is True
        assert captured["headers"] == {}
        telemetry_utils.shutdown_telemetry()
        configured = telemetry_utils.configure_telemetry(
            endpoint="https://collector.example/v1/logs", api_key="test-only-key", service_name="app-test")
        assert configured is True
        assert captured["headers"] == {"Authorization": "Bearer test-only-key"}
    finally:
        telemetry_utils.shutdown_telemetry()


def test_verifier_denies_even_with_a_studio_owner(selfhosted, monkeypatch):
    from api.mcp import verifier

    monkeypatch.setattr(verifier, "mcp_owner_binding", lambda: object())
    assert isinstance(get_read_access_verifier(), DenyReadAccess)


@pytest.mark.anyio
async def test_switch_on_still_refuses_facade(selfhosted):
    with pytest.raises(HTTPException) as caught:
        await access.ensure_agent_access(path_group="agent-read")
    assert caught.value.status_code == 401


def test_mcp_and_agent_read_answer_401(selfhosted):
    with TestClient(build_app(), base_url="http://localhost:3000") as client:
        for response in (
            client.post(MCP_MOUNT_PATH, headers={"Accept": "application/json"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            client.get("/api/agent-read/v1/mail/accounts"),
        ):
            assert response.status_code == 401
            assert response.headers.get("cache-control") == "no-store"
