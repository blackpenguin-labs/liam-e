"""Settings for the chat model provider (``api.llm``).

``LLM_PROVIDER`` picks the provider for chat turns, mail insights and preference extraction:
``mistral`` (today's SDK) or ``openai_compatible`` (any ``/v1/chat/completions`` server such as
vLLM, Ollama or llama.cpp). Unset, it is ``mistral`` in the ``studio`` deployment profile and
``openai_compatible`` in ``selfhosted``. The Mistral provider ignores the other ``LLM_*`` settings.

``LLM_BASE_URL`` is the server's base URL including ``/v1``, local or remote
(e.g. ``http://localhost:11434/v1``). It must use ``https`` unless its host is loopback
(``localhost``, ``127.0.0.1``, ``::1``): prompts carry mail text and the key. ``LLM_ALLOW_INSECURE_HTTP``
is the explicit opt-in for plain ``http`` to another host (e.g. a server on a trusted private
network). ``LLM_API_KEY`` is optional and sent as a bearer token. It lives in its own settings class
read off the event loop by :func:`api_key`, which only the OpenAI-compatible provider calls before
each request: under Mistral
the process never reads an ``llm_api_key`` workspace secret.
``LLM_CHAT_MODELS`` lists the server's chat models, comma-separated; the first one is the chat and
insight default unless ``MAIL_CHAT_MODEL`` or ``MAIL_INSIGHT_MODEL`` is set.
``LLM_THINKING`` decides whether requests ask the server to turn thinking off, whose output the app
drops: ``disabled`` sends DeepSeek's ``"thinking": {"type": "disabled"}``, ``template`` sends
``"chat_template_kwargs": {"enable_thinking": false}`` (vLLM, SGLang or llama.cpp serving a model
whose chat template reads it, such as Qwen3), and ``server`` sends neither and leaves the server's
default. Unset, ``disabled`` applies only to DeepSeek's own API (``api.deepseek.com``) and Moonshot's
(``api.moonshot.ai``, ``api.moonshot.cn``; Kimi K2.6) and Xiaomi's (``api.xiaomimimo.com``; MiMo), whose default thinking mode refuses a request with tools (HTTP 400) unless every earlier assistant message carries
its ``reasoning_content``, which the app does not keep.
``LLM_MAX_TOKENS_FIELD`` names the request field for a token limit (preference extraction asks for
one): ``max_tokens`` or ``max_completion_tokens``. Unset, OpenAI's API (``api.openai.com``) and Azure
OpenAI (``*.openai.azure.com``) get ``max_completion_tokens``, which their reasoning models require,
and every other server ``max_tokens``.
``LLM_STREAM_END`` says how a streamed answer ends: ``done`` (the default) requires the
``data: [DONE]`` line, ``eof`` also accepts a clean close of the response after a successful finish
reason, for servers that never send ``[DONE]`` (Hugging Face Transformers Serve). A stream that
closes before a finish reason still fails either way.
"""

import asyncio
import os
from pathlib import Path
from typing import Annotated, Literal

from env import _mistral_secrets
from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret


class Env(BaseEnv):
    llm_provider: Literal["mistral", "openai_compatible"] | None = None
    llm_base_url: str = ""
    llm_chat_models: str = ""
    llm_allow_insecure_http: bool = False
    llm_thinking: Literal["disabled", "template", "server"] | None = None
    llm_max_tokens_field: Literal["max_tokens", "max_completion_tokens"] | None = None
    llm_stream_end: Literal["done", "eof"] | None = None


class KeyEnv(BaseEnv):
    llm_api_key: Annotated[str | None, WorkspaceSecret()] = None


env = Env()


_found_key: str | None = None


async def api_key() -> str | None:
    """``LLM_API_KEY`` from the environment, ``.env`` or the workspace secrets.

    The lookup runs in a worker thread, because the secrets source blocks in ``urlopen`` (up to its
    timeout) and must not stall the event loop. A key once found is kept for the process. No key is
    looked up again on the next call: the secrets source cannot tell a failed lookup (service out of
    reach) from a secret that does not exist, and caching either would keep an authenticated server
    refusing requests until restart. Repeated lookups stay cheap: the source lists the secret names
    once per process and pauses for 30 seconds after a failed request.
    """
    global _found_key
    if _found_key is None:
        _found_key = await asyncio.to_thread(_lookup) or None
    return _found_key


def _lookup() -> str | None:
    return KeyEnv().llm_api_key or _service_account_lookup()


def _service_account_lookup() -> str | None:
    """``llm_api_key`` read with the worker's service-account token.

    A deployed Studio worker gets its credential as a token file in ``MISTRAL_SA_TOKEN_PATH`` where
    the platform reserves ``MISTRAL_API_KEY``, so the secrets source (which needs the key) reads
    nothing there. Only this one secret is read this way; the file is read on each lookup because the
    platform rotates it. Self-hosted (#255) the app reaches no Studio service, so the profile turns
    this fallback off there, whatever ``MISTRAL_SECRETS_ENABLED`` says."""
    token_path = os.environ.get("MISTRAL_SA_TOKEN_PATH", "").strip()
    enabled = os.environ.get("MISTRAL_SECRETS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
    if not token_path or not enabled or os.environ.get("MISTRAL_API_KEY", "").strip():
        return None
    if _mistral_secrets._bootstrap_profile() == "selfhosted":
        return None
    try:
        token = Path(token_path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not token:
        return None
    api_url = (os.environ.get("MISTRAL_BASE_URL", "").strip() or _mistral_secrets._PUBLIC_API).rstrip("/")
    return _mistral_secrets._workspace(api_url, token).read(["llm_api_key"]).get("llm_api_key") or None
