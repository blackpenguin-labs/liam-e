"""Live contracts of the notification table: the unique dedupe key, paging, read marks and cleanup."""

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
        return list((await session.scalars(select(Notification).order_by(Notification.created_at))).all())


def test_the_database_keeps_one_row_per_dedupe_key_even_when_producers_race(pg_db):
    async def run():
        from db.accessors import notification

        results = await asyncio.gather(*(notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-1') for _ in range(5)))
        assert sum(row is not None for row in results) == 1
        assert await notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-2') is not None
        assert {row.dedupe_key for row in await _rows()} == {'key-1', 'key-2'}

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


def test_releasing_a_key_keeps_the_entry_and_lets_the_next_event_in(pg_db):
    async def run():
        from db.accessors import notification

        first = await notification.create('k', {}, '/accounts', 'episode', now=T0)
        assert await notification.create('k', {}, '/accounts', 'episode') is None
        assert await notification.release('episode') == 1
        assert await notification.release('episode') == 0
        second = await notification.create('k', {}, '/accounts', 'episode', now=T0 + timedelta(minutes=1))
        assert second is not None and second.id != first.id
        assert {row.id for row in await _rows()} == {first.id, second.id}
        assert await notification.unread_count() == 2

    asyncio.run(run())


def test_the_page_runs_newest_first_and_the_cursor_continues_after_the_last_row(pg_db):
    async def run():
        from db.accessors import notification

        for index in range(5):
            await notification.create('k', {'n': index}, '/accounts', f'key-{index}', now=T0 + timedelta(minutes=index))
        # Equal timestamps order by id, so no row is skipped or repeated across the cursor.
        await notification.create('k', {'n': 5}, '/accounts', 'key-5', now=T0 + timedelta(minutes=4))

        seen, cursor = [], None
        while True:
            rows, more = await notification.page(cursor, 2)
            seen += [row.dedupe_key for row in rows]
            if not more:
                break
            cursor = (rows[-1].created_at, rows[-1].id)
        assert sorted(seen) == [f'key-{index}' for index in range(6)] and len(seen) == 6
        assert seen[-1] == 'key-0'

    asyncio.run(run())


def test_read_marks_keep_the_first_time_and_the_count_follows(pg_db):
    async def run():
        from db.accessors import notification

        first = await notification.create('k', {}, '/accounts', 'a', now=T0)
        await notification.create('k', {}, '/accounts', 'b', now=T0 + timedelta(minutes=1))
        assert await notification.unread_count() == 2
        assert await notification.mark_read(first.id, now=T0 + timedelta(hours=1)) is True
        assert await notification.mark_read(first.id, now=T0 + timedelta(hours=2)) is True
        assert await notification.mark_read('missing') is False
        assert [row.read_at for row in await _rows()][0] == T0 + timedelta(hours=1)
        assert await notification.unread_count() == 1
        assert await notification.mark_all_read() == 1
        assert await notification.mark_all_read() == 0
        assert await notification.unread_count() == 0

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


def test_cleanup_keeps_the_entry_that_holds_the_dedupe_of_an_ongoing_event(pg_db):
    async def run():
        from db.accessors import notification

        held = await notification.create('k', {}, '/accounts', 'ongoing:a', now=T0)
        ended = await notification.create('k', {}, '/accounts', 'ongoing:b', now=T0)
        other = await notification.create('k', {}, '/accounts', 'once:c', now=T0)
        for row in (held, ended, other):
            await notification.mark_read(row.id, now=T0)
        await notification.release('ongoing:b')
        later = T0 + notification.RETENTION + timedelta(days=1)

        assert await notification.cleanup(later, held_prefixes=('ongoing:',)) == 2
        # The read entry of the ongoing event stays, so the same event cannot notify again ...
        assert [row.id for row in await _rows()] == [held.id]
        assert await notification.create('k', {}, '/accounts', 'ongoing:a') is None
        # ... until its key is released; then retention may remove it.
        await notification.release('ongoing:a')
        assert await notification.cleanup(later, held_prefixes=('ongoing:',)) == 1
        assert await _rows() == []

    asyncio.run(run())
