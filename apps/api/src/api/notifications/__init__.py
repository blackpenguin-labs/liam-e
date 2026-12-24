"""In-app notifications: the one producer function and the text-free rendering of an entry.

Every producer calls :func:`notify`. It never raises: a failure while storing an entry must not
fail the job or request that produced it, so it is logged by cause class only and reported as
``False``. Stored parameters hold IDs and counts, never mail text; :func:`subject_of` reads the
current data when the list is built, so an entry about a removed mail or account stays neutral
(``None``) instead of keeping a copy of the text. The web app renders the sentence from the entry
kind and the subject in the German or English catalogue.
"""

import logging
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


async def notify_account_auth_expired(account_id: str, *, episode: str) -> bool:
    """Tell the owner that an account needs a new sign-in; ``episode`` separates one expiry from the next."""
    return await notify(ACCOUNT_AUTH_EXPIRED, {"account_id": account_id}, "/accounts",
                        f"{ACCOUNT_AUTH_EXPIRED}:{account_id}:{episode}")


async def subject_of(row: Any) -> str | None:
    """The current name of what an entry is about, or ``None`` once that is gone or unknown."""
    if row.kind == ACCOUNT_AUTH_EXPIRED:
        account_id = (row.params_json or {}).get("account_id")
        account = await mail_account.get_account(account_id) if isinstance(account_id, str) else None
        if account is None:
            return None
        return account.display_name or account.email_address or None
    return None
