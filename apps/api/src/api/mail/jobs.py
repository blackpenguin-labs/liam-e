"""Durable mail jobs and periodic account polling."""

import asyncio
import errno
import imaplib
import json
import logging
import ssl
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import httpx
from db.accessors import mail_account, mail_job, mail_sync_state
from env.mail import env as mail_env
from sqlalchemy.exc import DBAPIError, TimeoutError as DatabaseTimeout

from api.locales import resolve_locale
from api.mail import action_backends, classification, insights, netguard, newsletters, provider_destinations, sync
from api.notifications import push, triggers

_handlers: dict[str, Callable[[dict[str, Any]], Awaitable[None]]] = {}
_claim_handlers: dict[str, Callable[[dict[str, Any], str, int], Awaitable[None]]] = {}
_logger = logging.getLogger(__name__)
# A plain insight job that waited through an access pause drains the mail that piled up meanwhile,
# one batch per run. The next run follows after this delay, not at once, so draining stays clear of
# the model API's rate limits. The same delay applies while new deliveries wait for their summary
# and the last run stored some.
INSIGHT_FOLLOW_UP = timedelta(seconds=30)
# The delay after a run that read waiting deliveries and summarized none of them: the model failed,
# and asking again at once would fail again.
INSIGHT_RETRY = timedelta(minutes=5)


class JobDeferred(Exception):
    """A handler cannot do its work before ``until``; the job waits without spending a retry.

    ``payload``, when given, replaces the job's payload for its next run.
    """

    def __init__(self, until: datetime, payload: dict[str, Any] | None = None):
        super().__init__("Job deferred")
        self.until = until
        self.payload = payload


class JobFailed(Exception):
    """A handler ran but did not do its work; ``code`` is recorded on the job.

    ``retry`` says whether another run can help (a passing provider or network failure) or not
    (the owner has to reconnect the account or fix the configuration).
    """

    def __init__(self, code: str, *, retry: bool):
        super().__init__(code)
        self.code = code
        self.retry = retry


# Sync errors another run cannot fix: the owner has to sign in again or change the configuration.
_SYNC_FINAL_ERRORS = frozenset({
    "auth_expired", "secret_not_found", "secret_access_denied", "mistral_not_configured", "host_not_allowed",
    "connectors_unavailable",
})
_MAX_ATTEMPTS = 3


def register_handler(kind: str, handler: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
    _handlers[kind] = handler


def register_claim_handler(kind: str, handler: Callable[[dict[str, Any], str, int], Awaitable[None]]) -> None:
    _claim_handlers[kind] = handler


async def enqueue_sync(account_id: str) -> bool:
    return await mail_job.enqueue("sync", {"account_id": account_id}, dedupe_key=f"sync:{account_id}") is not None


async def enqueue_insights(account_id: str) -> bool:
    return await mail_job.enqueue_insights(account_id)


async def _sync(payload: dict[str, Any]) -> None:
    # The sync queues the insight job itself, in the transaction that stores the mail
    # (`mail_job.queue_insights`): queued here, a failure after that commit would lose it.
    result = await sync.sync_account(payload["account_id"])
    if result.status != "ok":
        code = result.error_code or "provider_error"
        raise JobFailed(code, retry=code not in _SYNC_FINAL_ERRORS)


async def _insights(payload: dict[str, Any]) -> None:
    # Background triage still needs unread deadlines and reply flags in browser mode.
    locale = await resolve_locale()
    verified_ids = payload.get("message_ids")
    limit = len(verified_ids) if verified_ids is not None else mail_env.mail_insight_batch_limit
    days, account_id = mail_env.mail_insight_days, payload.get("account_id")
    paused = None
    filled = insights.Filled(stored=0, read=0)
    try:
        filled = await insights.fill_missing(limit=limit, days=days, locale=locale, account_id=account_id,
                                             verified_ids=verified_ids)
    except insights.InsightsPaused as error:
        paused = error
    report = None
    if isinstance(account_id, str):
        try:
            # Reads stored insights only, so it also runs while the model is paused: flagged mail and
            # mail summarized before the pause need no model. Each new delivery is decided once.
            report = await triggers.notify_important_mail(account_id)
        except Exception as error:  # noqa: BLE001 — only the cause class is logged, never mail data
            _logger.warning("notification=failed kind=%s cause=%s", triggers.IMPORTANT_MAIL, type(error).__name__)
            if paused is None:
                # The mail keeps its marker. This job runs again, and after its last attempt the
                # worker's check (`triggers.reconcile_important_mail`) goes on trying.
                raise JobFailed("notification_failed", retry=True) from None
    if paused is not None:
        # A pause lasts at least five minutes, longer than every retry; the skipped work must survive it.
        # Syncs meanwhile join a waiting plain job, so after the pause it drains what piled up.
        raise JobDeferred(paused.until, None if verified_ids is not None else {**payload, "drain": True}) from None
    if verified_ids is not None:
        return
    if report is not None and report.waiting > 0:
        # New deliveries still wait for their summary: mail beyond this batch, or mail the model
        # could not summarize this time. The job stays open until each has its summary or the
        # notification step rules it out (`triggers.INSIGHT_PATIENCE`), so a passing model failure
        # is retried and a lasting one cannot hold the job for good.
        progress = filled.stored > 0 or filled.read == 0
        raise JobDeferred(datetime.now(timezone.utc) + (INSIGHT_FOLLOW_UP if progress else INSIGHT_RETRY))
    if payload.get("drain") and filled.read >= limit and filled.stored:
        # A full batch after a pause may leave older mail behind. A run that stored nothing ends
        # the follow-up, so mail that keeps failing cannot hold the job in a loop; an access error
        # defers it above instead.
        raise JobDeferred(datetime.now(timezone.utc) + INSIGHT_FOLLOW_UP)


async def _sync_with_lease(payload: dict, job_id: str, attempt: int) -> None:
    async def heartbeat():
        interval = max(0.01, min(60.0, mail_env.mail_sync_stale_minutes * 20.0))
        while True:
            await asyncio.sleep(interval)
            if not await mail_job.renew(job_id, attempt):
                raise RuntimeError("Mail sync claim lost")

    work = asyncio.create_task(_sync(payload))
    lease = asyncio.create_task(heartbeat())
    try:
        done, _ = await asyncio.wait((work, lease), return_when=asyncio.FIRST_COMPLETED)
        if lease in done:
            await lease
        await work
    finally:
        work.cancel()
        lease.cancel()
        await asyncio.gather(work, lease, return_exceptions=True)


async def _rules_with_lease(payload: dict, job_id: str, attempt: int) -> None:
    from db.accessors.mail_account import AccountGone
    from db.accessors.mail_rule_run import RuleGone

    from api.mail import rules

    async def apply():
        prepared = []
        snapshot = dict(payload.get("snapshot", payload["rules"]))
        for rule_id, version in payload["rules"]:
            try:
                prepared.append(await rules.prepare_rule_run(rule_id, version, payload["message_id"], snapshot=snapshot))
            except (AccountGone, RuleGone):
                continue
        lookup_failed = False
        for run in prepared:
            try:
                await rules.dispatch_rule_run(run, recover=attempt > 1, final_attempt=attempt >= _MAX_ATTEMPTS)
            except rules.DestinationLookupFailed:
                lookup_failed = True
            except (AccountGone, RuleGone):
                continue
        if lookup_failed:
            raise JobFailed("rule_inventory_lookup_failed", retry=True)

    async def heartbeat():
        interval = max(0.01, min(60.0, mail_env.mail_sync_stale_minutes * 20.0))
        while True:
            await asyncio.sleep(interval)
            if not await mail_job.renew(job_id, attempt):
                raise RuntimeError("Mail rule claim lost")

    work, lease = asyncio.create_task(apply()), asyncio.create_task(heartbeat())
    try:
        done, _ = await asyncio.wait((work, lease), return_when=asyncio.FIRST_COMPLETED)
        if lease in done:
            await lease
        await work
    finally:
        work.cancel()
        lease.cancel()
        await asyncio.gather(work, lease, return_exceptions=True)


async def _push(payload: dict[str, Any]) -> None:
    again = await push.deliver(payload)
    if again is not None:
        # Only the subscriptions that could not be reached are tried again; the count is in the payload.
        raise JobDeferred(datetime.now(timezone.utc) + push.RETRY_AFTER, again)


def _temporary_folder_cleanup_error(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status in (408, 429) or 500 <= status < 600
    if isinstance(error, DBAPIError):
        state = getattr(error.orig, "sqlstate", "") or ""
        return (error.connection_invalidated or state.startswith("08")
                or state in {"40001", "40P01", "55P03", "53300", "57P01", "57P02", "57P03"})
    if isinstance(error, OSError):
        return (isinstance(error, (ConnectionError, TimeoutError, ssl.SSLEOFError, ssl.SSLZeroReturnError))
                or error.errno in {errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH})
    return isinstance(error, (
        action_backends.ImapTemporarilyUnavailable, imaplib.IMAP4.abort, httpx.NetworkError, httpx.TimeoutException,
        httpx.RemoteProtocolError, netguard.ResolutionFailedError, DatabaseTimeout,
    ))


async def _folder_delete_cleanup(payload: dict[str, Any]) -> None:
    try:
        aliases = payload.get("imap_aliases", [])
        cutoff = payload.get("alias_indexed_before")
        if "imap_aliases" not in payload and (legacy_cutoff := payload.get("archive_indexed_before")):
            aliases, cutoff = ["ARCHIVE"], legacy_cutoff
        cleaned = await provider_destinations.reconcile_folder_delete(
            payload["account_id"], payload["folder_ids"], imap_aliases=aliases,
            alias_indexed_before=datetime.fromisoformat(cutoff) if cutoff else None,
        )
    except Exception as error:
        _logger.warning("Folder delete cleanup failed (%s)", type(error).__name__)
        raise JobFailed("folder_delete_cleanup_failed", retry=_temporary_folder_cleanup_error(error)) from error
    if not cleaned:
        _logger.warning("Folder delete remains unconfirmed")
        raise JobFailed("folder_delete_unconfirmed", retry=True)


register_claim_handler("sync", _sync_with_lease)
register_claim_handler("mail_rule_apply", _rules_with_lease)
register_handler(mail_job.VERIFIED_INSIGHTS, _insights)
register_handler("insights", _insights)
register_handler(push.JOB_KIND, _push)
register_handler(provider_destinations.FOLDER_DELETE_CLEANUP, _folder_delete_cleanup)


def _retry_at(claimed_at: datetime, attempt: int) -> datetime:
    """Wait 30 s per attempt, counted from the failure so a slow run does not use up the delay."""
    return max(claimed_at, datetime.now(timezone.utc)) + timedelta(seconds=30 * attempt)


async def run_once(
    now: datetime | None = None, *, summaries: bool | None = None, on_synced: Callable[[str], None] | None = None,
) -> bool:
    now = now or datetime.now(timezone.utc)
    job = await mail_job.claim_next(now, stale_after=timedelta(minutes=mail_env.mail_sync_stale_minutes),
                                   summaries=summaries)
    if job is None:
        return False
    attempt = job.attempts
    try:
        payload = json.loads(job.payload_json)
        if job.kind in _claim_handlers:
            await _claim_handlers[job.kind](payload, job.id, attempt)
        else:
            await _handlers[job.kind](payload)
    except JobDeferred as deferred:
        applied = await mail_job.defer(job.id, attempt, run_after=max(deferred.until, now), payload=deferred.payload)
    except JobFailed as failed:
        retry_at = _retry_at(now, attempt) if failed.retry and attempt < _MAX_ATTEMPTS else None
        applied = await mail_job.fail(job.id, attempt, failed.code, retry_at=retry_at)
    except Exception as error:
        retry_at = None if isinstance(error, LookupError) or attempt >= _MAX_ATTEMPTS else _retry_at(now, attempt)
        applied = await mail_job.fail(job.id, attempt, type(error).__name__, retry_at=retry_at)
    else:
        applied = await mail_job.finish(job.id, attempt)
        if applied and job.kind == "sync" and on_synced is not None:
            on_synced(payload["account_id"])
    if not applied:
        _logger.warning("Job claim was lost before completion")
    return applied


async def enqueue_due_syncs(now: datetime, *, older_than_minutes: float | None, skip_auth_expired: bool) -> list[str]:
    queued = []
    for account in await mail_account.list_accounts():
        if not account.is_active:
            continue
        state = await mail_sync_state.get_state(account.id)
        if state and skip_auth_expired and state.last_error == "auth_expired":
            continue
        if older_than_minutes is not None and state and state.last_sync_at and state.last_sync_at >= now - timedelta(minutes=older_than_minutes):
            continue
        if await enqueue_sync(account.id):
            queued.append(account.id)
    return queued


def poll_due(now: datetime, last_poll: datetime | None, interval_minutes: int) -> bool:
    return interval_minutes > 0 and (last_poll is None or now - last_poll >= timedelta(minutes=interval_minutes))


async def worker_loop(
    stop: asyncio.Event, *, clock: Callable[[], datetime] | None = None,
    wait: Callable[[asyncio.Event, float], Awaitable[None]] | None = None,
) -> None:
    pending: dict[str, None] = {}
    positions: dict[str, str] = {}
    precheck: asyncio.Task | None = None
    idle = False

    def synced(account_id: str) -> None:
        pending[account_id] = None

    async def precheck_account(account_id: str) -> None:
        try:
            position = await newsletters.precheck_sender_originals(
                account_id, may_fetch=lambda: idle and not stop.is_set(), after_sender=positions.get(account_id, ""),
            )
            if position:
                positions[account_id] = position
            else:
                positions.pop(account_id, None)
        except Exception as error:
            _logger.warning("unsubscribe_precheck_failed provider=%s error=%s",
                            await newsletters.account_provider_kind(account_id), type(error).__name__)

    def start_precheck() -> None:
        nonlocal precheck, idle
        idle = True
        if pending and not stop.is_set() and (precheck is None or precheck.done()):
            account_id = next(iter(pending))
            del pending[account_id]
            precheck = asyncio.create_task(precheck_account(account_id))

    def busy() -> None:
        nonlocal idle
        idle = False

    try:
        await _worker_loop(stop, clock=clock, wait=wait, on_synced=synced, on_idle=start_precheck, on_busy=busy)
    finally:
        if precheck is not None:
            precheck.cancel()
            await asyncio.gather(precheck, return_exceptions=True)


async def _worker_loop(
    stop: asyncio.Event, *, clock: Callable[[], datetime] | None,
    wait: Callable[[asyncio.Event, float], Awaitable[None]] | None,
    on_synced: Callable[[str], None], on_idle: Callable[[], None], on_busy: Callable[[], None],
) -> None:
    clock = clock or (lambda: datetime.now(timezone.utc))
    wait = wait or _wait_for_stop
    last_poll = None
    last_calendar_poll = None
    last_filing_cleanup = None
    last_expiry_check = None
    last_task_summary_check = None
    while not stop.is_set():
        on_busy()
        now = clock()
        if poll_due(now, last_filing_cleanup, 60):
            last_filing_cleanup = now
            try:
                from db.accessors import mail_filing_usage
                await mail_filing_usage.cleanup(now)
            except Exception:
                _logger.warning("Filing history cleanup failed")
            try:
                from api import notifications
                await notifications.cleanup(now)
            except Exception:
                _logger.warning("Notification cleanup failed")
        if poll_due(now, last_expiry_check, 1):
            last_expiry_check = now
            try:
                # Every minute and for every account, so an expiry no sync reported (a mail
                # action) and a notification whose write failed are both stored by a later tick.
                from api.mail import expiry
                await expiry.reconcile()
            except Exception:
                _logger.warning("Expiry notification check failed")
        if poll_due(now, last_task_summary_check, 1):
            last_task_summary_check = now
            # Stores the day's summary once and never raises; every minute, so a write that failed
            # and a worker that was down at the summary hour are both made up for by a later tick.
            await triggers.notify_due_tasks(now=now)
            # Decides new deliveries no open insight job will decide (its notification step failed
            # for good, or the job died) and queues that job again for those that still wait for
            # their summary; never raises.
            await triggers.reconcile_important_mail(now=now)
        if poll_due(now, last_calendar_poll, 1):
            last_calendar_poll = now
            try:
                from api.calendar.feed_jobs import enqueue_due
                await enqueue_due(now)
            except Exception:
                _logger.warning("Calendar scheduling failed")
        interval = mail_env.mail_sync_interval_minutes
        if poll_due(now, last_poll, interval):
            last_poll = now
            try:
                await enqueue_due_syncs(now, older_than_minutes=interval / 2, skip_auth_expired=True)
            except Exception:
                pass  # Retry on the next tick without exposing provider data.
        try:
            if await run_once(summaries=False, on_synced=on_synced):
                continue
        except Exception:
            pass  # Database failures must not terminate the worker.
        else:
            on_idle()
        await wait(stop, max(0.01, mail_env.mail_worker_poll_seconds))


async def summary_loop(stop: asyncio.Event) -> None:
    """Keep polling for summaries while the single classification batch is in flight."""
    classifier = classification.ClassificationBatch()
    next_batch = datetime.min.replace(tzinfo=UTC)
    batch: asyncio.Task | None = None

    async def classify_idle_mail() -> None:
        nonlocal next_batch
        try:
            await classifier.run(stop)
        except Exception as error:
            _logger.warning("Mail classification batch failed (%s)", type(error).__name__)
        next_batch = datetime.now(UTC) + classification.BATCH_INTERVAL

    # A normal stop drains started requests. Cancelling the worker cancels and joins the batch.
    async with asyncio.TaskGroup() as tasks:
        while not stop.is_set():
            try:
                if await run_once(summaries=True):
                    continue
            except Exception as error:
                _logger.warning("Summary worker failed (%s)", type(error).__name__)
            else:
                if (classification.classification_env.mail_classification_enabled
                        and not stop.is_set() and (batch is None or batch.done())
                        and datetime.now(UTC) >= next_batch):
                    batch = tasks.create_task(classify_idle_mail())
            await _wait_for_stop(stop, max(0.01, mail_env.mail_worker_poll_seconds))


async def _wait_for_stop(stop: asyncio.Event, timeout: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=timeout)
    except TimeoutError:
        pass
