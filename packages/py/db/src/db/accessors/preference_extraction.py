"""Once-only extraction claims and opt-in/suppression checks under the preference lock."""
import json
from db.engine import get_session_maker
from db.accessors import preference_candidate as candidates, user_preference as preferences
from db.accessors.personalization_settings import settings_in_session
from db.models.personalization_settings import PersonalizationSettings
from db.models.preference_extraction import PreferenceExtraction
from db.models.chat_context import ChatContext
from db.models.preference_candidate import PreferenceCandidate
from db.models.preference_revision import PreferenceRevision
from db.models.user_preference import UserPreference
from db.models.prompt_template import OWNER_SCOPE
from sqlalchemy import select


async def eligible(session, conversation_id, message_id, recipient=None):
    """``recipient`` (the configured model recipient) must be the one the suggestions were turned on
    for; None skips that check (only the final store, after the claim checked it)."""
    settings = await settings_in_session(session)
    message = await candidates.source(session, conversation_id, message_id)
    if (settings.suggestion_recipient is None or not settings.suggestion_activation
            or (recipient is not None and settings.suggestion_recipient != recipient)
            or settings.suggestion_activated_at is None
            or message.created_at <= settings.suggestion_activated_at
            or not 0 < len(message.content) <= 2000):
        return None
    return settings, message


async def claim(conversation_id, message_id, version, recipient=None):
    async with get_session_maker()() as session:
        # Every chat turn calls this; with suggestions off, skip the shared preference lock.
        # A message stored before a concurrent opt-in never qualifies. The column read keeps
        # the row out of the identity map, so the locked check below reads it again.
        enabled = (await session.execute(select(PersonalizationSettings.suggestion_recipient).where(
            PersonalizationSettings.owner_scope == OWNER_SCOPE))).scalar()
        if not enabled:
            return None
        # End the read before taking the lock: holding the table's share lock while waiting for
        # 380038 would deadlock with a writer (the downgrade) that takes 380038 first. The locked
        # check below reads everything again.
        await session.rollback()
        await preferences.lock(session)
        result = await eligible(session, conversation_id, message_id, recipient)
        if result is None or await session.get(PreferenceExtraction, (message_id, version)):
            return None
        settings, message = result
        activation = settings.suggestion_activation
        session.add(PreferenceExtraction(source_message_id=message_id, extractor_version=version, activation=activation))
        await session.commit()
        return activation, message.content


async def still_eligible(conversation_id, message_id, version, activation, recipient=None):
    """Whether a claimed message may still go to ``recipient``: suggestions are on for it, under the
    same activation, and the claim is unconsumed. Read-only."""
    async with get_session_maker()() as session:
        result = await eligible(session, conversation_id, message_id, recipient)
        claim = await session.get(PreferenceExtraction, (message_id, version))
        return (result is not None and claim is not None and claim.activation == activation
                and result[0].suggestion_activation == activation)


async def store(conversation_id, message_id, version, activation, items):
    async with get_session_maker()() as session:
        await preferences.lock(session)
        result = await eligible(session, conversation_id, message_id)
        claim = await session.get(PreferenceExtraction, (message_id, version))
        if result is None or claim is None or claim.activation != activation:
            return
        settings, message = result
        if settings.suggestion_activation != activation:
            return
        # Consume the result slot while retaining the durable once-only claim.
        claim.activation = ''
        context = await session.get(ChatContext, message.context_id) if message.context_id else None
        scope = json.loads(context.account_scope_json) if context else {}
        selection = scope.get('selection')
        for item in items:
            account = selection if item.scope == 'account' else '*'
            if not account or (account != '*' and account not in scope.get('account_ids', [])):
                continue
            # Pending suggestions and stored (including paused) values add no information.
            duplicate = (await session.execute(select(PreferenceCandidate.id).where(
                PreferenceCandidate.owner_scope == OWNER_SCOPE,
                PreferenceCandidate.key == item.key, PreferenceCandidate.scope == account,
                PreferenceCandidate.value == item.value, PreferenceCandidate.status == 'pending',
            ))).first()
            if duplicate:
                continue
            stored = (await session.execute(select(UserPreference.id).join(
                PreferenceRevision, UserPreference.revision_id == PreferenceRevision.id
            ).where(
                UserPreference.owner_scope == OWNER_SCOPE,
                UserPreference.key == item.key, UserPreference.scope == account,
                UserPreference.status.in_(['active', 'paused']),
                PreferenceRevision.removed.is_(False), PreferenceRevision.value == item.value,
            ))).first()
            if stored:
                continue
            await candidates.create(session, conversation_id=conversation_id,
                source_message_id=message_id, key=item.key, scope=account, value=item.value,
                origin='extractor')
        await session.commit()
