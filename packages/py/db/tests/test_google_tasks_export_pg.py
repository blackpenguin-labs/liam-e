"""One Google create per local occurrence, even when a response is lost."""

import asyncio
import json
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet

from api.tasks import google_connection as connection, google_export as export, google_provider as google
from api.tasks.create import create
from db import get_session_maker
from db.accessors import google_tasks_connection as bindings
from env.google_tasks import env

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(env, "google_tasks_oauth_client_id", "test-only")
    monkeypatch.setattr(env, "google_tasks_oauth_client_secret", "test-only")
    monkeypatch.setattr(env, "google_tasks_token_encryption_key", Fernet.generate_key().decode())
    state = {"dispatches": [], "readbacks": 0, "accepted": [], "lose": False, "incomplete_receipt": False}

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tasks/v1/users/@me/lists/target":
            assert request.method == "GET"
            return httpx.Response(200, json={"id": "target", "title": state.get("list_title", "Target list")})
        assert request.url.path.startswith("/tasks/v1/lists/target/tasks")
        if request.method == "POST":
            data = json.loads(request.content)
            assert set(data) == {"title", "due"}
            state["dispatches"].append(data)
            if state.get("reject"):
                return httpx.Response(429)
            task = {**data, "id": f"task-{len(state['dispatches'])}", "status": "needsAction"}
            state["accepted"].append(task)
            if state["lose"]:
                raise httpx.ReadTimeout("test-only", request=request)
            if state["incomplete_receipt"]:
                return httpx.Response(200, json={"id": task["id"]})
            return httpx.Response(200, json=task)
        state["readbacks"] += 1
        if request.url.path.endswith("/tasks"):
            return httpx.Response(200, json={"items": state["accepted"]})
        task = next(task for task in state["accepted"] if request.url.path.endswith("/" + task["id"]))
        return httpx.Response(200, json=task)

    monkeypatch.setattr(google, "client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(reply)))
    return state


async def _seed():
    now = datetime.now(UTC)
    async with get_session_maker()() as session:
        row = await bindings.get(session, lock=True)
        row.subject = "account-a"
        row.binding_id = str(uuid4())
        row.export_list_id = "target"
        row.encrypted_grant = connection._seal(asdict(google.Grant(
            "test-only", "test-only-refresh", (now + timedelta(hours=1)).timestamp(),
        )))
        await create(session, creation_key="series", title="Date-only series", start=now.date(),
                     zone="UTC", rule="FREQ=DAILY;COUNT=2", description="Not sent")
        await create(session, creation_key="timed", title="Timed task", start=now.replace(tzinfo=None, second=0, microsecond=0),
                     zone="UTC")
        await create(session, creation_key="overdue", title="Overdue", start=(now - timedelta(days=2)).date(),
                     zone="UTC")
        await session.commit()
        return row.binding_id, row.revision


async def _send(binding, revision, item, write_id=None, *, retry_of=None, destination="Target list"):
    return await export.execute(binding, revision, write_id or str(uuid4()), item.occurrence_id,
                                item.occurrence_version, item.series_version, destination=destination, retry_of=retry_of)


def test_export_materializes_series_and_concurrent_confirmation_sends_once(pg_db, provider):
    async def run():
        binding, revision = await _seed()
        preview = await export.preview(binding, revision)
        assert preview.complete and preview.destination == "Target list"
        series = [item for item in preview.items if item.title == "Date-only series"]
        assert len(series) == 2 and series[0].due_local < series[1].due_local
        timed = next(item for item in preview.items if item.timed)
        assert next(item for item in preview.items if item.overdue).title == "Overdue"
        with pytest.raises(export.ExportUnavailable):
            await _send(binding, revision, timed)
        with pytest.raises(export.ExportUnavailable):
            await export.execute(binding, revision, str(uuid4()), series[0].occurrence_id,
                                 series[0].occurrence_version + 1, series[0].series_version, destination=preview.destination)
        assert provider["dispatches"] == []
        results = await asyncio.gather(*(_send(binding, revision, series[0]) for _ in range(3)))
        assert len({row.write_id for row in results}) == 1
        assert len(provider["dispatches"]) == 1
        assert (await export.check(binding, revision, results[0].write_id)).status == "done"
        assert (await _send(binding, revision, series[1])).status == "done"
        assert [item["due"] for item in provider["dispatches"]] == [f"{row.due_local}T00:00:00.000Z" for row in series]

    asyncio.run(run())


def test_lost_response_is_never_replayed_even_after_readback(pg_db, provider):
    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)
        provider["lose"] = True
        outcome = await _send(binding, revision, item)
        assert outcome.status == "unknown"
        assert (await _send(binding, revision, item)).write_id == outcome.write_id
        checked = await export.check(binding, revision, outcome.write_id)
        assert (checked.status, checked.matching_candidates) == ("unknown", 1)
        assert (await _send(binding, revision, item, outcome.write_id)).status == "unknown"
        assert await _send(binding, revision, item, retry_of=outcome.write_id) == outcome
        assert len(provider["dispatches"]) == provider["readbacks"] == 1

        # Reconnecting an explicitly disconnected copy of the same account cannot make it new.
        async with get_session_maker()() as session:
            row = await bindings.get(session, lock=True)
            row.binding_id = str(uuid4())
            row.revision += 1
            await session.commit()
        with pytest.raises(connection.StaleConnection):
            await _send(binding, revision, item)
        assert (await _send(row.binding_id, row.revision, item)).write_id == outcome.write_id
        assert len(provider["dispatches"]) == 1

    asyncio.run(run())


def test_exact_id_can_settle_incomplete_receipt_and_other_binding_cannot_check(pg_db, provider):
    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)
        provider["incomplete_receipt"] = True
        result = await _send(binding, revision, item)
        assert result.status == "unknown"
        with pytest.raises(connection.StaleConnection):
            await export.check(str(uuid4()), revision, result.write_id)
        assert not provider["readbacks"]
        assert (await export.check(binding, revision, result.write_id)).status == "done"
        assert len(provider["dispatches"]) == provider["readbacks"] == 1

    asyncio.run(run())


def test_explicit_retry_after_definite_failure_does_not_admit_stale_attempts(pg_db, provider, monkeypatch):
    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)

        async def refresh_failed(*_args):
            raise google.ProviderUnavailable()

        with monkeypatch.context() as patch:
            patch.setattr(connection, "require_live", refresh_failed)
            original = await _send(binding, revision, item)
        assert original.status == "not_applied"
        assert provider["dispatches"] == []

        provider["reject"] = True
        rejected = await _send(binding, revision, item, retry_of=original.write_id)
        assert rejected.status == "failed"
        assert rejected.write_id != original.write_id
        assert provider["accepted"] == []
        assert await _send(binding, revision, item, original.write_id) == original
        assert await _send(binding, revision, item, retry_of=original.write_id) == rejected
        assert len(provider["dispatches"]) == 1

        provider["reject"] = False
        retried = await _send(binding, revision, item, retry_of=rejected.write_id)
        assert retried.status == "done"
        assert retried.write_id != rejected.write_id
        assert await _send(binding, revision, item, retry_of=rejected.write_id) == retried
        assert await export.check(binding, revision, original.write_id) == original
        assert await export.check(binding, revision, rejected.write_id) == rejected
        latest = next(row for row in (await export.preview(binding, revision)).items
                      if row.occurrence_id == item.occurrence_id)
        assert latest.export == retried
        assert len(provider["dispatches"]) == 2 and len(provider["accepted"]) == 1

    asyncio.run(run())


def test_renamed_destination_requires_another_review_before_create(pg_db, provider):
    async def run():
        binding, revision = await _seed()
        preview = await export.preview(binding, revision)
        assert preview.destination == "Target list"
        item = next(item for item in preview.items if not item.timed)
        provider["list_title"] = "Renamed example list"
        write_id = str(uuid4())
        with pytest.raises(export.DestinationChanged):
            await _send(binding, revision, item, write_id, destination=preview.destination)
        assert not provider["dispatches"]
        previous = await export.check(binding, revision, write_id)
        assert previous.status == "not_applied"
        refreshed = await export.preview(binding, revision)
        assert refreshed.destination == "Renamed example list"
        result = await _send(binding, revision, item, destination=refreshed.destination, retry_of=write_id)
        assert result.status == "done"
        assert len(provider["dispatches"]) == 1

    asyncio.run(run())
