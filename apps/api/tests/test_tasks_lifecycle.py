"""Versioned series changes, explicit final-delete confirmation and HTTP errors."""

import importlib
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from db.models.task_series import TaskSeries

from api.tasks.lifecycle import DeleteConfirmationRequired
from api.tasks.state import StateConflict, StateNotFound


def test_lifecycle_confirmation_versions_and_commit(client, monkeypatch):
    route = importlib.import_module('api.routers.api.v1.tasks.[series_id]')
    session = AsyncMock()

    @asynccontextmanager
    async def open_session():
        yield session

    monkeypatch.setattr(route, 'get_session_maker', lambda: open_session)
    archive = AsyncMock(return_value=TaskSeries(id='s', scope='app', creation_key='k',
        creation_hash='h', title='Example', archived=True, version=2))
    delete = AsyncMock()
    monkeypatch.setattr(route.lifecycle, 'archive', archive)
    monkeypatch.setattr(route.lifecycle, 'delete', delete)
    response = client.post('/api/v1/tasks/s/archive', json={'expected_version': 1})
    assert response.status_code == 200 and response.json()['version'] == 2
    session.commit.assert_awaited_once()
    archive.side_effect = StateConflict()
    assert client.post('/api/v1/tasks/s/archive', json={'expected_version': 1}).status_code == 409
    archive.side_effect = StateNotFound()
    assert client.post('/api/v1/tasks/s/archive', json={'expected_version': 1}).status_code == 404
    delete.side_effect = DeleteConfirmationRequired()
    response = client.request('DELETE', '/api/v1/tasks/s', json={'expected_version': 2})
    assert response.status_code == 422 and 'task_delete_confirmation_required' in response.text
    assert delete.await_args.kwargs['confirm_history_loss'] is False
    delete.side_effect = None
    assert client.request('DELETE', '/api/v1/tasks/s', json={
        'expected_version': 2, 'confirm_history_loss': True,
    }).status_code == 204
    assert session.commit.await_count == 2
    assert client.request('DELETE', '/api/v1/tasks/s', json={
        'expected_version': 2, 'confirm_history_loss': 'true',
    }).status_code == 422


@pytest.fixture
def note_access(monkeypatch):
    route = importlib.import_module('api.routers.api.v1.tasks.[series_id]')
    session = AsyncMock()

    @asynccontextmanager
    async def open_session():
        yield session

    monkeypatch.setattr(route, 'get_session_maker', lambda: open_session)
    write = AsyncMock(return_value=True)
    get = AsyncMock(return_value=TaskSeries(id='s', scope='app', creation_key='k',
        creation_hash='h', title='Example', version=2))
    monkeypatch.setattr(route.task_series, 'update_note', write)
    monkeypatch.setattr(route.task_series, 'get', get)
    return session, write, get


def test_note_accepts_the_length_limit_and_empty_text(client, note_access):
    session, write, _ = note_access
    for version, description in [(1, 'a' * 10000), (2, '')]:
        response = client.patch('/api/v1/tasks/s/note', json={
            'expected_version': version, 'description': description,
        })
        assert response.status_code == 204
        write.assert_awaited_with(session, 'app', 's', version, description)
    assert session.commit.await_count == 2


def test_note_refuses_stale_versions_missing_series_and_invalid_fields(client, note_access):
    session, write, get = note_access
    body = {'expected_version': 1, 'description': 'Example note'}
    write.return_value = False
    response = client.patch('/api/v1/tasks/s/note', json=body)
    assert response.status_code == 409 and response.json()['detail']['code'] == 'task_version_conflict'
    get.return_value = None
    assert client.patch('/api/v1/tasks/s/note', json=body).status_code == 404
    write.reset_mock()
    for invalid in [{**body, 'description': 'a' * 10001}, {**body, 'title': 'Unsupported'},
                    {'expected_version': 1}, {'description': ''}]:
        response = client.patch('/api/v1/tasks/s/note', json=invalid)
        assert response.status_code == 422
        assert 'a' * 10001 not in response.text
    write.assert_not_awaited()
    session.commit.assert_not_awaited()
