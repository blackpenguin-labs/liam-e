"""Live contracts of routines (#304): planning and claiming runs, the limits, the scope ceiling of a
routine turn, and the proposal claim that never takes a standing approval for such a turn."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')

T0 = datetime(2027, 3, 26, 6, tzinfo=UTC)


def _fields(**values):
    return {'name': 'Example', 'prompt': 'What is due today?', 'start_local': '2027-03-01T07:00', 'timezone': 'Europe/Berlin',
            'rrule': 'FREQ=DAILY', **values}


async def _routine(**values):
    from db.accessors import routine

    return await routine.create(next_run_at=values.pop('next_run_at', T0), **_fields(**values))


async def _connect(name):
    from api.mail import service

    return await service.upsert_account(provider='imap', auth_type='imap_password', email_address=f'{name}@example.test')


async def _resolve(**kwargs):
    from db.accessors import chat_context

    options = dict(conversation_id=None, title='Example', model=None, revision_id=None, account_id=None, app_prompt_version='test')
    return await chat_context.resolve(**(options | kwargs))


def test_two_workers_plan_one_run_and_an_open_run_makes_the_next_one_skipped(pg_db):
    async def run():
        from db.accessors import routine, routine_run

        row = await _routine()
        tomorrow = T0 + timedelta(days=1)
        plans = await asyncio.gather(*[routine.plan_run(row.id, expected_next_run_at=T0, expected_version=1, planned_at=T0, next_run_at=tomorrow)
                                       for _ in range(4)])
        queued, = [plan for plan in plans if plan is not None]
        assert (queued.status, queued.origin, queued.planned_at) == ('queued', 'schedule', T0)
        assert (await routine.get(row.id)).next_run_at == tomorrow
        assert await routine.due(T0) == [] and [due.id for due in await routine.due(tomorrow)] == [row.id]

        # The next planned time arrives while that run is still open: recorded, never queued.
        skipped = await routine.plan_run(row.id, expected_next_run_at=tomorrow, expected_version=1, planned_at=tomorrow,
                                         next_run_at=tomorrow + timedelta(days=1))
        assert (skipped.status, skipped.error_code) == ('skipped', 'previous_run_active') and skipped.finished_at is not None
        assert [run.status for run in await routine_run.list_for_routine(row.id, limit=10)] == ['skipped', 'queued']
        # The open run is where the routine stands, not the newer row of the time it made skip.
        assert (await routine_run.latest_by_routine([row.id]))[row.id].id == queued.id
        # Once it has ended it is still the run that ended last: the skip was recorded before.
        claimed = await routine_run.claim_next(tomorrow)
        assert claimed.id == queued.id
        assert await routine_run.finish(claimed.id, claimed.attempts, status='done', now=datetime.now(UTC) + timedelta(minutes=1))
        assert (await routine_run.latest_by_routine([row.id]))[row.id].id == queued.id
        # A run that is queued afterwards is open and comes first again.
        manual = await routine.run_now(row.id)
        assert (await routine_run.latest_by_routine([row.id]))[row.id].id == manual.id
        assert await routine_run.finish((await routine_run.claim_next(tomorrow)).id, 1, status='done', now=datetime.now(UTC) + timedelta(minutes=2))

        # A planned time that already has its scheduled run gets no second one, even after a reset.
        await routine.update(row.id, 1, next_run_at=tomorrow)
        assert await routine.plan_run(row.id, expected_next_run_at=tomorrow, expected_version=2, planned_at=tomorrow, next_run_at=None) is None
        # A paused routine is neither due nor planned.
        await routine.resume(row.id, (await routine.pause(row.id)).version, next_run_at=T0)
        paused = await routine.pause(row.id)
        assert await routine.due(T0 + timedelta(days=9)) == []
        assert await routine.plan_run(row.id, expected_next_run_at=T0, expected_version=paused.version, planned_at=T0 + timedelta(days=9),
                                      next_run_at=None) is None

    asyncio.run(run())


def test_a_planner_that_read_an_earlier_version_of_the_routine_plans_nothing(pg_db):
    async def run():
        from db.accessors import routine, routine_run

        row = await _routine()
        # The owner makes the daily routine weekly; the next occurrence stays the same.
        changed = await routine.update(row.id, 1, next_run_at=T0, rrule='FREQ=WEEKLY')
        assert (changed.next_run_at, changed.version) == (T0, 2)
        # A planner that read the daily schedule would store tomorrow as the next run.
        assert await routine.plan_run(row.id, expected_next_run_at=T0, expected_version=1, planned_at=T0,
                                      next_run_at=T0 + timedelta(days=1)) is None
        assert (await routine.get(row.id)).next_run_at == T0 and await routine_run.list_for_routine(row.id, limit=10) == []
        # The planner that read the current version plans the run; planning leaves the version alone.
        planned = await routine.plan_run(row.id, expected_next_run_at=T0, expected_version=2, planned_at=T0,
                                         next_run_at=T0 + timedelta(days=7))
        stored = await routine.get(row.id)
        assert planned.status == 'queued' and (stored.next_run_at, stored.version) == (T0 + timedelta(days=7), 2)
        # A change that keeps the schedule (a new name) advances the version as well.
        await routine.update(row.id, 2, reschedule=False, name='Renamed')
        assert await routine.plan_run(row.id, expected_next_run_at=T0 + timedelta(days=7), expected_version=2,
                                      planned_at=T0 + timedelta(days=7), next_run_at=T0 + timedelta(days=14)) is None

    asyncio.run(run())


def test_a_run_is_settled_together_with_its_notification_or_not_at_all(pg_db):
    async def run():
        from sqlalchemy.exc import IntegrityError
        from db.accessors import notification, routine, routine_run

        async def entries():
            return [(item.kind, item.target, item.dedupe_key) for item in (await notification.listing(None, 10))[0]]

        def entry(run, kind='routine_run_done', target='/chat/example'):
            return notification.Entry(kind, {'routine_id': run.routine_id, 'run_id': run.id, 'error_code': ''}, target, f'routine_run:{run.id}')

        row = await _routine()
        queued = await routine.run_now(row.id, now=T0)
        claimed = await routine_run.claim_next(T0)
        # An entry that cannot be stored takes the settlement back with it.
        with pytest.raises(IntegrityError):
            await routine_run.finish(claimed.id, claimed.attempts, status='done', now=T0, notification=entry(claimed, target=None))
        assert (await routine_run.get(queued.id)).status == 'running' and await entries() == []
        # A claim that was lost settles nothing and reports nothing.
        assert not await routine_run.finish(claimed.id, claimed.attempts + 1, status='done', now=T0, notification=entry(claimed))
        assert await entries() == []
        assert await routine_run.finish(claimed.id, claimed.attempts, status='done', now=T0, notification=entry(claimed))
        assert (await routine_run.get(queued.id)).status == 'done'
        assert await entries() == [('routine_run_done', '/chat/example', f'routine_run:{queued.id}')]

        # The sweep follows the same rule: failed and reported in one transaction, or left for the next sweep.
        lost = await routine.run_now(row.id, now=T0)
        await routine_run.claim_next(T0)
        late, limit = T0 + timedelta(minutes=20), timedelta(minutes=15)
        with pytest.raises(IntegrityError):
            await routine_run.fail_stale(late, stale_after=limit, notification=lambda run: entry(run, target=None))
        assert (await routine_run.get(lost.id)).status == 'running' and len(await entries()) == 1
        failed, = await routine_run.fail_stale(late, stale_after=limit, notification=lambda run: entry(run, 'routine_run_failed', '/settings/chat'))
        assert (failed.id, (await routine_run.get(lost.id)).status) == (lost.id, 'failed')
        assert ('routine_run_failed', '/settings/chat', f'routine_run:{lost.id}') in await entries() and len(await entries()) == 2

    asyncio.run(run())


def test_a_routine_has_one_open_run_whoever_asks(pg_db):
    async def run():
        from sqlalchemy.exc import IntegrityError
        from db.accessors import routine, routine_run
        from db.engine import get_session_maker
        from db.models.routine_run import RoutineRun

        row = await _routine()
        results = await asyncio.gather(*[routine.run_now(row.id, now=T0) for _ in range(4)], return_exceptions=True)
        manual, = [result for result in results if not isinstance(result, Exception)]
        assert sum(isinstance(result, routine.RunActive) for result in results) == 3
        # The index is the last guard, whatever path writes the row.
        with pytest.raises(IntegrityError):
            async with get_session_maker().begin() as session:
                session.add(RoutineRun(routine_id=row.id, origin='manual', planned_at=T0))
        claimed = await routine_run.claim_next(T0)
        assert claimed.id == manual.id
        with pytest.raises(routine.RunActive):
            await routine.run_now(row.id)
        assert await routine_run.finish(claimed.id, claimed.attempts, status='done', now=T0)
        assert (await routine.run_now(row.id, now=T0)).status == 'queued'
        with pytest.raises(LookupError):
            await routine.run_now('missing')

    asyncio.run(run())


@pytest.mark.parametrize("resume_before_deferral", [False, True])
def test_pausing_settles_queued_scheduled_runs_but_leaves_manual_and_claimed_ones(pg_db, resume_before_deferral):
    async def run():
        from db.accessors import routine, routine_run

        row = await _routine()
        scheduled = await routine.plan_run(row.id, expected_next_run_at=T0, expected_version=1, planned_at=T0, next_run_at=T0 + timedelta(days=1))
        assert scheduled.status == 'queued'
        paused = await routine.pause(row.id)
        settled = await routine_run.get(scheduled.id)
        assert (settled.status, settled.error_code) == ('skipped', 'routine_paused') and settled.finished_at is not None
        # Resuming before any claim finds nothing of the old plan to execute.
        await routine.resume(row.id, paused.version, next_run_at=T0 + timedelta(days=2))
        assert await routine_run.claim_next(T0 + timedelta(days=3)) is None
        # Negative cases: a queued manual run still executes, and a claimed scheduled run is the lane's to settle.
        manual = await routine.run_now(row.id, now=T0)
        await routine.pause(row.id)
        assert (await routine_run.get(manual.id)).status == 'queued'
        assert (await routine_run.claim_next(T0)).id == manual.id
        assert await routine_run.finish(manual.id, 1, status='done', now=T0)
        await routine.resume(row.id, (await routine.get(row.id)).version, next_run_at=T0 + timedelta(days=4))
        second = await routine.plan_run(row.id, expected_next_run_at=T0 + timedelta(days=4), expected_version=(await routine.get(row.id)).version,
                                        planned_at=T0 + timedelta(days=4), next_run_at=T0 + timedelta(days=5))
        claimed = await routine_run.claim_next(T0 + timedelta(days=4))
        assert claimed.id == second.id
        assert await routine_run.defer(claimed.id, claimed.attempts)
        assert (await routine_run.get(second.id)).status == 'queued'
        claimed = await routine_run.claim_next(T0 + timedelta(days=4))
        assert claimed.id == second.id
        paused = await routine.pause(row.id)
        assert (await routine_run.get(second.id)).status == 'running'
        if resume_before_deferral:
            await routine.resume(row.id, paused.version, next_run_at=T0 + timedelta(days=5))
        assert not await routine_run.defer(claimed.id, claimed.attempts - 1)
        assert await routine_run.set_conversation(claimed.id, claimed.attempts, 'conversation')
        listed = (await routine_run.latest_by_routine([row.id]))[row.id]
        assert (listed.status, listed.error_code) == ('running', '')
        assert (await routine_run.list_for_routine(row.id, limit=1))[0].error_code == ''
        assert await routine_run.defer(claimed.id, claimed.attempts)
        settled = await routine_run.get(second.id)
        assert (settled.status, settled.error_code, settled.locked_at, settled.conversation_id) == ('skipped', 'routine_paused', None, None)
        assert settled.finished_at is not None
        assert not await routine_run.defer(claimed.id, claimed.attempts)
        if not resume_before_deferral:
            await routine.resume(row.id, paused.version, next_run_at=T0 + timedelta(days=5))
        assert await routine_run.claim_next(T0 + timedelta(days=4)) is None

    asyncio.run(run())


def test_a_run_is_not_settled_while_the_routine_has_a_planned_time_at_the_settlement_time(pg_db):
    async def run():
        from db.accessors import routine, routine_run

        row = await _routine()
        manual = await routine.run_now(row.id, now=T0 - timedelta(hours=1))
        claimed = await routine_run.claim_next(T0 - timedelta(hours=1))
        # The settlement time is read inside the transaction: T0 is the routine's planned time.
        with pytest.raises(routine_run.PlanDue):
            await routine_run.finish(claimed.id, claimed.attempts, status='done', settle_clock=lambda: T0 + timedelta(seconds=30))
        assert (await routine_run.get(manual.id)).status == 'running'
        # Planned first (recorded as skipped behind the open run), the run can be settled at that time.
        skipped = await routine.plan_run(row.id, expected_next_run_at=T0, expected_version=1, planned_at=T0, next_run_at=T0 + timedelta(days=1))
        assert skipped.status == 'skipped'
        assert await routine_run.finish(claimed.id, claimed.attempts, status='done', settle_clock=lambda: T0 + timedelta(seconds=31))
        settled = await routine_run.get(manual.id)
        assert (settled.status, settled.finished_at) == ('done', T0 + timedelta(seconds=31))
        # A claim that was lost settles nothing, and a paused routine has no planned time to wait for.
        assert not await routine_run.finish(claimed.id, claimed.attempts, status='done', settle_clock=lambda: T0)
        await routine.pause(row.id)
        later = await routine.run_now(row.id, now=T0)
        again = await routine_run.claim_next(T0)
        assert await routine_run.finish(again.id, again.attempts, status='done', settle_clock=lambda: T0 + timedelta(days=9))
        assert (await routine_run.get(later.id)).status == 'done'

    asyncio.run(run())


def test_a_run_is_claimed_once_and_only_its_current_claim_can_settle_it(pg_db):
    async def run():
        from db.accessors import routine, routine_run

        first, second = await _routine(), await _routine(name='Other')
        early = await routine.run_now(first.id, now=T0)
        late = await routine.run_now(second.id, now=T0 + timedelta(minutes=1))
        claims = await asyncio.gather(*[routine_run.claim_next(T0 + timedelta(minutes=2)) for _ in range(5)])
        taken = [claim for claim in claims if claim is not None]
        assert sorted(claim.id for claim in taken) == sorted([early.id, late.id])
        assert all((claim.status, claim.attempts) == ('running', 1) for claim in taken)
        assert await routine_run.claim_next(T0 + timedelta(minutes=2)) is None

        # Given back: queued again without the attempt's conversation, and the old claim is void.
        assert await routine_run.set_conversation(early.id, 1, 'conversation')
        assert await routine_run.defer(early.id, 1)
        stored = await routine_run.get(early.id)
        assert (stored.status, stored.conversation_id, stored.started_at, stored.attempts) == ('queued', None, None, 1)
        assert not await routine_run.finish(early.id, 1, status='done')
        again = await routine_run.claim_next(T0 + timedelta(minutes=3))
        assert (again.id, again.attempts) == (early.id, 2)
        assert not await routine_run.set_conversation(early.id, 1, 'stale') and not await routine_run.defer(early.id, 1)
        assert await routine_run.finish(early.id, 2, status='failed', error_code='model_unavailable', now=T0)
        assert not await routine_run.finish(early.id, 2, status='done')
        with pytest.raises(ValueError):
            await routine_run.finish(late.id, 1, status='queued')

        # A claim whose worker died is failed once its time is up, and then cannot finish.
        assert await routine_run.fail_stale(T0 + timedelta(minutes=10), stale_after=timedelta(minutes=15)) == []
        stale, = await routine_run.fail_stale(T0 + timedelta(minutes=20), stale_after=timedelta(minutes=15))
        assert (stale.id, stale.status, stale.error_code) == (late.id, 'failed', 'interrupted')
        assert not await routine_run.finish(late.id, 1, status='done')
        assert await routine_run.cleanup(T0) == 0
        assert await routine_run.cleanup(T0 + timedelta(days=1)) == 2

    asyncio.run(run())


def test_the_limit_of_active_routines_holds_under_parallel_requests(pg_db):
    async def run():
        from db.accessors import routine

        rows = [await _routine(name=f'Example {index}') for index in range(routine.MAX_ACTIVE - 1)]
        results = await asyncio.gather(*[_routine(name=f'Late {index}') for index in range(4)], return_exceptions=True)
        assert sum(isinstance(result, routine.ActiveLimit) for result in results) == 3
        with pytest.raises(routine.ActiveLimit):
            await _routine()
        # Pausing frees a place; it takes no version and makes an earlier read stale.
        paused = await routine.pause(rows[0].id)
        assert (paused.is_active, paused.next_run_at, paused.version) == (False, None, 2)
        with pytest.raises(routine.VersionConflict):
            await routine.update(rows[0].id, 1, next_run_at=T0, name='Stale')
        extra = await _routine(name='Extra')
        with pytest.raises(routine.ActiveLimit):
            await routine.resume(rows[0].id, 2, next_run_at=T0)
        with pytest.raises(routine.VersionConflict):
            await routine.delete_routine(extra.id, 9)
        await routine.delete_routine(extra.id, 1)
        resumed = await routine.resume(rows[0].id, 2, next_run_at=T0)
        assert (resumed.is_active, resumed.next_run_at, resumed.version) == (True, T0, 3)
        # A change that keeps the schedule keeps the planned time; a paused routine never gets one.
        kept = await routine.update(rows[0].id, 3, reschedule=False, name='Renamed')
        assert (kept.name, kept.next_run_at, kept.version) == ('Renamed', T0, 4)
        await routine.pause(rows[0].id)
        assert (await routine.update(rows[0].id, 5, next_run_at=T0, rrule='FREQ=WEEKLY')).next_run_at is None
        with pytest.raises(ValueError):
            await routine.update(rows[0].id, 6, next_run_at=T0, is_active=True)
        assert len(await routine.list_routines()) == routine.MAX_ACTIVE

    asyncio.run(run())


def test_deleting_a_routine_removes_its_runs(pg_db):
    async def run():
        from db.accessors import routine, routine_run

        row, other = await _routine(), await _routine(name='Other')
        await routine.run_now(row.id)
        kept = await routine.run_now(other.id)
        await routine.delete_routine(row.id, 1)
        assert await routine.get(row.id) is None and await routine_run.list_for_routine(row.id, limit=10) == []
        assert [run.id for run in await routine_run.list_for_routine(other.id, limit=10)] == [kept.id]

    asyncio.run(run())


def test_a_routine_turn_reads_at_most_its_stored_accounts_and_never_more_than_the_grant(pg_db):
    async def run():
        from db.accessors import chat_context, chat_settings

        a, b, c = await _connect('one'), await _connect('two'), await _connect('three')
        await chat_settings.update(1, [a.id, b.id, c.id])
        conversation, context, _ = await _resolve(routine=('routine', 'run-1', [b.id, a.id, 'removed-account']), title='Briefing')
        scope = json.loads(context.account_scope_json)
        assert scope == {'account_ids': sorted([a.id, b.id]), 'selection': None, 'limit': sorted([a.id, b.id, 'removed-account'])}
        assert (conversation.routine_id, conversation.title, context.routine_run_id) == ('routine', 'Briefing', 'run-1')
        assert await chat_context.is_live(context.id)

        # The grant shrinks: the turn that is running loses its context, and the next run uses less.
        await chat_settings.update(2, [a.id, c.id])
        assert not await chat_context.is_live(context.id)
        _, narrower, _ = await _resolve(routine=('routine', 'run-2', [a.id, b.id]))
        assert json.loads(narrower.account_scope_json)['account_ids'] == [a.id]
        assert await chat_context.is_live(narrower.id)
        # A wider grant never widens a run beyond its stored accounts.
        await chat_settings.update(3, [a.id, b.id, c.id])
        assert not await chat_context.is_live(narrower.id)
        _, again, _ = await _resolve(routine=('routine', 'run-3', [a.id]))
        assert json.loads(again.account_scope_json)['account_ids'] == [a.id]

        # None of the stored accounts is granted any more: a clear refusal, never the rest of the grant.
        await chat_settings.update(4, [c.id])
        with pytest.raises(chat_settings.AccountNotGranted):
            await _resolve(routine=('routine', 'run-4', [a.id, b.id]))
        # Without stored accounts the run follows the grant as it stands; an empty list reads no mail.
        _, whole, _ = await _resolve(routine=('routine', 'run-5', None))
        assert json.loads(whole.account_scope_json) == {'account_ids': [c.id], 'selection': None}
        _, none, _ = await _resolve(routine=('routine', 'run-6', []))
        assert json.loads(none.account_scope_json) == {'account_ids': [], 'selection': None, 'limit': []}
        assert await chat_context.is_live(none.id)
        # The task account must be inside the run's accounts.
        with pytest.raises(chat_settings.AccountNotGranted):
            await _resolve(routine=('routine', 'run-7', None), task_source='account', task_source_account_id=a.id)
        _, tasks, _ = await _resolve(routine=('routine', 'run-8', None), task_source='account', task_source_account_id=c.id)
        assert json.loads(tasks.task_scope_json) == {'source': 'account', 'account_id': c.id}

    asyncio.run(run())


def test_a_routine_turn_never_names_a_focus_an_existing_conversation_or_google_tasks(pg_db):
    async def run():
        account = await _connect('one')
        conversation, _, _ = await _resolve()
        for extra in ({'account_id': account.id}, {'conversation_id': conversation.id}, {'google_tasks_enabled': True},
                      {'context_message_id': 'message'}, {'context_occurrence_id': 'occurrence'}):
            with pytest.raises(ValueError, match='routine_turn_invalid'):
                await _resolve(routine=('routine', 'run', None), **extra)

    asyncio.run(run())


def test_a_routine_turn_leaves_out_calendars_that_are_no_longer_readable(pg_db):
    async def run():
        from db.accessors import calendar_source, chat_context
        from db.engine import get_session_maker
        from db.models.calendar_source import CalendarSource

        async with get_session_maker().begin() as session:
            for key in ('work', 'home'):
                session.add(CalendarSource(id=key, name=key.title(), provider='google', connection_ref='synthetic-' + key,
                                           external_id=key, capabilities_json='["read"]', timezone='UTC'))
        _, both, _ = await _resolve(routine=('routine', 'run-1', None), calendar_source_ids=['home', 'work', 'removed'])
        assert json.loads(both.calendar_scope_json) == ['home', 'work']
        await calendar_source.set_active('home', False)
        assert not await chat_context.is_live(both.id)
        _, fewer, _ = await _resolve(routine=('routine', 'run-2', None), calendar_source_ids=['home', 'work'])
        assert json.loads(fewer.calendar_scope_json) == ['work']
        _, every, _ = await _resolve(routine=('routine', 'run-3', None))
        assert json.loads(every.calendar_scope_json) == ['work']
        _, none, _ = await _resolve(routine=('routine', 'run-4', None), calendar_source_ids=[])
        assert json.loads(none.calendar_scope_json) == []
        # The owner's own turn still fails on a calendar that is not readable.
        with pytest.raises(ValueError, match='calendar_invalid'):
            await _resolve(calendar_source_ids=['home', 'work'])

    asyncio.run(run())


def test_a_calendar_outside_a_routines_selection_is_no_name_and_holds_no_appointment(pg_db):
    """The two lookups a routine turn limits to its calendars: the names that are recognized in its
    prompt, and the appointment an update or a deletion names."""
    async def run():
        from db.accessors import calendar_occurrence, calendar_source
        from db.engine import get_session_maker
        from db.models.calendar_occurrence import CalendarOccurrence
        from db.models.calendar_source import CalendarSource

        instant = datetime(2027, 3, 26, 9, tzinfo=UTC)
        ids = {}
        async with get_session_maker().begin() as session:
            for key, active in (('work', True), ('home', True), ('paused', False)):
                session.add(CalendarSource(id=key, name=key.title() + ' ', provider='google', connection_ref='synthetic-' + key,
                                           external_id=key, capabilities_json='["read"]', timezone='UTC', is_active=active))
                row = CalendarOccurrence(source_id=key, event_id='event-' + key, external_id=key, start_at=instant, end_at=instant, timezone='UTC')
                session.add(row)
                ids[key] = row.id

        assert await calendar_source.configured_names() == {'work', 'home', 'paused'}
        # A paused calendar the routine stores is still a name; one outside the selection is not.
        assert await calendar_source.configured_names(['work', 'paused', 'removed']) == {'work', 'paused'}
        assert await calendar_source.configured_names(['home']) == {'home'}
        assert await calendar_source.configured_names([]) == set()

        assert (await calendar_occurrence.get_visible(ids['home'])).id == ids['home']
        assert (await calendar_occurrence.get_visible(ids['home'], source_ids=['home', 'work'])).id == ids['home']
        # Outside the calendars, in none, unknown and in a paused calendar: all the same answer.
        for occurrence_id, source_ids in ((ids['home'], ['work']), (ids['home'], []), ('unknown', ['home', 'work']),
                                          (ids['paused'], ['paused'])):
            assert await calendar_occurrence.get_visible(occurrence_id, source_ids=source_ids) is None

    asyncio.run(run())


async def _task_card(*, routine_run_id, conversation_id='synthetic'):
    """A pending local task card; a conversation holds one open card, so each card names its own."""
    from db.accessors import chat_settings
    from db.engine import get_session_maker
    from db.models.chat_context import ChatContext
    from api.mail.proposals import Proposal, create_proposal
    from api.tasks.proposals import TaskCreateCommand

    settings = await chat_settings.get()
    async with get_session_maker()() as session:
        context = ChatContext(conversation_id=conversation_id, app_prompt_version='test-only', mail_scope_version=settings.version,
            account_scope_json=json.dumps({'selection': None, 'account_ids': []}), task_scope_json=json.dumps({'source': 'all'}),
            routine_run_id=routine_run_id)
        session.add(context)
        await session.commit()
    return await create_proposal(conversation_id, Proposal(kind='task', reason='Example', items=[],
        task=TaskCreateCommand(action='create', title='Example', start=datetime.now(UTC).date().isoformat(), timezone='UTC')),
        context_id=context.id)


def test_a_card_of_a_routine_turn_is_never_claimed_by_a_standing_approval_but_by_a_click(pg_db):
    async def run():
        from api.mail import proposals
        from db.accessors import chat_approval, chat_message

        await chat_approval.enable('task', 1)
        card = await _task_card(routine_run_id='run')
        assert await chat_message.claim_proposal(card.id, standing_kind='task') is None
        left = await proposals.confirm_by_standing_approval(card)
        assert left.proposal_status == 'pending' and proposals.proposal_view(left).standing_approval is False
        with pytest.raises(proposals.ProposalStateError):
            await proposals.confirm(card.id, selected_ids=[], standing=True)
        assert (await chat_message.get_message(card.id)).proposal_status == 'pending'
        # The same card in the owner's own turn is claimed; and the owner's click confirms the routine's card.
        own = await _task_card(routine_run_id=None, conversation_id='own')
        assert (await chat_message.claim_proposal(own.id, standing_kind='task')).proposal_status == 'running'
        clicked = await proposals.confirm(card.id, selected_ids=[])
        assert clicked.proposal_status == 'done' and proposals.proposal_view(clicked).standing_approval is False

    asyncio.run(run())


def test_the_prompt_of_a_routine_run_is_no_source_for_a_preference(pg_db):
    async def run():
        from db.accessors import chat_message, preference_candidate
        from db.engine import get_session_maker

        async def prompt(routine):
            conversation, context, _ = await _resolve(routine=routine)
            return conversation, await chat_message.add_message(conversation_id=conversation.id, role='user', content='Always sign as Example.', context_id=context.id)

        conversation, stored = await prompt(('routine', 'run', None))
        own_conversation, own = await prompt(None)
        async with get_session_maker()() as session:
            with pytest.raises(preference_candidate.CandidateGone):
                await preference_candidate.source(session, conversation.id, stored.id)
            assert (await preference_candidate.source(session, own_conversation.id, own.id)).id == own.id

    asyncio.run(run())


@pytest.mark.parametrize("swept", [False, True])
def test_the_routine_request_tracks_its_claim_through_failure(pg_db, swept):
    async def run():
        from db.accessors import chat_conversation, chat_message, routine, routine_run
        from db.models.chat_message import ChatMessage

        row = await _routine()
        await routine.run_now(row.id, now=T0)
        claim = await routine_run.claim_next(T0)
        marker = (row.id, claim.id, None)
        rejected = ChatMessage(conversation_id="", role="user", content=row.prompt)
        with pytest.raises(routine_run.ClaimLost):
            await _resolve(routine=marker, routine_request=(claim.attempts + 1, rejected))
        assert not await chat_conversation.list_conversations()

        request = ChatMessage(conversation_id="", role="user", content=row.prompt)
        conversation, _, _ = await _resolve(routine=marker, routine_request=(claim.attempts, request))
        assert await routine_run.running_requests([conversation.id]) == {conversation.id: request.id}
        followup = await chat_message.add_message(conversation_id=conversation.id, role="user", content="Follow-up")

        if swept:
            stale = await routine_run.fail_stale(T0 + timedelta(minutes=16), stale_after=timedelta(minutes=15))
            assert [item.id for item in stale] == [claim.id]
            code = "interrupted"
        else:
            code = "time_limit"
            assert await routine_run.finish(claim.id, claim.attempts, status="failed", error_code=code, now=T0)

        assert not await routine_run.finish(claim.id, claim.attempts, status="failed", error_code="internal")
        assert await routine_run.running_requests([conversation.id]) == {}
        messages = {message.id: message for message in await chat_message.list_messages(conversation.id)}
        assert json.loads(messages[request.id].extras_json) == {"turn_error": code}
        assert not messages[followup.id].extras_json

    asyncio.run(run())


def test_only_routine_conversations_are_removed_with_everything_they_hold(pg_db):
    async def run():
        from sqlalchemy import func, select
        from db.accessors import chat_conversation, chat_message, routine, routine_run
        from db.engine import get_session_maker
        from db.models.chat_context import ChatContext
        from db.models.chat_message import ChatMessage

        async def count(model, conversation_id):
            async with get_session_maker()() as session:
                return (await session.execute(select(func.count()).select_from(model).where(model.conversation_id == conversation_id))).scalar_one()

        row = await _routine()
        run_row = await routine.run_now(row.id, now=T0)
        claimed = await routine_run.claim_next(T0)
        conversation, context, _ = await _resolve(routine=(row.id, run_row.id, None))
        await routine_run.set_conversation(claimed.id, claimed.attempts, conversation.id)
        await chat_message.add_message(conversation_id=conversation.id, role='user', content='Example', context_id=context.id)
        own, own_context, _ = await _resolve()
        await chat_message.add_message(conversation_id=own.id, role='user', content='Example', context_id=own_context.id)

        # The owner's conversation is never a target, by ID or by age.
        assert not await chat_conversation.delete_routine_conversation(own.id)
        assert await chat_conversation.delete_routine_conversations(datetime.now(UTC) - timedelta(days=30)) == 0
        assert await chat_conversation.delete_routine_conversations(datetime.now(UTC) + timedelta(minutes=1)) == 1
        assert await chat_conversation.get_conversation(conversation.id) is None
        assert await count(ChatMessage, conversation.id) == 0 and await count(ChatContext, conversation.id) == 0
        assert (await routine_run.get(run_row.id)).conversation_id is None
        assert await chat_conversation.get_conversation(own.id) is not None and await count(ChatMessage, own.id) == 1

        again, _, _ = await _resolve(routine=(row.id, run_row.id, None))
        assert await chat_conversation.delete_routine_conversation(again.id)
        assert not await chat_conversation.delete_routine_conversation(again.id)

    asyncio.run(run())


def test_a_routine_conversation_the_owner_continued_is_kept_by_retention(pg_db):
    async def run():
        from db.accessors import chat_conversation, chat_message

        async def result(run_id):
            conversation, context, _ = await _resolve(routine=('routine', run_id, None))
            await chat_message.add_message(conversation_id=conversation.id, role='user', content='What is due today?', context_id=context.id)
            await chat_message.add_message(conversation_id=conversation.id, role='assistant', content='Nothing.', context_id=context.id)
            return conversation

        continued, untouched = await result('run-1'), await result('run-2')
        # The owner asks a follow-up in the first conversation: an ordinary turn of their own.
        _, own, _ = await _resolve(conversation_id=continued.id)
        assert own.routine_run_id is None
        await chat_message.add_message(conversation_id=continued.id, role='user', content='And tomorrow?', context_id=own.id)

        # Retention removes the result nobody continued and keeps the other with all it holds.
        assert await chat_conversation.delete_routine_conversations(datetime.now(UTC) + timedelta(minutes=1)) == 1
        assert await chat_conversation.get_conversation(untouched.id) is None
        kept = await chat_conversation.get_conversation(continued.id)
        assert kept is not None and kept.routine_id == 'routine'
        assert [message.content for message in await chat_message.list_messages(continued.id)] == ['What is due today?', 'Nothing.', 'And tomorrow?']
        # Nor does a run that gives up its attempt remove it by ID.
        assert not await chat_conversation.delete_routine_conversation(continued.id)
        assert await chat_conversation.delete_routine_conversations(datetime.now(UTC) + timedelta(minutes=1)) == 0
        assert len(await chat_message.list_messages(continued.id)) == 3

    asyncio.run(run())


def test_a_run_that_proposes_archiving_leaves_a_pending_card_despite_a_standing_approval(pg_db, monkeypatch):
    """The smallest fixture end to end: one routine, a provider that returns one ``propose_action`` call."""
    from pathlib import Path

    monkeypatch.syspath_prepend(Path(__file__).resolve().parents[4] / 'apps/api/tests')
    from support.fake_mistral import FakeMistral

    async def run():
        from api.mail import agent, proposals
        from api.routines import worker
        from db.accessors import chat_approval, chat_conversation, chat_message, chat_settings, mail_message, notification, routine, routine_run
        from db.engine import get_session_maker
        from db.models.mail_message import MailMessage

        account, other = await _connect('one'), await _connect('two')
        await chat_settings.update(1, [account.id, other.id])
        await chat_approval.enable('archive', 1)
        mail = MailMessage(account_id=account.id, provider_uid='1', subject='Example', folder='INBOX')
        async with get_session_maker().begin() as session:
            session.add(mail)
        call = NS(id='call1', index=0, type='function', function=NS(name='propose_action', arguments=json.dumps(
            {'kind': 'archive', 'message_ids': [mail.id], 'reason': 'Example'})))
        fake = FakeMistral(streams=[[NS(data=NS(choices=[NS(delta=NS(content=None, tool_calls=[call]))]))], ['Proposed.']])
        monkeypatch.setattr(agent, 'mistral_client', lambda: fake)
        monkeypatch.setattr(agent.models_catalog, 'list_chat_models', AsyncMock(return_value=[]))
        archive = AsyncMock(return_value=NS(id='undo-test'))
        monkeypatch.setattr(proposals.actions, 'apply_action', archive)

        row = await _routine(account_ids=[account.id], name='Tidy')
        queued = await routine.run_now(row.id, now=T0)
        assert await worker.run_next(asyncio.Event(), clock=lambda: T0) is True

        done = await routine_run.get(queued.id)
        assert (done.status, done.error_code) == ('done', '') and done.conversation_id is not None
        conversation = await chat_conversation.get_conversation(done.conversation_id)
        assert (conversation.routine_id, conversation.title) == (row.id, 'Tidy')
        assert json.loads(conversation.account_scope_json) == {'account_ids': [account.id], 'selection': None, 'limit': [account.id]}
        messages = await chat_message.list_messages(done.conversation_id)
        card, = [message for message in messages if message.role == 'proposal']
        assert card.proposal_status == 'pending' and proposals.proposal_view(card).standing_approval is False
        archive.assert_not_awaited()
        assert (await mail_message.get_message(mail.id)).folder == 'INBOX'
        rows, _, unread = await notification.listing(None, 10)
        entry, = rows
        assert (entry.kind, entry.target, unread) == ('routine_run_done', f'/chat/{done.conversation_id}', 1)
        assert entry.params_json == {'routine_id': row.id, 'run_id': queued.id, 'error_code': ''}

        # The owner's click still runs the card, and only then is the mail action applied.
        confirmed = await proposals.confirm(card.id, selected_ids=[mail.id])
        assert confirmed.proposal_status == 'done' and proposals.proposal_view(confirmed).standing_approval is False
        archive.assert_awaited_once_with(mail.id, 'archive')

        # With the account no longer granted, the next run fails with the code and calls no model.
        await chat_settings.update(2, [other.id])
        calls = len(fake.requests)
        refused = await routine.run_now(row.id, now=T0)
        assert await worker.run_next(asyncio.Event(), clock=lambda: T0) is True
        failed = await routine_run.get(refused.id)
        assert (failed.status, failed.error_code, failed.conversation_id) == ('failed', 'chat_account_not_granted', None)
        assert len(fake.requests) == calls

    asyncio.run(run())
