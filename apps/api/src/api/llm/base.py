"""The chat provider interface shared by the agent, mail insights and preference extraction."""
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class ProviderCapabilities:
    """Which optional request parameters a provider may receive.

    ``tool_choice``: without it the agent ends its last round by omitting ``tools`` instead of
    sending ``tool_choice="none"`` (Ollama rejects ``tool_choice``). ``reasoning_effort``: without it
    the voice turn's ``reasoning_effort`` is never sent.
    """

    tool_choice: bool
    reasoning_effort: bool


class LLMConfigurationError(RuntimeError):
    """The configured provider cannot be used; the message names the setting, never a value."""


class ChatProviderHTTPError(RuntimeError):
    """The model server answered with an HTTP error.

    Carries only the status (read by ``api.mail.chat_client.status_code``), never the answer's body,
    which may quote the prompt.
    """

    def __init__(self, status_code: int):
        super().__init__(f"Model server answered HTTP {status_code}")
        self.status_code = status_code


class ChatProviderResponseError(RuntimeError):
    """The model server's answer could not be read as a complete chat completion."""


class ChatCompletionTruncated(ChatProviderResponseError):
    """The output budget ran out before the provider finished the answer."""


class ChatProvider(Protocol):
    name: str
    capabilities: ProviderCapabilities

    async def prepare(self) -> None:
        """Resolve anything slow the next request needs (credentials). Callers that gate a request on
        a grant call this first and check the grant afterwards, so no slow step sits between the
        check and the request."""
        ...

    def stream(self, request: dict[str, Any]) -> AsyncIterator[Any]:
        """Stream a chat completion and yield each chunk's delta.

        ``request`` holds ``model``, ``messages`` and optionally ``tools``, ``tool_choice`` and
        ``reasoning_effort`` in the OpenAI/Mistral message format. A delta has ``content`` (a string,
        or Mistral's list of text and thinking chunks) and ``tool_calls`` (items with ``index``,
        ``id`` and ``function.name``/``function.arguments``), each possibly ``None``.
        """
        ...

    async def complete(self, *, model: str, messages: list[dict[str, Any]], json_object: bool = False,
                       max_tokens: int | None = None,
                       resend_allowed: Callable[[], Awaitable[bool]] | None = None,
                       json_schema: dict[str, Any] | None = None, thinking_budget: int | None = None) -> Any:
        """Complete a chat without tools and return the answer's message content.

        ``json_schema`` (``{"name": ..., "schema": ...}``) describes the JSON answer for a provider
        that sends a schema in JSON mode (the OpenAI-compatible ``json_schema`` format, which LM Studio
        requires): the server's grammar then enforces the shape. Callers validate the answer either way.

        A strict schema requests schema-first JSON. ``thinking_budget`` limits reasoning on servers
        supporting that extension. Neither option changes the defaults of other completions.

        ``resend_allowed`` re-checks the caller's grant before a provider sends the same data a second
        time (the OpenAI-compatible JSON-format fallback); a provider that never resends ignores it."""
        ...
