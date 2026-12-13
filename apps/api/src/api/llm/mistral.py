"""The Mistral SDK as a chat provider: the requests are exactly the SDK calls liam-e made before."""
from typing import Any

from api.llm.base import ProviderCapabilities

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
            async for event in stream:
                yield event.data.choices[0].delta

    async def complete(self, *, model: str, messages: list[dict[str, Any]], json_object: bool = False,
                       max_tokens: int | None = None, resend_allowed=None) -> Any:
        kwargs: dict[str, Any] = {"model": model, "messages": messages}
        if json_object:
            kwargs["response_format"] = {"type": "json_object"}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        response = await self.client.chat.complete_async(**kwargs)
        return response.choices[0].message.content
