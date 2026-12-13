"""Sectioned personalization settings, serialized with preference resolution/mutations."""
from sqlalchemy import text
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


# Tells the database trigger ``personalization_legacy_writer`` (migration 41d0babf1b41) that this
# transaction writes the recipient columns; any other writer is code from before them.
RECIPIENT_WRITER = "SELECT set_config('liam.preference_writer', 'recipient', true)"


async def update_settings(expected_version, *, recipient=None, **changes):
    """Apply opt-in changes. Turning an opt-in on binds it to ``recipient``, the model recipient the
    UI named; turning it on again under a new recipient rebinds it (suggestions get a new activation,
    so messages stored before this consent never qualify)."""
    from db.accessors.user_preference import InvalidPreference, lock, revoke
    if not changes or set(changes) - {'use_preferences', 'suggest_preferences'} or any(type(v) is not bool for v in changes.values()):
        raise InvalidPreference
    async with get_session_maker()() as session:
        await lock(session)
        await session.execute(text(RECIPIENT_WRITER))
        row = await settings_in_session(session)
        if row.version != expected_version:
            raise StaleVersion
        if True in changes.values() and not recipient:
            raise InvalidPreference
        use, suggest = changes.get('use_preferences'), changes.get('suggest_preferences')
        if use is False or (use is True and row.preferences_recipient is not None and row.preferences_recipient != recipient):
            # Off, or rebound to another recipient: turns that loaded preferences for the old one end.
            await revoke(session)
        if suggest is True and row.suggestion_recipient != recipient:
            row.suggestion_activation = new_id()
            row.suggestion_activated_at = utcnow()
        # The grant is the recipient column. The legacy flags stay off: the code before the recipient
        # binding reads only them, with whatever endpoint it is configured for, so no grant may show
        # there (the database trigger enforces this too).
        if use is not None:
            row.preferences_recipient = recipient if use else None
        if suggest is not None:
            row.suggestion_recipient = recipient if suggest else None
        row.use_preferences = row.suggest_preferences = False
        row.version += 1
        await session.commit()
        return row
