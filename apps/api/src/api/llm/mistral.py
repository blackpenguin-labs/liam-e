"""The Mistral SDK as a chat provider: the requests are exactly the SDK calls liam-e made before.

A streamed choice that finishes with anything but ``stop`` or ``tool_calls`` (``length``,
``model_length``, ``error``) raises ``ChatProviderResponseError`` after passing on that choice's text
without its tool calls, as the OpenAI-compatible provider does: the answer was cut off, so its text
is kept only as stopped and no half-streamed tool call runs. Tool call ids that Mistral refuses
(stored from another provider) are mapped to nine-character ids in each request. So does a stream that ends without a
finish reason on its last choice, a chunk with more than one choice or another choice than index 0,
and a completion whose choice did not finish successfully (its
content is never returned, so no insight or extraction is stored from it). A chunk without choices
(a usage-only trailer) is skipped before these checks and never counts as a finish.
"""
import hashlib
import re
from types import SimpleNamespace
from typing import Any

from api.llm.base import ChatCompletionTruncated, ChatProviderResponseError, ProviderCapabilities

SUCCESSFUL_FINISH_REASONS = frozenset({"stop", "tool_calls"})
# Mistral models refuse tool call ids that are not nine ASCII letters or digits.
MISTRAL_TOOL_ID = re.compile(r"[A-Za-z0-9]{9}")
_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def mistral_tool_ids(messages: Any) -> Any:
    """``messages`` with every tool call id Mistral would refuse (one stored from another provider,
    such as ``call_...``) replaced by a stable nine-character id, the same in the assistant call and
    its result. The caller's list and messages are left alone."""
    if not isinstance(messages, list):
        return messages
    taken = {call.get("id") for m in messages if isinstance(m, dict) for call in m.get("tool_calls") or []
             if isinstance(call, dict)}
    mapping: dict[str, str] = {}

    def mapped(value):
        if not isinstance(value, str) or MISTRAL_TOOL_ID.fullmatch(value):
            return value
        if value not in mapping:
            seed = value
            while True:
                number = int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big")
                candidate = "".join(_ALPHABET[(number // 62 ** i) % 62] for i in range(9))
                if candidate not in taken and candidate not in mapping.values():
                    break
                seed += "+"
            mapping[value] = candidate
        return mapping[value]

    result = []
    for message in messages:
        if isinstance(message, dict) and message.get("tool_calls"):
            calls = [{**call, "id": mapped(call.get("id"))} if isinstance(call, dict) else call
                     for call in message["tool_calls"]]
            message = {**message, "tool_calls": calls}
        if isinstance(message, dict) and "tool_call_id" in message:
            message = {**message, "tool_call_id": mapped(message["tool_call_id"])}
        result.append(message)
    return result

CAPABILITIES = ProviderCapabilities(tool_choice=True, reasoning_effort=True)


class MistralChatProvider:
    name = "mistral"
    capabilities = CAPABILITIES

    def __init__(self, client):
        # A trace-free client from api.mail.chat_client.mistral_client.
        self.client = client

    async def prepare(self) -> None:
        """Nothing to resolve ahead: the SDK client already holds its credential."""

    async def stream(self, request: dict[str, Any]):
        if "messages" in request:
            request = {**request, "messages": mistral_tool_ids(request["messages"])}
        stream = await self.client.chat.stream_async(**request)
        async with stream:
            finished = False
            completion_id = None  # one stream is one completion: every chunk carries the same id
            message_index = None  # ... and one message
            async for event in stream:
                choices = getattr(event.data, "choices", None)
                if not choices:
                    # A usage-only trailer (vLLM and other OpenAI-style servers send one after the
                    # finish when usage reporting is on) carries nothing of the answer: it neither
                    # finishes the round nor undoes the finish reached before it.
                    continue
                chunk_id = getattr(event.data, "id", None)
                if chunk_id is not None and not isinstance(chunk_id, str):
                    raise ChatProviderResponseError("Unreadable stream chunk")
                if chunk_id:
                    # Another completion's finish must never release this one's tool calls.
                    if completion_id is not None and chunk_id != completion_id:
                        raise ChatProviderResponseError("Stream mixed completions")
                    completion_id = chunk_id
                # The request asks for one choice: another choice's deltas or finish reason must never
                # be read as this one's.
                if len(choices) != 1 or getattr(choices[0], "index", 0) not in (0, None):
                    raise ChatProviderResponseError("Unexpected stream choice")
                choice = choices[0]
                # The delta's message index names the message it belongs to; a delta of another
                # message must never complete this one's tool calls.
                message = getattr(getattr(choice, "delta", None), "index", None)
                if isinstance(message, int) and not isinstance(message, bool):
                    if message_index is not None and message != message_index:
                        raise ChatProviderResponseError("Stream mixed messages")
                    message_index = message
                reason = getattr(choice, "finish_reason", None)
                finished = reason is not None
                if finished and _reason(reason) not in SUCCESSFUL_FINISH_REASONS:
                    content = getattr(choice.delta, "content", None)
                    if content:
                        yield SimpleNamespace(content=content, tool_calls=None)
                    raise ChatProviderResponseError("Stream finished unsuccessfully")
                yield choice.delta
            if not finished:
                raise ChatProviderResponseError("Stream ended without a finish reason")

    async def complete(self, *, model: str, messages: list[dict[str, Any]], json_object: bool = False,
                       max_tokens: int | None = None, resend_allowed=None, json_schema=None, thinking_budget=None) -> Any:
        kwargs: dict[str, Any] = {"model": model, "messages": messages}
        if json_object:
            kwargs["response_format"] = {"type": "json_object"}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        response = await self.client.chat.complete_async(**kwargs)
        if not response.choices:
            raise ChatProviderResponseError("Unreadable chat completion")
        choice = response.choices[0]
        reason = _reason(getattr(choice, "finish_reason", None))
        if reason in ("length", "model_length"):
            raise ChatCompletionTruncated("Completion finished unsuccessfully")
        if reason not in SUCCESSFUL_FINISH_REASONS:
            raise ChatProviderResponseError("Completion finished unsuccessfully")
        return choice.message.content


def _reason(reason) -> str:
    return str(getattr(reason, "value", reason))
