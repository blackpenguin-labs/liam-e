"""Settings for the chat model provider (``api.llm``).

``LLM_PROVIDER`` picks the provider for chat turns, mail insights and preference extraction:
``mistral`` (today's SDK) or ``openai_compatible`` (any ``/v1/chat/completions`` server such as
vLLM, Ollama or llama.cpp). Unset, it is ``mistral`` in the ``studio`` deployment profile and
``openai_compatible`` in ``selfhosted``. The Mistral provider ignores the other ``LLM_*`` settings.

``LLM_BASE_URL`` is the server's base URL including ``/v1``, local or remote
(e.g. ``http://localhost:11434/v1``). ``LLM_API_KEY`` is optional and sent as a bearer token.
``LLM_CHAT_MODELS`` lists the server's chat models, comma-separated; the first one is the chat and
insight default unless ``MAIL_CHAT_MODEL`` or ``MAIL_INSIGHT_MODEL`` names another model.
"""

from typing import Annotated, Literal

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret


class Env(BaseEnv):
    llm_provider: Literal["mistral", "openai_compatible"] | None = None
    llm_base_url: str = ""
    llm_api_key: Annotated[str | None, WorkspaceSecret()] = None
    llm_chat_models: str = ""


env = Env()
