"""Chat provider seam: the Mistral default and an OpenAI-compatible server played by httpx.MockTransport.

All content is synthetic; the fake server records each request so the tests can check exactly what
a provider sends.
"""
import json
import logging
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from db.models.mail_insight import MailInsight
from db.models.mail_message import MailMessage
from env.deployment import env as deployment_env
from env.llm import env as llm_env
from env.mail import env as mail_env
from support.fake_mistral import FakeMistral
from test_chat_agent import store  # noqa: F401  (fixture)

from api import llm
from api.llm import ChatProviderHTTPError, ChatProviderResponseError, LLMConfigurationError
from api.llm.mistral import MistralChatProvider
from api.llm.openai_compatible import OpenAICompatibleProvider
from api.mail import agent, insights, models_catalog as catalog
from api.preferences import extraction as ex

pytestmark = pytest.mark.anyio

API_KEY = 'test-only-llm-key'
PROVIDER_TEXT = 'synthetic-provider-answer-text'
EXTRACTION_CASES = json.loads((Path(__file__).parent / 'fixtures/preference_extraction.json').read_text())


class FakeServer:
    """A queued OpenAI-compatible /v1/chat/completions server.

    Each queued answer is a list of chunk dicts (a stream), a dict (a completion) or an int (an HTTP
    error whose body quotes synthetic provider text).
    """

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    @property
    def bodies(self):
        return [json.loads(request.content) for request in self.requests]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, int):
            return httpx.Response(answer, json={'error': {'message': PROVIDER_TEXT}})
        if isinstance(answer, list):
            body = ''.join(f'data: {json.dumps(chunk)}\n\n' for chunk in answer) + 'data: [DONE]\n\n'
            return httpx.Response(200, content=body.encode(), headers={'content-type': 'text/event-stream'})
        return httpx.Response(200, json=answer)


def text_chunks(*parts):
    return [{'choices': [{'index': 0, 'delta': {'content': part}}]} for part in parts]


def completion(content):
    return {'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': content}, 'finish_reason': 'stop'}]}


@pytest.fixture
def server(monkeypatch):
    fake = FakeServer()
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', 'http://llm.test/v1/')
    monkeypatch.setattr(llm_env, 'llm_api_key', API_KEY)
    monkeypatch.setattr(llm_env, 'llm_chat_models', 'test-model-a, test-model-b,test-model-a,')
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', httpx.MockTransport(fake.handler))
    # A turn schedules preference extraction in the background; it has its own tests below.
    monkeypatch.setattr('api.preferences.extraction.schedule', Mock())
    return fake


def forbid_mistral(monkeypatch):
    calls = Mock(side_effect=AssertionError('no Mistral client may be built'))
    for module in (agent, insights, ex, catalog):
        monkeypatch.setattr(module, 'mistral_client', calls)
    return calls


# --- Provider selection -------------------------------------------------------------------------

def test_unset_provider_is_mistral_in_studio_and_openai_compatible_when_selfhosted(monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_provider', None)
    assert llm.provider_name() == 'mistral'
    monkeypatch.setattr(deployment_env, 'deployment_profile', 'selfhosted')
    assert llm.provider_name() == 'openai_compatible'
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    assert llm.provider_name() == 'mistral'


def test_default_provider_wraps_the_given_mistral_client(monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_provider', None)
    client = FakeMistral()
    provider = llm.chat_provider(lambda: client)
    assert isinstance(provider, MistralChatProvider) and provider.client is client
    assert provider.capabilities.tool_choice and provider.capabilities.reasoning_effort


async def test_mistral_provider_sends_todays_sdk_parameters():
    client = FakeMistral(responses=['{"a": 1}', '{"b": 2}'])
    provider = MistralChatProvider(client)
    messages = [{'role': 'user', 'content': 'Synthetisch'}]
    assert await provider.complete(model='mistral-small-latest', messages=messages, json_object=True) == '{"a": 1}'
    assert await provider.complete(model='m', messages=messages, json_object=True, max_tokens=1800) == '{"b": 2}'
    assert client.requests == [
        {'model': 'mistral-small-latest', 'messages': messages, 'response_format': {'type': 'json_object'}},
        {'model': 'm', 'messages': messages, 'response_format': {'type': 'json_object'}, 'max_tokens': 1800},
    ]


@pytest.mark.parametrize('url', ['', '   ', 'llm.test/v1', 'ftp://llm.test/v1', 'http://name@llm.test/v1'])
def test_openai_compatible_without_a_usable_base_url_is_a_configuration_error(monkeypatch, url):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', url)
    factory = Mock()
    with pytest.raises(LLMConfigurationError, match='LLM_BASE_URL'):
        llm.chat_provider(factory)
    factory.assert_not_called()


# --- Chat turn ----------------------------------------------------------------------------------

async def test_chat_turn_with_a_tool_call_against_an_openai_compatible_server(store, server, monkeypatch, caplog):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers += [
        [
            {'choices': [{'index': 0, 'delta': {'role': 'assistant', 'tool_calls': [
                {'index': 0, 'id': 'call_a', 'type': 'function', 'function': {'name': 'suggest_followups', 'arguments': '{"texts": '}}]}}]},
            {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': '["Mails lesen"]}'}}]}}]},
            {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]},
            {'choices': [], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1}},
        ],
        [{'choices': [{'index': 0, 'delta': {'reasoning_content': 'synthetic-hidden-reasoning'}}]}] + text_chunks('Ant', 'wort'),
    ]
    with caplog.at_level(logging.DEBUG):
        events = [e async for e in agent.run_turn_events(conversation_id=None, text='Synthetische Bitte')]
    assert events[-1].event == 'done'
    assert ''.join(e.text for e in events if e.event == 'delta') == 'Antwort'
    assert any(e.event == 'suggestions' and e.items == ['Mails lesen'] for e in events)
    first, second = server.bodies
    assert [str(r.url) for r in server.requests] == ['http://llm.test/v1/chat/completions'] * 2
    assert all(r.headers['authorization'] == f'Bearer {API_KEY}' for r in server.requests)
    for body in (first, second):
        assert body['model'] == 'test-model-a' and body['stream'] is True and body['tools']
        assert 'tool_choice' not in body and 'reasoning_effort' not in body
    assert second['messages'][-2]['tool_calls'][0]['id'] == 'call_a'
    assert second['messages'][-1] == {'role': 'tool', 'name': 'suggest_followups', 'tool_call_id': 'call_a',
                                      'content': second['messages'][-1]['content']}
    assert store.rows[-1].content == 'Antwort'
    assert 'synthetic-hidden-reasoning' not in store.rows[-1].content
    # Logs carry neither the prompt nor the key.
    assert API_KEY not in caplog.text and 'Synthetische Bitte' not in caplog.text


async def test_last_round_omits_tools_instead_of_sending_tool_choice(store, server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent.mail_env, 'mail_chat_max_tool_rounds', 1)
    server.answers.append(text_chunks('Antwort'))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    (body,) = server.bodies
    assert 'tools' not in body and 'tool_choice' not in body


async def test_voice_reasoning_effort_never_reaches_an_openai_compatible_server(store, server, monkeypatch):  # noqa: F811
    from api.mail.models_catalog import ChatModelOut
    models = [ChatModelOut(id='mistral-small-2603', label='x', description='', is_default=True, resolved_id='mistral-small-2603')]
    monkeypatch.setattr(agent.models_catalog, 'list_chat_models', Mock(side_effect=lambda *a, **k: _value(models)))
    conversation = await store.create(model='mistral-small-2603')
    server.answers.append(text_chunks('Antwort'))
    snapshot = store.snapshot('voice-context')
    events = [e async for e in agent.run_turn_events(conversation_id=conversation.id, text='Hallo', voice_response=True,
                                                     live_voice_turn=True, resolved_context=(conversation, snapshot, None))]
    assert events[-1].event == 'done'
    assert 'reasoning_effort' not in server.bodies[0]


async def _value(value):
    return value


@pytest.mark.parametrize('status, code', [(401, 'model_access'), (403, 'model_access'), (429, 'model_unavailable'),
                                          (500, 'model_unavailable'), (503, 'model_unavailable')])
async def test_server_errors_name_the_model_failure_without_its_text(store, server, monkeypatch, caplog, status, code):  # noqa: F811
    server.answers.append(status)
    with caplog.at_level(logging.DEBUG):
        events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == code
    assert f'ChatProviderHTTPError status={status}' in caplog.text
    assert PROVIDER_TEXT not in caplog.text and API_KEY not in caplog.text


async def test_an_error_inside_the_stream_is_a_model_failure(store, server):  # noqa: F811
    server.answers.append(text_chunks('Anfang') + [{'error': {'message': PROVIDER_TEXT}}])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].code == 'model_unavailable'
    assert store.rows[-1].content == 'Anfang' and store.rows[-1].stopped


async def test_missing_base_url_fails_the_turn_without_any_model_request(store, server, monkeypatch, caplog):  # noqa: F811
    mistral = forbid_mistral(monkeypatch)
    monkeypatch.setattr(llm_env, 'llm_base_url', '')
    with caplog.at_level(logging.INFO):
        events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'internal'
    assert 'LLMConfigurationError' in caplog.text
    assert server.requests == [] and not mistral.called


# --- Mail insight -------------------------------------------------------------------------------

@pytest.fixture
def stored_insights(monkeypatch):
    async def store_if_missing(message_id, *, summarized=None, **values):
        return MailInsight(message_id=message_id, points_json=json.dumps(values.pop('points')),
                           followups_json=json.dumps(values.pop('followups')), **values)
    monkeypatch.setattr(insights.mail_insight, 'store_if_missing', store_if_missing)


def mail():
    return MailMessage(id='m1', account_id='a1', provider_uid='1', subject='Synthetischer Betreff',
                       sender='sender@example.org', body_text='Bitte bis Dienstag antworten.')


async def test_mail_summary_against_an_openai_compatible_server(server, stored_insights, monkeypatch):
    forbid_mistral(monkeypatch)
    server.answers.append(completion(json.dumps({'points': ['Wichtig'], 'deadline': '2026-02-03',
                                                 'needs_reply': True, 'followups': ['Antwort entwerfen']})))
    row = await insights.compute_insight(mail(), today=date(2026, 2, 1))
    assert json.loads(row.points_json) == ['Wichtig'] and row.deadline == date(2026, 2, 3)
    assert row.model == 'test-model-a'
    (body,) = server.bodies
    assert body['model'] == 'test-model-a' and body['response_format'] == {'type': 'json_object'}
    assert 'stream' not in body and 'max_tokens' not in body and 'tools' not in body


async def test_explicit_insight_model_wins_over_the_configured_list(server, stored_insights, monkeypatch):
    monkeypatch.setattr(mail_env, 'mail_insight_model', 'test-model-small')
    server.answers.append(completion(json.dumps({'points': [], 'deadline': None, 'needs_reply': False, 'followups': []})))
    row = await insights.compute_insight(mail(), today=date(2026, 2, 1))
    assert row.model == 'test-model-small' and server.bodies[0]['model'] == 'test-model-small'


@pytest.mark.parametrize('status, error', [(401, insights.InsightModelAccess), (429, insights.InsightError), (502, insights.InsightError)])
async def test_mail_summary_server_errors(server, stored_insights, status, error):
    server.answers.append(status)
    with pytest.raises(error) as caught:
        await insights.compute_insight(mail(), today=date(2026, 2, 1))
    assert insights.failure_codes(caught.value) == ('ChatProviderHTTPError', str(status))
    assert PROVIDER_TEXT not in str(caught.value.__cause__)


async def test_mail_summary_without_base_url_makes_no_request(server, stored_insights, monkeypatch):
    mistral = forbid_mistral(monkeypatch)
    monkeypatch.setattr(llm_env, 'llm_base_url', '')
    with pytest.raises(insights.InsightError) as caught:
        await insights.compute_insight(mail(), today=date(2026, 2, 1))
    assert isinstance(caught.value.__cause__, LLMConfigurationError)
    assert server.requests == [] and not mistral.called


# --- Preference extraction ----------------------------------------------------------------------

async def test_preference_extraction_against_an_openai_compatible_server(server, monkeypatch):
    forbid_mistral(monkeypatch)
    case = next(c for c in EXTRACTION_CASES if c['expected'] > 0)
    server.answers.append(completion(json.dumps({'candidates': case['candidates']})))
    result = await ex.extract(case['text'], 'test-model-b')
    assert len(result) == case['expected']
    (body,) = server.bodies
    assert body == {'model': 'test-model-b', 'max_tokens': 1800, 'response_format': {'type': 'json_object'},
                    'messages': [{'role': 'system', 'content': ex.SYSTEM}, {'role': 'user', 'content': case['text']}]}


async def test_preference_extraction_without_base_url_makes_no_request(server, monkeypatch):
    mistral = forbid_mistral(monkeypatch)
    monkeypatch.setattr(llm_env, 'llm_base_url', '')
    with pytest.raises(LLMConfigurationError):
        await ex.extract('Antworte künftig immer kurz.', 'test-model-a')
    assert server.requests == [] and not mistral.called


# --- Provider unit contracts --------------------------------------------------------------------

def provider():
    return OpenAICompatibleProvider(base_url='http://llm.test/v1', api_key=None)


async def test_complete_without_key_sends_no_authorization(server):
    server.answers.append(completion('{}'))
    assert await provider().complete(model='test-model-a', messages=[]) == '{}'
    assert 'authorization' not in server.requests[0].headers
    assert 'response_format' not in server.bodies[0]


@pytest.mark.parametrize('status', [401, 429, 500, 503])
async def test_complete_errors_carry_only_the_status(server, status):
    server.answers.append(status)
    with pytest.raises(ChatProviderHTTPError) as caught:
        await provider().complete(model='test-model-a', messages=[], json_object=True)
    assert caught.value.status_code == status and PROVIDER_TEXT not in str(caught.value)


async def test_unreadable_completion_is_a_response_error(server):
    server.answers.append({'unexpected': True})
    with pytest.raises(ChatProviderResponseError):
        await provider().complete(model='test-model-a', messages=[])


async def test_stream_errors_carry_only_the_status(server):
    server.answers.append(429)
    with pytest.raises(ChatProviderHTTPError) as caught:
        async for _ in provider().stream({'model': 'test-model-a', 'messages': [], 'tool_choice': 'none'}):
            pass
    assert caught.value.status_code == 429
    assert 'tool_choice' not in server.bodies[0]


# --- Model catalogue ----------------------------------------------------------------------------

async def test_catalogue_lists_exactly_the_configured_models_without_prices(server, monkeypatch):
    mistral = forbid_mistral(monkeypatch)
    catalog.reset_cache()
    models = await catalog.list_chat_models()
    assert [m.id for m in models] == ['test-model-a', 'test-model-b']
    assert all(m.price is None and m.availability == 'available' and not m.recommended for m in models)
    assert models[0].is_default and models[0].is_app_default
    assert catalog.catalog_ready()
    assert await catalog.prewarm_catalog() is None
    assert not mistral.called and server.requests == []


async def test_default_model_state_with_configured_models(server, monkeypatch):
    forbid_mistral(monkeypatch)
    state = await catalog.default_model_state('test-model-b')
    assert state.status == 'available' and state.effective_default_model == 'test-model-b'
    assert [m.id for m in state.models] == ['test-model-b', 'test-model-a']
    state = await catalog.default_model_state('mistral-medium-latest')
    assert state.status == 'unlisted' and state.effective_default_model == 'test-model-a'
    assert [m.id for m in state.models] == ['test-model-a', 'test-model-b']


async def test_explicit_chat_model_is_the_app_default(server, monkeypatch):
    monkeypatch.setattr(catalog.mail_env, 'mail_chat_model', 'test-model-b')
    models = await catalog.list_chat_models()
    assert [m.id for m in models if m.is_app_default] == ['test-model-b']


async def test_catalogue_without_configured_models_is_unverified(server, monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_chat_models', '')
    models = await catalog.list_chat_models()
    assert [m.availability for m in models] == ['unverified']
