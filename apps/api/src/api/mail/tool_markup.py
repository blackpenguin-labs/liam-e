"""Keep a tool call that a model wrote as text out of the answer.

A model can only call the tools a request offers. Without ``suggest_followups`` among them (the last
tool round offers none, and a skill may leave it out) the system prompt still names it, and local
models then write the call at the end of their answer in their chat template's own syntax. No server
parses that without ``tools``, so it would be streamed and stored as answer text.

The rule is deliberately narrow, because deleting part of a real answer is worse than showing markup.
Removed is only a block that
- is in the last round of a turn (a round that made a real tool call is left alone),
- is complete and ends the round's text with ``</tool_call>``, and
- names a registered tool right after ``<tool_call>``.
Everything else stays visible by design. That covers quoted examples, which the rest of their code
block, code span or sentence follows, so no Markdown is parsed. A cut-off answer fails the model
call anyway (finish reason ``length``).
"""

import json
import re
from collections.abc import Callable

_OPEN = '<tool_call>'
_CLOSE = '</tool_call>'
# Qwen3 writes ``<function=name>``, Hermes a JSON object with ``name`` and ``arguments``.
_FUNCTION = re.compile(r'\s*<function=([A-Za-z0-9_]+)>')


def _partial_open(text: str) -> int:
    """Length of the longest end of ``text`` that starts an opening tag."""
    return next((n for n in range(min(len(_OPEN) - 1, len(text)), 0, -1) if _OPEN.startswith(text[-n:])), 0)


def _called(block: str) -> str | None:
    """The tool named by ``block``, the text between the two tags, or ``None`` when it is no call."""
    # A closing tag inside the block is part of an argument only if its parameter is closed after it.
    if _CLOSE in block and block.rfind(_CLOSE) > block.rfind('</parameter>'):
        return None
    if named := _FUNCTION.match(block):
        return named[1]
    try:
        value = json.loads(block)
    except (ValueError, RecursionError):
        return None
    name = value.get('name') if isinstance(value, dict) else None
    return name if isinstance(name, str) else None


def _without_trailing_calls(text: str, known: Callable[[str], bool]) -> str:
    while text.rstrip().endswith(_CLOSE):
        start = text.rfind(_OPEN)
        name = _called(text.rstrip()[start + len(_OPEN):-len(_CLOSE)]) if start >= 0 else None
        if name is None or not known(name):
            break
        text = text[:start]
    return text


class ToolMarkupFilter:
    """Filter one model round's text deltas; call :meth:`flush` when the round's stream ends.

    Text is passed on up to the first opening tag; from there on it is held until the round ends,
    which alone tells whether a call ends the text."""

    def __init__(self, known: Callable[[str], bool]):
        self._known = known
        self._pending = ''
        self.dropped = False

    def feed(self, text: str) -> str:
        self._pending += text
        end = self._pending.find(_OPEN)
        if end < 0:
            end = len(self._pending) - _partial_open(self._pending)
        released, self._pending = self._pending[:end], self._pending[end:]
        return released

    def flush(self, *, strip: bool = True) -> str:
        """The held text; ``strip=False`` for a round that made real tool calls."""
        text, self._pending = self._pending, ''
        if strip and (kept := _without_trailing_calls(text, self._known)) != text:
            self.dropped = True
            return kept
        return text
