"""Live contracts behind the important-mail and due-task notifications: the switches with their
moment and version, the query for unread important mail that no notification counted yet, its
marker, the count of open tasks due, and the lookup of a dedupe key."""

import asyncio
import os
from datetime import UTC, date, datetime, timedelta

import pytest

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


def test_switches_start_off_keep_their_moment_and_guard_the_version(pg_db):
    async def run():
        from db.accessors import notification_settings
        from db.accessors.prompt_template import StaleVersion

        fresh = await notification_settings.get()
        assert (fresh.important_mail_since, fresh.due_tasks_since, fresh.timezone, fresh.version) == (None, None, None, 1)

        on = await notification_settings.update(1, important_mail=True, timezone='Europe/Berlin', now=T0)
        assert (on.important_mail_since, on.due_tasks_since, on.timezone, on.version) == (T0, None, 'Europe/Berlin', 2)

        # A switch already in the requested state keeps its moment and does not advance the version.
        again = await notification_settings.update(2, important_mail=True, now=T0 + timedelta(hours=1))
        assert (again.important_mail_since, again.version) == (T0, 2)

        with pytest.raises(StaleVersion):
            await notification_settings.update(1, due_tasks=True)

        off = await notification_settings.update(2, important_mail=False, due_tasks=True, now=T0 + timedelta(days=1))
        assert (off.important_mail_since, off.due_tasks_since, off.version) == (None, T0 + timedelta(days=1), 3)
        assert (await notification_settings.get()).version == 3

    asyncio.run(run())


async def _mail(uid, *, account='a', delivered=T0, is_read=False, folder='INBOX', unverified=False, deadline=None, needs_reply=False, insight=True):
    from db.accessors import mail_message
    from db.engine import get_session_maker
    from db.models.mail_insight import MailInsight

    row = await mail_message.upsert_message(
        account_id=account, folder=folder, provider_uid=uid, internal_date=delivered, is_read=is_read, unverified_connector=unverified)
    if insight:
        async with get_session_maker()() as session:
            session.add(MailInsight(message_id=row.id, deadline=deadline, needs_reply=needs_reply, model='test-only'))
            await session.commit()
    return row.id


def test_only_unread_verified_inbox_mail_with_a_deadline_or_reply_request_is_listed_once(pg_db):
    async def run():
        from db.accessors import mail_message

        deadline = await _mail('1', deadline=date(2026, 12, 24))
        reply = await _mail('2', needs_reply=True)
        await _mail('3')  # an insight without a deadline or a reply request
        await _mail('4', insight=False)  # no insight yet
        await _mail('5', is_read=True, needs_reply=True)
        await _mail('6', folder='ARCHIVE', needs_reply=True)
        await _mail('7', unverified=True, needs_reply=True)
        await _mail('8', delivered=T0 - timedelta(seconds=1), needs_reply=True)  # delivered before the cut-off
        await _mail('9', delivered=None, needs_reply=True)
        await _mail('10', account='b', needs_reply=True)

        assert await mail_message.important_unnotified('a', since=T0) == sorted([deadline, reply])

        marked = await mail_message.mark_important_notified([deadline, reply], T0 + timedelta(minutes=1))
        assert marked == 2
        assert await mail_message.important_unnotified('a', since=T0) == []
        # A mark that exists keeps its time; marking nothing changes nothing.
        assert await mail_message.mark_important_notified([deadline], T0 + timedelta(hours=1)) == 0
        assert await mail_message.mark_important_notified([], T0) == 0

        # A refreshed row keeps its marker, so a later sync never reports the same mail again.
        await mail_message.upsert_message(account_id='a', folder='INBOX', provider_uid='1', internal_date=T0, is_read=False)
        assert await mail_message.important_unnotified('a', since=T0) == []

    asyncio.run(run())


def test_open_tasks_due_up_to_a_local_day_are_counted_and_archived_or_finished_ones_are_not(pg_db):
    async def run():
        from db.accessors import task_occurrence
        from db.engine import get_session_maker
        from db.models.task_occurrence import TaskOccurrence
        from db.models.task_series import TaskSeries

        async with get_session_maker()() as session:
            live = TaskSeries(scope='app', creation_key='live', creation_hash='h1', title='Example')
            archived = TaskSeries(scope='app', creation_key='old', creation_hash='h2', title='Example', archived=True)
            other = TaskSeries(scope='other', creation_key='live', creation_hash='h3', title='Example')
            session.add_all([live, archived, other])
            for series, due, status in (
                (live, '2026-12-23', 'open'), (live, '2026-12-24', 'open'), (live, '2026-12-24T18:30:00', 'open'),
                (live, '2026-12-25', 'open'), (live, '2026-12-24', 'completed'), (live, '2026-12-22', 'cancelled'),
                (archived, '2026-12-24', 'open'), (other, '2026-12-24', 'open'),
            ):
                session.add(TaskOccurrence(series_id=series.id, revision_id='revision', occurrence_key=f'{status}:{due}', due_local=due, status=status))
            await session.commit()

        assert await task_occurrence.count_open_due(scope='app', before_local='2026-12-25') == 3
        assert await task_occurrence.count_open_due(scope='app', before_local='2026-12-24') == 1
        assert await task_occurrence.count_open_due(scope='app', before_local='2026-12-01') == 0

    asyncio.run(run())


def test_a_dedupe_key_is_found_whether_or_not_its_entry_was_read(pg_db):
    async def run():
        from db.accessors import notification

        assert await notification.has_key('important_mail:a:1') is False
        row = await notification.create('important_mail', {'account_id': 'a', 'count': 2}, '/mail', 'important_mail:a:1')
        assert await notification.has_key('important_mail:a:1') is True
        await notification.mark_read(row.id)
        assert await notification.has_key('important_mail:a:1') is True
        assert await notification.has_key('important_mail:a:2') is False

    asyncio.run(run())
