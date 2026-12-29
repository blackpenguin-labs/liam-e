"""Any OpenAI-compatible ``/v1/chat/completions`` server (vLLM, Ollama, llama.cpp, ...) as a chat provider.

The provider sends neither ``tool_choice`` nor ``reasoning_effort`` (see ``CAPABILITIES``): not
every server accepts them, and the agent ends its last round by omitting ``tools`` instead. Reasoning
or thinking output a server streams beside the answer (``reasoning_content``) is dropped; only the
answer text and tool calls reach the agent. Because it is not kept, a provider built with
``thinking_off`` adds those fields to every request to turn thinking off: DeepSeek's
``{"thinking": {"type": "disabled"}}`` (its thinking mode refuses a request with tools unless each
earlier assistant message carries its ``reasoning_content``) or a chat template's
``{"chat_template_kwargs": {"enable_thinking": false}}`` (vLLM, SGLang or llama.cpp serving a model
such as Qwen3); see ``LLM_THINKING`` in ``env.llm``.

A stream counts as complete only when it ends with ``data: [DONE]`` and its last choice carried a
``finish_reason``. A stream cut off before that (a dropped connection, a proxy closing it, a
crashed server) raises ``ChatProviderResponseError``, so the agent ends the turn as a failed model
call instead of saving a truncated answer as complete or running half-streamed tool calls. The same
holds for a stream or completion that ends with an unsuccessful ``finish_reason`` (``length``,
``content_filter`` or anything else outside ``SUCCESSFUL_FINISH_REASONS``): the answer was cut off or
withheld, so its text is never committed as complete and its tool calls never run.

A provider built with ``direct=True`` (a loopback ``LLM_BASE_URL``) ignores proxy environment
variables (``trust_env=False``), so the plaintext loopback exception never sends a request through a
proxy. It still honours ``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` (which httpx reads only with
``trust_env``), so a local server behind a private CA keeps working over https.

Nothing here logs: errors carry the HTTP status or a fixed text, never the answer's body, the prompt
or the key. The transport's own debug records (httpx and httpcore, which log request and response
headers such as a gateway's session cookie) are dropped while a model request runs.
"""
import contextlib
import contextvars
import decimal
import functools
import json
import logging
import os
import re
import ssl
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import httpx

from api.llm.base import ChatCompletionTruncated, ChatProviderHTTPError, ChatProviderResponseError, LLMConfigurationError, ProviderCapabilities

# The request fields that turn thinking off, by ``LLM_THINKING`` value.
THINKING_OFF = {
    "disabled": {"thinking": {"type": "disabled"}},
    "template": {"chat_template_kwargs": {"enable_thinking": False}},
}
CAPABILITIES = ProviderCapabilities(tool_choice=False, reasoning_effort=False)
# Local models can take a while before their first token; connecting must not.
TIMEOUT = httpx.Timeout(120.0, connect=10.0)
# A finished answer ends with "stop", or with tool calls the agent may run. Every other reason
# ("length", "content_filter", the legacy "function_call" whose payload the agent never reads, ...)
# fails the call.
SUCCESSFUL_FINISH_REASONS = frozenset({"stop", "tool_calls"})
# JSON mode: "json_object" where the server accepts it (vLLM, Ollama, llama.cpp), otherwise a JSON
# schema, which LM Studio requires: the caller's own when it passes one (the server's grammar then
# enforces the shape), else an open object schema. Callers validate the JSON either way.
JSON_OBJECT_FORMAT = {"type": "json_object"}
JSON_SCHEMA_FORMAT = {"type": "json_schema", "json_schema": {"name": "json_object", "schema": {"type": "object"}}}
# (completion URL, model) pairs that refused "json_object" but accepted the schema, for this process.
# A gateway can serve models with different support, so the answer is kept per model; it is dropped
# again when the schema is refused.
_JSON_SCHEMA_ONLY: set[tuple[str, str]] = set()


def _schema_shape(schema: dict[str, Any]) -> dict[str, Any]:
    """Keep the object and array structure for servers with a limited schema grammar."""
    shape = {key: schema[key] for key in ("type", "required", "$ref") if key in schema}
    for key in ("properties", "$defs"):
        if key in schema:
            shape[key] = {name: _schema_shape(child) for name, child in schema[key].items()}
    if "items" in schema:
        shape["items"] = _schema_shape(schema["items"])
    return shape


# Loggers of the HTTP stack whose records can carry headers. A filter on a parent logger does not
# see its children's records, so each one gets its own.
_TRANSPORT_LOGGERS = ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy",
                      "httpcore.socks", "httpcore.connection_pool")
_IN_MODEL_REQUEST: contextvars.ContextVar[bool] = contextvars.ContextVar("in_model_request", default=False)


class _DropModelTransportRecords(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _IN_MODEL_REQUEST.get()


_TRANSPORT_FILTER = _DropModelTransportRecords()
for _name in _TRANSPORT_LOGGERS:
    logging.getLogger(_name).addFilter(_TRANSPORT_FILTER)


@contextlib.contextmanager
def _quiet_transport():
    token = _IN_MODEL_REQUEST.set(True)
    try:
        yield
    finally:
        with contextlib.suppress(ValueError):  # a stream finalized in another context
            _IN_MODEL_REQUEST.reset(token)


class OpenAICompatibleProvider:
    name = "openai_compatible"
    capabilities = CAPABILITIES
    # Tests replace this with an httpx.MockTransport that plays the fake server.
    transport: httpx.AsyncBaseTransport | None = None

    def __init__(self, *, base_url: str, api_key: str | Callable[[], Awaitable[str | None]] | None = None,
                 direct: bool = False, thinking_off: dict[str, Any] | None = None,
                 token_limit_field: str = "max_tokens", eof_ends_stream: bool = False):
        """``api_key`` is the key itself or an async callable that resolves it before each request
        (``env.llm.api_key``, which may ask the workspace secrets service)."""
        self.url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key or None
        self.direct = direct
        self.thinking_off = dict(thinking_off or {})
        # OpenAI's and Azure OpenAI's reasoning models refuse ``max_tokens`` and take
        # ``max_completion_tokens``; other servers keep the older field (``LLM_MAX_TOKENS_FIELD``).
        self.token_limit_field = token_limit_field
        # Some servers (Transformers Serve) close the response after the finish chunk and never send
        # ``[DONE]``; only an explicit ``LLM_STREAM_END=eof`` accepts that close as the end.
        self.eof_ends_stream = eof_ends_stream
        self._prepared: dict[str, str] | None = None

    async def prepare(self) -> None:
        """Resolve the credentials now, so a caller can check its grant after this possibly slow step
        and right before the request; ``stream()`` and ``complete()`` then reuse them."""
        self._prepared = await self._resolve_headers()

    async def _headers(self) -> dict[str, str]:
        return self._prepared if self._prepared is not None else await self._resolve_headers()

    async def _resolve_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = await self._api_key() if callable(self._api_key) else self._api_key
        if key:
            headers["Authorization"] = f"Bearer {_checked_key(key)}"
        return headers

    def _client(self) -> httpx.AsyncClient:
        verify: ssl.SSLContext | bool = True
        if self.direct:
            # As httpx: SSL_CERT_FILE alone when it is set, otherwise SSL_CERT_DIR.
            cafile = os.environ.get("SSL_CERT_FILE") or None
            capath = None if cafile else os.environ.get("SSL_CERT_DIR") or None
            if cafile or capath:
                verify = _ssl_context(cafile, capath)
        return httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport, follow_redirects=False,
                                 trust_env=not self.direct, verify=verify)

    async def stream(self, request: dict[str, Any]):
        body = {key: value for key, value in request.items() if key not in ("tool_choice", "reasoning_effort")}
        if isinstance(body.get("messages"), list):
            body["messages"] = [_wire_message(message) for message in body["messages"]]
        body["stream"] = True
        body.update(self.thinking_off)
        finish_reason = None
        headers = await self._headers()
        # The suppression wraps each read and the close, never a yield: the consumer may resume the
        # stream from another task (the chat route reads each event in its own task), where a
        # context variable set across a yield would not hold.
        inner = self._stream(body, headers)
        try:
            while True:
                with _quiet_transport():
                    try:
                        delta = await anext(inner)
                    except StopAsyncIteration:
                        return
                yield delta
        finally:
            with _quiet_transport():
                await inner.aclose()

    async def _stream(self, body: dict[str, Any], headers: dict[str, str]):
        finish_reason = None
        completion_id = None  # one stream is one completion: every chunk carries the same id
        message_index = None  # ... and one message (Mistral-style servers send ``delta.index``)
        async with self._client() as client:
            async with client.stream("POST", self.url, json=body, headers=headers) as response:
                if response.status_code >= 400:
                    raise ChatProviderHTTPError(response.status_code)
                async for event in _sse_data(response):
                    data = event.strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        if finish_reason is None:
                            raise ChatProviderResponseError("Stream ended without a finish reason")
                        return
                    chunk_id, choice = _stream_choice(data)
                    if choice is None or _annotation_only(choice):
                        continue
                    if chunk_id:
                        # Another completion's finish must never release this one's tool calls.
                        if completion_id is not None and chunk_id != completion_id:
                            raise ChatProviderResponseError("Stream mixed completions")
                        completion_id = chunk_id
                    # A delta of another message must never complete this one's tool calls.
                    raw_delta = choice.get("delta")
                    message = raw_delta.get("index") if isinstance(raw_delta, dict) else None
                    if isinstance(message, float) and _exact_integer(message) is not None:
                        message = _exact_integer(message)  # JSON ``1.0`` is the integer 1
                    elif message is not None and (isinstance(message, bool) or not isinstance(message, int)):
                        raise ChatProviderResponseError("Unreadable stream chunk")
                    if message is not None:
                        if message_index is not None and message != message_index:
                            raise ChatProviderResponseError("Stream mixed messages")
                        message_index = message
                    # Only the last choice counts: a chunk after a finish reason reopens the answer.
                    finish_reason = choice.get("finish_reason") or None
                    if finish_reason is not None and finish_reason not in SUCCESSFUL_FINISH_REASONS:
                        # Text in the failing choice itself still reaches the agent, which keeps
                        # it only as stopped; its tool calls never do.
                        last = _delta(choice, finished=True)
                        if last is not None and last.content:
                            yield SimpleNamespace(content=last.content, tool_calls=None)
                        raise ChatProviderResponseError("Stream finished unsuccessfully")
                    delta = _delta(choice, finished=finish_reason is not None)
                    if delta is not None:
                        yield delta
        if self.eof_ends_stream and finish_reason is not None:
            return  # a clean close after a successful finish reason (a broken one raises in httpx)
        raise ChatProviderResponseError("Stream ended before [DONE]")

    async def complete(self, *, model: str, messages: list[dict[str, Any]], json_object: bool = False,
                       max_tokens: int | None = None,
                       resend_allowed: Callable[[], Awaitable[bool]] | None = None,
                       json_schema: dict[str, Any] | None = None, thinking_budget: int | None = None) -> Any:
        """Try each supported JSON format at most once after a format rejection.

        Strict requests try the constrained schema before ordinary format negotiation.
        The caller must recheck the grant before every resend of the caller's data.
        """
        body: dict[str, Any] = {"model": model, "messages": messages}
        if max_tokens is not None:
            body[self.token_limit_field] = max_tokens
        if thinking_budget is not None and not self.thinking_off and self.token_limit_field == "max_tokens":
            body["thinking_budget"] = thinking_budget
        body.update(self.thinking_off)
        headers = await self._headers()
        with _quiet_transport():
            response = await self._post(body, headers, model, json_object, resend_allowed, json_schema)
        if response.status_code >= 400:
            raise ChatProviderHTTPError(response.status_code)
        try:
            choice = response.json()["choices"][0]
            # Reasoning can exhaust the output budget before the server creates any content.
            finish_reason = choice.get("finish_reason")
            if finish_reason == "length":
                raise ChatCompletionTruncated("Completion finished unsuccessfully")
            content = choice["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise ChatProviderResponseError("Unreadable chat completion") from None
        if finish_reason not in SUCCESSFUL_FINISH_REASONS:
            raise ChatProviderResponseError("Completion finished unsuccessfully")
        return content

    async def _post(self, body: dict[str, Any], headers: dict[str, str], model: str, json_object: bool,
                    resend_allowed: Callable[[], Awaitable[bool]] | None,
                    json_schema: dict[str, Any] | None = None) -> httpx.Response:
        async with self._client() as client:
            if not json_object:
                return await client.post(self.url, json=body, headers=headers)
            schema_format = {"type": "json_schema", "json_schema": json_schema} if json_schema else JSON_SCHEMA_FORMAT
            key = (self.url, model)
            # A strict request goes first regardless of the cache. Fall back to the usual
            # two formats without teaching other callers from this request's override.
            strict = bool(json_schema and json_schema.get("strict"))
            rejected = (400, 422) if strict else (400,)
            if strict and json_schema:
                body["response_format"] = schema_format
                response = await client.post(self.url, json=body, headers=headers)
                if response.status_code not in rejected or resend_allowed is None or not await resend_allowed():
                    return response
                body.pop("thinking_budget", None)
                relaxed = {"name": json_schema["name"], "schema": _schema_shape(json_schema["schema"])}
                schema_format = {"type": "json_schema", "json_schema": relaxed}

            schema_first = key in _JSON_SCHEMA_ONLY
            body["response_format"] = schema_format if schema_first else JSON_OBJECT_FORMAT
            response = await client.post(self.url, json=body, headers=headers)
            if response.status_code in rejected and resend_allowed is not None and await resend_allowed():
                body["response_format"] = JSON_OBJECT_FORMAT if schema_first else schema_format
                response = await client.post(self.url, json=body, headers=headers)
                if not strict and response.status_code < 400:
                    if schema_first:
                        _JSON_SCHEMA_ONLY.discard(key)
                    else:
                        _JSON_SCHEMA_ONLY.add(key)
            return response


_LINE_END = re.compile(r"\r\n|\r|\n")


def _checked_key(key: str) -> str:
    """The key without surrounding whitespace (a secret saved with a trailing newline), or a fixed
    configuration error that never quotes it: a control or non-ASCII character would make the HTTP
    transport fail, and its debug log would carry the header value."""
    key = key.strip()
    if not key or any(not "!" <= char <= "~" for char in key):
        raise LLMConfigurationError("LLM_API_KEY must be printable ASCII without spaces")
    return key


def _wire_message(message: Any) -> Any:
    """A message as strict OpenAI-compatible servers take it. A tool result names its call by
    ``tool_call_id`` (the Mistral-only ``name`` field is refused); an assistant tool round without
    text sends ``content: null``, since some (Bedrock Nova through OpenRouter) refuse a blank text."""
    if isinstance(message, dict) and message.get("role") == "tool" and "name" in message:
        return {key: value for key, value in message.items() if key != "name"}
    if isinstance(message, dict) and message.get("role") == "assistant" and message.get("tool_calls") \
            and message.get("content") == "":
        return {**message, "content": None}
    return message


@functools.lru_cache(maxsize=4)
def _ssl_context(cafile: str | None, capath: str | None) -> ssl.SSLContext:
    """The trust store httpx builds from SSL_CERT_FILE / SSL_CERT_DIR when it trusts the environment:
    only the named certificates, not the defaults."""
    return ssl.create_default_context(cafile=cafile, capath=capath)


async def _sse_data(response: httpx.Response):
    """The data of each server-sent event: its ``data:`` lines joined with newlines, dispatched at
    the blank line that ends the event. Lines end only at CR, LF or CRLF (never at the Unicode line
    separators ``aiter_lines()`` also splits on, which are valid inside JSON strings). Other fields
    and comments are ignored. A last event without its closing blank line still counts, because
    completeness is decided by ``[DONE]`` and the finish reason, not by framing. One byte order mark
at the start of the stream is dropped, as the event-stream format requires."""
    buffer, data, started, after_cr = "", [], False, False
    async for text in response.aiter_text():
        buffer += text
        if not started:
            if not buffer:
                continue
            started = True
            buffer = buffer.removeprefix("\ufeff")
        if after_cr and buffer:
            # The previous chunk ended with a CR that was already taken as a line end; an LF opening
            # this chunk is the second half of that CRLF, not an empty line.
            buffer = buffer.removeprefix("\n")
            after_cr = False
        while (match := _LINE_END.search(buffer)) is not None:
            line, buffer = buffer[:match.start()], buffer[match.end():]
            if match.group() == "\r" and not buffer:
                # A CR at the end of the chunk ends its line at once, so an event the server closes
                # with CR CR is dispatched without waiting for more bytes.
                after_cr = True
            if not line:
                if data:
                    yield "\n".join(data)
                    data = []
            elif line.startswith("data:"):
                value = line[5:]
                data.append(value[1:] if value.startswith(" ") else value)
    if buffer.startswith("data:"):
        value = buffer[5:]
        data.append(value[1:] if value.startswith(" ") else value)
    if data:
        yield "\n".join(data)


class _JsonFloat(float):
    """A float decoded from the stream that keeps its JSON text, so tool arguments sent as an object
    are passed on exactly as written (``5.0000000000000001`` must not become ``5.0``)."""

    text: str

    def __new__(cls, text: str):
        value = super().__new__(cls, text)
        value.text = text
        return value


# Tool arguments nested deeper than this fail the stream instead of exhausting the stack.
MAX_ARGUMENT_DEPTH = 32


def _exact_integer(value: float) -> int | None:
    """The integer a decoded JSON number is exactly, judged by its original spelling: ``1.0`` is 1,
    but ``1.0000000000000001`` (which the float rounds to ``1.0``) is none (#268)."""
    text = value.text if isinstance(value, _JsonFloat) else repr(value)
    try:
        exact = decimal.Decimal(text)
    except decimal.InvalidOperation:
        return None
    if not exact.is_finite():
        return None
    if exact == 0:
        return 0
    if exact.adjusted() > 18 or exact != exact.to_integral_value():
        return None  # beyond any index (and never a huge integer built from an exponent)
    return int(exact)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object that names no key twice. A repeated key fails the stream at the first decode:
    the decoder would otherwise keep only its last copy, so ``{"query": "invoice", "query": ""}``
    in tool arguments sent as an object would run an unfiltered search (#270)."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("repeated key")
        result[key] = value
    return result


def _exact_json(value: Any, depth: int = 0) -> str:
    """``value`` as JSON text, every number decoded from the stream in its original spelling."""
    if depth > MAX_ARGUMENT_DEPTH:
        raise ChatProviderResponseError("Unreadable tool call")
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(key)}: {_exact_json(item, depth + 1)}" for key, item in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_exact_json(item, depth + 1) for item in value) + "]"
    if isinstance(value, _JsonFloat):
        return value.text
    return json.dumps(value)


def _stream_choice(data: str) -> tuple[str | None, dict[str, Any] | None]:
    """The completion id (None when empty) and the first choice of one ``data:`` line of the
    stream; the choice is None for a metadata-only chunk (no ``choices``, ``null`` or an empty list,
    as a usage chunk). Malformed choices fail the stream, so a partial answer is never taken as
    complete."""
    try:
        chunk = json.loads(data, parse_float=_JsonFloat, object_pairs_hook=_unique_keys)
    except (ValueError, ArithmeticError, RecursionError):
        raise ChatProviderResponseError("Unreadable stream chunk") from None
    if not isinstance(chunk, dict):
        raise ChatProviderResponseError("Unreadable stream chunk")
    if "error" in chunk:
        # Some servers report a failure inside the stream; its text may quote the prompt.
        raise ChatProviderResponseError("Model server reported an error in the stream")
    raw_id = chunk.get("id")
    chunk_id = raw_id if isinstance(raw_id, str) and raw_id else None
    choices = chunk.get("choices")
    if choices is None or choices == []:
        return chunk_id, None
    if "id" in chunk and not isinstance(raw_id, str):
        # A completion id is a string; any other value (null included) could hide another completion.
        raise ChatProviderResponseError("Unreadable stream chunk")
    if not isinstance(choices, list) or not isinstance(choices[0], dict):
        raise ChatProviderResponseError("Unreadable stream chunk")
    # The request asks for one choice: another choice's text, tool calls or finish reason must never
    # be read as this one's.
    if len(choices) != 1 or choices[0].get("index", 0) not in (0, None):
        raise ChatProviderResponseError("Unexpected stream choice")
    return chunk_id, choices[0]


def _annotation_only(choice: dict[str, Any]) -> bool:
    """A choice that only annotates the answer (Azure's asynchronous content filter sends one with
    ``content_filter_results`` and no delta, possibly after the finish reason): it changes neither
    the answer nor its completion state. An explicit ``content_filter`` finish still fails."""
    return ("delta" not in choice and choice.get("finish_reason") is None
            and ("content_filter_results" in choice or "content_filter_offsets" in choice))


def _delta(choice: dict[str, Any], *, finished: bool) -> SimpleNamespace | None:
    """A choice's delta in the shape the agent reads, or None when a finishing choice carries none.

    A choice without a usable delta before the finish reason fails the stream: skipping it could
    save a partial answer as complete. A refusal (``delta.refusal``) is shown as answer text, so a
    refused request never ends as an empty completed answer."""
    delta = choice.get("delta")
    if delta is None and finished:
        return None
    if not isinstance(delta, dict):
        raise ChatProviderResponseError("Unreadable stream chunk")
    content = delta.get("content")
    if isinstance(content, list):
        # Some servers send content parts; only text parts carry answer text. Mistral's reasoning
        # models send ``thinking`` parts beside them, which are left out like ``reasoning_content``.
        if not all(isinstance(part, dict) and (
                (part.get("type") == "text" and isinstance(part.get("text"), str)) or part.get("type") == "thinking")
                for part in content):
            raise ChatProviderResponseError("Unreadable stream chunk")
        content = "".join(part["text"] for part in content if part.get("type") == "text")
    elif content is not None and not isinstance(content, str):
        # Dropping it could save a partial answer as complete.
        raise ChatProviderResponseError("Unreadable stream chunk")
    refusal = delta.get("refusal")
    if isinstance(refusal, str) and refusal:
        content = (content if isinstance(content, str) else "") + refusal
    calls = delta.get("tool_calls")
    tool_calls = None
    if calls is not None and not isinstance(calls, list):
        # Dropping a malformed container would run the round's tools with empty arguments.
        raise ChatProviderResponseError("Unreadable tool call")
    if isinstance(calls, list):
        tool_calls = []
        for call in calls:
            if not isinstance(call, dict):
                raise ChatProviderResponseError("Unreadable tool call")
            function = call.get("function")
            if function is None:
                function = {}  # an id-only fragment
            elif not isinstance(function, dict):
                # Dropping it would run the tool with empty arguments.
                raise ChatProviderResponseError("Unreadable tool call")
            arguments = function.get("arguments")
            if arguments is not None and not isinstance(arguments, (str, dict)):
                # The agent accumulates only text or an object; any other shape would run the tool
                # with empty arguments (an unfiltered search, say).
                raise ChatProviderResponseError("Unreadable tool call")
            # Gemini 3 sends an opaque ``extra_content.google.thought_signature`` with a call and
            # refuses the tool follow-up (HTTP 400) unless the call goes back with it.
            extra = call.get("extra_content")
            tool_calls.append(SimpleNamespace(
                index=call.get("index"),
                id=call.get("id"),
                # An arguments object goes on as text with its numbers as written, so the agent's
                # exact integer check sees what the server sent.
                function=SimpleNamespace(name=function.get("name"), arguments=_exact_json(arguments)
                                         if isinstance(arguments, dict) else arguments),
                extra_content=extra if isinstance(extra, dict) else None,
            ))
    # OpenRouter streams reasoning blocks (Gemini 3's encrypted signature among them) that must go
    # back unchanged with the tool round; the agent keeps them for the turn only.
    details = delta.get("reasoning_details")
    return SimpleNamespace(content=content if isinstance(content, str) else None, tool_calls=tool_calls,
                           reasoning_details=details if isinstance(details, list) else None)
