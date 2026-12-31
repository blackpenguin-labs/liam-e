"""The routine routes: what the owner may store, the limits, the versions, and who may call them.

The two chat reads an agent caller may use are covered here too: they hide routine conversations.
"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import build_app
from db.accessors import agent_access, calendar_source, chat_context, chat_conversation, chat_message, chat_settings, routine, routine_run, skill_definition
from db.models.chat_context import ChatContext
from db.models.chat_conversation import ChatConversation
from db.models.chat_message import ChatMessage
from fastapi.testclient import TestClient
from support.routine_store import RoutineStore

from api.mcp.registry import OPERATIONS
from api.routines import service
from api.skills.types import SKILL_CREATOR_SLUG

BASE = "/api/v1/routines"
# The stored query itself; the fixtures below replace it with the in-memory store's.
LATEST_BY_ROUTINE = routine_run.latest_by_routine
BODY = {"name": "Morgenlage", "prompt": "Was steht heute an?", "start_local": "2027-03-01T07:00",
        "timezone": "Europe/Berlin", "rrule": "FREQ=DAILY"}


@pytest.fixture
def routines(monkeypatch):
    store = RoutineStore(monkeypatch)
    monkeypatch.setattr(chat_settings, "granted_ids", AsyncMock(return_value=["granted", "other"]))
    monkeypatch.setattr(calendar_source, "readable_ids", AsyncMock(side_effect=lambda session, ids=None: [i for i in ids if i != "paused"]))
    skills = {
        "briefing": NS(id="skill-briefing", status="active", origin="builtin", slug="daily_briefing"),
        "off": NS(id="skill-off", status="disabled", origin="custom", slug="off"),
        "creator": NS(id="skill-creator", status="active", origin="builtin", slug=SKILL_CREATOR_SLUG),
    }
    monkeypatch.setattr(skill_definition, "get_skill", AsyncMock(side_effect=skills.get))
    monkeypatch.setattr(service, "ensure_builtin_skills", AsyncMock())
    return store


@pytest.fixture
def client(routines):
    return TestClient(build_app())


def code(response):
    return response.json()["detail"]["code"]


def run(work):
    """Finish one call of the in-memory store, the way the worker would between two requests."""
    return asyncio.run(work)


def test_create_stores_an_active_routine_planned_for_its_next_local_time(client, routines):
    response = client.post(BASE, json={**BODY, "name": "  Morgen   lage ", "skill_id": "briefing", "account_ids": ["other", "granted", "other"],
                                       "calendar_source_ids": ["cal"], "task_source": "account", "task_source_account_id": "granted"})
    assert response.status_code == 201
    out = response.json()
    row, = routines.routines.values()
    assert (out["id"], out["version"], out["is_active"], out["last_run"]) == (row.id, 1, True, None)
    assert (row.name, row.skill_id, row.account_ids, row.calendar_source_ids) == ("Morgen lage", "skill-briefing", ["granted", "other"], ["cal"])
    # Creating runs nothing: the first run is the next 07:00 in Berlin.
    planned = datetime.fromisoformat(out["next_run_at"])
    assert planned > datetime.now(UTC) and planned.astimezone(UTC).minute == 0 and not routines.runs
    listed, = client.get(BASE).json()
    assert listed["id"] == row.id and listed["account_ids"] == ["granted", "other"]


@pytest.mark.parametrize("change,status,expected", [
    ({"account_ids": ["granted", "stranger"]}, 403, "chat_account_not_granted"),
    ({"task_source": "account", "task_source_account_id": "stranger"}, 403, "chat_account_not_granted"),
    ({"account_ids": ["other"], "task_source": "account", "task_source_account_id": "granted"}, 422, "routine_invalid"),
    ({"task_source": "account"}, 422, "routine_invalid"),
    ({"task_source": "all", "task_source_account_id": "granted"}, 422, "routine_invalid"),
    ({"task_source": "account_and_unlinked", "task_source_account_id": "granted"}, 422, "routine_invalid"),
    ({"calendar_source_ids": ["cal", "paused"]}, 422, "routine_calendar_unavailable"),
    ({"skill_id": "missing"}, 404, "skill_not_found"),
    ({"skill_id": "off"}, 409, "skill_disabled"),
    ({"skill_id": "creator"}, 422, "routine_skill_unsupported"),
    ({"rrule": "FREQ=MINUTELY;INTERVAL=30"}, 422, "schedule_too_frequent"),
    ({"rrule": "FREQ=DAILY;COUNT=2"}, 422, "schedule_invalid"),
    ({"timezone": "Europe/Nowhere"}, 422, "schedule_invalid"),
    ({"start_local": "2027-03-28T02:30"}, 422, "schedule_invalid"),
    ({"name": "   "}, 422, "routine_invalid"),
    ({"prompt": ""}, 422, "routine_invalid"),
    ({"google_tasks_enabled": True}, 422, "routine_invalid"),
    ({"is_active": False}, 422, "routine_invalid"),
])
def test_create_refuses_what_a_run_could_not_use(client, routines, change, status, expected):
    response = client.post(BASE, json={**BODY, **change})
    assert (response.status_code, code(response)) == (status, expected)
    assert not routines.routines
    # A refusal never repeats the stored text.
    assert "Was steht heute an?" not in response.text


def test_the_number_of_active_routines_is_limited_and_paused_ones_do_not_count(client, routines):
    for index in range(routine.MAX_ACTIVE):
        routines.add(name=f"Routine {index}")
    refused = client.post(BASE, json=BODY)
    assert (refused.status_code, code(refused)) == (409, "routine_limit")
    first = next(iter(routines.routines.values()))
    assert client.post(f"{BASE}/{first.id}/pause").status_code == 200
    assert client.post(BASE, json=BODY).status_code == 201
    # Resuming the paused one would exceed the limit again.
    resumed = client.post(f"{BASE}/{first.id}/resume", json={"expected_version": first.version})
    assert (resumed.status_code, code(resumed)) == (409, "routine_limit")


def test_update_changes_only_what_was_sent_and_needs_the_current_version(client, routines):
    row = routines.add(account_ids=["granted"], next_run_at=datetime(2027, 3, 1, 6, tzinfo=UTC))
    stale = client.patch(f"{BASE}/{row.id}", json={"expected_version": 7, "name": "Neu"})
    assert (stale.status_code, code(stale)) == (409, "routine_version_conflict")

    renamed = client.patch(f"{BASE}/{row.id}", json={"expected_version": 1, "name": "Abendlage"}).json()
    assert (renamed["name"], renamed["version"], renamed["account_ids"]) == ("Abendlage", 2, ["granted"])
    # A change that leaves the schedule alone keeps the planned time, so a due run is not dropped.
    assert datetime.fromisoformat(renamed["next_run_at"]) == datetime(2027, 3, 1, 6, tzinfo=UTC)

    moved = client.patch(f"{BASE}/{row.id}", json={"expected_version": 2, "start_local": "2027-03-01T18:30", "account_ids": None}).json()
    assert (moved["start_local"], moved["account_ids"], moved["version"]) == ("2027-03-01T18:30", None, 3)
    assert datetime.fromisoformat(moved["next_run_at"]) > datetime.now(UTC)
    assert datetime.fromisoformat(moved["next_run_at"]).astimezone(UTC).minute == 30


def test_update_checks_only_the_scopes_it_changes(client, routines):
    """An account that lost its grant and a calendar that is paused stay stored (the runs leave them
    out), also when the selection around them changes. Anything the routine does not store is checked."""
    row = routines.add(account_ids=["granted", "revoked-since"], calendar_source_ids=["cal", "paused"])
    assert client.patch(f"{BASE}/{row.id}", json={"expected_version": 1, "prompt": "Neu"}).status_code == 200
    # Taking one account and one calendar off keeps the two that are unavailable at the moment.
    kept = client.patch(f"{BASE}/{row.id}", json={"expected_version": 2, "account_ids": ["revoked-since", "other"], "calendar_source_ids": ["paused"]})
    assert kept.status_code == 200
    assert (row.account_ids, row.calendar_source_ids, row.version) == (["other", "revoked-since"], ["paused"], 3)
    for change, status, expected in (
        ({"account_ids": ["other", "revoked-since", "stranger"]}, 403, "chat_account_not_granted"),
        ({"calendar_source_ids": None, "account_ids": ["stranger"]}, 403, "chat_account_not_granted"),
        ({"rrule": "FREQ=SECONDLY"}, 422, "schedule_too_frequent"),
    ):
        refused = client.patch(f"{BASE}/{row.id}", json={"expected_version": 3, **change})
        assert (refused.status_code, code(refused)) == (status, expected)
    # Once taken off, they are no longer stored: naming them anew is refused like any other.
    assert client.patch(f"{BASE}/{row.id}", json={"expected_version": 3, "account_ids": ["granted"], "calendar_source_ids": ["cal"]}).status_code == 200
    again = client.patch(f"{BASE}/{row.id}", json={"expected_version": 4, "account_ids": ["granted", "revoked-since"]})
    assert (again.status_code, code(again)) == (403, "chat_account_not_granted")
    paused = client.patch(f"{BASE}/{row.id}", json={"expected_version": 4, "calendar_source_ids": ["cal", "paused"]})
    assert (paused.status_code, code(paused)) == (422, "routine_calendar_unavailable")
    assert (row.account_ids, row.calendar_source_ids, row.version) == (["granted"], ["cal"], 4)


def test_pause_needs_no_version_and_makes_an_earlier_read_stale(client, routines):
    row = routines.add(next_run_at=datetime(2027, 3, 1, 6, tzinfo=UTC))
    paused = client.post(f"{BASE}/{row.id}/pause").json()
    assert (paused["is_active"], paused["next_run_at"], paused["version"]) == (False, None, 2)
    stale = client.post(f"{BASE}/{row.id}/resume", json={"expected_version": 1})
    assert (stale.status_code, code(stale)) == (409, "routine_version_conflict")
    resumed = client.post(f"{BASE}/{row.id}/resume", json={"expected_version": 2}).json()
    assert resumed["is_active"] is True and datetime.fromisoformat(resumed["next_run_at"]) > datetime.now(UTC)


def test_run_now_queues_one_run_and_refuses_a_second_while_it_is_open(client, routines):
    row = routines.add()
    queued = client.post(f"{BASE}/{row.id}/run")
    assert queued.status_code == 202
    assert (queued.json()["origin"], queued.json()["status"], queued.json()["conversation_id"]) == ("manual", "queued", None)
    again = client.post(f"{BASE}/{row.id}/run")
    assert (again.status_code, code(again)) == (409, "routine_run_active")
    runs = client.get(f"{BASE}/{row.id}/runs").json()
    assert [run["id"] for run in runs] == [queued.json()["id"]]
    assert client.get(BASE).json()[0]["last_run"]["id"] == queued.json()["id"]


def test_the_list_keeps_showing_an_open_run_behind_a_planned_time_it_made_skip_and_then_its_result(client, routines):
    """A planned time that arrives during "run now" is stored as a newer skipped row. The list must
    keep the run the owner started: while it is open, and once it has ended with its conversation."""
    row = routines.add(next_run_at=datetime(2027, 3, 1, 6, tzinfo=UTC))
    manual = client.post(f"{BASE}/{row.id}/run").json()

    def last_run():
        shown = client.get(BASE).json()[0]["last_run"]
        return shown["id"], shown["status"], shown["conversation_id"]

    claimed = run(routines.claim_next(datetime.now(UTC)))
    skipped = run(routines.plan_run(row.id, expected_next_run_at=row.next_run_at, expected_version=row.version,
                                    planned_at=row.next_run_at, next_run_at=datetime(2027, 3, 2, 6, tzinfo=UTC)))
    assert skipped.status == "skipped" and skipped.created_at > routines.runs[manual["id"]].created_at
    assert last_run() == (manual["id"], "running", None)
    run(routines.set_conversation(claimed.id, claimed.attempts, "conversation"))
    run(routines.finish(claimed.id, claimed.attempts, status="done"))
    assert last_run() == (manual["id"], "done", "conversation")
    # The next run that is queued is the open one, and it is what the list shows from then on.
    following = client.post(f"{BASE}/{row.id}/run").json()
    assert last_run() == (following["id"], "queued", None)
    # The model reads the same through list_routines' source of the last run.
    assert run(routines.latest_by_routine([row.id, "unknown"])) == {row.id: routines.runs[following["id"]]}


def test_the_stored_query_reads_the_open_run_first_and_then_the_run_that_ended_last(monkeypatch):
    """The in-memory store stands in for this query in the test above; this pins the order of the
    real one. Its live contract is in ``packages/py/db/tests/test_routine_pg.py``."""
    from sqlalchemy.dialects import postgresql

    statements = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *error):
            return None

        async def scalars(self, statement):
            statements.append(statement)
            return NS(all=lambda: [])

    monkeypatch.setattr(routine_run, "get_session_maker", lambda: Session)
    assert asyncio.run(LATEST_BY_ROUTINE(["b", "a"])) == {}
    sql = str(statements[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "SELECT DISTINCT ON (routine_run.routine_id)" in sql
    assert " ".join(sql.split("ORDER BY ")[1].split()) == (
        "routine_run.routine_id, routine_run.status IN ('queued', 'running') DESC, "
        "coalesce(routine_run.finished_at, routine_run.created_at) DESC, routine_run.created_at DESC, routine_run.id DESC")


def test_a_routine_without_a_mail_account_is_stored_changed_paused_resumed_and_deleted_with_an_empty_grant(client, routines, monkeypatch):
    """Tasks and calendars need no mail account: an empty account list is a selection, not a mistake."""
    monkeypatch.setattr(chat_settings, "granted_ids", AsyncMock(return_value=[]))
    created = client.post(BASE, json={**BODY, "account_ids": [], "task_source": "all", "calendar_source_ids": ["cal"]})
    assert created.status_code == 201 and created.json()["account_ids"] == []
    row, = routines.routines.values()
    base = f"{BASE}/{row.id}"
    renamed = client.patch(base, json={"expected_version": 1, "name": "Aufgabenlage", "task_source": "unlinked"})
    assert renamed.status_code == 200 and (row.name, row.account_ids, row.task_source) == ("Aufgabenlage", [], "unlinked")
    # Sending the empty selection again is no change that needs a grant.
    assert client.patch(base, json={"expected_version": 2, "account_ids": [], "calendar_source_ids": []}).status_code == 200
    assert (row.account_ids, row.calendar_source_ids) == ([], [])
    assert client.post(f"{base}/pause").status_code == 200 and not row.is_active
    assert client.post(f"{base}/resume", json={"expected_version": row.version}).status_code == 200 and row.is_active
    assert client.post(f"{base}/run").status_code == 202
    # An account is refused as before while the grant holds none.
    refused = client.patch(base, json={"expected_version": row.version, "account_ids": ["granted"]})
    assert (refused.status_code, code(refused)) == (403, "chat_account_not_granted")
    assert client.request("DELETE", base, json={"expected_version": row.version}).status_code == 204
    assert not routines.routines


def test_delete_needs_the_current_version_and_removes_the_runs(client, routines):
    row = routines.add()
    client.post(f"{BASE}/{row.id}/run")
    stale = client.request("DELETE", f"{BASE}/{row.id}", json={"expected_version": 9})
    assert (stale.status_code, code(stale)) == (409, "routine_version_conflict")
    assert client.request("DELETE", f"{BASE}/{row.id}", json={"expected_version": 1}).status_code == 204
    assert not routines.routines and not routines.runs


@pytest.mark.parametrize("method,path,body", [
    ("PATCH", "", {"expected_version": 1, "name": "Neu"}), ("DELETE", "", {"expected_version": 1}),
    ("POST", "/pause", None), ("POST", "/resume", {"expected_version": 1}), ("POST", "/run", None), ("GET", "/runs", None),
])
def test_an_unknown_routine_is_not_found(client, method, path, body):
    response = client.request(method, f"{BASE}/missing{path}", json=body)
    assert (response.status_code, code(response)) == (404, "routine_not_found")


@pytest.mark.parametrize("switch_on,expected", [(False, "agent_access_disabled"), (True, "agent_operation_refused")])
def test_an_agent_caller_can_neither_read_create_change_nor_start_a_routine(client, routines, monkeypatch, switch_on, expected):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=switch_on))
    row = routines.add()
    key = {"x-api-key": "workspace-key-test-only"}
    calls = [
        ("GET", BASE, None), ("POST", BASE, BODY), ("PATCH", f"{BASE}/{row.id}", {"expected_version": 1, "name": "Neu"}),
        ("DELETE", f"{BASE}/{row.id}", {"expected_version": 1}), ("POST", f"{BASE}/{row.id}/pause", None),
        ("POST", f"{BASE}/{row.id}/resume", {"expected_version": 1}), ("POST", f"{BASE}/{row.id}/run", None),
        ("GET", f"{BASE}/{row.id}/runs", None),
    ]
    for method, path, body in calls:
        response = client.request(method, path, json=body, headers=key)
        assert response.status_code == 403 and expected in response.text, (method, path)
    assert list(routines.routines) == [row.id] and row.version == 1 and row.is_active and not routines.runs


@pytest.fixture
def chats(monkeypatch):
    """One conversation a routine run started and one the owner typed, each with one answer."""
    routine_chat = ChatConversation(title="Morgenlage", routine_id="routine-1", account_scope_json='{"account_ids": ["granted"]}')
    typed_chat = ChatConversation(title="Eigene Frage")
    rows = {chat.id: [ChatMessage(conversation_id=chat.id, role="user", content=text),
                      ChatMessage(conversation_id=chat.id, role="assistant", content="Antwort")]
            for chat, text in ((routine_chat, "Was steht heute an?"), (typed_chat, "Hallo"))}
    stored = {chat.id: chat for chat in (routine_chat, typed_chat)}
    monkeypatch.setattr(chat_conversation, "list_conversations", AsyncMock(return_value=list(stored.values())))
    monkeypatch.setattr(chat_conversation, "get_conversation", AsyncMock(side_effect=stored.get))
    listed = AsyncMock(side_effect=rows.get)
    monkeypatch.setattr(chat_message, "list_messages", listed)
    monkeypatch.setattr(chat_context, "get_contexts", AsyncMock(return_value={}))
    monkeypatch.setattr(chat_context, "replaced_feed_contexts", AsyncMock(return_value=set()))
    running = AsyncMock(return_value={routine_chat.id: rows[routine_chat.id][0].id})
    monkeypatch.setattr(routine_run, "running_requests", running)
    return NS(routine=routine_chat, typed=typed_chat, list_messages=listed, running=running,
              request=rows[routine_chat.id][0])


AGENT = {"x-api-key": "workspace-key-test-only"}


def test_the_conversation_list_hides_routine_conversations_from_an_agent_caller(client, chats, monkeypatch):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    path = "/api/v1/chat/conversations"
    browser = client.get(path)
    assert browser.status_code == 200
    assert {item["id"]: item["routine_id"] for item in browser.json()} == {chats.routine.id: "routine-1", chats.typed.id: None}
    assert {item["id"]: item["running_user_message_id"] for item in browser.json()} == {
        chats.routine.id: chats.request.id, chats.typed.id: None,
    }
    chats.running.assert_awaited_once_with([chats.routine.id])
    chats.running.reset_mock()
    agent = client.get(path, headers=AGENT)
    chats.running.assert_not_awaited()
    assert agent.status_code == 200 and [item["id"] for item in agent.json()] == [chats.typed.id]
    chats.running.return_value = {}
    assert all(item["running_user_message_id"] is None for item in client.get(path).json())
    assert chats.routine.id not in agent.text and "Morgenlage" not in agent.text and "routine-1" not in agent.text


def test_editing_a_running_routine_conversation_keeps_its_running_request(client, chats, monkeypatch):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    configure = AsyncMock(return_value=chats.routine)
    monkeypatch.setattr(chat_context, "configure", configure)
    path = f"/api/v1/chat/conversations/{chats.routine.id}"
    body = {"title": "New title", "expected_version": chats.routine.version}
    browser = client.patch(path, json=body)
    assert browser.status_code == 200 and browser.json()["running_user_message_id"] == chats.request.id
    configure.reset_mock()
    chats.running.reset_mock()

    assert client.patch(path, json=body, headers=AGENT).status_code == 403
    configure.assert_not_awaited()
    chats.running.assert_not_awaited()


def test_the_history_of_a_routine_conversation_is_refused_to_an_agent_caller(client, chats, monkeypatch):
    monkeypatch.setattr(agent_access, "is_enabled", AsyncMock(return_value=True))
    path = "/api/v1/chat/history"
    chat_message.set_turn_error(chats.request, "interrupted")
    browser = client.get(path, params={"conversation_id": chats.routine.id})
    assert browser.status_code == 200 and [item["content"] for item in browser.json()] == ["Was steht heute an?", "Antwort"]
    assert browser.json()[0]["extras"]["turn_error"] == "interrupted"
    chats.list_messages.reset_mock()
    agent = client.get(path, params={"conversation_id": chats.routine.id}, headers=AGENT)
    assert agent.status_code == 403 and agent.json()["detail"] == "agent_operation_refused"
    assert "Was steht heute an?" not in agent.text and "Antwort" not in agent.text
    # Refused before anything of the conversation is read.
    chats.list_messages.assert_not_awaited()
    # Negative case: a conversation the owner typed stays readable for the agent caller.
    typed = client.get(path, params={"conversation_id": chats.typed.id}, headers=AGENT)
    assert typed.status_code == 200 and [item["content"] for item in typed.json()] == ["Hallo", "Antwort"]


def test_the_mcp_transport_serves_no_routine_tool():
    assert OPERATIONS and not [item for item in OPERATIONS if "routine" in item.operation_id or "routine" in item.path]


def test_history_reads_a_legacy_failure_from_its_run(client, chats, monkeypatch):
    chats.request.context_id = "routine-context"
    context = ChatContext(id=chats.request.context_id, conversation_id=chats.routine.id,
                          routine_run_id="run", app_prompt_version="test", account_scope_json='{}')
    monkeypatch.setattr(chat_context, "get_contexts", AsyncMock(return_value={context.id: context}))
    run = NS(conversation_id=chats.routine.id, status="failed", error_code="time_limit")
    monkeypatch.setattr(routine_run, "get", AsyncMock(return_value=run))

    path = "/api/v1/chat/history"
    params = {"conversation_id": chats.routine.id}
    result = client.get(path, params=params)
    assert result.status_code == 200 and result.json()[0]["extras"]["turn_error"] == "time_limit"
    assert not chats.request.extras_json
    run.conversation_id = chats.typed.id
    assert client.get(path, params=params).json()[0]["extras"]["turn_error"] is None
