import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from db.models.mail_sync_state import MailSyncState
from sqlalchemy.exc import DBAPIError

from api.mail import jobs
from api.mail.sync_types import SyncResult
from api.lifespan.startup import mail_worker


@pytest.mark.parametrize("error,attempts", [
    (httpx.ReadTimeout("Temporary"), 3),
    (httpx.HTTPStatusError("Rate limited", request=None, response=httpx.Response(429)), 3),
    (DBAPIError(None, None, Exception(), connection_invalidated=True), 3),
    (httpx.HTTPStatusError("Forbidden", request=None, response=httpx.Response(403)), 1),
    (PermissionError("Access denied"), 1),
    (ValueError("Invalid lookup"), 1),
])
async def test_folder_cleanup_retries_only_temporary_errors(fake_store, monkeypatch, caplog, error, attempts):
    recover = AsyncMock(side_effect=error)
    monkeypatch.setattr(jobs.provider_destinations, "reconcile_folder_delete", recover)
    kind = jobs.provider_destinations.FOLDER_DELETE_CLEANUP
    job = await fake_store.enqueue(kind, {"account_id": "account", "folder_ids": ["folder"]}, dedupe_key=kind)

    for attempt in range(1, attempts + 1):
        assert await jobs.run_once(job.run_after)
        assert job.attempts == attempt
        assert job.last_error == "folder_delete_cleanup_failed"
        assert job.status == ("queued" if attempt < attempts else "failed")
    assert not await jobs.run_once(job.run_after + timedelta(days=1))
    assert recover.await_count == attempts
    assert f"Folder delete cleanup failed ({type(error).__name__})" in caplog.messages


@pytest.fixture(autouse=True)
def fake_filing_cleanup(monkeypatch):
    from db.accessors import mail_filing_usage
    async def cleanup(now):
        pass
    monkeypatch.setattr(mail_filing_usage, 'cleanup', cleanup)
    from db.accessors import mail_sync_state, notification
    async def cleanup_notifications(now, **_):
        pass
    monkeypatch.setattr(notification, 'cleanup', cleanup_notifications)
    # The worker's expiry check and cleanup read the sign-in episodes; tests without a store have none.
    async def no_episodes(**_):
        return {}
    monkeypatch.setattr(mail_sync_state, 'sign_in_epochs', no_episodes)


def account(store, name):
    row = MailAccount(provider="imap", auth_type="imap_password", email_address=f"{name}@example.test")
    store.accounts[row.id] = row
    return row


@pytest.mark.anyio
async def test_worker_periodically_cleans_filing_history(monkeypatch):
    from db.accessors import mail_filing_usage
    t0 = datetime.now(timezone.utc)
    now = t0
    calls = []
    stop = asyncio.Event()
    async def cleanup(at):
        calls.append(at)
    async def run_once(**_):
        return False
    async def wait(stop, timeout):
        nonlocal now
        if now == t0:
            now = t0 + timedelta(minutes=60)
        else:
            stop.set()
    monkeypatch.setattr(mail_filing_usage, 'cleanup', cleanup)
    monkeypatch.setattr(jobs, 'run_once', run_once)
    monkeypatch.setattr(jobs.mail_env, 'mail_sync_interval_minutes', 0)
    await jobs.worker_loop(stop, clock=lambda: now, wait=wait)
    assert calls == [t0, t0 + timedelta(minutes=60)]


@pytest.mark.anyio
async def test_worker_periodically_removes_old_read_notifications(monkeypatch):
    from db.accessors import mail_sync_state, notification
    t0 = datetime.now(timezone.utc)
    now = t0
    calls = []
    stop = asyncio.Event()
    async def episodes(**_):
        return {'acct-1': 4}
    async def cleanup(at, keep_keys):
        # The current episode of every account keeps its entry: the worker names those keys.
        assert keep_keys == {'account_auth_expired:acct-1:4'}
        calls.append(at)
    async def run_once(**_):
        return False
    async def wait(stop, timeout):
        nonlocal now
        if now == t0:
            now = t0 + timedelta(minutes=60)
        else:
            stop.set()
    monkeypatch.setattr(mail_sync_state, 'sign_in_epochs', episodes)
    monkeypatch.setattr(notification, 'cleanup', cleanup)
    monkeypatch.setattr(jobs, 'run_once', run_once)
    monkeypatch.setattr(jobs.mail_env, 'mail_sync_interval_minutes', 0)
    await jobs.worker_loop(stop, clock=lambda: now, wait=wait)
    assert calls == [t0, t0 + timedelta(minutes=60)]


@pytest.mark.anyio
async def test_worker_checks_expired_sign_ins_every_minute_without_any_sync(monkeypatch, fake_store):
    """The periodic check stores what no call site stored: here an expiry no sync reported, with
    sync polling switched off and a first write that fails."""
    row = account(fake_store, "expired")
    fake_store.states[row.id] = MailSyncState(account_id=row.id, status="error", last_error="auth_expired", auth_epoch=2)
    fake_store.notification_failure = RuntimeError("down")
    t0 = datetime.now(timezone.utc)
    now = t0
    ticks = []
    stop = asyncio.Event()
    async def run_once(**_):
        return False
    async def wait(stop, timeout):
        nonlocal now
        ticks.append(len(fake_store.notifications))
        fake_store.notification_failure = None
        if len(ticks) == 4:
            stop.set()
        # Half a minute per tick: every second tick is due.
        now += timedelta(seconds=30)
    monkeypatch.setattr(jobs, 'run_once', run_once)
    monkeypatch.setattr(jobs.mail_env, 'mail_sync_interval_minutes', 0)
    await jobs.worker_loop(stop, clock=lambda: now, wait=wait)
    # The first write failed, the tick half a minute later was not due, the next one stored it once.
    assert ticks == [0, 0, 1, 1]
    assert list(fake_store.notifications) == [f'account_auth_expired:{row.id}:2']
    assert not fake_store.jobs


@pytest.mark.anyio
async def test_run_once_runs_handler_and_finishes(fake_store):
    seen = []
    async def handler(payload):
        seen.append(payload)
    jobs.register_handler("test", handler)
    await fake_store.enqueue("test", {"account_id": "a"}, dedupe_key="test:a")
    assert await jobs.run_once()
    assert seen == [{"account_id": "a"}]
    assert next(iter(fake_store.jobs.values())).status == "done"


@pytest.mark.anyio
async def test_run_once_retries_then_fails_for_good(fake_store):
    async def handler(payload):
        raise ValueError("provider text")
    jobs.register_handler("failing", handler)
    job = await fake_store.enqueue("failing", {}, dedupe_key="failing")
    now = datetime.now(timezone.utc) + timedelta(seconds=1)
    for attempt in range(1, 4):
        assert await jobs.run_once(now)
        assert job.attempts == attempt
        assert job.last_error == "ValueError"
        if attempt < 3:
            assert job.status == "queued"
            assert job.run_after == now + timedelta(seconds=30 * attempt)
            now = job.run_after
    assert job.status == "failed"


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [jobs.JobFailed("unreachable", retry=True), ValueError("test-only")], ids=["sync", "error"])
async def test_retry_waits_from_the_failure_not_the_claim(fake_store, failure):
    failed_at = []
    async def handler(payload):
        failed_at.append(datetime.now(timezone.utc))
        raise failure
    jobs.register_handler("slow", handler)
    job = await fake_store.enqueue("slow", {}, dedupe_key="slow")
    claimed = datetime.now(timezone.utc) - timedelta(minutes=2)
    job.run_after = claimed
    assert await jobs.run_once(claimed)
    assert job.status == "queued"
    assert job.run_after >= failed_at[0] + timedelta(seconds=30)


@pytest.mark.anyio
async def test_job_for_deleted_account_fails_without_retry(fake_store):
    await jobs.enqueue_sync("missing")
    assert await jobs.run_once(datetime.now(timezone.utc) + timedelta(seconds=1))
    assert next(iter(fake_store.jobs.values())).status == "failed"


def sync_returns(monkeypatch, *results):
    """Make each sync run return the next result; record the accounts it ran for."""
    calls = []
    async def sync_account(account_id):
        calls.append(account_id)
        return results[min(len(calls), len(results)) - 1]
    monkeypatch.setattr(jobs.sync, "sync_account", sync_account)
    return calls


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["unreachable", "provider_error"])
async def test_failed_sync_poll_retries_then_fails_for_good(fake_store, monkeypatch, code):
    row = account(fake_store, "retry")
    calls = sync_returns(monkeypatch, SyncResult("error", 0, "", code))
    await jobs.enqueue_sync(row.id)
    job = next(iter(fake_store.jobs.values()))
    now = datetime.now(timezone.utc) + timedelta(seconds=1)
    for attempt in range(1, 4):
        assert await jobs.run_once(now)
        assert job.last_error == code
        if attempt < 3:
            assert job.status == "queued"
            assert job.run_after == now + timedelta(seconds=30 * attempt)
            now = job.run_after
    assert job.status == "failed"
    assert calls == [row.id] * 3


@pytest.mark.anyio
async def test_failed_sync_poll_succeeds_on_retry(fake_store, monkeypatch):
    row = account(fake_store, "flaky")
    sync_returns(monkeypatch, SyncResult("error", 0, "", "unreachable"), SyncResult("ok", 1, "", "", ["m1"]))
    await jobs.enqueue_sync(row.id)
    job = next(iter(fake_store.jobs.values()))
    now = datetime.now(timezone.utc) + timedelta(seconds=1)
    synced = []
    assert await jobs.run_once(now, on_synced=synced.append)
    assert job.status == "queued"
    assert synced == []
    assert await jobs.run_once(job.run_after, on_synced=synced.append)
    assert job.status == "done"
    assert synced == [row.id]
    # The insight job for new mail is stored by the sync itself, in its transaction, not by this job.
    assert [j.kind for j in fake_store.jobs.values()] == ["sync"]


@pytest.mark.anyio
async def test_worker_precheck_runs_after_sync_and_leaves_the_job_lane_free(fake_store, monkeypatch, caplog):
    row = account(fake_store, "newsletter")
    message = MailMessage(
        account_id=row.id, provider_uid="1", imap_uidvalidity="2", sender_address="news@example.test",
        list_unsubscribe="<https://example.test/unsubscribe>", list_unsubscribe_post="List-Unsubscribe=One-Click",
    )
    monkeypatch.setattr(jobs.newsletters.mail_message, "newest_unsubscribe_mails", AsyncMock(return_value=[message]))
    monkeypatch.setattr(jobs.newsletters.verdicts, "get", AsyncMock(return_value=None))
    syncs = sync_returns(monkeypatch, SyncResult("ok", 1, "", ""))
    monkeypatch.setattr(jobs.mail_env, "mail_sync_interval_minutes", 0)
    notify = AsyncMock(return_value=None)
    monkeypatch.setattr(jobs.push, "deliver", notify)
    entered, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
    await jobs.enqueue_sync(row.id)
    now = datetime.now(timezone.utc) + timedelta(seconds=1)
    waits = 0

    async def fetch_original(account, candidate, *, max_bytes, exact):
        assert account.id == row.id and candidate is message and exact
        assert next(iter(fake_store.jobs.values())).status == "done"
        entered.set()
        await release.wait()
        raise OSError("Temporary failure")

    async def wait(_, timeout):
        nonlocal now, waits
        waits += 1
        if waits == 1:
            await entered.wait()
            await jobs.enqueue_sync(row.id)
            await fake_store.enqueue(jobs.push.JOB_KIND, {}, dedupe_key="test-push")
            now += timedelta(seconds=1)
        else:
            assert syncs == [row.id, row.id]
            assert all(job.status == "done" for job in fake_store.jobs.values())
            notify.assert_awaited_once()
            release.set()
            await asyncio.sleep(0)
            stop.set()

    monkeypatch.setattr(jobs.newsletters.original, "fetch_raw", fetch_original)
    await asyncio.wait_for(jobs.worker_loop(stop, clock=lambda: now, wait=wait), timeout=5)
    assert "OSError" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("code", ["auth_expired", "secret_not_found", "secret_access_denied", "mistral_not_configured", "host_not_allowed"])
async def test_failed_sync_poll_that_needs_the_owner_is_not_retried(fake_store, monkeypatch, code):
    row = account(fake_store, "owner")
    calls = sync_returns(monkeypatch, SyncResult("error", 0, "", code))
    await jobs.enqueue_sync(row.id)
    job = next(iter(fake_store.jobs.values()))
    assert await jobs.run_once(datetime.now(timezone.utc) + timedelta(seconds=1))
    assert (job.status, job.last_error) == ("failed", code)
    assert calls == [row.id]
    assert [j.kind for j in fake_store.jobs.values()] == ["sync"]


@pytest.mark.anyio
async def test_poll_enqueues_due_accounts(fake_store):
    now = datetime.now(timezone.utc)
    a, b, c, d = [account(fake_store, str(i)) for i in range(4)]
    for row, minutes, error in [(a, 2, ""), (b, 7, ""), (d, 30, "auth_expired")]:
        fake_store.states[row.id] = MailSyncState(account_id=row.id, last_sync_at=now-timedelta(minutes=minutes), last_error=error)
    assert await jobs.enqueue_due_syncs(now, older_than_minutes=5, skip_auth_expired=True) == [b.id, c.id]


@pytest.mark.anyio
async def test_poll_keeps_the_configured_interval(fake_store, monkeypatch):
    t0 = datetime.now(timezone.utc)
    a = account(fake_store, "a")
    now = t0
    stop = asyncio.Event()
    monkeypatch.setattr(jobs.mail_env, "mail_sync_interval_minutes", 5)

    async def run_once(**_):
        return False

    async def wait(stop, timeout):
        nonlocal now
        if now == t0:
            assert len(fake_store.jobs) == 1
            job = next(iter(fake_store.jobs.values()))
            assert job.dedupe_key == f"sync:{a.id}"
            claimed = await fake_store.job_claim_next(t0 + timedelta(seconds=1), stale_after=timedelta(minutes=10))
            await fake_store.job_finish(job.id, claimed.attempts)
            await fake_store.save_state(account_id=a.id, last_sync_at=t0 + timedelta(seconds=20))
            b = account(fake_store, "b")
            await fake_store.save_state(account_id=b.id, last_sync_at=t0 + timedelta(minutes=4))
            now = t0 + timedelta(minutes=5)
        else:
            stop.set()

    monkeypatch.setattr(jobs, "run_once", run_once)
    await jobs.worker_loop(stop, clock=lambda: now, wait=wait)
    assert [job.dedupe_key for job in fake_store.jobs.values()] == [f"sync:{a.id}", f"sync:{a.id}"]


@pytest.mark.anyio
async def test_worker_loop_polls_once_per_interval(monkeypatch):
    t0 = datetime.now(timezone.utc)
    monkeypatch.setattr(jobs.mail_env, "mail_sync_interval_minutes", 5)
    calls = []
    now = t0
    stop = asyncio.Event()

    async def enqueue(now, *, older_than_minutes, skip_auth_expired):
        calls.append((now, older_than_minutes, skip_auth_expired))
        if len(calls) == 1:
            raise RuntimeError("temporary failure")

    async def run_once(**_):
        return False

    passes = 0
    async def wait(stop, timeout):
        nonlocal now, passes
        passes += 1
        if passes == 1:
            assert len(calls) == 1  # Poll at startup, despite its failure.
            now = t0 + timedelta(minutes=4)
        elif passes == 2:
            assert len(calls) == 1
            now = t0 + timedelta(minutes=5)
        else:
            stop.set()

    monkeypatch.setattr(jobs, "enqueue_due_syncs", enqueue)
    monkeypatch.setattr(jobs, "run_once", run_once)
    await jobs.worker_loop(stop, clock=lambda: now, wait=wait)
    assert calls == [(t0, 2.5, True), (t0 + timedelta(minutes=5), 2.5, True)]

    monkeypatch.setattr(jobs.mail_env, "mail_sync_interval_minutes", 0)
    calls.clear()
    stop = asyncio.Event()
    async def stop_wait(stop, timeout):
        stop.set()
    await jobs.worker_loop(stop, clock=lambda: t0, wait=stop_wait)
    assert calls == []


@pytest.mark.anyio
async def test_calendar_scheduler_failure_logs_only_a_fixed_warning(monkeypatch, caplog):
    import logging
    from api.calendar import feed_jobs

    stop = asyncio.Event()
    monkeypatch.setattr(jobs.mail_env, "mail_sync_interval_minutes", 0)

    async def fail(now):
        raise RuntimeError("https://calendar.example/test-only?token=test-only")

    async def run_once(**_):
        return False

    async def wait(stop, timeout):
        stop.set()

    monkeypatch.setattr(feed_jobs, "enqueue_due", fail)
    monkeypatch.setattr(jobs, "run_once", run_once)
    with caplog.at_level(logging.WARNING, logger=jobs.__name__):
        await jobs.worker_loop(stop, wait=wait)
    records = [record for record in caplog.records if record.name == jobs.__name__]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].getMessage() == "Calendar scheduling failed"
    assert records[0].exc_info is None and records[0].args == ()
    assert "calendar.example" not in caplog.text
    assert "test-only" not in caplog.text and "RuntimeError" not in caplog.text


@pytest.mark.anyio
async def test_worker_not_started_when_disabled(monkeypatch):
    from fastapi import FastAPI
    monkeypatch.setattr(mail_worker.mail_env, "mail_worker_enabled", False)
    app = FastAPI()
    await mail_worker.startup(app)
    assert not hasattr(app.state, "mail_worker")
    assert not hasattr(app.state, "summary_worker")


@pytest.mark.parametrize("kind,cancel_at_shutdown", [("insights", False), (jobs.mail_job.VERIFIED_INSIGHTS, True)])
async def test_sync_and_push_run_while_summary_waits(fake_store, monkeypatch, kind, cancel_at_shutdown):
    from fastapi import FastAPI
    from mistralai_capabilities.fastapi.hooks import FastAPIHooks

    from api.lifespan.shutdown import database
    from api.lifespan.shutdown import mail_worker as stop_workers

    summary_started = asyncio.Event()
    push_ran = asyncio.Event()
    calls = []

    async def summarize(**_):
        calls.append("summary")
        summary_started.set()
        try:
            if cancel_at_shutdown:
                await asyncio.Future()
            else:
                await app.state.summary_worker[0].wait()
        finally:
            calls.append("summary stopped")
        return jobs.insights.Filled(stored=0, read=0)

    async def sync_account(_account_id):
        calls.append("sync")
        return SyncResult(status="ok", synced=0, cursor="", error_code="")

    async def deliver(_payload):
        calls.append("push")
        push_ran.set()

    async def dispose():
        assert all(getattr(app.state, name)[1].done() for name in ("mail_worker", "summary_worker"))
        calls.append("dispose")

    monkeypatch.setattr(mail_worker.mail_env, "mail_worker_enabled", True)
    monkeypatch.setattr(mail_worker.mail_env, "mail_sync_interval_minutes", 0)
    monkeypatch.setattr(mail_worker.mail_env, "mail_worker_poll_seconds", 0.01)
    monkeypatch.setattr(stop_workers, "_STOP_TIMEOUT", 0.05)
    monkeypatch.setattr(mail_worker, "routine_loop", lambda stop: stop.wait())
    monkeypatch.setattr(jobs, "resolve_locale", AsyncMock(return_value="en"))
    monkeypatch.setattr(jobs.insights, "fill_missing", summarize)
    monkeypatch.setattr(jobs.sync, "sync_account", sync_account)
    monkeypatch.setattr(jobs.push, "deliver", deliver)
    monkeypatch.setattr(database, "dispose_engine", dispose)

    app = FastAPI()
    hooks = FastAPIHooks.discover()
    hooks.configure(app)
    payload = {"message_ids": ["message"]} if kind == jobs.mail_job.VERIFIED_INSIGHTS else {}
    summary = await fake_store.enqueue(kind, payload, dedupe_key=kind)
    await hooks.startup(app)
    try:
        await asyncio.wait_for(summary_started.wait(), timeout=2)
        sync = await fake_store.enqueue("sync", {"account_id": "account"}, dedupe_key="sync")
        push = await fake_store.enqueue(jobs.push.JOB_KIND, {}, dedupe_key="push")
        await asyncio.wait_for(push_ran.wait(), timeout=2)
        assert calls == ["summary", "sync", "push"]
        assert summary.status in jobs.mail_job.RUNNING
        assert sync.status == push.status == "done"
    finally:
        await hooks.shutdown(app)
    assert calls == ["summary", "sync", "push", "summary stopped", "dispose"]
    assert summary.status == (jobs.mail_job.RUNNING_REFRESH if cancel_at_shutdown else "done")
    assert summary.attempts == sync.attempts == push.attempts == 1
