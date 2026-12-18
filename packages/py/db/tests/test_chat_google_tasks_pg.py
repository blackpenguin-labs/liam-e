"""Chat provenance and Google write claims share the same Postgres transaction."""

import asyncio
import json
import os
from datetime import date
from unittest.mock import AsyncMock

import httpx
import pytest

pytestmark = pytest.mark.skipif(not os.getenv("RUN_PG_CONTRACT"), reason="RUN_PG_CONTRACT is not set")


def test_google_tasks_scope_and_concurrent_confirmation(pg_db, monkeypatch):
    from db import get_session_maker
    from db.accessors import chat_context, chat_message, google_tasks_connection
    from db.models.google_tasks_connection import GoogleTasksConnection

    from api.mail import proposals
    from api.mail.agent_tools import TurnContext, execute_tool
    from api.tasks import google_connection, google_provider

    calls = []

    def reply(request):
        calls.append(request.method)
        assert request.url.path.endswith("/selected/tasks/item")
        done = request.method == "PATCH"
        return httpx.Response(200, json={
            "id": "item", "title": "Plan", "status": "completed" if done else "needsAction",
            "etag": '"v2"' if done else '"v1"',
        })

    monkeypatch.setattr(google_provider, "client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(reply)))
    monkeypatch.setattr(google_connection, "require_live", AsyncMock(return_value="test-only"))

    async def run():
        row = GoogleTasksConnection(
            binding_id="binding", subject="first", import_list_ids=["selected"],
            snapshot={"selected": {"id": "selected", "title": "List", "tasks": [
                {"id": "item", "title": "Plan", "due": None, "completed": False, "etag": '"v1"'},
            ]}},
        )
        async with get_session_maker()() as session:
            session.add(row)
            await session.commit()
        args = dict(title="Example", model=None, revision_id=None, account_id=None, app_prompt_version="test-only")
        for enabled in (False, True):
            conversation, context, _ = await chat_context.resolve(
                **args, conversation_id=None, google_tasks_enabled=enabled,
            )
            scope = json.loads(context.google_tasks_scope_json)
            assert scope == (google_tasks_connection.chat_scope(row) if enabled else {})
            await chat_message.add_message(
                conversation_id=conversation.id, role="user", content="Example", context_id=context.id,
            )
            with pytest.raises(chat_context.ScopeChange):
                await chat_context.resolve(**args, conversation_id=conversation.id, google_tasks_enabled=not enabled)
        ctx = TurnContext(conversation.id, None, date.today(), context_id=context.id, google_tasks_scope=scope)
        page = await execute_tool("search_google_tasks", {}, ctx)
        ref = json.loads(page.content)["untrusted_google_tasks"][0]["task_ref"]
        card = (await execute_tool("propose_google_task", {"task_ref": ref, "action": "complete"}, ctx)).proposal_message
        assert calls == []
        results = await asyncio.gather(
            *(proposals.confirm(card.id, selected_ids=[]) for _ in range(2)), return_exceptions=True,
        )
        assert sum(isinstance(result, proposals.ProposalStateError) for result in results) == 1, results
        assert (await chat_message.get_message(card.id)).proposal_status == "done"
        assert calls == ["GET", "PATCH"]
        async with get_session_maker()() as session:
            current = await google_tasks_connection.get(session, lock=True)
            current.import_list_ids = ["replacement"]
            current.revision += 1
            await session.commit()
        assert not await chat_context.is_live(context.id)
        with pytest.raises(chat_context.ScopeChange):
            await chat_context.resolve(**args, conversation_id=conversation.id, google_tasks_enabled=True)

    asyncio.run(run())
