"""Live voice mode: the owner's voice-mode switch, from the bound owner's own browser origin.

The audio subtree already admits only the bound owner (:mod:`api.audio.access`). Live voice also
needs the voice-mode switch in ``audio_settings`` and the request's ``Origin`` to equal the origin in
``AUDIO_STUDIO_OWNER``, and a speech server that offers it (only Mistral's, #257). The switch is read on every call, so turning it off applies to the next
request and to the rechecks of a running turn. A switch that cannot be read counts as off.
"""

import logging

from db.accessors import audio_settings
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import HTTPConnection

from api.audio.server import live_voice_supported
from api.owner_access import owner_binding

_LOG = logging.getLogger(__name__)


async def live_voice_allowed(connection: HTTPConnection) -> bool:
    if not live_voice_supported():
        return False
    owner = owner_binding()
    if owner is None or connection.headers.get("origin") != owner.origin:
        return False
    try:
        return await audio_settings.is_enabled("voice_mode")
    except (SQLAlchemyError, OSError):
        _LOG.warning("live_voice=switch_unavailable")
        return False
