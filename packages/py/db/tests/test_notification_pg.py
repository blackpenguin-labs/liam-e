"""Live contracts of the notification table and of the sign-in episode its first producer keys on:
the unique dedupe key, the list and its count from one snapshot, read marks, retention, and one
entry per expiry through real syncs, a new sign-in and the cleanup."""

import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


async def _rows():
    from sqlalchemy import select
    from db.engine import get_session_maker
    from db.models.notification import Notification

    async with get_session_maker()() as session:
        return list((await session.scalars(select(Notification).order_by(Notification.created_at, Notification.dedupe_key))).all())


async def _keys():
    return [row.dedupe_key for row in await _rows()]


async def _account(address='me@example.org'):
    from db.accessors import mail_account

    return await mail_account.create_account(provider='imap', auth_type='imap_password', email_address=address)


def test_the_database_keeps_one_row_per_dedupe_key_even_when_producers_race(pg_db):
    async def run():
        from db.accessors import notification

        results = await asyncio.gather(*(notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-1') for _ in range(5)))
        assert sum(row is not None for row in results) == 1
        assert await notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-2') is not None
        assert {row.dedupe_key for row in await _rows()} == {'key-1', 'key-2'}

    asyncio.run(run())


async def _jobs():
    from sqlalchemy import select
    from db.engine import get_session_maker
    from db.models.mail_job import MailJob

    async with get_session_maker()() as session:
        return list((await session.scalars(select(MailJob).order_by(MailJob.created_at, MailJob.id))).all())


def test_a_new_entry_and_its_job_are_committed_together_and_a_known_key_adds_neither(pg_db):
    async def run():
        import json
        from db.accessors import notification

        results = await asyncio.gather(*(notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-1', job_kind='push') for _ in range(5)))
        [row] = [row for row in results if row is not None]
        [job] = await _jobs()
        assert (job.kind, job.status, job.dedupe_key, json.loads(job.payload_json)) == ('push', 'queued', f'push:{row.id}', {'notification_id': row.id})

        # Without a job kind the entry is stored alone, as while push is not set up.
        assert await notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-2') is not None
        assert len(await _jobs()) == 1

    asyncio.run(run())


def test_an_entry_whose_job_cannot_be_stored_is_not_stored_either(pg_db, monkeypatch):
    async def run():
        from db.accessors import mail_job, notification

        async def down(session, kind, notification_id):
            raise RuntimeError('down')

        with monkeypatch.context() as broken:
            broken.setattr(mail_job, 'queue_for_notification', down)
            with pytest.raises(RuntimeError):
                await notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-1', job_kind='push')
        assert await _rows() == [] and await _jobs() == []

        # The key was not used up: the producer's next call stores both.
        assert await notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-1', job_kind='push') is not None
        assert await _keys() == ['key-1'] and len(await _jobs()) == 1

    asyncio.run(run())


def test_the_unique_constraint_refuses_a_second_row_directly(pg_db):
    async def run():
        from sqlalchemy.exc import IntegrityError
        from db.engine import get_session_maker
        from db.models.notification import Notification

        async with get_session_maker()() as session:
            session.add(Notification(kind='k', target='/accounts', dedupe_key='same'))
            await session.commit()
        with pytest.raises(IntegrityError):
            async with get_session_maker()() as session:
                session.add(Notification(kind='k', target='/accounts', dedupe_key='same'))
                await session.commit()

    asyncio.run(run())


def test_the_list_runs_newest_first_and_the_cursor_continues_after_the_last_row(pg_db):
    async def run():
        from db.accessors import notification

        for index in range(5):
            await notification.create('k', {'n': index}, '/accounts', f'key-{index}', now=T0 + timedelta(minutes=index))
        # Equal timestamps order by id, so no row is skipped or repeated across the cursor.
        await notification.create('k', {'n': 5}, '/accounts', 'key-5', now=T0 + timedelta(minutes=4))

        seen, cursor = [], None
        while True:
            rows, more, unread = await notification.listing(cursor, 2)
            # The count covers every page, whichever one is read.
            assert unread == 6
            seen += [row.dedupe_key for row in rows]
            if not more:
                break
            cursor = (rows[-1].created_at, rows[-1].id)
        assert sorted(seen) == [f'key-{index}' for index in range(6)] and len(seen) == 6
        assert seen[-1] == 'key-0'
        everything, more, _ = await notification.listing(None, 200)
        assert [row.dedupe_key for row in everything] == seen and more is False

    asyncio.run(run())


def test_the_page_and_the_count_come_from_one_snapshot(pg_db, monkeypatch):
    """Third rework, finding 5: entries marked read between the two statements change neither."""
    async def run():
        from sqlalchemy.ext.asyncio import AsyncSession
        from db.accessors import notification

        for index in range(3):
            await notification.create('k', {}, '/accounts', f'key-{index}', now=T0 + timedelta(minutes=index))
        read_page = AsyncSession.scalars
        interleaved = []

        async def read_page_then_mark_all_read(self, statement, *args, **kwargs):
            result = await read_page(self, statement, *args, **kwargs)
            if not interleaved:
                # Another request commits between the page and the count of this one.
                interleaved.append(await notification.mark_all_read())
            return result

        monkeypatch.setattr(AsyncSession, 'scalars', read_page_then_mark_all_read)
        rows, _, unread = await notification.listing(None, 10)
        monkeypatch.undo()

        assert interleaved == [3]
        assert unread == sum(row.read_at is None for row in rows) == 3
        rows, _, unread = await notification.listing(None, 10)
        assert unread == sum(row.read_at is None for row in rows) == 0

    asyncio.run(run())


def test_read_marks_keep_the_first_time_and_the_count_follows(pg_db):
    async def run():
        from db.accessors import notification

        async def unread():
            return (await notification.listing(None, 10))[2]

        first = await notification.create('k', {}, '/accounts', 'a', now=T0)
        await notification.create('k', {}, '/accounts', 'b', now=T0 + timedelta(minutes=1))
        assert await unread() == 2
        assert await notification.mark_read(first.id, now=T0 + timedelta(hours=1)) is True
        assert await notification.mark_read(first.id, now=T0 + timedelta(hours=2)) is True
        assert await notification.mark_read('missing') is False
        assert [row.read_at for row in await _rows()][0] == T0 + timedelta(hours=1)
        assert await unread() == 1
        assert await notification.mark_all_read() == 1
        assert await notification.mark_all_read() == 0
        assert await unread() == 0

    asyncio.run(run())


def test_cleanup_removes_only_old_read_entries(pg_db):
    async def run():
        from db.accessors import notification

        old = await notification.create('k', {}, '/accounts', 'old-read', now=T0)
        recent = await notification.create('k', {}, '/accounts', 'recent-read', now=T0)
        await notification.create('k', {}, '/accounts', 'old-unread', now=T0)
        await notification.mark_read(old.id, now=T0)
        await notification.mark_read(recent.id, now=T0 + timedelta(days=20))

        removed = await notification.cleanup(T0 + notification.RETENTION + timedelta(days=1))

        assert removed == 1
        assert {row.dedupe_key for row in await _rows()} == {'recent-read', 'old-unread'}

    asyncio.run(run())


def test_an_entry_past_retention_is_hidden_while_cleanup_keeps_its_row(pg_db):
    """Third rework, finding 4, with the second rework's cleanup finding: the row that guards an
    ongoing event stays, so its key stays taken, but the list no longer returns it."""
    async def run():
        from db.accessors import notification

        held = await notification.create('k', {}, '/accounts', 'ongoing:a:0', now=T0)
        ended = await notification.create('k', {}, '/accounts', 'ongoing:b:0', now=T0 - timedelta(minutes=1))
        unread = await notification.create('k', {}, '/accounts', 'ongoing:c:0', now=T0 - timedelta(minutes=2))
        for row in (held, ended):
            await notification.mark_read(row.id, now=T0)
        day_before = T0 + notification.RETENTION - timedelta(days=1)
        later = T0 + notification.RETENTION + timedelta(days=1)

        rows, _, count = await notification.listing(None, 10, now=day_before)
        assert [row.id for row in rows] == [held.id, ended.id, unread.id] and count == 1
        # Past retention the read entries are gone from the list before any cleanup ran ...
        rows, more, count = await notification.listing(None, 1, now=later)
        assert [row.id for row in rows] == [unread.id] and more is False and count == 1

        assert await notification.cleanup(later, keep_keys={'ongoing:a:0', 'ongoing:c:0', 'ongoing:z:0'}) == 1
        # ... and stay gone while the kept row still refuses a second report of its event.
        assert await _keys() == ['ongoing:c:0', 'ongoing:a:0']
        assert await notification.create('k', {}, '/accounts', 'ongoing:a:0') is None
        assert [row.id for row in (await notification.listing(None, 10, now=later))[0]] == [unread.id]
        # Once nothing holds the key, retention removes the row. An unread entry always stays.
        assert await notification.cleanup(later) == 1
        assert await _keys() == ['ongoing:c:0']

    asyncio.run(run())


def test_a_new_sign_in_ends_the_episode_in_the_commit_that_stores_the_credential(pg_db):
    async def run():
        from db.accessors import mail_credential, mail_sync_state

        account = await _account()
        # An account that never synced has no episode to end; the credential is stored all the same.
        await mail_credential.store_sign_in(account_id=account.id, kind='imap_password', encrypted_payload='first')
        assert await mail_sync_state.get_state(account.id) is None
        await mail_sync_state.save_state(account_id=account.id, status='error', last_error='auth_expired')
        before = await mail_sync_state.get_state(account.id)

        # A token refresh stores a credential too and is no new sign-in.
        await mail_credential.store_credential(account_id=account.id, kind='imap_password', encrypted_payload='refreshed')
        assert (await mail_sync_state.get_state(account.id)).auth_epoch == before.auth_epoch == 0

        await mail_credential.store_sign_in(account_id=account.id, kind='imap_password', encrypted_payload='second')

        state = await mail_sync_state.get_state(account.id)
        assert (state.auth_epoch, state.status, state.last_error) == (1, 'idle', '')
        assert state.connector_generation == before.connector_generation + 1
        assert await mail_credential.load_credential(account.id, 'imap_password') == 'second'
        # An error that is no expiry stays for the next sync to settle; the episode still ends.
        await mail_sync_state.save_state(account_id=account.id, status='error', last_error='unreachable')
        await mail_credential.store_sign_in(account_id=account.id, kind='imap_password', encrypted_payload='third')
        state = await mail_sync_state.get_state(account.id)
        assert (state.auth_epoch, state.status, state.last_error) == (2, 'error', 'unreachable')

    asyncio.run(run())


def test_a_poll_on_the_replaced_credential_cannot_record_an_expiry_of_the_new_sign_in(pg_db):
    async def run():
        from db.accessors import mail_credential, mail_sync_state

        account = await _account()
        claim = await mail_sync_state.save_state(account_id=account.id, cursor=None, status='syncing', claim_poll=True)

        await mail_credential.store_sign_in(account_id=account.id, kind='imap_password', encrypted_payload='new')
        await mail_sync_state.fail_poll(account.id, claim, 'auth_expired')

        state = await mail_sync_state.get_state(account.id)
        assert (state.auth_epoch, state.status, state.last_error) == (1, 'idle', '')
        assert await mail_sync_state.sign_in_epochs(expired_only=True) == {}
        # The next poll claims the new state and reports for the new sign-in.
        claim = await mail_sync_state.save_state(account_id=account.id, cursor=None, status='syncing', claim_poll=True)
        await mail_sync_state.fail_poll(account.id, claim, 'auth_expired')
        assert await mail_sync_state.sign_in_epochs(expired_only=True) == {account.id: 1}

    asyncio.run(run())


def test_an_expiry_stays_open_whatever_error_follows_until_the_sign_in_works_again(pg_db):
    """Fourth rework, finding 2: the expiry is a stored fact of the episode, not the last error."""
    async def run():
        from db.accessors import mail_sync_state

        account = await _account()

        async def claim():
            return await mail_sync_state.save_state(account_id=account.id, cursor=None, status='syncing', claim_poll=True)

        async def open_expiries():
            return await mail_sync_state.sign_in_epochs(expired_only=True)

        await mail_sync_state.fail_poll(account.id, await claim(), 'unreachable')
        assert await open_expiries() == {}
        await mail_sync_state.fail_poll(account.id, await claim(), 'auth_expired')
        assert await open_expiries() == {account.id: 0}

        # The owner retries: the claim clears the stored error, and the retry times out.
        retry = await claim()
        assert (retry.status, retry.last_error, retry.sign_in_expired) == ('syncing', '', True)
        assert await open_expiries() == {account.id: 0}
        await mail_sync_state.fail_poll(account.id, retry, 'unreachable')
        state = await mail_sync_state.get_state(account.id)
        assert (state.last_error, state.sign_in_expired, state.auth_epoch) == ('unreachable', True, 0)
        assert await open_expiries() == {account.id: 0}

        # Only the proof that the sign-in works ends it, in the commit that publishes the sync.
        async with mail_sync_state.sync_transaction(account.id, await claim(), verified=False, connector=False) as (_, state):
            state.status, state.last_error = 'ok', ''
            state.start_sign_in_episode()
        state = await mail_sync_state.get_state(account.id)
        assert (state.sign_in_expired, state.auth_epoch) == (False, 1)
        assert await open_expiries() == {}

    asyncio.run(run())


def test_a_lost_connector_proof_opens_an_expiry_and_a_renewed_sign_in_ends_it(pg_db):
    """Fourth rework, finding 3: the connector route ends the episode through ``renew_sign_in``
    only when the locked sync state still matches what the proof saw."""
    async def run():
        from db.accessors import chat_settings, mail_account, mail_sync_state
        from db.models.mail_sync_state import MailSyncState

        account = await mail_account.create_account(provider='gmail', auth_type='mistral_connector', email_address='me@example.org')
        # Nothing to renew before the first sync.
        assert await mail_sync_state.renew_sign_in(account.id, MailSyncState(account_id=account.id)) is False
        assert await mail_sync_state.get_state(account.id) is None
        before = await mail_sync_state.save_state(account_id=account.id)

        await chat_settings.invalidate_connector(account.id)

        state = await mail_sync_state.get_state(account.id)
        assert (state.status, state.last_error, state.sign_in_expired, state.auth_epoch) == ('error', 'auth_expired', True, 0)
        assert await mail_sync_state.sign_in_epochs(expired_only=True) == {account.id: 0}

        # A stale proof taken before the invalidation must leave the newer expiry open.
        assert await mail_sync_state.renew_sign_in(account.id, before) is False
        still_expired = await mail_sync_state.get_state(account.id)
        assert (still_expired.status, still_expired.last_error, still_expired.sign_in_expired, still_expired.auth_epoch) == ('error', 'auth_expired', True, 0)
        assert await mail_sync_state.sign_in_epochs(expired_only=True) == {account.id: 0}

        # Renewing with the current state ends the old episode.
        assert await mail_sync_state.renew_sign_in(account.id, state) is True

        renewed = await mail_sync_state.get_state(account.id)
        assert (renewed.status, renewed.last_error, renewed.sign_in_expired, renewed.auth_epoch) == ('idle', '', False, 1)
        assert renewed.connector_generation == state.connector_generation + 1
        assert await mail_sync_state.sign_in_epochs(expired_only=True) == {}

        # An in-flight sync failing with auth_expired between proof and renewal leaves the expiry open.
        claim = await mail_sync_state.save_state(account_id=account.id, cursor=None, status='syncing', claim_poll=True)
        observed = await mail_sync_state.get_state(account.id)
        await mail_sync_state.fail_poll(account.id, claim, 'auth_expired')
        assert await mail_sync_state.renew_sign_in(account.id, observed) is False
        assert await mail_sync_state.sign_in_epochs(expired_only=True) == {account.id: 1}

    asyncio.run(run())


def test_sign_in_epochs_cover_existing_accounts_only(pg_db):
    async def run():
        from db.accessors import mail_sync_state

        expired, down, fine = await _account('a@example.org'), await _account('b@example.org'), await _account('c@example.org')
        await mail_sync_state.save_state(account_id=expired.id, status='error', last_error='auth_expired')
        await mail_sync_state.save_state(account_id=down.id, status='error', last_error='unreachable')
        await mail_sync_state.save_state(account_id=fine.id)
        # Sync state that outlived its account.
        await mail_sync_state.save_state(account_id='gone', status='error', last_error='auth_expired')

        assert await mail_sync_state.sign_in_epochs() == {expired.id: 0, down.id: 0, fine.id: 0}
        assert await mail_sync_state.sign_in_epochs(expired_only=True) == {expired.id: 0}
        assert await mail_sync_state.sign_in_epochs(expired_only=True, account_id=down.id) == {}
        assert await mail_sync_state.sign_in_epochs(account_id=fine.id) == {fine.id: 0}

    asyncio.run(run())


def test_one_expiry_is_one_entry_through_real_syncs_a_new_sign_in_and_the_cleanup(pg_db, monkeypatch):
    """The acceptance criteria end to end on the real tables: one unread entry per expiry however
    often the sync fails, a new one after each recovery, and none lost or repeated around them."""
    async def run():
        from api import notifications
        from api.mail import expiry, service, sync, sync_imap, sync_types
        from db.accessors import mail_account, mail_credential, mail_sync_state, notification

        account = await _account()
        key = f'account_auth_expired:{account.id}'
        answer = {'error': service.CredentialError('expired')}

        async def fetch(*_, **__):
            if answer['error'] is not None:
                raise answer['error']
            return sync_types.SyncChanges(cursor='1:1')

        monkeypatch.setattr(sync_imap, 'fetch_changes', fetch)

        async def run_sync():
            result = await sync.sync_account(account.id)
            return result.error_code or result.status

        assert [await run_sync(), await run_sync()] == ['auth_expired', 'auth_expired']
        assert await _keys() == [f'{key}:0']
        # A timeout in between is no recovery: the same expiry goes on.
        answer['error'] = OSError('down')
        assert await run_sync() == 'unreachable'
        # Had the entry not been written yet, the worker would still write it now.
        assert await mail_sync_state.sign_in_epochs(expired_only=True) == {account.id: 0}
        answer['error'] = service.CredentialError('expired')
        assert await run_sync() == 'auth_expired'
        assert await _keys() == [f'{key}:0']

        # The owner reads it and it ages past retention: hidden, kept, and not reported again.
        [row] = await _rows()
        await notification.mark_read(row.id, now=T0)
        later = T0 + notification.RETENTION + timedelta(days=1)
        assert await notifications.cleanup(later) == 0
        assert (await notification.listing(None, 10, now=later))[0] == []
        assert await run_sync() == 'auth_expired' and await expiry.reconcile() == 0
        assert await _keys() == [f'{key}:0']

        # A successful sync ends the episode in its own commit; the next expiry is a new entry.
        answer['error'] = None
        assert await run_sync() == 'ok'
        assert (await mail_sync_state.get_state(account.id)).auth_epoch == 1
        assert await notifications.cleanup(later) == 1
        answer['error'] = service.CredentialError('expired')
        assert [await run_sync(), await run_sync()] == ['auth_expired', 'auth_expired']
        assert await _keys() == [f'{key}:1']

        # A new sign-in ends it too, before any sync: nothing is reported for the fresh sign-in ...
        await mail_credential.store_sign_in(account_id=account.id, kind='imap_password', encrypted_payload='new')
        assert await expiry.reconcile() == 0
        assert await _keys() == [f'{key}:1']
        # ... and when that one expires, it is a new entry, also from the worker alone.
        assert await run_sync() == 'auth_expired'
        assert await expiry.reconcile() == 0
        assert await _keys() == [f'{key}:1', f'{key}:2']
        rows, _, unread = await notification.listing(None, 10)
        assert unread == len(rows) == 2

        # Removing the account leaves nothing that holds a key or could be reported.
        assert await mail_account.delete_account(account.id)
        assert await expiry.held_keys() == set() and await expiry.reconcile() == 0

    asyncio.run(run())
