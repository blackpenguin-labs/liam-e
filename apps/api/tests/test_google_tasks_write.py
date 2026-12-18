"""Existing-task writes use the browser gate, a durable claim and a live comparison."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from db.models.google_tasks_connection import GoogleTasksConnection
from env.google_tasks import env

from api.owner_access import OwnerVerdict
from api.routers.api.v1 import google_tasks
from api.tasks import google_connection as connection
from api.tasks import google_provider as google
from api.tasks import google_write as service

PATH = "/api/v1/google-tasks/write"


@pytest.mark.parametrize("suffix", ["", "/check"])
def test_private_operations(client, suffix, monkeypatch):
    from db.accessors import agent_access
    from api.mcp.registry import OPERATIONS

    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    assert client.post(PATH + suffix).status_code == 403
    assert client.post(PATH + suffix, headers={"x-api-key": "test-only"}).status_code == 403
    assert all(not op.operation_id.startswith("google_tasks") for op in OPERATIONS)


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(google_tasks, "studio_owner_verdict", AsyncMock(return_value=OwnerVerdict.OWNER))
    monkeypatch.setattr(env, "google_tasks_token_encryption_key", Fernet.generate_key().decode())
    initial = {"id": "item", "title": "Plan", "notes": "Draft", "status": "needsAction", "etag": '"v1"'}
    row = GoogleTasksConnection(
        subject="first", binding_id="binding", import_list_ids=["selected"],
        encrypted_grant=connection._seal({"access": "test-only", "refresh": "test-only", "expires": 4102444800}),
        snapshot={"selected": {"id": "selected", "title": "List", "tasks": [
            {"id": "item", "title": "Plan", "notes": "Draft", "due": None, "completed": False, "etag": '"v1"'},
        ]}},
    )
    receipts = {}
    session = MagicMock()
    session.__aenter__.return_value = session
    session.commit = AsyncMock()
    session.add.side_effect = lambda record: receipts.update({record.write_id: record})
    session.get = AsyncMock(side_effect=lambda model, key: receipts.get(key))
    monkeypatch.setattr(service, "get_session_maker", lambda: lambda: session)
    monkeypatch.setattr(service.bindings, "get", AsyncMock(return_value=row))
    monkeypatch.setattr(service.writes, "pending", AsyncMock(side_effect=lambda *args: [
        item for item in receipts.values() if item.status in ("running", "unknown")
    ]))
    body = {"binding_id": "binding", "revision": 1, "list_id": "selected", "task_id": "item",
            "expected_etag": '"v1"', "write_id": str(uuid4()), "change": {"action": "complete"}}
    state = SimpleNamespace(row=row, receipts=receipts, body=body, task=initial, methods=[], timeout=False, error=None,
                            session=session, patch=None)

    def reply(request):
        assert session.commit.await_count and receipts
        state.methods.append(request.method)
        if request.url.path.endswith("/users/@me/lists/selected"):
            return httpx.Response(200, json={"id": "selected", "title": "List"})
        assert request.url.path.endswith("/selected/tasks/item")
        if request.method == "GET":
            return httpx.Response(200, json=state.task) if state.task else httpx.Response(404)
        assert request.headers["If-Match"] == state.task["etag"]
        if state.error:
            return httpx.Response(state.error)
        if request.method == "PATCH":
            state.patch = json.loads(request.content)
            state.task.update(state.patch, etag='"v2"')
        else:
            assert request.method == "DELETE"
            state.task = None
        if state.timeout:
            raise httpx.ReadTimeout("test-only")
        return httpx.Response(200, json=state.task) if state.task else httpx.Response(204)

    monkeypatch.setattr(google, "client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(reply)))
    return state


def check(client, state):
    return client.post(PATH + "/check", json={key: state.body[key] for key in ("binding_id", "revision", "write_id")})


@pytest.mark.parametrize("change,patch", [
    ({"action": "edit", "title": "Plan B", "notes": "", "due": "2027-01-03"},
     {"title": "Plan B", "notes": "", "due": "2027-01-03T00:00:00.000Z"}),
    ({"action": "complete"}, {"status": "completed"}),
    ({"action": "reopen"}, {"status": "needsAction", "completed": None}),
])
def test_patch_and_idempotency(client, provider, change, patch):
    if change["action"] == "reopen":
        provider.task["status"] = "completed"
        provider.row.snapshot["selected"]["tasks"][0]["completed"] = True
    provider.body["change"] = change
    result = client.post(PATH, json=provider.body)
    assert result.json()["status"] == "done"
    assert provider.patch == patch
    saved = provider.row.snapshot["selected"]["tasks"][0]
    assert saved["etag"] == '"v2"' and saved["completed"] == (change["action"] == "complete")
    if change["action"] == "edit":
        assert (saved["title"], saved["notes"], saved["due"]) == ("Plan B", "", "2027-01-03")
    assert client.post(PATH, json=provider.body).json() == result.json()
    assert check(client, provider).json() == result.json()
    assert client.post(PATH, json={**provider.body, "expected_etag": '"v2"'}).status_code == 409
    assert provider.methods == ["GET", "PATCH"]


@pytest.mark.parametrize("change", [
    {"action": "delete"}, {"action": "delete", "confirm_delete": False},
    {"action": "delete", "confirm_delete": 1},
    {"action": "edit", "title": "Plan", "notes": "", "due": "2027-01-03T00:00:00Z"},
])
def test_invalid_change_never_claimed(client, provider, change):
    assert client.post(PATH, json={**provider.body, "change": change}).status_code == 422
    assert not provider.receipts and not provider.methods


def test_conflict_returns_live_values_without_dispatch(client, provider):
    provider.task.update(notes="Revised", etag='"v3"')
    result = client.post(PATH, json=provider.body).json()
    assert result["status"] == "conflict" and result["current"]["notes"] == "Revised"
    assert client.post(PATH, json=provider.body).json() == result
    assert provider.methods == ["GET"]
    assert provider.row.snapshot["selected"]["tasks"][0]["notes"] == "Draft"


@pytest.mark.parametrize("delete", [False, True])
def test_timeout_and_readback(client, provider, delete):
    provider.timeout = True
    if delete:
        provider.body["change"] = {"action": "delete", "confirm_delete": True}
    result = client.post(PATH, json=provider.body).json()
    assert result["status"] == "unknown"
    assert provider.row.snapshot["selected"]["tasks"][0]["etag"] == '"v1"'
    assert client.post(PATH, json=provider.body).json() == result
    assert client.post(PATH, json={**provider.body, "write_id": str(uuid4())}).status_code == 409
    if not delete:
        provider.task["notes"] = "Different"
        assert check(client, provider).json()["status"] == "unknown"
        provider.task["notes"] = "Draft"
    assert check(client, provider).json()["status"] == "done"
    saved = provider.row.snapshot["selected"]["tasks"]
    assert saved == [] if delete else saved[0]["completed"]
    assert provider.methods == ["GET", "DELETE" if delete else "PATCH", "GET", "GET"]


def test_delete_commits_only_on_success(client, provider):
    provider.body["change"] = {"action": "delete", "confirm_delete": True}
    assert client.post(PATH, json=provider.body).json()["status"] == "done"
    assert client.post(PATH, json=provider.body).json()["status"] == "done"
    assert provider.row.snapshot["selected"]["tasks"] == []
    assert provider.methods == ["GET", "DELETE"]


def test_unexpected_delete_receipt_cannot_remove_the_cached_task(client, provider):
    provider.body["change"] = {"action": "delete", "confirm_delete": True}
    provider.error = 202
    assert client.post(PATH, json=provider.body).json()["status"] == "unknown"
    assert check(client, provider).json()["status"] == "unknown"
    assert provider.methods == ["GET", "DELETE", "GET"]
    assert provider.row.snapshot["selected"]["tasks"]


def test_clear_due_without_changing_text(client, provider):
    provider.task["due"] = "2027-01-03T00:00:00Z"
    provider.row.snapshot["selected"]["tasks"][0]["due"] = "2027-01-03"
    provider.body["change"] = {"action": "edit", "title": "Plan", "notes": "Draft", "due": None}
    assert client.post(PATH, json=provider.body).json()["status"] == "done"
    assert provider.patch == {"due": None}
    assert provider.row.snapshot["selected"]["tasks"][0]["due"] is None


def test_another_connection_cannot_resolve_an_unknown_write(client, provider):
    provider.timeout = True
    assert client.post(PATH, json=provider.body).json()["status"] == "unknown"
    provider.row.subject = "second"
    provider.row.binding_id = "other"
    provider.body["binding_id"] = "other"
    assert check(client, provider).status_code == 409
    assert client.post(PATH, json=provider.body).status_code == 409
    assert provider.methods == ["GET", "PATCH"]


def test_wrong_account_after_claim_and_unselected_list(client, provider):
    assert client.post(PATH, json={**provider.body, "list_id": "other"}).status_code == 409
    provider.session.commit.side_effect = lambda: setattr(provider.row, "subject", "other")
    assert client.post(PATH, json=provider.body).json()["status"] == "failed"
    assert check(client, provider).status_code == 409
    assert not provider.methods


def test_refresh_grant_subject_must_match(client, provider, monkeypatch):
    provider.row.encrypted_grant = connection._seal({"access": "test-only", "refresh": "test-only", "expires": 0})
    monkeypatch.setattr(google, "token", AsyncMock(return_value=google.Grant("test-only", "test-only", 4102444800)))
    monkeypatch.setattr(google, "subject", AsyncMock(return_value="other"))
    assert client.post(PATH, json=provider.body).json()["status"] == "failed"
    assert provider.row.needs_reconnect and not provider.methods


@pytest.mark.parametrize("error,outcome", [(403, "failed"), (412, "conflict"), (503, "unknown")])
def test_no_retry_after_refusal_or_provider_error(client, provider, error, outcome):
    provider.error = error
    assert client.post(PATH, json=provider.body).json()["status"] == outcome
    assert provider.methods.count("PATCH") == 1
    assert not provider.row.snapshot["selected"]["tasks"][0]["completed"]
