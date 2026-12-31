"""Keep a tool call that a model wrote as text out of the answer.

A model can only call the tools a request offers. Without ``suggest_followups`` among them (the last
tool round offers none, and a skill may leave it out) the system prompt still names it, and local
models then write the call into their answer in their chat template's own syntax. No server parses
that without ``tools``, so it would be streamed and stored as answer text.

Only a ``<tool_call>`` block that names a registered tool is removed, and none inside a fenced code
block.
"""

import json
import re
from collections.abc import Callable

_OPEN = '<tool_call>'
_CLOSE = '</tool_call>'
# Qwen3 writes ``<function=name>``, Hermes a JSON object with ``name`` and ``arguments``.
_FUNCTION = '<function='
_NAMED = re.compile(r'<function=([A-Za-z0-9_]+)>')
_NAME_MEMBER = re.compile(r'"name"\s*:\s*"([A-Za-z0-9_]+)"')


def _partial_tag(text: str, tag: str) -> int:
    """Length of the longest end of ``text`` that starts ``tag``."""
    return next((n for n in range(min(len(tag) - 1, len(text)), 0, -1) if tag.startswith(text[-n:])), 0)


def _in_code(text: str) -> bool:
    """Whether Markdown that continues ``text`` is inside a fenced block or an inline code span."""
    fence = ''
    paragraph: list[str] = []
    for line in text.split('\n'):
        marker = re.match(r' {0,3}(`{3,}|~{3,})(.*)', line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ''
        elif marker and not (marker[1][0] == '`' and '`' in marker[2]):
            fence, paragraph = marker[1], []
        elif line.strip():
            paragraph.append(line)
        else:
            paragraph = []
    if fence:
        return True
    opened = 0
    for run in re.findall(r'`+', '\n'.join(paragraph)):
        opened = 0 if len(run) == opened else opened or len(run)
    return bool(opened)


def _object_end(text: str) -> int:
    """Position after the JSON object ``text`` starts with, or 0 while it is still open."""
    depth, quoted, escaped = 0, False, False
    for position, char in enumerate(text):
        if escaped:
            escaped = False
        elif quoted:
            escaped = char == '\\'
            quoted = char != '"'
        elif char == '"':
            quoted = True
        elif char in '{[':
            depth += 1
        elif char in '}]':
            depth -= 1
            if not depth:
                return position + 1
    return 0


class ToolMarkupFilter:
    """Filter one model round's text deltas; call :meth:`flush` when the round's stream ends."""

    def __init__(self, known: Callable[[str], bool]):
        self._known = known
        self._pending = ''
        self._released = ''
        # Dropping up to the closing tag of a removed call.
        self._inside = False
        self.dropped = False

    def feed(self, text: str) -> str:
        self._pending += text
        out = ''
        while True:
            if self._inside:
                end = self._pending.find(_CLOSE)
                if end < 0:
                    keep = _partial_tag(self._pending, _CLOSE)
                    self._pending = self._pending[len(self._pending) - keep:]
                    return out
                self._pending = self._pending[end + len(_CLOSE):]
                self._inside = False
                continue
            start = self._pending.find(_OPEN)
            if start < 0:
                return out + self._release(len(self._pending) - _partial_tag(self._pending, _OPEN))
            out += self._release(start)
            skip = None if _in_code(self._released) else self._call_length(self._pending[len(_OPEN):])
            if skip == 0:
                return out
            if skip is None:
                out += self._release(len(_OPEN))
            else:
                self._pending = self._pending[len(_OPEN) + skip:]
                self._inside = self.dropped = True

    def _call_length(self, rest: str) -> int | None:
        """How much of ``rest``, the text after an opening tag, belongs to a call of a known tool:
        0 while that is still open, ``None`` when it is no such call."""
        body = rest.lstrip()
        space = len(rest) - len(body)
        if body.startswith('{'):
            end = _object_end(body)
            if not end:
                return 0
            try:
                value = json.loads(body[:end])
            except (ValueError, RecursionError):
                return None
            name = value.get('name') if isinstance(value, dict) else None
            return space + end if isinstance(name, str) and self._known(name) else None
        if named := _NAMED.match(body):
            return space + named.end() if self._known(named[1]) else None
        still_open = _FUNCTION.startswith(body) or re.fullmatch(_FUNCTION + r'[A-Za-z0-9_]*', body)
        return 0 if still_open else None

    def flush(self) -> str:
        if self._inside:
            self._pending = ''
            self._inside = False
        elif self._pending.startswith(_OPEN) and not _in_code(self._released):
            # A call cut off inside its JSON object.
            named = _NAME_MEMBER.search(self._pending)
            if named and self._pending[len(_OPEN):].lstrip().startswith('{') and self._known(named[1]):
                self._pending = ''
                self.dropped = True
        return self._release(len(self._pending))

    def _release(self, count: int) -> str:
        text, self._pending = self._pending[:count], self._pending[count:]
        self._released += text
        return text
