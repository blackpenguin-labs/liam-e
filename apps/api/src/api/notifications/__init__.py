"""In-app notifications: the one producer function and the text-free rendering of an entry.

Every producer calls :func:`notify`. It never raises: a failure while storing an entry must not
fail the job or request that produced it, so it is logged by cause class only and reported as
``False``. A producer that must not lose an entry to such a failure calls again later with the
same key, as ``api.mail.expiry`` does, or builds it with :func:`entry` and stores it in the
transaction of its own change, as the routine lane does. Stored parameters hold IDs and counts,
never mail text;
:func:`subjects_of` reads the current data when the list is built, so an entry about a removed
mail or account stays neutral (``None``) instead of keeping a copy of the text. The web app
renders the sentence from the entry kind and the subject in the German or English catalogue.
When Web Push is set up (:mod:`api.notifications.push`), a newly stored entry is committed
together with the job that announces it on the owner's devices; a repeated event stores neither.
"""

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from db.accessors import mail_account, notification, routine

_LOG = logging.getLogger(__name__)

ACCOUNT_AUTH_EXPIRED = "account_auth_expired"
# Kinds that are about one account; their subject is the account's current name.
ACCOUNT_KINDS = frozenset({ACCOUNT_AUTH_EXPIRED, "important_mail"})
# A routine run ended (#304); the entry opens the run's conversation and is about the routine.
ROUTINE_RUN_DONE = "routine_run_done"
ROUTINE_RUN_FAILED = "routine_run_failed"
_ROUTINE_KINDS = frozenset({ROUTINE_RUN_DONE, ROUTINE_RUN_FAILED})
# A target is an in-app path the entry opens; anything else would leave the app.
_MAX_TARGET = 200


def count_of(row: Any) -> int | None:
    """The number an entry reports (mails or tasks), or ``None`` for a kind without one."""
    value = (row.params_json or {}).get("count")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _valid_target(target: str) -> bool:
    return 0 < len(target) <= _MAX_TARGET and target.startswith("/") and not target.startswith("//") and "\\" not in target


async def notify(kind: str, params: dict[str, Any], target: str, dedupe_key: str) -> bool:
    """Store one notification once per ``dedupe_key``; ``True`` only when a new entry was written."""
    if not kind or not dedupe_key or not _valid_target(target):
        _LOG.warning("notification=refused reason=invalid")
        return False
    try:
        from api.notifications import push

        # The entry and its push job are one transaction: nothing has to queue the job afterwards.
        row = await notification.create(kind, params, target, dedupe_key, job_kind=push.job_kind())
    except Exception as error:  # noqa: BLE001 — a notification must never fail its producer
        _LOG.warning("notification=failed cause=%s", type(error).__name__)
        return False
    return row is not None


def entry(kind: str, params: dict[str, Any], target: str, dedupe_key: str) -> notification.Entry:
    """The entry for a producer whose accessor stores it in the transaction of the change it reports.

    Unlike :func:`notify`, nothing is written here: the producer's change and its entry commit or
    fail together, so the producer retries both. An invalid entry is a programming error.
    """
    if not kind or not dedupe_key or not _valid_target(target):
        raise ValueError("Invalid notification")
    from api.notifications import push

    return notification.Entry(kind, params, target, dedupe_key, push.job_kind())


async def cleanup(now: datetime | None = None) -> int:
    """Remove entries past retention, except the rows that guard an event that is still going on.

    The producers name those rows. If one of them cannot answer, this raises before anything is
    removed, and the worker tries again at its next cleanup.
    """
    from api.mail import expiry

    return await notification.cleanup(now, keep_keys=await expiry.held_keys())


async def subjects_of(rows: Sequence[Any]) -> dict[str, str | None]:
    """By entry ID, the current name of what each entry is about; ``None`` once that is gone or unknown."""
    wanted = {row.id: (row.params_json or {}).get("account_id") for row in rows if row.kind in ACCOUNT_KINDS}
    accounts = {account.id: account for account in await mail_account.list_accounts()} if wanted else {}
    subjects: dict[str, str | None] = {row.id: None for row in rows}
    for row_id, account_id in wanted.items():
        account = accounts.get(account_id) if isinstance(account_id, str) else None
        if account is not None:
            subjects[row_id] = account.display_name or account.email_address or None
    about = {row.id: (row.params_json or {}).get("routine_id") for row in rows if row.kind in _ROUTINE_KINDS}
    names = {item.id: item.name for item in await routine.list_routines()} if about else {}
    for row_id, routine_id in about.items():
        subjects[row_id] = (names.get(routine_id) if isinstance(routine_id, str) else None) or None
    return subjects
