"""A model that cannot call a tool sometimes writes the call into its answer; it must not be shown."""

import pytest

from api.mail.tool_markup import ToolMarkupFilter

# Synthetic copy of what a local model wrote: invented parameter names, no schema seen.
LEAK = ('<tool_call> <function=suggest_followups> <parameter=followups> '
        '[{"label": "Mark as important", "tool": "propose_action"}] </tool_call>')
KNOWN = {'suggest_followups', 'search_messages'}.__contains__


def feed(*chunks):
    markup = ToolMarkupFilter(KNOWN)
    return ''.join([*(markup.feed(c) for c in chunks), markup.flush()]), markup.dropped


@pytest.mark.parametrize('size', [1, 3, 7, 1000])
def test_a_leaked_call_is_removed_however_the_stream_is_cut(size):
    text = f'Nothing failed.\n{LEAK}'
    assert feed(*(text[i:i + size] for i in range(0, len(text), size))) == ('Nothing failed.\n', True)


@pytest.mark.parametrize('leak', [
    '<tool_call>\n{"name": "search_messages", "arguments": {}}\n</tool_call>',
    '<tool_call>\n<function=suggest_followups>\n<parameter=steps>\n[]',
], ids=['json-form', 'never-closed'])
def test_other_forms_of_a_leaked_call_are_removed(leak):
    assert feed('Done. ', leak) == ('Done. ', True)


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
    '<tool_call>{"arguments": {}, "name": "search_messages"}</tool_call>',
    '<tool_call>{"name": "search_messages", "arguments": {"query": "</tool_call> } \\" {"}}</tool_call>',
    '<tool_call>' + ' ' * 500 + '<function=search_messages></tool_call>',
    '<tool_call>{"name": "search_messages", "arguments": {',
], ids=['name-last', 'closing-tag-in-argument', 'much-space', 'cut-off-json'])
@pytest.mark.parametrize('size', [1, 201, 10000])
def test_every_shape_is_removed_however_the_stream_is_cut(leak, size):
    text = f'Done. {leak}'
    assert feed(*(text[i:i + size] for i in range(0, len(text), size))) == ('Done. ', True)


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
