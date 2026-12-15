"""The owner's audio switches and stored device-check results: read on every audio request.

A missing row means every switch is off and no check has run, and reading never creates one.
There is deliberately no cache: every gated audio request reads the one row, so a change committed
here applies to the next request on every app instance.

Turning a switch off is one upsert with no revision check, like the agent access switch
(:mod:`db.accessors.agent_access`): it always succeeds and always advances the revision under the
row lock, even when the switch is already off or no row exists yet, so a turn-on still holding an
older revision can never undo it. Turning a switch on is a compare-and-swap on ``revision`` under
the same row lock; the caller's ``ready`` check runs on the locked row, so it sees the device-check
results that are current at that moment. Storing a result takes the same row lock and leaves the
revision and the switches unchanged.
"""

from collections.abc import Callable
from typing import Any, Literal, get_args

from sqlalchemy import case, null, select
from sqlalchemy.dialects.postgresql import insert

from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.audio_settings import AudioSettings
from db.models.prompt_template import OWNER_SCOPE

AudioFeature = Literal["voice_mode", "dictation", "read_aloud"]
FEATURES: frozenset[str] = frozenset(get_args(AudioFeature))


class StaleRevision(Exception):
    """The caller's expected revision no longer matches the stored one."""


class NotReady(Exception):
    """The feature's device-check results do not allow turning it on."""


def _feature(feature: str) -> str:
    if feature not in FEATURES:
        raise ValueError("unknown audio feature")
    return feature


async def state() -> AudioSettings:
    """The current row, or the all-off default (revision 1) when no row exists yet."""
    async with get_session_maker()() as session:
        return await session.get(AudioSettings, OWNER_SCOPE) or AudioSettings()


async def is_enabled(feature: AudioFeature) -> bool:
    """Whether one switch is on; a missing row is off."""
    column = getattr(AudioSettings, _feature(feature))
    async with get_session_maker()() as session:
        enabled = (
            await session.execute(select(column).where(AudioSettings.owner_scope == OWNER_SCOPE))
        ).scalar_one_or_none()
    return enabled is True


async def disable(feature: AudioFeature) -> AudioSettings:
    """Turn one switch off and advance the revision. No revision check; it always succeeds.

    A missing row is created with everything off and revision 2, one past the implicit revision 1
    a page shows before any row exists, so a turn-on still expecting revision 1 fails.
    """
    column = getattr(AudioSettings, _feature(feature))
    now = utcnow()
    async with get_session_maker().begin() as session:
        await session.execute(
            insert(AudioSettings)
            .values(owner_scope=OWNER_SCOPE, revision=2, changed_at=None)
            .on_conflict_do_update(
                index_elements=[AudioSettings.owner_scope],
                set_={
                    feature: False,
                    "revision": AudioSettings.revision + 1,
                    "changed_at": case((column.is_(True), now), else_=AudioSettings.changed_at),
                },
            )
        )
        return await session.get(AudioSettings, OWNER_SCOPE, populate_existing=True)


async def enable(
    feature: AudioFeature, expected_revision: int, ready: Callable[[AudioSettings], bool],
) -> AudioSettings:
    """Turn one switch on while the caller holds the current revision and ``ready`` accepts the row.

    A missing row is created all off with revision 1 first, so the first turn-on expects revision 1.
    The revision is checked before ``ready``. Turning on a switch that is already on with the
    current revision changes nothing but still requires ``ready``.
    """
    _feature(feature)
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("expected_revision must be a positive integer")
    async with get_session_maker().begin() as session:
        await session.execute(
            insert(AudioSettings).values(owner_scope=OWNER_SCOPE, revision=1).on_conflict_do_nothing()
        )
        row = await session.get(AudioSettings, OWNER_SCOPE, with_for_update=True, populate_existing=True)
        if row.revision != expected_revision:
            raise StaleRevision(expected_revision)
        if not ready(row):
            raise NotReady(feature)
        if not getattr(row, feature):
            setattr(row, feature, True)
            row.revision += 1
            row.changed_at = utcnow()
        return row


async def _record(values: dict[str, dict[str, Any] | None]) -> AudioSettings:
    # SQL NULL, not a JSON null, for a cleared result.
    stored = {name: null() if value is None else value for name, value in values.items()}
    async with get_session_maker().begin() as session:
        statement = insert(AudioSettings).values(owner_scope=OWNER_SCOPE, revision=1, **stored)
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=[AudioSettings.owner_scope],
                set_={name: getattr(statement.excluded, name) for name in values},
            )
        )
        return await session.get(AudioSettings, OWNER_SCOPE, populate_existing=True)


async def record_probes(
    *, stt: dict[str, Any] | None, tts: dict[str, Any] | None, live: dict[str, Any] | None = None,
) -> AudioSettings:
    """Store the latest model probe results for every capability; switches and revision stay.

    ``None`` clears a capability's result, for a probe that could not run at all.
    """
    return await _record({"stt_probe": stt, "tts_probe": tts, "live_probe": live})


async def record_upload_limit(result: dict[str, Any]) -> AudioSettings:
    """Store the latest passed upload-limit check; switches and revision stay."""
    return await _record({"upload_limit": result})
