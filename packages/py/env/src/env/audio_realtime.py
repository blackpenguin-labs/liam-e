"""Settings for the streaming recognizer behind self-hosted live voice mode (``api.audio.recognizer``).

They count only with ``AUDIO_PROVIDER=openai_compatible`` (:mod:`env.audio_server`); Mistral's voice
mode ignores them. Without ``AUDIO_REALTIME_BASE_URL`` and ``AUDIO_REALTIME_MODEL`` voice mode stays
off and dictation and read-aloud keep working.

``AUDIO_REALTIME_BASE_URL`` is the base URL including ``/v1`` of a server with an OpenAI-style
``/v1/realtime?intent=transcription`` WebSocket, such as llama.cpp's ``llama-server``. It is written
as an ``http`` or ``https`` URL and follows the rules of ``AUDIO_BASE_URL``: ``https`` unless the host
is loopback, or ``AUDIO_REALTIME_ALLOW_INSECURE_HTTP`` as the explicit opt-in for plain ``http``.
``AUDIO_REALTIME_API_KEY`` is optional and sent as a bearer token.

``AUDIO_REALTIME_SILENCE_MS`` is how long a pause must last before it ends the owner's turn.
"""

import asyncio
from typing import Annotated

from pydantic import Field

from env._base import BaseEnv
from env._mistral_secrets import WorkspaceSecret


class Env(BaseEnv):
    audio_realtime_base_url: str = ""
    audio_realtime_model: str = ""
    audio_realtime_allow_insecure_http: bool = False
    audio_realtime_silence_ms: int = Field(default=500, ge=200, le=3000)


class KeyEnv(BaseEnv):
    audio_realtime_api_key: Annotated[str | None, WorkspaceSecret()] = None


env = Env()

_found_key: str | None = None


async def api_key() -> str | None:
    """``AUDIO_REALTIME_API_KEY``, resolved and kept like ``AUDIO_API_KEY`` (:func:`env.audio_server.api_key`)."""
    global _found_key
    if _found_key is None:
        _found_key = await asyncio.to_thread(lambda: KeyEnv().audio_realtime_api_key) or None
    return _found_key
