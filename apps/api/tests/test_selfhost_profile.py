"""The selfhosted profile reaches no Studio service (#255): connectors, telemetry and MCP.

Every test denies the network: an ``httpx`` client or a socket connection fails the test, so a
pass means no request left the process, even with a Mistral key configured for the chat model.
"""

from __future__ import annotations

import socket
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
async def test_google_calendar_without_own_sign_in_answers_not_connected(selfhosted, no_google_client):
    # Self-hosted, Google Calendar uses the app's own OAuth client (#259); without it nothing is connected.
    with pytest.raises(HTTPException) as caught:
        await google_routes.calendars()
    assert (caught.value.status_code, caught.value.detail) == (409, "google_calendar_not_connected")
    with pytest.raises(google.GoogleError) as error:
        await google.live_call("list_calendars", {})
    assert error.value.code == "reconnect_required"
    options = await account_routes.account_options()
    assert options.google_calendar_oauth is False


@pytest.mark.anyio
async def test_google_calendar_write_certainly_not_applied(selfhosted, no_google_client):
    result = await google_write.call("create_event", {"calendarId": "primary"})
    assert result.kind == "failed" and result.status is None


@pytest.mark.parametrize("profile,setting,expected", [
    ("studio", None, True), ("selfhosted", None, False), ("selfhosted", True, True), ("studio", False, False),
])
def test_telemetry_follows_the_profile_unless_set(monkeypatch, profile, setting, expected):
    monkeypatch.setattr(deployment_env, "deployment_profile", profile)
    monkeypatch.setattr(telemetry.env, "telemetry_enabled", setting)
    assert telemetry.export_enabled() is expected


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
