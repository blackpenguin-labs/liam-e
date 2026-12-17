"""Simultaneous browser requests and lost responses against real Postgres locks."""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from db import get_session_maker
from db.accessors import google_tasks_connection as bindings
from env.google_tasks import env

from api.tasks import google_connection as connection
from api.tasks import google_provider as google
from api.tasks import google_write as service

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


@pytest.mark.parametrize("crash", [False, True])
def test_concurrent_claim_and_recovery(pg_db, monkeypatch, crash):
    monkeypatch.setattr(env, "google_tasks_token_encryption_key", Fernet.generate_key().decode())
    task = {"id": "item", "title": "Plan", "status": "needsAction", "etag": '"v1"', "notes": "Draft"}
    methods = []

    def reply(request):
        methods.append(request.method)
        if request.url.path.endswith("/users/@me/lists"):
            return httpx.Response(200, json={"items": [{"id": "selected", "title": "List"}]})
        if request.url.path.endswith("/selected/tasks"):
            return httpx.Response(200, json={"items": [task]})
        assert request.url.path.endswith("/selected/tasks/item")
        if request.method == "PATCH":
            task.update(status="completed", etag='"v2"')
            if crash:
                raise RuntimeError("Simulated interruption after dispatch")
            raise httpx.ReadTimeout("test-only")
        return httpx.Response(200, json=task)

    monkeypatch.setattr(google, "client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(reply)))

    async def run():
        async with get_session_maker()() as session:
            row = await bindings.get(session, lock=True)
            row.subject, row.binding_id = "first", "binding"
            row.import_list_ids = ["selected"]
            row.encrypted_grant = connection._seal({"access": "test-only", "refresh": "test-only", "expires": 4102444800})
            await session.commit()
        snapshot = await connection.refresh_snapshot("binding", 1)
        assert snapshot.snapshot[0].tasks[0].notes == "Draft"
        request = service.TaskWriteRequest.model_validate({
            "binding_id": "binding", "revision": 1, "list_id": "selected", "task_id": "item",
            "expected_etag": '"v1"', "write_id": str(uuid4()), "change": {"action": "complete"},
        })
        if crash:
            with pytest.raises(RuntimeError, match="Simulated interruption"):
                await service.execute(request)
            assert (await service.execute(request)).status == "running"
        else:
            results = await asyncio.gather(service.execute(request), service.execute(request))
            assert {item.status for item in results} <= {"running", "unknown"}
            assert (await service.execute(request)).status == "unknown"
        with pytest.raises(connection.StaleConnection):
            await service.execute(request.model_copy(update={"write_id": uuid4()}))
        before = await connection.get_snapshot()
        assert before.snapshot == snapshot.snapshot and len(before.pending) == 1
        write_id = before.pending[0].write_id
        assert (await service.check("binding", 1, write_id)).status == "done"
        after = await connection.get_snapshot()
        assert not after.pending and after.snapshot[0].tasks[0].completed
        assert (await service.execute(request)).status == "done"
        assert methods == ["GET", "GET", "GET", "PATCH", "GET"]

    asyncio.run(run())
