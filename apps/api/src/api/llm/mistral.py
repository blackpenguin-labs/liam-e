"""The Mistral SDK as a chat provider: the requests are exactly the SDK calls liam-e made before.

A streamed choice that finishes with anything but ``stop`` or ``tool_calls`` (``length``,
``model_length``, ``error``) raises ``ChatProviderResponseError`` after passing on that choice's text
without its tool calls, as the OpenAI-compatible provider does: the answer was cut off, so its text
is kept only as stopped and no half-streamed tool call runs. So does a stream that ends without a
finish reason on its last choice, a chunk with more than one choice or another choice than index 0,
and a completion whose choice did not finish successfully (its
content is never returned, so no insight or extraction is stored from it).
"""
from types import SimpleNamespace
from typing import Any

from api.llm.base import ChatProviderResponseError, ProviderCapabilities

SUCCESSFUL_FINISH_REASONS = frozenset({"stop", "tool_calls"})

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
        stream = await self.client.chat.stream_async(**request)
        async with stream:
            finished = False
            async for event in stream:
                choices = event.data.choices
                # The request asks for one choice: another choice's deltas or finish reason must never
                # be read as this one's.
                if len(choices) != 1 or getattr(choices[0], "index", 0) not in (0, None):
                    raise ChatProviderResponseError("Unexpected stream choice")
                choice = choices[0]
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
                       max_tokens: int | None = None, resend_allowed=None) -> Any:
        kwargs: dict[str, Any] = {"model": model, "messages": messages}
        if json_object:
            kwargs["response_format"] = {"type": "json_object"}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        response = await self.client.chat.complete_async(**kwargs)
        choice = response.choices[0]
        if _reason(getattr(choice, "finish_reason", None)) not in SUCCESSFUL_FINISH_REASONS:
            raise ChatProviderResponseError("Completion finished unsuccessfully")
        return choice.message.content


def _reason(reason) -> str:
    return str(getattr(reason, "value", reason))
