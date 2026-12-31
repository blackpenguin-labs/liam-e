"""Keep a tool call that a model wrote as text out of the answer.

A model can only call the tools a request offers. Without ``suggest_followups`` among them (the last
tool round offers none, and a skill may leave it out) the system prompt still names it, and local
models then write the call into their answer in their chat template's own syntax. No server parses
that without ``tools``, so it would be streamed and stored as answer text.

Only a ``<tool_call>`` block that names a registered tool is removed, and none inside a fenced code
block.
"""

import re
from collections.abc import Callable

_OPEN = '<tool_call>'
_CLOSE = '</tool_call>'
# ``<function=name>`` (Qwen3) or ``{"name": "name"`` (Hermes) right after the opening tag.
_CALL = re.compile(r'\s*(?:<function=([A-Za-z0-9_]+)>|\{\s*"name"\s*:\s*"([A-Za-z0-9_]+)")')
# What may still grow into _CALL while the stream runs.
_HEADS = ('<function=', '{"name":"')
_HEAD_LIMIT = 200


def _may_become_call(rest: str) -> bool:
    if len(rest) > _HEAD_LIMIT:
        return False
    head = re.sub(r'\s+', '', rest)
    return any(full.startswith(head) or (head.startswith(full) and not head.endswith(('>', '",', '"}')))
               for full in _HEADS)


def _partial_tag(text: str, tag: str) -> int:
    """Length of the longest end of ``text`` that starts ``tag``."""
    return next((n for n in range(min(len(tag) - 1, len(text)), 0, -1) if tag.startswith(text[-n:])), 0)


class ToolMarkupFilter:
    """Filter one model round's text deltas; call :meth:`flush` when the round's stream ends."""

    def __init__(self, known: Callable[[str], bool]):
        self._known = known
        self._pending = ''
        self._released = ''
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
            rest = self._pending[len(_OPEN):]
            fenced = len(re.findall(r'^[ \t]*```', self._released, re.MULTILINE)) % 2
            call = None if fenced else _CALL.match(rest)
            if call and self._known(call[1] or call[2]):
                self._inside = self.dropped = True
                self._pending = rest
            elif not call and not fenced and _may_become_call(rest):
                return out
            else:
                out += self._release(len(_OPEN))

    def flush(self) -> str:
        if self._inside:
            self._pending = ''
            self._inside = False
        return self._release(len(self._pending))

    def _release(self, count: int) -> str:
        text, self._pending = self._pending[:count], self._pending[count:]
        self._released += text
        return text
