"""Which speech server dictation and read-aloud use, and which models and voices it accepts.

``mistral`` is Voxtral on ``api.mistral.ai``; ``openai_compatible`` is any server with OpenAI's
``/v1/audio/transcriptions`` and ``/v1/audio/speech`` at ``AUDIO_BASE_URL`` (#257). Settings:
:mod:`env.audio_server` and :mod:`env.audio`. Nothing here contacts a server.

Model IDs are checked per provider. Mistral accepts only ``voxtral-…`` IDs. The OpenAI-compatible
provider accepts exactly the configured ``AUDIO_STT_MODEL`` and ``AUDIO_TTS_MODEL``, which must be
plain IDs (letters, digits, ``.``, ``_``, ``:``, ``/``, ``-``; at most 128 characters, as in
``Systran/faster-whisper-small``).

Live voice mode runs on Mistral's realtime API in the ``studio`` profile. With the OpenAI-compatible
provider it runs on the owner's own servers in either profile, once a streaming recognizer is
configured (:mod:`env.audio_realtime`). The ``selfhosted`` profile never uses Mistral's, even with
``AUDIO_PROVIDER=mistral`` (#296).

:func:`fingerprint` and :func:`realtime_fingerprint` name the servers without credentials; a stored
device check counts only for the server it ran against.
"""

import hashlib
import re
from typing import Literal
from urllib.parse import urlsplit

from api.llm import LLMConfigurationError, check_base_url
from env.audio import env as audio_env
from env.audio_realtime import env as realtime_env
from env.audio_server import env as server_env
from env.deployment import env as deployment_env

AudioProviderName = Literal["mistral", "openai_compatible"]

# Any model ID the app stores or returns: a plain identifier, never free text.
MODEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"
MISTRAL_MODEL_PATTERN = r"^voxtral-[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}$"
VOICE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$"
MISTRAL_DEFAULT_VOICES = {"de": "voice_481", "en": "voice_478"}


def provider_name() -> AudioProviderName:
    if server_env.audio_provider:
        return server_env.audio_provider
    return "openai_compatible" if deployment_env.deployment_profile == "selfhosted" else "mistral"


def own_server() -> bool:
    return provider_name() != "mistral"


def realtime_base_url() -> str:
    """``AUDIO_REALTIME_BASE_URL`` checked like ``AUDIO_BASE_URL``; raises LLMConfigurationError."""
    return check_base_url(
        realtime_env.audio_realtime_base_url, prefix="AUDIO_REALTIME",
        allow_insecure_http=realtime_env.audio_realtime_allow_insecure_http,
        missing="AUDIO_REALTIME_BASE_URL is required for voice mode with AUDIO_PROVIDER=openai_compatible",
    )


def live_voice_supported() -> bool:
    """Whether the settings offer live voice mode at all; own servers also need their device check."""
    if not own_server():
        return deployment_env.deployment_profile != "selfhosted"
    try:
        realtime_base_url()
    except LLMConfigurationError:
        return False
    return re.fullmatch(MODEL_PATTERN, realtime_env.audio_realtime_model) is not None


def fingerprint() -> str:
    """``mistral`` or ``openai_compatible:<digest>``: a fixed-length SHA-256 digest of the canonical
    ``<scheme>://<host>[:<port>]<path>``, so neither a routing token in the path nor the URL is stored."""
    return _fingerprint(server_env.audio_base_url) if own_server() else "mistral"


def realtime_fingerprint() -> str:
    """The streaming recognizer's fingerprint, in the form of :func:`fingerprint`."""
    return _fingerprint(realtime_env.audio_realtime_base_url)


def _fingerprint(url: str) -> str:
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "openai_compatible:invalid"
    if ":" in host:
        host = f"[{host}]"
    canonical = f"{parts.scheme.lower()}://{host}{port}{parts.path.rstrip('/')}"
    return f"openai_compatible:{hashlib.sha256(canonical.encode()).hexdigest()}"


def valid_model(model: str) -> bool:
    """Whether ``model`` may be sent to the configured speech server or accepted from it."""
    if provider_name() == "mistral":
        return re.fullmatch(MISTRAL_MODEL_PATTERN, model) is not None
    return re.fullmatch(MODEL_PATTERN, model) is not None and model in {audio_env.audio_stt_model, audio_env.audio_tts_model}


def default_voices() -> dict[Literal["de", "en"], str]:
    """The voice per app language; an empty string when the OpenAI-compatible voice is not set or invalid."""
    if provider_name() == "mistral":
        return dict(MISTRAL_DEFAULT_VOICES)
    configured = {"de": server_env.audio_tts_voice_de.strip(), "en": server_env.audio_tts_voice_en.strip()}
    return {locale: voice if re.fullmatch(VOICE_PATTERN, voice) else "" for locale, voice in configured.items()}
