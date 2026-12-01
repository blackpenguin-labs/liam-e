"""Report the owner's voice-mode switch to the bound owner's own browser origin."""
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from api.audio.live_access import live_voice_allowed

router = APIRouter()


class LiveStatus(BaseModel):
    available: bool


@router.post('', operation_id='audio_live_status')
async def status(request: Request, response: Response) -> LiveStatus:
    response.headers['Cache-Control'] = 'no-store'
    return LiveStatus(available=await live_voice_allowed(request))
