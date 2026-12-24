"""The two notifications that report stored data: important mail and due tasks.

The accessors are replaced by in-memory stand-ins that apply the same rules as the SQL (the SQL
itself is checked against Postgres in ``packages/py/db/tests/test_notification_triggers_pg.py``).
The clock is always passed in, so no test waits for or depends on the real time of day.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from api import notifications
from api.mail import jobs
from api.mail.seed_ids import seed_id
from api.notifications import triggers
from conftest import build_app
from db.accessors import mail_message, notification_settings, task_occurrence
from db.accessors.prompt_template import StaleVersion
from db.models.mail_account import MailAccount
from db.models.notification_settings import NotificationSettings

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
ACCOUNT = "acct-1"


class World:
    """Stored settings, indexed mail with its insights and open tasks, as the accessors would answer."""

    def __init__(self, monkeypatch, store):
        self.store = store
        self.settings = NotificationSettings()
        self.mails: dict[str, SimpleNamespace] = {}
        self.due_local: list[str] = []
        self.marked_failures = 0
        self.account(ACCOUNT, NOW - timedelta(days=30))

        async def get():
            return self.settings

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
            self.settings = row
            return row

        async def unnotified(account_id, *, since, limit=500):
            return sorted(
                mail_id for mail_id, mail in self.mails.items()
                if mail.account_id == account_id and mail.folder == "INBOX" and not mail.is_read and not mail.unverified
                and mail.notified_at is None and mail.internal_date is not None and mail.internal_date >= since and mail.important)[:limit]

        async def mark(message_ids, now):
            if self.marked_failures:
                self.marked_failures -= 1
                raise RuntimeError("down")
            for mail_id in message_ids:
                if self.mails[mail_id].notified_at is None:
                    self.mails[mail_id].notified_at = now
            return len(message_ids)

        async def count_open_due(*, scope, before_local):
            assert scope == "app"
            return sum(value < before_local for value in self.due_local)

        monkeypatch.setattr(notification_settings, "get", get)
        monkeypatch.setattr(notification_settings, "update", update)
        monkeypatch.setattr(mail_message, "important_unnotified", unnotified)
        monkeypatch.setattr(mail_message, "mark_important_notified", mark)
        monkeypatch.setattr(task_occurrence, "count_open_due", count_open_due)

    def account(self, account_id, created_at, *, active=True):
        self.store.accounts[account_id] = MailAccount(
            id=account_id, provider="imap", auth_type="imap_password", email_address=f"{account_id}@example.org",
            display_name="Work", is_active=active, created_at=created_at)

    def mail(self, mail_id, *, account_id=ACCOUNT, delivered=NOW - timedelta(hours=1), important=True, is_read=False,
             unverified=False, folder="INBOX"):
        self.mails[mail_id] = SimpleNamespace(
            account_id=account_id, internal_date=delivered, important=important, is_read=is_read,
            unverified=unverified, folder=folder, notified_at=None)

    def turn_on(self, *, mail=True, tasks=False, at=NOW - timedelta(days=1), zone="Europe/Berlin"):
        self.settings = NotificationSettings(
            important_mail_since=at if mail else None, due_tasks_since=at if tasks else None, timezone=zone, version=2)

    @property
    def stored(self):
        return self.store.notifications


@pytest.fixture
def world(monkeypatch, fake_store):
    return World(monkeypatch, fake_store)


@pytest.mark.anyio
async def test_three_new_important_mails_in_one_sync_give_one_notification_with_count_three(world):
    world.turn_on()
    for index in range(3):
        world.mail(f"m{index}")
    world.mail("quiet", important=False)

    assert await triggers.notify_important_mail(ACCOUNT, now=NOW) is True

    [entry] = world.stored.values()
    assert (entry.kind, entry.params_json, entry.target) == (
        "important_mail", {"account_id": ACCOUNT, "count": 3}, f"/mail?account=%5B%22{ACCOUNT}%22%5D&unread=true&important=true")
    assert notifications.count_of(entry) == 3
    # Only IDs and counts are stored, never mail text.
    assert sorted(entry.params_json) == ["account_id", "count"]
    assert {mail_id for mail_id, mail in world.mails.items() if mail.notified_at} == {"m0", "m1", "m2"}


@pytest.mark.anyio
async def test_a_repeated_sync_or_a_retried_job_stores_no_second_notification(world):
    world.turn_on()
    world.mail("a")
    world.mail("b")
    assert await triggers.notify_important_mail(ACCOUNT, now=NOW) is True
    assert await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(minutes=5)) is False
    assert len(world.stored) == 1

    # A job that died after storing the entry but before marking the mail runs again on the same set.
    world.mail("c")
    world.mail("d")
    world.marked_failures = 1
    assert await triggers.notify_important_mail(ACCOUNT, now=NOW) is True
    assert len(world.stored) == 2
    assert world.mails["c"].notified_at is None
    assert await triggers.notify_important_mail(ACCOUNT, now=NOW) is False
    assert len(world.stored) == 2
    assert world.mails["c"].notified_at is not None and world.mails["d"].notified_at is not None


@pytest.mark.anyio
async def test_later_mail_is_reported_alone_and_not_with_what_was_already_counted(world):
    world.turn_on()
    world.mail("a")
    await triggers.notify_important_mail(ACCOUNT, now=NOW)
    world.mail("b")
    world.mail("c")
    await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1))
    assert sorted(entry.params_json["count"] for entry in world.stored.values()) == [1, 2]


@pytest.mark.anyio
async def test_with_the_kind_switched_off_nothing_is_stored_or_marked(world):
    world.turn_on(mail=False)
    world.mail("a")
    assert await triggers.notify_important_mail(ACCOUNT, now=NOW) is False
    assert world.stored == {} and world.store.jobs == {}
    assert world.mails["a"].notified_at is None


@pytest.mark.anyio
async def test_a_new_account_reports_no_old_mail(world):
    """The first sync of a freshly connected account indexes mail that was delivered long before."""
    world.turn_on(at=NOW - timedelta(days=20))
    world.account("fresh", NOW - timedelta(minutes=1))
    for index in range(5):
        world.mail(f"old{index}", account_id="fresh", delivered=NOW - timedelta(days=3, hours=index))
    assert await triggers.notify_important_mail("fresh", now=NOW) is False
    assert world.stored == {}
    # Mail that arrives after the account was connected is new.
    world.mail("new", account_id="fresh", delivered=NOW + timedelta(minutes=2))
    assert await triggers.notify_important_mail("fresh", now=NOW + timedelta(minutes=3)) is True


@pytest.mark.anyio
async def test_mail_older_than_the_moment_the_kind_was_switched_on_is_not_reported(world):
    world.turn_on(at=NOW)
    world.mail("before", delivered=NOW - timedelta(minutes=1))
    assert await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1)) is False
    world.mail("after", delivered=NOW + timedelta(minutes=1))
    assert await triggers.notify_important_mail(ACCOUNT, now=NOW + timedelta(hours=1)) is True
    [entry] = world.stored.values()
    assert entry.params_json["count"] == 1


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
    world.mail("a", account_id=account_id, unverified=case == "unverified", is_read=case == "read",
               delivered=None if case == "undated" else NOW - timedelta(hours=1), folder="TRASH" if case == "trash" else "INBOX")
    assert await triggers.notify_important_mail(account_id, now=NOW) is False
    assert world.stored == {}


@pytest.mark.anyio
async def test_a_failing_store_never_raises_and_loses_nothing(world):
    world.turn_on()
    world.mail("a")
    world.store.notification_failure = RuntimeError("down")
    assert await triggers.notify_important_mail(ACCOUNT, now=NOW) is False
    assert world.mails["a"].notified_at is None
    world.store.notification_failure = None
    assert await triggers.notify_important_mail(ACCOUNT, now=NOW) is True


@pytest.mark.anyio
async def test_the_insight_job_reports_new_important_mail_without_a_model_call(world, monkeypatch):
    world.turn_on()
    world.mail("a")
    fill = AsyncMock(return_value=SimpleNamespace(read=0, stored=0))
    monkeypatch.setattr(jobs.insights, "fill_missing", fill)
    monkeypatch.setattr(jobs, "resolve_locale", AsyncMock(return_value="en"))
    await jobs._insights({"account_id": ACCOUNT})
    await jobs._insights({"account_id": ACCOUNT})
    assert len(world.stored) == 1
    # The only model-facing call is the job's own insight fill; the notification adds none.
    assert fill.await_count == 2


# ---- the daily task summary -------------------------------------------------------------------

BERLIN = "Europe/Berlin"


@pytest.mark.anyio
async def test_the_summary_counts_open_tasks_due_today_or_overdue_once_per_local_day(world):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 10, 1, tzinfo=UTC))
    world.due_local = ["2026-10-20", "2026-10-24", "2026-10-24T18:30:00", "2026-10-25", "2026-10-25T09:00:00"]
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
    world.due_local = [day.isoformat()]
    assert await triggers.notify_due_tasks(now=before) is False
    assert await triggers.notify_due_tasks(now=at) is True
    # The same local day never reports twice, also not when the repeated hour of the change passes.
    assert await triggers.notify_due_tasks(now=at + timedelta(hours=1)) is False
    assert list(world.stored) == [f"due_tasks:{day.isoformat()}"]


@pytest.mark.anyio
async def test_the_next_local_day_reports_again(world):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 10, 1, tzinfo=UTC))
    world.due_local = ["2026-10-01"]
    await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 6, 0, tzinfo=UTC))
    await triggers.notify_due_tasks(now=datetime(2026, 10, 25, 7, 0, tzinfo=UTC))
    assert sorted(world.stored) == ["due_tasks:2026-10-24", "due_tasks:2026-10-25"]


@pytest.mark.anyio
async def test_the_summary_day_follows_the_owners_zone_not_the_servers(world):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 12, 1, tzinfo=UTC), zone="Pacific/Auckland")
    world.due_local = ["2026-12-10"]
    # 19:00 UTC on 9 December is already 08:00 on 10 December in Auckland (NZDT).
    assert await triggers.notify_due_tasks(now=datetime(2026, 12, 9, 18, 59, tzinfo=UTC)) is False
    assert await triggers.notify_due_tasks(now=datetime(2026, 12, 9, 19, 0, tzinfo=UTC)) is True
    assert list(world.stored) == ["due_tasks:2026-12-10"]


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["off", "no_zone", "unknown_zone", "nothing_due", "switched_on_after_the_hour"])
async def test_the_summary_stays_silent_when_it_should(world, case):
    world.turn_on(mail=False, tasks=case != "off", at=datetime(2026, 10, 1, tzinfo=UTC),
                  zone=None if case == "no_zone" else "Mars/Olympus" if case == "unknown_zone" else BERLIN)
    world.due_local = [] if case == "nothing_due" else ["2026-10-24"]
    if case == "switched_on_after_the_hour":
        world.settings.due_tasks_since = datetime(2026, 10, 24, 9, 0, tzinfo=UTC)
    assert await triggers.notify_due_tasks(now=datetime(2026, 10, 24, 10, 0, tzinfo=UTC)) is False
    assert world.stored == {}
    if case == "switched_on_after_the_hour":
        assert await triggers.notify_due_tasks(now=datetime(2026, 10, 25, 7, 0, tzinfo=UTC)) is True


@pytest.mark.anyio
async def test_a_failed_summary_write_is_made_up_by_the_next_worker_check(world):
    world.turn_on(mail=False, tasks=True, at=datetime(2026, 10, 1, tzinfo=UTC))
    world.due_local = ["2026-10-24"]
    world.store.notification_failure = RuntimeError("down")
    start = datetime(2026, 10, 24, 6, 0, tzinfo=UTC)
    now = start
    ticks = []
    stop = asyncio.Event()

    async def run_once():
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
    world.turn_on()
    world.mail("a")
    world.mail("b")
    asyncio.run(triggers.notify_important_mail(ACCOUNT, now=NOW))
    [item] = client.get("/api/v1/notifications").json()["items"]
    assert (item["kind"], item["count"], item["subject"]) == ("important_mail", 2, "Work")
