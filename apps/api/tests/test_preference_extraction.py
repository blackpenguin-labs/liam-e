"""Model behavior is mocked; no historical conversations or external calls."""
import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api.preferences import extraction as ex

CASES = json.loads((Path(__file__).parent / 'fixtures/preference_extraction.json').read_text())

# The shared conftest pins the Mistral provider, whose client these tests replace.


def client(monkeypatch, output):
    complete = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=output), finish_reason="stop")]))
    monkeypatch.setattr(ex, 'mistral_client', lambda: SimpleNamespace(chat=SimpleNamespace(complete_async=complete)))
    return complete


@pytest.mark.parametrize('case', CASES, ids=lambda c: c['id'])
def test_synthetic_corpus_through_prompt_and_validation(monkeypatch, case):
    call = client(monkeypatch, json.dumps({'candidates': case['candidates']}))
    result = asyncio.run(ex.extract(case['text'], 'test-model'))
    assert len(result) == case['expected']
    args = call.call_args.kwargs
    assert args['messages'] == [{'role': 'system', 'content': ex.SYSTEM}, {'role': 'user', 'content': case['text']}]
    assert args['response_format'] == {'type': 'json_object'}
    assert 'tools' not in args


@pytest.mark.parametrize('output', ['not json', '{"candidates": [{"key":"other"}]}',
    json.dumps({'candidates': CASES[0]['candidates'] * 4})])
def test_invalid_output_is_rejected(monkeypatch, output):
    client(monkeypatch, output)
    with pytest.raises(ValueError):
        asyncio.run(ex.extract(CASES[0]['text'], 'test-model'))


@pytest.mark.parametrize('case', CASES[4:], ids=lambda c: c['id'])
def test_model_cannot_bypass_durability_and_quote_gate(case):
    item = dict(CASES[0]['candidates'][0], evidence=case['text'])
    with pytest.raises(ValueError):
        ex.validate_output(json.dumps({'candidates': [item]}), case['text'])


@pytest.mark.parametrize('patch', [
    {'durable': False}, {'durable': 1}, {'durable': 'true'},
    {'key': 'signature', 'scope': 'global'}, {'evidence': 'invented'},
    {'evidence': 'Ich möchte künftig kurze Antworten.'},
    {'origin': 'explicit'}, {'value': ' '},
])
def test_schema_requires_an_own_durable_wish(patch):
    item = {**CASES[0]['candidates'][0], **patch}
    with pytest.raises(ValueError):
        ex.validate_output(json.dumps({'candidates': [item]}), CASES[0]['text'])


def test_prompt_and_schema_require_verbatim_evidence_with_valid_example():
    evidence = ex.EXTRACTION_SCHEMA['schema']['$defs']['ExtractedCandidate']['properties']['evidence']
    description = evidence['description']
    for phrase in (
        'continuous span',
        'character for character',
        'words that make the wish durable',
        'Do not paraphrase, translate, or add quotation marks',
    ):
        assert phrase in description

    prompt = ' '.join(ex.SYSTEM.split())
    for phrase in (
        'character for character',
        'continuous span',
        'words that make the wish durable',
        'any punctuation within the span',
        'Do not paraphrase, translate, or add quotation marks',
        'omit the candidate',
    ):
        assert phrase in prompt

    match = re.search(r'^Example user message:\s*(.+)\nExample JSON:\n(\{.+\})$', ex.SYSTEM, re.MULTILINE)
    assert match is not None
    example_text, example_json = match.groups()
    (candidate,) = ex.validate_output(example_json, example_text)
    assert candidate.key == 'answer_length'
    assert candidate.scope == 'global'
    assert candidate.evidence == example_text
    assert candidate.value != candidate.evidence


@pytest.mark.parametrize('index,value', [(2, 'Hallo'), (3, 'Beste Grüße')])
def test_literal_values_must_appear_in_the_quoted_wish(index, value):
    case = CASES[index]
    item = {**case['candidates'][0], 'value': value}
    with pytest.raises(ValueError):
        ex.validate_output(json.dumps({'candidates': [item]}), case['text'])
    spaced = {**case['candidates'][0], 'value': '  ' + case['candidates'][0]['value'].upper() + '.'}
    assert len(ex.validate_output(json.dumps({'candidates': [spaced]}), case['text'])) == 1


@pytest.mark.parametrize('tail', [' Das gilt auch für „Notizen“.', ' Falls es eilt, auch länger.', ' Sofern nötig, mit Liste.'])
def test_quote_or_condition_anywhere_suppresses_an_otherwise_durable_wish(tail):
    text = CASES[0]['text'] + tail
    item = dict(CASES[0]['candidates'][0])
    with pytest.raises(ValueError):
        ex.validate_output(json.dumps({'candidates': [item]}), text)


def test_long_input_is_not_sent(monkeypatch):
    call = client(monkeypatch, '{}')
    assert asyncio.run(ex.extract('x' * 2001, 'test-model')) == []
    call.assert_not_awaited()


@pytest.mark.parametrize('mode', ['timeout', 'model', 'json'])
def test_failures_are_detached_and_never_persist(monkeypatch, mode):
    complete = client(monkeypatch, 'invalid')
    monkeypatch.setattr(ex.records, 'claim', AsyncMock(return_value=('activation', CASES[0]['text'])))
    # The grant check before sending must pass, so each case really reaches the model.
    monkeypatch.setattr(ex.records, 'still_eligible', AsyncMock(return_value=True))
    store = AsyncMock()
    monkeypatch.setattr(ex.records, 'store', store)
    if mode != 'json':
        async def fail(*args, **kwargs):
            if mode == 'timeout':
                await asyncio.sleep(10)
            raise RuntimeError('test-only')
        complete = AsyncMock(side_effect=fail)
        monkeypatch.setattr(ex, 'mistral_client', lambda: SimpleNamespace(chat=SimpleNamespace(complete_async=complete)))
        monkeypatch.setattr(ex, 'TIMEOUT_SECONDS', .001)
    async def turn():
        ex.schedule('conversation', 'message', 'test-model')
        assert ex._tasks
        # The answer can complete without awaiting the extractor.
        answer = 'answer'
        await asyncio.gather(*ex._tasks)
        return answer
    assert asyncio.run(turn()) == 'answer'
    complete.assert_awaited_once()
    store.assert_not_awaited()


def test_claim_rejection_never_calls_model(monkeypatch):
    monkeypatch.setattr(ex.records, 'claim', AsyncMock(return_value=None))
    call = client(monkeypatch, '{}')
    asyncio.run(ex.run('conversation', 'message', 'test-model'))
    call.assert_not_awaited()
