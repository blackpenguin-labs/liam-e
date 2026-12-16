"""Settings for the speech server behind dictation and read-aloud (``api.audio.provider``).

``AUDIO_PROVIDER`` picks the server: ``mistral`` (Voxtral on ``api.mistral.ai`` with the app's
Mistral credential) or ``openai_compatible`` (any server with OpenAI's ``/v1/audio/transcriptions``
and ``/v1/audio/speech``, such as Speaches or vLLM). Unset, it is ``mistral`` in the ``studio``
deployment profile and ``openai_compatible`` in ``selfhosted``. The Mistral provider ignores the
other ``AUDIO_*`` settings in this module.

``AUDIO_BASE_URL`` is the server's base URL including ``/v1``, local or remote. Like
``LLM_BASE_URL`` it must use ``https`` unless its host is loopback; ``AUDIO_ALLOW_INSECURE_HTTP``
is the explicit opt-in for plain ``http`` to another host (e.g. a container on the same Compose
network). ``AUDIO_API_KEY`` is optional and sent as a bearer token.

The models are ``AUDIO_STT_MODEL`` and ``AUDIO_TTS_MODEL`` (:mod:`env.audio`); with this provider
they are the only models the app sends or accepts. ``AUDIO_TTS_VOICE_DE`` and
``AUDIO_TTS_VOICE_EN`` name the server's voice for each app language; together they are the whole
voice catalogue the settings offer. Live voice mode with this provider also needs a streaming
recognizer (:mod:`env.audio_realtime`).
"""

import asyncio
from typing import Annotated, Literal

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret


class Env(BaseEnv):
    audio_provider: Literal["mistral", "openai_compatible"] | None = None
    audio_base_url: str = ""
    audio_allow_insecure_http: bool = False
    audio_tts_voice_de: str = ""
    audio_tts_voice_en: str = ""


class KeyEnv(BaseEnv):
    audio_api_key: Annotated[str | None, WorkspaceSecret()] = None


env = Env()

_found_key: str | None = None


async def api_key() -> str | None:
    """``AUDIO_API_KEY`` from the environment, ``.env``, a ``_FILE`` or the workspace secrets.

    Read in a worker thread, because the secrets source may block on the network. A key once found
    is kept for the process; a missing one is looked up again on the next call.
    """
    global _found_key
    if _found_key is None:
        _found_key = await asyncio.to_thread(lambda: KeyEnv().audio_api_key) or None
    return _found_key
