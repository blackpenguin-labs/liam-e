"""The two notifications that report what the app already knows: important mail and due tasks.

Both read stored data only: ``mail_insight`` rows and task schedules. Neither calls a model. Each
kind is off until the owner turns it on (``notification_settings``). A kind that is off stores
nothing. An entry belongs to the activation that stored it: push delivery reads the switch behind
the entry's kind (:data:`SWITCHES`) and drops what was stored before the kind was last turned on,
so turning a kind off and on again neither sends what was queued before nor counts older entries.

**Important mail.** A sync marks the mail it stores for the first time as a new delivery
(``mail_message.important_candidate_at``, the provider's delivery time) in its own transaction,
while the kind is on and only for mail delivered after that moment and after the account was added.
The delivery time alone separates old from new, so the old mail of a first import marks nothing and
what arrived since the account was added is marked. Mail that returns from the archive or the trash
is no delivery and is not marked. The marker, the batch that names the sync run and the insight job
commit with the mail, so the per-message state is the only record of what is still to report: no
job payload carries IDs. :func:`notify_important_mail` decides those candidates for one account:
what is still unread inbox mail outside app folders and important as the Important filter defines it
(flagged by the provider, or a stored insight with a deadline or a reply request) is counted in one
entry per account and sync run, stored once none of that run's candidates waits for its summary any
more. So two syncs never share an entry and one sync is never split, however the insight job
batches its work. Deciding a mail empties its marker in the transaction that stores the entry, so
every new delivery is reported at most once, whatever is retried, and mail that was read and marked
unread again is never looked at twice. A candidate without an insight waits, for at most
``INSIGHT_PATIENCE`` after the first step that found it so; the insight job stays open and asks the
model again meanwhile. The function raises when the store failed: the insight job that called it
fails and is tried again, and :func:`reconcile_important_mail`, which the worker repeats every
minute, decides what no open insight job is going to decide and queues that job again for what
still waits.

**Due tasks** (:func:`notify_due_tasks`) is an idempotent check the worker repeats every minute.
From ``SUMMARY_HOUR`` o'clock on the owner's local clock it stores one summary of the open tasks due
by the end of that local day (:mod:`api.tasks.due`). The dedupe key is the local date, so the day is
reported once whatever the clock does around a daylight saving change, and a failed write is
retried by the next check. A day without open tasks due stores nothing; a task that falls due later
that day is reported by the next check. The first summary is the one of the local day after the
kind was turned on, as the switch says.
"""

import hashlib
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db.accessors import mail_account, mail_job, mail_message, notification, notification_settings
from db.accessors.mail_message import ImportantReport
from db.models._common import utcnow
from env.mail import env as mail_env

from api.mail.seed_ids import is_seed_account
from api.notifications import entry
from api.tasks import due

_LOG = logging.getLogger(__name__)

IMPORTANT_MAIL = "important_mail"
DUE_TASKS = "due_tasks"
# The switch behind each kind the owner can turn off: the ``notification_settings`` column with the
# moment the kind was last turned on. Every other kind is always delivered.
SWITCHES = {IMPORTANT_MAIL: "important_mail_since", DUE_TASKS: "due_tasks_since"}
# The local time of day from which the task summary of that day is stored.
SUMMARY_HOUR = 8
# How long a new delivery waits for its summary, counted from the first notification step that
# found none. The insight job asks the model again meanwhile; after that the mail is ruled out, so
# one mail no model run can summarize never holds back the entry of its sync run for longer.
INSIGHT_PATIENCE = timedelta(hours=1)


def mail_target(account_id: str) -> str:
    """The inbox filtered to this account's unread important mail."""
    return f"/mail?account=%5B%22{account_id}%22%5D&unread=true&important=true"


def zone_of(name: str | None) -> ZoneInfo | None:
    """The IANA zone, or ``None`` when none is stored or the name is unknown to this system."""
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


async def kind_on(kind: str) -> bool:
    """Whether entries of this kind may still be announced: its switch is on, or it has none."""
    field = SWITCHES.get(kind)
    return field is None or getattr(await notification_settings.get(), field) is not None


def _mail_entry(account_id: str, message_ids: list[str]) -> notification.Entry:
    # Each mail is decided once, so two entries never count the same set: the set is the key.
    digest = hashlib.sha256("\n".join(message_ids).encode()).hexdigest()[:20]
    return entry(IMPORTANT_MAIL, {"account_id": account_id, "count": len(message_ids)}, mail_target(account_id),
                 f"{IMPORTANT_MAIL}:{account_id}:{digest}")


async def notify_important_mail(account_id: str, *, now: datetime | None = None) -> ImportantReport:
    """Decide this account's new deliveries and store one entry per finished sync run.

    Raises when reading or storing failed. Nothing is lost then: the candidates keep their marker,
    and the caller tries again.
    """
    stamp = now or utcnow()
    if is_seed_account(account_id):
        return ImportantReport()
    account = await mail_account.get_account(account_id)
    if account is None or not account.is_active:
        return ImportantReport()
    # Without background insights no summary is going to come: nothing waits past the next step.
    patience = INSIGHT_PATIENCE if mail_env.mail_insight_batch_limit > 0 else timedelta(0)
    return await mail_message.settle_important_candidates(
        account_id, not_before=account.created_at, patience=patience,
        entry_of=lambda message_ids: _mail_entry(account_id, message_ids), now=stamp)


async def reconcile_important_mail(*, now: datetime | None = None) -> int:
    """Decide the candidates no insight job is going to decide; the number of entries stored.

    The worker repeats it every minute, so a notification step that failed for good, or a job that
    died before it, is made up for. An account with an open insight job is left to that job. Where
    candidates still wait for their summary and no job is open (it failed for good, or was lost),
    the job is queued again. Never raises.
    """
    stored = 0
    try:
        # While the kind is off nothing is decided: what waits is dropped once it is turned on again.
        if not await kind_on(IMPORTANT_MAIL):
            return 0
        accounts = await mail_message.important_candidate_accounts()
    except Exception as error:  # noqa: BLE001 — the next check tries again
        _LOG.warning("notification=failed kind=%s cause=%s", IMPORTANT_MAIL, type(error).__name__)
        return 0
    for account_id in accounts:
        try:
            if await mail_job.has_open(f"insights:{account_id}"):
                continue
            report = await notify_important_mail(account_id, now=now)
            stored += report.stored
            if report.waiting > 0:
                await mail_job.enqueue_insights(account_id)
        except Exception as error:  # noqa: BLE001 — one account must not hold up the others
            _LOG.warning("notification=failed kind=%s cause=%s", IMPORTANT_MAIL, type(error).__name__)
    return stored


def local_day(now: datetime, zone: ZoneInfo) -> date | None:
    """The owner's local date once the summary hour has come, else ``None``."""
    local = now.astimezone(zone)
    # Wall-clock comparison: a daylight saving change moves the instant, never the hour that counts.
    return local.date() if local.time() >= time(SUMMARY_HOUR) else None


async def notify_due_tasks(*, now: datetime | None = None) -> bool:
    """Store today's task summary once the local summary hour has come; ``True`` when one was stored.

    Never raises: the worker repeats it every minute.
    """
    stamp = now or utcnow()
    try:
        settings = await notification_settings.get()
        zone = zone_of(settings.timezone)
        since = settings.due_tasks_since
        if since is None or zone is None:
            return False
        day = local_day(stamp, zone)
        # The switch promises the first summary for the next day, also when it is turned on before the hour.
        if day is None or day <= since.astimezone(zone).date():
            return False
        key = f"{DUE_TASKS}:{day.isoformat()}"
        if await notification.has_key(key):
            return False
        count = await due.count_open_due(day=day, zone=zone)
        if count == 0:
            return False
        return await notification_settings.store_due_summary(
            entry(DUE_TASKS, {"count": count, "date": day.isoformat()}, "/tasks", key),
            expected_since=since, now=stamp)
    except Exception as error:  # noqa: BLE001 — the next check tries again
        _LOG.warning("notification=failed kind=%s cause=%s", DUE_TASKS, type(error).__name__)
        return False
