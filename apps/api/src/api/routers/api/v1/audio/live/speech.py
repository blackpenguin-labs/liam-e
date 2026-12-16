"""Stream speech for a saved, authorized assistant response."""
import asyncio
import logging
from collections.abc import AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from api.audio.errors import NO_STORE, audio_error
from api.audio.live_access import live_voice_allowed, live_voice_covers
from api.audio.live_own import own_live
from api.audio.live_provider import LiveAudioError, mistral_live
from api.audio.pace import paced_text
from api.audio.server import own_server
from api.locales import resolve_locale
from db.accessors import ui_settings
from api.routers.api.v1.audio.speech import SpeechReference, _speech_reference, _visible_reply

logger = logging.getLogger(__name__)
router = APIRouter()
MAX_SPEECH_BYTES = 24_000_000  # float32 PCM: same duration budget as 12 MB of 16-bit PCM


@router.post(
    '', operation_id='audio_live_speech', response_class=StreamingResponse,
    summary='Stream PCM speech for a saved assistant reply while voice mode is on',
    openapi_extra={'requestBody': {'required': True, 'content': {
        'application/json': {'schema': SpeechReference.model_json_schema()},
    }}},
    responses={200: {'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}}}},
)
async def synthesize(request: Request) -> StreamingResponse:
    if not await live_voice_allowed(request):
        raise audio_error('audio_unavailable')
    reference = await _speech_reference(request)
    try:
        text = await _visible_reply(reference)
    except (SQLAlchemyError, OSError):
        raise audio_error('audio_unavailable') from None
    if len(text) > 8000:
        raise audio_error('audio_text_too_long')

    locale = await resolve_locale(reference.locale)
    if not await live_voice_covers(locale):
        raise audio_error('audio_unavailable')
    pace = (await ui_settings.get_or_create()).speech_pace
    own = own_server()
    try:
        # An own server would read Mistral's pace tags aloud; it gets the pace itself.
        text = paced_text(text, 'normal' if own else pace, 8000)
    except ValueError:
        raise audio_error("audio_text_too_long") from None

    async def allowed() -> bool:
        # An own server gets the reply piece by piece, so turning voice mode off stops the rest.
        return await live_voice_allowed(request)

    async def frames() -> AsyncIterator[bytes]:
        total = 0
        try:
            live = (own_live('speech', locale=locale, pace=pace, allowed=allowed) if own
                    else mistral_live('speech', locale=locale))
            async with asyncio.timeout(60), live as session:
                await session.append(text)
                await session.finish()
                # StreamingResponse owns disconnect detection and cancels this iterator.
                while True:
                    chunk = await session.receive()
                    if chunk is None:
                        return
                    total += len(chunk)
                    if total > MAX_SPEECH_BYTES:
                        raise RuntimeError('audio_unavailable')
                    yield chunk
        except Exception as error:
            # Fixed classification only; never log provider payloads, transcripts or exception text.
            code = 'provider_protocol' if isinstance(error, LiveAudioError) else 'timeout' if isinstance(error, TimeoutError) else 'stream_failure'
            logger.warning('live speech failed code=%s class=%s', code, type(error).__name__)
            raise RuntimeError('audio_unavailable') from None

    return StreamingResponse(frames(), media_type='application/octet-stream', headers=NO_STORE)
