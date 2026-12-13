"""Sectioned personalization settings, serialized with preference resolution/mutations."""
from db.engine import get_session_maker
from db.models._common import new_id, utcnow
from db.models.personalization_settings import PersonalizationSettings
from db.models.prompt_template import OWNER_SCOPE
from db.accessors.prompt_template import StaleVersion


async def settings_in_session(session):
    row = await session.get(PersonalizationSettings, OWNER_SCOPE)
    if row is None:
        row = PersonalizationSettings()
        session.add(row)
        await session.flush()
    return row


async def settings():
    from db.accessors.user_preference import lock
    async with get_session_maker()() as session:
        await lock(session)
        row = await settings_in_session(session)
        await session.commit()
        return row


async def update_settings(expected_version, *, recipient=None, **changes):
    """Apply opt-in changes. Turning an opt-in on binds it to ``recipient``, the model recipient the
    UI named; turning it on again under a new recipient rebinds it (suggestions get a new activation,
    so messages stored before this consent never qualify)."""
    from db.accessors.user_preference import InvalidPreference, lock, revoke
    if not changes or set(changes) - {'use_preferences', 'suggest_preferences'} or any(type(v) is not bool for v in changes.values()):
        raise InvalidPreference
    async with get_session_maker()() as session:
        await lock(session)
        row = await settings_in_session(session)
        if row.version != expected_version:
            raise StaleVersion
        if changes.get('use_preferences') is False or (
                changes.get('use_preferences') is True and row.use_preferences and row.preferences_recipient != recipient):
            # Off, or rebound to another recipient: turns that loaded preferences for the old one end.
            await revoke(session)
        if changes.get('suggest_preferences') is True and (not row.suggest_preferences or row.suggestion_recipient != recipient):
            row.suggestion_activation = new_id()
            row.suggestion_activated_at = utcnow()
            row.suggestion_recipient = recipient
        if changes.get('use_preferences') is True:
            row.preferences_recipient = recipient
        for key, value in changes.items():
            setattr(row, key, value)
        row.version += 1
        await session.commit()
        return row
