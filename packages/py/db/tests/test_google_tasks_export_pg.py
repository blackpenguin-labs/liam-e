"""One Google create per local occurrence, even when a response is lost."""

import asyncio
import json
import os
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet

from api.tasks import google_connection as connection, google_export as export, google_provider as google
from api.tasks.reconcile import ReconcileConflict, reconcile_current
from api.tasks.create import create
from db import get_session_maker
from db.accessors import google_tasks_connection as bindings, task_schedule_revision, task_series
from db.models.task_occurrence import TaskOccurrence
from db.models.task_schedule_revision import TaskScheduleRevision
from db.models.task_series import TaskSeries
from env.google_tasks import env

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(env, "google_tasks_oauth_client_id", "test-only")
    monkeypatch.setattr(env, "google_tasks_oauth_client_secret", "test-only")
    monkeypatch.setattr(env, "google_tasks_token_encryption_key", Fernet.generate_key().decode())
    state = {"dispatches": [], "readbacks": 0, "accepted": [], "lose": False, "incomplete_receipt": False}

    def reply(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        auth = request.headers.get("Authorization")
        if url == google.TOKEN:
            assert parse_qs(request.content.decode())["grant_type"] == ["refresh_token"]
            state["renewals"] = state.get("renewals", 0) + 1
            if state.get("revoked"):
                return httpx.Response(400, json={"error": "invalid_grant"})
            if state.get("invalid_client"):
                return httpx.Response(401, json={"error": "invalid_client"})
            return httpx.Response(200, json={"access_token": "test-only-renewed", "expires_in": 3600})
        if url == google.USERINFO:
            assert auth == "Bearer test-only-renewed"
            return httpx.Response(200, json={"sub": "account-a"})
        if request.url.path == "/tasks/v1/users/@me/lists/target":
            assert request.method == "GET"
            if state.get("expire_on") == "destination":
                state.setdefault("destination_reads", []).append(auth)
                if auth == "Bearer test-only":
                    return httpx.Response(401)
            if on_destination := state.get("on_destination"):
                on_destination()
            return httpx.Response(200, json={"id": "target", "title": state.get("list_title", "Target list")})
        assert request.url.path.startswith("/tasks/v1/lists/target/tasks")
        if request.method == "POST":
            data = json.loads(request.content)
            assert set(data) == {"title", "due"}
            state["dispatches"].append(data)
            state.setdefault("insert_auth", []).append(auth)
            if error := state.get("insert_error"):
                raise error("test-only", request=request)
            if state.get("expire_on") == "insert":
                return httpx.Response(401)
            if state.get("reject"):
                return httpx.Response(429)
            task = {**data, "id": f"task-{len(state['dispatches'])}", "status": "needsAction"}
            state["accepted"].append(task)
            if transport_error := state["lose"]:
                raise transport_error("test-only", request=request)
            if state["incomplete_receipt"]:
                return httpx.Response(200, json={"id": task["id"]})
            return httpx.Response(200, json=task)
        state["readbacks"] += 1
        if request.url.path.endswith("/tasks"):
            if state.get("expire_on") == "scan":
                page = request.url.params.get("pageToken")
                state.setdefault("scan_reads", []).append((page, auth))
                if not page:
                    return httpx.Response(200, json={"items": [], "nextPageToken": "next"})
                if auth == "Bearer test-only":
                    return httpx.Response(401)
            return httpx.Response(200, json={"items": state["accepted"]})
        if state.get("expire_on") == "exact":
            state.setdefault("exact_reads", []).append(auth)
            if auth == "Bearer test-only":
                return httpx.Response(401)
        task = next(task for task in state["accepted"] if request.url.path.endswith("/" + task["id"]))
        if status := state.get("readback_status"):
            return httpx.Response(status)
        if deleted_id := state.get("readback_deleted_id"):
            return httpx.Response(200, json={"id": deleted_id, "deleted": True})
        return httpx.Response(200, json=task)

    monkeypatch.setattr(google, "client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(reply)))
    return state


async def _seed(*, include_tasks=True):
    now = datetime.now(UTC)
    async with get_session_maker()() as session:
        row = await bindings.get(session, lock=True)
        row.subject = "account-a"
        row.binding_id = str(uuid4())
        row.export_list_id = "target"
        row.encrypted_grant = connection._seal(asdict(google.Grant(
            "test-only", "test-only-refresh", (now + timedelta(hours=1)).timestamp(),
        )))
        if include_tasks:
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


@pytest.mark.parametrize("transport_error", [httpx.ReadTimeout, httpx.WriteTimeout])
def test_lost_response_is_never_replayed_even_after_readback(pg_db, provider, transport_error):
    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)
        provider["lose"] = transport_error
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


@pytest.mark.parametrize("explicit_deletion", [False, True], ids=["404", "deleted-marker"])
def test_known_deleted_export_is_settled_and_still_blocks_creates(pg_db, provider, explicit_deletion):
    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)
        provider["incomplete_receipt"] = True
        original = await _send(binding, revision, item)
        assert original.status == "unknown"

        provider["readback_status"] = 503
        with pytest.raises(google.ProviderUnavailable):
            await export.check(binding, revision, original.write_id)
        assert (await _send(binding, revision, item, original.write_id)).status == "unknown"

        if explicit_deletion:
            provider["readback_status"] = None
            provider["readback_deleted_id"] = "different-task"
            assert (await export.check(binding, revision, original.write_id)).status == "unknown"
            provider["readback_deleted_id"] = provider["accepted"][0]["id"]
        else:
            provider["readback_status"] = 404
        settled = await export.check(binding, revision, original.write_id)
        assert settled.status == "done" and settled.gone
        assert await export.check(binding, revision, original.write_id) == settled
        assert await _send(binding, revision, item, retry_of=original.write_id) == settled
        assert len(provider["dispatches"]) == 1
        assert provider["readbacks"] == (3 if explicit_deletion else 2)

    asyncio.run(run())



@pytest.mark.parametrize("transport_error", [httpx.ConnectError, httpx.ConnectTimeout])
def test_export_can_retry_when_insert_connection_never_opened(pg_db, provider, transport_error):
    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)
        provider["insert_error"] = transport_error
        refused = await _send(binding, revision, item)
        assert refused.status == "not_applied"
        assert not provider["accepted"]

        provider["insert_error"] = None
        result = await _send(binding, revision, item, retry_of=refused.write_id)
        assert result.status == "done"
        assert len(provider["accepted"]) == 1
        assert await _send(binding, revision, item, refused.write_id) == refused

    asyncio.run(run())


def test_local_reconcile_reuses_completed_horizon_after_google_preview(pg_db, provider, monkeypatch):
    noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return noon.astimezone(tz)

    async def run():
        binding, revision = await _seed()
        monkeypatch.setattr(export, "datetime", FrozenDateTime)
        assert (await export.preview(binding, revision)).complete
        async with get_session_maker()() as session:
            rows = await task_series.list_page(
                session, scope="app", due_from="0001-01-01", due_to="9999-12-31",
                archived=False, source="all", source_account_id=None, after=None, limit=100,
            )
            timed = next(row for row in rows if row.title == "Timed task")
            schedule = await task_schedule_revision.current(session, timed.id)
            assert schedule and schedule.reconcile_cursor and schedule.reconcile_target
            cursor = schedule.reconcile_cursor
            horizon = schedule.reconcile_target
            assert datetime.fromisoformat(horizon) > noon + timedelta(days=30)
            with pytest.raises(ReconcileConflict):
                await reconcile_current(session, series_id=timed.id, advance=True, cursor="old", now=noon)
            result = await reconcile_current(session, series_id=timed.id, advance=True, cursor=cursor, now=noon)
            assert result == (schedule.id, cursor, True)
            assert schedule.reconcile_target == horizon

    asyncio.run(run())



def test_completed_one_offs_do_not_consume_export_preparation_budget(pg_db, provider):
    async def run():
        binding, revision = await _seed(include_tasks=False)
        then = datetime.now(UTC) - timedelta(days=60)
        start = then.date().isoformat()
        target = (then + timedelta(days=30)).isoformat()
        async with get_session_maker()() as session:
            for index in range(201):
                series = TaskSeries(scope="app", creation_key=f"one-off-{index}",
                                    creation_hash=f"fixture-{index}", title=f"Finished task {index}")
                schedule = TaskScheduleRevision(series_id=series.id, version=1, start_local=start,
                                                timezone="UTC", reconcile_target=target)
                schedule.reconcile_cursor = json.dumps({
                    "revision": schedule.id, "target": target, "position": f"done:rfc5545:{start}",
                })
                occurrence = TaskOccurrence(series_id=series.id, revision_id=schedule.id, occurrence_key=start,
                                            due_local=start, status="completed")
                session.add_all([series, schedule, occurrence])
            await session.commit()

        first = await export.preview(binding, revision)
        assert first.complete and first.items == []

        async with get_session_maker()() as session:
            last = await session.get(TaskOccurrence, occurrence.id)
            assert last is not None
            last.status = "open"
            await create(session, creation_key="new-one-off", title="New one-off", start=then.date(), zone="UTC")
            await session.commit()

        second = await export.preview(binding, revision)
        assert second.complete
        assert {item.title for item in second.items} == {"Finished task 200", "New one-off"}
        assert all(item.overdue for item in second.items)

    asyncio.run(run())



def test_export_claim_and_dispatch_do_not_load_the_imported_snapshot(pg_db, provider, monkeypatch):
    from sqlalchemy import inspect

    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)
        original_get = bindings.get
        unloaded = []

        async def observe(session, **options):
            row = await original_get(session, **options)
            assert options["lock"]
            unloaded.append(inspect(row).unloaded)
            return row

        monkeypatch.setattr(bindings, "get", observe)
        assert (await _send(binding, revision, item)).status == "done"
        assert len(unloaded) == 2
        assert all("snapshot" in attrs and "encrypted_grant" not in attrs for attrs in unloaded)

    asyncio.run(run())



@pytest.mark.parametrize("renewal", ["works", "revoked", "invalid_client"])
def test_lost_export_check_renews_only_the_failed_page(pg_db, provider, renewal):
    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)
        provider["lose"] = httpx.ReadTimeout
        original = await _send(binding, revision, item)
        assert original.status == "unknown"

        provider.update(expire_on="scan", revoked=renewal == "revoked", invalid_client=renewal == "invalid_client")
        if renewal == "works":
            checked = await export.check(binding, revision, original.write_id)
            assert (checked.status, checked.matching_candidates) == ("unknown", 1)
        else:
            expected = google.ReconnectRequired if renewal == "revoked" else google.ProviderUnavailable
            with pytest.raises(expected):
                await export.check(binding, revision, original.write_id)
        assert (await connection.get()).needs_reconnect == (renewal == "revoked")
        assert await _send(binding, revision, item, retry_of=original.write_id) == original
        assert provider["renewals"] == 1 and len(provider["dispatches"]) == 1
        assert provider["scan_reads"][:2] == [(None, "Bearer test-only"), ("next", "Bearer test-only")]
        assert provider["scan_reads"][2:] == ([("next", "Bearer test-only-renewed")] if renewal == "works" else [])

    asyncio.run(run())


@pytest.mark.parametrize("path", ["preview", "dispatch", "exact"])
def test_export_read_paths_renew_access_before_retry(pg_db, provider, path):
    async def run():
        binding, revision = await _seed()
        if path == "preview":
            provider["expire_on"] = "destination"
        preview = await export.preview(binding, revision)
        item = next(item for item in preview.items if not item.timed)
        if path == "dispatch":
            provider["expire_on"] = "destination"
        if path == "exact":
            provider["incomplete_receipt"] = True
        result = await _send(binding, revision, item)
        if path == "exact":
            assert result.status == "unknown"
            provider["expire_on"] = "exact"
            result = await export.check(binding, revision, result.write_id)
        assert result.status == "done"
        assert provider["renewals"] == 1 and len(provider["dispatches"]) == 1
        reads = provider["exact_reads" if path == "exact" else "destination_reads"]
        assert reads[:2] == ["Bearer test-only", "Bearer test-only-renewed"]
        assert not (await connection.get()).needs_reconnect

    asyncio.run(run())


def test_insert_unauthorized_is_never_automatically_replayed(pg_db, provider):
    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)
        provider["expire_on"] = "insert"
        original = await _send(binding, revision, item)
        assert original.status == "not_applied"
        assert len(provider["dispatches"]) == 1 and not provider.get("renewals")
        assert not (await connection.get()).needs_reconnect

        provider["expire_on"] = "destination"
        retried = await _send(binding, revision, item, retry_of=original.write_id)
        assert retried.status == "done" and len(provider["dispatches"]) == 2 and provider["renewals"] == 1

    asyncio.run(run())



def test_insert_refreshes_a_token_that_lost_headroom_during_preflight(pg_db, provider, monkeypatch):
    async def run():
        binding, revision = await _seed()
        item = next(item for item in (await export.preview(binding, revision)).items if not item.timed)
        clock = datetime.now(UTC)
        async with get_session_maker()() as session:
            row = await bindings.get(session, lock=True)
            row.encrypted_grant = connection._seal(asdict(google.Grant(
                "test-only", "test-only-refresh", (clock + timedelta(seconds=61)).timestamp(),
            )))
            await session.commit()

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.astimezone(tz)

        def advance_clock():
            nonlocal clock
            assert not provider.get("renewals")
            clock += timedelta(seconds=2)

        monkeypatch.setattr(connection, "datetime", Clock)
        provider["on_destination"] = advance_clock
        result = await _send(binding, revision, item)
        assert result.status == "done"
        assert provider["renewals"] == 1
        assert provider["insert_auth"] == ["Bearer test-only-renewed"] and len(provider["dispatches"]) == 1

    asyncio.run(run())
