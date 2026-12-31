"""The two notifications that report stored data: important mail and due tasks.

The accessors are replaced by in-memory stand-ins that apply the same rules as the SQL (the fake
store for mail, this file for tasks; the SQL itself is checked against Postgres in
``packages/py/db/tests/test_notification_triggers_pg.py``). The clock is passed in wherever the
code takes one, so no test waits for or depends on the time of day.
"""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from api import notifications
from api.mail import insights, jobs, sync, sync_imap
from api.mail.seed_ids import seed_id
from api.mail.sync_types import SyncChanges
from api.notifications import triggers
from api.tasks import due
from conftest import build_app
from db.accessors import mail_job, mail_message, notification, notification_settings, task_occurrence, task_schedule_revision
from db.accessors.prompt_template import StaleVersion
from db.models.mail_account import MailAccount
from db.models.mail_insight import MailInsight
from db.models.mail_message import MailMessage
from db.models.mail_sync_state import MailSyncState
from db.models.notification_settings import NotificationSettings
from db.models.task_schedule_revision import TaskScheduleRevision
from env.mail import env as mail_env
from support.fake_imap import FakeIMAP

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
ACCOUNT = "acct-1"
BERLIN = "Europe/Berlin"


class _NoSession:
    """Stands in for the session the task count opens; the faked accessors ignore it.

    ``isolation`` keeps the isolation level the count asked for, by session, in the order opened.
    """

    isolation: list[str | None] = []

    async def __aenter__(self):
        self.isolation.append(None)
        return self

    async def __aexit__(self, *_):
        return False

    async def connection(self, execution_options=None):
        self.isolation[-1] = (execution_options or {}).get("isolation_level")


class World:
    """Stored switches, indexed mail with its insights, and tasks, as the accessors would answer."""

    def __init__(self, monkeypatch, store):
        self.store = store
        self.tasks: list[SimpleNamespace] = []
        self.revisions: list[TaskScheduleRevision] = []
        # Each read of the task count, with the isolation level its session had by then.
        self.reads: list[tuple[str, str | None]] = []
        _NoSession.isolation = []
        self.account(ACCOUNT, NOW - timedelta(days=30))

        async def update(expected_version, *, important_mail=None, due_tasks=None, timezone=None, now=None):
            if self.settings.version != expected_version:
                raise StaleVersion
            stamp = now or NOW
            row = self.settings.model_copy()
            for field, wanted in (("important_mail_since", important_mail), ("due_tasks_since", due_tasks)):
                if wanted is not None and (getattr(row, field) is not None) != wanted:
                    setattr(row, field, stamp if wanted else None)
            if timezone is not None:
                row.timezone = timezone
            if row != self.settings:
                row.version += 1
            self.store.notification_settings = row
            return row

        async def count_open_due(session, *, scope, before, before_date):
            """The accessor's rule: a timed task by its instant, a date-only task by its date."""
            assert scope == "app"
            self.reads.append(("count_open_due", session.isolation[-1]))
            return sum(1 for task in self.tasks if task.status == "open"
                       and (task.due_at < before if task.due_at is not None else task.due_local < before_date))

        async def open_ended(session, *, scope, starts_before):
            assert scope == "app"
            self.reads.append(("open_ended", session.isolation[-1]))
            return [revision for revision in self.revisions if revision.start_local < starts_before]

        async def existing_keys(session, revision_id, keys):
            self.reads.append(("existing_keys", session.isolation[-1]))
            return {task.key for task in self.tasks if task.revision_id == revision_id and task.key in keys}

        monkeypatch.setattr(notification_settings, "update", update)
        monkeypatch.setattr(task_occurrence, "count_open_due", count_open_due)
        monkeypatch.setattr(task_occurrence, "existing_keys", existing_keys)
        monkeypatch.setattr(task_schedule_revision, "open_ended", open_ended)
        monkeypatch.setattr(due, "get_session_maker", lambda: _NoSession)

    @property
    def settings(self) -> NotificationSettings:
        return self.store.notification_settings

    def account(self, account_id, created_at, *, active=True):
        self.store.accounts[account_id] = MailAccount(
            id=account_id, provider="imap", auth_type="imap_password", email_address=f"{account_id}@example.org",
            display_name="Work", is_active=active, created_at=created_at)

    def turn_on(self, *, mail=True, tasks=False, at=NOW - timedelta(days=1), zone=BERLIN):
        self.store.notification_settings = NotificationSettings(
            important_mail_since=at if mail else None, due_tasks_since=at if tasks else None, timezone=zone, version=2)

    def summarize(self, mail_id, *, needs_reply=True, deadline=None):
        self.store.insights[mail_id] = MailInsight(message_id=mail_id, needs_reply=needs_reply, deadline=deadline, model="test-only")

    def index(self, mail_id, *, account_id=ACCOUNT, dated=NOW - timedelta(hours=1), is_read=False, flagged=False, unverified=False):
        """A stored message, as a sync indexes it."""
        row = MailMessage(id=mail_id, account_id=account_id, provider_uid=mail_id, internal_date=dated, is_read=is_read,
                          is_flagged=flagged, unverified_connector=unverified)
        self.store.messages[mail_id] = row
        return row

    async def deliver(self, mail_id, **fields):
        """A sync run that delivers one new mail."""
        return (await self.sync({mail_id: fields}))[0]

    async def sync(self, mails, **shared):
        """One sync run: it indexes its new mails and hands them to the candidate rule in its transaction.

        ``mails`` lists mail IDs, or maps each to its own fields; ``shared`` applies to all of them.
        """
        rows, deliveries = [], {}
        for mail_id, own in (mails.items() if isinstance(mails, dict) else ((mail_id, {}) for mail_id in mails)):
            fields = {**shared, **own}
            delivered = fields.pop("delivered", NOW - timedelta(hours=1))
            important, insight = fields.pop("important", True), fields.pop("insight", True)
            rows.append(self.index(mail_id, **{"dated": delivered, **fields}))
            if insight:
                self.summarize(mail_id, needs_reply=important)
            deliveries[mail_id] = delivered
        await mail_message.mark_important_candidates(None, deliveries)
        return rows

    def task(self, due_local, *, zone=None, status="open", revision_id="r", key=None):
        due_at = datetime.fromisoformat(due_local).replace(tzinfo=ZoneInfo(zone)).astimezone(UTC) if zone else None
        self.tasks.append(SimpleNamespace(due_local=due_local, due_at=due_at, status=status, revision_id=revision_id, key=key or due_local))

    def schedule(self, start_local, *, zone=BERLIN, rrule=None, covered_until=None, revision_id="r"):
        """A current schedule whose stored progress ends at ``covered_until``, as a reconcile leaves it."""
        target = covered_until.isoformat() if covered_until else None
        cursor = json.dumps({"revision": revision_id, "target": target, "position": "done:rfc5545:"}, sort_keys=True, separators=(",", ":")) if target else None
        self.revisions.append(TaskScheduleRevision(id=revision_id, series_id=f"s-{revision_id}", version=1, start_local=start_local,
                                                   timezone=zone, rrule=rrule, reconcile_target=target, reconcile_cursor=cursor))

    @property
    def stored(self):
        return self.store.notifications

    @property
    def counts(self):
        return sorted(entry.params_json["count"] for entry in self.stored.values())

    def pending(self):
        return {mail_id for mail_id, mail in self.store.messages.items() if mail.important_candidate_at is not None}

    def notified(self):
        return {mail_id for mail_id, mail in self.store.messages.items() if mail.important_notified_at is not None}


@pytest.fixture
def world(monkeypatch, fake_store):
    return World(monkeypatch, fake_store)


# ---- important mail ----------------------------------------------------------------------------


@pytest.mark.anyio
async def test_three_new_important_mails_in_one_sync_give_one_notification_with_count_three(world):
    world.turn_on()
    await world.sync({"m0": {}, "m1": {}, "m2": {}, "quiet": {"important": False}})

    report = await triggers.notify_important_mail(ACCOUNT, now=NOW)

    assert (report.reported, report.stored, report.waiting) == (3, 1, 0)
    [entry] = world.stored.values()
    assert (entry.kind, entry.params_json, entry.target) == (
        "important_mail", {"account_id": ACCOUNT, "count": 3}, f"/mail?account=%5B%22{ACCOUNT}%22%5D&unread=true&important=true")
    assert notifications.count_of(entry) == 3
    # Only IDs and counts are stored, never mail text.
    assert sorted(entry.params_json) == ["account_id", "count"]
    assert world.notified() == {"m0", "m1", "m2"}
    # Every candidate is decided, the unimportant one too.
    assert world.pending() == set()


@pytest.mark.anyio
async def test_a_repeated_sync_or_a_retried_job_stores_no_second_notification(world):
    world.turn_on()
    await world.sync(["a", "b"])
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW)).stored == 1
    again = await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(minutes=5))
    assert (again.reported, again.stored) == (0, 0)
    assert world.counts == [2]


@pytest.mark.anyio
async def test_later_mail_is_reported_alone_and_not_with_what_was_already_counted(world):
    world.turn_on()
    await world.deliver("a")
    await triggers.notify_important_mail(ACCOUNT, now=NOW)
    await world.sync(["b", "c"])
    await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1))
    assert world.counts == [1, 2]


@pytest.mark.anyio
async def test_two_syncs_before_one_notification_step_are_two_notifications(world):
    """Third rework, finding 1: an entry counts the mail of one sync run, never of two."""
    world.turn_on()
    await world.sync(["a", "b", "c"])
    await world.sync(["d", "e"])

    report = await triggers.notify_important_mail(ACCOUNT, now=NOW)

    assert (report.reported, report.stored) == (5, 2)
    assert world.counts == [2, 3]


@pytest.mark.anyio
async def test_a_sync_is_reported_in_one_entry_once_none_of_its_mail_waits_for_a_summary(world):
    """Third rework, finding 1: what is already known to be important waits for the rest of its sync."""
    world.turn_on()
    await world.sync({"a": {}, "flagged": {"flagged": True, "insight": False}, "late": {"insight": False}, "quiet": {"important": False}})
    await world.sync(["other"])

    first = await triggers.notify_important_mail(ACCOUNT, now=NOW)

    # The second sync is complete and reported; the first still has a mail without a summary.
    assert (first.reported, first.stored, first.waiting) == (1, 1, 1)
    assert world.notified() == {"other"} and world.pending() == {"a", "flagged", "late"}

    # Read before the summary came: it is not counted, as the entry's target would not list it.
    world.store.messages["a"].is_read = True
    world.summarize("late")
    second = await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(minutes=1))

    assert (second.reported, second.stored, second.waiting) == (2, 1, 0)
    assert world.counts == [1, 2] and world.notified() == {"other", "flagged", "late"} and world.pending() == set()


@pytest.mark.anyio
async def test_only_new_deliveries_are_looked_at_not_the_unread_mail_of_the_account(world):
    """Finding 1: the step no longer scans the account for unread important mail."""
    world.turn_on()
    # Indexed and important, but no sync reported it as a new delivery (a refreshed or restored row).
    world.index("stored")
    world.summarize("stored")
    # Read on another device before the step ran, then marked unread again.
    await world.deliver("seen")
    world.store.messages["seen"].is_read = True
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW)).reported == 0
    world.store.messages["seen"].is_read = False

    report = await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1))

    assert (report.reported, report.stored) == (0, False)
    assert world.stored == {}


def _fill_batches(world, monkeypatch, limit):
    """An insight job whose model summarizes at most ``limit`` mails per run."""
    async def fill(*, limit, days, locale, account_id, verified_ids):
        todo = [row for row in sorted(world.store.messages.values(), key=lambda row: row.id)
                if row.account_id == account_id and not row.is_read and row.id not in world.store.insights][:limit]
        for row in todo:
            world.summarize(row.id)
        return insights.Filled(stored=len(todo), read=len(todo))

    monkeypatch.setattr(jobs.mail_env, "mail_insight_batch_limit", limit)
    monkeypatch.setattr(jobs.insights, "fill_missing", fill)
    monkeypatch.setattr(jobs, "resolve_locale", AsyncMock(return_value="en"))


async def _run_jobs(world, start, *, runs=10):
    """Run the queue until nothing is left, a minute apart, so a deferred job is due again."""
    at = start
    for _ in range(runs):
        if not any(job.status in ("queued", "running") for job in world.store.jobs.values()):
            break
        await jobs.run_once(at)
        at += timedelta(minutes=1)
    return at


@pytest.mark.anyio
async def test_a_sync_beyond_one_insight_batch_is_one_notification_after_the_follow_up_runs(world, monkeypatch):
    """Third rework, finding 1: a sync can index more mail than one job run summarizes; its
    notification is neither split across the runs nor short of the mail beyond the first one."""
    now = datetime.now(UTC)
    world.turn_on(at=now - timedelta(days=1))
    await world.sync({f"m{index}": {"delivered": now - timedelta(minutes=index + 1)} for index in range(5)}, insight=False)
    _fill_batches(world, monkeypatch, limit=2)

    assert await jobs.enqueue_insights(ACCOUNT) is True
    [job] = world.store.jobs.values()
    assert await jobs.run_once(job.run_after) is True
    # Two of five are summarized: nothing is reported yet, and the job comes back for the rest.
    assert world.stored == {} and job.status == "queued" and len(world.pending()) == 5
    await _run_jobs(world, job.run_after)

    assert job.status == "done"
    assert world.counts == [5]
    assert world.notified() == {f"m{index}" for index in range(5)} and world.pending() == set()


@pytest.mark.anyio
async def test_two_syncs_summarized_by_one_deferred_job_stay_two_notifications(world, monkeypatch):
    """Third rework, finding 1: the insight job's batches cut across the syncs; the entries do not."""
    now = datetime.now(UTC)
    world.turn_on(at=now - timedelta(days=1))
    await world.sync(["a1", "a2", "a3"], delivered=now - timedelta(minutes=5), insight=False)
    await world.sync(["b1", "b2"], delivered=now - timedelta(minutes=1), insight=False)
    _fill_batches(world, monkeypatch, limit=4)

    await jobs.enqueue_insights(ACCOUNT)
    [job] = world.store.jobs.values()
    assert await jobs.run_once(job.run_after) is True
    # The first run summarized a1 to b1: the first sync is complete, the second is not.
    assert world.counts == [3] and world.pending() == {"b1", "b2"}
    await _run_jobs(world, job.run_after)

    assert world.counts == [2, 3] and world.pending() == set()


def _failing_model(monkeypatch, world, *, failing):
    """An insight job whose model summarizes every mail except those in ``failing`` (a mutable set)."""
    calls = []

    async def fill(*, limit, days, locale, account_id, verified_ids):
        todo = [row for row in world.store.messages.values()
                if row.account_id == account_id and not row.is_read and row.id not in world.store.insights][:limit]
        calls.append([row.id for row in todo])
        done = [row for row in todo if row.id not in failing]
        for row in done:
            world.summarize(row.id)
        return insights.Filled(stored=len(done), read=len(todo))

    monkeypatch.setattr(jobs.insights, "fill_missing", fill)
    monkeypatch.setattr(jobs, "resolve_locale", AsyncMock(return_value="en"))
    return calls


@pytest.mark.anyio
async def test_a_passing_model_failure_is_retried_and_the_mail_is_reported(world, monkeypatch):
    """Third rework, finding 5: the job no longer finishes over mail the model failed to summarize."""
    now = datetime.now(UTC)
    world.turn_on(at=now - timedelta(days=1))
    await world.deliver("a", delivered=now - timedelta(minutes=1), insight=False)
    failing = {"a"}
    calls = _failing_model(monkeypatch, world, failing=failing)

    await jobs.enqueue_insights(ACCOUNT)
    [job] = world.store.jobs.values()
    assert await jobs.run_once(job.run_after) is True

    # Not done and not failed: the job waits and asks the model again, without spending an attempt.
    assert (job.status, job.attempts, job.last_error) == ("queued", 0, "")
    assert job.run_after >= now + jobs.INSIGHT_RETRY
    assert world.stored == {} and world.pending() == {"a"}

    failing.clear()
    assert await jobs.run_once(job.run_after) is True
    assert job.status == "done" and calls == [["a"], ["a"]]
    assert world.counts == [1] and world.notified() == {"a"}


@pytest.mark.anyio
async def test_mail_no_model_run_can_summarize_is_ruled_out_and_holds_nothing_up_for_good(world, monkeypatch):
    """Third rework, finding 5: the retries end, and the rest of the sync is reported then."""
    now = datetime.now(UTC)
    world.turn_on(at=now - timedelta(days=1))
    await world.sync({"good": {}, "bad": {"insight": False}}, delivered=now - timedelta(minutes=1))
    calls = _failing_model(monkeypatch, world, failing={"bad"})

    await jobs.enqueue_insights(ACCOUNT)
    [job] = world.store.jobs.values()
    for _ in range(3):
        assert await jobs.run_once(job.run_after) is True
        assert job.status == "queued" and world.stored == {} and world.pending() == {"good", "bad"}
    # The wait is counted from the first step that found the mail without a summary.
    first_wait = world.store.messages["bad"].important_waiting_since
    assert first_wait is not None and first_wait <= datetime.now(UTC)

    # Longer than the patience ago: the mail is ruled out for good, its sync is reported without it.
    world.store.messages["bad"].important_waiting_since = first_wait - triggers.INSIGHT_PATIENCE
    assert await jobs.run_once(job.run_after) is True

    assert job.status == "done" and len(calls) == 4
    assert world.counts == [1] and world.notified() == {"good"} and world.pending() == set()


@pytest.mark.anyio
async def test_without_background_insights_nothing_waits_for_a_summary(world, monkeypatch):
    """A batch limit of zero turns the insight job off: only stored data decides, at once."""
    monkeypatch.setattr(mail_env, "mail_insight_batch_limit", 0)
    world.turn_on()
    await world.sync({"flagged": {"flagged": True}, "bare": {}}, insight=False)

    first = await triggers.notify_important_mail(ACCOUNT, now=NOW)
    assert (first.reported, first.waiting) == (0, 1)
    second = await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(seconds=30))

    assert (second.reported, second.waiting) == (1, 0)
    assert world.notified() == {"flagged"} and world.pending() == set()


@pytest.mark.anyio
async def test_a_failed_store_fails_the_insight_job_and_its_retry_reports_the_mail(world, monkeypatch):
    """Finding 2: the failure is no longer swallowed, so the job runs again."""
    now = datetime.now(UTC)
    world.turn_on(at=now - timedelta(days=1))
    await world.deliver("a", delivered=now - timedelta(minutes=1))
    _fill_batches(world, monkeypatch, limit=50)
    world.store.notification_failure = RuntimeError("down")

    await jobs.enqueue_insights(ACCOUNT)
    [job] = world.store.jobs.values()
    first_run = job.run_after
    assert await jobs.run_once(first_run) is True

    assert (job.status, job.last_error) == ("queued", "notification_failed") and job.run_after > first_run
    assert world.stored == {} and world.pending() == {"a"}

    world.store.notification_failure = None
    assert await jobs.run_once(job.run_after) is True
    assert job.status == "done" and world.counts == [1] and world.notified() == {"a"}


@pytest.mark.anyio
async def test_the_workers_check_reports_what_a_job_that_failed_for_good_left_behind(world, monkeypatch, caplog):
    """Finding 2: after the job's last attempt the worker's minute check keeps trying."""
    now = datetime.now(UTC)
    world.turn_on(at=now - timedelta(days=1))
    await world.deliver("a", delivered=now - timedelta(minutes=1))
    _fill_batches(world, monkeypatch, limit=50)
    world.store.notification_failure = RuntimeError("down")
    await jobs.enqueue_insights(ACCOUNT)
    [job] = world.store.jobs.values()

    # While the job is open the check leaves the account to it: one entry per run.
    assert await triggers.reconcile_important_mail(now=now) == 0
    at = await _run_jobs(world, now)
    assert (job.status, job.attempts, job.last_error) == ("failed", 3, "notification_failed")
    # The check itself never raises, and logs the cause class only.
    assert await triggers.reconcile_important_mail(now=at) == 0
    assert world.pending() == {"a"} and "down" not in caplog.text

    world.store.notification_failure = None
    assert await triggers.reconcile_important_mail(now=at) == 1
    assert world.counts == [1] and world.notified() == {"a"}
    assert await triggers.reconcile_important_mail(now=at + timedelta(minutes=1)) == 0
    assert world.counts == [1]


@pytest.mark.anyio
async def test_the_workers_check_queues_the_insight_job_again_for_mail_that_still_waits(world, monkeypatch):
    """Third rework, findings 5 and 6: the marker on the mail is the record, not a job that may be gone."""
    now = datetime.now(UTC)
    world.turn_on(at=now - timedelta(days=1))
    await world.deliver("a", delivered=now - timedelta(minutes=1), insight=False)
    assert world.store.jobs == {}

    # No job is open for the account (it was lost, or failed for good): the check brings it back.
    assert await triggers.reconcile_important_mail(now=now) == 0
    [job] = world.store.jobs.values()
    assert (job.kind, job.status, json.loads(job.payload_json)) == ("insights", "queued", {"account_id": ACCOUNT})
    # An open job is left alone: no second one, and the check does not decide in its place.
    assert await triggers.reconcile_important_mail(now=now + timedelta(minutes=1)) == 0
    assert len(world.store.jobs) == 1

    _failing_model(monkeypatch, world, failing=set())
    assert await jobs.run_once(now + timedelta(minutes=2)) is True
    assert job.status == "done" and world.counts == [1] and world.notified() == {"a"}
    # Nothing waits any more, so nothing is queued.
    assert await triggers.reconcile_important_mail(now=now + timedelta(minutes=3)) == 0
    assert [job.kind for job in world.store.jobs.values() if job.kind == "insights"] == ["insights"]


@pytest.mark.anyio
async def test_the_check_reads_no_mail_while_the_kind_is_off(world, monkeypatch):
    world.turn_on()
    await world.deliver("a")
    world.turn_on(mail=False)
    looked = AsyncMock(return_value=[ACCOUNT])
    monkeypatch.setattr(mail_message, "important_candidate_accounts", looked)

    assert await triggers.reconcile_important_mail(now=NOW) == 0

    assert looked.await_count == 0 and world.stored == {} and world.pending() == {"a"}


@pytest.mark.anyio
async def test_the_worker_loop_runs_that_check(world, monkeypatch):
    world.turn_on()
    await world.deliver("a")
    stop = asyncio.Event()
    now = NOW

    async def wait(stop, timeout):
        stop.set()

    monkeypatch.setattr(jobs, "run_once", AsyncMock(return_value=False))
    monkeypatch.setattr(jobs.mail_env, "mail_sync_interval_minutes", 0)
    await jobs.worker_loop(stop, clock=lambda: now, wait=wait)
    assert world.counts == [1]


@pytest.mark.anyio
async def test_unread_mail_the_provider_flags_is_reported_like_the_important_filter_shows_it(world):
    """Finding 3: a flag is enough; the insight needs neither a deadline nor a reply request."""
    world.turn_on()
    await world.deliver("flagged", flagged=True, important=False)
    await world.deliver("flagged-unsummarized", flagged=True, insight=False)
    await world.deliver("deadline", important=False)
    world.summarize("deadline", needs_reply=False, deadline=date(2026, 12, 24))
    await world.deliver("plain", important=False)

    report = await triggers.notify_important_mail(ACCOUNT, now=NOW)

    assert report.reported == 3 and world.notified() == {"flagged", "flagged-unsummarized", "deadline"}


class _DatedIMAP(FakeIMAP):
    """Answers a message fetch with the server's INTERNALDATE; the mail itself quotes another one."""

    RAW = b'Date: Mon, 30 Nov 2026 08:00:00 +0000\r\nSubject: test\r\n\r\nINTERNALDATE "01-Jan-2030 00:00:00 +0000"'

    def uid(self, command, *args):
        if command.lower() == "fetch" and "BODY.PEEK" in str(args[1]):
            self.commands.append((command.lower(), *args))
            items = f'{args[0]} (UID {args[0]} FLAGS () INTERNALDATE " 2-Dec-2026 09:15:00 +0100" RFC822.SIZE {len(self.RAW)} BODY[] {{{len(self.RAW)}}}'
            return "OK", [(items.encode(), self.RAW), b")"]
        return super().uid(command, *args)


@pytest.mark.anyio
async def test_the_imap_fetch_reads_the_servers_delivery_time_next_to_the_senders_date(monkeypatch, fake_store):
    """Finding 4: INTERNALDATE is asked for and kept apart from the Date header."""
    server = _DatedIMAP([5])
    monkeypatch.setattr(sync_imap.service, "load_credentials", AsyncMock(return_value={"imap_host": "mail.example.org"}))
    monkeypatch.setattr(sync_imap.service, "imap_password", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(sync_imap.transport, "check_mail_host", AsyncMock())
    monkeypatch.setattr(sync_imap.transport, "open_imap", lambda *_: server)
    account = SimpleNamespace(id=ACCOUNT, provider="imap", auth_type="imap_password", email_address="me@example.org")

    changes = await sync_imap.fetch_changes(account, cursor="", folders=["INBOX"], limit=3, max_body_chars=200)

    assert any("INTERNALDATE" in str(command[2]) for command in server.commands if command[0] == "fetch")
    assert changes.imap_delivered_at == {"5": datetime(2026, 12, 2, 8, 15, tzinfo=UTC)}
    assert changes.upserts[0]["internal_date"] == datetime(2026, 11, 30, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize(("items", "expected"), [
    (b'1 (UID 1 INTERNALDATE "17-Jul-2026 02:44:25 -0700" FLAGS ()', datetime(2026, 7, 17, 9, 44, 25, tzinfo=UTC)),
    (b'1 (internaldate "01-jan-2027 00:00:00 +0000"', datetime(2027, 1, 1, tzinfo=UTC)),
    (b'1 (UID 1 FLAGS ()', None),
    (b'1 (INTERNALDATE "31-Feb-2026 00:00:00 +0000"', None),
    (b'1 (INTERNALDATE "soon"', None),
])
def test_internaldate_is_parsed_from_the_answers_items_only(items, expected):
    literal = b'INTERNALDATE "01-Jan-2030 00:00:00 +0000"'
    assert sync_imap._internal_date([(items, literal), b")"]) == expected
    # Some servers send the item after the message.
    assert sync_imap._internal_date([(b"1 (BODY[] {3}", literal), items + b")"]) == expected


async def _imap_poll(world, monkeypatch, rows, *, account_id=ACCOUNT, cursor=None, message_ids=None, google=False, summarize=True, status="ok"):
    """One poll through the real sync; ``rows`` maps a UID to (Date header, INTERNALDATE).

    ``message_ids`` gives a UID its Message-ID. With ``google`` the account is a Gmail account: its
    UID follows the message between folders, and the row's date is the delivery time.
    """
    store = world.store
    if cursor is not None:
        store.states[account_id] = MailSyncState(account_id=account_id, cursor=cursor)

    async def upsert(*, account_id, provider_uid, folder, session=None, created=None, **fields):
        """The accessor's rule: one row per (account, folder, UID); only an inserted row is ``created``."""
        row = store.messages.get(f"m-{provider_uid}")
        if row is None or row.folder != folder:
            row = MailMessage(id=f"m-{provider_uid}", account_id=account_id, provider_uid=provider_uid, folder=folder,
                              rfc_message_id=fields.get("rfc_message_id", ""))
            store.messages[row.id] = row
            if created is not None:
                created.add(row.id)
        row.is_read, row.internal_date = bool(fields.get("is_read")), fields.get("internal_date")
        return row

    async def reconcile_label_folders(session, account_id, inbox, archived, *, verified, restored, trashed, spam=None):
        """As the accessor: a stored row whose UID is in the inbox again moves back there."""
        for row in store.messages.values():
            if row.account_id == account_id and row.provider_uid in inbox and row.folder == "ARCHIVE":
                row.folder = "INBOX"
        return set(), {}

    changes = SyncChanges(
        upserts=[{"folder": "INBOX", "provider_uid": uid, "internal_date": dated, "is_read": False, "is_flagged": False,
                  "rfc_message_id": (message_ids or {}).get(uid, "")} for uid, (dated, _) in rows.items()],
        cursor="7:9", imap_delivered_at={uid: delivered for uid, (_, delivered) in rows.items() if delivered is not None})
    if google:
        store.accounts[account_id].provider, store.accounts[account_id].auth_type = "google", "oauth2"
        monkeypatch.setattr(sync.sync_gmail, "fetch_changes", AsyncMock(return_value=changes))
        monkeypatch.setattr(mail_message, "trash_conflicts", AsyncMock(return_value={}))
        monkeypatch.setattr(mail_message, "reconcile_label_folders", reconcile_label_folders)
    monkeypatch.setattr(sync_imap, "fetch_changes", AsyncMock(return_value=changes))
    monkeypatch.setattr(mail_message, "upsert_message", upsert)
    monkeypatch.setattr(mail_message, "trash_origins", AsyncMock(return_value={}))
    monkeypatch.setattr(sync, "refresh_bodies", AsyncMock(return_value=[]))
    monkeypatch.setattr(sync, "refresh_html_bodies", AsyncMock())
    result = await sync.sync_account(account_id)
    assert result.status == status
    if summarize:
        for uid in rows:
            world.summarize(f"m-{uid}")
    return result


@pytest.mark.anyio
async def test_the_cut_off_is_the_providers_delivery_time_not_the_senders_date(world, monkeypatch):
    """Finding 4: a late delivery is reported; old mail is not, whatever its Date header claims."""
    since = NOW - timedelta(days=1)
    world.turn_on(at=since)

    await _imap_poll(world, monkeypatch, cursor="7:1", rows={
        # Sent before the kind was turned on, delivered after it.
        "late": (since - timedelta(days=2), since + timedelta(hours=2)),
        # Delivered long before, with a Date header from the future.
        "postdated": (NOW + timedelta(days=5), since - timedelta(days=3)),
        # The server gave no delivery time: the sender's date is never trusted instead.
        "undated": (since + timedelta(hours=1), None),
    })

    assert world.pending() == {"m-late"}
    assert world.store.messages["m-late"].important_candidate_at == since + timedelta(hours=2)
    report = await triggers.notify_important_mail(ACCOUNT, now=NOW)
    assert report.reported == 1 and world.notified() == {"m-late"}


@pytest.mark.anyio
async def test_connecting_a_new_account_creates_no_notification_for_old_mail(world, monkeypatch):
    """The first sync indexes mail that is new to the app but not newly delivered."""
    world.turn_on(at=NOW - timedelta(days=20))
    world.account("fresh", NOW - timedelta(minutes=1))

    # Delivered after the kind was turned on, even with a Date header from the future: still old mail.
    first = await _imap_poll(world, monkeypatch, account_id="fresh", rows={
        str(uid): (NOW + timedelta(days=uid), NOW - timedelta(days=3, hours=uid)) for uid in range(1, 6)})

    assert len(first.new_message_ids) == 5 and world.pending() == set()
    assert (await triggers.notify_important_mail("fresh", now=NOW)).reported == 0
    assert world.stored == {}

    # Mail that arrives once the account is connected is new.
    await _imap_poll(world, monkeypatch, account_id="fresh", rows={"9": (NOW + timedelta(minutes=2), NOW + timedelta(minutes=2))})
    report = await triggers.notify_important_mail("fresh", now=NOW + timedelta(minutes=3))
    assert report.reported == 1 and world.counts == [1]


@pytest.mark.anyio
async def test_a_repeated_poll_of_known_mail_marks_nothing_again(world, monkeypatch):
    world.turn_on()
    rows = {"5": (NOW - timedelta(hours=1), NOW - timedelta(hours=1))}
    await _imap_poll(world, monkeypatch, cursor="7:1", rows=rows)
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW)).reported == 1

    # The provider returns the same mail once more (a recheck): it is known, so it is no new delivery.
    again = await _imap_poll(world, monkeypatch, rows=rows)

    assert again.new_message_ids == [] and world.pending() == set()
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW)).reported == 0
    assert world.counts == [1]


def _insight_jobs(world):
    return [job for job in world.store.jobs.values() if job.kind == "insights"]


@pytest.mark.anyio
async def test_the_sync_stores_the_insight_job_with_the_mail_and_its_markers(world, monkeypatch):
    """Third rework, finding 6: nothing is queued after the commit any more, so no failure between
    the two can leave marked mail without the job that summarizes and reports it."""
    world.turn_on()
    # The step the sync job used to take after the sync returned. It may fail now without loss.
    monkeypatch.setattr(mail_job, "enqueue", AsyncMock(side_effect=RuntimeError("down")))
    delivered = NOW - timedelta(hours=1)

    await _imap_poll(world, monkeypatch, cursor="7:1", rows={"5": (delivered, delivered), "6": (delivered, delivered)}, summarize=False)

    assert world.pending() == {"m-5", "m-6"}
    [job] = _insight_jobs(world)
    assert (job.status, job.dedupe_key, json.loads(job.payload_json)) == ("queued", f"insights:{ACCOUNT}", {"account_id": ACCOUNT})
    # The sync job itself has nothing left to queue.
    await jobs._sync({"account_id": ACCOUNT})
    assert len(_insight_jobs(world)) == 1

    # That job summarizes both mails and reports the sync in one entry.
    _failing_model(monkeypatch, world, failing=set())
    assert await jobs.run_once(datetime.now(UTC) + timedelta(minutes=1)) is True
    assert job.status == "done" and world.counts == [2]


@pytest.mark.anyio
async def test_a_sync_that_cannot_store_the_insight_job_fails_as_a_whole_and_is_retried(world, monkeypatch):
    """Third rework, finding 6: the cursor does not move past mail whose job was not stored."""
    world.turn_on()
    world.store.queue_insights_failure = RuntimeError("down")
    delivered = NOW - timedelta(hours=1)
    world.store.states[ACCOUNT] = MailSyncState(account_id=ACCOUNT, cursor="7:1")
    await _imap_poll(world, monkeypatch, rows={"5": (delivered, delivered)}, status="error")

    assert world.store.states[ACCOUNT].cursor == "7:1" and world.store.states[ACCOUNT].last_error == "provider_error"
    assert _insight_jobs(world) == []
    # The stand-in store has no transactions: what the failed one wrote is taken back by hand.
    world.store.messages.clear()
    with pytest.raises(jobs.JobFailed) as failed:
        await jobs._sync({"account_id": ACCOUNT})
    assert failed.value.retry is True and world.store.states[ACCOUNT].cursor == "7:1"

    world.store.messages.clear()
    world.store.queue_insights_failure = None
    await jobs._sync({"account_id": ACCOUNT})
    assert world.store.states[ACCOUNT].cursor == "7:9" and world.pending() == {"m-5"} and len(_insight_jobs(world)) == 1


@pytest.mark.anyio
async def test_new_mail_moves_a_waiting_insight_job_to_now_and_leaves_a_running_one_alone(world, monkeypatch):
    """An insight job that waits for a retry must not keep new mail waiting with it."""
    world.turn_on()
    later = datetime.now(UTC) + timedelta(hours=1)
    waiting = await world.store.job_enqueue("insights", {"account_id": ACCOUNT, "drain": True}, dedupe_key=f"insights:{ACCOUNT}", run_after=later)
    delivered = NOW - timedelta(hours=1)

    await _imap_poll(world, monkeypatch, cursor="7:1", rows={"5": (delivered, delivered)})

    assert _insight_jobs(world) == [waiting] and waiting.run_after <= datetime.now(UTC)
    assert json.loads(waiting.payload_json) == {"account_id": ACCOUNT, "drain": True}

    running = await world.store.job_claim_next(datetime.now(UTC), stale_after=timedelta(minutes=5))
    claimed_for = running.run_after
    await _imap_poll(world, monkeypatch, rows={"6": (delivered, delivered)})
    assert _insight_jobs(world) == [running] and (running.status, running.run_after) == ("running", claimed_for)


@pytest.mark.anyio
async def test_the_first_import_reports_what_arrived_after_the_account_was_added(world, monkeypatch):
    """Third rework, finding 3: the delivery time tells old mail from new mail, not the first import."""
    world.turn_on(at=NOW - timedelta(days=20))
    added = NOW - timedelta(minutes=10)
    world.account("fresh", added)

    first = await _imap_poll(world, monkeypatch, account_id="fresh", rows={
        "1": (NOW - timedelta(days=3), NOW - timedelta(days=3)),
        "2": (added - timedelta(seconds=1), added - timedelta(seconds=1)),
        # Delivered between adding the account and its first sync.
        "3": (added, added),
        "4": (NOW - timedelta(minutes=2), NOW - timedelta(minutes=2)),
    })

    assert len(first.new_message_ids) == 4
    assert world.pending() == {"m-3", "m-4"}
    report = await triggers.notify_important_mail("fresh", now=NOW)
    assert report.reported == 2 and world.notified() == {"m-3", "m-4"} and world.counts == [2]


@pytest.mark.anyio
async def test_the_first_import_reports_nothing_delivered_before_the_kind_was_turned_on(world, monkeypatch):
    """The other cut-off of a first import: an account older than the switch."""
    world.account("fresh", NOW - timedelta(days=2))
    world.turn_on(at=NOW - timedelta(minutes=10))

    await _imap_poll(world, monkeypatch, account_id="fresh", rows={
        "1": (NOW - timedelta(hours=1), NOW - timedelta(hours=1)),
        "2": (NOW - timedelta(minutes=5), NOW - timedelta(minutes=5)),
    })

    assert world.pending() == {"m-2"}


@pytest.mark.anyio
async def test_mail_a_label_provider_moves_back_into_the_inbox_is_no_new_delivery(world, monkeypatch):
    """Third rework, finding 2: Gmail keeps the UID, so the stored row returns and nothing is inserted."""
    world.turn_on()
    delivered = NOW - timedelta(hours=1)
    await _imap_poll(world, monkeypatch, google=True, cursor="10", rows={"g1": (delivered, None), "g2": (delivered, None)})
    world.summarize("m-g2", needs_reply=False)
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW)).reported == 1
    assert world.notified() == {"m-g1"} and world.pending() == set()

    # Both are archived unread and later moved back. The second one, decided without an entry
    # before, has an insight by now that asks for a reply.
    for mail_id in ("m-g1", "m-g2"):
        world.store.messages[mail_id].folder = "ARCHIVE"
    again = await _imap_poll(world, monkeypatch, google=True, rows={"g1": (delivered, None), "g2": (delivered, None)})
    world.summarize("m-g2", needs_reply=True)

    # New to the inbox, so the sync lists them; neither is a delivery.
    assert sorted(again.new_message_ids) == ["m-g1", "m-g2"] and world.pending() == set()
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1))).reported == 0
    assert world.counts == [1]


@pytest.mark.anyio
async def test_mail_that_returns_under_a_new_uid_is_no_new_delivery(world, monkeypatch):
    """Third rework, finding 2: IMAP renumbers on a move and keeps the delivery time."""
    world.turn_on()
    delivered = NOW - timedelta(hours=1)
    ids = {"5": "<five@example.org>", "6": "<six@example.org>"}
    await _imap_poll(world, monkeypatch, cursor="7:1", rows={"5": (delivered, delivered), "6": (delivered, delivered)}, message_ids=ids)
    world.summarize("m-6", needs_reply=False)
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW)).reported == 1
    assert world.notified() == {"m-5"}

    # Archived or deleted in another client: the rows stay, outside the inbox. Then both come back.
    world.store.messages["m-5"].folder = "ARCHIVE"
    world.store.messages["m-6"].folder = "TRASH"
    again = await _imap_poll(world, monkeypatch, message_ids={"8": ids["5"], "9": ids["6"], "10": "<ten@example.org>"}, rows={
        "8": (delivered, delivered), "9": (delivered, delivered), "10": (NOW, NOW)})

    assert sorted(again.new_message_ids) == ["m-10", "m-8", "m-9"]
    # Only the mail the account did not hold yet is a delivery.
    assert world.pending() == {"m-10"}
    report = await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1))
    assert report.reported == 1 and world.notified() == {"m-5", "m-10"} and world.counts == [1, 1]


@pytest.mark.anyio
async def test_two_new_mails_with_one_message_id_are_both_deliveries(world, monkeypatch):
    """Only a row from before the sync makes a mail one the account already holds."""
    world.turn_on()
    delivered = NOW - timedelta(hours=1)
    await _imap_poll(world, monkeypatch, cursor="7:1", rows={"5": (delivered, delivered), "6": (delivered, delivered)},
                     message_ids={"5": "<same@example.org>", "6": "<same@example.org>"})
    assert world.pending() == {"m-5", "m-6"}


@pytest.mark.anyio
async def test_a_second_copy_of_an_inbox_mail_in_a_later_sync_is_not_reported_again(world, monkeypatch):
    """A second copy of the same message is not reported again, even while the earlier row stays in the inbox."""
    world.turn_on()
    delivered = NOW - timedelta(hours=1)
    ids = {"5": "<five@example.org>", "6": "<six@example.org>"}
    await _imap_poll(world, monkeypatch, cursor="7:1", rows={"5": (delivered, delivered), "6": (delivered, delivered)}, message_ids=ids)
    world.summarize("m-6", needs_reply=False)
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW)).reported == 1
    assert world.notified() == {"m-5"}
    assert (world.store.messages["m-5"].folder, world.store.messages["m-6"].folder) == ("INBOX", "INBOX")

    # Both earlier rows stay in the inbox when a later sync delivers new UIDs with the same Message-IDs.
    later = NOW + timedelta(minutes=10)
    again = await _imap_poll(world, monkeypatch, message_ids={"8": ids["5"], "9": ids["6"], "10": "<ten@example.org>"}, rows={
        "8": (later, later), "9": (later, later), "10": (later, later)})

    assert sorted(again.new_message_ids) == ["m-10", "m-8", "m-9"]
    assert world.pending() == {"m-10"}
    report = await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1))
    assert report.reported == 1 and world.notified() == {"m-5", "m-10"} and world.counts == [1, 1]


@pytest.mark.anyio
async def test_mail_filed_into_an_app_folder_is_not_counted_because_the_target_hides_it(world):
    """Finding 8: the entry opens the inbox, which leaves filed mail out."""
    world.turn_on()
    await world.deliver("inbox")
    await world.deliver("filed")
    world.store.filed.add("filed")

    report = await triggers.notify_important_mail(ACCOUNT, now=NOW)

    assert report.reported == 1 and world.notified() == {"inbox"}
    [entry] = world.stored.values()
    assert entry.params_json["count"] == 1
    # Taking it out of the folder later does not make it a new delivery.
    world.store.filed.clear()
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW)).reported == 0


@pytest.mark.anyio
async def test_a_failed_store_changes_no_marker_and_the_retry_counts_each_mail_once(world):
    """Finding 9: the entry and the markers are one step, so a retry on a changed set repeats nothing."""
    world.turn_on()
    await world.sync(["a", "b", "c"])
    world.store.notification_failure = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await triggers.notify_important_mail(ACCOUNT, now=NOW)
    assert world.pending() == {"a", "b", "c"} and world.notified() == set()

    # Before the retry one mail is read and another sync delivers one more.
    world.store.notification_failure = None
    world.store.messages["b"].is_read = True
    await world.deliver("d")
    report = await triggers.notify_important_mail(ACCOUNT, now=NOW)
    assert (report.reported, report.stored) == (3, 2) and world.notified() == {"a", "c", "d"}

    await world.deliver("e")
    await triggers.notify_important_mail(ACCOUNT, now=NOW)
    assert world.counts == [1, 1, 2] and world.pending() == set()


@pytest.mark.anyio
async def test_with_the_kind_switched_off_nothing_is_stored_or_marked(world):
    world.turn_on(mail=False)
    await world.deliver("a")
    report = await triggers.notify_important_mail(ACCOUNT, now=NOW)
    assert (report.reported, report.stored) == (0, False)
    assert world.stored == {} and world.store.jobs == {}
    assert world.pending() == set() and world.notified() == set()

    # Turning the kind on later does not bring that mail back.
    world.turn_on(at=NOW)
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1))).reported == 0
    assert world.stored == {}


@pytest.mark.anyio
async def test_mail_older_than_the_moment_the_kind_was_switched_on_is_not_reported(world):
    world.turn_on(at=NOW)
    await world.deliver("before", delivered=NOW - timedelta(minutes=1))
    assert world.pending() == set()
    await world.deliver("after", delivered=NOW + timedelta(minutes=1))
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1))).reported == 1
    assert world.counts == [1]


@pytest.mark.anyio
async def test_turning_the_kind_off_and_on_again_drops_what_waited_from_before(world):
    world.turn_on(at=NOW - timedelta(days=1))
    await world.deliver("waiting", insight=False)
    world.turn_on(at=NOW)
    world.summarize("waiting")
    assert (await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1))).reported == 0
    assert world.stored == {} and world.pending() == set()


@pytest.mark.anyio
async def test_a_mail_that_never_got_a_summary_stops_waiting_after_the_patience(world):
    world.turn_on(at=NOW - timedelta(days=60))
    await world.deliver("unsummarized", insight=False)

    # The wait starts with the first step that finds the mail without a summary, whenever that is.
    start = NOW + timedelta(days=3)
    waits = await triggers.notify_important_mail(ACCOUNT, now=start)
    assert waits.waiting == 1 and world.pending() == {"unsummarized"}
    still = await triggers.notify_important_mail(ACCOUNT, now=start + triggers.INSIGHT_PATIENCE - timedelta(seconds=1))
    assert still.waiting == 1 and world.pending() == {"unsummarized"}

    # Otherwise the markers of an app without a model would grow with every unread mail.
    late = await triggers.notify_important_mail(ACCOUNT, now=start + triggers.INSIGHT_PATIENCE)
    assert (late.reported, late.waiting) == (0, 0) and world.pending() == set() and world.stored == {}
    # Ruled out for good: a summary that comes later reports nothing.
    world.summarize("unsummarized")
    assert (await triggers.notify_important_mail(ACCOUNT, now=start + timedelta(days=1))).reported == 0


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["seed", "unverified", "read", "undated", "trash", "inactive"])
async def test_mail_that_must_not_notify_does_not(world, case):
    world.turn_on()
    account_id = ACCOUNT
    if case == "seed":
        account_id = seed_id("account", "privat")
        world.account(account_id, NOW - timedelta(days=30))
    if case == "inactive":
        world.account(ACCOUNT, NOW - timedelta(days=30), active=False)
    await world.deliver("a", account_id=account_id, unverified=case == "unverified", is_read=case == "read",
                        delivered=None if case == "undated" else NOW - timedelta(hours=1))
    if case == "trash":
        world.store.messages["a"].folder = "TRASH"
    assert (await triggers.notify_important_mail(account_id, now=NOW)).reported == 0
    assert world.stored == {}


@pytest.mark.anyio
async def test_the_insight_job_reports_new_important_mail_without_a_model_call(world, monkeypatch):
    world.turn_on(at=datetime.now(UTC) - timedelta(days=1))
    await world.deliver("a", delivered=datetime.now(UTC) - timedelta(minutes=1))
    fill = AsyncMock(return_value=insights.Filled(read=0, stored=0))
    monkeypatch.setattr(jobs.insights, "fill_missing", fill)
    monkeypatch.setattr(jobs, "resolve_locale", AsyncMock(return_value="en"))
    await jobs._insights({"account_id": ACCOUNT})
    await jobs._insights({"account_id": ACCOUNT})
    assert world.counts == [1]
    # The only model-facing call is the job's own insight fill; the notification adds none.
    assert fill.await_count == 2


@pytest.mark.anyio
async def test_while_the_model_is_paused_stored_data_is_still_reported_and_the_job_waits(world, monkeypatch):
    now = datetime.now(UTC)
    world.turn_on(at=now - timedelta(days=1))
    await world.deliver("flagged", delivered=now - timedelta(minutes=1), flagged=True, insight=False)
    until = now + timedelta(minutes=5)
    monkeypatch.setattr(jobs.insights, "fill_missing", AsyncMock(side_effect=insights.InsightsPaused(until)))
    monkeypatch.setattr(jobs, "resolve_locale", AsyncMock(return_value="en"))

    with pytest.raises(jobs.JobDeferred) as deferred:
        await jobs._insights({"account_id": ACCOUNT})

    assert deferred.value.until == until and deferred.value.payload == {"account_id": ACCOUNT, "drain": True}
    assert world.counts == [1]


# ---- the daily task summary -------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_summary_counts_open_tasks_due_today_or_overdue_once_per_local_day(world):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 10, 1, tzinfo=UTC))
    for due_local in ("2026-10-20", "2026-10-24", "2026-10-25"):
        world.task(due_local)
    for due_local in ("2026-10-24T18:30:00", "2026-10-25T09:00:00"):
        world.task(due_local, zone=BERLIN)
    world.task("2026-10-23", status="completed")
    # 06:00 UTC is 08:00 in Berlin (CEST) on that day.
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 5, 59, tzinfo=UTC)) is False
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 6, 0, tzinfo=UTC)) is True
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 6, 1, tzinfo=UTC)) is False
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 20, 0, tzinfo=UTC)) is False
    [entry] = world.stored.values()
    assert (entry.kind, entry.params_json, entry.target) == ("due_tasks", {"count": 3, "date": "2026-10-24"}, "/tasks")
    assert list(world.stored) == ["due_tasks:2026-10-24"]


@pytest.mark.anyio
@pytest.mark.parametrize(("day", "before", "at"), [
    # Clocks go back at the end of October: 08:00 local moves from 06:00 UTC to 07:00 UTC.
    (datetime(2026, 10, 25).date(), datetime(2026, 10, 25, 6, 30, tzinfo=UTC), datetime(2026, 10, 25, 7, 0, tzinfo=UTC)),
    # Clocks go forward at the end of March: 08:00 local moves from 07:00 UTC to 06:00 UTC.
    (datetime(2026, 3, 29).date(), datetime(2026, 3, 29, 5, 59, tzinfo=UTC), datetime(2026, 3, 29, 6, 0, tzinfo=UTC)),
])
async def test_the_summary_follows_the_owners_wall_clock_across_a_daylight_saving_change(world, day, before, at):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 1, 1, tzinfo=UTC))
    world.task(day.isoformat())
    assert await triggers.notify_due_tasks(now=before) is False
    assert await triggers.notify_due_tasks(now=at) is True
    # The same local day never reports twice, also not when the repeated hour of the change passes.
    assert await triggers.notify_due_tasks(now=at + timedelta(hours=1)) is False
    assert list(world.stored) == [f"due_tasks:{day.isoformat()}"]


@pytest.mark.anyio
async def test_the_day_of_a_daylight_saving_change_ends_at_local_midnight(world):
    """The local day is 25 hours long when clocks go back; a task in its last hour still belongs to it."""
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 1, 1, tzinfo=UTC))
    world.task("2026-10-25T23:30:00", zone=BERLIN)
    world.task("2026-10-26T00:30:00", zone=BERLIN)
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 25, 7, 0, tzinfo=UTC)) is True
    [entry] = world.stored.values()
    assert entry.params_json == {"count": 1, "date": "2026-10-25"}


@pytest.mark.anyio
async def test_the_next_local_day_reports_again(world):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 10, 1, tzinfo=UTC))
    world.task("2026-10-01")
    await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 6, 0, tzinfo=UTC))
    await triggers.notify_due_tasks(now=datetime(2026, 10, 25, 7, 0, tzinfo=UTC))
    assert sorted(world.stored) == ["due_tasks:2026-10-24", "due_tasks:2026-10-25"]


@pytest.mark.anyio
async def test_the_summary_day_follows_the_owners_zone_not_the_servers(world):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 12, 1, tzinfo=UTC), zone="Pacific/Auckland")
    world.task("2026-12-10")
    # 19:00 UTC on 9 December is already 08:00 on 10 December in Auckland (NZDT).
    assert await triggers.notify_due_tasks(now=datetime(2026, 12, 9, 18, 59, tzinfo=UTC)) is False
    assert await triggers.notify_due_tasks(now=datetime(2026, 12, 9, 19, 0, tzinfo=UTC)) is True
    assert list(world.stored) == ["due_tasks:2026-12-10"]


@pytest.mark.anyio
@pytest.mark.parametrize(("owner_zone", "task", "task_zone", "counted"), [
    # 00:30 on Tuesday in Paris is 18:30 on Monday in New York: due on the owner's Monday.
    ("America/New_York", "2026-12-08T00:30:00", "Europe/Paris", 1),
    # 23:30 on Monday in New York is 05:30 on Tuesday in Paris: not due on the owner's Monday.
    ("Europe/Paris", "2026-12-07T23:30:00", "America/New_York", 0),
])
async def test_a_timed_task_counts_by_its_instant_in_the_owners_zone(world, owner_zone, task, task_zone, counted):
    """Finding 7: the task's own wall date says nothing about the owner's day."""
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 12, 1, tzinfo=UTC), zone=owner_zone)
    world.task(task, zone=task_zone)
    # Monday 7 December, 20:00 UTC: after 08:00 on Monday in both zones.
    stored = await triggers.notify_due_tasks(now=datetime(2026, 12, 7, 20, 0, tzinfo=UTC))
    assert stored is bool(counted)
    assert [entry.params_json for entry in world.stored.values()] == ([{"count": 1, "date": "2026-12-07"}] if counted else [])


@pytest.mark.anyio
async def test_a_task_scheduled_beyond_the_horizon_is_counted_without_opening_tasks(world):
    """Finding 6: created 45 days ahead, never materialized, and due today."""
    created = datetime(2026, 9, 9, 10, 0, tzinfo=UTC)
    world.turn_on(mail=False, tasks=True, at=created)
    world.schedule("2026-10-24", covered_until=created + timedelta(days=30))
    world.schedule("2026-10-24T17:00:00", covered_until=created + timedelta(days=30), revision_id="timed")
    world.schedule("2026-10-25", covered_until=created + timedelta(days=30), revision_id="tomorrow")

    assert world.tasks == []
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 6, 0, tzinfo=UTC)) is True
    [entry] = world.stored.values()
    assert entry.params_json == {"count": 2, "date": "2026-10-24"}


@pytest.mark.anyio
async def test_a_series_is_counted_past_its_horizon_and_never_twice(world):
    """Finding 6: what is stored counts by its state, what was never stored counts as open."""
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 9, 1, tzinfo=UTC))
    # A daily task from 20 October, materialized through 22 October; the Tasks page was not opened since.
    world.schedule("2026-10-20", rrule="FREQ=DAILY", covered_until=datetime(2026, 10, 22, 23, 0, tzinfo=UTC))
    world.task("2026-10-20", status="completed")
    world.task("2026-10-21")
    world.task("2026-10-22", status="skipped")
    # A covered series is read from its stored occurrences alone.
    world.schedule("2026-10-01", rrule="FREQ=WEEKLY", covered_until=datetime(2026, 11, 20, tzinfo=UTC), revision_id="covered")
    world.task("2026-10-22", revision_id="covered")

    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 6, 0, tzinfo=UTC)) is True
    [entry] = world.stored.values()
    # Open and stored: 21 October and the covered one. Never stored: 23 and 24 October.
    assert entry.params_json["count"] == 4


def test_due_keys_expands_only_what_stored_progress_does_not_cover():
    day, end = date(2026, 10, 24), due.day_end(date(2026, 10, 24), ZoneInfo(BERLIN))

    def revision(start_local, *, rrule=None, zone=BERLIN, covered_until=None):
        target = covered_until.isoformat() if covered_until else None
        cursor = json.dumps({"revision": "r", "target": target, "position": "done:rfc5545:"}, sort_keys=True, separators=(",", ":")) if target else None
        return TaskScheduleRevision(id="r", series_id="s", version=1, start_local=start_local, timezone=zone, rrule=rrule,
                                    reconcile_target=target, reconcile_cursor=cursor)

    assert due.due_keys(revision("2026-10-22", rrule="FREQ=DAILY"), day=day, end=end) == ["2026-10-22", "2026-10-23", "2026-10-24"]
    assert due.due_keys(revision("2026-10-22", rrule="FREQ=DAILY", covered_until=datetime(2026, 11, 1, tzinfo=UTC)), day=day, end=end) is None
    assert due.due_keys(revision("2026-10-25"), day=day, end=end) is None
    # Timed: the instant decides. 23:30 in Berlin on the 24th is due; 08:00 in Auckland on the 25th is 21:00 in Berlin on the 24th.
    assert due.due_keys(revision("2026-10-24T23:30:00"), day=day, end=end) == ["2026-10-24T23:30:00"]
    assert due.due_keys(revision("2026-10-25T08:00:00", zone="Pacific/Auckland"), day=day, end=end) == ["2026-10-25T08:00:00"]
    assert due.due_keys(revision("2026-10-25T00:00:00"), day=day, end=end) == []
    with pytest.raises(ValueError):
        due.due_keys(revision("2026-10-22", rrule="FREQ=HOURLY"), day=day, end=end)


def _berlin_revision(start_local, *, rrule=None):
    return TaskScheduleRevision(id="r", series_id="s", version=1, start_local=start_local, timezone=BERLIN, rrule=rrule)


def test_a_cut_off_in_a_repeated_hour_keeps_what_is_due_before_it():
    """Third rework, finding 8: in the repeated hour a later wall time can be the earlier instant."""
    # The owner's 24 October ends at 01:00 UTC in Cape Verde. In Berlin that is 02:00 for the
    # second time: the clocks went back from 03:00 to 02:00 an hour before.
    day, end = date(2026, 10, 24), due.day_end(date(2026, 10, 24), ZoneInfo("Atlantic/Cape_Verde"))
    assert end == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    assert end.astimezone(ZoneInfo(BERLIN)).replace(tzinfo=None) == datetime(2026, 10, 25, 2, 0)

    # 02:30 in Berlin happens first at 00:30 UTC, before the cut-off; so does 02:59.
    assert due.due_keys(_berlin_revision("2026-10-25T02:30:00"), day=day, end=end) == ["2026-10-25T02:30:00"]
    assert due.due_keys(_berlin_revision("2026-10-25T02:59:00"), day=day, end=end) == ["2026-10-25T02:59:00"]
    # 03:00 in Berlin is 02:00 UTC, after it; 01:59 is before it without any repeated hour.
    assert due.due_keys(_berlin_revision("2026-10-25T03:00:00"), day=day, end=end) == []
    assert due.due_keys(_berlin_revision("2026-10-25T01:59:00"), day=day, end=end) == ["2026-10-25T01:59:00"]
    # A daily task: every day up to the one in the repeated hour, and not the next.
    assert due.due_keys(_berlin_revision("2026-10-23T02:30:00", rrule="FREQ=DAILY"), day=day, end=end) == [
        "2026-10-23T02:30:00", "2026-10-24T02:30:00", "2026-10-25T02:30:00"]


@pytest.mark.anyio
async def test_the_summary_counts_a_task_due_in_a_repeated_hour_before_the_owners_day_ends(world):
    """Third rework, finding 8, through the summary: the task is never stored and still counted."""
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 10, 1, tzinfo=UTC), zone="Atlantic/Cape_Verde")
    world.schedule("2026-10-25T02:30:00")
    world.schedule("2026-10-25T03:00:00", revision_id="later")
    # 12:00 UTC on 24 October is 11:00 in Cape Verde.
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 12, 0, tzinfo=UTC)) is True
    [entry] = world.stored.values()
    assert entry.params_json == {"count": 1, "date": "2026-10-24"}


@pytest.mark.anyio
async def test_stored_and_never_stored_tasks_are_counted_from_one_snapshot(world):
    """Third rework, finding 9: every read of the count sees the same rows."""
    # A daily task, materialized through 22 October: the count has to look for what was never stored.
    world.schedule("2026-10-20", rrule="FREQ=DAILY", covered_until=datetime(2026, 10, 22, 23, 0, tzinfo=UTC))
    for due_local in ("2026-10-20", "2026-10-21", "2026-10-22"):
        world.task(due_local)

    assert await due.count_open_due(day=date(2026, 10, 24), zone=ZoneInfo(BERLIN)) == 5

    # One session, switched to a snapshot before its first read.
    assert _NoSession.isolation == ["REPEATABLE READ"]
    assert world.reads == [("count_open_due", "REPEATABLE READ"), ("open_ended", "REPEATABLE READ"), ("existing_keys", "REPEATABLE READ")]


@pytest.mark.anyio
async def test_a_schedule_that_cannot_be_expanded_does_not_cost_the_summary(world, caplog):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 9, 1, tzinfo=UTC))
    world.schedule("2026-10-22", rrule="FREQ=HOURLY")
    world.schedule("2026-10-22", zone="Mars/Olympus", revision_id="zone")
    world.task("2026-10-24")
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 6, 0, tzinfo=UTC)) is True
    [entry] = world.stored.values()
    assert entry.params_json["count"] == 1 and "Olympus" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("turned_on", [
    # 06:00 in Berlin, two hours before the summary hour of that day.
    datetime(2026, 10, 24, 4, 0, tzinfo=UTC),
    # 11:00 in Berlin, after it.
    datetime(2026, 10, 24, 9, 0, tzinfo=UTC),
])
async def test_the_first_summary_is_the_one_of_the_day_after_the_kind_was_turned_on(world, turned_on):
    """Finding 10: the switch says the summary starts the next day, whenever on that day it is turned on."""
    world.turn_on(mail=False, tasks=True, at=turned_on)
    world.task("2026-10-24")
    for hour in (6, 10, 21):
        assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, hour, 0, tzinfo=UTC)) is False
    assert world.stored == {}
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 25, 7, 0, tzinfo=UTC)) is True
    assert list(world.stored) == ["due_tasks:2026-10-25"]


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["off", "no_zone", "unknown_zone", "nothing_due"])
async def test_the_summary_stays_silent_when_it_should(world, case):
    world.turn_on(mail=False, tasks=case != "off", at=datetime(2026, 10, 1, tzinfo=UTC),
                  zone=None if case == "no_zone" else "Mars/Olympus" if case == "unknown_zone" else BERLIN)
    if case != "nothing_due":
        world.task("2026-10-24")
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 10, 0, tzinfo=UTC)) is False
    assert world.stored == {}


@pytest.mark.anyio
async def test_a_summary_is_not_stored_once_the_kind_was_turned_off_while_it_was_counted(world, monkeypatch):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 10, 1, tzinfo=UTC))

    async def count_then_switch_off(*, day, zone):
        world.turn_on(mail=False, tasks=False)
        return 2

    monkeypatch.setattr(due, "count_open_due", count_then_switch_off)
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 10, 0, tzinfo=UTC)) is False
    assert world.stored == {}


@pytest.mark.anyio
@pytest.mark.parametrize("reactivated_at", [
    # Turned off and on again before the worker's clock (earlier on the same day).
    datetime(2026, 10, 24, 9, 59, tzinfo=UTC),
    # Turned off and on again at or after the worker's clock while the count ran.
    datetime(2026, 10, 24, 10, 1, tzinfo=UTC),
])
async def test_a_summary_counted_before_a_restart_of_the_kind_is_not_stored_under_the_new_activation(world, monkeypatch, reactivated_at):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 10, 1, tzinfo=UTC))
    world.task("2026-10-24")

    async def count_then_restart(*, day, zone):
        world.turn_on(mail=False, tasks=False)
        world.turn_on(mail=False, tasks=True, at=reactivated_at)
        return 2

    original_count = due.count_open_due
    monkeypatch.setattr(due, "count_open_due", count_then_restart)
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 10, 0, tzinfo=UTC)) is False
    assert world.stored == {} and world.store.jobs == {}

    # Subsequent checks on the same day stay silent; the new activation's first summary is the next day.
    monkeypatch.setattr(due, "count_open_due", original_count)
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 10, 2, tzinfo=UTC)) is False
    assert world.stored == {}
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 25, 7, 0, tzinfo=UTC)) is True
    assert list(world.stored) == ["due_tasks:2026-10-25"]


@pytest.mark.anyio
async def test_store_due_summary_rechecks_the_activation_moment_in_the_accessor(monkeypatch):
    """Exercise the real DB accessor's activation recheck directly, without the fake store."""
    first_on = datetime(2026, 10, 1, tzinfo=UTC)
    restarted = datetime(2026, 10, 24, 10, 1, tzinfo=UTC)
    stamp = datetime(2026, 10, 24, 10, 0, tzinfo=UTC)
    stored_since: list[datetime | None] = [None]
    written: list[tuple[notification.Entry, datetime]] = []

    class _Session:
        async def scalar(self, _stmt):
            return stored_since[0]

    class _Begin:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *_):
            return False

    class _SessionMaker:
        def begin(self):
            return _Begin()

    async def fake_create(_session, kind, params, target, dedupe_key, job_kind=None, *, now=None):
        written.append((notification.Entry(kind, params, target, dedupe_key, job_kind), now))
        return object()

    monkeypatch.setattr(notification_settings, "get_session_maker", lambda: _SessionMaker())
    monkeypatch.setattr(notification, "create_in_session", fake_create)
    summary = notification.Entry("due_tasks", {"count": 2, "date": "2026-10-24"}, "/tasks", "due_tasks:2026-10-24")

    # Kind off -> refused.
    assert await notification_settings.store_due_summary(summary, expected_since=first_on, now=stamp) is False
    # Kind turned off and on again -> activation moment changed -> refused.
    stored_since[0] = restarted
    assert await notification_settings.store_due_summary(summary, expected_since=first_on, now=stamp) is False
    assert written == []

    # Same activation -> stored, dated no earlier than the activation moment.
    assert await notification_settings.store_due_summary(summary, expected_since=restarted, now=stamp) is True
    assert written == [(summary, restarted)]


@pytest.mark.anyio
async def test_a_failed_summary_write_is_made_up_by_the_next_worker_check(world):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 10, 1, tzinfo=UTC))
    world.task("2026-10-24")
    world.store.notification_failure = RuntimeError("down")
    start = datetime(2026, 10, 24, 6, 0, tzinfo=UTC)
    now = start
    ticks = []
    stop = asyncio.Event()

    async def run_once(**_):
        return False

    async def wait(stop, timeout):
        nonlocal now
        ticks.append(len(world.stored))
        world.store.notification_failure = None
        if len(ticks) == 3:
            stop.set()
        now += timedelta(minutes=1)

    original = jobs.run_once
    jobs.run_once = run_once
    try:
        await jobs.worker_loop(stop, clock=lambda: now, wait=wait)
    finally:
        jobs.run_once = original
    assert ticks == [0, 1, 1]
    assert list(world.stored) == ["due_tasks:2026-10-24"]


# ---- the switches ------------------------------------------------------------------------------

BASE = "/api/v1/notifications/settings"


@pytest.fixture
def client(world):
    return TestClient(build_app())


@pytest.mark.anyio
async def test_a_kind_without_a_switch_is_always_on_and_a_switched_kind_follows_its_switch(world):
    assert await triggers.kind_on("account_auth_expired") is True
    assert await triggers.kind_on("important_mail") is False and await triggers.kind_on("due_tasks") is False
    world.turn_on(mail=True, tasks=False)
    assert await triggers.kind_on("important_mail") is True and await triggers.kind_on("due_tasks") is False


def test_every_kind_is_off_until_the_owner_turns_it_on(client):
    response = client.get(BASE)
    assert response.status_code == 200
    assert response.json() == {"important_mail": False, "due_tasks": False, "timezone": None, "version": 1}
    assert response.headers["cache-control"] == "no-store"


def test_turning_a_kind_on_stores_the_moment_and_turning_it_off_clears_it(client, world):
    first = client.patch(BASE, json={"expected_version": 1, "important_mail": True})
    assert first.status_code == 200
    assert first.json() == {"important_mail": True, "due_tasks": False, "timezone": None, "version": 2}
    assert world.settings.important_mail_since is not None
    off = client.patch(BASE, json={"expected_version": 2, "important_mail": False})
    assert off.json()["important_mail"] is False and world.settings.important_mail_since is None


def test_the_summary_needs_the_owners_zone(client, world):
    refused = client.patch(BASE, json={"expected_version": 1, "due_tasks": True})
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "notification_settings_invalid"
    assert world.settings.due_tasks_since is None
    ok = client.patch(BASE, json={"expected_version": 1, "due_tasks": True, "timezone": BERLIN})
    assert ok.json() == {"important_mail": False, "due_tasks": True, "timezone": BERLIN, "version": 2}
    # The stored zone is enough afterwards.
    assert client.patch(BASE, json={"expected_version": 2, "due_tasks": False}).status_code == 200
    assert client.patch(BASE, json={"expected_version": 3, "due_tasks": True}).status_code == 200


@pytest.mark.parametrize("body", [
    {"expected_version": 1},
    {"expected_version": 1, "important_mail": "yes"},
    {"expected_version": 1, "important_mail": None},
    {"expected_version": 1, "timezone": "Mars/Olympus"},
    {"expected_version": 1, "timezone": "../etc/passwd"},
    {"expected_version": 1, "timezone": None},
    {"expected_version": 0, "important_mail": True},
    {"expected_version": 1, "important_mail": True, "owner_scope": "other"},
])
def test_an_invalid_change_is_refused_without_echoing_the_body(client, body):
    response = client.patch(BASE, json=body)
    assert response.status_code == 422
    assert "passwd" not in response.text and "Olympus" not in response.text


def test_a_stale_version_answers_409(client):
    assert client.patch(BASE, json={"expected_version": 1, "important_mail": True}).status_code == 200
    stale = client.patch(BASE, json={"expected_version": 1, "important_mail": False})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "notification_settings_conflict"


def test_the_list_carries_the_count_and_the_account_name(client, world):
    async def two_new_mails():
        world.turn_on()
        await world.sync(["a", "b"])
        await triggers.notify_important_mail(ACCOUNT, now=NOW)

    asyncio.run(two_new_mails())
    [item] = client.get("/api/v1/notifications").json()["items"]
    assert (item["kind"], item["count"], item["subject"]) == ("important_mail", 2, "Work")
