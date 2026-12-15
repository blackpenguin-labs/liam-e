"""Live voice mode: the owner's voice-mode switch, from the bound owner's own browser origin.

The audio subtree already admits only the bound owner (:mod:`api.audio.access`). Live voice also
needs the voice-mode switch in ``audio_settings``, the request's ``Origin`` to equal the origin in
``AUDIO_STUDIO_OWNER``, and speech servers that offer it: Mistral's, or the owner's own ones with a
passed device check (:func:`api.audio.capabilities.voice_mode_ready`). Everything is read on every
call, so turning the switch off applies to the next request and to the rechecks of a running turn.
A switch that cannot be read counts as off.
"""

import logging

from db.accessors import audio_settings
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import HTTPConnection

from api.audio.capabilities import voice_mode_covers, voice_mode_ready
from api.audio.server import live_voice_supported, own_server
from api.owner_access import owner_binding

_LOG = logging.getLogger(__name__)


async def live_voice_allowed(connection: HTTPConnection) -> bool:
    if not live_voice_supported():
        return False
    owner = owner_binding()
    if owner is None or connection.headers.get("origin") != owner.origin:
        return False
    try:
        if not own_server():
            return await audio_settings.is_enabled("voice_mode")
        row = await audio_settings.state()
    except (SQLAlchemyError, OSError):
        _LOG.warning("live_voice=switch_unavailable")
        return False
    return row.voice_mode is True and voice_mode_ready(row)


async def live_voice_covers(locale: str) -> bool:
    """Whether a turn may run in ``locale``: on own servers only in a language their check passed for."""
    if not own_server():
        return True
    try:
        return voice_mode_covers(await audio_settings.state(), locale)
    except (SQLAlchemyError, OSError):
        _LOG.warning("live_voice=switch_unavailable")
        return False
