"""Google Tasks connection and cache contracts with an in-process provider fake."""

import asyncio
import os
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet

from api.tasks import google_connection as connection
from api.tasks import google_provider as google
from db import get_session_maker
from db.accessors import google_tasks_connection as store
from env.google_tasks import env

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


@pytest.fixture
def fake_google(monkeypatch):
    monkeypatch.setattr(env, "google_tasks_oauth_client_id", "test-only")
    monkeypatch.setattr(env, "google_tasks_oauth_client_secret", "test-only")
    monkeypatch.setattr(env, "google_tasks_token_encryption_key", Fernet.generate_key().decode())
    state = {"subject": "account-a", "page_failure": False, "revoked": False, "refreshes": 0, "tokens": []}

    def reply(request: httpx.Request) -> httpx.Response:
        if str(request.url) == google.TOKEN:
            form = parse_qs(request.content.decode())
            state["tokens"].append(form["grant_type"][0])
            if form["grant_type"] == ["refresh_token"]:
                state["refreshes"] += 1
                if state["revoked"]:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                return httpx.Response(200, json={
                    "access_token": f"test-only-refresh-{state['refreshes']}", "expires_in": 3600,
                })
            assert form["code_verifier"][0]
            return httpx.Response(200, json={
                "access_token": "test-only", "refresh_token": "test-only-offline",
                "expires_in": 1, "scope": f"openid {google.TASKS_SCOPE}",
            })
        if str(request.url) == google.USERINFO:
            return httpx.Response(200, json={"sub": state["subject"]})
        if request.url.path.endswith("/users/@me/lists"):
            page = request.url.params.get("pageToken")
            auth = request.headers.get("Authorization")
            state.setdefault("list_pages", []).append((page, auth))
            if page:
                if auth == state.get("expired_list_auth"):
                    return httpx.Response(401)
                return httpx.Response(200, json={"items": [{"id": "selected", "title": "Example list"}]})
            return httpx.Response(200, json={"items": [{"id": "other", "title": "Other"}], "nextPageToken": "second"})
        assert request.url.path.endswith("/selected/tasks")
        assert request.url.params["showDeleted"] == request.url.params["showHidden"] == "true"
        page = request.url.params.get("pageToken")
        auth = request.headers.get("Authorization")
        state.setdefault("task_pages", []).append((page, auth))
        if page:
            if auth == state.get("expired_auth") or state.get("reject_all_access"):
                return httpx.Response(401)
            if state["page_failure"]:
                return httpx.Response(503)
            return httpx.Response(200, json={"items": [
                {"id": "skip", "hidden": True}, {"id": "deleted", "deleted": True},
                {"id": "undated", "status": "completed", "title": "Without date"},
            ]})
        return httpx.Response(200, json={
            "items": [{"id": "dated", "title": state.get("dated_title", "With date"), "due": "2026-11-29T00:00:00Z", "status": "needsAction"}],
            "nextPageToken": "next",
        })

    monkeypatch.setattr(google, "client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(reply)))
    return state


async def connect():
    url, cookie = await connection.start("https://app.example", (await connection.get()).revision)
    params = parse_qs(urlsplit(url).query)
    assert params["code_challenge_method"] == ["S256"]
    await connection.finish("https://app.example", code="test-only", state=params["state"][0], pending=cookie)
    return await connection.get()


def test_selected_snapshot_commits_only_after_all_pages(pg_db, fake_google):
    async def run():
        initial = await connect()
        assert initial.binding_id
        selected = await connection.select_lists(initial.binding_id, initial.revision, ["selected"], None)
        refreshed = await connection.refresh_snapshot(initial.binding_id, selected.revision)
        assert [(item.title, str(item.due), item.completed) for item in refreshed.snapshot[0].tasks] == [
            ("With date", "2026-11-29", False), ("Without date", "None", True),
        ]
        assert fake_google["refreshes"] == 1
        fake_google["page_failure"] = True
        with pytest.raises(google.ProviderUnavailable):
            await connection.refresh_snapshot(initial.binding_id, selected.revision)
        assert (await connection.get_snapshot()).snapshot == refreshed.snapshot
        assert "snapshot" not in (await connection.get()).model_dump()
        async with get_session_maker()() as session:
            row = await store.summary(session)
            from sqlalchemy import inspect
            assert {"snapshot", "encrypted_grant"}.issubset(inspect(row).unloaded)

    asyncio.run(run())


def test_revoked_grant_requires_reconnect_and_rejects_other_account(pg_db, fake_google):
    async def run():
        initial = await connect()
        assert initial.binding_id
        fake_google["revoked"] = True
        with pytest.raises(google.ReconnectRequired):
            await connection.available_lists()
        assert (await connection.get()).needs_reconnect
        fake_google["subject"] = "account-b"
        with pytest.raises(connection.WrongAccount):
            await connect()
        assert (await connection.get()).binding_id == initial.binding_id
        fake_google["subject"] = "account-a"
        bound = await connect()
        assert bound.binding_id == initial.binding_id and not bound.needs_reconnect
        async with get_session_maker()() as session:
            row = await store.get(session)
            assert row.encrypted_grant and "test-only" not in row.encrypted_grant

    asyncio.run(run())


def test_oauth_state_and_revision_checked_before_token_exchange(pg_db, fake_google):
    async def run():
        url, cookie = await connection.start("https://app.example", 1)
        state = parse_qs(urlsplit(url).query)["state"][0]
        with pytest.raises(connection.StaleConnection):
            await connection.finish("https://app.example", code="test-only", state="bad", pending=cookie)
        await connection.start("https://app.example", 2)
        with pytest.raises(connection.StaleConnection):
            await connection.finish("https://app.example", code="test-only", state=state, pending=cookie)
        assert not fake_google["tokens"]

    asyncio.run(run())


def test_refresh_rejection_keeps_connection_transaction_open(pg_db, fake_google):
    async def run():
        await connect()
        fake_google["revoked"] = True
        async with get_session_maker()() as session:
            row = await store.get(session, lock=True)
            with pytest.raises(google.ReconnectRequired):
                await connection.require_live(row)
            assert session.in_transaction()
        assert not (await connection.get()).needs_reconnect
        with pytest.raises(google.ReconnectRequired):
            await connection.available_lists()
        assert (await connection.get()).needs_reconnect

    asyncio.run(run())



@pytest.mark.parametrize("outcome", ["renewed", "revoked", "still_unauthorized"])
def test_snapshot_can_retry_an_expired_token_without_publishing_a_partial_read(pg_db, fake_google, outcome):
    async def run():
        initial = await connect()
        assert initial.binding_id
        selected = await connection.select_lists(initial.binding_id, initial.revision, ["selected"], None)
        cached = await connection.refresh_snapshot(initial.binding_id, selected.revision)
        _, token = fake_google["task_pages"][-1]
        assert token
        fake_google["task_pages"].clear()
        fake_google.update(
            expired_auth=token, dated_title="New title", revoked=outcome == "revoked",
            reject_all_access=outcome == "still_unauthorized",
        )

        if outcome == "renewed":
            refreshed = await connection.refresh_snapshot(initial.binding_id, selected.revision)
            assert {task.title for task in refreshed.snapshot[0].tasks} == {"New title", "Without date"}
            assert not (await connection.get()).needs_reconnect
        else:
            expected = google.ReconnectRequired if outcome == "revoked" else google.ProviderUnavailable
            with pytest.raises(expected):
                await connection.refresh_snapshot(initial.binding_id, selected.revision)
            assert (await connection.get_snapshot()) == cached
            assert (await connection.get()).needs_reconnect == (outcome == "revoked")

        assert fake_google["refreshes"] == 2
        pages = fake_google["task_pages"]
        assert pages[:2] == [(None, token), ("next", token)]
        if outcome == "revoked":
            assert len(pages) == 2
        else:
            assert len(pages) == 3 and pages[-1][0] == "next" and pages[-1][1] != token
        if outcome == "still_unauthorized":
            fake_google["reject_all_access"] = False
            await connection.refresh_snapshot(initial.binding_id, selected.revision)
            assert fake_google["refreshes"] == 2

    asyncio.run(run())



@pytest.mark.parametrize("path", ["available", "select", "snapshot"])
def test_google_list_reads_renew_the_failed_page(pg_db, fake_google, path):
    async def run():
        initial = await connect()
        assert initial.binding_id
        selected = await connection.select_lists(initial.binding_id, initial.revision, ["selected"], None)
        _, token = fake_google["list_pages"][-1]
        assert token
        fake_google["list_pages"].clear()
        fake_google["expired_list_auth"] = token

        if path == "available":
            assert {item.id for item in await connection.available_lists()} == {"other", "selected"}
        elif path == "select":
            result = await connection.select_lists(initial.binding_id, selected.revision, ["selected"], "other")
            assert result.export_list_id == "other"
        else:
            snapshot = await connection.refresh_snapshot(initial.binding_id, selected.revision)
            assert {item.id for item in snapshot.snapshot} == {"selected"}
            assert all(auth != token for _, auth in fake_google["task_pages"])

        assert fake_google["refreshes"] == 2
        assert fake_google["list_pages"][:2] == [(None, token), ("second", token)]
        assert len(fake_google["list_pages"]) == 3 and fake_google["list_pages"][-1][1] != token
        assert not (await connection.get()).needs_reconnect

    asyncio.run(run())
