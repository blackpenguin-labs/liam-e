"""The Google Tasks endpoints are private even when a caller reaches the app directly."""

import pytest


def test_google_tasks_requires_the_owner(client):
    response = client.get("/api/v1/google-tasks")
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "google_tasks_owner_required"


def test_google_oauth_callback_query_is_redacted():
    import logging

    from api.mcp.access_log import RedactAgentReadQuery

    path = "/api/v1/google-tasks/callback"
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 1, "%s", (path + "?code=test-only&state=test-only",), None)
    assert RedactAgentReadQuery().filter(record)
    assert record.getMessage() == path


@pytest.mark.parametrize("shared_gate", [False, True], ids=["owner-gate", "shared-gate"])
def test_unverified_google_oauth_callback_redirects_without_exchanging_code(client, monkeypatch, shared_gate):
    from api.caller_identity import CallerIdentity, CallerKind
    from api.mcp import exposure
    from api.owner_access import OwnerVerdict
    from api.routers.api.v1 import google_tasks
    from api.tasks import google_connection

    async def owner_unavailable(_request):
        return OwnerVerdict.UNVERIFIED

    async def caller_unavailable(_request, **_kwargs):
        return CallerIdentity(CallerKind.UNAVAILABLE)

    async def unexpected_finish(*_args, **_kwargs):
        raise AssertionError("An unverified owner cannot exchange an OAuth code")

    if shared_gate:
        monkeypatch.setattr(exposure, "caller_identity", caller_unavailable)
    else:
        monkeypatch.setattr(google_tasks, "studio_owner_verdict", owner_unavailable)
    monkeypatch.setattr(google_connection, "finish", unexpected_finish)

    response = client.get(
        "/api/v1/google-tasks/callback",
        params={"code": "test-only-code", "state": "test-only-state"},
        headers={"Cookie": f"{google_connection.COOKIE}=test-only-pending"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["Location"] == "/settings/tasks?google=failed"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert google_connection.COOKIE in response.headers["Set-Cookie"]
    assert "Max-Age=0" in response.headers["Set-Cookie"]
    assert "test-only-" not in response.headers["Location"]
    assert "test-only-" not in response.text

    status = client.get("/api/v1/google-tasks")
    assert status.status_code == 503
    detail = status.json()["detail"]
    assert (detail if shared_gate else detail["code"]) == "caller_identity_unavailable"
