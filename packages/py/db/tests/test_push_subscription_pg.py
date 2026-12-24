"""Live contracts of the push subscription table: one row per endpoint hash, the bound on the
table, the lock screen choice, removal, and the unread count a push message is built from."""

import asyncio
import os

import pytest

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')


async def _hashes():
    from db.accessors import push_subscription

    return [row.endpoint_hash for row in await push_subscription.list_all()]


def test_subscribing_an_endpoint_again_replaces_its_payload_and_keeps_the_choice(pg_db):
    async def run():
        from db.accessors import push_subscription

        first = await push_subscription.store('hash-1', 'sealed-1', keep=20)
        assert (first.details, await push_subscription.count()) == (False, 1)
        assert (await push_subscription.set_details('hash-1', True)).details is True

        again = await push_subscription.store('hash-1', 'sealed-2', keep=20)

        assert (again.id, again.encrypted_payload, again.details) == (first.id, 'sealed-2', True)
        assert again.updated_at >= first.updated_at and again.created_at == first.created_at
        assert await _hashes() == ['hash-1']
        assert (await push_subscription.get('hash-1')).encrypted_payload == 'sealed-2'
        assert await push_subscription.get('other') is None

    asyncio.run(run())


def test_racing_subscriptions_of_one_endpoint_store_one_row(pg_db):
    async def run():
        from db.accessors import push_subscription

        rows = await asyncio.gather(*(push_subscription.store('hash-1', f'sealed-{index}', keep=20) for index in range(5)))

        assert len({row.id for row in rows}) == 1 and await push_subscription.count() == 1

    asyncio.run(run())


def test_the_unique_constraint_refuses_a_second_row_directly(pg_db):
    async def run():
        from sqlalchemy.exc import IntegrityError
        from db.engine import get_session_maker
        from db.models.push_subscription import PushSubscription

        async with get_session_maker()() as session:
            session.add(PushSubscription(endpoint_hash='same', encrypted_payload='a'))
            await session.commit()
        with pytest.raises(IntegrityError):
            async with get_session_maker()() as session:
                session.add(PushSubscription(endpoint_hash='same', encrypted_payload='b'))
                await session.commit()

    asyncio.run(run())


def test_only_the_newest_subscriptions_are_kept_and_the_stored_one_always_is(pg_db):
    async def run():
        from db.accessors import push_subscription

        for index in range(4):
            await push_subscription.store(f'hash-{index}', 'sealed', keep=3)
        assert sorted(await _hashes()) == ['hash-1', 'hash-2', 'hash-3']

        # Confirming an old subscription again makes it the newest.
        await push_subscription.store('hash-1', 'sealed', keep=3)
        await push_subscription.store('hash-4', 'sealed', keep=3)
        assert sorted(await _hashes()) == ['hash-1', 'hash-3', 'hash-4']

        await push_subscription.store('hash-5', 'sealed', keep=1)
        assert await _hashes() == ['hash-5']

    asyncio.run(run())


def test_the_lock_screen_choice_and_removal_report_a_missing_device(pg_db):
    async def run():
        from db.accessors import push_subscription

        row = await push_subscription.store('hash-1', 'sealed', keep=20)
        other = await push_subscription.store('hash-2', 'sealed', keep=20)

        assert await push_subscription.set_details('missing', True) is None
        assert (await push_subscription.set_details('hash-1', True)).details is True
        assert (await push_subscription.get('hash-2')).details is False
        assert (await push_subscription.set_details('hash-1', False)).details is False

        assert await push_subscription.remove('hash-1') is True
        assert await push_subscription.remove('hash-1') is False
        assert await push_subscription.remove_by_id(row.id) is False
        assert await push_subscription.remove_by_id(other.id) is True
        assert await push_subscription.count() == 0

    asyncio.run(run())


def test_a_push_counts_the_unread_entries_of_its_kind_and_skips_a_read_entry(pg_db):
    async def run():
        from db.accessors import notification

        first = await notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-1')
        second = await notification.create('account_auth_expired', {'account_id': 'b'}, '/accounts', 'key-2')
        await notification.create('other_kind', {}, '/accounts', 'key-3')

        row, count = await notification.unread_of_kind(first.id)
        assert (row.id, row.kind, count) == (first.id, 'account_auth_expired', 2)

        assert await notification.mark_read(second.id) is True
        assert (await notification.unread_of_kind(first.id))[1] == 1
        assert await notification.unread_of_kind(second.id) is None
        assert await notification.unread_of_kind('missing') is None

    asyncio.run(run())
