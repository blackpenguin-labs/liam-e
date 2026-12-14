"""#305: self-hosted, the calendar view shows Google sources only of the signed-in account."""

from unittest.mock import AsyncMock

import pytest

from api.calendar import google_oauth, visibility
from api.calendar.google import GoogleError
from api.calendar.seed_ids import SEED_CALENDAR_IDS
from env.deployment import env as deployment_env


async def test_studio_keeps_its_view_unscoped(monkeypatch):
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    identity = AsyncMock()
    monkeypatch.setattr(google_oauth, "identity", identity)
    assert await visibility.google_scope() == {}
    identity.assert_not_awaited()


@pytest.mark.parametrize(("identity", "expected"), [
    (AsyncMock(return_value="google_calendar#signed-in"), "google_calendar#signed-in"),
    (AsyncMock(side_effect=GoogleError("reconnect_required")), None),
    (AsyncMock(side_effect=GoogleError("connectors_unavailable")), None),
])
async def test_selfhosted_scopes_google_sources_to_the_sign_in(monkeypatch, identity, expected):
    monkeypatch.setattr(deployment_env, "deployment_profile", "selfhosted")
    monkeypatch.setattr(google_oauth, "identity", identity)
    assert await visibility.google_scope() == {"google_ref": expected, "always": SEED_CALENDAR_IDS}
