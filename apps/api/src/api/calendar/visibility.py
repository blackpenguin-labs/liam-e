"""Which Google calendars the calendar view shows when self-hosted (#305).

Chat already leaves out calendars whose access is blocked. The browser view filters only on
``is_active``, so after the owner removes the own Google sign-in it would keep showing the cached
events of that account. Self-hosted, a Google source is shown only while its ``connection_ref``
is the signed-in account's; Studio keeps its connector-based view unchanged.
"""

from api.calendar import google_oauth
from api.calendar.google import GoogleError
from api.calendar.seed_ids import SEED_CALENDAR_IDS
from api.owner_access import selfhosted


async def google_scope() -> dict:
    """Keyword arguments for the visible-occurrence accessors; empty outside the self-hosted profile."""
    if not selfhosted():
        return {}
    try:
        ref = await google_oauth.identity()
    except GoogleError:
        # No usable sign-in (removed, revoked, or no client configured): no Google calendar is shown.
        ref = None
    return {"google_ref": ref, "always": SEED_CALENDAR_IDS}
