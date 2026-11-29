"""The Google Tasks endpoints are private even when a caller reaches the app directly."""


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
