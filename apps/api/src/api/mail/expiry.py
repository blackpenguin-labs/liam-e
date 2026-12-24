"""The one place that decides an account's sign-in expired, and that it recovered.

Every path that records ``auth_expired`` in the sync state goes through :func:`fail_poll` (a poll
that failed with that code) or :func:`invalidate_connector` (a lost connector mailbox proof, which
a sync *and* a connector mail action can hit). Every path that ends the expiry goes through
:func:`recovered`: a successful sync, a stored new credential, a removed account. Each notifies
the owner once per expiry through :mod:`api.notifications`; nothing else calls those functions or
the two accessors, and ``tests/test_notifications.py`` checks that.
"""

from db.accessors import chat_settings, mail_sync_state
from db.models.mail_sync_state import MailSyncState

from api import notifications

AUTH_EXPIRED = "auth_expired"


async def fail_poll(account_id: str, previous: MailSyncState, code: str) -> bool:
    """Publish a failed poll; ``True`` when this poll was still current and its error is stored.

    A poll that was superseded notifies nothing: whoever superseded it records the state itself.
    """
    published = await mail_sync_state.fail_poll(account_id, previous, code)
    if published and code == AUTH_EXPIRED:
        await notifications.notify_account_auth_expired(account_id)
    return published


async def invalidate_connector(account_id: str, generation: int | None = None, *, observed: MailSyncState | None = None) -> bool:
    """Withdraw a connector account whose mailbox proof is lost; ``True`` when ``auth_expired`` was recorded.

    The accessor answers ``False`` when a newer proof superseded the observation, which is no expiry.
    """
    recorded = await chat_settings.invalidate_connector(account_id, generation, observed=observed)
    if recorded:
        await notifications.notify_account_auth_expired(account_id)
    return recorded


async def recovered(account_id: str) -> None:
    """The account signed in again or was removed: its next ``auth_expired`` is a new entry."""
    await notifications.account_recovered(account_id)
