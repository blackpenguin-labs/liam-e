"""A model that cannot call a tool sometimes writes the call into its answer; it must not be shown."""

import json

import pytest

from api.mail import tool_markup

from api.mail.tool_markup import ToolMarkupFilter

# Synthetic copy of what a local model wrote: invented parameter names, no schema seen.
LEAK = ('<tool_call> <function=suggest_followups> <parameter=followups> '
        '[{"label": "Mark as important", "tool": "propose_action"}] </tool_call>')
KNOWN = {'suggest_followups', 'search_messages'}.__contains__


def feed(*chunks, interrupted=False):
    markup = ToolMarkupFilter(KNOWN)
    visible = ''
    for chunk in chunks:
        visible += markup.feed(chunk, prefix=visible)
    return visible + markup.flush(prefix=visible, interrupted=interrupted), markup.dropped


@pytest.mark.parametrize('size', [1, 3, 7, 1000])
def test_a_leaked_call_is_removed_however_the_stream_is_cut(size):
    text = f'Nothing failed.\n{LEAK}'
    assert feed(*(text[i:i + size] for i in range(0, len(text), size))) == ('Nothing failed.\n', True)


def test_the_json_form_of_a_leaked_call_is_removed():
    assert feed('Done. ', '<tool_call>\n{"arguments": {}, "name": "search_messages"}\n</tool_call>') == ('Done. ', True)


def test_several_calls_at_the_end_are_removed_together():
    assert feed('A ', LEAK, '\n', LEAK, '\n') == ('A ', True)


@pytest.mark.parametrize('text', [
    'Use a < b and <tool> tags.',
    'The log shows <tool_call> without a function.',
    'Ends inside the marker: <tool_ca',
    '<tool_call> <function=rm_rf> is not a tool of this app </tool_call>',
    'Example:\n```\n<tool_call>\n<function=search_messages>\n</tool_call>\n```\n',
])
def test_ordinary_text_is_left_alone(text):
    assert feed(*text) == (text, False)


@pytest.mark.parametrize('text', [
    '~~~\n<tool_call><function=search_messages></tool_call>\n~~~\n',
    '````\n```\n<tool_call><function=search_messages></tool_call>\n````\n',
    'Write `<tool_call><function=search_messages></tool_call>` like this.',
    'Write ``<tool_call><function=search_messages>`` like this.',
    '<tool_call>{"arguments": {}, "name": "rm_rf"}</tool_call>',
    '<tool_call>{"note": 1}</tool_call>',
])
def test_quoted_and_foreign_markup_is_left_alone(text):
    assert feed(*text) == (text, False)


@pytest.mark.parametrize('leak', [
    '<tool_call>{"name": "search_messages", "arguments": {"query": "</tool_call></parameter> x"}}</tool_call>',
    '<tool_call><function=search_messages><parameter=query>Compare <parameter=x> with </tool_call> literally.'
    '</parameter></function></tool_call>',
    '<tool_call>' + ' ' * 500 + '<function=search_messages></tool_call>',
], ids=['closing-tag-in-json', 'markers-in-parameter', 'much-space'])
@pytest.mark.parametrize('size', [1, 201, 10000])
def test_every_shape_is_removed_however_the_stream_is_cut(leak, size):
    text = f'Done. {leak}'
    assert feed(*(text[i:i + size] for i in range(0, len(text), size))) == ('Done. ', True)


@pytest.mark.parametrize('text', [
    '```\n<tool_call><function=search_messages><parameter=query>\n```\nThen more prose.',
    '<tool_call><function=search_messages></tool_call> ends with </tool_call>',
    '<tool_call>{"arguments": {"name": "unknown"}, "name": "search_messages"',
    '<tool_call>\n<function=suggest_followups>\n<parameter=steps>\n[]',
], ids=['fenced-unclosed', 'prose-between-tags', 'cut-off-json', 'never-closed'])
def test_incomplete_or_ambiguous_markup_is_left_alone(text):
    assert feed(*text) == (text, False)


def test_a_backtick_of_an_earlier_paragraph_does_not_protect_a_leak():
    assert feed('A stray ` here.\n\n', LEAK) == ('A stray ` here.\n\n', True)


@pytest.mark.parametrize('text', [
    '> ~~~\n> <tool_call><function=search_messages></tool_call>\n> ~~~',
    '- ```\n  <tool_call><function=search_messages></tool_call>\n  ```',
    'A call looks like <tool_call><function=search_messages></tool_call> in the log.',
    '<tool_call>{"name": "rm_rf", "arguments": {"q": "<tool_call><function=search_messages></tool_call>"}}</tool_call>',
    '<tool_call>{"note": {"name": "search_messages"}',
])
def test_quoted_examples_that_something_follows_stay(text):
    assert feed(*text) == (text, False)


@pytest.mark.parametrize('leak', [
    LEAK,
    '<tool_call><function=search_messages><parameter=query></tool_call></parameter></function></tool_call>',
])
@pytest.mark.parametrize('before', ['A stray ` here. ', 'An escaped \\` too. '])
def test_backticks_before_a_leak_do_not_protect_it(before, leak):
    assert feed(*(before + leak)) == (before, True)


def test_a_quoted_example_before_a_real_leak_stays():
    text = 'Like `<tool_call><function=search_messages></tool_call>` here.\n'
    assert feed(text, LEAK) == (text, True)


@pytest.mark.parametrize('size', [1, 13, 4096])
@pytest.mark.parametrize('argument', [
    '</tool_call>',
    '<tool_call>',
    'A quote " and a backslash \\ around <tool_call> and </tool_call>',
    {'query': ['</parameter>', '</tool_call>', '<tool_call>']},
])
def test_encoded_arguments_do_not_delimit_calls(argument, size):
    encoded = json.dumps(argument)
    calls = [
        '<tool_call>' + json.dumps({'arguments': argument, 'name': 'search_messages'}) + '</tool_call>',
        f'<tool_call><function=search_messages><parameter=query>{encoded}</parameter></function></tool_call>',
        f'<tool_call><function=search_messages><parameter=query>{encoded}</tool_call>',
    ]
    for call in calls:
        answer = 'Done. ' + call
        assert feed(*(answer[i:i + size] for i in range(0, len(answer), size))) == ('Done. ', True)


@pytest.mark.parametrize('call', [
    LEAK,
    '<tool_call><function=search_messages><parameter=query>synthetic</parameter></function></tool_call>',
])
def test_a_mid_answer_call_cannot_consume_prose_with_literal_closing_tags(call):
    answer = f'Example {call} followed by prose ending in </parameter> and </tool_call>'
    assert feed(*answer) == (answer, False)
    assert feed(answer, '\n', LEAK) == (answer + '\n', True)


@pytest.mark.parametrize('example', [
    f'Example:\n\n    {LEAK}',
    f'Example:\n\n\t{LEAK}',
    f'Example:\n\n```\n{LEAK}\n```',
    f'> ~~~\n> {LEAK}\n> ~~~',
    f'- ```\n  {LEAK}\n  ```',
    f'> {LEAK}',
    f'Escaped: \\{LEAK}',
])
def test_markdown_examples_stay_at_eof(example):
    assert feed(*example) == (example, False)


def test_indented_code_does_not_protect_the_next_unindented_call():
    example = f'Example:\n\n    {LEAK}\n'
    assert feed(*(example + LEAK)) == (example, True)


@pytest.mark.parametrize('raw', [
    '<tool_call>{"arguments":{"name":"unknown","query":"</tool_call>"},"name":"search_messages"',
    '<tool_call>{"name":"search_messages","arguments":{"query":"cut off',
    '<tool_call><function=search_messages><parameter=query>cut off',
])
def test_interruption_drops_a_recognized_prefix_but_success_keeps_ambiguous_text(raw):
    assert feed('Answer. ', *raw, interrupted=True) == ('Answer. ', True)
    assert feed('Answer. ', *raw) == ('Answer. ' + raw, False)


@pytest.mark.parametrize('example', [
    '<tool_call>{"arguments":{"name":"search_messages"}',
    '<tool_call>{"name":"unknown","arguments": {"query":"cut off',
    'Fenced:\n```\n<tool_call>{"name":"search_messages"\n```',
    'Inline `<tool_call>{"name":"search_messages"`',
])
def test_interruption_preserves_quoted_and_unrecognized_prefixes(example):
    assert feed(*example, interrupted=True) == (example, False)


def test_a_literal_opener_releases_prose_before_the_model_finishes():
    markup = ToolMarkupFilter(KNOWN)
    prefix = 'The log shows '
    assert markup.feed(prefix + '<tool_call>') == prefix
    assert markup.feed(' without', prefix=prefix) == '<tool_call> without'
    assert markup.feed(' a function.') == ' a function.'
    assert markup.flush() == ''


@pytest.mark.parametrize('header', [
    '<tool_call><function=search_messages>',
    '<tool_call>{"name":"search_messages"}',
])
def test_prose_that_disproves_the_call_also_releases_a_structured_prefix(header):
    markup = ToolMarkupFilter(KNOWN)
    assert markup.feed(header) == ''
    assert markup.feed(' Is how the documentation spells it.') == header + ' Is how the documentation spells it.'


def test_the_pending_limit_also_applies_to_one_large_delta(monkeypatch):
    monkeypatch.setattr(tool_markup, '_MAX_PENDING', 100)
    raw = '<tool_call>{"name":"search_messages","arguments":"' + 'a' * 100
    for chunks in [(raw,), raw]:
        markup = ToolMarkupFilter(KNOWN)
        assert markup.feed('Answer. ') == 'Answer. '
        assert ''.join(markup.feed(chunk) for chunk in chunks) == ''
        assert markup.overflow
        assert markup.pending_length == 100
        assert markup.flush(interrupted=True) == ''


def test_malformed_json_before_a_real_call_stays_as_prose():
    example = '<tool_call>{without JSON. '
    assert feed(*(example + LEAK)) == (example, True)


def test_json_escapes_literals_and_exponents_survive_chunk_boundaries():
    call = ('<tool_call>{"arguments":{"query":"\\u003c", "value":-1.2e-8, "options":[true,false,null]},'
            '"name":"search_messages"}</tool_call>')
    assert feed(*call) == ('', True)


def test_an_encoded_partial_value_with_a_known_name_is_dropped_on_interruption():
    call = '<tool_call>{"name":"search_messages","arguments":{"value":-1e-'
    assert feed(*call, interrupted=True) == ('', True)
