"""The owner's default task access for new conversations: route contract and its boundaries."""
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from api.owner_access import OwnerVerdict
from api.routers.api.v1 import google_tasks
from conftest import build_app
from db.accessors import agent_access, chat_task_settings
from db.accessors.prompt_template import StaleVersion
from db.models.chat_task_settings import ChatTaskSettings

URL = '/api/v1/settings/chat/tasks'
GRANTED = 'account-granted'


@pytest.fixture
def store(monkeypatch):
    stored = [ChatTaskSettings()]

    async def get():
        return ChatTaskSettings(**stored[0].model_dump())

    async def update(expected_version, task_source, task_source_account_id, google_tasks_enabled):
        current = stored[0]
        if current.version != expected_version:
            raise StaleVersion
        if task_source_account_id is not None and task_source_account_id != GRANTED:
            raise chat_task_settings.AccountNotAvailable
        values = dict(task_source=task_source, task_source_account_id=task_source_account_id, google_tasks_enabled=google_tasks_enabled)
        if current.model_dump(include=set(values)) != values:
            stored[0] = ChatTaskSettings(**values, version=current.version + 1)
        return await get()

    monkeypatch.setattr(chat_task_settings, 'get', get)
    monkeypatch.setattr(chat_task_settings, 'update', update)
    return stored


@pytest.fixture
def client(store):
    return TestClient(build_app())


def _body(version=1, source='none', account=None, google=False):
    return {'expected_version': version, 'task_source': source, 'task_source_account_id': account, 'google_tasks_enabled': google}


def test_missing_row_reads_as_no_task_access(client):
    response = client.get(URL)
    assert response.status_code == 200
    assert response.json() == {'version': 1, 'task_source': 'none', 'task_source_account_id': None, 'google_tasks_enabled': False}


def test_saving_each_source_and_revision_checks(client):
    saved = client.patch(URL, json=_body(1, 'all'))
    assert saved.status_code == 200
    assert saved.json() == {'version': 2, 'task_source': 'all', 'task_source_account_id': None, 'google_tasks_enabled': False}

    assert client.patch(URL, json=_body(2, 'all')).json()['version'] == 2  # Unchanged values keep the version.
    assert client.patch(URL, json=_body(2, 'unlinked')).json()['version'] == 3

    account = client.patch(URL, json=_body(3, 'account', GRANTED))
    assert account.status_code == 200
    assert account.json() == {'version': 4, 'task_source': 'account', 'task_source_account_id': GRANTED, 'google_tasks_enabled': False}

    stale = client.patch(URL, json=_body(3, 'none'))
    assert stale.status_code == 409
    assert stale.json()['detail']['code'] == 'version_conflict'
    assert client.get(URL).json()['task_source'] == 'account'


@pytest.mark.parametrize('body', [
    _body(source='account'),  # An account source names its account.
    _body(source='all', account=GRANTED),  # Any other source names none.
    _body(source='account', account=''),
    _body(source='account', account='x' * 201),
    _body(source='account_and_unlinked', account=GRANTED),  # Exists only in a focused conversation.
    _body(source='everything'),
    {**_body(), 'google_tasks_enabled': 'true'},
    {**_body(), 'extra': 1},
    _body(version=0),
    {'task_source': 'none', 'google_tasks_enabled': False},
])
def test_invalid_requests_are_refused_without_echoing_input(client, store, body):
    response = client.patch(URL, json=body)
    assert response.status_code == 422
    assert response.json()['detail'] == {'code': 'chat_task_settings_invalid', 'message': 'Prüfe die Aufgabenauswahl.'}
    assert store[0].version == 1


def test_account_outside_the_chat_grant_is_refused(client, store):
    response = client.patch(URL, json=_body(1, 'account', 'account-unknown'))
    assert response.status_code == 422
    assert response.json()['detail']['code'] == 'chat_task_settings_invalid'
    assert 'account-unknown' not in response.text
    assert store[0].task_source == 'none'


def test_google_tasks_default_needs_the_bound_owner(client, store, monkeypatch):
    # Without an owner binding nobody is the owner: the default stays off.
    refused = client.patch(URL, json=_body(1, 'all', google=True))
    assert refused.status_code == 403
    assert refused.json()['detail']['code'] == 'google_tasks_owner_required'
    assert store[0].version == 1

    monkeypatch.setattr(google_tasks, 'studio_owner_verdict', AsyncMock(return_value=OwnerVerdict.UNVERIFIED))
    unverified = client.patch(URL, json=_body(1, 'all', google=True))
    assert unverified.status_code == 503
    assert unverified.json()['detail']['code'] == 'caller_identity_unavailable'
    assert store[0].version == 1

    monkeypatch.setattr(google_tasks, 'studio_owner_verdict', AsyncMock(return_value=OwnerVerdict.OWNER))
    saved = client.patch(URL, json=_body(1, 'all', google=True))
    assert saved.status_code == 200
    assert saved.json() == {'version': 2, 'task_source': 'all', 'task_source_account_id': None, 'google_tasks_enabled': True}

    # Turning it off again needs no owner check.
    monkeypatch.setattr(google_tasks, 'studio_owner_verdict', AsyncMock(side_effect=AssertionError('no owner check when off')))
    assert client.patch(URL, json=_body(2, 'all')).json() == {'version': 3, 'task_source': 'all', 'task_source_account_id': None, 'google_tasks_enabled': False}


@pytest.mark.parametrize('enabled', [False, True], ids=['access-off', 'access-on'])
def test_agent_caller_can_neither_read_nor_change_the_default(client, store, monkeypatch, enabled):
    monkeypatch.setattr(agent_access, 'is_enabled', AsyncMock(return_value=enabled))
    headers = {'x-api-key': 'test-only'}
    code = 'agent_operation_refused' if enabled else 'agent_access_disabled'

    read = client.get(URL, headers=headers)
    assert read.status_code == 403
    assert read.json()['detail'] == code

    write = client.patch(URL, json=_body(1, 'all'), headers=headers)
    assert write.status_code == 403
    assert write.json()['detail'] == code
    assert store[0].version == 1 and store[0].task_source == 'none'


def test_database_outage_is_reported_as_unavailable(client, monkeypatch):
    monkeypatch.setattr(chat_task_settings, 'get', AsyncMock(side_effect=SQLAlchemyError()))
    monkeypatch.setattr(chat_task_settings, 'update', AsyncMock(side_effect=SQLAlchemyError()))
    for response in (client.get(URL), client.patch(URL, json=_body())):
        assert response.status_code == 503
        assert response.json()['detail']['code'] == 'settings_unavailable'
