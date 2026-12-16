"""The selfhosted profile reaches no Studio service (#255): connectors, telemetry, MCP and secrets.

Every test denies the network: an ``httpx`` client or a socket connection fails the test, so a
pass means no request left the process, even with a Mistral key configured for the chat model.
"""

from __future__ import annotations

import socket
import subprocess
import sys
from unittest.mock import AsyncMock

import httpx
import pytest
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
def test_workspace_secrets_follow_the_deployment_profile_in_a_fresh_process(profile, expected):
    """``MISTRAL_SECRETS_ENABLED`` is ignored when self-hosted; the studio profile asks as before."""
    result = subprocess.run(
        [sys.executable, "-c", SECRETS_CHILD], capture_output=True, text=True, timeout=30, check=False,
        env={"DEPLOYMENT_PROFILE": profile, "MISTRAL_SECRETS_ENABLED": "true", "MISTRAL_API_KEY": "test-only-key",
             "MISTRAL_BASE_URL": "http://127.0.0.1:9"},
    )
    assert (result.returncode, result.stdout.strip()) == expected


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


@pytest.mark.parametrize("profile,setting,expected", [
    ("studio", None, True), ("selfhosted", None, False), ("selfhosted", True, True), ("studio", False, False),
])
def test_telemetry_follows_the_profile_unless_set(monkeypatch, profile, setting, expected):
    monkeypatch.setattr(deployment_env, "deployment_profile", profile)
    monkeypatch.setattr(telemetry.env, "telemetry_enabled", setting)
    assert telemetry.export_enabled() is expected


def test_only_the_mistral_api_host_counts_as_mistral_telemetry_endpoint(monkeypatch):
    monkeypatch.setattr(telemetry.mistral_env, "mistral_base_url", None)
    assert telemetry.is_mistral_endpoint(telemetry.env.telemetry_endpoint) is True
    assert telemetry.is_mistral_endpoint("https://collector.example/v1/logs") is False
    monkeypatch.setattr(telemetry.mistral_env, "mistral_base_url", "https://models.example")
    assert telemetry.is_mistral_endpoint("https://models.example/telemetry/v1/logs") is True
    assert telemetry.is_mistral_endpoint("https://api.mistral.ai/telemetry/v1/logs") is False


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
async def test_switch_on_still_refuses_agents(selfhosted):
    with pytest.raises(HTTPException) as caught:
        await access.ensure_agent_access(path_group="mcp")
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
