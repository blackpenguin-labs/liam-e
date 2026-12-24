"""The two notifications that report what the app already knows: important mail and due tasks.

Both read stored data only: ``mail_insight`` rows and task occurrences. Neither calls a model. Each
kind is off until the owner turns it on (``notification_settings``), and a kind that is off stores
nothing and marks nothing.

**Important mail** (:func:`notify_important_mail`) runs after an insight job for one account. It
counts unread inbox mail whose stored insight names a deadline or asks for a reply, and stores one
notification for the account and the run, not one per mail. It never counts mail from a seed
account, mail a connector has not verified, mail delivered before the owner turned the kind on, or
mail delivered before the account was connected, so a first sync or a new account reports nothing
old. The counted mail is marked (``mail_message.important_notified_at``) and the dedupe key names
exactly that set, so a repeated sync or a retried job stores no second entry.

**Due tasks** (:func:`notify_due_tasks`) is an idempotent check the worker repeats every minute.
From ``SUMMARY_HOUR`` o'clock on the owner's local clock it stores one summary of the open tasks due
that local day or earlier. The dedupe key is the local date, so the day is reported once whatever
the clock does around a daylight saving change, and a failed write is retried by the next check. A
day without open tasks due stores nothing; a task that falls due later that day is reported by the
next check. A kind turned on after the hour of a day starts with the next day.
"""

import hashlib
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db.accessors import mail_account, mail_message, notification, notification_settings, task_occurrence
from db.models._common import utcnow

from api.mail.seed_ids import is_seed_account
from api.notifications import notify

_LOG = logging.getLogger(__name__)

IMPORTANT_MAIL = "important_mail"
DUE_TASKS = "due_tasks"
# The local time of day from which the task summary of that day is stored.
SUMMARY_HOUR = 8
_TASK_SCOPE = "app"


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


async def notify_important_mail(account_id: str, *, now: datetime | None = None) -> bool:
    """Store the notification for this account's new important mail; ``True`` when one was stored.

    Never raises: it runs after a job whose own work succeeded.
    """
    stamp = now or utcnow()
    stored = False
    try:
        since = (await notification_settings.get()).important_mail_since
        if since is None or is_seed_account(account_id):
            return False
        account = await mail_account.get_account(account_id)
        if account is None or not account.is_active:
            return False
        ids = await mail_message.important_unnotified(account_id, since=max(since, account.created_at))
        if not ids:
            return False
        digest = hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()[:20]
        key = f"{IMPORTANT_MAIL}:{account_id}:{digest}"
        stored = await notify(IMPORTANT_MAIL, {"account_id": account_id, "count": len(ids)}, mail_target(account_id), key)
        # A key that exists already reported exactly this set (a retried job): only the marker is missing.
        if stored or await notification.has_key(key):
            await mail_message.mark_important_notified(ids, stamp)
        return stored
    except Exception as error:  # noqa: BLE001 — a notification must never fail the job that triggered it
        # A stored entry stays stored when only the marker failed: the next run, with the same key, writes it.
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
        if settings.due_tasks_since is None or zone is None:
            return False
        day = local_day(stamp, zone)
        if day is None:
            return False
        slot = datetime.combine(day, time(SUMMARY_HOUR), zone)
        if settings.due_tasks_since > slot:
            return False
        count = await task_occurrence.count_open_due(scope=_TASK_SCOPE, before_local=(day + timedelta(days=1)).isoformat())
        if count == 0:
            return False
        return await notify(DUE_TASKS, {"count": count, "date": day.isoformat()}, "/tasks", f"{DUE_TASKS}:{day.isoformat()}")
    except Exception as error:  # noqa: BLE001 — the next check tries again
        _LOG.warning("notification=failed kind=%s cause=%s", DUE_TASKS, type(error).__name__)
        return False
