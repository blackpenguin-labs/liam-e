"""Recognize written tool calls in the undecided suffix of one assistant turn.

Ordinary prose and Markdown examples are passed through. Only trailing calls to registered tools
are removed. A provider interruption also removes an unfinished call with a recognized name.
This parser never dispatches anything or changes which structured tools a turn can use.
"""

import json
import re
from collections.abc import Callable

from markdown_it import MarkdownIt

_OPEN = '<tool_call>'
_CLOSE = '</tool_call>'
_FUNCTION = '<function='
_FUNCTION_END = '</function>'
_PARAMETER = '<parameter='
_PARAMETER_END = '</parameter>'
_NAME = re.compile(r'[A-Za-z0-9_]*')
_SPACE = re.compile(r'\s*')
_VALUE_PART = re.compile(r'"(?:[^"\\]|\\.)*+(?:"|\\?$)|</parameter>', re.DOTALL)
_UNICODE_PREFIX = re.compile(r'u[0-9a-fA-F]{0,3}')
_NUMBER_SUFFIX = re.compile(r'\.|[eE][+-]?')
# Numbers only need to be recognized syntactically, even when Python cannot represent their size.
_DECODER = json.JSONDecoder(parse_int=lambda _: None, parse_float=lambda _: None)
_MARKDOWN = MarkdownIt('commonmark')
_MAX_PENDING = 128 * 1024


def _partial_tag(text: str) -> int:
    return next((n for n in range(min(len(_OPEN) - 1, len(text)), 0, -1) if _OPEN.startswith(text[-n:])), 0)


def _space(text: str, pos: int) -> int:
    return _SPACE.match(text, pos).end()


def _end_tag(text: str, pos: int) -> int | None:
    pos = _space(text, pos)
    if text.startswith(_CLOSE, pos):
        return pos + len(_CLOSE)
    return None if _CLOSE.startswith(text[pos:]) else -1


def _qwen_end(text: str, pos: int) -> tuple[int | None, bool]:
    """Read parameter boundaries in order. A tool tag inside a parameter is data."""
    while text.startswith(_PARAMETER, pos := _space(text, pos)):
        name = _NAME.match(text, pos + len(_PARAMETER))
        pos = name.end()
        if pos == len(text):
            return None, False
        if not name[0] or text[pos] != '>':
            return -1, False
        start = pos + 1
        value_start = _space(text, start)
        if text[value_start:value_start + 1] in ('{', '[', '"'):
            # Strings inside a JSON-encoded parameter may themselves contain parameter tags.
            end = next((part.start() for part in _VALUE_PART.finditer(text, value_start)
                        if part[0] == _PARAMETER_END), -1)
        else:
            end = text.find(_PARAMETER_END, value_start)
        # Some templates omit both the last parameter closer and the function closer. Accept
        # that spelling when a complete JSON value delimits the parameter (the #810 example).
        # Decode the value first so a closing tool tag inside a JSON string cannot end the call.
        try:
            _, value_end = _DECODER.raw_decode(text, value_start)
        except (ValueError, RecursionError):
            pass
        else:
            tag = _space(text, value_end)
            if text.startswith(_PARAMETER_END, tag):
                end = tag
            elif text.startswith(_CLOSE, tag):
                return tag + len(_CLOSE), False
            elif _PARAMETER_END.startswith(text[tag:]) or _CLOSE.startswith(text[tag:]):
                return None, False
        if end < 0:
            return None, True
        pos = end + len(_PARAMETER_END)
    if text.startswith(_FUNCTION_END, pos):
        pos += len(_FUNCTION_END)
    elif _PARAMETER.startswith(text[pos:]) or _FUNCTION_END.startswith(text[pos:]):
        return None, False
    return _end_tag(text, pos), False


def _json_name(text: str, pos: int) -> str | None:
    """Read complete top-level members from a truncated object, ignoring nested names."""
    pos = _space(text, pos + 1)
    name = None
    try:
        while pos < len(text) and text[pos] == '"':
            key, end = _DECODER.raw_decode(text, pos)
            pos = _space(text, end)
            if text[pos:pos + 1] != ':':
                break
            value, end = _DECODER.raw_decode(text, _space(text, pos + 1))
            pos = _space(text, end)
            if text[pos:pos + 1] not in ('', ',', '}'):
                return None
            if key == 'name':
                name = value if isinstance(value, str) else None
            if text[pos:pos + 1] != ',':
                break
            pos = _space(text, pos + 1)
    except (ValueError, RecursionError):
        pass
    return name


def _json_incomplete(error: json.JSONDecodeError) -> bool:
    """Distinguish a cut JSON token from syntax that more characters cannot repair."""
    rest = error.doc[error.pos:]
    if not rest or error.msg == 'Unterminated string starting at':
        return True
    if error.msg == 'Expecting value':
        return rest == '-' or any(word.startswith(rest) for word in ('true', 'false', 'null', 'NaN', 'Infinity', '-Infinity'))
    if error.msg == "Expecting ',' delimiter":
        return _NUMBER_SUFFIX.fullmatch(rest) is not None
    return error.msg == r'Invalid \uXXXX escape' and _UNICODE_PREFIX.fullmatch(rest) is not None


def _inspect_call(text: str, start: int, *, interrupted: bool = False) -> tuple[int | None, str | None, bool]:
    """Return end (None for partial, -1 for invalid), name, and whether a value is still open."""
    pos = _space(text, start + len(_OPEN))
    if text.startswith('{', pos):
        try:
            value, end = _DECODER.raw_decode(text, pos)
        except json.JSONDecodeError as error:
            if not _json_incomplete(error):
                return -1, None, False
            name = _json_name(text, pos) if interrupted else None
            return None, name, _space(text, pos + 1) < len(text)
        except (ValueError, RecursionError):
            return -1, None, False
        name = value.get('name')
        return _end_tag(text, end), name if isinstance(name, str) else None, False
    if text.startswith(_FUNCTION, pos):
        name = _NAME.match(text, pos + len(_FUNCTION))
        end = name.end()
        if end == len(text):
            return None, None, False
        if name[0] and text[end] == '>':
            end, in_value = _qwen_end(text, end + 1)
            return end, name[0], in_value
    elif _FUNCTION.startswith(text[pos:]):
        return None, None, False
    return -1, None, False


def _quoted_block(prefix: str) -> bool:
    # Plain text overwhelmingly has no fence or indentation. Parse candidate Markdown with the
    # existing CommonMark library so lists, block quotes, tabs and fence lengths follow its rules.
    line_start = max(prefix.rfind('\n'), prefix.rfind('\r')) + 1
    if not ('```' in prefix or '~~~' in prefix or prefix[line_start:line_start + 1] in (' ', '\t', '>')):
        return False
    source = prefix.replace('\r\n', '\n').replace('\r', '\n')
    line = source.count('\n')
    return any(token.type in ('fence', 'code_block', 'blockquote_open') and token.map[0] <= line < token.map[1]
               for token in _MARKDOWN.parse(source + _OPEN))


def _inline_code(prefix: str, suffix: str) -> bool:
    # Put a marker at the boundary to identify this specific span in the CommonMark tokens.
    if '`' not in prefix or '`' not in suffix:
        return False
    marker = f'\x01{len(prefix) + len(suffix)}\x01'
    while marker in prefix or marker in suffix:
        marker += 'x'
    return any(child.type == 'code_inline' and marker in child.content
               for token in _MARKDOWN.parse(prefix + marker + suffix)
               for child in token.children or ())


class ToolMarkupFilter:
    """Stream text ahead of potential trailing calls and retain that suffix across model rounds."""

    def __init__(self, known: Callable[[str], bool]):
        self._known = known
        self._pending = ''
        self._complete = 0  # end of the last complete registered call in the pending suffix
        self._start = None  # opener currently being read
        self._in_value = False
        self._breaks: list[int] = []
        self.dropped = False
        self.overflow = False

    @property
    def pending_length(self) -> int:
        return len(self._pending)

    def _render(self, prefix: str, end: int) -> str:
        # Keep the existing paragraph break between model rounds in visible prose, while parsing
        # the original chunks without synthetic characters that could split a tag or JSON value.
        parts = []
        start = 0
        for offset in self._breaks:
            if offset >= end:
                break
            before = self._pending[offset - 1] if offset else prefix[-1:]
            parts.append(self._pending[start:offset])
            if before and not before.isspace() and not self._pending[offset].isspace():
                if not _inline_code(prefix + self._pending[:offset], self._pending[offset:]):
                    parts.append('\n\n')
            start = offset
        parts.append(self._pending[start:end])
        return ''.join(parts)

    def _take(self, prefix: str, end: int) -> str:
        visible = self._render(prefix, end)
        self._pending = self._pending[end:]
        self._breaks = [offset - end for offset in self._breaks if offset >= end]
        self._complete = max(0, self._complete - end)
        if self._start is not None:
            self._start -= end
        return visible

    def _scan(self, prefix: str, *, recheck_body: bool) -> str:
        safe = self._complete
        released = 0
        while True:
            if self._start is None:
                start = self._pending.find(_OPEN, safe)
                if start < 0:
                    end = len(self._pending) - _partial_tag(self._pending)
                    if not self._complete or self._pending[safe:end].strip():
                        released = end
                    break
                before = self._pending[safe:start]
                if not self._complete or before.strip():
                    released, self._complete = start, 0
                context = prefix + self._render(prefix, start)
                # A Markdown-escaped opening tag also quotes the call.
                slashes = len(context) - len(context.rstrip('\\'))
                if slashes % 2 or _quoted_block(context):
                    safe = released = start + len(_OPEN)
                    self._breaks = [offset for offset in self._breaks if not start < offset < safe]
                    self._complete = 0
                    continue
                self._start = start
            elif self._in_value and not recheck_body:
                break

            end, name, self._in_value = _inspect_call(self._pending, self._start)
            if end is None:
                break
            start, self._start = self._start, None
            tag_end = end if end >= 0 else start + len(_OPEN)
            self._breaks = [offset for offset in self._breaks if not start < offset < tag_end]
            if end < 0 or name is None or not self._known(name):
                # Full foreign JSON calls are passed as a unit, including quoted tags in arguments.
                safe = released = end if end >= 0 else start + len(_OPEN)
                self._complete = 0
            else:
                safe = self._complete = end
            recheck_body = True
        return self._take(prefix, released)

    def feed(self, text: str, *, prefix: str = '', new_round: bool = False) -> str:
        if new_round:
            self._breaks.append(len(self._pending))
        visible = []
        while text and not self.overflow:
            size = _MAX_PENDING - len(self._pending)
            if not size:
                self.overflow = True
                break
            chunk, text = text[:size], text[size:]
            self._pending += chunk
            # A value can be long. Reparse it on possible delimiters, and probe headers and
            # closing tags immediately so text that disproves them can stream without delay.
            recheck_body = any(delimiter in chunk for delimiter in ('>', '}', '"', ':'))
            content = self._scan(prefix, recheck_body=recheck_body)
            visible.append(content)
            if text:
                prefix += content
        return ''.join(visible)

    def visible_pending(self, *, prefix: str = '', interrupted: bool = False) -> int:
        """Number of raw pending characters that survive if the turn ends here."""
        if self.overflow:
            return 0
        if interrupted and self._start is not None:
            end, name, _ = _inspect_call(self._pending, self._start, interrupted=True)
            before = prefix + self._render(prefix, self._start)
            if end is None and name and self._known(name) and not _inline_code(before, self._pending[self._start:]):
                return 0
        if self._complete and not self._pending[self._complete:].strip():
            return 0
        return len(self._pending)

    def flush(self, *, prefix: str = '', interrupted: bool = False) -> str:
        end = self.visible_pending(prefix=prefix, interrupted=interrupted)
        self.dropped |= end < len(self._pending)
        visible = self._render(prefix, end)
        self._pending = ''
        self._complete = 0
        self._start = None
        self._in_value = False
        self._breaks.clear()
        return visible
