"""In-app notifications: the one producer function and the text-free rendering of an entry.

Every producer calls :func:`notify`. It never raises: a failure while storing an entry must not
fail the job or request that produced it, so it is logged by cause class only and reported as
``False``. Stored parameters hold IDs and counts, never mail text; :func:`subject_of` reads the
current data when the list is built, so an entry about a removed mail or account stays neutral
(``None``) instead of keeping a copy of the text. The web app renders the sentence from the entry
kind and the subject in the German or English catalogue.
"""

import logging
from datetime import datetime
from typing import Any

from db.accessors import mail_account, notification

_LOG = logging.getLogger(__name__)

ACCOUNT_AUTH_EXPIRED = "account_auth_expired"
# A target is an in-app path the entry opens; anything else would leave the app.
_MAX_TARGET = 200


def _valid_target(target: str) -> bool:
    return 0 < len(target) <= _MAX_TARGET and target.startswith("/") and not target.startswith("//") and "\\" not in target


async def notify(kind: str, params: dict[str, Any], target: str, dedupe_key: str) -> bool:
    """Store one notification once per ``dedupe_key``; ``True`` only when a new entry was written."""
    if not kind or not dedupe_key or not _valid_target(target):
        _LOG.warning("notification=refused reason=invalid")
        return False
    try:
        return await notification.create(kind, params, target, dedupe_key) is not None
    except Exception as error:  # noqa: BLE001 — a notification must never fail its producer
        _LOG.warning("notification=failed cause=%s", type(error).__name__)
        return False


# Keys that stand for an event that is still going on: the entry is the only record of it, so the
# retention cleanup keeps it until :func:`account_recovered` releases the key.
_HELD_PREFIXES = (f"{ACCOUNT_AUTH_EXPIRED}:",)


async def cleanup(now: datetime | None = None) -> int:
    """Remove old read entries, except those that still hold the dedupe of an ongoing expiry."""
    return await notification.cleanup(now, held_prefixes=_HELD_PREFIXES)


def _auth_expired_key(account_id: str) -> str:
    return f"{ACCOUNT_AUTH_EXPIRED}:{account_id}"


async def notify_account_auth_expired(account_id: str) -> bool:
    """Tell the owner that an account needs a new sign-in, once until the account recovers.

    The key is the account alone, so the unique key keeps one entry for the whole expiry, whatever
    error a later poll reports in between. :func:`account_recovered` ends that expiry.
    """
    return await notify(ACCOUNT_AUTH_EXPIRED, {"account_id": account_id}, "/accounts", _auth_expired_key(account_id))


async def account_recovered(account_id: str) -> None:
    """A successful sync or a reconnect ended the expiry: the next ``auth_expired`` is a new entry.

    Never raises, like :func:`notify`. The old entry keeps its place in the list.
    """
    try:
        await notification.release(_auth_expired_key(account_id))
    except Exception as error:  # noqa: BLE001 — a notification must never fail its producer
        _LOG.warning("notification=release_failed cause=%s", type(error).__name__)


async def subject_of(row: Any) -> str | None:
    """The current name of what an entry is about, or ``None`` once that is gone or unknown."""
    if row.kind == ACCOUNT_AUTH_EXPIRED:
        account_id = (row.params_json or {}).get("account_id")
        account = await mail_account.get_account(account_id) if isinstance(account_id, str) else None
        if account is None:
            return None
        return account.display_name or account.email_address or None
    return None
