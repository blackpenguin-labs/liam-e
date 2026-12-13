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
"""

import asyncio
from typing import Annotated, Literal

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret


class Env(BaseEnv):
    llm_provider: Literal["mistral", "openai_compatible"] | None = None
    llm_base_url: str = ""
    llm_chat_models: str = ""
    llm_allow_insecure_http: bool = False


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
        _found_key = await asyncio.to_thread(lambda: KeyEnv().llm_api_key) or None
    return _found_key
