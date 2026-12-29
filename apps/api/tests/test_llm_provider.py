"""Chat provider seam: the Mistral default and an OpenAI-compatible server played by httpx.MockTransport.

All content is synthetic; the fake server records each request so the tests can check exactly what
a provider sends.
"""
import asyncio
import importlib.util
import json
import logging
import re
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from db.models.mail_insight import MailInsight
from db.models.mail_message import MailMessage
from env.deployment import env as deployment_env
from env.llm import api_key as REAL_API_KEY, env as llm_env
from env.mail import Env as MailEnv, env as mail_env
from env.mail_insight_max_tokens import Env as InsightEnv
from support.fake_mistral import FakeMistral
from test_chat_agent import chunk as sdk_tool_chunk, store  # noqa: F401  (fixture)

from api import llm
from api.llm import ChatProviderHTTPError, ChatProviderResponseError, LLMConfigurationError
from api.llm.mistral import MistralChatProvider
from api.llm.openai_compatible import OpenAICompatibleProvider
from api.mail import agent, context_resolver, insights, models_catalog as catalog
from api.preferences import extraction as ex

pytestmark = pytest.mark.anyio

API_KEY = 'test-only-llm-key'
BASE_URL = 'https://llm.test/v1/'
PROVIDER_TEXT = 'synthetic-provider-answer-text'
EXTRACTION_CASES = json.loads((Path(__file__).parent / 'fixtures/preference_extraction.json').read_text())
EVAL_TOOL = Path(__file__).resolve().parents[3] / 'tools' / 'preference_extraction_eval.py'
MODEL_FIELDS = {'mail_chat_model', 'mail_insight_model'}


class Cut(list):
    """A stream whose connection drops before ``data: [DONE]``."""


class Raw(str):
    """A stream chunk sent exactly as written, not re-encoded from a dict."""


class FakeServer:
    """A queued OpenAI-compatible /v1/chat/completions server.

    Each queued answer is a list of chunk dicts (a stream ending with ``[DONE]``), a :class:`Cut`
    (a stream that stops before ``[DONE]``), a dict (a completion) or an int (an HTTP error whose body
    quotes synthetic provider text).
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
            body = ''.join(f'data: {chunk if isinstance(chunk, Raw) else json.dumps(chunk)}\n\n' for chunk in answer)
            if not isinstance(answer, Cut):
                body += 'data: [DONE]\n\n'
            return httpx.Response(200, content=body.encode(), headers={'content-type': 'text/event-stream'})
        return httpx.Response(200, json=answer)


def finish(reason='stop'):
    return {'choices': [{'index': 0, 'delta': {}, 'finish_reason': reason}]}


def text_chunks(*parts, finished=True):
    chunks = [{'choices': [{'index': 0, 'delta': {'content': part}}]} for part in parts]
    return chunks + [finish()] if finished else chunks


def tool_call_chunks():
    return [
        {'choices': [{'index': 0, 'delta': {'role': 'assistant', 'tool_calls': [
            {'index': 0, 'id': 'call_a', 'type': 'function', 'function': {'name': 'suggest_followups', 'arguments': '{"steps": '}}]}}]},
        {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': '[{"text": "Mails lesen", "tool": "search_messages"}]}'}}]}}]},
    ]


def completion(content):
    return {'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': content}, 'finish_reason': 'stop'}]}


@pytest.fixture(autouse=True)
def model_settings_unset(monkeypatch):
    """MAIL_CHAT_MODEL, MAIL_INSIGHT_MODEL and MAIL_INSIGHT_MAX_TOKENS count as unset unless a test sets them.

    Assigning a settings field marks it as set, and monkeypatch restores a value by assigning it, so
    an earlier test (or a local `.env`) must not decide whether `api.llm` sees an explicit model or
    a non-default insight token budget.
    """
    monkeypatch.setattr(mail_env, '__pydantic_fields_set__', set(mail_env.model_fields_set) - MODEL_FIELDS)
    monkeypatch.setattr(
        insights,
        'insight_env',
        InsightEnv(_env_file=None, mail_insight_max_tokens=InsightEnv.model_fields['mail_insight_max_tokens'].default),
    )


@pytest.fixture
def studio(monkeypatch):
    """The Studio profile with no LLM_* settings at all."""
    monkeypatch.setattr(deployment_env, 'deployment_profile', 'studio')
    monkeypatch.setattr(llm_env, 'llm_provider', None)
    monkeypatch.setattr(llm_env, 'llm_base_url', '')
    monkeypatch.setattr('env.llm.api_key', AsyncMock(return_value=None))
    monkeypatch.setattr(llm_env, 'llm_chat_models', '')
    monkeypatch.setattr(llm_env, 'llm_allow_insecure_http', False)
    monkeypatch.setattr('api.preferences.extraction.schedule', Mock())


@pytest.fixture
def server(monkeypatch):
    fake = FakeServer()
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', BASE_URL)
    monkeypatch.setattr('env.llm.api_key', AsyncMock(return_value=API_KEY))
    monkeypatch.setattr(llm_env, 'llm_chat_models', 'test-model-a, test-model-b,test-model-a,')
    monkeypatch.setattr(llm_env, 'llm_allow_insecure_http', False)
    monkeypatch.setattr(llm_env, 'llm_thinking', None)
    monkeypatch.setattr(llm_env, 'llm_max_tokens_field', None)
    monkeypatch.setattr(llm_env, 'llm_stream_end', None)
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', httpx.MockTransport(fake.handler))
    # A turn schedules preference extraction in the background; it has its own tests below.
    monkeypatch.setattr('api.preferences.extraction.schedule', Mock())
    return fake


def forbid_mistral(monkeypatch):
    calls = Mock(side_effect=AssertionError('no Mistral client may be built'))
    for module in (agent, insights, ex, catalog):
        monkeypatch.setattr(module, 'mistral_client', calls)
    return calls


def fresh_mail_env(monkeypatch, **variables):
    """MailEnv as the process would read it with exactly these MAIL_* variables set."""
    for field in MODEL_FIELDS:
        monkeypatch.delenv(field.upper(), raising=False)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    settings = MailEnv(_env_file=None)
    monkeypatch.setattr(llm, 'mail_env', settings)
    return settings


# --- Provider selection -------------------------------------------------------------------------

def test_unset_provider_is_mistral_in_studio_and_openai_compatible_when_selfhosted(studio, monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_provider', None)
    assert llm.provider_name() == 'mistral'
    monkeypatch.setattr(deployment_env, 'deployment_profile', 'selfhosted')
    assert llm.provider_name() == 'openai_compatible'
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    assert llm.provider_name() == 'mistral'


def test_default_provider_wraps_the_given_mistral_client(studio, monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_provider', None)
    client = FakeMistral()
    provider = llm.chat_provider(lambda: client)
    assert isinstance(provider, MistralChatProvider) and provider.client is client
    assert provider.capabilities.tool_choice and provider.capabilities.reasoning_effort


async def test_the_key_is_read_only_for_the_openai_compatible_provider(studio, monkeypatch):
    import env.llm
    # The key's settings class is separate, so building the provider settings reads no secret.
    assert 'llm_api_key' not in type(llm_env).model_fields
    assert 'llm_api_key' in env.llm.KeyEnv.model_fields
    key = AsyncMock(return_value=API_KEY)
    monkeypatch.setattr('env.llm.api_key', key)
    llm.chat_provider(Mock())
    key.assert_not_called()
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', BASE_URL)
    provider = llm.chat_provider(Mock())
    key.assert_not_called()  # resolved per request, never while building the provider
    assert await provider._headers() == {'Content-Type': 'application/json', 'Authorization': f'Bearer {API_KEY}'}
    key.assert_awaited_once()


async def test_a_found_key_is_kept_and_a_missing_one_is_looked_up_again(monkeypatch):
    import env.llm
    values = iter([None, 'test-only-key', 'other'])
    reads = []
    class Fake:
        def __init__(self):
            reads.append(1)
            self.llm_api_key = next(values)
    monkeypatch.setattr(env.llm, 'KeyEnv', Fake)
    monkeypatch.setattr(env.llm, '_found_key', None)
    real = REAL_API_KEY  # the conftest replaces env.llm.api_key in every test
    assert await real() is None
    assert await real() == 'test-only-key'
    assert await real() == 'test-only-key'
    assert reads == [1, 1]


@pytest.mark.parametrize('raw, sent', [('test-only-key\n', 'test-only-key'), ('  test-only-key ', 'test-only-key')])
async def test_surrounding_whitespace_of_the_key_is_dropped(raw, sent):
    provider = OpenAICompatibleProvider(base_url=BASE_URL, api_key=raw)
    assert (await provider._headers())['Authorization'] == f'Bearer {sent}'


@pytest.mark.parametrize('raw', ['test-only\nkey', 'test only', 'test-only-\u00e9', 'test-\x00'])
async def test_an_unsendable_key_is_a_configuration_error_without_its_value(server, raw):
    provider = OpenAICompatibleProvider(base_url=BASE_URL, api_key=raw)
    with pytest.raises(llm.LLMConfigurationError) as caught:
        await provider.complete(model='test-model-a', messages=[])
    assert raw.strip() not in str(caught.value) and 'test-only' not in str(caught.value)
    assert server.requests == []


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


@pytest.mark.parametrize('url', ['', '   ', 'llm.test/v1', 'ftp://llm.test/v1', 'http://name@llm.test/v1',
                                 'https://name@llm.test/v1', 'https://:8080/v1', 'https://llm.test/v1?key=x',
                                 'https://llm.test/v1?', 'https://llm.test/v1#frag', 'https://llm.test/v1#',
                                 'http://[::1/v1', 'https://[fe80::1/v1', 'https://llm.test:abc/v1',
                                 'https://llm.test:65536/v1'])
def test_openai_compatible_without_a_usable_base_url_is_a_configuration_error(monkeypatch, url):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', url)
    factory = Mock()
    with pytest.raises(LLMConfigurationError, match='LLM_BASE_URL'):
        llm.chat_provider(factory)
    factory.assert_not_called()


# --- Transport security of LLM_BASE_URL --------------------------------------------------------

@pytest.mark.parametrize('url', ['http://model.example.net/v1', 'http://localhost.example.net/v1',
                                 'http://127.0.0.2:8000/v1', 'http://10.0.0.1/v1'])
def test_plaintext_to_a_remote_host_needs_the_opt_in(monkeypatch, url):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', url)
    monkeypatch.setattr(llm_env, 'llm_allow_insecure_http', False)
    factory = Mock()
    with pytest.raises(LLMConfigurationError, match='LLM_ALLOW_INSECURE_HTTP') as caught:
        llm.chat_provider(factory)
    assert url not in str(caught.value)
    factory.assert_not_called()


@pytest.mark.parametrize('url', ['http://localhost:11434/v1', 'http://LOCALHOST:11434/v1', 'http://127.0.0.1:8000/v1',
                                 'http://[::1]:8080/v1', 'https://model.example.net/v1'])
def test_https_and_loopback_plaintext_are_allowed_without_the_opt_in(monkeypatch, url):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', url)
    monkeypatch.setattr(llm_env, 'llm_allow_insecure_http', False)
    provider = llm.chat_provider(Mock())
    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.url == url + '/chat/completions'


@pytest.mark.parametrize('url, direct', [('http://localhost:11434/v1', True), ('http://127.0.0.1:8000/v1', True),
                                         ('http://[::1]:8080/v1', True), ('https://localhost/v1', True),
                                         ('https://model.example.net/v1', False),
                                         ('http://model.example.net/v1', False)])
async def test_a_loopback_server_is_reached_without_proxy_variables(monkeypatch, url, direct):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', url)
    monkeypatch.setattr(llm_env, 'llm_allow_insecure_http', True)
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', None)
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.setenv(name, 'http://proxy.example.net:3128')
    for name in ('NO_PROXY', 'no_proxy'):
        monkeypatch.delenv(name, raising=False)
    provider = llm.chat_provider(Mock())
    assert provider.direct is direct
    async with provider._client() as client:
        assert client.trust_env is not direct
        # A direct client has no proxy mount at all; a remote one still honours the environment.
        assert bool(client._mounts) is not direct


async def test_a_direct_client_still_honours_the_ca_settings(monkeypatch, tmp_path):
    from api.llm import openai_compatible
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from datetime import UTC, datetime, timedelta
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'Synthetic test CA')])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    cafile = tmp_path / 'ca.pem'
    cafile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv('SSL_CERT_FILE', str(cafile))
    monkeypatch.delenv('SSL_CERT_DIR', raising=False)
    openai_compatible._ssl_context.cache_clear()
    built = []
    real = openai_compatible._ssl_context.__wrapped__
    monkeypatch.setattr(openai_compatible, '_ssl_context', lambda cafile, capath: built.append((cafile, capath)) or real(cafile, capath))
    async with OpenAICompatibleProvider(base_url='https://localhost/v1', direct=True)._client() as client:
        assert client.trust_env is False
    assert built == [(str(cafile), None)]
    # Only the named CA is trusted, as httpx does when it reads SSL_CERT_FILE itself.
    assert [c['subject'] for c in real(str(cafile), None).get_ca_certs()] == [((('commonName', 'Synthetic test CA'),),)]
    built.clear()
    async with OpenAICompatibleProvider(base_url='https://model.example.net/v1')._client():
        pass
    assert built == []  # a remote client leaves the CA settings to httpx


@pytest.mark.parametrize('file, directory, expected', [
    ('ca.pem', 'certs', ('ca.pem', None)),  # both set: the file alone, as httpx does
    (None, 'certs', (None, 'certs')),
    (None, None, None),
])
async def test_a_direct_client_picks_the_ca_setting_like_httpx(monkeypatch, file, directory, expected):
    from api.llm import openai_compatible
    built = []
    monkeypatch.setattr(openai_compatible, '_ssl_context', lambda cafile, capath: built.append((cafile, capath)) or True)
    for name, value in (('SSL_CERT_FILE', file), ('SSL_CERT_DIR', directory)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    async with OpenAICompatibleProvider(base_url='https://localhost/v1', direct=True)._client():
        pass
    assert built == ([expected] if expected else [])


@pytest.mark.parametrize('provider_setting, url, recipient', [
    ('mistral', '', 'mistral'),
    ('openai_compatible', 'https://Model.Example.net/v1', 'openai_compatible:https://model.example.net'),
    ('openai_compatible', 'https://model.example.net:8443/other/v1/', 'openai_compatible:https://model.example.net:8443'),
    ('openai_compatible', 'http://localhost:11434/v1', 'openai_compatible:http://localhost:11434'),
    ('openai_compatible', 'http://[::1]:8080/v1', 'openai_compatible:http://[::1]:8080'),
    ('openai_compatible', 'https://model.example.net:443/v1', 'openai_compatible:https://model.example.net'),
    ('openai_compatible', 'http://model.example.net:80/v1', 'openai_compatible:http://model.example.net'),
    ('openai_compatible', 'http://model.example.net:443/v1', 'openai_compatible:http://model.example.net:443'),
    ('openai_compatible', '', 'openai_compatible:'),
    ('openai_compatible', 'http://[::1/v1', 'openai_compatible:'),
    ('openai_compatible', 'https://llm.test:65536/v1', 'openai_compatible:'),
])
def test_model_recipient_names_provider_scheme_host_and_port(monkeypatch, provider_setting, url, recipient):
    monkeypatch.setattr(llm_env, 'llm_provider', provider_setting)
    monkeypatch.setattr(llm_env, 'llm_base_url', url)
    monkeypatch.setattr(llm_env, 'llm_allow_insecure_http', True)
    monkeypatch.setattr(llm.mistral_env, 'mistral_base_url', None)
    assert llm.model_recipient() == recipient


@pytest.mark.parametrize('url', ['https://model.example.net/v1?x=1', 'https://model.example.net/v1#top',
                                 'https://user@model.example.net/v1', 'http://model.example.net/v1'])
def test_a_url_model_calls_refuse_names_no_recipient(monkeypatch, url):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', url)
    monkeypatch.setattr(llm_env, 'llm_allow_insecure_http', False)
    assert llm.model_recipient() == 'openai_compatible:'
    if url.startswith('http://'):
        # Once model calls accept it, it names its origin.
        monkeypatch.setattr(llm_env, 'llm_allow_insecure_http', True)
        assert llm.model_recipient() == 'openai_compatible:http://model.example.net'


@pytest.mark.parametrize('override, recipient', [
    (None, 'mistral'), ('', 'mistral'), ('https://api.mistral.ai', 'mistral'), ('https://API.mistral.ai/v1/', 'mistral'),
    ('https://gateway.example.net/v1', 'mistral:https://gateway.example.net'),
    ('http://api.mistral.ai', 'mistral:http://api.mistral.ai'), ('https://[::1', 'mistral:'),
])
def test_a_mistral_endpoint_override_is_its_own_recipient(monkeypatch, override, recipient):
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    monkeypatch.setattr(llm.mistral_env, 'mistral_base_url', override)
    assert llm.model_recipient() == recipient


async def test_remote_plaintext_fails_the_turn_before_any_request(store, server, monkeypatch, caplog):  # noqa: F811
    mistral = forbid_mistral(monkeypatch)
    monkeypatch.setattr(llm_env, 'llm_base_url', 'http://model.example.net/v1')
    with caplog.at_level(logging.INFO):
        events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'internal'
    assert 'LLMConfigurationError' in caplog.text
    assert server.requests == [] and not mistral.called


async def test_remote_plaintext_works_with_the_opt_in(server, monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_base_url', 'http://model.example.net/v1')
    monkeypatch.setattr(llm_env, 'llm_allow_insecure_http', True)
    server.answers.append(completion('{}'))
    assert await llm.chat_provider(Mock()).complete(model='test-model-a', messages=[]) == '{}'
    assert [str(r.url) for r in server.requests] == ['http://model.example.net/v1/chat/completions']


def test_the_opt_in_is_declared_empty_and_off_by_default():
    example = (Path(__file__).resolve().parents[3] / '.env.example').read_text().splitlines()
    assert 'LLM_ALLOW_INSECURE_HTTP=' in example
    assert type(llm_env)(_env_file=None, llm_allow_insecure_http='').llm_allow_insecure_http is False


# --- Model resolution ---------------------------------------------------------------------------

@pytest.mark.parametrize('field, resolve', [('mail_chat_model', llm.app_chat_model), ('mail_insight_model', llm.insight_model)])
def test_an_explicit_model_wins_even_when_it_equals_the_default(server, monkeypatch, field, resolve):
    default = MailEnv.model_fields[field].default
    fresh_mail_env(monkeypatch, **{field.upper(): default})
    assert resolve() == default


@pytest.mark.parametrize('field, resolve', [('mail_chat_model', llm.app_chat_model), ('mail_insight_model', llm.insight_model)])
def test_an_unset_or_blank_model_falls_back_to_the_configured_list(server, monkeypatch, field, resolve):
    fresh_mail_env(monkeypatch)
    assert resolve() == 'test-model-a'
    fresh_mail_env(monkeypatch, **{field.upper(): '  '})
    assert resolve() == 'test-model-a'


def test_mistral_always_uses_the_mail_setting(studio, monkeypatch):
    fresh_mail_env(monkeypatch)
    monkeypatch.setattr(llm_env, 'llm_chat_models', 'test-model-a')
    assert llm.app_chat_model() == MailEnv.model_fields['mail_chat_model'].default
    assert llm.insight_model() == MailEnv.model_fields['mail_insight_model'].default


async def test_a_turn_uses_the_explicit_default_chat_model(store, server, monkeypatch):  # noqa: F811
    default = MailEnv.model_fields['mail_chat_model'].default
    fresh_mail_env(monkeypatch, MAIL_CHAT_MODEL=default)
    server.answers.append(text_chunks('Antwort'))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    assert server.bodies[0]['model'] == default


# --- Chat turn ----------------------------------------------------------------------------------

async def test_chat_turn_with_a_tool_call_against_an_openai_compatible_server(store, server, monkeypatch, caplog):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers += [
        tool_call_chunks() + [finish('tool_calls'), {'choices': [], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1}}],
        [{'choices': [{'index': 0, 'delta': {'reasoning_content': 'synthetic-hidden-reasoning'}}]}] + text_chunks('Ant', 'wort'),
    ]
    with caplog.at_level(logging.DEBUG):
        events = [e async for e in agent.run_turn_events(conversation_id=None, text='Synthetische Bitte')]
    assert events[-1].event == 'done'
    assert ''.join(e.text for e in events if e.event == 'delta') == 'Antwort'
    assert any(e.event == 'suggestions' and e.items == ['Mails lesen'] for e in events)
    first, second = server.bodies
    assert [str(r.url) for r in server.requests] == ['https://llm.test/v1/chat/completions'] * 2
    assert all(r.headers['authorization'] == f'Bearer {API_KEY}' for r in server.requests)
    for body in (first, second):
        assert body['model'] == 'test-model-a' and body['stream'] is True and body['tools']
        assert 'tool_choice' not in body and 'reasoning_effort' not in body
    assert second['messages'][-2]['tool_calls'][0]['id'] == 'call_a'
    # The Mistral-only `name` field of a tool result is not sent to an OpenAI-compatible server.
    assert second['messages'][-1] == {'role': 'tool', 'tool_call_id': 'call_a',
                                      'content': second['messages'][-1]['content']}
    assert store.rows[-1].content == 'Antwort'
    assert 'synthetic-hidden-reasoning' not in store.rows[-1].content
    # Logs carry neither the prompt nor the key.
    assert API_KEY not in caplog.text and 'Synthetische Bitte' not in caplog.text


async def test_a_tool_name_streamed_in_fragments_is_joined(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers += [
        [{'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 0, 'id': 'call_a', 'type': 'function', 'function': {'name': 'suggest_', 'arguments': ''}}]}}]},
         {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'followups', 'arguments': '{"steps": '}}]}}]},
         # A server that repeats the whole name with a later delta must not double it.
         {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'function': {'name': 'suggest_followups', 'arguments': '[{"text": "Mails lesen", "tool": "search_messages"}]}'}}]}}]},
         finish('tool_calls')],
        text_chunks('Antwort'),
    ]
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Synthetische Bitte')]
    assert events[-1].event == 'done'
    assert any(e.event == 'suggestions' and e.items == ['Mails lesen'] for e in events)
    assert server.bodies[1]['messages'][-2]['tool_calls'][0]['function']['name'] == 'suggest_followups'


def assistant_rows(store):  # noqa: F811
    return [row for row in store.rows if row.role == 'assistant']


@pytest.mark.parametrize('answer', [
    Cut(text_chunks('Anfang', finished=False)),
    Cut(text_chunks('Anfang')),  # finished, but the connection drops before [DONE]
    text_chunks('Anfang', finished=False),  # [DONE] without a finish reason
])
async def test_a_cut_off_stream_ends_the_turn_as_unavailable_and_keeps_text_only_as_stopped(store, server, answer):  # noqa: F811
    server.answers.append(answer)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert not any(e.event == 'done' for e in events)
    (row,) = assistant_rows(store)
    assert row.content == 'Anfang' and row.stopped


@pytest.mark.parametrize('answer', [
    Cut(tool_call_chunks()),
    Cut(tool_call_chunks() + [finish('tool_calls')]),
    tool_call_chunks(),
    tool_call_chunks() + [finish('length')],
    tool_call_chunks() + [finish('content_filter')],
])
async def test_a_cut_off_stream_runs_no_pending_tool_call(store, server, monkeypatch, caplog, answer):  # noqa: F811
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(answer)
    with caplog.at_level(logging.INFO):
        events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert 'Chat model call failed: ChatProviderResponseError' in caplog.text
    assert not tool.called and len(server.requests) == 1
    assert not any(e.event in ('suggestions', 'done') for e in events)
    assert assistant_rows(store) == []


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
    monkeypatch.setattr(llm_env, 'llm_chat_models', 'mistral-small-2603')
    conversation = await store.create(model='mistral-small-2603')
    server.answers.append(text_chunks('Antwort'))
    snapshot = store.snapshot('voice-context')
    events = [e async for e in agent.run_turn_events(conversation_id=conversation.id, text='Hallo', voice_response=True,
                                                     live_voice_turn=True, resolved_context=(conversation, snapshot, None))]
    assert events[-1].event == 'done'
    assert 'reasoning_effort' not in server.bodies[0]


async def _value(value):
    return value


@pytest.mark.parametrize('status, code', [(401, 'model_server_access'), (403, 'model_server_access'), (429, 'model_unavailable'),
                                          (500, 'model_unavailable'), (503, 'model_unavailable')])
async def test_server_errors_name_the_model_failure_without_its_text(store, server, monkeypatch, caplog, status, code):  # noqa: F811
    server.answers.append(status)
    with caplog.at_level(logging.DEBUG):
        events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == code
    assert f'ChatProviderHTTPError status={status}' in caplog.text
    assert PROVIDER_TEXT not in caplog.text and API_KEY not in caplog.text


async def test_studio_access_refusal_keeps_the_mistral_code(store, studio, monkeypatch):  # noqa: F811
    error = ChatProviderHTTPError(401)
    monkeypatch.setattr(agent, 'mistral_client', lambda: FakeMistral(streams=[error]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_access'


@pytest.mark.parametrize('reason', ['length', 'content_filter', 'unknown_reason'])
async def test_an_unsuccessful_finish_keeps_text_only_as_stopped(store, server, reason):  # noqa: F811
    server.answers.append(text_chunks('Anfang', finished=False) + [finish(reason)])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert store.rows[-1].content == 'Anfang' and store.rows[-1].stopped


async def test_a_conversation_on_a_model_no_longer_configured_sends_nothing(store, server, caplog):  # noqa: F811
    conversation = await store.create(model='removed-model')
    with caplog.at_level(logging.WARNING):
        events = [e async for e in agent.run_turn_events(conversation_id=conversation.id, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unknown'
    assert server.requests == [] and 'removed-model' not in caplog.text


async def test_without_a_model_list_only_the_default_model_is_sent(store, server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(llm_env, 'llm_chat_models', '')
    pinned = await store.create(model='unlisted-model')
    events = [e async for e in agent.run_turn_events(conversation_id=pinned.id, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unknown' and server.requests == []
    default = await store.create(model=llm.app_chat_model())
    server.answers.append(text_chunks('Antwort'))
    events = [e async for e in agent.run_turn_events(conversation_id=default.id, text='Hallo')]
    assert events[-1].event == 'done' and server.bodies[0]['model'] == llm.app_chat_model()


async def test_the_operators_default_outside_the_list_still_works(store, server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent.mail_env, 'mail_chat_model', 'operator-model')
    monkeypatch.setattr(mail_env, '__pydantic_fields_set__', set(mail_env.model_fields_set) | {'mail_chat_model'})
    conversation = await store.create(model='operator-model')
    server.answers.append(text_chunks('Antwort'))
    events = [e async for e in agent.run_turn_events(conversation_id=conversation.id, text='Hallo')]
    assert events[-1].event == 'done' and server.bodies[0]['model'] == 'operator-model'


def sse(body):
    return httpx.MockTransport(lambda request: httpx.Response(200, content=body.encode(), headers={'content-type': 'text/event-stream'}))


async def test_sse_events_join_data_lines_and_split_only_on_cr_lf(monkeypatch):
    chunk = {'choices': [{'index': 0, 'delta': {'content': 'a\u2028b\u0085c'}}]}
    text = json.dumps(chunk, ensure_ascii=False)
    split = text.index('"delta"')
    body = (f'data: {text[:split]}\r\ndata: {text[split:]}\r\n\r\n'      # one event over two data lines
            ': a comment\n'
            f'data: {json.dumps(finish())}\r\r'
            'data: [DONE]\n\n')
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', sse(body))
    deltas = await collect(provider().stream({'model': 'test-model-a', 'messages': []}))
    assert ''.join(d.content or '' for d in deltas) == 'a\u2028b\u0085c'


async def test_one_leading_byte_order_mark_is_dropped(monkeypatch):
    body = '\ufeff' + ''.join(f'data: {json.dumps(chunk)}\n\n' for chunk in text_chunks('Antwort')) + 'data: [DONE]\n\n'
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', sse(body))
    deltas = await collect(provider().stream({'model': 'test-model-a', 'messages': []}))
    assert ''.join(d.content or '' for d in deltas) == 'Antwort'


async def test_an_error_inside_the_stream_is_a_model_failure(store, server):  # noqa: F811
    server.answers.append(text_chunks('Anfang', finished=False) + [{'error': {'message': PROVIDER_TEXT}}])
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


# --- Studio profile: exactly the SDK requests from before the seam ------------------------------

async def test_studio_chat_turn_sends_the_unchanged_sdk_requests(store, studio, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent.mail_env, 'mail_chat_max_tool_rounds', 2)
    fake = FakeMistral(streams=[[sdk_tool_chunk('suggest_followups', {'steps': [{'text': 'Mehr', 'tool': 'search_messages'}]})], ['Antwort']])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    transport = Mock(side_effect=AssertionError('no OpenAI-compatible request'))
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', httpx.MockTransport(transport))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    first, second = fake.requests
    # Before the seam: model, messages and tools in every round, tool_choice='none' in the last one.
    assert set(first) == {'model', 'messages', 'tools'}
    assert set(second) == {'model', 'messages', 'tools', 'tool_choice'} and second['tool_choice'] == 'none'
    assert first['model'] == second['model'] == mail_env.mail_chat_model
    assert first['tools'] == second['tools']
    assert not transport.called


async def test_studio_insight_and_extraction_send_the_unchanged_sdk_requests(studio, stored_insights, monkeypatch):
    payload = json.dumps({'points': [], 'deadline': None, 'needs_reply': False, 'followups': []})
    case = next(c for c in EXTRACTION_CASES if c['expected'] > 0)
    fake = FakeMistral(responses=[payload, json.dumps({'candidates': case['candidates']})])
    for module in (insights, ex):
        monkeypatch.setattr(module, 'mistral_client', lambda: fake)
    row = await insights.compute_insight(mail(), today=date(2026, 2, 1))
    assert row.model == mail_env.mail_insight_model
    await ex.extract(case['text'], ex.extraction_model())
    insight_request, extraction_request = fake.requests
    assert set(insight_request) == {'model', 'messages', 'response_format', 'max_tokens'}
    assert insight_request['max_tokens'] == 800
    assert insight_request['model'] == mail_env.mail_insight_model
    assert insight_request['response_format'] == {'type': 'json_object'}
    assert extraction_request == {'model': mail_env.mail_chat_model, 'max_tokens': 1800,
                                  'response_format': {'type': 'json_object'},
                                  'messages': [{'role': 'system', 'content': ex.SYSTEM}, {'role': 'user', 'content': case['text']}]}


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
    assert body['max_tokens'] == 800
    assert 'stream' not in body and 'tools' not in body


async def test_configured_insight_budget_rejects_a_truncated_answer(server, monkeypatch, fresh_json_mode):
    monkeypatch.setenv('MAIL_INSIGHT_MAX_TOKENS', '400')
    monkeypatch.setattr(insights, 'insight_env', InsightEnv(_env_file=None))
    store = AsyncMock()
    monkeypatch.setattr(insights.mail_insight, 'store_if_missing', store)
    answer = completion('{"points":[],"deadline":null,"needs_reply":false,"followups":[]}')
    answer['choices'][0]['finish_reason'] = 'length'
    server.answers.append(answer)

    with pytest.raises(insights.InsightError) as caught:
        await insights.compute_insight(mail(), today=date(2026, 2, 1))

    assert isinstance(caught.value.__cause__, ChatProviderResponseError)
    (body,) = server.bodies
    assert body['max_tokens'] == 400
    store.assert_not_awaited()


async def test_mail_summary_falls_back_to_its_own_schema(server, stored_insights, monkeypatch, fresh_json_mode):
    """LM Studio refuses json_object; the schema it then gets enforces the insight's shape and caps."""
    forbid_mistral(monkeypatch)
    server.answers += [400, completion(json.dumps({'points': ['Wichtig'], 'deadline': None,
                                                   'needs_reply': False, 'followups': []}))]
    row = await insights.compute_insight(mail(), today=date(2026, 2, 1))
    assert json.loads(row.points_json) == ['Wichtig']
    schema_format = server.bodies[1]['response_format']
    assert schema_format == {'type': 'json_schema', 'json_schema': insights.INSIGHT_SCHEMA}
    points = schema_format['json_schema']['schema']['properties']['points']
    assert points['maxItems'] == 3 and points['items']['maxLength'] == 200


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


async def test_preference_extraction_falls_back_to_its_own_schema(server, monkeypatch, fresh_json_mode):
    forbid_mistral(monkeypatch)
    case = next(c for c in EXTRACTION_CASES if c['expected'] > 0)
    server.answers += [400, completion(json.dumps({'candidates': case['candidates']}))]
    result = await ex.extract(case['text'], 'test-model-b', resend_allowed=allowed)
    assert len(result) == case['expected']
    assert server.bodies[1]['response_format'] == {'type': 'json_schema', 'json_schema': ex.EXTRACTION_SCHEMA}
    assert server.bodies[1]['response_format']['json_schema']['schema']['properties']['candidates']['maxItems'] == 3


async def test_preference_extraction_without_base_url_makes_no_request(server, monkeypatch):
    mistral = forbid_mistral(monkeypatch)
    monkeypatch.setattr(llm_env, 'llm_base_url', '')
    with pytest.raises(LLMConfigurationError):
        await ex.extract('Antworte künftig immer kurz.', 'test-model-a')
    assert server.requests == [] and not mistral.called


def load_eval_tool():
    spec = importlib.util.spec_from_file_location('preference_extraction_eval', EVAL_TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def scheduled_model(store, monkeypatch):  # noqa: F811
    """The model a chat turn without its own model hands to runtime extraction."""
    scheduled = Mock()
    monkeypatch.setattr('api.preferences.extraction.schedule', scheduled)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    return scheduled.call_args.args[2]


async def evaluated_models(monkeypatch):
    tool = load_eval_tool()
    models = []

    async def extract(text, model, **_):
        models.append(model)
        return []
    monkeypatch.setattr(tool, 'extract', extract)
    await tool.main(live=True)
    assert len(models) == len(EXTRACTION_CASES)
    return set(models)


@pytest.mark.parametrize('variables', [{}, {'MAIL_CHAT_MODEL': MailEnv.model_fields['mail_chat_model'].default},
                                       {'MAIL_CHAT_MODEL': 'test-model-b'}])
async def test_live_evaluation_and_runtime_extraction_resolve_the_same_model(store, server, monkeypatch, variables):  # noqa: F811
    fresh_mail_env(monkeypatch, **variables)
    server.answers.append(text_chunks('Antwort'))
    runtime = await scheduled_model(store, monkeypatch)
    assert await evaluated_models(monkeypatch) == {runtime}
    assert ex.extraction_model() == runtime == llm.app_chat_model()
    assert runtime == variables.get('MAIL_CHAT_MODEL', 'test-model-a')


@pytest.mark.parametrize('saved, expected', [('test-model-b', 'test-model-b'), ('gone-model', 'test-model-a'), (None, 'test-model-a')])
async def test_live_evaluation_uses_the_model_a_new_conversation_gets(server, monkeypatch, saved, expected):
    """A new conversation without its own model stores the saved default (or the app default when the
    saved one is gone); runtime extraction then runs on it, and so must the live evaluation."""
    fresh_mail_env(monkeypatch)
    monkeypatch.setattr(catalog.chat_model_settings, 'get', AsyncMock(return_value=Mock(default_model=saved)))
    resolve = AsyncMock(return_value=(None, None, None))
    monkeypatch.setattr(context_resolver.chat_context, 'resolve', resolve)
    await context_resolver.resolve_context(text='Hallo')
    assert resolve.call_args.kwargs['model'] == expected
    assert resolve.call_args.kwargs['preference_recipient'] == 'openai_compatible:https://llm.test'
    assert await evaluated_models(monkeypatch) == {expected}


async def test_live_evaluation_and_runtime_extraction_agree_in_studio(store, studio, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent, 'mistral_client', lambda: FakeMistral(streams=[['Antwort']]))
    runtime = await scheduled_model(store, monkeypatch)
    assert await evaluated_models(monkeypatch) == {runtime} == {mail_env.mail_chat_model}


def test_extraction_model_keeps_the_conversation_model(server):
    assert ex.extraction_model('test-model-b') == 'test-model-b'
    assert ex.extraction_model('') == ex.extraction_model(None) == 'test-model-a'


# --- Provider unit contracts --------------------------------------------------------------------

def provider():
    return OpenAICompatibleProvider(base_url='https://llm.test/v1', api_key=None)


async def collect(stream):
    return [delta async for delta in stream]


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


@pytest.mark.parametrize('reason', ['length', 'content_filter', 'function_call', None])
async def test_an_unsuccessful_completion_is_a_response_error(server, reason):
    answer = completion('{"candidates": []}')
    answer['choices'][0]['finish_reason'] = reason
    server.answers.append(answer)
    with pytest.raises(ChatProviderResponseError, match='unsuccessfully'):
        await provider().complete(model='test-model-a', messages=[])


@pytest.mark.parametrize('reason', ['stop', 'tool_calls'])
async def test_a_successful_stream_finish_is_complete(server, reason):
    server.answers.append(text_chunks('Antwort', finished=False) + [finish(reason)])
    deltas = await collect(provider().stream({'model': 'test-model-a', 'messages': []}))
    assert ''.join(d.content or '' for d in deltas) == 'Antwort'


@pytest.fixture
def fresh_json_mode(monkeypatch):
    from api.llm import openai_compatible
    monkeypatch.setattr(openai_compatible, '_JSON_SCHEMA_ONLY', set())


async def allowed():
    return True


async def test_json_mode_falls_back_to_an_object_schema_once_per_server_and_model(server, fresh_json_mode):
    server.answers += [400, completion('{"ok": true}'), completion('{"ok": true}'), completion('{"ok": true}')]
    guard = AsyncMock(return_value=True)
    assert await provider().complete(model='test-model-a', messages=[], json_object=True, resend_allowed=guard) == '{"ok": true}'
    assert [b['response_format']['type'] for b in server.bodies] == ['json_object', 'json_schema']
    assert server.bodies[1]['response_format']['json_schema']['schema'] == {'type': 'object'}
    guard.assert_awaited_once()
    # Remembered for this model on this server: the next call asks with the schema directly.
    await provider().complete(model='test-model-a', messages=[], json_object=True, resend_allowed=guard)
    assert server.bodies[2]['response_format']['type'] == 'json_schema'
    # Another model behind the same gateway starts with json_object again.
    await provider().complete(model='test-model-b', messages=[], json_object=True, resend_allowed=guard)
    assert server.bodies[3]['response_format']['type'] == 'json_object' and guard.await_count == 1


async def test_a_refused_remembered_schema_falls_back_to_json_object_and_is_forgotten(server, fresh_json_mode):
    from api.llm import openai_compatible
    openai_compatible._JSON_SCHEMA_ONLY.add((provider().url, 'test-model-a'))
    server.answers += [400, completion('{}'), completion('{}')]
    await provider().complete(model='test-model-a', messages=[], json_object=True, resend_allowed=allowed)
    await provider().complete(model='test-model-a', messages=[], json_object=True, resend_allowed=allowed)
    assert [b['response_format']['type'] for b in server.bodies] == ['json_schema', 'json_object', 'json_object']


@pytest.mark.parametrize('guard', [None, AsyncMock(return_value=False)])
async def test_json_mode_never_resends_without_a_live_grant(server, fresh_json_mode, guard):
    """The caller's data (a mail, a message) leaves a second time only after its grant is re-checked."""
    server.answers.append(400)
    with pytest.raises(ChatProviderHTTPError) as caught:
        await provider().complete(model='test-model-a', messages=[], json_object=True, resend_allowed=guard)
    assert caught.value.status_code == 400 and len(server.requests) == 1


@pytest.mark.parametrize('second', [400, 500])
async def test_json_mode_fallback_failures_carry_only_the_status(server, fresh_json_mode, second):
    server.answers += [400, second]
    with pytest.raises(ChatProviderHTTPError) as caught:
        await provider().complete(model='test-model-a', messages=[], json_object=True, resend_allowed=allowed)
    assert caught.value.status_code == second and PROVIDER_TEXT not in str(caught.value)
    assert len(server.requests) == 2


async def test_plain_completion_never_retries_a_400(server, fresh_json_mode):
    server.answers.append(400)
    with pytest.raises(ChatProviderHTTPError):
        await provider().complete(model='test-model-a', messages=[], resend_allowed=allowed)
    assert len(server.requests) == 1 and 'response_format' not in server.bodies[0]


async def test_insight_resend_rechecks_the_chat_grant(server, stored_insights, monkeypatch, fresh_json_mode):
    """A grant revoked while the first request ran stops the JSON-format fallback from resending the mail."""
    live = AsyncMock(side_effect=[True, False, False])
    monkeypatch.setattr(insights.chat_context, 'is_live', live)
    server.answers.append(400)
    with pytest.raises(insights.InsightError):
        await insights.compute_insight(mail(), today=date(2026, 2, 1), context_id='ctx-1')
    # Neither the format fallback nor the attempt without a token limit sends the mail again.
    assert len(server.requests) == 1 and live.await_count == 3


async def test_insight_retries_without_a_token_limit_after_a_400(server, stored_insights, monkeypatch, fresh_json_mode):
    """vLLM refuses a reservation that does not fit the model's remaining context (HTTP 400)."""
    live = AsyncMock(return_value=True)
    monkeypatch.setattr(insights.chat_context, 'is_live', live)
    server.answers += [400, 400, completion(json.dumps({'points': ['Kurz'], 'deadline': None,
                                                        'needs_reply': False, 'followups': []}))]
    row = await insights.compute_insight(mail(), today=date(2026, 2, 1), context_id='ctx-1')
    assert json.loads(row.points_json) == ['Kurz']
    assert [b.get('max_tokens') for b in server.bodies] == [800] * 2 + [None]
    # The grant is checked before every send of the mail.
    assert live.await_count == 3


async def test_the_token_limit_fallback_leaves_both_generation_attempts(server, stored_insights, monkeypatch,
                                                                          fresh_json_mode):
    """#278: after the capped request's 400, an invalid uncapped answer still gets a second generation."""
    live = AsyncMock(return_value=True)
    monkeypatch.setattr(insights.chat_context, 'is_live', live)
    server.answers += [400, 400, completion('{}'), completion(json.dumps(
        {'points': ['Kurz'], 'deadline': None, 'needs_reply': False, 'followups': []}))]
    row = await insights.compute_insight(mail(), today=date(2026, 2, 1), context_id='ctx-1')
    assert json.loads(row.points_json) == ['Kurz']
    assert [b.get('max_tokens') for b in server.bodies] == [800] * 2 + [None, None]
    # The grant is checked before every send of the mail.
    assert live.await_count == 4


async def test_two_invalid_generations_after_the_fallback_still_fail(server, stored_insights, monkeypatch,
                                                                     fresh_json_mode):
    monkeypatch.setattr(insights.chat_context, 'is_live', AsyncMock(return_value=True))
    server.answers += [400, 400, completion('{}'), completion('{}')]
    with pytest.raises(insights.InsightError):
        await insights.compute_insight(mail(), today=date(2026, 2, 1), context_id='ctx-1')
    assert len(server.requests) == 4


async def test_unreadable_completion_is_a_response_error(server):
    server.answers.append({'unexpected': True})
    with pytest.raises(ChatProviderResponseError):
        await provider().complete(model='test-model-a', messages=[])


async def test_stream_errors_carry_only_the_status(server):
    server.answers.append(429)
    with pytest.raises(ChatProviderHTTPError) as caught:
        await collect(provider().stream({'model': 'test-model-a', 'messages': [], 'tool_choice': 'none'}))
    assert caught.value.status_code == 429
    assert 'tool_choice' not in server.bodies[0]


async def test_a_complete_stream_may_end_with_a_usage_chunk(server):
    server.answers.append(text_chunks('Ant', 'wort') + [{'choices': [], 'usage': {'completion_tokens': 2}}])
    deltas = await collect(provider().stream({'model': 'test-model-a', 'messages': []}))
    assert ''.join(d.content or '' for d in deltas) == 'Antwort'


@pytest.mark.parametrize('answer, message', [
    (Cut(text_chunks('Anfang', finished=False)), r'before \[DONE\]'),
    (Cut(text_chunks('Anfang')), r'before \[DONE\]'),
    (Cut([]), r'before \[DONE\]'),
    (text_chunks('Anfang', finished=False), 'without a finish reason'),
    ([finish(), {'choices': [{'index': 0, 'delta': {'content': 'mehr'}}]}], 'without a finish reason'),
    ([], 'without a finish reason'),
    (text_chunks('Anfang', finished=False) + [finish('length')], 'finished unsuccessfully'),
    (text_chunks('Anfang', finished=False) + [finish('content_filter')], 'finished unsuccessfully'),
    (text_chunks('Anfang', finished=False) + [finish('function_call')], 'finished unsuccessfully'),
])
async def test_an_incomplete_stream_is_a_response_error(server, answer, message):
    server.answers.append(answer)
    with pytest.raises(ChatProviderResponseError, match=message) as caught:
        await collect(provider().stream({'model': 'test-model-a', 'messages': []}))
    assert 'Anfang' not in str(caught.value)


# --- Model catalogue ----------------------------------------------------------------------------

async def test_catalogue_lists_exactly_the_configured_models_without_prices(server, monkeypatch):
    mistral = forbid_mistral(monkeypatch)
    catalog.reset_cache()
    models = await catalog.list_chat_models()
    assert [m.id for m in models] == ['test-model-a', 'test-model-b']
    assert all(m.price is None and m.availability == 'available' and not m.recommended for m in models)
    # The chat and settings pickers offer only `general` models: configured ones must be selectable.
    assert all(m.group == 'general' for m in models)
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


async def test_a_default_outside_the_list_is_shown_but_never_selectable(server, monkeypatch):
    monkeypatch.setattr(catalog.mail_env, 'mail_chat_model', 'other-model')
    models = await catalog.list_chat_models()
    assert [(m.id, m.availability, m.is_default) for m in models] == [
        ('other-model', 'unlisted', True), ('test-model-a', 'available', False), ('test-model-b', 'available', False)]
    with pytest.raises(Exception) as caught:
        catalog.require_available_model('other-model', models)
    assert caught.value.status_code == 422


async def test_catalogue_without_configured_models_is_unverified(server, monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_chat_models', '')
    models = await catalog.list_chat_models()
    assert [m.availability for m in models] == ['unverified']


async def test_without_a_model_list_new_conversations_get_the_app_default(server, monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_chat_models', '')
    state = await catalog.default_model_state('saved-model')
    assert (state.default_model, state.effective_default_model, state.status) == ('saved-model', llm.app_chat_model(), 'unlisted')
    same = await catalog.default_model_state(llm.app_chat_model())
    assert same.effective_default_model == llm.app_chat_model()


# --- Review round 6: grant after credentials, redirects, transport logs, URL and chunk checks --------

def revoking_key(revoked):
    async def key():
        revoked.append(True)  # the grant ends while the secrets lookup runs
        return API_KEY
    return key


async def test_a_turn_revoked_during_the_key_lookup_sends_nothing(store, server, monkeypatch):  # noqa: F811
    revoked = []
    monkeypatch.setattr('env.llm.api_key', revoking_key(revoked))
    monkeypatch.setattr(agent.chat_context, 'is_live', AsyncMock(side_effect=lambda _id: not revoked))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'context_revoked'
    assert revoked and server.requests == []


async def test_an_insight_revoked_during_the_key_lookup_sends_nothing(server, stored_insights, monkeypatch):
    revoked = []
    monkeypatch.setattr('env.llm.api_key', revoking_key(revoked))
    monkeypatch.setattr(insights.chat_context, 'is_live', AsyncMock(side_effect=lambda _id: not revoked))
    with pytest.raises(insights.InsightContextRevoked):
        await insights.compute_insight(mail(), today=date(2026, 2, 1), context_id='ctx-1')
    assert revoked and server.requests == []


async def test_an_extraction_revoked_during_the_key_lookup_sends_nothing(server, monkeypatch):
    revoked = []
    monkeypatch.setattr('env.llm.api_key', revoking_key(revoked))
    with pytest.raises(ex.NoLongerAllowed):
        await ex.extract('Bitte antworte künftig kurz.', 'test-model-a', resend_allowed=AsyncMock(side_effect=lambda: not revoked))
    assert revoked and server.requests == []


def test_the_mistral_chat_client_follows_no_redirects():
    from api.mail.chat_client import mistral_client
    client = mistral_client()
    assert client.sdk_configuration.async_client.follow_redirects is False
    assert client.sdk_configuration.client.follow_redirects is False


async def test_model_requests_drop_transport_debug_records(monkeypatch):
    from api.llm import openai_compatible
    seen = []
    class Keep(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())
    handler = Keep(level=logging.DEBUG)
    loggers = [logging.getLogger(name) for name in ('httpcore.http11', 'httpx')]
    for logger in loggers:
        monkeypatch.setattr(logger, 'level', logging.DEBUG)
        logger.addHandler(handler)
    try:
        with openai_compatible._quiet_transport():
            loggers[0].debug('receive_response_headers set-cookie=synthetic-session')
            loggers[1].info('HTTP Request: POST https://llm.test/v1/chat/completions')
        loggers[0].debug('outside a model request')
    finally:
        for logger in loggers:
            logger.removeHandler(handler)
    assert seen == ['outside a model request']


async def test_transport_records_stay_quiet_when_each_read_runs_in_its_own_task(monkeypatch):
    """The chat route resumes the stream from a new task for every event (sse_frames)."""
    import asyncio
    from api.llm import openai_compatible
    wire = logging.getLogger('httpcore.http11')
    seen = []
    class Keep(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())
    handler = Keep(level=logging.DEBUG)
    monkeypatch.setattr(wire, 'level', logging.DEBUG)
    wire.addHandler(handler)
    chunks = text_chunks('An', 'twort')

    async def body():
        for chunk in chunks:
            wire.debug('receive_response_body set-cookie=synthetic-session')
            yield f'data: {json.dumps(chunk)}\n\n'.encode()
        wire.debug('receive_response_body set-cookie=synthetic-session')
        yield b'data: [DONE]\n\n'

    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', httpx.MockTransport(
        lambda request: httpx.Response(200, content=body(), headers={'content-type': 'text/event-stream'})))
    stream = provider().stream({'model': 'test-model-a', 'messages': []})
    texts = []
    try:
        while True:
            try:
                delta = await asyncio.ensure_future(anext(stream))
            except StopAsyncIteration:
                break
            texts.append(delta.content or '')
            # Between reads, in the consumer's own context, nothing stays suppressed.
            assert openai_compatible._IN_MODEL_REQUEST.get() is False
    finally:
        wire.removeHandler(handler)
    assert ''.join(texts) == 'Antwort'
    assert seen == []


@pytest.mark.parametrize('override', ['https://gateway.exa\nmple.net/v1', 'https://gateway.example.net/v\t1'])
def test_a_mistral_endpoint_with_control_characters_names_no_recipient(monkeypatch, override):
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    monkeypatch.setattr(llm.mistral_env, 'mistral_base_url', override)
    assert llm.model_recipient() == 'mistral:'


async def test_a_voice_turn_checks_the_voice_model_not_the_removed_text_model(store, server, monkeypatch):  # noqa: F811
    from api.mail.models_catalog import ChatModelOut
    models = [ChatModelOut(id='test-model-b', label='x', description='', is_default=False, resolved_id='test-model-b')]
    monkeypatch.setattr(agent.models_catalog, 'list_chat_models', Mock(side_effect=lambda *a, **k: _value(models)))
    conversation = await store.create(model='removed-model')
    server.answers.append(text_chunks('Antwort'))
    snapshot = store.snapshot('voice-context')
    events = [e async for e in agent.run_turn_events(conversation_id=conversation.id, text='Hallo', voice_response=True,
                                                     live_voice_turn=True, voice_model='test-model-b',
                                                     resolved_context=(conversation, snapshot, None))]
    assert events[-1].event == 'done' and server.bodies[0]['model'] == 'test-model-b'


async def test_a_voice_turn_without_a_listed_final_model_sends_nothing(store, server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent.models_catalog, 'list_chat_models', Mock(side_effect=lambda *a, **k: _value([])))
    conversation = await store.create(model='removed-model')
    snapshot = store.snapshot('voice-context')
    events = [e async for e in agent.run_turn_events(conversation_id=conversation.id, text='Hallo', voice_response=True,
                                                     live_voice_turn=True, voice_model='other-removed',
                                                     resolved_context=(conversation, snapshot, None))]
    assert events[-1].event == 'error' and events[-1].code == 'model_unknown' and server.requests == []


async def test_a_streamed_refusal_is_shown_as_the_answer(store, server):  # noqa: F811
    server.answers.append([{'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': None, 'refusal': 'Dazu kann ich nichts sagen.'}}]},
                           finish('stop')])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    assert store.rows[-1].content == 'Dazu kann ich nichts sagen.' and not store.rows[-1].stopped


@pytest.mark.parametrize('choice', [{'index': 0, 'delta': 'x'}, {'index': 0, 'delta': ['x']}, {'index': 0}])
async def test_a_malformed_delta_before_the_finish_fails_the_turn(store, server, choice):  # noqa: F811
    server.answers.append(text_chunks('Anfang', finished=False) + [{'choices': [choice]}] + [finish()])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert store.rows[-1].content == 'Anfang' and store.rows[-1].stopped


async def test_a_finishing_choice_may_carry_no_delta(server):
    server.answers.append(text_chunks('Antwort', finished=False) + [{'choices': [{'index': 0, 'finish_reason': 'stop'}]}])
    deltas = await collect(provider().stream({'model': 'test-model-a', 'messages': []}))
    assert ''.join(d.content or '' for d in deltas) == 'Antwort'


@pytest.mark.parametrize('url', ['https://model.exa\nmple.net/v1', 'https://model.example.net/v\t1', 'https://model.example.net/v1\x7f'])
def test_a_url_with_whitespace_or_control_characters_names_no_recipient(monkeypatch, url):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', url)
    assert llm.model_recipient() == 'openai_compatible:'
    with pytest.raises(LLMConfigurationError):
        llm.chat_provider(Mock())


@pytest.mark.parametrize('choices', [{'index': 0}, 'x', [None], ['x']])
async def test_malformed_choices_fail_the_stream(monkeypatch, choices):
    body = (f'data: {json.dumps(text_chunks("Anfang", finished=False)[0])}\n\n'
            f'data: {json.dumps({"choices": choices})}\n\n'
            f'data: {json.dumps(finish())}\n\ndata: [DONE]\n\n')
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', sse(body))
    with pytest.raises(ChatProviderResponseError):
        await collect(provider().stream({'model': 'test-model-a', 'messages': []}))


async def test_metadata_only_chunks_are_skipped(monkeypatch):
    body = (f'data: {json.dumps(text_chunks("Antwort", finished=False)[0])}\n\n'
            'data: {"choices": null, "usage": {"prompt_tokens": 1}}\n\n'
            'data: {"usage": {"prompt_tokens": 1}}\n\n'
            f'data: {json.dumps(finish())}\n\ndata: [DONE]\n\n')
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', sse(body))
    deltas = await collect(provider().stream({'model': 'test-model-a', 'messages': []}))
    assert ''.join(d.content or '' for d in deltas) == 'Antwort'


# --- Review round 8 ------------------------------------------------------------------------------

@pytest.mark.parametrize('arguments', [['{"query": "x"}'], 5, True])
async def test_tool_arguments_of_another_shape_fail_the_turn_without_running_the_tool(store, server, monkeypatch, arguments):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers.append([{'choices': [{'index': 0, 'delta': {'tool_calls': [
        {'index': 0, 'id': 'call_a', 'type': 'function', 'function': {'name': 'suggest_followups', 'arguments': arguments}}]}}]},
        finish('tool_calls')])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert not any(e.event == 'suggestions' for e in events) and len(server.requests) == 1


@pytest.mark.parametrize('chunks', [
    [{'choices': [{'index': 0, 'delta': {'content': 'Die ganze Antwort'}, 'finish_reason': 'length'}]}],
    text_chunks('Die ganze ', finished=False) + [{'choices': [{'index': 0, 'delta': {'content': 'Antwort'}, 'finish_reason': 'length'}]}],
])
async def test_text_in_a_failing_choice_is_kept_as_stopped(store, server, chunks):  # noqa: F811
    server.answers.append(chunks)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert store.rows[-1].content == 'Die ganze Antwort' and store.rows[-1].stopped


async def test_tool_calls_in_a_failing_choice_never_reach_the_agent(server):
    server.answers.append([{'choices': [{'index': 0, 'delta': {'content': 'Teil', 'tool_calls': [
        {'index': 0, 'id': 'call_a', 'function': {'name': 'suggest_followups', 'arguments': '{}'}}]}, 'finish_reason': 'length'}]}])
    deltas = []
    with pytest.raises(ChatProviderResponseError):
        async for delta in provider().stream({'model': 'test-model-a', 'messages': []}):
            deltas.append(delta)
    assert [(d.content, d.tool_calls) for d in deltas] == [('Teil', None)]


@pytest.mark.parametrize('url', ['https://192.0.2.999/v1', 'https://198.51.100.256:8443/v1'])
def test_a_host_httpx_refuses_names_no_recipient(monkeypatch, url):
    monkeypatch.setattr(llm_env, 'llm_provider', 'openai_compatible')
    monkeypatch.setattr(llm_env, 'llm_base_url', url)
    assert llm.model_recipient() == 'openai_compatible:'
    with pytest.raises(LLMConfigurationError) as caught:
        llm.chat_provider(Mock())
    assert '192.0.2' not in str(caught.value) and '198.51' not in str(caught.value)


def test_a_mistral_endpoint_httpx_refuses_names_no_recipient(monkeypatch):
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    monkeypatch.setattr(llm.mistral_env, 'mistral_base_url', 'https://192.0.2.999/v1')
    assert llm.model_recipient() == 'mistral:'


# --- Review round 9 ------------------------------------------------------------------------------

@pytest.mark.parametrize('calls', [{'index': 0, 'function': {'name': 'suggest_followups', 'arguments': '{}'}}, 'x', ['x'], [None]])
async def test_a_malformed_tool_call_container_fails_the_turn(store, server, monkeypatch, calls):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers.append([{'choices': [{'index': 0, 'delta': {'tool_calls': calls}}]}, finish('tool_calls')])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert not any(e.event == 'suggestions' for e in events) and len(server.requests) == 1


@pytest.mark.parametrize('override', ['https://gateway.example.net/v1\n', ' https://gateway.example.net/v1', 'https://gateway.example.net/v1\t'])
def test_a_mistral_endpoint_is_checked_unstripped(monkeypatch, override):
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    monkeypatch.setattr(llm.mistral_env, 'mistral_base_url', override)
    assert llm.model_recipient() == 'mistral:'


# --- Review round 10 -----------------------------------------------------------------------------

async def test_tool_results_reach_the_server_without_a_name(server):
    server.answers.append(text_chunks('Antwort'))
    messages = [{'role': 'user', 'content': 'Hallo'},
                {'role': 'tool', 'name': 'suggest_followups', 'tool_call_id': 'call_a', 'content': '{}'}]
    await collect(provider().stream({'model': 'test-model-a', 'messages': messages}))
    assert server.bodies[0]['messages'] == [messages[0], {'role': 'tool', 'tool_call_id': 'call_a', 'content': '{}'}]
    assert messages[1]['name'] == 'suggest_followups'  # the caller's list is left alone


async def test_two_calls_with_new_indices_and_no_ids_stay_apart(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers += [
        [{'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 0, 'function': {'name': 'suggest_followups', 'arguments': '{"steps": [{"text": "A", "tool": "search_messages"}]}'}}]}}]},
         {'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 1, 'function': {'name': 'suggest_followups', 'arguments': '{"steps": [{"text": "B", "tool": "search_messages"}]}'}}]}}]},
         finish('tool_calls')],
        text_chunks('Antwort'),
    ]
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    calls = server.bodies[1]['messages'][-3]['tool_calls']
    assert [json.loads(call['function']['arguments']) for call in calls] == [{'steps': [{'text': 'A', 'tool': 'search_messages'}]}, {'steps': [{'text': 'B', 'tool': 'search_messages'}]}]


@pytest.mark.parametrize('function', ['suggest_followups', ['x'], 3])
async def test_a_malformed_function_fails_the_stream(server, function):
    server.answers.append([{'choices': [{'index': 0, 'delta': {'tool_calls': [
        {'index': 0, 'id': 'call_a', 'function': function}]}}]}, finish('tool_calls')])
    with pytest.raises(ChatProviderResponseError):
        await collect(provider().stream({'model': 'test-model-a', 'messages': []}))


async def test_an_id_only_tool_call_fragment_is_read(server):
    server.answers.append([{'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'id': 'call_a'}]}}]},
                           finish('tool_calls')])
    deltas = await collect(provider().stream({'model': 'test-model-a', 'messages': []}))
    assert deltas[0].tool_calls[0].id == 'call_a' and deltas[0].tool_calls[0].function.name is None


async def test_text_content_parts_are_joined(server):
    server.answers.append([{'choices': [{'index': 0, 'delta': {'content': [
        {'type': 'text', 'text': 'Ant'}, {'type': 'text', 'text': 'wort'}]}}]}, finish()])
    deltas = await collect(provider().stream({'model': 'test-model-a', 'messages': []}))
    assert ''.join(d.content or '' for d in deltas) == 'Antwort'


@pytest.mark.parametrize('content', [3, {'text': 'x'}, [{'type': 'image_url', 'image_url': {}}], ['x'], [{'type': 'text', 'text': 3}]])
async def test_content_of_another_shape_fails_the_stream(server, content):
    server.answers.append([{'choices': [{'index': 0, 'delta': {'content': content}}]}, finish()])
    with pytest.raises(ChatProviderResponseError):
        await collect(provider().stream({'model': 'test-model-a', 'messages': []}))


async def test_an_event_closed_by_cr_cr_is_read_while_the_connection_stays_open(monkeypatch):
    forever = asyncio.Event()

    async def body():
        yield ('data: ' + json.dumps(text_chunks('Antwort')[0]) + '\r\r').encode()
        yield ('data: ' + json.dumps(finish()) + '\r').encode()
        yield b'\n\r\n'  # a CRLF split across chunks, then the blank line
        yield b'data: [DONE]\r\r'
        await forever.wait()  # the server keeps the connection open

    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, content=body(), headers={'content-type': 'text/event-stream'}))
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', transport)
    deltas = await asyncio.wait_for(collect(provider().stream({'model': 'test-model-a', 'messages': []})), 5)
    assert ''.join(d.content or '' for d in deltas) == 'Antwort'


def test_a_studio_worker_reads_the_key_with_its_service_account_token(monkeypatch, tmp_path):
    import env.llm
    token = tmp_path / 'token'
    token.write_text('test-only-sa-token\n')
    reads = []

    class Workspace:
        def read(self, names):
            reads.append(list(names))
            return {'llm_api_key': 'test-only-key'}

    def workspace(api_url, api_key):
        assert (api_url, api_key) == ('https://api.mistral.ai', 'test-only-sa-token')
        return Workspace()

    class NoKey:
        llm_api_key = None

    monkeypatch.setattr(env.llm, 'KeyEnv', NoKey)
    monkeypatch.setattr(env.llm._mistral_secrets, '_workspace', workspace)
    monkeypatch.delenv('MISTRAL_API_KEY', raising=False)
    monkeypatch.delenv('MISTRAL_BASE_URL', raising=False)
    monkeypatch.setenv('MISTRAL_SA_TOKEN_PATH', str(token))
    monkeypatch.setenv('MISTRAL_SECRETS_ENABLED', 'true')
    assert env.llm._lookup() == 'test-only-key'
    assert reads == [['llm_api_key']]
    # Not without the secrets source switched on, and never when a key is set.
    monkeypatch.setenv('MISTRAL_SECRETS_ENABLED', 'false')
    assert env.llm._lookup() is None
    monkeypatch.setenv('MISTRAL_SECRETS_ENABLED', 'true')
    monkeypatch.setenv('MISTRAL_API_KEY', 'test-only-app-key')
    assert env.llm._lookup() is None
    monkeypatch.delenv('MISTRAL_API_KEY')
    monkeypatch.setenv('MISTRAL_SA_TOKEN_PATH', str(tmp_path / 'not-mounted'))
    assert env.llm._lookup() is None
    assert len(reads) == 1


# --- Review round 11 -----------------------------------------------------------------------------

async def test_a_fragment_without_id_or_index_continues_the_last_call(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers += [
        [{'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 0, 'id': 'call_a', 'function': {'name': 'suggest_followups', 'arguments': '{"steps": [{"text": "A", "tool": "search_messages"}]}'}}]}}]},
         {'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 1, 'id': 'call_b', 'function': {'name': 'suggest_followups', 'arguments': '{"steps": '}}]}}]},
         {'choices': [{'index': 0, 'delta': {'tool_calls': [{'function': {'arguments': '[{"text": "B", "tool": "search_messages"}]}'}}]}}]},
         finish('tool_calls')],
        text_chunks('Antwort'),
    ]
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    calls = server.bodies[1]['messages'][-3]['tool_calls']
    assert [(call['id'], json.loads(call['function']['arguments'])) for call in calls] == [
        ('call_a', {'steps': [{'text': 'A', 'tool': 'search_messages'}]}), ('call_b', {'steps': [{'text': 'B', 'tool': 'search_messages'}]})]


def test_the_secrets_reader_follows_no_redirect(monkeypatch):
    """urllib would resend the bearer credential to the redirect target, even on another origin."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from env import _mistral_secrets

    seen = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get('Authorization'))
            self.send_response(200); self.end_headers(); self.wfile.write(b'{}')
        def log_message(self, *args):
            pass

    target = HTTPServer(('127.0.0.1', 0), Target)

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header('Location', f'http://127.0.0.1:{target.server_port}/v1/users/me')  # a fixed path, never the request's
            self.end_headers()
        def log_message(self, *args):
            pass

    origin = HTTPServer(('127.0.0.1', 0), Redirect)
    for name in ('http_proxy', 'HTTP_PROXY', 'https_proxy', 'HTTPS_PROXY', 'all_proxy', 'ALL_PROXY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (target, origin)]
    for thread in threads:
        thread.start()
    try:
        workspace = _mistral_secrets._Workspace(f'http://127.0.0.1:{origin.server_port}', 'test-only-sa-token')
        assert workspace.read(['llm_api_key']) == {}
        assert seen == []
    finally:
        for server in (target, origin):
            server.shutdown(); server.server_close()


# --- Review round 12 -----------------------------------------------------------------------------

def test_a_mistral_sdk_continuation_without_index_joins_the_last_call():
    """The SDK fills a missing index with 0; only an index the provider sent names a call."""
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    deltas = [
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'suggest_followups', 'arguments': '{"steps": [{"text": "A", "tool": "search_messages"}]}'}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'suggest_followups', 'arguments': '{"steps": '}}],
        [{'function': {'name': '', 'arguments': '[{"text": "B", "tool": "search_messages"}]}'}}],
    ]
    for delta in deltas:
        fragments = [ToolCall.model_validate(fragment) for fragment in delta]
        agent.merge_tool_call_fragments(calls, by_index, fragments)
    assert [(call['id'], json.loads(call['function']['arguments'])) for call in calls] == [
        ('call_a', {'steps': [{'text': 'A', 'tool': 'search_messages'}]}), ('call_b', {'steps': [{'text': 'B', 'tool': 'search_messages'}]})]


def test_mistral_sdk_calls_with_their_own_ids_stay_apart():
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'id': 'call_a', 'function': {'name': 'suggest_followups', 'arguments': {'steps': [{'text': 'A', 'tool': 'search_messages'}]}}}),
        ToolCall.model_validate({'id': 'call_b', 'function': {'name': 'suggest_followups', 'arguments': {'steps': [{'text': 'B', 'tool': 'search_messages'}]}}}),
    ])
    assert [json.loads(call['function']['arguments']) for call in calls] == [{'steps': [{'text': 'A', 'tool': 'search_messages'}]}, {'steps': [{'text': 'B', 'tool': 'search_messages'}]}]



# --- Review round 13 -----------------------------------------------------------------------------

def test_a_first_explicit_index_binds_to_the_one_pending_call():
    """Mistral SDK: a call with an id and no sent index, then its arguments at an explicit index 0."""
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    for fragment in [{'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}},
                     {'index': 0, 'function': {'name': '', 'arguments': '{"query": "Rechnung"}'}}]:
        agent.merge_tool_call_fragments(calls, by_index, [ToolCall.model_validate(fragment)])
    assert [(call['id'], call['function']['name'], json.loads(call['function']['arguments'])) for call in calls] == [
        ('call_a', 'search_messages', {'query': 'Rechnung'})]


def test_an_explicit_index_with_several_pending_calls_fails_the_round():
    """A second call opening while the first is still open already fails: neither the second nor a
    later index-only fragment could be assigned for certain."""
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    with pytest.raises(ChatProviderResponseError):
        agent.merge_tool_call_fragments(calls, by_index, [
            ToolCall.model_validate({'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}),
            ToolCall.model_validate({'id': 'call_b', 'function': {'name': 'search_messages', 'arguments': ''}})])


async def test_an_ambiguous_tool_fragment_fails_the_turn(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers.append([
        {'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'id': 'call_a', 'function': {'name': 'suggest_followups', 'arguments': ''}},
            {'id': 'call_b', 'function': {'name': 'suggest_followups', 'arguments': ''}}]}}]},
        {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': '{"steps": [{"text": "A", "tool": "search_messages"}]}'}}]}}]},
        finish('tool_calls')])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert not any(e.event == 'suggestions' for e in events) and len(server.requests) == 1



# --- Review round 14 -----------------------------------------------------------------------------

def test_complete_calls_in_one_delta_stay_apart():
    """A finished call without an index cannot be continued by a fragment with a new index."""
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'id': 'call_a', 'function': {'name': 'suggest_followups', 'arguments': '{"steps": [{"text": "A", "tool": "search_messages"}]}'}}),
        ToolCall.model_validate({'index': 1, 'function': {'name': 'suggest_followups', 'arguments': '{"steps": [{"text": "B", "tool": "search_messages"}]}'}})])
    assert [json.loads(call['function']['arguments']) for call in calls] == [{'steps': [{'text': 'A', 'tool': 'search_messages'}]}, {'steps': [{'text': 'B', 'tool': 'search_messages'}]}]
    assert calls[0]['id'] == 'call_a'



# --- Review round 15 -----------------------------------------------------------------------------

def test_a_new_index_in_the_same_delta_never_takes_over_an_open_call():
    """A new index while another call is open is ambiguous: the round fails instead of merging."""
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    with pytest.raises(ChatProviderResponseError):
        agent.merge_tool_call_fragments(calls, by_index, [
            ToolCall.model_validate({'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}),
            ToolCall.model_validate({'index': 1, 'function': {'name': 'search_messages', 'arguments': '{"query": "B"}'}})])
    assert [json.loads(call['function']['arguments'] or '{}') for call in calls] == [{}]



# --- Review round 16 -----------------------------------------------------------------------------

def test_an_anonymous_entry_never_continues_a_call_of_the_same_delta():
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': '{"query": "A"}'}}),
        ToolCall.model_validate({'function': {'name': 'search_messages', 'arguments': '{"query": "B"}'}})])
    assert [(call['id'], json.loads(call['function']['arguments'])) for call in calls] == [
        ('call_a', {'query': 'A'}), ('', {'query': 'B'})]


def test_an_indexed_entry_never_takes_a_call_the_same_delta_matched_by_id():
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}})])
    with pytest.raises(ChatProviderResponseError):  # a new call while call_a is open
        agent.merge_tool_call_fragments(calls, by_index, [
            ToolCall.model_validate({'id': 'call_a', 'function': {'name': '', 'arguments': '{"query": '}}),
            ToolCall.model_validate({'index': 1, 'function': {'name': 'search_messages', 'arguments': '{"query": "B"}'}})])


async def test_two_complete_entries_of_one_delta_both_run(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers += [
        [{'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'id': 'call_a', 'function': {'name': 'suggest_followups', 'arguments': '{"steps": [{"text": "A", "tool": "search_messages"}]}'}},
            {'function': {'name': 'suggest_followups', 'arguments': '{"steps": [{"text": "B", "tool": "search_messages"}]}'}}]}}]},
         finish('tool_calls')],
        text_chunks('Antwort'),
    ]
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    calls = server.bodies[1]['messages'][-3]['tool_calls']
    assert [json.loads(call['function']['arguments']) for call in calls] == [{'steps': [{'text': 'A', 'tool': 'search_messages'}]}, {'steps': [{'text': 'B', 'tool': 'search_messages'}]}]


# --- Review round 17 -----------------------------------------------------------------------------

def test_complete_anonymous_calls_after_a_finished_call_stay_apart():
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'function': {'name': 'search_messages', 'arguments': '{"query": "A"}'}})])
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'function': {'name': 'search_messages', 'arguments': '{"query": "B"}'}}),
        ToolCall.model_validate({'function': {'name': 'search_messages', 'arguments': '{"query": "C"}'}})])
    assert [json.loads(call['function']['arguments']) for call in calls] == [{'query': 'A'}, {'query': 'B'}, {'query': 'C'}]


def test_an_anonymous_fragment_still_continues_an_incomplete_call():
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'function': {'name': 'search_messages', 'arguments': '{"query": '}})])
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'function': {'name': '', 'arguments': '"A"}'}})])
    assert [json.loads(call['function']['arguments']) for call in calls] == [{'query': 'A'}]


# --- Review round 18 -----------------------------------------------------------------------------

def stream_answer(*deltas):
    """A tool-call stream: one chunk per list of tool-call entries, then the tool_calls finish."""
    return [{'choices': [{'index': 0, 'delta': {'tool_calls': entries}}]} for entries in deltas] + [finish('tool_calls')]


async def dispatched(monkeypatch, server, answer):
    """Run a turn whose first round streams ``answer``; return the turn's events and every executed
    call as (name, arguments)."""
    from api.mail.agent_tools import ToolOutcome
    ran = []

    async def execute(name, args, ctx):
        ran.append((name, args))
        return ToolOutcome(content='{}')

    monkeypatch.setattr(agent, 'execute_tool', execute)
    server.answers += [answer, text_chunks('Antwort')]
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    return events, ran


async def test_interleaved_calls_run_no_tool(store, server, monkeypatch):  # noqa: F811
    """Open A, complete B while A is open, resume A by index, then A's query anonymously: B starting
    while A is open already fails the round."""
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': '', 'arguments': ''}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'list_accounts', 'arguments': '{}'}}],
        [{'index': 0, 'function': {'name': 'search_messages'}}],
        [{'function': {'arguments': '{"query": "Rechnung"}'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_an_empty_argument_object_starts_a_call_that_takes_its_name_later(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'function': {'name': 'search_messages', 'arguments': '{"query": "Rechnung"}'}}],
        [{'function': {'arguments': {}}}],
        [{'function': {'name': 'list_accounts'}}]))
    assert events[-1].event == 'done'
    assert ran == [('search_messages', {'query': 'Rechnung'}), ('list_accounts', {})]


def test_an_empty_argument_object_counts_as_supplied():
    from mistralai.client.models import ToolCall
    calls, by_index = [], {}
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'function': {'name': 'search_messages', 'arguments': {'query': 'A'}}})])
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'function': {'name': '', 'arguments': {}}})])
    agent.merge_tool_call_fragments(calls, by_index, [
        ToolCall.model_validate({'function': {'name': 'list_accounts', 'arguments': ''}})])
    assert [(call['function']['name'], json.loads(call['function']['arguments'])) for call in calls] == [
        ('search_messages', {'query': 'A'}), ('list_accounts', {})]


@pytest.mark.parametrize('answer', [
    # A leftover fragment without a name: no call of the round may run.
    stream_answer([{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': '{}'}}],
                  [{'index': 1, 'function': {'arguments': '{"query": "Rechnung"}'}}]),
    # Two objects in one call.
    stream_answer([{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': '{}'}}],
                  [{'index': 0, 'function': {'arguments': '{"query": "Rechnung"}'}}]),
])
async def test_a_round_that_did_not_assemble_runs_no_tool(store, server, monkeypatch, answer):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(answer)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert len(server.requests) == 1 and not tool.called


class ReplayingServer(FakeServer):
    """A server in DeepSeek's default thinking mode: a request with tools needs every earlier
    assistant message's ``reasoning_content`` (HTTP 400 otherwise) unless thinking is turned off."""

    def handler(self, request):
        body = json.loads(request.content)
        thinking = body.get('thinking') != {'type': 'disabled'}
        if thinking and body.get('tools') and any(
                m.get('role') == 'assistant' and 'reasoning_content' not in m for m in body['messages']):
            self.requests.append(request)
            return httpx.Response(400, json={'error': {'message': PROVIDER_TEXT}})
        return super().handler(request)


@pytest.mark.parametrize('base_url, setting, sent', [
    ('https://api.deepseek.com/v1', None, True),
    ('https://API.DeepSeek.com/v1', None, True),
    ('https://llm.test/v1', 'disabled', True),
    ('https://llm.test/v1', None, False),
    ('https://api.deepseek.com/v1', 'server', False),
    ('https://api.deepseek.com/v1', 'template', False),
])
async def test_thinking_is_turned_off_where_a_tool_follow_up_needs_its_reasoning(store, server, monkeypatch, base_url, setting, sent):  # noqa: F811
    forbid_mistral(monkeypatch)
    fake = ReplayingServer()
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', httpx.MockTransport(fake.handler))
    monkeypatch.setattr(llm_env, 'llm_base_url', base_url)
    monkeypatch.setattr(llm_env, 'llm_thinking', setting)
    fake.answers += [
        [{'choices': [{'index': 0, 'delta': {'reasoning_content': 'synthetic-hidden-reasoning'}}]}]
        + tool_call_chunks() + [finish('tool_calls')],
        text_chunks('Antwort'),
    ]
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert all(('thinking' in body) == sent for body in fake.bodies)
    if sent:
        assert events[-1].event == 'done' and fake.bodies[1]['thinking'] == {'type': 'disabled'}
    else:
        # The documented failure where thinking stays on: the tool follow-up is refused.
        assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and len(fake.requests) == 2


async def test_a_completion_turns_thinking_off_as_well(server):
    server.answers.append(completion('{}'))
    await OpenAICompatibleProvider(base_url=BASE_URL, api_key=API_KEY, thinking_off={'thinking': {'type': 'disabled'}}).complete(
        model='test-model-a', messages=[{'role': 'user', 'content': 'Hallo'}])
    assert server.bodies[0]['thinking'] == {'type': 'disabled'}


# --- Review round 19 -----------------------------------------------------------------------------

def strictly_ordered(messages):
    """Whether every assistant tool call is followed directly by exactly its results."""
    for i, message in enumerate(messages):
        if message.get('tool_calls'):
            ids = [call['id'] for call in message['tool_calls']]
            following = messages[i + 1:i + 1 + len(ids)]
            if sorted(m.get('tool_call_id') or '' for m in following) != sorted(ids) or any(m['role'] != 'tool' for m in following):
                return False
    return True


async def test_a_turn_after_a_draft_proposal_keeps_tool_results_next_to_their_call(store, server, monkeypatch):  # noqa: F811
    """create_draft saves its proposal card before its tool result; the next turn must still send
    the result directly after the call."""
    from api.mail.agent_tools import ToolOutcome
    from db.models.chat_message import ChatMessage
    forbid_mistral(monkeypatch)

    async def execute(name, args, ctx):
        call_row = next(row for row in store.rows if row.tool_payload_json)
        card = ChatMessage(conversation_id=call_row.conversation_id, role='proposal', content='Entwurf an Beispiel', context_id=call_row.context_id)
        store.rows.append(card)
        return ToolOutcome(content='{"ok": true}')

    monkeypatch.setattr(agent, 'execute_tool', execute)
    server.answers += [
        stream_answer([{'index': 0, 'id': 'call_d', 'function': {'name': 'create_draft', 'arguments': '{"mode": "new"}'}}]),
        text_chunks('Entwurf liegt bereit'),
        text_chunks('Gern'),
    ]
    first = [e async for e in agent.run_turn_events(conversation_id=None, text='Schreib eine Mail')]
    assert first[-1].event == 'done'
    # The stored order really is call, card, result.
    roles = [row.role for row in store.rows]
    assert roles.index('proposal') < roles.index('tool')
    second = [e async for e in agent.run_turn_events(conversation_id=first[-1].conversation_id, text='Danke')]
    assert second[-1].event == 'done', second[-1]
    messages = server.bodies[2]['messages']
    assert strictly_ordered(messages)
    call = next(i for i, m in enumerate(messages) if m.get('tool_calls'))
    assert messages[call + 1]['tool_call_id'] == 'call_d'
    assert [m['content'] for m in messages[call + 2:call + 4]] == ['Entwurf an Beispiel', 'Entwurf liegt bereit']


def test_stored_history_with_a_card_between_call_and_result_is_reordered():
    from db.models.chat_message import ChatMessage
    calls = [{'id': id, 'type': 'function', 'function': {'name': 'create_draft', 'arguments': '{}'}} for id in ('a', 'b')]
    rows = [ChatMessage(conversation_id='c', role='user', content='Bitte'),
            ChatMessage(conversation_id='c', role='assistant', tool_payload_json=json.dumps(calls), content=''),
            ChatMessage(conversation_id='c', role='proposal', content='Karte A'),
            ChatMessage(conversation_id='c', role='tool', tool_name='create_draft', tool_payload_json=json.dumps({'tool_call_id': 'a'}), content='{}'),
            ChatMessage(conversation_id='c', role='proposal', content='Karte B'),
            ChatMessage(conversation_id='c', role='tool', tool_name='create_draft', tool_payload_json=json.dumps({'tool_call_id': 'b'}), content='{}'),
            ChatMessage(conversation_id='c', role='assistant', content='Fertig')]
    messages = agent._to_model_messages(rows)
    assert [(m['role'], m.get('tool_call_id') or m.get('content')) for m in messages[1:]] == [
        ('user', 'Bitte'), ('assistant', ''), ('tool', 'a'), ('tool', 'b'),
        ('assistant', 'Karte A'), ('assistant', 'Karte B'), ('assistant', 'Fertig')]


async def test_a_repeated_full_name_with_two_open_calls_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    """Two open calls: even a repeated full name cannot prove which one a fragment belongs to."""
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'function': {'name': 'search_messages', 'arguments': ''}},
         {'function': {'name': 'list_accounts', 'arguments': ''}}],
        [{'function': {'name': 'search_messages', 'arguments': '{"query": "Rechnung"}'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


@pytest.mark.parametrize('continuation', [
    {'function': {'arguments': '{"query": "Rechnung"}'}},  # two open calls, no name
    {'function': {'name': 'get_message', 'arguments': '{"id": "x"}'}},  # a name neither open call has
])
async def test_an_anonymous_fragment_with_several_open_calls_runs_no_tool(store, server, monkeypatch, continuation):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'function': {'name': 'search_messages', 'arguments': ''}},
         {'function': {'name': 'list_accounts', 'arguments': ''}}],
        [continuation]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and not tool.called


async def test_a_joined_name_that_names_no_tool_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'list_accounts', 'arguments': ''}}],
        [{'index': 0, 'function': {'name': 'search_messages', 'arguments': '{}'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and not tool.called


def test_a_workspace_secret_added_later_is_found_without_a_restart(monkeypatch):
    """Through the real workspace reader: an absent llm_api_key, created later, is read once the
    name list is older than its maximum age."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlsplit

    from env import _mistral_secrets

    secrets = {}

    class Workspace(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == '/v1/users/me':
                body = {'workspace': {'id': 'ws-test'}}
            elif url.path == '/v1/secrets/workspaces/ws-test':
                body = {'items': [{'name': name} for name in secrets], 'next_cursor': None}
            elif url.path == '/v1/secrets/values':
                refs = parse_qs(url.query)['names'][0].split(',')
                body = [{'name': ref, 'value': secrets[ref.removeprefix('secret:workspace:')]} for ref in refs]
            else:
                self.send_response(404); self.end_headers(); return
            data = json.dumps(body).encode()
            self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers()
            self.wfile.write(data)
        def log_message(self, *args):
            pass

    origin = HTTPServer(('127.0.0.1', 0), Workspace)
    for name in ('http_proxy', 'HTTP_PROXY', 'https_proxy', 'HTTPS_PROXY', 'all_proxy', 'ALL_PROXY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    thread = threading.Thread(target=origin.serve_forever, daemon=True)
    thread.start()
    try:
        workspace = _mistral_secrets._Workspace(f'http://127.0.0.1:{origin.server_port}', 'test-only-sa-token')
        assert workspace.read(['llm_api_key']) == {}
        secrets['llm_api_key'] = 'test-only-llm-key'
        assert workspace.read(['llm_api_key']) == {}  # the list is still fresh: no request per lookup
        monkeypatch.setattr(_mistral_secrets, '_NAMES_MAX_AGE_SECONDS', 0.0)
        assert workspace.read(['llm_api_key']) == {'llm_api_key': 'test-only-llm-key'}
    finally:
        origin.shutdown(); origin.server_close()


# --- Review round 20 -----------------------------------------------------------------------------

async def test_a_late_call_id_joins_the_call_whose_name_came_first(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'function': {'name': 'search_messages'}}],
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': '{"query": "Rechnung"}'}}]))
    assert events[-1].event == 'done'
    assert ran == [('search_messages', {'query': 'Rechnung'})]


@pytest.mark.parametrize('second', [
    # Two open calls without an id: a late id cannot tell which one it belongs to.
    [{'index': 0, 'id': 'call_x', 'function': {'arguments': '{"query": "Rechnung"}'}}],
    # An id and an index that name different calls.
    [{'index': 1, 'id': 'call_a', 'function': {'arguments': '"Rechnung"}'}}],
])
async def test_ambiguous_late_identifiers_run_no_tool(store, server, monkeypatch, second):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    first = ([{'function': {'name': 'search_messages', 'arguments': ''}},
              {'function': {'name': 'search_messages', 'arguments': ''}}] if second[0]['id'] == 'call_x' else
             [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': '{"query": '}},
              {'index': 1, 'id': 'call_b', 'function': {'name': 'search_messages', 'arguments': '{"query": '}}])
    server.answers.append(stream_answer(first, second))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and not tool.called


def test_overlapping_turns_keep_each_call_next_to_its_own_result():
    """Turn B saves a draft call and its card while turn A still waits for its result."""
    from db.models.chat_message import ChatMessage

    def call_row(context, call_id):
        payload = [{'id': call_id, 'type': 'function', 'function': {'name': 'create_draft', 'arguments': ''}}]
        return ChatMessage(conversation_id='c', role='assistant', tool_payload_json=json.dumps(payload), content='', context_id=context)

    def result_row(context, call_id):
        return ChatMessage(conversation_id='c', role='tool', tool_name='create_draft', context_id=context,
                           tool_payload_json=json.dumps({'tool_call_id': call_id}), content=f'{context}-ergebnis')

    rows = [call_row('ctx-a', 'call_1'), call_row('ctx-b', 'call_1'),
            ChatMessage(conversation_id='c', role='proposal', content='Karte B', context_id='ctx-b'),
            result_row('ctx-a', 'call_1'), result_row('ctx-b', 'call_1')]
    messages = agent._to_model_messages(rows)[1:]
    assert strictly_ordered(messages)
    assert [(m['role'], m.get('content')) for m in messages] == [
        ('assistant', ''), ('tool', 'ctx-a-ergebnis'), ('assistant', ''), ('tool', 'ctx-b-ergebnis'), ('assistant', 'Karte B')]
    # Empty stored arguments go out as an object.
    assert all(call['function']['arguments'] == '{}' for m in messages for call in m.get('tool_calls', []))


async def test_empty_arguments_are_sent_back_as_an_object(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'call_l', 'function': {'name': 'list_accounts', 'arguments': ''}}]))
    assert events[-1].event == 'done' and ran == [('list_accounts', {})]
    (call,) = server.bodies[1]['messages'][-2]['tool_calls']
    assert call['function']['arguments'] == '{}'
    # And when the stored conversation is replayed.
    server.answers.append(text_chunks('Gern'))
    again = [e async for e in agent.run_turn_events(conversation_id=events[-1].conversation_id, text='Danke')]
    assert again[-1].event == 'done'
    replayed = [c for m in server.bodies[2]['messages'] for c in m.get('tool_calls', [])]
    assert [c['function']['arguments'] for c in replayed] == ['{}']


def test_a_restored_workspace_secret_value_is_read_again(monkeypatch):
    """A listed llm_api_key whose value answers 404, then is restored under the same name."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlsplit

    from env import _mistral_secrets

    values = {}

    class Workspace(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == '/v1/users/me':
                body = {'workspace': {'id': 'ws-test'}}
            elif url.path == '/v1/secrets/workspaces/ws-test':
                body = {'items': [{'name': 'llm_api_key'}], 'next_cursor': None}
            elif url.path == '/v1/secrets/values' and values:
                refs = parse_qs(url.query)['names'][0].split(',')
                body = [{'name': ref, 'value': values[ref.removeprefix('secret:workspace:')]} for ref in refs]
            else:
                self.send_response(404); self.end_headers(); return
            data = json.dumps(body).encode()
            self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers()
            self.wfile.write(data)
        def log_message(self, *args):
            pass

    origin = HTTPServer(('127.0.0.1', 0), Workspace)
    for name in ('http_proxy', 'HTTP_PROXY', 'https_proxy', 'HTTPS_PROXY', 'all_proxy', 'ALL_PROXY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    thread = threading.Thread(target=origin.serve_forever, daemon=True)
    thread.start()
    try:
        workspace = _mistral_secrets._Workspace(f'http://127.0.0.1:{origin.server_port}', 'test-only-sa-token')
        assert workspace.read(['llm_api_key']) == {}
        values['llm_api_key'] = 'test-only-llm-key'
        assert workspace.read(['llm_api_key']) == {}  # skipped for a while: no request per lookup
        monkeypatch.setattr(_mistral_secrets, '_NAMES_MAX_AGE_SECONDS', 0.0)
        assert workspace.read(['llm_api_key']) == {'llm_api_key': 'test-only-llm-key'}
    finally:
        origin.shutdown(); origin.server_close()


def test_an_id_and_an_index_naming_different_calls_fail_the_round():
    calls, by_index = [], {}
    agent.merge_tool_call_fragments(calls, by_index, [ToolCallFragment(0, 'call_a', 'search_messages', '{"query": "A"}')])
    agent.merge_tool_call_fragments(calls, by_index, [ToolCallFragment(1, 'call_b', 'search_messages', '{"query": ')])
    with pytest.raises(ChatProviderResponseError):
        agent.merge_tool_call_fragments(calls, by_index, [ToolCallFragment(1, 'call_a', None, '"B"}')])


def ToolCallFragment(index, call_id, name, arguments):
    from types import SimpleNamespace
    return SimpleNamespace(index=index, id=call_id, function=SimpleNamespace(name=name, arguments=arguments))


# --- Review round 21 -----------------------------------------------------------------------------

@pytest.mark.parametrize('deltas', [
    [[{'index': 0, 'id': 'a', 'function': {'name': 'search_messages', 'arguments': ''}}],
     [{'index': 0, 'id': 'b', 'function': {'name': 'list_accounts', 'arguments': ''}}],
     [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}]],
    # The second call and the index-only fragment in one delta.
    [[{'index': 0, 'id': 'a', 'function': {'name': 'search_messages', 'arguments': ''}}],
     [{'index': 0, 'id': 'b', 'function': {'name': 'list_accounts', 'arguments': ''}},
      {'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}]],
])
async def test_an_index_only_fragment_for_a_reused_index_runs_no_tool(store, server, monkeypatch, deltas):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(*deltas))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert tool.call_count == 0


async def test_a_reused_index_after_finished_calls_still_works(store, server, monkeypatch):  # noqa: F811
    """A server that sends index 0 for every call, each complete before the next."""
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'a', 'function': {'name': 'search_messages', 'arguments': '{"query": '}}],
        [{'index': 0, 'function': {'arguments': '"Rechnung"}'}}],
        [{'index': 0, 'id': 'b', 'function': {'name': 'list_accounts', 'arguments': ''}}],
        [{'index': 0, 'function': {'arguments': '{}'}}]))
    assert events[-1].event == 'done'
    assert ran == [('search_messages', {'query': 'Rechnung'}), ('list_accounts', {})]


# --- Review round 23 -----------------------------------------------------------------------------

async def test_late_ids_on_a_reused_index_with_another_open_call_run_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'function': {'name': 'list_accounts', 'arguments': ''}},
         {'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 0, 'id': 'call_x', 'function': {'arguments': '{"query": "invoice"}'}},
         {'index': 0, 'id': 'call_y', 'function': {'arguments': '{}'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert tool.call_count == 0


async def test_a_late_id_on_the_only_open_call_still_works(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 0, 'id': 'call_x', 'function': {'arguments': '{"query": "invoice"}'}}]))
    assert events[-1].event == 'done' and ran == [('search_messages', {'query': 'invoice'})]


@pytest.mark.parametrize('reason', ['length', 'model_length', 'error'])
async def test_a_mistral_stream_cut_off_runs_no_pending_tool(store, monkeypatch, reason):  # noqa: F811
    from types import SimpleNamespace as NS
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)

    def event(name, finish=None):
        call = NS(id='call_a', index=0, function=NS(name=name, arguments=''), type='function')
        return NS(data=NS(choices=[NS(delta=NS(content=None, tool_calls=[call]), finish_reason=finish)]))

    fake = FakeMistral(streams=[[event('search_'), event('messages', reason)]])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert tool.call_count == 0


async def test_mistral_keeps_the_text_of_a_cut_off_choice_as_stopped(store, monkeypatch):  # noqa: F811
    from types import SimpleNamespace as NS
    fake = FakeMistral(streams=[[NS(data=NS(choices=[NS(delta=NS(content='Anfang', tool_calls=None), finish_reason='length')]))]])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert ''.join(e.text for e in events if e.event == 'delta') == 'Anfang'
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable'
    assert store.rows[-1].content == 'Anfang' and store.rows[-1].stopped


# --- Review round 24 -----------------------------------------------------------------------------

async def test_an_index_only_filter_before_the_other_call_gets_its_index_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts', 'arguments': ''}},
         {'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'index': 0, 'id': 'b', 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_mistral_stream_ending_without_a_finish_reason_runs_no_tool(store, monkeypatch):  # noqa: F811
    from types import SimpleNamespace as NS

    from support.fake_mistral import Unfinished
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    call = NS(id='call_a', index=0, function=NS(name='search_messages', arguments=''), type='function')
    fake = FakeMistral(streams=[Unfinished([NS(data=NS(choices=[NS(delta=NS(content=None, tool_calls=[call]), finish_reason=None)]))])])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


@pytest.mark.parametrize('reason', ['error', 'length', None])
async def test_an_unsuccessful_mistral_completion_returns_no_content(reason):
    from types import SimpleNamespace as NS
    insight = '{"summary": "synthetic", "needs_reply": false}'
    fake = FakeMistral(responses=[NS(choices=[NS(message=NS(content=insight, tool_calls=None), finish_reason=reason)])])
    with pytest.raises(ChatProviderResponseError):
        await MistralChatProvider(fake).complete(model='mistral-small-latest', messages=[], json_object=True)


async def test_an_unsuccessful_mistral_completion_stores_no_insight(studio, monkeypatch):
    from types import SimpleNamespace as NS
    payload = json.dumps({'points': [], 'deadline': None, 'needs_reply': False, 'followups': []})
    fake = FakeMistral(responses=[NS(choices=[NS(message=NS(content=payload, tool_calls=None), finish_reason='error')])])
    monkeypatch.setattr(insights, 'mistral_client', lambda: fake)
    stored = AsyncMock(side_effect=AssertionError('no insight may be stored'))
    monkeypatch.setattr(insights.mail_insight, 'store_if_missing', stored)
    with pytest.raises(insights.InsightError):
        await insights.compute_insight(mail(), today=date(2026, 2, 1))
    assert stored.call_count == 0


# --- Review round 25 -----------------------------------------------------------------------------

async def test_a_late_id_for_a_complete_search_adds_no_second_search(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}],
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}]))
    assert events[-1].event == 'done'
    assert ran == [('search_messages', {'query': 'invoice'})]


async def test_a_late_id_with_two_idless_calls_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}],
        [{'function': {'name': 'search_messages', 'arguments': '{"query": "offer"}'}}],
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_another_choice_in_the_stream_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append([
        {'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}]}}]},
        {'choices': [{'index': 1, 'delta': {}, 'finish_reason': 'stop'},
                     {'index': 0, 'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': '{"query": "x"}'}}]},
                      'finish_reason': 'length'}]}])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_another_mistral_choice_runs_no_tool(store, monkeypatch):  # noqa: F811
    from types import SimpleNamespace as NS
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    call = NS(id='call_a', index=0, function=NS(name='search_messages', arguments=''), type='function')
    query = NS(id='call_a', index=0, function=NS(name='', arguments='{"query": "x"}'), type='function')
    fake = FakeMistral(streams=[[
        NS(data=NS(choices=[NS(index=0, delta=NS(content=None, tool_calls=[call]), finish_reason=None)])),
        NS(data=NS(choices=[NS(index=1, delta=NS(content=None, tool_calls=None), finish_reason='stop'),
                            NS(index=0, delta=NS(content=None, tool_calls=[query]), finish_reason='length')])),
    ]])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    monkeypatch.setattr(llm_env, 'llm_provider', 'mistral')
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


# --- Review round 26 -----------------------------------------------------------------------------

async def test_a_late_id_never_binds_to_a_call_holding_another_index(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'index': 1, 'id': 'b', 'function': {'name': 'list_accounts', 'arguments': '{}'}}],
        [{'index': 0, 'id': 'a', 'function': {'name': 'search_messages'}}]))
    assert ('search_messages', {}) not in ran
    if events[-1].event == 'done':
        assert sorted(ran) == [('list_accounts', {}), ('search_messages', {'query': 'invoice'})]
    else:
        assert events[-1].code == 'model_unavailable' and ran == []


async def test_a_late_index_for_a_complete_search_adds_no_second_search(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}],
        [{'index': 0, 'function': {'name': 'search_messages'}}]))
    assert events[-1].event == 'done' and ran == [('search_messages', {'query': 'invoice'})]


# --- Review round 27 -----------------------------------------------------------------------------

async def test_an_anonymous_name_with_two_nameless_calls_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'function': {'arguments': '{"query": "invoice"}'}}, {'function': {'arguments': '{}'}}],
        [{'function': {'name': 'search_messages'}}],
        [{'id': 'a'}],
        [{'function': {'name': 'list_accounts'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_stored_tool_ids_from_another_provider_reach_mistral_in_its_format(store, studio, monkeypatch):  # noqa: F811
    """A tool exchange stored with an OpenAI-style id is replayed to Mistral with a valid id."""
    fake = FakeMistral(streams=[[sdk_tool_chunk('list_accounts', {}, id='call_0123456789abcdef')], ['Keine Konten'], ['Gern']])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    first = [e async for e in agent.run_turn_events(conversation_id=None, text='Konten?')]
    assert first[-1].event == 'done'
    stored = [row for row in store.rows if row.tool_payload_json and row.role == 'assistant']
    assert json.loads(stored[0].tool_payload_json)[0]['id'] == 'call_0123456789abcdef'
    second = [e async for e in agent.run_turn_events(conversation_id=first[-1].conversation_id, text='Danke')]
    assert second[-1].event == 'done'
    for request in fake.requests[1:]:
        messages = request['messages']
        (sent,) = [c['id'] for m in messages for c in m.get('tool_calls', [])]
        (result,) = [m['tool_call_id'] for m in messages if m['role'] == 'tool']
        assert sent == result and re.fullmatch('[A-Za-z0-9]{9}', sent)


def test_mistral_tool_ids_keep_valid_ids_and_the_callers_messages():
    from api.llm.mistral import mistral_tool_ids
    messages = [{'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'abcDEF123'}, {'id': 'call_x'}, {'id': 'call_y'}]},
                {'role': 'tool', 'tool_call_id': 'abcDEF123', 'content': '{}'},
                {'role': 'tool', 'tool_call_id': 'call_x', 'content': '{}'},
                {'role': 'tool', 'tool_call_id': 'call_y', 'content': '{}'}]
    mapped = mistral_tool_ids(messages)
    ids = [c['id'] for c in mapped[0]['tool_calls']]
    assert ids[0] == 'abcDEF123' and len(set(ids)) == 3
    assert [m['tool_call_id'] for m in mapped[1:]] == ids
    assert messages[0]['tool_calls'][1]['id'] == 'call_x'  # the caller's list is left alone


@pytest.mark.parametrize('base_url, setting, field', [
    ('https://api.openai.com/v1', None, 'max_completion_tokens'),
    ('https://x.openai.azure.com/openai/v1', None, 'max_completion_tokens'),
    (BASE_URL, None, 'max_tokens'),
    (BASE_URL, 'max_completion_tokens', 'max_completion_tokens'),
    ('https://x.openai.azure.com/openai/v1', 'max_tokens', 'max_tokens'),
])
async def test_the_token_limit_uses_the_field_the_server_takes(server, monkeypatch, base_url, setting, field):
    monkeypatch.setattr(llm_env, 'llm_base_url', base_url)
    monkeypatch.setattr(llm_env, 'llm_max_tokens_field', setting)
    server.answers.append(completion('{}'))
    await llm.chat_provider().complete(
        model='test-model-a', messages=[{'role': 'user', 'content': 'Hallo'}], max_tokens=1800)
    body = server.bodies[0]
    assert body[field] == 1800 and set(body) & {'max_tokens', 'max_completion_tokens'} == {field}


# --- Review round 28 -----------------------------------------------------------------------------

async def test_an_anonymous_name_never_moves_a_filter_to_another_call(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'function': {'arguments': '{"query": "invoice"}'}}, {'id': 'b'}],
        [{'function': {'name': 'search_messages'}}],
        [{'id': 'b', 'function': {'arguments': '{}'}}],
        [{'function': {'name': 'list_accounts'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_an_anonymous_repeat_of_a_complete_calls_name_adds_no_call(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}],
        [{'function': {'name': 'search_messages'}}]))
    assert events[-1].event == 'done' and ran == [('search_messages', {'query': 'invoice'})]


def filter_annotation():
    return {'choices': [{'index': 0, 'finish_reason': None,
                         'content_filter_results': {'hate': {'filtered': False, 'severity': 'safe'}},
                         'content_filter_offsets': {'check_offset': 0, 'start_offset': 0, 'end_offset': 7}}]}


async def test_a_filter_annotation_after_the_finish_keeps_the_answer(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers.append([filter_annotation()] + text_chunks('Antwort') + [filter_annotation()])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    assert ''.join(e.text for e in events if e.event == 'delta') == 'Antwort'


async def test_an_explicit_content_filter_finish_still_fails(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers.append(text_chunks('Ant', finished=False) + [finish('content_filter'), filter_annotation()])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error'


# --- Review round 29 -----------------------------------------------------------------------------

@pytest.mark.parametrize('entries', [
    [{'id': 'b', 'function': {'name': 'list_accounts'}},
     {'index': 0, 'id': 'a', 'function': {'name': 'search_messages'}}],
    [{'index': 0, 'id': 'a', 'function': {'name': 'search_messages'}},
     {'id': 'b', 'function': {'name': 'list_accounts'}}],
])
async def test_a_late_id_never_takes_a_call_that_holds_an_index(store, server, monkeypatch, entries):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}], entries))
    assert ('search_messages', {}) not in ran
    if events[-1].event == 'done':
        assert sorted(ran) == [('list_accounts', {}), ('search_messages', {'query': 'invoice'})]
    else:
        assert events[-1].code == 'model_unavailable' and ran == []


async def test_a_thought_signature_goes_back_with_its_call_in_the_same_turn(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    signature = {'google': {'thought_signature': 'synthetic-signature'}}
    events, ran = await dispatched(monkeypatch, server, [
        {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'id': 'callA1234', 'type': 'function',
            'function': {'name': 'list_accounts', 'arguments': '{}'}, 'extra_content': signature}]}}]},
        finish('tool_calls')])
    assert events[-1].event == 'done' and ran == [('list_accounts', {})]
    (sent,) = [c for m in server.bodies[1]['messages'] if m['role'] == 'assistant' for c in m.get('tool_calls') or []]
    assert sent['extra_content'] == signature
    stored = [row for row in store.rows if row.role == 'assistant' and row.tool_payload_json]
    assert 'extra_content' not in json.loads(stored[0].tool_payload_json)[0]


# --- Review round 30 -----------------------------------------------------------------------------

async def test_a_late_id_beside_a_complete_indexed_call_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}],
        [{'id': 'a', 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


SIGNATURE_BLOCK = {'type': 'reasoning.encrypted', 'id': 'callA1234', 'format': 'google-gemini-v1', 'index': 0,
                   'data': 'synthetic-encrypted'}


class SignatureGateway(FakeServer):
    """A gateway that refuses a tool follow-up whose assistant round lacks the reasoning blocks."""

    def handler(self, request):
        body = json.loads(request.content)
        rounds = [m for m in body['messages'] if m.get('role') == 'assistant' and m.get('tool_calls')]
        if rounds and rounds[-1].get('reasoning_details') != [SIGNATURE_BLOCK]:
            self.requests.append(request)
            return httpx.Response(400, json={'error': {'message': PROVIDER_TEXT}})
        return super().handler(request)


async def test_openrouter_reasoning_blocks_go_back_with_the_tool_round(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    gateway = SignatureGateway()
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', httpx.MockTransport(gateway.handler))
    first, rest = dict(SIGNATURE_BLOCK, data='synthetic-'), {'type': 'reasoning.encrypted', 'index': 0, 'data': 'encrypted'}
    events, ran = await dispatched(monkeypatch, gateway, [
        {'choices': [{'index': 0, 'delta': {'reasoning_details': [first]}}]},
        {'choices': [{'index': 0, 'delta': {'reasoning_details': [rest], 'tool_calls': [{'index': 0, 'id': 'callA1234',
            'type': 'function', 'function': {'name': 'list_accounts', 'arguments': '{}'}}]}}]},
        finish('tool_calls')])
    assert events[-1].event == 'done' and ran == [('list_accounts', {})] and len(gateway.requests) == 2
    assert not any('synthetic' in (row.tool_payload_json or '') + (row.content or '') for row in store.rows)


# --- Review round 31 -----------------------------------------------------------------------------

async def test_a_contradicting_id_on_an_inferred_index_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'id': 'a', 'function': {'name': 'list_accounts'}}],
        [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'index': 0, 'id': 'b', 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_trailing_json_whitespace_keeps_a_complete_call(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'callA1234', 'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}],
        [{'index': 0, 'function': {'arguments': ' '}}]))
    assert events[-1].event == 'done' and ran == [('search_messages', {'query': 'invoice'})]


def sent_round(server):
    (message,) = [m for m in server.bodies[1]['messages'] if m['role'] == 'assistant' and m.get('tool_calls')]
    return message


def list_accounts_round(**delta):
    return [{'choices': [{'index': 0, 'delta': {**delta, 'tool_calls': [{'index': 0, 'id': 'callA1234', 'type': 'function',
             'function': {'name': 'list_accounts', 'arguments': '{}'}}]}}]}, finish('tool_calls')]


async def test_an_empty_reasoning_details_list_goes_back(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, _ = await dispatched(monkeypatch, server, list_accounts_round(reasoning_details=[]))
    assert events[-1].event == 'done' and sent_round(server)['reasoning_details'] == []


async def test_no_reasoning_details_field_is_invented(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, _ = await dispatched(monkeypatch, server, list_accounts_round())
    assert events[-1].event == 'done' and 'reasoning_details' not in sent_round(server)


async def test_separately_identified_reasoning_blocks_stay_separate(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    blocks = [{'type': 'reasoning.encrypted', 'index': 0, 'id': 'rs_1', 'data': 'A'},
              {'type': 'reasoning.encrypted', 'index': 0, 'id': 'rs_2', 'data': 'B'}]
    events, _ = await dispatched(monkeypatch, server, [
        {'choices': [{'index': 0, 'delta': {'reasoning_details': [blocks[0]]}}]},
        *list_accounts_round(reasoning_details=[blocks[1]])])
    assert events[-1].event == 'done' and sent_round(server)['reasoning_details'] == blocks


async def test_a_tool_round_without_text_sends_null_content(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, _ = await dispatched(monkeypatch, server, list_accounts_round())
    assert events[-1].event == 'done' and sent_round(server)['content'] is None
    server.answers.append(text_chunks('Gern'))
    again = [e async for e in agent.run_turn_events(conversation_id=events[-1].conversation_id, text='Danke')]
    assert again[-1].event == 'done'
    replayed = [m for m in server.bodies[-1]['messages'] if m['role'] == 'assistant' and m.get('tool_calls')]
    assert replayed and all(m['content'] is None for m in replayed)


# --- Review round 32 -----------------------------------------------------------------------------

async def test_a_reused_index_never_doubles_an_unidentified_search(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts', 'arguments': '{}'}}],
        [{'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}],
        [{'index': 0, 'id': 'b', 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


@pytest.mark.parametrize('base_url', ['https://api.moonshot.ai/v1', 'https://api.moonshot.cn/v1'])
async def test_moonshot_gets_thinking_off_so_the_tool_follow_up_is_accepted(store, server, monkeypatch, base_url):  # noqa: F811
    forbid_mistral(monkeypatch)
    fake = ReplayingServer()
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', httpx.MockTransport(fake.handler))
    monkeypatch.setattr(llm_env, 'llm_base_url', base_url)
    fake.answers += [
        [{'choices': [{'index': 0, 'delta': {'reasoning_content': 'synthetic-hidden-reasoning'}}]}]
        + tool_call_chunks() + [finish('tool_calls')],
        text_chunks('Antwort'),
    ]
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done' and len(fake.bodies) == 2
    assert all(body['thinking'] == {'type': 'disabled'} for body in fake.bodies)


async def test_moonshot_keeps_the_operators_thinking_setting(store, server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(llm_env, 'llm_base_url', 'https://api.moonshot.ai/v1')
    monkeypatch.setattr(llm_env, 'llm_thinking', 'server')
    server.answers.append(completion('{}'))
    await llm.chat_provider().complete(model='test-model-a', messages=[{'role': 'user', 'content': 'Hallo'}])
    assert 'thinking' not in server.bodies[0]


# --- Review round 33 -----------------------------------------------------------------------------

async def test_a_reused_index_without_arguments_never_leaves_a_filter_on_another_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts', 'arguments': ''}}],
        [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'index': 0, 'id': 'b', 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_server_reusing_index_zero_still_streams_two_calls(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts', 'arguments': ''}}],
        [{'index': 0, 'function': {'arguments': '{}'}}],
        [{'index': 0, 'id': 'b', 'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}]))
    assert events[-1].event == 'done' and ran == [('list_accounts', {}), ('search_messages', {'query': 'invoice'})]


# --- Review round 34 -----------------------------------------------------------------------------

async def test_arguments_without_an_index_never_stay_on_a_tool_whose_index_is_reused(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts'}}],
        [{'function': {'arguments': '{"query": "invoice"}'}}],
        [{'index': 0, 'id': 'b', 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


def thinking_part(text):
    return {'type': 'thinking', 'thinking': [{'type': 'text', 'text': text}]}


async def test_mistral_thinking_parts_are_left_out_of_the_answer(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers.append([
        {'choices': [{'index': 0, 'delta': {'content': [thinking_part('synthetic-hidden')]}}]},
        {'choices': [{'index': 0, 'delta': {'content': [thinking_part('-reasoning'), {'type': 'text', 'text': 'Ant'}]}}]},
        {'choices': [{'index': 0, 'delta': {'content': 'wort'}}]},
        finish()])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    assert ''.join(e.text for e in events if e.event == 'delta') == 'Antwort'


# --- Review round 35 -----------------------------------------------------------------------------

@pytest.mark.parametrize('identity', [{'index': 1, 'id': 'b'}, {'id': 'b'}])
async def test_anonymous_arguments_never_stay_on_one_tool_when_another_call_follows(store, server, monkeypatch, identity):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts'}}],
        [{'function': {'arguments': '{"query": "invoice"}'}}],
        [{**identity, 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_xiaomi_gets_thinking_off_so_the_tool_follow_up_is_accepted(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    fake = ReplayingServer()
    monkeypatch.setattr(OpenAICompatibleProvider, 'transport', httpx.MockTransport(fake.handler))
    monkeypatch.setattr(llm_env, 'llm_base_url', 'https://api.xiaomimimo.com/v1')
    fake.answers += [
        [{'choices': [{'index': 0, 'delta': {'reasoning_content': 'synthetic-hidden-reasoning'}}]}]
        + tool_call_chunks() + [finish('tool_calls')],
        text_chunks('Antwort'),
    ]
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done' and len(fake.bodies) == 2
    assert all(body['thinking'] == {'type': 'disabled'} for body in fake.bodies)


# --- Review round 36 -----------------------------------------------------------------------------

@pytest.mark.parametrize('deltas', [
    [[{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts'}}],
     [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}],
     [{'index': 0, 'id': 'b', 'function': {'name': 'list_accounts', 'arguments': '{}'}}],
     [{'index': 0, 'id': 'c', 'function': {'name': 'search_messages'}}]],
    [[{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts'}}],
     [{'function': {'arguments': '{"query": "invoice"}'}}],
     [{'index': 1, 'id': 'b', 'function': {'name': 'search_messages'}}],
     [{'function': {'arguments': '{}'}}]],
    [[{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts'}}],
     [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}],
     [{'id': 'b', 'function': {'name': 'search_messages'}}]],
    [[{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts'}}],
     [{'function': {'arguments': '{"query": "invoice"}'}}],
     [{'function': {'arguments': '{}'}}],
     [{'index': 1, 'id': 'b', 'function': {'name': 'search_messages'}}]],
    [[{'id': 'a', 'function': {'name': 'list_accounts'}}],
     [{'function': {'arguments': '{"query": "invoice"}'}}],
     [{'index': 0, 'function': {'arguments': '{}'}}],
     [{'function': {'name': 'search_messages'}}]],
])
async def test_unattributed_arguments_never_leave_a_later_search_unfiltered(store, server, monkeypatch, deltas):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(*deltas))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_streamed_parallel_calls_with_index_continuations_still_run(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts', 'arguments': ''}}],
        [{'index': 0, 'function': {'arguments': '{}'}}],
        [{'index': 1, 'id': 'b', 'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 1, 'function': {'arguments': '{"query": "invoice"}'}}]))
    assert events[-1].event == 'done' and ran == [('list_accounts', {}), ('search_messages', {'query': 'invoice'})]


# --- Review round 39 -----------------------------------------------------------------------------

async def test_two_entries_of_one_delta_never_share_a_call(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'id': 'a'}],
        [{'function': {'name': 'list_accounts'}}, {'id': 'a', 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'id': 'b', 'function': {'name': 'list_accounts', 'arguments': '{}'}}, {'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


# --- Review round 40 -----------------------------------------------------------------------------

@pytest.mark.parametrize('entries', [
    [{'index': 0, 'function': {'name': 'list_accounts'}}, {'index': 1, 'function': {'name': 'search_messages'}}],
    [{'index': 1, 'function': {'name': 'search_messages'}}, {'index': 0, 'function': {'name': 'list_accounts'}}],
])
async def test_a_delta_with_several_entries_never_completes_an_earlier_call_by_inference(store, server, monkeypatch, entries):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer([{'id': 'b', 'function': {'arguments': '{"query": "invoice"}'}}], entries))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_parallel_calls_in_one_delta_still_run(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'a', 'function': {'name': 'list_accounts', 'arguments': '{}'}},
         {'index': 1, 'id': 'b', 'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}]))
    assert events[-1].event == 'done' and sorted(ran) == [('list_accounts', {}), ('search_messages', {'query': 'invoice'})]


# --- Review round 41 -----------------------------------------------------------------------------

async def test_no_new_call_opens_while_an_earlier_call_has_no_name(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'id': 'a', 'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'id': 'b', 'index': 0, 'function': {'arguments': '{}'}}],
        [{'index': 0, 'function': {'name': 'search_messages'}}],
        [{'function': {'name': 'list_accounts'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


# --- Review round 42 -----------------------------------------------------------------------------

async def test_arguments_joined_by_inference_open_no_further_call(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'function': {'name': 'list_accounts'}}],
        [{'id': 'call_b', 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'index': 0, 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


# --- Review round 43 -----------------------------------------------------------------------------

async def test_a_repeated_inferred_id_never_attributes_arguments(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'function': {'name': 'list_accounts'}}],
        [{'id': 'call_b'}],
        [{'id': 'call_b', 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'index': 1, 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_single_call_whose_id_arrives_late_still_runs(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'function': {'name': 'search_messages'}}],
        [{'id': 'call_b'}],
        [{'id': 'call_b', 'function': {'arguments': '{"query": "invoice"}'}}]))
    assert events[-1].event == 'done' and ran == [('search_messages', {'query': 'invoice'})]


# --- Review round 44 -----------------------------------------------------------------------------

async def test_a_delta_with_several_entries_never_uses_an_inferred_index(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'id': 's', 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'index': 0}],
        [{'index': 0, 'function': {'name': 'list_accounts'}}, {'index': 1, 'function': {'name': 'search_messages'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


# --- Review round 45 -----------------------------------------------------------------------------

async def test_another_completions_finish_never_releases_pending_calls(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append([
        {'id': 'chatcmpl-a', 'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 0, 'id': 's', 'function': {'name': 'search_messages', 'arguments': ''}}]}}]},
        {'id': 'chatcmpl-b', 'choices': [{'index': 0, 'delta': {'content': 'Fertig'}, 'finish_reason': 'stop'}]}])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_chunks_with_one_completion_id_and_empty_ids_still_stream(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    server.answers.append([
        {'id': 'chatcmpl-a', 'choices': [{'index': 0, 'delta': {'content': 'Ant'}}]},
        {'id': '', 'choices': [{'index': 0, 'delta': {'content': 'wort'}}]},
        {'id': 'chatcmpl-a', 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
        {'id': 'chatcmpl-other', 'choices': [], 'usage': {'total_tokens': 3}}])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done' and ''.join(e.text for e in events if e.event == 'delta') == 'Antwort'


# --- Review round 46 -----------------------------------------------------------------------------

def mistral_chunk(completion_id, delta, finish_reason=None):
    from types import SimpleNamespace
    return SimpleNamespace(data=SimpleNamespace(id=completion_id, choices=[
        SimpleNamespace(index=0, delta=delta, finish_reason=finish_reason)]))


async def test_mistral_never_lets_another_completion_finish_pending_calls(store, studio, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    pending = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(
        index=0, id='searchAAA', function=SimpleNamespace(name='search_messages', arguments=''))])
    finish = SimpleNamespace(content='Fertig', tool_calls=None)
    fake = FakeMistral(streams=[[mistral_chunk('cmpl-a', pending), mistral_chunk('cmpl-b', finish, 'stop')]])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_completion_id_that_is_not_a_string_fails_the_stream(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append([
        {'id': 'A', 'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 0, 'id': 's', 'function': {'name': 'search_messages', 'arguments': ''}}]}}]},
        {'id': 42, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


# --- Review round 47 -----------------------------------------------------------------------------

async def test_mistral_never_joins_tool_arguments_from_two_messages(store, studio, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    first = SimpleNamespace(index=0, content=None, tool_calls=[SimpleNamespace(
        index=0, id='searchAAA', function=SimpleNamespace(name='search_messages', arguments='{'))])
    second = SimpleNamespace(index=1, content=None, tool_calls=[SimpleNamespace(
        index=0, id=None, function=SimpleNamespace(name=None, arguments='}'))])
    fake = FakeMistral(streams=[[mistral_chunk('cmpl-a', first), mistral_chunk('cmpl-a', second, 'tool_calls')]])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_openai_compatible_never_joins_tool_arguments_from_two_messages(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append([
        {'id': 'A', 'choices': [{'index': 0, 'delta': {'index': 0, 'tool_calls': [
            {'index': 0, 'id': 'searchAAA', 'function': {'name': 'search_messages', 'arguments': '{'}}]}}]},
        {'id': 'A', 'choices': [{'index': 0, 'delta': {'index': 1, 'tool_calls': [
            {'index': 0, 'function': {'arguments': '}'}}]}, 'finish_reason': 'tool_calls'}]}])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


@pytest.mark.parametrize('second_index', [1.0, 0.5, '1', True])
async def test_an_odd_message_index_never_joins_tool_arguments(store, server, monkeypatch, second_index):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append([
        {'id': 'A', 'choices': [{'index': 0, 'delta': {'index': 0, 'tool_calls': [
            {'index': 0, 'id': 'searchAAA', 'function': {'name': 'search_messages', 'arguments': '{'}}]}}]},
        {'id': 'A', 'choices': [{'index': 0, 'delta': {'index': second_index, 'tool_calls': [
            {'index': 0, 'function': {'arguments': '}'}}]}, 'finish_reason': 'tool_calls'}]}])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_stream_end_eof_accepts_a_clean_close_after_stop(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    monkeypatch.setattr(llm_env, 'llm_stream_end', 'eof')
    server.answers.append(Cut(text_chunks('Antwort')))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    assert ''.join(e.text for e in events if e.event == 'delta') == 'Antwort'


async def test_stream_end_eof_runs_a_tool_round_closed_without_done(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    monkeypatch.setattr(llm_env, 'llm_stream_end', 'eof')
    tool = AsyncMock(return_value={'accounts': []})
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(Cut([
        {'id': 'A', 'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 0, 'id': 'r_tool_call_0', 'type': 'function',
             'function': {'name': 'list_accounts', 'arguments': '{}'}}]}}]},
        {'id': 'A', 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]}]))
    server.answers.append(Cut(text_chunks('Fertig')))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done' and tool.call_count == 1


@pytest.mark.parametrize('answer', [Cut(text_chunks('Anfang', finished=False)), Cut([])])
async def test_stream_end_eof_still_fails_a_close_before_a_finish_reason(store, server, monkeypatch, answer):  # noqa: F811
    forbid_mistral(monkeypatch)
    monkeypatch.setattr(llm_env, 'llm_stream_end', 'eof')
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(answer)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_parameterless_call_with_empty_arguments_closes_when_the_next_call_starts(store, server, monkeypatch):  # noqa: F811
    """Claude through some gateways sends ``arguments: ""`` for a parameterless tool and nothing after it."""
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'list_accounts', 'arguments': ''}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 1, 'function': {'arguments': '{"query": "invoice"}'}}]))
    assert events[-1].event == 'done'
    assert ran == [('list_accounts', {}), ('search_messages', {'query': 'invoice'})]


async def test_a_trailing_parameterless_call_with_empty_arguments_runs(store, server, monkeypatch):  # noqa: F811
    """The reverse order: a search's arguments come with only its index, then an empty parameterless call."""
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'list_accounts', 'arguments': ''}}]))
    assert events[-1].event == 'done'
    assert ran == [('search_messages', {'query': 'invoice'}), ('list_accounts', {})]


async def test_a_new_call_reusing_an_index_with_index_only_arguments_needs_its_own(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}],
        [{'id': 'call_b', 'function': {'name': 'search_messages', 'arguments': ''}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_header_and_its_first_arguments_in_one_delta_run_once(store, server, monkeypatch):  # noqa: F811
    """vLLM with speculative decoding batches a call's header and the start of its arguments."""
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}},
         {'index': 0, 'function': {'arguments': '{"query": '}}],
        [{'index': 0, 'function': {'arguments': '"invoice"}'}}]))
    assert events[-1].event == 'done'
    assert ran == [('search_messages', {'query': 'invoice'})]


@pytest.mark.parametrize('second', [
    {'function': {'arguments': '{"query": "x"}'}},  # no index: an anonymous continuation
    {'index': 0, 'id': 'call_b', 'function': {'arguments': '{"query": "x"}'}},  # another id
    {'index': 0, 'function': {'name': 'list_accounts', 'arguments': '{}'}},  # a name
])
async def test_a_batched_second_entry_needs_the_same_index_and_nothing_else(store, server, monkeypatch, second):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}, second]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_filter_wrapped_once_more_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    """Ollama has sent a call's ``{name, arguments}`` wrapper as its arguments: never search unfiltered."""
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments':
          '{"name": "search_messages", "arguments": {"query": "invoice"}}'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


@pytest.mark.parametrize('arguments', [
    '{"query": null}',  # SGLang's Qwen3-Coder parser turns a literal NULL into null
    '{"query": "invoice", "query": "receipt"}',  # a repeated parameter
    '{"query": 7}',
    '{"unread_only": "yes"}',
])
async def test_a_mistyped_or_repeated_argument_runs_no_tool(store, server, monkeypatch, arguments):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'list_accounts', 'arguments': '{}'}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'search_messages', 'arguments': arguments}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_well_typed_arguments_still_run(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments':
          '{"query": "invoice", "unread_only": true, "limit": 5}'}}]))
    assert events[-1].event == 'done'
    assert ran == [('search_messages', {'query': 'invoice', 'unread_only': True, 'limit': 5})]


def test_declared_parameters_follow_the_tool_schema():
    assert {'query', 'account_id'} <= set(agent.declared_parameters('search_messages'))
    assert agent.declared_parameters('list_accounts') == {}
    assert agent.declared_parameters('no_such_tool') is None


@pytest.mark.parametrize('late', [
    [{'index': 0, 'function': {'arguments': '{"query": "x"}'}}],  # the closed call's index
    [{'function': {'arguments': '{"query": "x"}'}}],  # anonymous: could have been the closed call's
])
async def test_a_closed_empty_call_takes_no_later_arguments(store, server, monkeypatch, late):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'list_accounts', 'arguments': ''}}],
        late))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_an_empty_call_without_its_own_id_stays_open(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'function': {'name': 'list_accounts', 'arguments': ''}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'search_messages', 'arguments': '{"query": "x"}'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_null_completion_id_fails_the_stream(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append([
        {'id': 'A', 'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 0, 'id': 's', 'function': {'name': 'search_messages', 'arguments': ''}}]}}]},
        {'id': None, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


# --- Issue #267 and the tool-argument issues #271, #272 ---------------------------------------------------------------------

def mistral_usage_trailer(completion_id):
    from types import SimpleNamespace
    return SimpleNamespace(data=SimpleNamespace(id=completion_id, choices=[], usage=SimpleNamespace(
        prompt_tokens=10, completion_tokens=2, total_tokens=12)))


@pytest.mark.parametrize('trailer_id', ['cmpl-a', 'cmpl-other', None, 7])
async def test_a_mistral_usage_trailer_after_stop_keeps_the_answer(store, studio, monkeypatch, trailer_id):  # noqa: F811
    # Any trailer id, also another completion's, none or an unreadable one (#340): a chunk without
    # choices is skipped before the completion-id check.
    from types import SimpleNamespace
    answer = SimpleNamespace(content='Fertig', tool_calls=None)
    end = SimpleNamespace(content='', tool_calls=None)
    fake = FakeMistral(streams=[[mistral_chunk('cmpl-a', answer), mistral_chunk('cmpl-a', end, 'stop'),
                                 mistral_usage_trailer(trailer_id)]])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    assert ''.join(e.text for e in events if e.event == 'delta') == 'Fertig'


async def test_a_mistral_usage_trailer_never_finishes_an_open_round(store, studio, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    from support.fake_mistral import Unfinished
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    pending = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(
        index=0, id='searchAAA', function=SimpleNamespace(name='search_messages', arguments='{}'))])
    fake = FakeMistral(streams=[Unfinished([mistral_chunk('cmpl-a', pending), mistral_usage_trailer('cmpl-a')])])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


def skill_step(**changes):
    return {'id': 'collect', 'title': 'Collect', 'description': 'Collect the mails.', 'tool_names': ['search_messages'], **changes}


def test_nested_arguments_are_checked_against_their_schema():
    def call(arguments):
        return {'id': 'a', 'function': {'name': 'propose_skill', 'arguments': json.dumps(arguments)}}

    agent.check_tool_round([call({'workflow_steps': [skill_step()]})], declared=agent.declared_parameters)
    for step in (skill_step(tool_names=None), skill_step(tool_names=[3]), skill_step(title=None)):
        with pytest.raises(ChatProviderResponseError):
            agent.check_tool_round([call({'workflow_steps': [step]})], declared=agent.declared_parameters)


async def test_a_null_nested_property_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'list_authorable_tools', 'arguments': '{}'}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'propose_skill', 'arguments':
          json.dumps({'workflow_steps': [skill_step(tool_names=None)]})}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_an_integral_decimal_limit_runs_as_an_integer(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments':
          '{"query": "invoice", "limit": 5.0}'}}]))
    assert events[-1].event == 'done'
    assert ran == [('search_messages', {'query': 'invoice', 'limit': 5})]
    assert type(ran[0][1]['limit']) is int


@pytest.mark.parametrize('limit', ['5.5', 'true', '5.0000000000000001', '1e400', '1e9999999999999999999'])
async def test_a_fractional_or_boolean_limit_runs_no_tool(store, server, monkeypatch, limit):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments':
          '{"query": "invoice", "limit": ' + limit + '}'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


def object_arguments_answer(limit):
    """A search whose arguments arrive as a JSON object, its limit spelled exactly as given."""
    call = ('{"index": 0, "id": "call_a", "function": {"name": "search_messages", '
            '"arguments": {"query": "invoice", "limit": ' + limit + '}}}')
    return [Raw('{"choices": [{"index": 0, "delta": {"tool_calls": [' + call + ']}}]}'), finish('tool_calls')]


async def test_an_integral_decimal_in_object_arguments_runs_as_an_integer(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, object_arguments_answer('5.0'))
    assert events[-1].event == 'done'
    assert ran == [('search_messages', {'query': 'invoice', 'limit': 5})] and type(ran[0][1]['limit']) is int


@pytest.mark.parametrize('limit', ['5.0000000000000001', '5.5', '1e9999999999999999999'])
async def test_a_near_integer_in_object_arguments_runs_no_tool(store, server, monkeypatch, limit):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(object_arguments_answer(limit))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


def test_a_zero_with_a_large_exponent_is_the_integer_zero():
    call = {'id': 'a', 'function': {'name': 'search_messages', 'arguments': '{"limit": 0e19}'}}
    agent.check_tool_round([call], declared=agent.declared_parameters)
    assert json.loads(call['function']['arguments']) == {'limit': 0}


async def test_a_mistral_chunk_without_a_choices_field_is_skipped(store, studio, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    answer = SimpleNamespace(content='Fertig', tool_calls=None)
    end = SimpleNamespace(content='', tool_calls=None)
    trailer = SimpleNamespace(data=SimpleNamespace(id='cmpl-a', usage=SimpleNamespace(total_tokens=12)))
    fake = FakeMistral(streams=[[mistral_chunk('cmpl-a', answer), mistral_chunk('cmpl-a', end, 'stop'), trailer]])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'


NESTED_SCHEMA = {'type': 'object', 'properties': {
    'open': {'type': 'object', 'properties': {'a': {'type': 'string'}}},
    'closed': {'type': 'object', 'properties': {'a': {'type': 'string'}}, 'additionalProperties': False},
    'nullable': {'type': 'object', 'properties': {'a': {'type': ['string', 'null']}}},
}}


def test_nested_undeclared_keys_fail_only_in_closed_objects():
    assert agent._normalised({'open': {'a': 'x', 'b': 1}}, NESTED_SCHEMA) == {'open': {'a': 'x', 'b': 1}}
    with pytest.raises(ValueError):
        agent._normalised({'closed': {'a': 'x', 'b': 1}}, NESTED_SCHEMA)
    assert agent._normalised({'closed': {'a': 'x'}}, NESTED_SCHEMA) == {'closed': {'a': 'x'}}


def test_a_nullable_nested_property_takes_null_and_others_do_not():
    assert agent._normalised({'nullable': {'a': None}}, NESTED_SCHEMA) == {'nullable': {'a': None}}
    with pytest.raises(ValueError):
        agent._normalised({'open': {'a': None}}, NESTED_SCHEMA)


def deep_value(levels):
    return '{"a": ' * levels + '1' + '}' * levels


@pytest.mark.parametrize('levels', [40, 3000])
async def test_deeply_nested_string_arguments_run_no_tool(store, server, monkeypatch, levels):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    step = '{"id": "s", "title": "T", "description": "D", "extra": ' + deep_value(levels) + '}'
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'propose_skill', 'arguments':
          '{"workflow_steps": [' + step + ']}'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


@pytest.mark.parametrize('levels', [40, 3000])
async def test_deeply_nested_object_arguments_run_no_tool(store, server, monkeypatch, levels):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    # Only declared, open fields, and the agent's own bound lifted: the provider's bound must refuse.
    monkeypatch.setattr(agent, 'MAX_ARGUMENT_DEPTH', 100_000)
    step = '{"id": "s", "title": "T", "description": "D", "extra": ' + deep_value(levels) + '}'
    call = ('{"index": 0, "id": "call_a", "function": {"name": "propose_skill", '
            '"arguments": {"workflow_steps": [' + step + ']}}}')
    server.answers.append([Raw('{"choices": [{"index": 0, "delta": {"tool_calls": [' + call + ']}}]}'),
                           finish('tool_calls')])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


# The trailer's id differs from the answer's (#340): a chunk without choices is skipped before the
# completion-id check, so these tests fail if that order were reversed.
@pytest.mark.parametrize('trailer_id', ['cmpl-a', 'cmpl-other'])
async def test_a_usage_trailer_as_the_mistral_sdk_parses_it_keeps_the_answer(store, studio, monkeypatch, trailer_id):  # noqa: F811
    from mistralai.client.models import CompletionEvent

    def event(choices):
        return CompletionEvent.model_validate({'data': {'id': 'cmpl-a', 'model': 'mistral-small-latest', 'choices': choices}})

    trailer = CompletionEvent.model_validate({'data': {'id': trailer_id, 'model': 'mistral-small-latest', 'choices': [],
                                                       'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}}})
    fake = FakeMistral(streams=[[event([{'index': 0, 'delta': {'content': 'Fertig'}, 'finish_reason': None}]),
                                 event([{'index': 0, 'delta': {'content': ''}, 'finish_reason': 'stop'}]), trailer]])
    monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    assert ''.join(e.text for e in events if e.event == 'delta') == 'Fertig'


@pytest.mark.parametrize('levels, refused', [(32, False), (33, True)])
def test_both_argument_paths_count_depth_from_the_arguments_object(levels, refused):
    from api.llm import openai_compatible
    text = deep_value(levels)  # its innermost value sits ``levels`` below the arguments object
    call = {'id': 'a', 'function': {'name': 'probe', 'arguments': text}}
    if refused:
        with pytest.raises(ChatProviderResponseError):
            openai_compatible._exact_json(json.loads(text))
        with pytest.raises(ChatProviderResponseError):
            agent.check_tool_round([call], declared=lambda name: {'a': {}})
    else:
        assert json.loads(openai_compatible._exact_json(json.loads(text))) == json.loads(text)
        agent.check_tool_round([call], declared=lambda name: {'a': {}})


# --- Issues #268 and #270: exact message indices and repeated keys in raw stream bytes ------------------------------------

def _message_index_stream(second_index):
    return [
        Raw('{"id": "A", "choices": [{"index": 0, "delta": {"index": 1, "tool_calls": [{"index": 0, "id": "call_a", '
            '"function": {"name": "search_messages", "arguments": "{\\"query\\": "}}]}}]}'),
        Raw('{"id": "A", "choices": [{"index": 0, "delta": {"index": ' + second_index + ', "tool_calls": [{"index": 0, '
            '"function": {"arguments": "\\"invoice\\"}"}}]}, "finish_reason": "tool_calls"}]}'),
    ]


@pytest.mark.parametrize('second_index', ['1', '1.0', '1e0'])
async def test_an_exactly_integral_message_index_joins_the_message(store, server, monkeypatch, second_index):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(return_value={'messages': []})
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.extend([_message_index_stream(second_index), text_chunks('Keine Treffer.')])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'done'
    assert tool.call_count == 1 and tool.call_args.args[1] == {'query': 'invoice'}


@pytest.mark.parametrize('second_index', ['1.0000000000000001', '0.9999999999999999', '1e400', '1e-400'])
async def test_a_near_integer_message_index_fails_the_stream(store, server, monkeypatch, second_index):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(_message_index_stream(second_index))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_repeated_key_in_object_arguments_runs_no_tool(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append([
        Raw('{"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_a", "function": '
            '{"name": "search_messages", "arguments": {"query": "invoice", "query": ""}}}]}}]}'),
        finish('tool_calls')])
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


# --- Issues #266 and #269: inference per identifier, closed empty calls by index -------------------------------------------

async def test_a_call_addressed_by_its_own_id_after_a_late_index_keeps_its_arguments(store, server, monkeypatch):  # noqa: F811
    """#266: every fragment names its call by id; only the index arrives late. The id is the call's
    own, so its arguments are attributed and the next call may open."""
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'id': 'a', 'function': {'name': 'list_accounts'}}],
        [{'id': 'a', 'index': 0}],
        [{'id': 'a', 'function': {'arguments': '{}'}}],
        [{'id': 'b', 'index': 1, 'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}]))
    assert events[-1].event == 'done'
    assert ran == [('list_accounts', {}), ('search_messages', {'query': 'invoice'})]


async def test_a_call_addressed_by_its_own_id_with_first_index_and_arguments_together_keeps_them(store, server, monkeypatch):  # noqa: F811
    """One fragment carries the call's id, its first explicit index and its arguments: the id is the
    call's own, so the arguments are attributed and the next call may open."""
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'id': 'a', 'function': {'name': 'list_accounts'}}],
        [{'id': 'a', 'index': 0, 'function': {'arguments': '{}'}}],
        [{'id': 'b', 'index': 1, 'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}]))
    assert events[-1].event == 'done'
    assert ran == [('list_accounts', {}), ('search_messages', {'query': 'invoice'})]


async def test_arguments_through_a_late_index_alone_still_count_as_inferred(store, server, monkeypatch):  # noqa: F811
    """The late index itself stays inferred: arguments matched only through it never let a new call open."""
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'id': 'a', 'function': {'name': 'list_accounts'}}],
        [{'id': 'a', 'index': 0}],
        [{'index': 0, 'function': {'arguments': '{}'}}],
        [{'id': 'b', 'index': 1, 'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}]))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


@pytest.mark.parametrize('later', [
    # #269: a new id reuses the closed call's index, then a query arrives at that index.
    [[{'index': 0, 'id': 'call_c', 'function': {'name': 'search_messages'}}],
     [{'index': 0, 'function': {'arguments': '{"query": "invoice"}'}}]],
    # The closed call's own id alone continues it (no arguments, so only the id guard refuses it).
    [[{'id': 'call_a'}]],
])
async def test_a_closed_empty_call_takes_nothing_more(store, server, monkeypatch, later):  # noqa: F811
    forbid_mistral(monkeypatch)
    tool = AsyncMock(side_effect=AssertionError('no tool may run'))
    monkeypatch.setattr(agent, 'execute_tool', tool)
    server.answers.append(stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'search_messages', 'arguments': ''}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'list_accounts', 'arguments': '{}'}}],
        *later))
    events = [e async for e in agent.run_turn_events(conversation_id=None, text='Hallo')]
    assert events[-1].event == 'error' and events[-1].code == 'model_unavailable' and tool.call_count == 0


async def test_a_closed_empty_call_still_runs_as_an_empty_call(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, ran = await dispatched(monkeypatch, server, stream_answer(
        [{'index': 0, 'id': 'call_a', 'function': {'name': 'list_accounts', 'arguments': ''}}],
        [{'index': 1, 'id': 'call_b', 'function': {'name': 'search_messages', 'arguments': '{"query": "invoice"}'}}]))
    assert events[-1].event == 'done'
    assert ran == [('list_accounts', {}), ('search_messages', {'query': 'invoice'})]


# --- Issue #273: a thought signature inside the call id is never stored ----------------------------------------------------

async def test_a_signature_in_the_call_id_serves_the_live_follow_up_only(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    provider_id = 'call_a__thought__synthetic-signature'
    events, ran = await dispatched(monkeypatch, server, [
        {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'id': provider_id, 'type': 'function',
            'function': {'name': 'list_accounts', 'arguments': '{}'}}]}}]},
        finish('tool_calls')])
    assert events[-1].event == 'done' and ran == [('list_accounts', {})]
    # The live follow-up sends the provider id in the call and its result.
    follow_up = server.bodies[1]['messages']
    (sent,) = [c for m in follow_up if m['role'] == 'assistant' for c in m.get('tool_calls') or []]
    (result,) = [m for m in follow_up if m['role'] == 'tool']
    assert sent['id'] == provider_id and result['tool_call_id'] == provider_id
    # Both stored rows carry one matching local id without the signature.
    (assistant,) = [row for row in store.rows if row.role == 'assistant' and row.tool_payload_json]
    (tool_row,) = [row for row in store.rows if row.role == 'tool']
    stored_id = json.loads(assistant.tool_payload_json)[0]['id']
    assert json.loads(tool_row.tool_payload_json)['tool_call_id'] == stored_id
    assert '__thought__' not in stored_id and 'synthetic-signature' not in stored_id
    assert 'synthetic-signature' not in assistant.tool_payload_json + tool_row.tool_payload_json


async def test_an_ordinary_call_id_is_stored_as_sent(store, server, monkeypatch):  # noqa: F811
    forbid_mistral(monkeypatch)
    events, _ = await dispatched(monkeypatch, server, [
        {'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'id': 'call_plain', 'type': 'function',
            'function': {'name': 'list_accounts', 'arguments': '{}'}}]}}]},
        finish('tool_calls')])
    assert events[-1].event == 'done'
    (assistant,) = [row for row in store.rows if row.role == 'assistant' and row.tool_payload_json]
    (tool_row,) = [row for row in store.rows if row.role == 'tool']
    assert json.loads(assistant.tool_payload_json)[0]['id'] == 'call_plain'
    assert json.loads(tool_row.tool_payload_json)['tool_call_id'] == 'call_plain'


async def test_strict_setup_and_budget_leave_following_calls_alone(server, fresh_json_mode):
    from api.mail.setup_suggestions import _suggestions_schema

    strict = _suggestions_schema()
    server.answers.extend([completion('{}'), completion('{}')])
    p = provider()
    await p.complete(model='auto', messages=[], json_object=True, json_schema=strict,
                     thinking_budget=128, max_tokens=2200, resend_allowed=allowed)
    await p.complete(model='auto', messages=[], json_object=True, json_schema=insights.INSIGHT_SCHEMA)
    first, second = server.bodies
    assert first['thinking_budget'] == 128 and first['max_tokens'] == 2200
    assert first['response_format'] == {'type': 'json_schema', 'json_schema': strict}
    assert second['response_format'] == {'type': 'json_object'}
    assert 'thinking_budget' not in second


@pytest.mark.parametrize('status', [400, 422])
@pytest.mark.parametrize('permitted', [True, False])
async def test_strict_json_fallback_rechecks_access_and_drops_optional_fields(server, status, permitted, fresh_json_mode):
    from api.mail.setup_suggestions import _suggestions_schema

    guard = AsyncMock(return_value=permitted)
    server.answers.extend([status, completion('{}')])
    call = provider().complete(model='auto', messages=[], json_object=True, json_schema=_suggestions_schema(),
                               thinking_budget=128, max_tokens=2200, resend_allowed=guard)
    if permitted:
        assert await call == '{}'
        assert server.bodies[1] == {'model': 'auto', 'messages': [], 'max_tokens': 2200,
                                     'response_format': {'type': 'json_object'}}
    else:
        with pytest.raises(ChatProviderHTTPError):
            await call
        assert len(server.requests) == 1
    guard.assert_awaited_once()


@pytest.mark.parametrize('options', [
    {'thinking_off': {'chat_template_kwargs': {'enable_thinking': False}}},
    {'token_limit_field': 'max_completion_tokens'},
])
async def test_setup_budget_does_not_override_thinking_off_or_completion_token_dialects(server, options):
    from api.mail.setup_suggestions import _suggestions_schema

    server.answers.append(completion('{}'))
    p = OpenAICompatibleProvider(base_url=BASE_URL, **options)
    await p.complete(model='test', messages=[], json_object=True, max_tokens=2200,
                     json_schema=_suggestions_schema(), thinking_budget=128)
    assert 'thinking_budget' not in server.bodies[0]
    assert server.bodies[0][p.token_limit_field] == 2200
    if p.thinking_off:
        assert server.bodies[0]['chat_template_kwargs'] == {'enable_thinking': False}


async def test_length_is_identifiable_even_with_complete_json_and_no_retry(server):
    from api.llm.base import ChatCompletionTruncated

    answer = completion('{}')
    answer['choices'][0]['finish_reason'] = 'length'
    server.answers.append(answer)
    with pytest.raises(ChatCompletionTruncated):
        await provider().complete(model='auto', messages=[], json_object=True, resend_allowed=allowed)
    assert len(server.requests) == 1


@pytest.mark.parametrize('feature', ['chat-preferences', 'sent-mail'])
async def test_other_preference_calls_reject_even_parseable_truncated_json(server, feature):
    from api.llm.base import ChatCompletionTruncated
    from api.preferences import sent_mail

    content = '{"candidates":[]}' if feature == 'chat-preferences' else '{"salutation":null,"signature":null}'
    answer = completion(content)
    answer['choices'][0]['finish_reason'] = 'length'
    server.answers.append(answer)
    with pytest.raises(ChatCompletionTruncated):
        if feature == 'chat-preferences':
            await ex.extract('Bitte antworte künftig kurz.', 'auto', allowed)
        else:
            samples = [sent_mail.Sample(id='sample', pieces=['Viele Grüße'], words=2)]
            await sent_mail._suggest(provider(), 'auto', samples, allowed)
    (request,) = server.bodies
    assert request['max_tokens'] == (1800 if feature == 'chat-preferences' else 2000)
    assert 'thinking_budget' not in request


@pytest.mark.parametrize('reason', ['length', 'model_length'])
async def test_truncated_mistral_completion_keeps_the_native_request_format(reason):
    from api.llm.base import ChatCompletionTruncated
    from api.mail.setup_suggestions import _suggestions_schema

    client = Mock()
    client.chat.complete_async = AsyncMock(return_value=Mock(choices=[Mock(finish_reason=reason)]))
    with pytest.raises(ChatCompletionTruncated):
        await MistralChatProvider(client).complete(model='test', messages=[], max_tokens=2200, json_object=True,
                                                   json_schema=_suggestions_schema(), thinking_budget=128)
    client.chat.complete_async.assert_awaited_once_with(
        model='test', messages=[], max_tokens=2200, response_format={'type': 'json_object'},
    )


@pytest.mark.parametrize('message', [{'role': 'assistant'}, None])
async def test_truncation_precedes_missing_content(server, message):
    from api.llm.base import ChatCompletionTruncated

    answer = completion('{}')
    answer['choices'][0].update(message=message, finish_reason='length')
    server.answers.append(answer)
    with pytest.raises(ChatCompletionTruncated):
        await provider().complete(model='auto', messages=[])


@pytest.mark.parametrize('known', [False, True])
async def test_strict_fallback_preserves_shape_on_schema_only_servers(server, fresh_json_mode, known):
    from api.llm import openai_compatible
    from api.mail.setup_suggestions import _suggestions_schema

    p = provider()
    key = (p.url, 'auto')
    if known:
        openai_compatible._JSON_SCHEMA_ONLY.add(key)
    server.answers.extend([422, completion('{}')] if known else [400, 422, completion('{}')])
    guard = AsyncMock(return_value=True)
    strict = _suggestions_schema()
    assert await p.complete(model='auto', messages=[], json_object=True, json_schema=strict,
                            thinking_budget=128, max_tokens=2200, resend_allowed=guard) == '{}'
    assert guard.await_count == (1 if known else 2)
    assert len(server.requests) == guard.await_count + 1
    assert server.bodies[0]['response_format']['json_schema'] == strict == _suggestions_schema()
    if not known:
        assert server.bodies[1]['response_format'] == {'type': 'json_object'}
    last = server.bodies[-1]['response_format']
    assert last['type'] == 'json_schema' and 'strict' not in last['json_schema']
    schema = last['json_schema']['schema']
    assert set(schema['required']) == {'skills', 'routines'}
    assert 'allowed_tools' in schema['$defs']['_SchemaSkill']['properties']
    assert 'pattern' not in json.dumps(schema) and 'maxItems' not in json.dumps(schema)
    assert all(b['max_tokens'] == 2200 and 'thinking_budget' not in b for b in server.bodies[1:])
    assert (key in openai_compatible._JSON_SCHEMA_ONLY) is known


@pytest.mark.parametrize(('second', 'granted', 'requests'), [(422, False, 2), (403, True, 2), (400, True, 3)])
async def test_strict_fallback_stops_on_revocation_access_error_or_exhaustion(
    server, fresh_json_mode, second, granted, requests,
):
    from api.mail.setup_suggestions import _suggestions_schema

    server.answers.extend([400, second, 400])
    guard = AsyncMock(side_effect=[True, granted])
    with pytest.raises(ChatProviderHTTPError):
        await provider().complete(model='auto', messages=[], json_object=True, json_schema=_suggestions_schema(),
                                  thinking_budget=128, max_tokens=2200, resend_allowed=guard)
    assert len(server.requests) == requests
    assert guard.await_count == (1 if second == 403 else 2)
