"""Stateless speech inference with fixed provider paths and bounded responses.

:class:`MistralAudio` calls Voxtral on ``api.mistral.ai`` with the app's Mistral credential.
:class:`OpenAICompatibleAudio` calls ``AUDIO_BASE_URL`` with OpenAI's ``/audio/transcriptions``
(a JSON ``text``) and ``/audio/speech`` (the MP3 bytes themselves) for self-hosted servers (#257).
``get_audio_provider()`` picks one by :func:`api.audio.server.provider_name`. Both send only the
configured model, apply the same size and time bounds and answer with the same refusal codes;
neither logs audio, text or the key.
"""

import asyncio
import base64
import json
import os
import re
from typing import Any, Protocol

import httpx

from api.audio import server
from api.audio.capabilities import SpeechLimitsOut
from api.audio.errors import audio_error
from api.audio.pace import paced_text
from api.llm import LLMConfigurationError, check_base_url, is_loopback
from api.llm.openai_compatible import _checked_key, _quiet_transport, _ssl_context
import env.audio_server as audio_server_settings
from env.audio_server import env as server_env
from utils.mistral import MistralNotConfiguredError, mistral_app_token

_TRANSCRIPTION_TIMEOUT = 20
_MAX_TRANSCRIPTION_RESPONSE = 256 * 1024
# Speech pace for servers without Mistral's pace tags, as OpenAI's ``speed``.
_SPEEDS = {"slow": 0.85, "fast": 1.15}


class AudioProvider(Protocol):
    async def transcribe(self, data: bytes, *, kind: str, model: str, language: str | None) -> tuple[str, str]: ...

    async def synthesize(self, text: str, *, model: str, limits: SpeechLimitsOut, locale: str = "en",
                         pace: str = "normal", voice: str | None = None) -> bytes: ...


async def _post(client: httpx.AsyncClient, path: str, *, headers: dict[str, str], timeout: int,
                max_response_bytes: int, **payload: Any) -> bytes:
    """The bounded body of a 200 answer; fixed refusal codes for everything else."""
    async with client.stream("POST", path, headers=headers, **payload) as response:
        if response.status_code == 429:
            raise audio_error("audio_rate_limited")
        if response.status_code in {408, 504}:
            raise audio_error("audio_timeout")
        if response.status_code != 200:
            raise audio_error("audio_unavailable")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > max_response_bytes:
                raise audio_error("audio_unavailable")
            body.extend(chunk)
    return bytes(body)


def _json_object(body: bytes) -> dict:
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        raise audio_error("audio_unavailable") from None
    if not isinstance(parsed, dict):
        raise audio_error("audio_unavailable")
    return parsed


def _checked_mp3(audio: bytes, limits: SpeechLimitsOut) -> bytes:
    if not 4 <= len(audio) <= limits.max_response_bytes:
        raise audio_error("audio_unavailable")
    if not audio.startswith(b"ID3") and not (audio[0] == 0xFF and audio[1] & 0xE0 == 0xE0):
        raise audio_error("audio_unavailable")
    return audio


def _transcript(text: Any) -> str:
    if not isinstance(text, str):
        raise audio_error("audio_unavailable")
    if not text.strip():
        raise audio_error("audio_empty")
    return text.strip()


async def _audio_request(path: str, *, timeout: int, max_response_bytes: int, **payload: Any) -> dict:
    try:
        async with asyncio.timeout(timeout):
            token = mistral_app_token()
            async with httpx.AsyncClient(
                base_url="https://api.mistral.ai", timeout=timeout, trust_env=False, follow_redirects=False,
            ) as client:
                body = await _post(client, path, headers={"Authorization": f"Bearer {token}"}, timeout=timeout,
                                   max_response_bytes=max_response_bytes, **payload)
    except (TimeoutError, httpx.TimeoutException):
        raise audio_error("audio_timeout") from None
    except (MistralNotConfiguredError, httpx.HTTPError, ValueError):
        raise audio_error("audio_unavailable") from None
    return _json_object(body)


class MistralAudio:
    async def transcribe(
        self, data: bytes, *, kind: str, model: str, language: str | None,
    ) -> tuple[str, str]:
        form = {"model": model}
        if language is not None:
            form["language"] = language
        result = await _audio_request(
            "/v1/audio/transcriptions", timeout=_TRANSCRIPTION_TIMEOUT,
            max_response_bytes=_MAX_TRANSCRIPTION_RESPONSE, data=form,
            files={"file": (f"recording.{kind}", data, f"audio/{kind}")},
        )
        text, reported_model = result.get("text"), result.get("model")
        if (not isinstance(text, str) or not isinstance(reported_model, str)
                or not re.fullmatch(server.MISTRAL_MODEL_PATTERN, reported_model)):
            raise audio_error("audio_unavailable")
        return _transcript(text), reported_model

    async def synthesize(self, text: str, *, model: str, limits: SpeechLimitsOut, locale: str = "en", pace: str = "normal", voice: str | None = None) -> bytes:
        voice = voice or server.MISTRAL_DEFAULT_VOICES["de" if locale == "de" else "en"]
        try:
            text = paced_text(text, pace, limits.max_input_characters)
        except ValueError:
            raise audio_error("audio_text_too_long") from None
        encoded_limit = 4 * ((limits.max_response_bytes + 2) // 3)
        result = await _audio_request(
            "/v1/audio/speech", timeout=limits.timeout_seconds, max_response_bytes=encoded_limit + 8192,
            json={"input": text, "model": model, "voice_id": voice, "response_format": "mp3"},
        )
        encoded = result.get("audio_data")
        if not isinstance(encoded, str) or len(encoded) > encoded_limit:
            raise audio_error("audio_unavailable")
        try:
            audio = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise audio_error("audio_unavailable") from None
        return _checked_mp3(audio, limits)


class OpenAICompatibleAudio:
    """OpenAI's audio endpoints at ``AUDIO_BASE_URL``; a loopback server is reached without a proxy."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport

    async def _request(self, path: str, *, timeout: int, max_response_bytes: int, **payload: Any) -> bytes:
        try:
            async with asyncio.timeout(timeout):
                url = check_base_url(
                    server_env.audio_base_url, prefix="AUDIO", allow_insecure_http=server_env.audio_allow_insecure_http,
                    missing="AUDIO_BASE_URL is required for AUDIO_PROVIDER=openai_compatible",
                )
                headers = {}
                key = await audio_server_settings.api_key()
                if key:
                    headers["Authorization"] = f"Bearer {_checked_key(key)}"
                direct = is_loopback(url)
                verify: Any = True
                if direct:
                    # As httpx would with trust_env: SSL_CERT_FILE alone when set, otherwise SSL_CERT_DIR.
                    cafile = os.environ.get("SSL_CERT_FILE") or None
                    capath = None if cafile else os.environ.get("SSL_CERT_DIR") or None
                    if cafile or capath:
                        verify = _ssl_context(cafile, capath)
                # As for the chat provider, the HTTP stack logs nothing about these requests (#296).
                with _quiet_transport():
                    async with httpx.AsyncClient(
                        base_url=url.rstrip("/") + "/", timeout=timeout, transport=self.transport,
                        trust_env=not direct, verify=verify, follow_redirects=False,
                    ) as client:
                        return await _post(client, path, headers=headers, timeout=timeout,
                                           max_response_bytes=max_response_bytes, **payload)
        except (TimeoutError, httpx.TimeoutException):
            raise audio_error("audio_timeout") from None
        except (LLMConfigurationError, httpx.HTTPError, ValueError, OSError):
            raise audio_error("audio_unavailable") from None

    async def transcribe(
        self, data: bytes, *, kind: str, model: str, language: str | None,
    ) -> tuple[str, str]:
        if not server.valid_model(model):
            raise audio_error("audio_unavailable")
        form = {"model": model, "response_format": "json"}
        if language is not None:
            form["language"] = language
        body = await self._request(
            "audio/transcriptions", timeout=_TRANSCRIPTION_TIMEOUT, max_response_bytes=_MAX_TRANSCRIPTION_RESPONSE,
            data=form, files={"file": (f"recording.{kind}", data, f"audio/{kind}")},
        )
        # OpenAI's answer names no model: the one the app sent is the one that answered.
        return _transcript(_json_object(body).get("text")), model

    async def synthesize(self, text: str, *, model: str, limits: SpeechLimitsOut, locale: str = "en", pace: str = "normal", voice: str | None = None) -> bytes:
        if not server.valid_model(model):
            raise audio_error("audio_unavailable")
        voice = voice or server.default_voices()["de" if locale == "de" else "en"]
        if not voice:
            raise audio_error("audio_unavailable")
        try:
            # Mistral's pace tags would be read aloud here: the pace goes into "speed" instead.
            text = paced_text(text, "normal", limits.max_input_characters)
        except ValueError:
            raise audio_error("audio_text_too_long") from None
        if pace not in ("slow", "normal", "fast"):
            raise audio_error("audio_text_too_long")
        request: dict[str, Any] = {"model": model, "input": text, "voice": voice, "response_format": "mp3"}
        if pace in _SPEEDS:
            request["speed"] = _SPEEDS[pace]
        audio = await self._request(
            "audio/speech", timeout=limits.timeout_seconds, max_response_bytes=limits.max_response_bytes, json=request,
        )
        return _checked_mp3(audio, limits)


def get_audio_provider() -> AudioProvider:
    return OpenAICompatibleAudio() if server.provider_name() == "openai_compatible" else MistralAudio()
