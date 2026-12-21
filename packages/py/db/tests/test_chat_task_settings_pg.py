"""Live Postgres contracts for the owner's default task access of new conversations."""
import asyncio
import json
import os

import pytest

from api.mail import service
from db.accessors import chat_context, chat_message, chat_settings, chat_task_settings, mail_account
from db.accessors.prompt_template import StaleVersion

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')


async def connect(name):
    return await service.upsert_account(provider='imap', auth_type='imap_password', email_address=f'{name}@example.test')


def stored(row):
    return row.version, row.task_source, row.task_source_account_id, row.google_tasks_enabled


def test_parallel_updates_revision_checks_and_account_grant(pg_db):
    async def run():
        assert stored(await chat_task_settings.get()) == (1, 'none', None, False)

        edits = await asyncio.gather(
            chat_task_settings.update(1, 'all', None, False),
            chat_task_settings.update(1, 'unlinked', None, True),
            return_exceptions=True,
        )
        assert sum(isinstance(edit, StaleVersion) for edit in edits) == 1
        winner = next(edit for edit in edits if not isinstance(edit, StaleVersion))
        assert winner.version == 2

        unchanged = await chat_task_settings.update(2, winner.task_source, None, winner.google_tasks_enabled)
        assert unchanged.version == 2
        with pytest.raises(StaleVersion):
            await chat_task_settings.update(1, 'none', None, False)

        granted, other = await connect('one'), await connect('two')
        await chat_settings.update(1, [granted.id])
        # Only an account the chat may use can become the default; a refusal stores nothing.
        for account_id in (other.id, 'missing'):
            with pytest.raises(chat_task_settings.AccountNotAvailable):
                await chat_task_settings.update(2, 'account', account_id, False)
        assert (await chat_task_settings.get()).version == 2
        saved = await chat_task_settings.update(2, 'account', granted.id, True)
        assert stored(saved) == (3, 'account', granted.id, True)

        # A removed account stays named in the stored default; it can be replaced but not saved again.
        assert await mail_account.delete_account(granted.id)
        assert stored(await chat_task_settings.get()) == (3, 'account', granted.id, True)
        with pytest.raises(chat_task_settings.AccountNotAvailable):
            await chat_task_settings.update(3, 'account', granted.id, False)
        assert stored(await chat_task_settings.update(3, 'none', None, False)) == (4, 'none', None, False)

    asyncio.run(run())


def test_changing_the_default_never_changes_an_existing_conversation(pg_db):
    async def run():
        args = dict(conversation_id=None, title='Example', model=None, revision_id=None, account_id=None,
                    app_prompt_version='test-only')
        conversation, first, _ = await chat_context.resolve(**args, task_source='unlinked')
        await chat_message.add_message(conversation_id=conversation.id, role='assistant', content='Synthetic', context_id=first.id)

        await chat_task_settings.update(1, 'all', None, False)

        # The conversation's own scope keeps working, and the turn stores it again.
        _, again, _ = await chat_context.resolve(**{**args, 'conversation_id': conversation.id}, task_source='unlinked')
        assert json.loads(again.task_scope_json) == {'source': 'unlinked'}
        # A turn that sent the new default instead is refused rather than widened.
        with pytest.raises(chat_context.ScopeChange):
            await chat_context.resolve(**{**args, 'conversation_id': conversation.id}, task_source='all')

    asyncio.run(run())
