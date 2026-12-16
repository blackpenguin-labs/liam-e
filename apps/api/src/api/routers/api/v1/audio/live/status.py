"""Report whether voice mode may run, to the bound owner's own browser origin."""
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from api.audio.live_access import live_voice_allowed, live_voice_covers
from api.audio.server import own_server
from api.locales import resolve_locale

router = APIRouter()


class LiveStatus(BaseModel):
    available: bool
    # With an own recognizer the overlay shows the words while they are spoken.
    shows_words: bool = False


@router.post('', operation_id='audio_live_status', response_model_exclude_defaults=True)
async def status(request: Request, response: Response, locale: Literal['de', 'en'] | None = None) -> LiveStatus:
    """`locale` is the browser's language, the hint the transcription socket gets as well."""
    response.headers['Cache-Control'] = 'no-store'
    available = await live_voice_allowed(request)
    if not available or not own_server():
        return LiveStatus(available=available)
    available = await live_voice_covers(await resolve_locale(locale))
    return LiveStatus(available=available, shows_words=available)
