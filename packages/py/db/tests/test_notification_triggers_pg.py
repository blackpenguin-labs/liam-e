"""Live contracts behind the important-mail and due-task notifications: the switches with their
moment and version, the marker and batch a sync sets on a new delivery, the step that decides those
candidates and stores one entry per finished sync run in one transaction, the insight query that
reads candidates by their marker, the insight job stored with a transaction, the open-job lookup,
the count of open tasks due by an
instant, the schedules that can hold tasks nobody materialized yet, the summary that is stored only
while its kind is on, and the lookup of a dedupe key."""

import asyncio
import os
from datetime import UTC, date, datetime, timedelta

import pytest

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
LATER = T0 + timedelta(hours=2)
PATIENCE = timedelta(hours=1)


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


async def _turn_on(*, important_mail=None, due_tasks=None, now=T0):
    from db.accessors import notification_settings

    row = await notification_settings.get()
    return await notification_settings.update(row.version, important_mail=important_mail, due_tasks=due_tasks, timezone='Europe/Berlin', now=now)


async def _mail(uid, *, account='a', dated=T0, is_read=False, folder='INBOX', unverified=False, flagged=False,
                deadline=None, needs_reply=False, insight=True):
    from db.accessors import mail_message
    from db.engine import get_session_maker
    from db.models.mail_insight import MailInsight

    row = await mail_message.upsert_message(
        account_id=account, folder=folder, provider_uid=uid, internal_date=dated, is_read=is_read, is_flagged=flagged,
        unverified_connector=unverified)
    if insight:
        async with get_session_maker()() as session:
            session.add(MailInsight(message_id=row.id, deadline=deadline, needs_reply=needs_reply, model='test-only'))
            await session.commit()
    return row.id


async def _mark(deliveries, *, not_before=None):
    from db.accessors import mail_message
    from db.engine import get_session_maker

    async with get_session_maker().begin() as session:
        return await mail_message.mark_important_candidates(session, deliveries, not_before=not_before)


async def _markers(*message_ids):
    from db.accessors import mail_message

    rows = [await mail_message.get_message(message_id) for message_id in message_ids]
    return [(row.important_candidate_at, row.important_notified_at) for row in rows]


async def _batch_state(message_id):
    from db.accessors import mail_message

    row = await mail_message.get_message(message_id)
    return row.important_batch, row.important_waiting_since


def _entry_of(account='a'):
    from db.accessors import notification

    def entry_of(message_ids):
        return notification.Entry('important_mail', {'account_id': account, 'count': len(message_ids)}, '/mail', f'important_mail:{account}:{",".join(message_ids)}')

    return entry_of


async def _settle(account='a', *, not_before=T0 - timedelta(days=90), entry_of=None, now=LATER):
    from db.accessors import mail_message

    return await mail_message.settle_important_candidates(
        account, not_before=not_before, patience=PATIENCE, entry_of=entry_of or _entry_of(account), now=now)


async def _entries():
    from db.accessors import notification

    rows, _, _ = await notification.listing(None, 50, now=LATER)
    return [(row.kind, row.params_json) for row in rows]


def test_a_sync_marks_only_unread_verified_mail_delivered_after_the_kind_was_turned_on(pg_db):
    async def run():
        fresh, old, read, unverified, undated = [await _mail(uid, is_read=uid == 'read', unverified=uid == 'unverified')
                                                 for uid in ('fresh', 'old', 'read', 'unverified', 'undated')]
        deliveries = {fresh: T0, old: T0 - timedelta(seconds=1), read: T0, unverified: T0, undated: None, 'no-such-mail': T0}

        # While the kind is off a sync marks nothing.
        assert await _mark(deliveries) == 0
        assert await _markers(fresh) == [(None, None)]

        await _turn_on(important_mail=True)
        assert await _mark({}) == 0
        assert await _mark(deliveries) == 1
        assert await _markers(fresh, old, read, unverified, undated) == [(T0, None), (None, None), (None, None), (None, None), (None, None)]

    asyncio.run(run())


def test_a_mail_indexed_in_the_same_transaction_is_marked_with_its_delivery_time(pg_db):
    async def run():
        from db.accessors import mail_message
        from db.engine import get_session_maker

        await _turn_on(important_mail=True)
        delivered = T0 + timedelta(minutes=5)
        # The sender's own date is older than the switch; the provider's delivery time decides.
        async with get_session_maker().begin() as session:
            row = await mail_message.upsert_message(account_id='a', folder='INBOX', provider_uid='1', internal_date=T0 - timedelta(days=3),
                                                    is_read=False, session=session)
            assert await mail_message.mark_important_candidates(session, {row.id: delivered}) == 1

        assert await _markers(row.id) == [(delivered, None)]
        assert await mail_message.important_candidate_accounts() == ['a']

    asyncio.run(run())


def test_a_sync_marks_only_mail_delivered_after_the_account_was_added(pg_db):
    async def run():
        await _turn_on(important_mail=True)
        added = T0 + timedelta(hours=1)
        before, at, after = [await _mail(uid) for uid in ('before', 'at', 'after')]
        deliveries = {before: added - timedelta(seconds=1), at: added, after: added + timedelta(minutes=5)}

        # A first import: the delivery time decides, mail for mail.
        assert await _mark(deliveries, not_before=added) == 2
        assert await _markers(before, at, after) == [(None, None), (added, None), (added + timedelta(minutes=5), None)]

        # An account older than the switch: the moment the kind was turned on is the later cut-off.
        early, late = await _mail('early'), await _mail('late')
        assert await _mark({early: T0 - timedelta(minutes=1), late: T0}, not_before=T0 - timedelta(days=30)) == 1
        assert await _markers(early, late) == [(None, None), (T0, None)]

    asyncio.run(run())


def test_mail_the_account_already_holds_is_not_marked_as_a_delivery(pg_db):
    async def run():
        from db.accessors import mail_message
        from db.engine import get_session_maker

        async def stored(uid, message_id, *, account='a', folder='INBOX', session=None):
            row = await mail_message.upsert_message(account_id=account, folder=folder, provider_uid=uid, internal_date=T0,
                                                    is_read=False, rfc_message_id=message_id, session=session)
            return row.id

        await _turn_on(important_mail=True)
        # Rows the account already holds in any folder: left behind on a move, or still in the inbox.
        await stored('inbox:7:5', '<archived@example.org>', folder='ARCHIVE')
        await stored('t-6', '<trashed@example.org>', folder='TRASH')
        await stored('7', '<inbox@example.org>', folder='INBOX')
        await stored('1', '<elsewhere@example.org>', account='b')

        # The provider renumbered them on the way back, or delivered a second copy later.
        async with get_session_maker().begin() as session:
            from_archive = await stored('8', '<archived@example.org>', session=session)
            from_trash = await stored('9', '<trashed@example.org>', session=session)
            from_inbox = await stored('16', '<inbox@example.org>', session=session)
            fresh = await stored('10', '<fresh@example.org>', session=session)
            # Another account holding the same Message-ID says nothing about this one.
            foreign = await stored('11', '<elsewhere@example.org>', session=session)
            # Two new rows with one Message-ID, and mail without one: nothing held them before.
            twin_a, twin_b = await stored('12', '<twin@example.org>', session=session), await stored('13', '<twin@example.org>', session=session)
            bare_a, bare_b = await stored('14', '', session=session), await stored('15', '', session=session)
            everything = [from_archive, from_trash, from_inbox, fresh, foreign, twin_a, twin_b, bare_a, bare_b]
            assert await mail_message.mark_important_candidates(session, {message_id: T0 for message_id in everything}) == 6

        assert await _markers(from_archive, from_trash, from_inbox) == [(None, None)] * 3
        assert await _markers(fresh, foreign, twin_a, twin_b, bare_a, bare_b) == [(T0, None)] * 6

    asyncio.run(run())


def test_a_mail_that_was_reported_once_is_never_marked_again(pg_db):
    async def run():
        await _turn_on(important_mail=True)
        reported, plain = await _mail('1', needs_reply=True), await _mail('2', needs_reply=True)
        assert await _mark({reported: T0}) == 1
        assert (await _settle()).reported == 1
        assert await _markers(reported) == [(None, LATER)]

        # A sync that hands the same row over once more, for whatever reason.
        assert await _mark({reported: T0, plain: T0}) == 1
        assert await _markers(reported, plain) == [(None, LATER), (T0, None)]

    asyncio.run(run())


def test_candidates_are_decided_once_and_the_important_ones_are_one_entry(pg_db):
    async def run():
        from db.accessors import mail_message
        from db.engine import get_session_maker
        from db.models.mail_filing import MailFiling
        from db.models.mail_insight import MailInsight

        await _turn_on(important_mail=True)
        deadline =await _mail('deadline', deadline=date(2026, 12, 24))
        reply = await _mail('reply', needs_reply=True)
        # Flagged by the provider: important like in the Important filter, with or without an insight.
        flagged = await _mail('flagged', flagged=True)
        flagged_bare = await _mail('flagged-bare', flagged=True, insight=False)
        plain = await _mail('plain')
        waiting = await _mail('waiting', insight=False)
        # No model run ever summarizes this one; its Date header is far older than its delivery.
        stuck = await _mail('stuck', insight=False, dated=T0 - timedelta(days=400))
        read = await _mail('read', needs_reply=True)
        archived = await _mail('archived', folder='ARCHIVE', needs_reply=True)
        filed = await _mail('filed', needs_reply=True)
        unfiled = await _mail('unfiled', needs_reply=True)
        early = await _mail('early', needs_reply=True)
        other = await _mail('other', account='b', needs_reply=True)
        everything = [deadline, reply, flagged, flagged_bare, plain, waiting, stuck, read, archived, filed, unfiled, early, other]
        # One sync run delivered them all: one batch per account.
        assert await _mark({message_id: T0 for message_id in everything}) == len(everything)
        async with get_session_maker().begin() as session:
            # A filing row without a folder is mail taken out of its app folder again.
            session.add_all([MailFiling(message_id=filed, folder_id='folder-1'), MailFiling(message_id=unfiled, folder_id=None)])
        await mail_message.upsert_message(account_id='a', folder='INBOX', provider_uid='read', internal_date=T0, is_read=True)
        async with get_session_maker().begin() as session:
            row = await mail_message.get_message(early, session)
            row.important_candidate_at = T0 - timedelta(days=100)
            session.add(row)

        assert await mail_message.important_candidate_accounts() == ['a', 'b']
        report = await _settle()

        # Two mails of the run still wait for their summary, so the run is not reported yet.
        assert (report.reported, report.stored, report.waiting) == (0, 0, 2)
        assert await _entries() == []
        important = (deadline, reply, flagged, flagged_bare, unfiled)
        for message_id in important:
            assert await _markers(message_id) == [(T0, None)]
        # Decided without an entry, at once: not important, read, archived, filed, or delivered before the cut-off.
        for message_id in (plain, read, archived, filed, early):
            assert await _markers(message_id) == [(None, None)]
            assert await _batch_state(message_id) == (None, None)
        # No insight yet: the mail waits, from this first step on.
        assert await _markers(waiting, stuck) == [(T0, None), (T0, None)]
        batch, since = await _batch_state(waiting)
        assert batch and since == LATER and await _batch_state(stuck) == (batch, LATER)
        assert await _batch_state(deadline) == (batch, None)
        assert await _markers(other) == [(T0, None)]

        # A mail read meanwhile and one marked unread again; the wait keeps its first moment.
        await mail_message.upsert_message(account_id='a', folder='INBOX', provider_uid='reply', internal_date=T0, is_read=True)
        await mail_message.upsert_message(account_id='a', folder='INBOX', provider_uid='read', internal_date=T0, is_read=False)
        again = await _settle(now=LATER + timedelta(minutes=1))
        assert (again.reported, again.stored, again.waiting) == (0, 0, 2)
        assert await _markers(reply) == [(None, None)]
        assert await _batch_state(stuck) == (batch, LATER)

        # One insight arrives. The other mail still waits, and the run with it.
        async with get_session_maker().begin() as session:
            session.add(MailInsight(message_id=waiting, needs_reply=True, model='test-only'))
        third = await _settle(now=LATER + PATIENCE - timedelta(seconds=1))
        assert (third.reported, third.stored, third.waiting) == (0, 0, 1)
        assert await _entries() == []

        # The patience is over: the mail without a summary is ruled out, and the run is one entry.
        done = LATER + PATIENCE
        fourth = await _settle(now=done)
        assert (fourth.reported, fourth.stored, fourth.waiting) == (5, 1, 0)
        assert await _entries() == [('important_mail', {'account_id': 'a', 'count': 5})]
        for message_id in (deadline, flagged, flagged_bare, unfiled, waiting):
            assert await _markers(message_id) == [(None, done)]
            assert await _batch_state(message_id) == (None, None)
        assert await _markers(stuck) == [(None, None)]
        assert await _batch_state(stuck) == (None, None)

        # A later step, a refreshed row and a summary that comes too late report nothing more.
        await mail_message.upsert_message(account_id='a', folder='INBOX', provider_uid='deadline', internal_date=T0, is_read=False)
        async with get_session_maker().begin() as session:
            session.add(MailInsight(message_id=stuck, needs_reply=True, model='test-only'))
        last = await _settle(now=done + timedelta(hours=1))
        assert (last.reported, last.stored, last.waiting) == (0, 0, 0)
        assert len(await _entries()) == 1
        assert await mail_message.important_candidate_accounts() == ['b']

    asyncio.run(run())


def test_the_account_cut_off_and_a_switch_turned_on_again_drop_older_candidates(pg_db):
    async def run():
        await _turn_on(important_mail=True)
        before_account = await _mail('1', needs_reply=True)
        after_account = await _mail('2', needs_reply=True)
        assert await _mark({before_account: T0, after_account: T0 + timedelta(minutes=10)}) == 2

        report = await _settle(not_before=T0 + timedelta(minutes=5))
        assert (report.reported, report.stored) == (1, True)
        assert await _markers(before_account, after_account) == [(None, None), (None, LATER)]

        # Marked while the kind was on, decided after it was turned off and on again: nothing is reported.
        from_before = await _mail('3', needs_reply=True)
        assert await _mark({from_before: T0 + timedelta(minutes=20)}) == 1
        await _turn_on(important_mail=False, now=T0 + timedelta(hours=1))
        off = await _settle()
        assert (off.reported, off.stored, off.waiting) == (0, False, 0)
        assert await _markers(from_before) == [(T0 + timedelta(minutes=20), None)]
        await _turn_on(important_mail=True, now=T0 + timedelta(hours=1, minutes=30))
        assert (await _settle()).reported == 0
        assert await _markers(from_before) == [(None, None)]
        assert len(await _entries()) == 1

    asyncio.run(run())


def test_an_entry_that_cannot_be_stored_leaves_every_candidate_for_the_next_step(pg_db):
    async def run():
        from db.accessors import mail_message

        await _turn_on(important_mail=True)
        important = await _mail('1', needs_reply=True)
        plain = await _mail('2')
        assert await _mark({important: T0, plain: T0}) == 2

        def broken(message_ids):
            raise RuntimeError('boom')

        with pytest.raises(RuntimeError):
            await _settle(entry_of=broken)

        # Neither the reported nor the silently decided mail lost its marker, and no entry exists.
        assert await _markers(important, plain) == [(T0, None), (T0, None)]
        assert await _entries() == []
        assert await mail_message.important_candidate_accounts() == ['a']

        report = await _settle()
        assert (report.reported, report.stored) == (1, True)
        assert await _markers(important, plain) == [(None, LATER), (None, None)]
        assert await _entries() == [('important_mail', {'account_id': 'a', 'count': 1})]

    asyncio.run(run())


def test_each_sync_run_is_its_own_entry_and_is_stored_only_when_it_is_complete(pg_db):
    async def run():
        from db.engine import get_session_maker
        from db.models.mail_insight import MailInsight

        await _turn_on(important_mail=True)
        first = [await _mail(f'a{index}', needs_reply=True) for index in range(3)]
        slow = await _mail('slow', insight=False)
        second = [await _mail(f'b{index}', needs_reply=True) for index in range(2)]
        # Two sync runs before any notification step ran.
        assert await _mark({message_id: T0 for message_id in [*first, slow]}) == 4
        assert await _mark({message_id: T0 + timedelta(minutes=1) for message_id in second}) == 2
        assert (await _batch_state(first[0]))[0] == (await _batch_state(slow))[0] != (await _batch_state(second[0]))[0]

        # The second run is complete and reported alone; the first waits for its last summary.
        report = await _settle()
        assert (report.reported, report.stored, report.waiting) == (2, 1, 1)
        assert await _entries() == [('important_mail', {'account_id': 'a', 'count': 2})]
        assert await _markers(*first) == [(T0, None)] * 3

        async with get_session_maker().begin() as session:
            session.add(MailInsight(message_id=slow, needs_reply=True, model='test-only'))
        report = await _settle(now=LATER + timedelta(minutes=1))
        assert (report.reported, report.stored, report.waiting) == (4, 1, 0)
        assert sorted(params['count'] for _, params in await _entries()) == [2, 4]

    asyncio.run(run())


def test_markers_from_before_batches_existed_are_one_run_per_account(pg_db):
    async def run():
        from db.accessors import mail_message
        from db.engine import get_session_maker

        await _turn_on(important_mail=True)
        mails = [await _mail(str(index), needs_reply=True) for index in range(2)]
        assert await _mark({message_id: T0 for message_id in mails}) == 2
        async with get_session_maker().begin() as session:
            for message_id in mails:
                row = await mail_message.get_message(message_id, session)
                row.important_batch = None
                session.add(row)

        report = await _settle()
        assert (report.reported, report.stored) == (2, 1)

    asyncio.run(run())


def test_the_insight_query_reads_a_candidate_whatever_its_date_header_says(pg_db):
    async def run():
        from db.accessors import mail_message

        await _turn_on(important_mail=True)
        since = T0 - timedelta(days=14)
        recent = await _mail('recent', insight=False, dated=T0 - timedelta(hours=1))
        # Old or undated mail no sync marked, and read mail: never read by the query.
        await _mail('old', insight=False, dated=since - timedelta(days=1))
        await _mail('plain-undated', insight=False, dated=None)
        await _mail('read', insight=False, dated=since - timedelta(days=300), is_read=True)
        # Sent long ago, or without a Date header at all, but delivered just now.
        late = await _mail('late', insight=False, dated=since - timedelta(days=300))
        undated = await _mail('undated', insight=False, dated=None)
        summarized = await _mail('summarized', dated=since - timedelta(days=300))
        other = await _mail('other', account='b', insight=False, dated=since - timedelta(days=300))
        assert await _mark({late: T0, undated: T0, summarized: T0, other: T0}) == 4

        async def found(**filters):
            rows = await mail_message.unread_without_insight(since=since, limit=10, **filters)
            return [row.id for row in rows]

        # Candidates lead, the dated one first; the old mail no sync marked stays out.
        assert await found(account_id='a') == [late, undated, recent]
        assert set((await found())[:3]) == {late, other, undated} and (await found())[3:] == [recent]
        assert await found(account_id='a', verified_ids=[late, recent]) == [late, recent]
        # The batch limit cuts ordinary mail first.
        assert [row.id for row in await mail_message.unread_without_insight(since=since, limit=2, account_id='a')] == [late, undated]

        # Decided: the marker is gone, and the date bounds the mail again.
        assert (await _settle()).waiting == 2
        assert (await _settle(now=LATER + PATIENCE)).waiting == 0
        assert await found(account_id='a') == [recent]

    asyncio.run(run())


def test_the_insight_job_commits_with_its_transaction_and_a_waiting_one_is_moved_to_now(pg_db):
    async def run():
        from sqlalchemy import select

        from db.accessors import mail_account, mail_job, mail_message
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount
        from db.models.mail_job import MailJob

        async def jobs():
            async with get_session_maker()() as session:
                return list((await session.scalars(select(MailJob).where(MailJob.kind == 'insights').order_by(MailJob.created_at))).all())

        async with get_session_maker().begin() as session:
            session.add(MailAccount(id='a', provider='imap', auth_type='imap_password', email_address='a@example.org'))

        # A transaction that fails takes the job with it, as it takes the mail.
        with pytest.raises(RuntimeError):
            async with mail_message.writing() as session:
                await mail_message.upsert_message(account_id='a', folder='INBOX', provider_uid='1', internal_date=T0, is_read=False, session=session)
                await mail_job.queue_insights(session, 'a')
                raise RuntimeError('boom')
        assert await jobs() == [] and await mail_message.count_for_account('a') == 0

        async with mail_message.writing() as session:
            await mail_message.upsert_message(account_id='a', folder='INBOX', provider_uid='1', internal_date=T0, is_read=False, session=session)
            await mail_job.queue_insights(session, 'a')
        [job] = await jobs()
        assert (job.status, job.dedupe_key, job.payload_json) == ('queued', 'insights:a', '{"account_id": "a"}')
        assert await mail_message.count_for_account('a') == 1

        # An open job is kept: no second one, and one that is due is not touched.
        async with mail_message.writing() as session:
            await mail_job.queue_insights(session, 'a')
        assert [(row.id, row.run_after) for row in await jobs()] == [(job.id, job.run_after)]
        assert await mail_job.enqueue_insights('a') is False

        # Deferred for a retry, with a payload of its own: new mail moves it to now and keeps the payload.
        claimed = await mail_job.claim_next(job.run_after + timedelta(seconds=1), stale_after=timedelta(minutes=5))
        far = job.run_after + timedelta(days=1)
        assert await mail_job.defer(claimed.id, claimed.attempts, run_after=far, payload={'account_id': 'a', 'drain': True}) is True
        assert [row.run_after for row in await jobs()] == [far]
        async with mail_message.writing() as session:
            await mail_job.queue_insights(session, 'a')
        [moved] = await jobs()
        assert moved.id == job.id and moved.run_after < far and moved.payload_json == '{"account_id": "a", "drain": true}'

        # A running job is left alone, and a finished one makes room for a new job.
        running = await mail_job.claim_next(far, stale_after=timedelta(minutes=5))
        async with mail_message.writing() as session:
            await mail_job.queue_insights(session, 'a')
        [same] = await jobs()
        assert (same.id, same.status, same.locked_at) == (running.id, 'running', far)
        assert await mail_job.finish(running.id, running.attempts) is True
        async with mail_message.writing() as session:
            await mail_job.queue_insights(session, 'a')
        assert [row.status for row in await jobs()] == ['done', 'queued']
        # Another account has its own job.
        other = await mail_account.create_account(provider='imap', auth_type='imap_password', email_address='b@example.org')
        assert await mail_job.enqueue_insights(other.id) is True
        assert len(await jobs()) == 3

    asyncio.run(run())


def test_a_sync_commits_new_mail_its_marker_the_cursor_and_the_insight_job_together(pg_db, monkeypatch):
    async def run():
        from unittest.mock import AsyncMock

        from api.mail import sync, sync_imap
        from api.mail.sync_types import SyncChanges
        from db.accessors import mail_job, mail_message, mail_sync_state
        from db.engine import get_session_maker
        from db.models.mail_account import MailAccount

        await _turn_on(important_mail=True)
        async with get_session_maker().begin() as session:
            session.add(MailAccount(id='a', provider='imap', auth_type='imap_password', email_address='a@example.test',
                                    created_at=T0 - timedelta(days=30)))
        await mail_sync_state.save_state(account_id='a', cursor='7:1')

        async def fetch(*_, **__):
            return SyncChanges(cursor='7:2', imap_delivered_at={'2': LATER}, upserts=[
                {'folder': 'INBOX', 'provider_uid': '2', 'imap_uidvalidity': '7', 'is_read': False, 'internal_date': T0}])

        monkeypatch.setattr(sync_imap, 'fetch_changes', fetch)
        monkeypatch.setattr(sync, '_check_native_returns', AsyncMock(return_value={}))
        monkeypatch.setattr(sync, 'refresh_bodies', AsyncMock(return_value=[]))
        monkeypatch.setattr(sync, 'refresh_html_bodies', AsyncMock())

        # The job cannot be stored: the sync publishes nothing, so its retry finds the mail again.
        queue_insights = mail_job.queue_insights
        monkeypatch.setattr(mail_job, 'queue_insights', AsyncMock(side_effect=RuntimeError('boom')))
        failed = await sync.sync_account('a')
        assert failed.status == 'error'
        assert (await mail_sync_state.get_state('a')).cursor == '7:1'
        assert await mail_message.count_for_account('a') == 0
        assert await mail_message.important_candidate_accounts() == []
        assert await mail_job.has_open('insights:a') is False

        monkeypatch.setattr(mail_job, 'queue_insights', queue_insights)
        done = await sync.sync_account('a')
        assert done.status == 'ok' and len(done.new_message_ids) == 1
        assert (await mail_sync_state.get_state('a')).cursor == '7:2'
        assert await _markers(done.new_message_ids[0]) == [(LATER, None)]
        assert await mail_job.has_open('insights:a') is True

    asyncio.run(run())


def test_two_steps_at_the_same_time_report_each_mail_once(pg_db):
    async def run():
        await _turn_on(important_mail=True)
        mails = [await _mail(str(index), needs_reply=True) for index in range(5)]
        assert await _mark({message_id: T0 for message_id in mails}) == 5

        # The insight job and the worker's check, or two insight jobs: the row locks make one wait.
        reports = await asyncio.gather(_settle(), _settle(), _settle())

        assert sorted(report.reported for report in reports) == [0, 0, 5]
        assert sorted(report.stored for report in reports) == [0, 0, 1]
        assert await _entries() == [('important_mail', {'account_id': 'a', 'count': 5})]
        assert await _markers(*mails) == [(None, LATER)] * 5

    asyncio.run(run())


def test_the_entry_brings_its_push_job_in_the_same_transaction(pg_db):
    async def run():
        from db.accessors import mail_job, notification

        await _turn_on(important_mail=True)
        important = await _mail('1', needs_reply=True)
        assert await _mark({important: T0}) == 1

        def with_job(message_ids):
            return notification.Entry('important_mail', {'account_id': 'a', 'count': 1}, '/mail', 'important_mail:a:1', 'push')

        assert (await _settle(entry_of=with_job)).stored == 1
        rows, _, _ = await notification.listing(None, 50, now=LATER)
        assert await mail_job.has_open(f'push:{rows[0].id}') is True

    asyncio.run(run())


def test_an_open_job_is_found_by_its_key_until_it_is_finished(pg_db):
    async def run():
        from db.accessors import mail_account, mail_job

        account = await mail_account.create_account(provider='imap', auth_type='imap_password', email_address='a@example.org')
        key = f'insights:{account.id}'
        assert await mail_job.has_open(key) is False
        await mail_job.enqueue('insights', {'account_id': account.id}, dedupe_key=key, run_after=T0)
        assert await mail_job.has_open(key) is True
        assert await mail_job.has_open('insights:b') is False

        job = await mail_job.claim_next(LATER, stale_after=timedelta(minutes=5))
        assert await mail_job.has_open(key) is True
        assert await mail_job.finish(job.id, job.attempts) is True
        assert await mail_job.has_open(key) is False

    asyncio.run(run())


async def _count(before, before_date, scope='app'):
    from db.accessors import task_occurrence
    from db.engine import get_session_maker

    async with get_session_maker()() as session:
        return await task_occurrence.count_open_due(session, scope=scope, before=before, before_date=before_date)


def test_open_tasks_due_before_an_instant_are_counted_and_archived_or_finished_ones_are_not(pg_db):
    async def run():
        from db.engine import get_session_maker
        from db.models.task_occurrence import TaskOccurrence
        from db.models.task_series import TaskSeries

        async with get_session_maker()() as session:
            live = TaskSeries(scope='app', creation_key='live', creation_hash='h1', title='Example')
            archived = TaskSeries(scope='app', creation_key='old', creation_hash='h2', title='Example', archived=True)
            other = TaskSeries(scope='other', creation_key='live', creation_hash='h3', title='Example')
            session.add_all([live, archived, other])
            for series, due, status in (
                (live, '2026-12-23', 'open'), (live, '2026-12-24', 'open'), (live, '2026-12-25', 'open'),
                (live, '2026-12-24', 'completed'), (live, '2026-12-22', 'cancelled'),
                (archived, '2026-12-24', 'open'), (other, '2026-12-24', 'open'),
            ):
                session.add(TaskOccurrence(series_id=series.id, revision_id=series.id, occurrence_key=f'{status}:{due}', due_local=due, status=status))
            # Timed tasks: the instant decides, whatever wall date the task's own zone gives it. The
            # first is 24 Dec 23:30 in Berlin although its wall date is the 25th; the second is
            # 25 Dec 00:30 in Berlin although its wall date is the 24th.
            for key, due_local, due_at in (
                ('timed-inside', '2026-12-25T07:30:00', datetime(2026, 12, 24, 22, 30, tzinfo=UTC)),
                ('timed-outside', '2026-12-24T18:30:00', datetime(2026, 12, 24, 23, 30, tzinfo=UTC)),
            ):
                session.add(TaskOccurrence(series_id=live.id, revision_id=live.id, occurrence_key=key, due_local=due_local, due_at=due_at))
            await session.commit()

        # The end of 24 Dec in Berlin is 23:00 UTC.
        end_of_day = datetime(2026, 12, 24, 23, 0, tzinfo=UTC)
        assert await _count(end_of_day, '2026-12-25') == 3
        assert await _count(end_of_day + timedelta(hours=1), '2026-12-25') == 4
        assert await _count(end_of_day - timedelta(days=1), '2026-12-24') == 1
        assert await _count(datetime(2026, 12, 1, tzinfo=UTC), '2026-12-01') == 0
        assert await _count(end_of_day, '2026-12-25', scope='other') == 1

    asyncio.run(run())


def test_only_the_current_open_ended_schedule_of_a_live_series_is_listed_with_its_stored_keys(pg_db):
    async def run():
        from db.accessors import task_occurrence, task_schedule_revision
        from db.engine import get_session_maker
        from db.models.task_occurrence import TaskOccurrence
        from db.models.task_schedule_revision import TaskScheduleRevision
        from db.models.task_series import TaskSeries

        async with get_session_maker()() as session:
            series = {name: TaskSeries(scope=scope, creation_key=name, creation_hash=name, title='Example', archived=name == 'archived')
                      for name, scope in (('daily', 'app'), ('replaced', 'app'), ('ended', 'app'), ('future', 'app'), ('archived', 'app'), ('foreign', 'other'))}
            session.add_all(series.values())
            daily = TaskScheduleRevision(series_id=series['daily'].id, version=1, start_local='2026-01-01', rrule='FREQ=DAILY')
            outdated = TaskScheduleRevision(series_id=series['replaced'].id, version=1, start_local='2026-01-01', rrule='FREQ=DAILY')
            current = TaskScheduleRevision(series_id=series['replaced'].id, version=2, start_local='2026-06-01', rrule='FREQ=WEEKLY')
            session.add_all([
                daily, outdated, current,
                TaskScheduleRevision(series_id=series['ended'].id, version=1, start_local='2026-01-01', rrule='FREQ=DAILY', end_key='2026-02-01'),
                TaskScheduleRevision(series_id=series['future'].id, version=1, start_local='2027-01-01', rrule='FREQ=DAILY'),
                TaskScheduleRevision(series_id=series['archived'].id, version=1, start_local='2026-01-01', rrule='FREQ=DAILY'),
                TaskScheduleRevision(series_id=series['foreign'].id, version=1, start_local='2026-01-01', rrule='FREQ=DAILY'),
            ])
            for key, status in (('2026-12-23', 'completed'), ('2026-12-24', 'open')):
                session.add(TaskOccurrence(series_id=series['daily'].id, revision_id=daily.id, occurrence_key=key, due_local=key, status=status))
            session.add(TaskOccurrence(series_id=series['replaced'].id, revision_id=outdated.id, occurrence_key='2026-12-25', due_local='2026-12-25'))
            await session.commit()
            wanted = sorted([daily.id, current.id])
            daily_id, current_id = daily.id, current.id

        async with get_session_maker()() as session:
            listed = await task_schedule_revision.open_ended(session, scope='app', starts_before='2026-12-25')
            assert [revision.id for revision in listed] == wanted
            assert await task_schedule_revision.open_ended(session, scope='app', starts_before='2026-01-01') == []

            # A key counts as stored in any state, and only for the revision that holds it.
            keys = ['2026-12-23', '2026-12-24', '2026-12-25']
            assert await task_occurrence.existing_keys(session, daily_id, keys) == {'2026-12-23', '2026-12-24'}
            assert await task_occurrence.existing_keys(session, current_id, keys) == set()
            assert await task_occurrence.existing_keys(session, daily_id, []) == set()

    asyncio.run(run())


def test_the_summary_counts_tasks_beyond_the_materialized_horizon_exactly_like_after_a_reconcile(pg_db):
    async def run():
        from zoneinfo import ZoneInfo

        from api.tasks import due
        from api.tasks.create import create
        from api.tasks.reconcile import reconcile_current
        from db.accessors import task_occurrence, task_schedule_revision
        from db.engine import get_session_maker

        berlin = ZoneInfo('Europe/Berlin')
        created = datetime(2026, 1, 1, tzinfo=UTC)
        day = date(2026, 3, 10)

        async def reconcile_page(series_id, *, now, advance):
            """One page of three, as the Tasks page asks for one; whether the run is complete."""
            async with get_session_maker().begin() as session:
                cursor = (await task_schedule_revision.current(session, series_id)).reconcile_cursor if advance else None
                _, _, done = await reconcile_current(session, series_id=series_id, cursor=cursor, advance=advance, now=now, limit=3)
                return done

        async def reconcile(series_id, *, now, advance):
            while not await reconcile_page(series_id, now=now, advance=advance):
                advance = False

        tasks = {}
        async with get_session_maker().begin() as session:
            for key, start, zone, rule in (
                ('once', day, 'Europe/Berlin', None),
                ('weekly', date(2026, 1, 5), 'Europe/Berlin', 'FREQ=WEEKLY'),
                # 17:00 in New York is 22:00 in Berlin on the same day; 23:30 is 04:30 on the next one.
                ('evening', datetime(2026, 3, 10, 17, 0), 'America/New_York', None),
                ('night', datetime(2026, 3, 10, 23, 30), 'America/New_York', None),
                ('later', date(2026, 3, 11), 'Europe/Berlin', None),
            ):
                tasks[key], _ = await create(session, creation_key=key, title='Example', start=start, zone=zone, rule=rule)
        # What creating a task materializes: the 30 days after that moment.
        for series in tasks.values():
            await reconcile(series.id, now=created, advance=False)
        async with get_session_maker()() as session:
            stored = await task_occurrence.list_page(session, scope='app', status=None, due_from=None, due_to=None, after=None, limit=100)
        assert sorted(row.occurrence_key for row in stored) == ['2026-01-05', '2026-01-12', '2026-01-19', '2026-01-26']

        # Nobody opened the Tasks page since: the one-off tasks and six more weeks have no row.
        assert await due.count_open_due(day=day, zone=berlin) == 4 + 6 + 2
        assert await due.count_open_due(day=date(2026, 3, 11), zone=berlin) == 4 + 6 + 2 + 2
        assert await due.count_open_due(day=date(2026, 1, 20), zone=berlin) == 3
        # Counting stores nothing.
        async with get_session_maker()() as session:
            assert len(await task_occurrence.list_page(session, scope='app', status=None, due_from=None, due_to=None, after=None, limit=100)) == 4

        # A finished occurrence is not open.
        async with get_session_maker().begin() as session:
            first = await task_occurrence.get(session, stored[0].id)
            first.status = 'completed'
            session.add(first)
        assert await due.count_open_due(day=day, zone=berlin) == 11

        # A reconcile that stopped after its first page: what it stored is not counted a second time.
        opened = datetime(2026, 3, 10, 9, tzinfo=UTC)
        assert await reconcile_page(tasks['weekly'].id, now=opened, advance=True) is False
        assert await due.count_open_due(day=day, zone=berlin) == 11

        # After the reconcile the Tasks page runs, the same tasks are counted from their rows.
        await reconcile(tasks['weekly'].id, now=opened, advance=False)
        for key in ('once', 'evening', 'night', 'later'):
            await reconcile(tasks[key].id, now=opened, advance=True)
        async with get_session_maker()() as session:
            assert len(await task_occurrence.list_page(session, scope='app', status=None, due_from=None, due_to=None, after=None, limit=100)) == 4 + 10 + 4
        assert await due.count_open_due(day=day, zone=berlin) == 11
        assert await due.count_open_due(day=date(2026, 3, 11), zone=berlin) == 13

    asyncio.run(run())


def test_the_task_summary_is_stored_once_and_only_while_its_kind_is_on(pg_db):
    async def run():
        from db.accessors import notification, notification_settings

        summary = notification.Entry('due_tasks', {'count': 2, 'date': '2026-12-02'}, '/tasks', 'due_tasks:2026-12-02')

        # Off, also before the settings row exists: nothing is stored.
        assert await notification_settings.store_due_summary(summary, expected_since=T0, now=LATER) is False
        await _turn_on(important_mail=True)
        assert await notification_settings.store_due_summary(summary, expected_since=T0, now=LATER) is False
        assert await _entries() == []

        await _turn_on(due_tasks=True)
        assert await notification_settings.store_due_summary(summary, expected_since=T0, now=LATER) is True
        assert await notification_settings.store_due_summary(summary, expected_since=T0, now=LATER) is False
        assert await _entries() == [('due_tasks', {'count': 2, 'date': '2026-12-02'})]

        await _turn_on(due_tasks=False)
        next_day = notification.Entry('due_tasks', {'count': 1, 'date': '2026-12-03'}, '/tasks', 'due_tasks:2026-12-03')
        assert await notification_settings.store_due_summary(next_day, expected_since=T0, now=LATER) is False
        assert len(await _entries()) == 1

        # Turned on again: a summary counted under the earlier activation is refused, and one
        # counted under the new activation is stored.
        await _turn_on(due_tasks=True, now=LATER)
        assert await notification_settings.store_due_summary(next_day, expected_since=T0, now=LATER) is False
        assert len(await _entries()) == 1
        assert await notification_settings.store_due_summary(next_day, expected_since=LATER, now=LATER) is True
        assert len(await _entries()) == 2

    asyncio.run(run())


SWITCHES = {'important_mail': 'important_mail_since', 'due_tasks': 'due_tasks_since'}


def test_a_push_belongs_to_the_activation_that_stored_its_entry(pg_db):
    async def run():
        from db.accessors import notification

        async def announced(row):
            found = await notification.unread_of_kind(row.id, switches=SWITCHES)
            return None if found is None else found[1]

        # A kind without a switch is announced whatever the switches say, also before any were saved.
        plain = await notification.create('account_auth_expired', {'account_id': 'a'}, '/accounts', 'key-1', now=T0)
        assert await announced(plain) == 1

        await _turn_on(important_mail=True, due_tasks=True, now=T0)
        first = await notification.create('important_mail', {'account_id': 'a', 'count': 1}, '/mail', 'mail-1', now=T0 + timedelta(minutes=10))
        second = await notification.create('important_mail', {'account_id': 'a', 'count': 2}, '/mail', 'mail-2', now=T0 + timedelta(minutes=20))
        summary = await notification.create('due_tasks', {'count': 1, 'date': '2026-12-01'}, '/tasks', 'tasks-1', now=T0 + timedelta(minutes=30))
        assert [await announced(row) for row in (first, second, summary)] == [2, 2, 1]

        # Off: nothing of that kind is announced; the other kind is not touched.
        await _turn_on(important_mail=False, now=T0 + timedelta(hours=1))
        assert [await announced(row) for row in (first, second, summary, plain)] == [None, None, 1, 1]

        # On again: what was stored before stays silent and is not counted with what comes now.
        again = T0 + timedelta(hours=2)
        await _turn_on(important_mail=True, now=again)
        assert [await announced(row) for row in (first, second)] == [None, None]
        third = await notification.create('important_mail', {'account_id': 'a', 'count': 3}, '/mail', 'mail-3', now=again)
        assert [await announced(row) for row in (first, second, third, summary)] == [None, None, 1, 1]
        # Without the switches the accessor counts every unread entry of the kind, as before.
        assert (await notification.unread_of_kind(third.id))[1] == 3

    asyncio.run(run())


def test_an_entry_is_never_dated_before_its_kind_was_turned_on(pg_db):
    async def run():
        from db.accessors import notification, notification_settings

        # The producer took its clock before the owner turned the kind on (again).
        on = LATER + timedelta(minutes=5)
        await _turn_on(important_mail=True, due_tasks=True, now=on)
        important = await _mail('1', needs_reply=True)
        assert await _mark({important: on}) == 1
        assert (await _settle(now=LATER)).stored == 1
        summary = notification.Entry('due_tasks', {'count': 1, 'date': '2026-12-01'}, '/tasks', 'due_tasks:2026-12-01')
        assert await notification_settings.store_due_summary(summary, expected_since=T0, now=LATER) is False
        assert await notification_settings.store_due_summary(summary, expected_since=on, now=LATER) is True

        rows, _, _ = await notification.listing(None, 50, now=on)
        assert [row.created_at for row in rows] == [on, on]
        for row in rows:
            assert (await notification.unread_of_kind(row.id, switches=SWITCHES))[1] == 1

    asyncio.run(run())


def test_a_task_stored_while_the_count_runs_is_still_counted(pg_db, monkeypatch):
    async def run():
        from zoneinfo import ZoneInfo

        from api.tasks import due
        from api.tasks.create import create
        from db.accessors import task_occurrence
        from db.engine import get_session_maker
        from db.models.task_occurrence import TaskOccurrence

        day = date(2026, 3, 10)
        async with get_session_maker().begin() as session:
            series, _ = await create(session, creation_key='once', title='Example', start=day, zone='Europe/Berlin', rule=None)
        series_id = series.id
        assert await due.count_open_due(day=day, zone=ZoneInfo('Europe/Berlin')) == 1

        original = task_occurrence.existing_keys

        async def stored_in_between(session, revision_id, keys):
            # A reconcile commits the occurrence after the stored ones were counted and before the
            # lookup of what exists.
            async with get_session_maker().begin() as other:
                other.add(TaskOccurrence(series_id=series_id, revision_id=revision_id, occurrence_key=keys[0], due_local=keys[0]))
            return await original(session, revision_id, keys)

        monkeypatch.setattr(task_occurrence, 'existing_keys', stored_in_between)
        # Not zero: the count did not see the row, so the lookup must not see it either.
        assert await due.count_open_due(day=day, zone=ZoneInfo('Europe/Berlin')) == 1

        monkeypatch.setattr(task_occurrence, 'existing_keys', original)
        assert await due.count_open_due(day=day, zone=ZoneInfo('Europe/Berlin')) == 1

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
