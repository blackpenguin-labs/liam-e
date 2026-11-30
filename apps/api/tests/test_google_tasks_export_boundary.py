"""The export preview and mutation stay out of outside access."""


def test_google_tasks_export_preview_requires_owner(client):
    response = client.post("/api/v1/google-tasks/export/preview")
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "google_tasks_owner_required"
