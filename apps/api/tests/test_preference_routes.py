"""Private validation and conflict responses do not echo preference values."""
from unittest.mock import AsyncMock
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from conftest import build_app
from db.accessors import user_preference as p
from db.models.personalization_settings import PersonalizationSettings
from env.llm import env as llm_env
from env.mistral import env as mistral_env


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


MISTRAL = {'id': 'mistral', 'provider': 'mistral', 'origin': None}
SERVER = 'openai_compatible:https://model.example.net:8443'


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
        'recipient': MISTRAL, 'use_needs_consent': False, 'suggest_needs_consent': False}}
    response = client.patch('/api/v1/settings', json={'personalization': {'expected_version': 1, 'use_preferences': True, 'recipient': 'mistral'}})
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert response.json()['personalization']['use_preferences'] is True
    update.assert_awaited_once_with(recipient='mistral', expected_version=1, use_preferences=True)
    response = client.patch('/api/v1/settings', json={'personalization': {'expected_version': 2, 'suggest_preferences': True, 'recipient': 'mistral'}})
    assert response.status_code == 200
    update.assert_awaited_with(recipient='mistral', expected_version=2, suggest_preferences=True)
    # Turning off needs no recipient.
    response = client.patch('/api/v1/settings', json={'personalization': {'expected_version': 2, 'suggest_preferences': False}})
    assert response.status_code == 200
    for body in [{'personalization': {'expected_version': 2, 'use_preferences': None}},
                 {'personalization': {'expected_version': 2}, 'ui': {}}]:
        assert client.patch('/api/v1/settings', json=body).status_code == 422


def test_opt_ins_given_for_another_recipient_count_as_off(monkeypatch, model_server):
    """Consent shown for Mistral does not cover a model server: each such switch reads off and is
    named until the owner turns it on again for the server now shown."""
    client = TestClient(build_app())
    stored = PersonalizationSettings(use_preferences=True, suggest_preferences=True, version=3,
                                     preferences_recipient='mistral', suggestion_recipient='mistral')
    monkeypatch.setattr(p, 'settings', AsyncMock(return_value=stored))
    update = AsyncMock(return_value=PersonalizationSettings(use_preferences=True, suggest_preferences=True, version=4,
                                                            preferences_recipient=SERVER, suggestion_recipient='mistral'))
    monkeypatch.setattr(p, 'update_settings', update)
    assert client.get('/api/v1/settings').json() == {'personalization': {
        'use_preferences': False, 'suggest_preferences': False, 'version': 3,
        'recipient': {'id': SERVER, 'provider': 'openai_compatible', 'origin': 'https://model.example.net:8443'},
        'use_needs_consent': True, 'suggest_needs_consent': True}}
    response = client.patch('/api/v1/settings', json={'personalization': {'expected_version': 3, 'use_preferences': True, 'recipient': SERVER}})
    update.assert_awaited_once_with(recipient=SERVER, expected_version=3, use_preferences=True)
    body = response.json()['personalization']
    assert (body['use_preferences'], body['use_needs_consent'], body['suggest_needs_consent']) == (True, False, True)


@pytest.mark.parametrize('shown', [None, 'mistral', 'openai_compatible:https://other.example.net'])
def test_enabling_for_a_recipient_other_than_the_one_shown_is_refused(monkeypatch, model_server, shown):
    """The provider changed while the dialog was open: nothing is turned on."""
    client = TestClient(build_app())
    update = AsyncMock()
    monkeypatch.setattr(p, 'update_settings', update)
    for field in ('use_preferences', 'suggest_preferences'):
        body = {'expected_version': 1, field: True} | ({'recipient': shown} if shown else {})
        response = client.patch('/api/v1/settings', json={'personalization': body})
        assert response.status_code == 409 and response.json()['detail']['code'] == 'preference_recipient_changed'
    update.assert_not_called()


def test_enabling_is_refused_while_the_recipient_is_unknown(monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', 'http://[::1/v1')
    client = TestClient(build_app())
    monkeypatch.setattr(p, 'settings', AsyncMock(return_value=PersonalizationSettings(use_preferences=True, preferences_recipient='mistral')))
    update = AsyncMock(return_value=PersonalizationSettings(version=2))
    monkeypatch.setattr(p, 'update_settings', update)
    # A malformed LLM_BASE_URL never breaks the settings: reading and turning off still work.
    assert client.get('/api/v1/settings').json()['personalization']['recipient'] == {'id': 'openai_compatible:', 'provider': 'openai_compatible', 'origin': None}
    assert client.patch('/api/v1/settings', json={'personalization': {'expected_version': 1, 'use_preferences': False}}).status_code == 200
    response = client.patch('/api/v1/settings', json={'personalization': {'expected_version': 2, 'use_preferences': True, 'recipient': 'openai_compatible:'}})
    assert response.status_code == 409 and response.json()['detail']['code'] == 'preference_recipient_unknown'
    assert 'LLM_BASE_URL' in response.json()['detail']['message']
    assert response.json()['detail']['setting'] == 'LLM_BASE_URL'
    update.assert_awaited_once()  # only the turn-off


def test_an_invalid_mistral_endpoint_names_its_own_setting(monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    monkeypatch.setattr(mistral_env, 'mistral_base_url', 'https://[::1')
    client = TestClient(build_app())
    monkeypatch.setattr(p, 'settings', AsyncMock(return_value=PersonalizationSettings()))
    monkeypatch.setattr(p, 'update_settings', AsyncMock())
    response = client.patch('/api/v1/settings', json={'personalization': {'expected_version': 1, 'use_preferences': True, 'recipient': 'mistral:'}})
    assert response.status_code == 409 and response.json()['detail']['code'] == 'preference_recipient_unknown'
    assert 'MISTRAL_BASE_URL' in response.json()['detail']['message'] and 'LLM_BASE_URL' not in response.json()['detail']['message']
    assert response.json()['detail']['setting'] == 'MISTRAL_BASE_URL'
