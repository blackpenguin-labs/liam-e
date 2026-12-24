"""The notification about an account whose sign-in expired: one idempotent reconcile owns it.

:func:`reconcile` reads the stored state and stores what is missing. Nothing that records
``auth_expired`` (a failed poll, a lost connector mailbox proof during a sync or a mail action)
has to call it: the worker runs it every minute for every account, also for one that expired long
ago, so a notification whose write failed is written by a later run. A sync calls it once at its
end only to be early.

The dedupe key carries the account and its ``auth_epoch``, the number of its sign-in episode
(``db.models.mail_sync_state``). The database advances that number in the commit that proves the
sign-in works again, a published successful sync or a new sign-in of the owner, and never on an
error. Every ``auth_expired`` of one episode therefore maps to one key and one notification,
whatever other error is stored in between; the first one after a recovery maps to a new key. No
key is ever released, so nothing can be lost between a recovery and the next expiry.

Whether an episode expired is a stored fact of its own (``sign_in_expired``), set with the
``auth_expired`` that opened it and cleared only with the episode. A retry that times out replaces
the stored error, not that fact, so an expiry whose notification is still missing stays covered.
"""

import logging

from db.accessors import mail_sync_state

from api import notifications

_LOG = logging.getLogger(__name__)


def dedupe_key(account_id: str, auth_epoch: int) -> str:
    return f"{notifications.ACCOUNT_AUTH_EXPIRED}:{account_id}:{auth_epoch}"


async def reconcile(account_id: str | None = None) -> int:
    """Store the missing notification of each account whose current episode expired; the number stored.

    Covers one account or all of them. Safe to repeat and to run concurrently: the unique key
    stores one row. Never raises, so the sync or worker tick that calls it cannot fail on it.
    """
    try:
        expired = await mail_sync_state.sign_in_epochs(expired_only=True, account_id=account_id)
    except Exception as error:  # noqa: BLE001 — a notification must never fail its producer
        _LOG.warning("expiry_reconcile=failed cause=%s", type(error).__name__)
        return 0
    stored = 0
    for account, epoch in expired.items():
        stored += await notifications.notify(notifications.ACCOUNT_AUTH_EXPIRED, {"account_id": account}, "/accounts", dedupe_key(account, epoch))
    return stored


async def held_keys() -> set[str]:
    """The key of every account's current episode, which the retention cleanup must keep.

    A read notification of an expiry that is still going on is the only record that it was
    reported. An episode that has ended, or an account that is gone, no longer appears here.
    """
    return {dedupe_key(account, epoch) for account, epoch in (await mail_sync_state.sign_in_epochs()).items()}
