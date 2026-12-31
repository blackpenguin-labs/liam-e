"""Resolve and persist a turn snapshot under conversation and template locks.

Task provenance is independent of preferences: legacy turns have source=none.
Any task selection change requires a fresh conversation, including expansion.
Task sources must also fit the central mail grant and any focused account.
"""
import json
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from db.accessors import calendar_source, chat_settings, google_tasks_connection, mail_message, user_preference
from db.engine import get_session_maker
from db.models._common import utcnow
from db.models.calendar_occurrence import CalendarOccurrence
from db.models.chat_context import ChatContext
from db.models.chat_conversation import ChatConversation
from db.models.chat_message import ChatMessage
from db.models.mail_message import MailMessage
from db.models.prompt_revision import PromptRevision
from db.models.prompt_template import OWNER_SCOPE, PromptTemplate
from db.models.skill_definition import SkillDefinition
from db.models.skill_revision import SkillRevision
from db.accessors.prompt_template import StaleVersion


class PreferencesUnavailable(Exception):
    pass


class ContextUnavailable(Exception):
    pass


class CalendarReferenceUnavailable(Exception):
    pass


class ScopeChange(Exception):
    pass


class RecipientChange(Exception):
    """An earlier turn of the conversation loaded preferences for another model recipient: its
    history (a draft signed with a preference, say) must not be replayed to the current one."""


class SkillNotFound(Exception):
    pass


class SkillRevisionUnavailable(Exception):
    pass


class SkillDisabled(Exception):
    pass


class SkillToolUnavailable(Exception):
    pass


async def lock_skill_revision(session, *, skill_id=None, skill_revision_id=None, registered_tool_names=None):
    """Lock the active skill and verify its allowed tools against the API server registry.

    ``db`` cannot import ``api.skills.TOOL_REGISTRY`` directly, so the API layer supplies
    ``registered_tool_names`` to confirm every tool named in ``revision.allowed_tools_json``
    is implemented in server code. Execution turns remain restricted strictly to the skill
    revision's own ``allowed_tools_json``, never to all registered tools.
    """
    if skill_id is None and skill_revision_id is None:
        return None, None
    if skill_revision_id is not None:
        if not isinstance(skill_revision_id, str) or not skill_revision_id.strip():
            raise SkillRevisionUnavailable
        revision = await session.get(SkillRevision, skill_revision_id.strip())
        if revision is None or revision.removed or revision.owner_scope != OWNER_SCOPE:
            raise SkillRevisionUnavailable
        skill = (await session.execute(select(SkillDefinition).where(
            SkillDefinition.id == revision.skill_id, SkillDefinition.owner_scope == OWNER_SCOPE
        ).with_for_update())).scalar_one_or_none()
        if skill is None:
            raise SkillNotFound
        await session.refresh(revision)
        if revision.removed:
            raise SkillRevisionUnavailable
        if skill_id is not None and skill_id.strip() not in (skill.id, skill.slug):
            raise SkillRevisionUnavailable
        if skill.status != 'active':
            raise SkillDisabled
    else:
        if not isinstance(skill_id, str) or not skill_id.strip():
            raise SkillNotFound
        normalized_skill_id = skill_id.strip()
        skill = (await session.execute(select(SkillDefinition).where(
            SkillDefinition.owner_scope == OWNER_SCOPE,
            (SkillDefinition.id == normalized_skill_id) | (SkillDefinition.slug == normalized_skill_id),
        ).with_for_update())).scalar_one_or_none()
        if skill is None:
            raise SkillNotFound
        if skill.status != 'active':
            raise SkillDisabled
        revision = await session.get(SkillRevision, skill.revision_id)
        if revision is None or revision.removed or revision.skill_id != skill.id:
            raise SkillRevisionUnavailable
    if registered_tool_names is not None:
        try:
            parsed_tools = json.loads(revision.allowed_tools_json or '[]')
        except (TypeError, ValueError) as error:
            raise SkillToolUnavailable from error
        if not isinstance(parsed_tools, list) or not all(isinstance(name, str) and name for name in parsed_tools):
            raise SkillToolUnavailable
        if not set(parsed_tools).issubset(registered_tool_names):
            raise SkillToolUnavailable
    return skill, revision


async def lock_revision(session, revision_id):
    if revision_id is None:
        return None
    revision = await session.get(PromptRevision, revision_id)
    if revision is None or revision.removed or revision.owner_scope != OWNER_SCOPE:
        raise ContextUnavailable
    template = (await session.execute(select(PromptTemplate).where(
        PromptTemplate.id == revision.template_id, PromptTemplate.owner_scope == OWNER_SCOPE
    ).with_for_update())).scalar_one_or_none()
    if template is None:
        raise ContextUnavailable
    await session.refresh(revision)
    if revision.removed:
        raise ContextUnavailable
    return revision


async def configure(conversation_id, expected_version, *, revision_id=None, change_revision=False,
                    model=None, title=None):
    async with get_session_maker()() as session:
        if change_revision:
            await lock_revision(session, revision_id)
        row = (await session.execute(select(ChatConversation).where(
            ChatConversation.id == conversation_id).with_for_update())).scalar_one_or_none()
        if row is None:
            raise ContextUnavailable
        if row.version != expected_version:
            raise StaleVersion
        if change_revision:
            row.prompt_revision_id = revision_id
        if model is not None:
            row.model = model
        if title is not None:
            row.title = title
        row.version += 1
        row.updated_at = utcnow()
        await session.commit()
        return row


async def resolve(*, conversation_id, title, model, revision_id, account_id, app_prompt_version, calendar_source_ids=None,
                  task_source='none', task_source_account_id=None, google_tasks_enabled=False, without_preferences=False, context_message_id=None,
                  context_occurrence_id=None, expected_mail_scope_version=None, skill_id=None, skill_revision_id=None,
                  registered_tool_names=None, preference_recipient=None, routine=None,
                  routine_request: tuple[int, ChatMessage] | None = None):
    """``routine`` is a ``(routine_id, run_id, account_ids)`` triple for the turn of a routine run.

    Such a turn starts its own conversation and never names a focused account or Google Tasks. Its
    stored scopes are a ceiling: ``account_ids`` (``None`` for the whole grant) is intersected with
    the current grant, and calendars that are no longer readable are left out. When none of the
    stored accounts is granted any more, it fails with ``AccountNotGranted``.
    """
    if routine is not None and (conversation_id is not None or account_id is not None or google_tasks_enabled
                                or context_message_id is not None or context_occurrence_id is not None):
        raise ValueError('routine_turn_invalid')
    async with get_session_maker()() as session:
        await user_preference.lock(session)
        grants = await chat_settings.in_session(session)
        if expected_mail_scope_version is not None and expected_mail_scope_version != grants.version:
            raise chat_settings.GrantsChanged
        accounts = await chat_settings.active_ids(session, grants.account_ids)
        account_limit = None
        if routine is not None and routine[2] is not None:
            account_limit = sorted(set(routine[2]))
            accounts = [item for item in accounts if item in account_limit]
            if account_limit and not accounts:
                raise chat_settings.AccountNotGranted
        if routine is not None and task_source_account_id and task_source_account_id not in accounts:
            raise chat_settings.AccountNotGranted
        if account_id is not None and account_id not in accounts:
            raise chat_settings.AccountNotGranted
        if context_message_id is not None:
            source_account = (await session.execute(select(MailMessage.account_id).where(
                mail_message.matches_ids([context_message_id]), MailMessage.account_id.in_(accounts), MailMessage.unverified_connector.is_(False)
            ))).scalar_one_or_none()
            if source_account is None or (account_id is not None and account_id != source_account):
                raise chat_settings.AccountNotGranted
            if conversation_id is None:
                account_id = source_account
        enabled, preference_ids = False, []
        if not without_preferences:
            try:
                enabled, preference_ids = await user_preference.resolve_in_session(session, account_id, recipient=preference_recipient)
            except SQLAlchemyError:
                raise PreferencesUnavailable from None
        # Lock order matches deletion: template before conversation.
        existing = await session.get(ChatConversation, conversation_id) if conversation_id else None
        if conversation_id and existing is None:
            raise ContextUnavailable
        if existing and revision_id is not None:
            raise ValueError("selection_requires_patch")
        selected = existing.prompt_revision_id if existing else revision_id
        revision = await lock_revision(session, selected)
        skill, skill_revision = await lock_skill_revision(
            session, skill_id=skill_id, skill_revision_id=skill_revision_id, registered_tool_names=registered_tool_names
        )
        if existing:
            await session.refresh(existing, with_for_update=True)
            if existing.prompt_revision_id != selected:
                raise StaleVersion
            conversation = existing
        else:
            conversation = ChatConversation(title=title, model=model or "", prompt_revision_id=selected,
                                            routine_id=routine[0] if routine is not None else None)
            session.add(conversation)
        account_scope = {'account_ids': [account_id] if account_id else accounts, 'selection': account_id}
        if account_limit is not None:
            # The ceiling is part of the scope: the turn stays live only while the granted accounts
            # within it are exactly these (``chat_settings.permits_context``).
            account_scope['limit'] = account_limit
        provenance = json.dumps(account_scope)
        # Keep missing or cross-conversation context references as an unverified history.
        history = (await session.execute(select(ChatContext).select_from(ChatMessage).outerjoin(
            ChatContext, (ChatMessage.context_id == ChatContext.id)
            & (ChatMessage.conversation_id == ChatContext.conversation_id)
        ).where(ChatMessage.conversation_id == conversation.id).distinct())).scalars().all() if existing else []
        calendar_ids = await calendar_source.readable_ids(session, calendar_source_ids)
        if routine is not None:
            # A stored calendar that is no longer readable is left out, never a reason to read more.
            calendar_source_ids = None
        bindings = await calendar_source.feed_bindings(session, calendar_ids)
        if context_occurrence_id is not None:
            source_id = await session.scalar(select(CalendarOccurrence.source_id).where(CalendarOccurrence.id == context_occurrence_id))
            if source_id not in calendar_ids:
                raise CalendarReferenceUnavailable
        if calendar_source_ids is not None and set(calendar_ids) != set(calendar_source_ids):
            if history:
                raise ScopeChange
            raise ValueError('calendar_invalid')
        if task_source not in {'none', 'all', 'unlinked', 'account', 'account_and_unlinked'}:
            raise ValueError('task_scope_invalid')
        if (task_source in {'account', 'account_and_unlinked'}) != bool(task_source_account_id):
            raise ValueError('task_scope_invalid')
        if task_source_account_id and task_source_account_id not in account_scope['account_ids']:
            raise ValueError('task_scope_invalid')
        if account_id is not None and task_source != 'none' and (
            task_source not in {'account', 'account_and_unlinked'} or task_source_account_id != account_id
        ):
            raise ValueError('task_scope_invalid')
        if task_source == 'account_and_unlinked' and account_id is None:
            raise ValueError('task_scope_invalid')
        task_scope = {'source': task_source}
        if task_source_account_id:
            task_scope['account_id'] = task_source_account_id
        google_scope = google_tasks_connection.chat_scope(await google_tasks_connection.summary(session)) if google_tasks_enabled else {}
        for prior in history:
            if (prior is None or prior.mail_scope_version != grants.version
                    or json.loads(prior.account_scope_json) != account_scope
                    or sorted(json.loads(prior.calendar_scope_json)) != calendar_ids
                    or calendar_source.stored_feed_bindings(prior) != bindings
                    or json.loads(prior.google_tasks_scope_json) != google_scope
                    or json.loads(prior.task_scope_json) != task_scope):
                raise ScopeChange
            if json.loads(prior.preference_revision_ids_json) and prior.preference_recipient != preference_recipient:
                raise RecipientChange
        conversation.account_scope_json = provenance
        snapshot = ChatContext(conversation_id=conversation.id, prompt_revision_id=selected,
                               prompt_hash=revision.content_hash if revision else None,
                               app_prompt_version=app_prompt_version, account_scope_json=provenance, mail_scope_version=grants.version,
                               calendar_scope_json=json.dumps(calendar_ids), calendar_feed_bindings_json=json.dumps(bindings, sort_keys=True),
                               task_scope_json=json.dumps(task_scope), google_tasks_scope_json=json.dumps(google_scope),
                               preferences_enabled=enabled, preference_revision_ids_json=json.dumps(preference_ids),
                               preference_recipient=preference_recipient if preference_ids else None,
                               skill_id=skill.id if skill else None,
                               skill_revision_id=skill_revision.id if skill_revision else None,
                               skill_hash=skill_revision.content_hash if skill_revision else None,
                               routine_run_id=routine[1] if routine is not None else None)
        session.add(snapshot)
        if routine_request is not None:
            from db.accessors import routine_run

            attempt, request = routine_request
            # The conversation becomes visible with its request and its running claim.
            if not await routine_run.attach_conversation(session, routine[1], attempt, conversation.id):
                raise routine_run.ClaimLost
            request.conversation_id = conversation.id
            request.context_id = snapshot.id
            session.add(request)
        await session.commit()
        return conversation, snapshot, revision.content if revision else None


async def get_context(context_id: str) -> ChatContext | None:
    async with get_session_maker()() as session:
        return await session.get(ChatContext, context_id)


async def get_context_in_session(session, context_id: str) -> ChatContext | None:
    """Read provenance inside a local proposal transaction; never commit here."""
    return await session.get(ChatContext, context_id)


async def get_contexts(context_ids: set[str]) -> dict[str, ChatContext]:
    if not context_ids:
        return {}
    async with get_session_maker()() as session:
        rows = (await session.execute(select(ChatContext).where(ChatContext.id.in_(context_ids)))).scalars().all()
        return {row.id: row for row in rows}


async def replaced_feed_contexts(contexts) -> set[str]:
    scopes = {context.id: json.loads(context.calendar_scope_json) for context in contexts.values()}
    bindings = await calendar_source.feed_bindings(None, {source for ids in scopes.values() for source in ids})
    return {key for key, ids in scopes.items() if
            {source: bindings[source] for source in ids if source in bindings} != calendar_source.stored_feed_bindings(contexts[key])}


async def permits_skill_in_session(session, row: ChatContext | None) -> bool:
    """Verify an active, unremoved skill binding when a turn context names one."""
    if row is None:
        return False
    if row.skill_revision_id is None:
        return row.skill_id is None
    if not row.skill_revision_id.strip():
        return False
    revision = await session.get(SkillRevision, row.skill_revision_id)
    if revision is None or revision.removed or revision.owner_scope != OWNER_SCOPE:
        return False
    skill = await session.get(SkillDefinition, revision.skill_id)
    return bool(skill is not None and skill.owner_scope == OWNER_SCOPE and skill.status == "active")


async def is_live(context_id: str) -> bool:
    async with get_session_maker()() as session:
        row = await session.get(ChatContext, context_id)
        if row is None or row.revoked or not await chat_settings.permits_context(session, row):
            return False
        if not await permits_skill_in_session(session, row):
            return False
        google_scope = json.loads(row.google_tasks_scope_json)
        if google_scope and google_scope != google_tasks_connection.chat_scope(await google_tasks_connection.summary(session)):
            return False
        return await calendar_source.permits_context(session, row)
