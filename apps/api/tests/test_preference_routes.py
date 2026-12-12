"""Private validation and conflict responses do not echo preference values."""
from unittest.mock import AsyncMock
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from conftest import build_app
from db.accessors import user_preference as p
from db.models.personalization_settings import PersonalizationSettings
from env.llm import env as llm_env


@pytest.mark.parametrize('body', [
    {'key': 'signature', 'value': 'test-only', 'owner_scope': 'other'},
    {'key': 'profile', 'value': 'test-only'},
    {'key': 'answer_length', 'value': 'test-only' * 100},
])
def test_invalid_content_is_private(body, caplog):
    result = TestClient(build_app()).post('/api/v1/preferences', json=body)
    assert result.status_code == 422
    assert 'test-only' not in result.text + caplog.text


def test_conflicts_and_storage_errors_are_private(monkeypatch, caplog):
    client = TestClient(build_app())
    for error, status in [(p.StaleVersion(), 409), (p.PreferenceConflict(), 409),
                          (SQLAlchemyError('test-only'), 503)]:
        monkeypatch.setattr(p, 'change', AsyncMock(side_effect=error))
        response = client.patch('/api/v1/preferences/id', json={'expected_version': 1, 'value': 'test-only'})
        assert response.status_code == status
        assert 'test-only' not in response.text + caplog.text


MISTRAL = {'provider': 'mistral', 'origin': None}


@pytest.fixture
def mistral(monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')


@pytest.fixture
def model_server(monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', 'https://model.example.net:8443/v1')


def test_settings_partial_update_and_disabled_suggestions(monkeypatch, mistral):
    client = TestClient(build_app())
    monkeypatch.setattr(p, 'settings', AsyncMock(return_value=PersonalizationSettings()))
    update = AsyncMock(return_value=PersonalizationSettings(use_preferences=True, preferences_recipient='mistral', version=2))
    monkeypatch.setattr(p, 'update_settings', update)
    assert client.get('/api/v1/settings').json() == {'personalization': {
        'use_preferences': False, 'suggest_preferences': False, 'version': 1,
        'recipient': MISTRAL, 'recipient_changed': False}}
    response = client.patch('/api/v1/settings', json={'personalization': {'expected_version': 1, 'use_preferences': True}})
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert response.json()['personalization']['use_preferences'] is True
    update.assert_awaited_once_with(recipient='mistral', expected_version=1, use_preferences=True)
    response = client.patch('/api/v1/settings', json={'personalization': {'expected_version': 2, 'suggest_preferences': True}})
    assert response.status_code == 200
    update.assert_awaited_with(recipient='mistral', expected_version=2, suggest_preferences=True)
    for body in [{'personalization': {'expected_version': 2, 'use_preferences': None}},
                 {'personalization': {'expected_version': 2}, 'ui': {}}]:
        assert client.patch('/api/v1/settings', json=body).status_code == 422


def test_opt_ins_given_for_another_recipient_count_as_off(monkeypatch, model_server):
    """Consent shown for Mistral does not cover a model server: both switches read off until the
    owner turns them on again, and turning one on binds it to the server now named."""
    client = TestClient(build_app())
    stored = PersonalizationSettings(use_preferences=True, suggest_preferences=True, version=3,
                                     preferences_recipient='mistral', suggestion_recipient='mistral')
    monkeypatch.setattr(p, 'settings', AsyncMock(return_value=stored))
    server = 'openai_compatible:https://model.example.net:8443'
    update = AsyncMock(return_value=PersonalizationSettings(use_preferences=True, suggest_preferences=True, version=4,
                                                            preferences_recipient=server, suggestion_recipient='mistral'))
    monkeypatch.setattr(p, 'update_settings', update)
    assert client.get('/api/v1/settings').json() == {'personalization': {
        'use_preferences': False, 'suggest_preferences': False, 'version': 3,
        'recipient': {'provider': 'openai_compatible', 'origin': 'https://model.example.net:8443'},
        'recipient_changed': True}}
    response = client.patch('/api/v1/settings', json={'personalization': {'expected_version': 3, 'use_preferences': True}})
    update.assert_awaited_once_with(recipient=server, expected_version=3, use_preferences=True)
    assert response.json()['personalization'] | {'recipient': None} == {
        'use_preferences': True, 'suggest_preferences': False, 'version': 4, 'recipient': None, 'recipient_changed': True}
