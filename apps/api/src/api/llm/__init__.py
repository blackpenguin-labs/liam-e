"""Chat provider seam: which model server chat turns, mail insights and preference extraction use.

``chat_provider()`` returns the configured :class:`~api.llm.base.ChatProvider`. ``mistral`` wraps
the trace-free Mistral SDK client and sends exactly today's requests; ``openai_compatible`` talks to
any ``/v1/chat/completions`` server at ``LLM_BASE_URL``. Settings: :mod:`env.llm` and
:mod:`env.deployment`. The model catalogue (``api.mail.models_catalog``) reads ``provider_name()``
and ``configured_chat_models()`` to list the configured models without prices.
"""
from collections.abc import Callable
from typing import Literal
from urllib.parse import urlsplit

import httpx

import env.llm as llm_settings
from env.deployment import env as deployment_env
from env.llm import env as llm_env
from env.mail import env as mail_env
from env.mistral import env as mistral_env

from api.llm.base import (
    ChatProvider,
    ChatProviderHTTPError,
    ChatProviderResponseError,
    LLMConfigurationError,
    ProviderCapabilities,
)
from api.llm.mistral import MistralChatProvider
from api.llm.openai_compatible import THINKING_OFF, OpenAICompatibleProvider

ProviderName = Literal["mistral", "openai_compatible"]
# Hosts that never leave the machine: plain http to them sends nothing over a network.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Where the Mistral SDK goes without MISTRAL_BASE_URL; the same origin set explicitly is still Mistral.
MISTRAL_PUBLIC_ORIGIN = "https://api.mistral.ai"

__all__ = [
    "ChatProvider",
    "ChatProviderHTTPError",
    "ChatProviderResponseError",
    "LLMConfigurationError",
    "ProviderCapabilities",
    "app_chat_model",
    "chat_provider",
    "configured_chat_models",
    "insight_model",
    "model_recipient",
    "provider_name",
]


def provider_name() -> ProviderName:
    if llm_env.llm_provider:
        return llm_env.llm_provider
    return "openai_compatible" if deployment_env.deployment_profile == "selfhosted" else "mistral"


def configured_chat_models() -> list[str]:
    """``LLM_CHAT_MODELS`` in order, without blanks or repeats."""
    names = (name.strip() for name in llm_env.llm_chat_models.split(","))
    return list(dict.fromkeys(name for name in names if name))


DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> str | None:
    """``<scheme>://<host>[:<port>]`` of an http(s) URL, lowercased and without the scheme's
    default port, or None when it names no valid host and port (an unclosed IPv6 bracket, a
    non-numeric or out-of-range port, no host)."""
    try:
        parts = urlsplit(url.strip())
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    scheme = parts.scheme.lower()
    # The scheme's default port names the same server as no port at all.
    if port == DEFAULT_PORTS[scheme]:
        port = None
    return f"{scheme}://{host}" + (f":{port}" if port is not None else "")


def model_recipient() -> str:
    """Who receives model requests: ``mistral``, ``mistral:<origin>`` for a ``MISTRAL_BASE_URL``
    other than the public API, or ``openai_compatible:<origin>`` (``openai_compatible:`` when
    model calls would refuse ``LLM_BASE_URL``, see ``_base_url()``). An origin is
    ``<scheme>://<host>[:<port>]``.

    Preference opt-ins are bound to this value (``personalization_settings``): the UI names it before
    the owner turns an opt-in on, and a different value needs the opt-in turned on again. The path is
    left out (the same server behind another path is the same recipient); the scheme stays in,
    because switching to plaintext changes who can read the requests.
    """
    if provider_name() != "openai_compatible":
        # The SDK gets the setting unchanged (utils.mistral), so it is checked unchanged: a trailing
        # newline it refuses must not pass here as a named recipient.
        override = mistral_env.mistral_base_url or ""
        if not override.strip():
            return "mistral"
        if any(char.isspace() or not char.isprintable() for char in override):
            # urlsplit() would drop the tab or newline the SDK refuses: name no recipient.
            return "mistral:"
        try:
            httpx.URL(override)
        except httpx.InvalidURL:
            return "mistral:"
        origin = _origin(override)
        return "mistral" if origin == MISTRAL_PUBLIC_ORIGIN else f"mistral:{origin or ''}"
    # Only a URL model calls accept names a recipient: consent saved for one they refuse (a query
    # string, plaintext without the opt-in) would turn active without a prompt once it is fixed.
    try:
        url = _base_url()
    except LLMConfigurationError:
        return "openai_compatible:"
    return f"openai_compatible:{_origin(url) or ''}"


def _base_url() -> str:
    return check_base_url(llm_env.llm_base_url, prefix="LLM", allow_insecure_http=llm_env.llm_allow_insecure_http,
                          missing="LLM_BASE_URL is required for LLM_PROVIDER=openai_compatible")


def check_base_url(raw: str, *, prefix: str, allow_insecure_http: bool, missing: str) -> str:
    """``<prefix>_BASE_URL`` checked for an OpenAI-compatible server; raises LLMConfigurationError.

    Shared by the chat provider (``LLM``) and the speech server (``AUDIO``, :mod:`api.audio.provider`).
    """
    name = f"{prefix}_BASE_URL"
    url = raw.strip()
    if not url:
        raise LLMConfigurationError(missing)
    if any(char.isspace() or not char.isprintable() for char in url):
        # urlsplit() silently drops tabs and newlines that httpx refuses: the recipient would name a
        # URL no request can use.
        raise LLMConfigurationError(f"{name} must not contain whitespace or control characters")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise LLMConfigurationError(f"{name} must be an http or https URL") from None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise LLMConfigurationError(f"{name} must be an http or https URL")
    if "@" in parts.netloc:
        # httpx logs each request URL; a key belongs in <prefix>_API_KEY, never in the URL.
        raise LLMConfigurationError(f"{name} must not contain credentials; set {prefix}_API_KEY instead")
    if parts.query or parts.fragment or url.endswith(("?", "#")):
        # The provider appends its endpoint to the path; a query or fragment would swallow it.
        raise LLMConfigurationError(f"{name} must not contain a query string or fragment")
    try:
        host, _port = parts.hostname, parts.port
    except ValueError:
        raise LLMConfigurationError(f"{name} must name a valid host and port") from None
    if not host:
        raise LLMConfigurationError(f"{name} must name a host")
    if parts.scheme == "http" and host not in LOOPBACK_HOSTS and not allow_insecure_http:
        # Requests carry mail text or audio and the key: never in plaintext by accident.
        raise LLMConfigurationError(
            f"{name} must use https unless its host is loopback; set {prefix}_ALLOW_INSECURE_HTTP=true to allow http"
        )
    # The URL the requests go to must also parse for httpx, which refuses hosts urlsplit() accepts
    # (e.g. an IPv4 address with an octet over 255): otherwise a recipient would name a server no
    # request can reach.
    try:
        httpx.URL(url.rstrip("/") + "/chat/completions")
    except httpx.InvalidURL:
        raise LLMConfigurationError(f"{name} must name a valid host and port") from None
    return url


def is_loopback(url: str) -> bool:
    # Called only with a URL _base_url() has already parsed.
    return urlsplit(url).hostname in LOOPBACK_HOSTS


THINKING_REPLAY_HOSTS = frozenset({"api.deepseek.com", "api.moonshot.ai", "api.moonshot.cn", "api.xiaomimimo.com"})


def _thinking_off(url: str) -> dict | None:
    """The request fields that turn thinking off, if any (``LLM_THINKING``; see ``env.llm``)."""
    setting = llm_env.llm_thinking
    if setting is None and urlsplit(url).hostname in THINKING_REPLAY_HOSTS:
        setting = "disabled"
    return THINKING_OFF.get(setting) if setting else None


def _token_limit_field(url: str) -> str:
    """The request field for a token limit (``LLM_MAX_TOKENS_FIELD``; see ``env.llm``)."""
    if llm_env.llm_max_tokens_field is not None:
        return llm_env.llm_max_tokens_field
    host = urlsplit(url).hostname or ""
    return "max_completion_tokens" if host == "api.openai.com" or host.endswith(".openai.azure.com") else "max_tokens"


def chat_provider(mistral_factory: Callable[[], object] | None = None) -> ChatProvider:
    """The configured provider; raises LLMConfigurationError before any request when it is unusable.

    ``mistral_factory`` builds the Mistral client (callers pass their module's ``mistral_client``);
    it is only called for the Mistral provider.
    """
    if provider_name() == "openai_compatible":
        url = _base_url()
        # A loopback server is reached directly: HTTP(S)_PROXY or ALL_PROXY must never carry its
        # plaintext requests (prompts with mail text, LLM_API_KEY) off the machine.
        return OpenAICompatibleProvider(base_url=url, api_key=llm_settings.api_key, direct=is_loopback(url),
                                        thinking_off=_thinking_off(url), token_limit_field=_token_limit_field(url),
                                        eof_ends_stream=llm_env.llm_stream_end == "eof")
    if mistral_factory is None:
        from api.mail.chat_client import mistral_client as mistral_factory
    return MistralChatProvider(mistral_factory())


def _model_default(field: str) -> str:
    configured = getattr(mail_env, field)
    # A supplied setting wins even when its value equals the schema default; only an unset one
    # falls back. A blank value counts as unset (env._base drops it before validation).
    if provider_name() != "openai_compatible" or field in mail_env.model_fields_set:
        return configured
    # The Mistral default names no model on another server: use the first configured one.
    models = configured_chat_models()
    return models[0] if models else configured


def app_chat_model() -> str:
    """The app's default chat model: ``MAIL_CHAT_MODEL``, or the first of ``LLM_CHAT_MODELS`` when
    the OpenAI-compatible provider runs and ``MAIL_CHAT_MODEL`` is not set."""
    return _model_default("mail_chat_model")


def insight_model() -> str:
    """The insight model: ``MAIL_INSIGHT_MODEL``, or the first of ``LLM_CHAT_MODELS`` when the
    OpenAI-compatible provider runs and ``MAIL_INSIGHT_MODEL`` is not set."""
    return _model_default("mail_insight_model")
