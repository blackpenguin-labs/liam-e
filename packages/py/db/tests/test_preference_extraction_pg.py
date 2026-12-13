"""Opt-in, once-only delivery and suppression on real PostgreSQL transactions."""
import asyncio
import os
from types import SimpleNamespace
import pytest
from db.engine import get_session_maker
from db.accessors import preference_extraction as ex, personalization_settings as settings
from db.accessors import preference_candidate as candidates, user_preference as preferences
from db.models.chat_message import ChatMessage

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')
ITEM = SimpleNamespace(key='answer_length', scope='global', value='Kurz')
SERVER = 'openai_compatible:https://model.example.net'


async def source(content='Bitte antworte künftig kurz.', role='user'):
    from db.accessors import chat_context
    conversation, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None,
        revision_id=None, account_id=None, app_prompt_version='test')
    async with get_session_maker()() as session:
        message = ChatMessage(conversation_id=conversation.id, role=role, context_id=context.id, content=content)
        session.add(message)
        await session.commit()
        return conversation.id, message.id


async def toggle(recipient='mistral', **changes):
    row = await settings.settings()
    return await settings.update_settings(row.version, recipient=recipient, **changes)


async def rows():
    async with get_session_maker()() as session:
        return await candidates.list_rows(session)


def test_activation_boundaries_and_independent_switches(pg_db):
    async def run():
        initial = await settings.settings()
        assert not initial.use_preferences and not initial.suggest_preferences
        old = await source()
        enabled = await toggle(suggest_preferences=True)
        assert enabled.suggestion_activation and enabled.preferences_recipient is None
        assert await ex.claim(*old, 1) is None
        new = await source()
        assert await ex.claim(*new, 1)
        await toggle(suggest_preferences=False, use_preferences=True)
        gap = await source()
        again = await toggle(suggest_preferences=True)
        assert again.preferences_recipient == 'mistral' and again.suggestion_activation != enabled.suggestion_activation
        assert await ex.claim(*gap, 1) is None
        assert await ex.claim(*new, 2) is None
    asyncio.run(run())


def test_switch_off_while_claim_waits_for_the_lock_sends_nothing(pg_db, monkeypatch):
    """The unlocked pre-read saw the switch on; the locked check must see it off again."""
    async def run():
        await toggle(suggest_preferences=True)
        ids = await source()
        real_lock, armed = preferences.lock, [True]

        async def switch_off_first(session):
            # The switch takes the same lock, so only the claim's own call switches first.
            if armed and armed.pop():
                await toggle(suggest_preferences=False)
            await real_lock(session)

        monkeypatch.setattr(ex.preferences, 'lock', switch_off_first)
        assert await ex.claim(*ids, 1) is None
        monkeypatch.setattr(ex.preferences, 'lock', real_lock)
        async with get_session_maker()() as session:
            assert await session.get(ex.PreferenceExtraction, (ids[1], 1)) is None
    asyncio.run(run())


def test_concurrent_claims_and_results_store_only_one_set(pg_db):
    async def run():
        await toggle(suggest_preferences=True)
        ids = await source()
        claims = await asyncio.gather(ex.claim(*ids, 1), ex.claim(*ids, 1))
        assert sum(c is not None for c in claims) == 1
        activation, _ = next(c for c in claims if c)
        await asyncio.gather(ex.store(*ids, 1, activation, [ITEM]), ex.store(*ids, 1, activation, [ITEM]))
        result = await rows()
        assert len(result) == 1 and result[0].origin == 'extractor'
        assert result[0].source_message_id == ids[1] and result[0].proposal_id is None
        assert not (await settings.settings()).use_preferences
        assert await preferences.list_preferences() == []
        assert await ex.claim(*ids, 1) is None
        # Another extractor version can claim, but exact duplicate candidates are suppressed.
        activation2, _ = await ex.claim(*ids, 2)
        await ex.store(*ids, 2, activation2, [ITEM])
        assert len(await rows()) == 1
    asyncio.run(run())


@pytest.mark.parametrize('reenable', [False, True])
def test_disable_during_model_call_discards_results(pg_db, reenable):
    async def run():
        await toggle(suggest_preferences=True)
        ids = await source()
        activation, _ = await ex.claim(*ids, 1)
        await toggle(suggest_preferences=False)
        if reenable:
            await toggle(suggest_preferences=True)
        await ex.store(*ids, 1, activation, [ITEM])
        assert await rows() == []
    asyncio.run(run())


def test_rejection_deletion_and_fresh_explicit_request(pg_db):
    async def run():
        await toggle(suggest_preferences=True)
        ids = await source()
        activation, _ = await ex.claim(*ids, 1)
        await ex.store(*ids, 1, activation, [ITEM])
        row = (await rows())[0]
        async with get_session_maker()() as session:
            await preferences.lock(session)
            await candidates.erase(session, await candidates.get(session, row.id), 'rejected')
            await session.commit()
        activation, _ = await ex.claim(*ids, 2)
        await ex.store(*ids, 2, activation, [ITEM])
        assert await rows() == []
        deleted_source = await source()
        activation, _ = await ex.claim(*deleted_source, 1)
        pref = await preferences.create(key='answer_length', value='Kurz')
        await preferences.change(pref.id, 1, delete=True)
        with pytest.raises(candidates.CandidateGone):
            await ex.store(*deleted_source, 1, activation, [ITEM])
        # The unchanged #39 path still permits a new explicit request.
        from api.preferences.candidates import prepare
        from api.mail.agent_tools import TurnContext
        from datetime import date
        fresh = await source('Merke dir: Antworte kurz.')
        ctx = TurnContext(fresh[0], None, date.today(), account_ids=[], source_message_id=fresh[1])
        row, card = await prepare({'source_message_id': fresh[1], 'key': 'answer_length', 'value': 'Kurz'}, ctx)
        assert row.origin == 'explicit' and card is not None
    asyncio.run(run())


@pytest.mark.parametrize('role', ['assistant', 'tool'])
def test_other_roles_never_claimed(pg_db, role):
    async def run():
        await toggle(suggest_preferences=True)
        with pytest.raises(candidates.CandidateGone):
            await ex.claim(*(await source(role=role)), 1)
    asyncio.run(run())


@pytest.mark.parametrize('status', ['active', 'paused'])
def test_exact_stored_duplicates_are_skipped_but_contradictions_remain(pg_db, status):
    async def run():
        await toggle(suggest_preferences=True)
        await preferences.create(key='answer_length', value='Kurz', status=status)
        ids = await source()
        activation, _ = await ex.claim(*ids, 1)
        await ex.store(*ids, 1, activation, [ITEM])
        assert await rows() == []
        fresh = await source('Ich möchte künftig ausführliche Antworten.')
        activation, _ = await ex.claim(*fresh, 1)
        await ex.store(*fresh, 1, activation, [SimpleNamespace(key='answer_length', scope='global', value='Ausführlich')])
        assert len(await rows()) == 1
    asyncio.run(run())


def test_account_scope_is_bound_to_source_selection_and_rechecked(pg_db):
    async def run():
        import json
        from db.accessors import chat_settings, mail_account
        from db.models.chat_context import ChatContext
        account = await mail_account.create_account(provider='imap', auth_type='imap_password', email_address='person@example.test')
        grants = await chat_settings.update(1, [account.id])
        await toggle(suggest_preferences=True)
        item = SimpleNamespace(key='signature', scope='account', value='Viele Grüße')
        no_selection = await source()
        activation, _ = await ex.claim(*no_selection, 1)
        await ex.store(*no_selection, 1, activation, [item])
        assert await rows() == []
        ids = await source()
        async with get_session_maker()() as session:
            context = ChatContext(conversation_id=ids[0], mail_scope_version=grants.version, app_prompt_version='test-only',
                account_scope_json=json.dumps({'selection': account.id, 'account_ids': [account.id]}))
            message = await session.get(ChatMessage, ids[1])
            message.context_id = context.id
            session.add(context)
            await session.commit()
        activation, _ = await ex.claim(*ids, 1)
        await ex.store(*ids, 1, activation, [item])
        assert (await rows())[0].scope == account.id
        activation, _ = await ex.claim(*ids, 2)
        await mail_account.delete_account(account.id)
        with pytest.raises(candidates.CandidateGone):
            await ex.store(*ids, 2, activation, [item])
    asyncio.run(run())


def test_long_and_removed_sources_never_claimed(pg_db):
    async def run():
        await toggle(suggest_preferences=True)
        assert await ex.claim(*(await source('x' * 2001)), 1) is None
        ids = await source()
        activation, _ = await ex.claim(*ids, 1)
        async with get_session_maker()() as session:
            await session.delete(await session.get(ChatMessage, ids[1]))
            await session.commit()
        with pytest.raises(candidates.CandidateGone):
            await ex.store(*ids, 1, activation, [ITEM])
        assert await rows() == []
    asyncio.run(run())


def test_opt_ins_count_only_for_the_recipient_they_were_given_for(pg_db):
    """Suggestions and preference use bind to the model recipient named when they were turned on."""
    async def run():
        row = await settings.settings()
        enabled = await settings.update_settings(row.version, recipient='mistral', suggest_preferences=True, use_preferences=True)
        assert enabled.suggestion_recipient == enabled.preferences_recipient == 'mistral'
        ids = await source()
        assert await ex.claim(*ids, 1, recipient='openai_compatible:https://model.example.net') is None
        async with get_session_maker()() as session:
            assert await preferences.resolve_in_session(session, None, recipient='openai_compatible:https://model.example.net') == (False, [])
            assert (await preferences.resolve_in_session(session, None, recipient='mistral'))[0] is True
        # Turning suggestions on again for the new recipient rebinds them with a fresh boundary.
        server = 'openai_compatible:https://model.example.net'
        again = await settings.update_settings(enabled.version, recipient=server, suggest_preferences=True)
        assert again.suggestion_recipient == server and again.preferences_recipient == 'mistral'
        assert again.suggestion_activation != enabled.suggestion_activation
        assert await ex.claim(*ids, 1, recipient=server) is None
        newer = await source()
        assert await ex.claim(*newer, 1, recipient=server)
        # Preference use stays bound to Mistral until it is turned on again itself.
        async with get_session_maker()() as session:
            assert await preferences.resolve_in_session(session, None, recipient=server) == (False, [])
    asyncio.run(run())


def test_a_claim_stays_eligible_only_while_its_consent_holds(pg_db):
    """The JSON-format fallback may resend a claimed message only while this holds."""
    async def run():
        row = await settings.settings()
        on = await settings.update_settings(row.version, recipient='mistral', suggest_preferences=True)
        ids = await source()
        activation, _ = await ex.claim(*ids, 1, recipient='mistral')
        assert await ex.still_eligible(*ids, 1, activation, recipient='mistral')
        assert not await ex.still_eligible(*ids, 1, activation, recipient='openai_compatible:https://model.example.net')
        await settings.update_settings(on.version, suggest_preferences=False)
        assert not await ex.still_eligible(*ids, 1, activation, recipient='mistral')
    asyncio.run(run())


def test_rebinding_preference_use_ends_turns_that_loaded_them(pg_db):
    async def run():
        from db.accessors import chat_context
        from db.models.chat_context import ChatContext
        row = await settings.settings()
        on = await settings.update_settings(row.version, recipient='mistral', use_preferences=True)
        await preferences.create(key='answer_length', scope='*', value='Kurz')
        _, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None, revision_id=None,
                                                   account_id=None, app_prompt_version='test', preference_recipient='mistral')
        assert context.preferences_enabled and context.preference_revision_ids_json != '[]'
        await settings.update_settings(on.version, recipient='openai_compatible:https://model.example.net', use_preferences=True)
        async with get_session_maker()() as session:
            assert (await session.get(ChatContext, context.id)).revoked
    asyncio.run(run())


def test_downgrading_the_recipient_binding_turns_every_opt_in_off(pg_db):
    """The older code cannot tell which recipient an opt-in was given for, so none survives it."""
    from pathlib import Path
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from db import engine

    async def seed():
        from db.accessors import chat_context
        row = await settings.settings()
        on = await settings.update_settings(row.version, recipient='mistral', use_preferences=True)
        await settings.update_settings(on.version, recipient='openai_compatible:https://model.example.net',
                                       suggest_preferences=True)
        await preferences.create(key='answer_length', scope='*', value='Kurz')
        _, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None, revision_id=None,
                                                   account_id=None, app_prompt_version='test', preference_recipient='mistral')
        assert context.preferences_enabled and context.preference_revision_ids_json != '[]'
        return context.id, (await settings.settings()).version

    context_id, version = asyncio.run(seed())
    project = Path(__file__).resolve().parents[1]
    config = Config(str(project / 'alembic.ini'))
    config.set_main_option('script_location', str(project / 'src/db/migrations'))
    asyncio.run(engine.dispose_engine())
    command.downgrade(config, '058040c0667e')

    async def verify():
        async with engine.get_session_maker()() as session:
            row = (await session.execute(text(
                'SELECT use_preferences, suggest_preferences, suggestion_activation, version FROM personalization_settings'))).one()
            assert tuple(row) == (False, False, None, version + 1)
            revoked, scope = (await session.execute(text('SELECT revoked, mail_scope_version FROM chat_context WHERE id = :id'),
                                                    {'id': context_id})).one()
            # Revoked, and with no mail scope version the older resolver refuses to continue it.
            assert revoked and scope is None

    asyncio.run(verify())
    asyncio.run(engine.dispose_engine())
    command.upgrade(config, 'heads')


async def legacy_write(sql):
    """A write by code from before the recipient binding: no recipient-writer marker."""
    from sqlalchemy import text
    async with get_session_maker()() as session:
        await session.execute(text(sql))
        await session.commit()


def test_the_legacy_flags_stay_off(pg_db):
    """Code from before the recipient binding reads only the flags, with whatever endpoint it is
    configured for: no grant, not even one for public Mistral, may show there."""
    server, custom = 'openai_compatible:https://model.example.net', 'mistral:https://gateway.example.net'
    async def run():
        row = await settings.settings()
        for recipient in (server, custom, 'mistral'):
            row = await settings.update_settings(row.version, recipient=recipient, use_preferences=True, suggest_preferences=True)
            assert (row.preferences_recipient, row.suggestion_recipient) == (recipient, recipient)
            assert (row.use_preferences, row.suggest_preferences) == (False, False)
        off = await settings.update_settings(row.version, use_preferences=False, suggest_preferences=False)
        assert (off.preferences_recipient, off.suggestion_recipient) == (None, None)
        with pytest.raises(Exception):
            await settings.update_settings(off.version, use_preferences=True)  # an enable names its recipient
    asyncio.run(run())


@pytest.mark.parametrize('write', [
    'UPDATE personalization_settings SET use_preferences = false, version = version + 1',
    'UPDATE personalization_settings SET suggest_preferences = false, suggestion_activation = NULL, version = version + 1',
    'UPDATE personalization_settings SET use_preferences = true, suggest_preferences = true, version = version + 1',
])
def test_any_older_writer_ends_every_grant(pg_db, write):
    """The browser may have read an active grant from a newer replica and sent its PATCH to an older
    one, which writes only the (always false) flags: its intent cannot be told, so every grant ends,
    with the turns that loaded preferences, and the flags stay off."""
    from sqlalchemy import text
    async def run():
        from db.accessors import chat_context
        row = await settings.settings()
        server = 'openai_compatible:https://model.example.net'
        await settings.update_settings(row.version, recipient=server, use_preferences=True, suggest_preferences=True)
        await preferences.create(key='answer_length', scope='*', value='Kurz')
        _, context, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None, revision_id=None,
                                                   account_id=None, app_prompt_version='test', preference_recipient=server)
        assert context.preference_revision_ids_json != '[]' and context.preference_recipient == server
        await legacy_write(write)
        row = await settings.settings()
        assert (row.preferences_recipient, row.suggestion_recipient, row.suggestion_activation) == (None, None, None)
        assert (row.use_preferences, row.suggest_preferences) == (False, False)
        async with get_session_maker()() as session:
            assert (await session.execute(text('SELECT revoked FROM chat_context WHERE id = :id'), {'id': context.id})).scalar_one()
        ids = await source()
        assert await ex.claim(*ids, 1, recipient=server) is None
    asyncio.run(run())


def test_history_with_preferences_is_not_replayed_to_another_recipient(pg_db):
    """A turn that loaded preferences may have put them into its answer (a signed draft): the
    conversation continues only with the recipient those preferences were granted for."""
    from db.accessors import chat_context
    server = 'openai_compatible:https://model.example.net'
    async def run():
        row = await settings.settings()
        await settings.update_settings(row.version, recipient='mistral', use_preferences=True)
        await preferences.create(key='answer_length', scope='*', value='Kurz')
        common = dict(title='Test', model=None, revision_id=None, account_id=None, app_prompt_version='test')
        conversation, context, _ = await chat_context.resolve(conversation_id=None, preference_recipient='mistral', **common)
        assert context.preference_recipient == 'mistral'
        async with get_session_maker()() as session:
            session.add(ChatMessage(conversation_id=conversation.id, role='assistant', context_id=context.id, content='Gruß, Test'))
            await session.commit()
        for without in (False, True):
            with pytest.raises(chat_context.RecipientChange):
                await chat_context.resolve(conversation_id=conversation.id, preference_recipient=server,
                                           without_preferences=without, **common)
        _, same, _ = await chat_context.resolve(conversation_id=conversation.id, preference_recipient='mistral', **common)
        assert same.preference_recipient == 'mistral'
        # A turn without loaded preferences records no recipient and binds nothing.
        _, plain, _ = await chat_context.resolve(conversation_id=None, preference_recipient=server, without_preferences=True, **common)
        assert plain.preference_recipient is None
    asyncio.run(run())


def test_the_downgrade_waits_for_a_turn_holding_the_preference_lock(pg_db):
    """A turn resolving its context holds lock 380038; the downgrade's revocation must come after it."""
    import threading
    from pathlib import Path
    import asyncpg
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.engine import make_url
    import env.db
    from db import engine

    url = make_url(env.db.env.async_database_url).set(drivername='postgresql')
    locked, release, done = threading.Event(), threading.Event(), threading.Event()

    async def hold():
        connection = await asyncpg.connect(url.render_as_string(hide_password=False))
        try:
            async with connection.transaction():
                await connection.execute('SELECT pg_advisory_xact_lock(380038)')
                locked.set()
                await asyncio.to_thread(release.wait, 30)
        finally:
            await connection.close()

    holder = threading.Thread(target=lambda: asyncio.run(hold()))
    holder.start()
    assert locked.wait(30)
    project = Path(__file__).resolve().parents[1]
    config = Config(str(project / 'alembic.ini'))
    config.set_main_option('script_location', str(project / 'src/db/migrations'))
    asyncio.run(engine.dispose_engine())
    downgrade = threading.Thread(target=lambda: (command.downgrade(config, '058040c0667e'), done.set()))
    downgrade.start()
    try:
        assert not done.wait(2)  # blocked behind the turn
    finally:
        release.set()
        holder.join(30)
    downgrade.join(60)
    assert done.is_set()
    asyncio.run(engine.dispose_engine())
    command.upgrade(config, 'heads')


def test_a_database_stamped_by_an_earlier_draft_reaches_the_same_state(pg_db):
    """An earlier draft of 41d0babf1b41 installed `personalization_legacy_opt_out` and labelled turns
    `mistral`; the successor revision removes both and installs the writer trigger."""
    from pathlib import Path
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from db import engine
    project = Path(__file__).resolve().parents[1]
    config = Config(str(project / 'alembic.ini'))
    config.set_main_option('script_location', str(project / 'src/db/migrations'))
    asyncio.run(engine.dispose_engine())
    command.downgrade(config, '38dd36890196')

    async def stamp_draft():
        async with engine.get_session_maker()() as session:
            await session.execute(text("CREATE FUNCTION personalization_legacy_opt_out() RETURNS trigger LANGUAGE plpgsql "
                                       "AS $$ BEGIN RETURN NEW; END $$"))
            await session.execute(text("CREATE TRIGGER personalization_legacy_opt_out BEFORE UPDATE ON personalization_settings "
                                       "FOR EACH ROW EXECUTE FUNCTION personalization_legacy_opt_out()"))
            await session.execute(text("INSERT INTO personalization_settings (owner_scope, use_preferences, suggest_preferences, version) "
                                       "VALUES ('installation', true, true, 1) ON CONFLICT (owner_scope) DO UPDATE "
                                       "SET use_preferences = true, suggest_preferences = true"))
            await session.commit()
        _, context, _ = await __import__('db.accessors.chat_context', fromlist=['resolve']).resolve(
            conversation_id=None, title='Test', model=None, revision_id=None, account_id=None, app_prompt_version='test')
        _, recorded, _ = await __import__('db.accessors.chat_context', fromlist=['resolve']).resolve(
            conversation_id=None, title='Test', model=None, revision_id=None, account_id=None, app_prompt_version='test')
        async with engine.get_session_maker()() as session:
            await session.execute(text("UPDATE chat_context SET preference_recipient = 'mistral', "
                                       "preference_revision_ids_json = '[\"r1\"]' WHERE id = :id"), {'id': context.id})
            await session.execute(text("UPDATE chat_context SET preference_recipient = :server, "
                                       "preference_revision_ids_json = '[\"r1\"]' WHERE id = :id"), {'id': recorded.id, 'server': SERVER})
            await session.commit()
        return context.id, recorded.id

    context_id, origin_id = asyncio.run(stamp_draft())
    asyncio.run(engine.dispose_engine())
    command.upgrade(config, 'heads')

    async def verify():
        async with engine.get_session_maker()() as session:
            triggers = set((await session.execute(text(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = 'personalization_settings'::regclass AND NOT tgisinternal"))).scalars())
            assert triggers == {'personalization_legacy_writer'}
            flags = (await session.execute(text('SELECT use_preferences, suggest_preferences FROM personalization_settings'))).one()
            assert tuple(flags) == (False, False)
            labels = dict((await session.execute(text('SELECT id, preference_recipient FROM chat_context'))).all())
            # The ambiguous `mistral` label becomes unknown; a recipient a turn recorded itself stays.
            assert labels[context_id] is None and labels[origin_id] == SERVER
    asyncio.run(verify())
    asyncio.run(engine.dispose_engine())


def test_a_rollback_to_the_opt_in_binding_cannot_continue_preference_history(pg_db):
    """Stopping exactly at 41d0babf1b41 drops the per-turn recipient: those conversations must not
    be continued by code that would replay them to any recipient."""
    from pathlib import Path
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from db import engine
    from db.accessors import chat_context

    async def seed():
        row = await settings.settings()
        await settings.update_settings(row.version, recipient=SERVER, use_preferences=True)
        await preferences.create(key='answer_length', scope='*', value='Kurz')
        _, used, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None, revision_id=None,
                                                account_id=None, app_prompt_version='test', preference_recipient=SERVER)
        _, plain, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None, revision_id=None,
                                                 account_id=None, app_prompt_version='test', preference_recipient=SERVER,
                                                 without_preferences=True)
        assert used.preference_revision_ids_json != '[]' and plain.preference_revision_ids_json == '[]'
        return used.id, plain.id

    used_id, plain_id = asyncio.run(seed())
    project = Path(__file__).resolve().parents[1]
    config = Config(str(project / 'alembic.ini'))
    config.set_main_option('script_location', str(project / 'src/db/migrations'))
    asyncio.run(engine.dispose_engine())
    command.downgrade(config, '41d0babf1b41')

    async def verify():
        async with engine.get_session_maker()() as session:
            scopes = dict((await session.execute(text('SELECT id, mail_scope_version FROM chat_context'))).all())
            assert scopes[used_id] is None and scopes[plain_id] is not None
    asyncio.run(verify())
    asyncio.run(engine.dispose_engine())
    command.upgrade(config, 'heads')


def test_a_conversation_with_the_same_recipient_continues_after_the_upgrade(pg_db):
    from db.accessors import chat_context
    async def run():
        row = await settings.settings()
        await settings.update_settings(row.version, recipient=SERVER, use_preferences=True)
        await preferences.create(key='answer_length', scope='*', value='Kurz')
        common = dict(title='Test', model=None, revision_id=None, account_id=None, app_prompt_version='test')
        conversation, context, _ = await chat_context.resolve(conversation_id=None, preference_recipient=SERVER, **common)
        async with get_session_maker()() as session:
            session.add(ChatMessage(conversation_id=conversation.id, role='assistant', context_id=context.id, content='Gruß, Test'))
            await session.commit()
        _, again, _ = await chat_context.resolve(conversation_id=conversation.id, preference_recipient=SERVER, **common)
        assert again.preference_recipient == SERVER
    asyncio.run(run())


def test_an_opt_out_kept_by_an_earlier_draft_does_not_come_back(pg_db):
    """An earlier draft cleared only the flag when a switch was turned off and kept the recipient
    (and the suggestion activation). The successor revision must not read that as a grant."""
    from pathlib import Path
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from db import engine
    from db.accessors import chat_context

    async def seed():
        row = await settings.settings()
        await settings.update_settings(row.version, recipient=SERVER, use_preferences=True, suggest_preferences=True)
        await preferences.create(key='answer_length', scope='*', value='Kurz')
        _, used, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None, revision_id=None,
                                                account_id=None, app_prompt_version='test', preference_recipient=SERVER)
        return used.id

    used_id = asyncio.run(seed())
    project = Path(__file__).resolve().parents[1]
    config = Config(str(project / 'alembic.ini'))
    config.set_main_option('script_location', str(project / 'src/db/migrations'))
    asyncio.run(engine.dispose_engine())
    command.downgrade(config, '38dd36890196')

    async def draft_state():
        # As the draft left it: the switches turned off by clearing only the flags.
        async with engine.get_session_maker()() as session:
            await session.execute(text("UPDATE personalization_settings SET use_preferences = false, suggest_preferences = false, "
                                       "preferences_recipient = :server, suggestion_recipient = :server, "
                                       "suggestion_activation = 'test-only-activation'"), {'server': SERVER})
            await session.execute(text("UPDATE chat_context SET revoked = false WHERE id = :id"), {'id': used_id})
            await session.commit()
    asyncio.run(draft_state())
    asyncio.run(engine.dispose_engine())
    command.upgrade(config, 'heads')

    async def verify():
        row = await settings.settings()
        assert (row.preferences_recipient, row.suggestion_recipient, row.suggestion_activation) == (None, None, None)
        async with get_session_maker()() as session:
            assert (await session.execute(text('SELECT revoked FROM chat_context WHERE id = :id'), {'id': used_id})).scalar_one()
            assert await preferences.resolve_in_session(session, None, recipient=SERVER) == (False, [])
        ids = await source()
        assert await ex.claim(*ids, 1, recipient=SERVER) is None
    asyncio.run(verify())
    asyncio.run(engine.dispose_engine())


def _alembic():
    from pathlib import Path
    from alembic.config import Config
    project = Path(__file__).resolve().parents[1]
    config = Config(str(project / 'alembic.ini'))
    config.set_main_option('script_location', str(project / 'src/db/migrations'))
    return config


def _grant_and_load():
    from db.accessors import chat_context
    async def run():
        row = await settings.settings()
        await settings.update_settings(row.version, recipient=SERVER, use_preferences=True, suggest_preferences=True)
        await preferences.create(key='answer_length', scope='*', value='Kurz')
        _, used, _ = await chat_context.resolve(conversation_id=None, title='Test', model=None, revision_id=None,
                                                account_id=None, app_prompt_version='test', preference_recipient=SERVER)
        return used.id
    return asyncio.run(run())


def _grants():
    async def run():
        row = await settings.settings()
        return row.preferences_recipient, row.suggestion_recipient
    return asyncio.run(run())


def test_a_database_stamped_without_reconciliation_asks_for_fresh_consent(pg_db):
    """A database at 5d8865caf72b from a draft that forced the flags off without reconciling cannot
    tell an active grant from one kept after an opt-out: the successor ends every grant."""
    from alembic import command
    from sqlalchemy import text
    from db import engine
    used_id = _grant_and_load()
    config = _alembic()
    asyncio.run(engine.dispose_engine())
    command.downgrade(config, '5d8865caf72b')  # the successor's downgrade changes nothing: the draft's stamp
    command.upgrade(config, 'heads')
    async def verify():
        row = await settings.settings()
        assert (row.preferences_recipient, row.suggestion_recipient, row.suggestion_activation) == (None, None, None)
        async with get_session_maker()() as session:
            assert (await session.execute(text('SELECT revoked FROM chat_context WHERE id = :id'), {'id': used_id})).scalar_one()
    asyncio.run(verify())
    asyncio.run(engine.dispose_engine())


@pytest.mark.parametrize('withdraw', [False, True])
def test_a_down_up_cycle_keeps_an_active_grant_and_honours_a_withdrawal(pg_db, withdraw):
    from alembic import command
    from sqlalchemy import text
    from db import engine
    _grant_and_load()
    config = _alembic()
    asyncio.run(engine.dispose_engine())
    command.downgrade(config, '38dd36890196')
    if withdraw:
        async def turn_off():  # as the code at that revision turns a switch off
            async with engine.get_session_maker()() as session:
                await session.execute(text('UPDATE personalization_settings SET use_preferences = false, preferences_recipient = NULL, '
                                           'suggest_preferences = false, suggestion_recipient = NULL, version = version + 1'))
                await session.commit()
        asyncio.run(turn_off())
    asyncio.run(engine.dispose_engine())
    command.upgrade(config, 'heads')
    assert _grants() == ((None, None) if withdraw else (SERVER, SERVER))
    asyncio.run(engine.dispose_engine())


def test_a_same_named_trigger_elsewhere_does_not_skip_reconciliation(pg_db):
    from alembic import command
    from sqlalchemy import text
    from db import engine
    _grant_and_load()
    config = _alembic()
    asyncio.run(engine.dispose_engine())
    command.downgrade(config, '38dd36890196')
    async def draft_state():
        async with engine.get_session_maker()() as session:
            await session.execute(text("CREATE FUNCTION test_only_noop() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$"))
            await session.execute(text("CREATE TRIGGER personalization_legacy_writer BEFORE UPDATE ON chat_context "
                                       "FOR EACH ROW EXECUTE FUNCTION test_only_noop()"))
            # An opt-out the earlier draft recorded by clearing only the flags.
            await session.execute(text('UPDATE personalization_settings SET use_preferences = false, suggest_preferences = false'))
            await session.commit()
    asyncio.run(draft_state())
    asyncio.run(engine.dispose_engine())
    command.upgrade(config, 'heads')
    assert _grants() == (None, None)
    asyncio.run(engine.dispose_engine())
