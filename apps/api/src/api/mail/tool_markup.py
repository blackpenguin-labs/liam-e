"""Keep a tool call that a model wrote as text out of the answer.

A model can only call the tools a request offers. Without ``suggest_followups`` among them (the last
tool round offers none, and a skill may leave it out) the system prompt still names it, and local
models then write the call at the end of their answer in their chat template's own syntax. No server
parses that without ``tools``, so it would be streamed and stored as answer text.

Only calls of registered tools that end a round's text are removed. A quoted example is followed by
the rest of its code block, code span or sentence and therefore stays, so no Markdown is parsed.
"""

import json
import re
from collections.abc import Callable

_OPEN = '<tool_call>'
_CLOSE = '</tool_call>'
# Qwen3 writes ``<function=name>``, Hermes a JSON object with ``name`` and ``arguments``.
_FUNCTION = re.compile(r'<function=([A-Za-z0-9_]+)>')
_PARAMETER = re.compile(r'<parameter=[^<>]*>')
# The start of a JSON call that was cut off; only its first member is certainly the tool's name.
_CUT_JSON = re.compile(r'\{\s*"name"\s*:\s*"([A-Za-z0-9_]+)"')


def _partial_open(text: str) -> int:
    """Length of the longest end of ``text`` that starts an opening tag."""
    return next((n for n in range(min(len(_OPEN) - 1, len(text)), 0, -1) if _OPEN.startswith(text[-n:])), 0)


def _skip_space(text: str, position: int) -> int:
    return len(text) - len(text[position:].lstrip())


def _close_after(text: str, position: int) -> int:
    end = text.find(_CLOSE, position)
    return len(text) if end < 0 else end + len(_CLOSE)


def _function_end(text: str, position: int) -> int | None:
    """Where the call ends whose body starts at ``position``; ``None`` when prose follows instead."""
    while True:
        position = _skip_space(text, position)
        rest = text[position:]
        if not rest:
            return position
        if rest.startswith(_CLOSE):
            return position + len(_CLOSE)
        if rest.startswith('</function>'):
            position += len('</function>')
        elif parameter := _PARAMETER.match(text, position):
            # A closed value may hold anything, the closing tag of the call included.
            end = text.find('</parameter>', parameter.end())
            following = text.find('<parameter=', parameter.end())
            if end < 0 or 0 <= following < end:
                return _close_after(text, parameter.end())
            position = end + len('</parameter>')
        else:
            return None


def _call(text: str, start: int, known: Callable[[str], bool]) -> tuple[bool, int]:
    """Whether a call of a known tool begins at the opening tag at ``start``, and where the search
    goes on: after the call, or after whatever was read as something else."""
    body = _skip_space(text, start + len(_OPEN))
    if named := _FUNCTION.match(text, body):
        end = _function_end(text, named.end()) if known(named[1]) else None
        return (False, named.end()) if end is None else (True, end)
    if not text.startswith('{', body):
        return False, body
    try:
        value, end = json.JSONDecoder().raw_decode(text, body)
    except (ValueError, RecursionError):
        cut = _CUT_JSON.match(text, body)
        found = bool(cut) and known(cut[1]) and text.find(_CLOSE, body) < 0
        return found, len(text) if found else body
    name = value.get('name')
    after = _skip_space(text, end)
    closed = text.startswith(_CLOSE, after)
    end = after + len(_CLOSE) if closed else end
    return isinstance(name, str) and known(name) and (closed or after == len(text)), end


def _trailing_calls(text: str, known: Callable[[str], bool]) -> int | None:
    """Where the calls that end ``text`` begin, or ``None``."""
    first, position = None, 0
    while (start := text.find(_OPEN, position)) >= 0:
        if first is not None and text[position:start].strip():
            first = None
        found, position = _call(text, start, known)
        if not found:
            first = None
        elif first is None:
            first = start
    return None if first is None or text[position:].strip() else first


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

    def flush(self) -> str:
        start = _trailing_calls(self._pending, self._known)
        if start is not None:
            self.dropped = True
        text, self._pending = self._pending[:start], ''
        return text
