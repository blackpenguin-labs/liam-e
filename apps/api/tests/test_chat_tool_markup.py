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


def test_text_after_a_leaked_call_stays():
    assert feed('A ', LEAK, ' B') == ('A  B', True)


@pytest.mark.parametrize('text', [
    'Use a < b and <tool> tags.',
    'The log shows <tool_call> without a function.',
    'Ends inside the marker: <tool_ca',
    '<tool_call> <function=rm_rf> is not a tool of this app </tool_call>',
    'Example:\n```\n<tool_call>\n<function=search_messages>\n</tool_call>\n```\n',
])
def test_ordinary_text_is_left_alone(text):
    assert feed(*text) == (text, False)
