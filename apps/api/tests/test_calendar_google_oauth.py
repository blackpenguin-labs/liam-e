"""Self-hosted Google Calendar over the owner's own OAuth grant (#259), against a fake Google."""

import json
import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from api.calendar import google, google_oauth, google_write
from cryptography.fernet import Fernet
from db.models.google_calendar_connection import GoogleCalendarConnection
from env.deployment import env as deployment_env
from env.mail import env as mail_env

API = google_oauth.API
ORIGIN = "https://liam.example.org"


@pytest.fixture
def row():
    return GoogleCalendarConnection()


@pytest.fixture(autouse=True)
def configured(monkeypatch, row):
    monkeypatch.setattr(deployment_env, "deployment_profile", "selfhosted")
    monkeypatch.setattr(mail_env, "mail_oauth_google_client_id", "test-only-client")
    monkeypatch.setattr(mail_env, "mail_oauth_google_client_secret", "test-only-secret")
    monkeypatch.setattr(mail_env, "mail_token_encryption_key", Fernet.generate_key().decode())

    class Session:
        commits = 0

        async def commit(self):
            Session.commits += 1

    @asynccontextmanager
    async def session():
        yield Session()

    async def get(_session, *, lock=False):
        return row

    async def stop_sources(_session, provider, ref, *, now, code, other_than=None):
        Session.stopped.append((provider, ref, code) if other_than is None else (provider, "other_than", other_than))
        return []

    Session.stopped = []
    monkeypatch.setattr(google_oauth, "get_session_maker", lambda: session)
    monkeypatch.setattr(google_oauth.store, "get", get)
    monkeypatch.setattr(google_oauth.calendar_feed_sync, "stop_sources", stop_sources)
    return Session


def grant(row, *, expires=None, access="test-only-access", subject="subject-1"):
    row.subject = subject
    row.encrypted_grant = google_oauth._seal(asdict(google_oauth.Grant(
        access, "test-only-refresh", expires or datetime.now(UTC).timestamp() + 3600)))


def token_route(access="test-only-renewed", **extra):
    return respx.post(google_oauth.TOKEN).mock(return_value=httpx.Response(200, json={
        "access_token": access, "expires_in": 3600,
        "scope": f"openid {google_oauth.READ_SCOPE} {google_oauth.EVENTS_SCOPE}", **extra}))


def test_only_selfhosted_and_configured_is_available(monkeypatch):
    assert google_oauth.available()
    monkeypatch.setattr(mail_env, "mail_oauth_google_client_secret", None)
    assert not google_oauth.available()
    monkeypatch.setattr(mail_env, "mail_oauth_google_client_secret", "test-only-secret")
    monkeypatch.setattr(mail_env, "mail_token_encryption_key", "not-a-fernet-key")
    assert not google_oauth.available()
    monkeypatch.setattr(mail_env, "mail_token_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    assert not google_oauth.available()


@respx.mock
async def test_list_events_reads_expanded_instances_in_the_connector_shape(row):
    grant(row)
    route = respx.get(f"{API}/calendars/team%40example.org/events").mock(return_value=httpx.Response(200, json={
        "kind": "calendar#events", "summary": "Team", "timeZone": "Europe/Berlin", "accessRole": "owner", "nextPageToken": "n2",
        "items": [{"id": "e1", "summary": "Standup"}]}))
    page = await google.live_call("list_events", {
        "calendarId": "team@example.org", "startTime": "2026-12-01T00:00:00+00:00",
        "endTime": "2026-12-02T00:00:00+00:00", "pageSize": 9999, "pageToken": "n1"})
    assert page == {"events": [{"id": "e1", "summary": "Standup"}], "summary": "Team", "timeZone": "Europe/Berlin",
                    "accessRole": "owner", "nextPageToken": "n2"}
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer test-only-access"
    assert dict(request.url.params) == {"timeMin": "2026-12-01T00:00:00+00:00", "timeMax": "2026-12-02T00:00:00+00:00",
                                        "maxResults": "2500", "pageToken": "n1", "singleEvents": "true"}


@respx.mock
async def test_primary_listing_and_calendar_list(row):
    grant(row)
    respx.get(f"{API}/users/me/calendarList").mock(return_value=httpx.Response(200, json={
        "kind": "calendar#calendarList", "items": [{"id": "primary-id", "summary": "Me", "timeZone": "Europe/Berlin"}]}))
    ref, calendars = await google.calendars()
    assert ref.startswith("google_calendar#")
    assert calendars == [{"id": "primary-id", "name": "Me", "timezone": "Europe/Berlin"}]


@respx.mock
async def test_a_refused_access_token_is_renewed_once(row, configured):
    grant(row)
    token_route()
    respx.get(google_oauth.USERINFO).mock(return_value=httpx.Response(200, json={"sub": "subject-1"}))
    route = respx.get(f"{API}/users/me/calendarList").mock(side_effect=[
        httpx.Response(401), httpx.Response(200, json={"kind": "calendar#calendarList"})])
    assert await google.live_call("list_calendars", {}) == {"calendars": [], "nextPageToken": None}
    assert route.calls[1].request.headers["Authorization"] == "Bearer test-only-renewed"
    assert google_oauth.Grant(**google_oauth._unseal(row.encrypted_grant)).access == "test-only-renewed"


@respx.mock
async def test_refusal_of_a_new_token_is_not_a_revoked_grant(row):
    grant(row)
    token_route()
    respx.get(google_oauth.USERINFO).mock(return_value=httpx.Response(200, json={"sub": "subject-1"}))
    respx.get(f"{API}/users/me/calendarList").mock(return_value=httpx.Response(401))
    with pytest.raises(google.GoogleError) as error:
        await google.live_call("list_calendars", {})
    assert error.value.code == "provider_unavailable"
    assert not row.needs_reconnect


@respx.mock
async def test_expired_grant_renews_and_a_revoked_one_asks_for_reconnect(row):
    grant(row, expires=1)
    respx.post(google_oauth.TOKEN).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(google.GoogleError) as error:
        await google.live_call("list_calendars", {})
    assert error.value.code == "reconnect_required"
    assert row.needs_reconnect
    with pytest.raises(google.GoogleError) as again:
        await google.live_call("list_calendars", {})
    assert again.value.code == "reconnect_required"


@respx.mock
async def test_renewal_for_another_google_account_is_refused(row):
    grant(row, expires=1)
    token_route()
    respx.get(google_oauth.USERINFO).mock(return_value=httpx.Response(200, json={"sub": "someone-else"}))
    with pytest.raises(google.GoogleError) as error:
        await google.live_call("list_calendars", {})
    assert error.value.code == "reconnect_required"
    assert row.needs_reconnect


@respx.mock
async def test_unticked_calendar_scope_asks_for_reconnect(row):
    grant(row, expires=1)
    token_route(scope=f"openid {google_oauth.READ_SCOPE}")
    with pytest.raises(google.GoogleError) as error:
        await google.live_call("list_calendars", {})
    assert error.value.code == "reconnect_required"


async def test_without_a_sign_in_reads_ask_for_reconnect():
    with pytest.raises(google.GoogleError) as error:
        await google.live_call("list_calendars", {})
    assert error.value.code == "reconnect_required"


@respx.mock
@pytest.mark.parametrize(("tool", "status", "body", "code"), [
    ("list_events", 403, {"error": {"errors": [{"reason": "forbidden"}]}}, "reconnect_required"),
    ("list_events", 403, {"error": {"errors": [{"reason": "rateLimitExceeded"}]}}, "provider_unavailable"),
    ("list_events", 404, {}, "calendar_unavailable"),
    ("list_calendars", 404, {}, "reconnect_required"),
    ("list_events", 500, {}, "provider_unavailable"),
])
async def test_read_failures_map_like_the_connector(row, tool, status, body, code):
    grant(row)
    respx.get(url__startswith=API).mock(return_value=httpx.Response(status, json=body))
    with pytest.raises(google.GoogleError) as error:
        await google.live_call(tool, {"calendarId": "c1"})
    assert error.value.code == code


@respx.mock
async def test_create_all_day_and_timed_events_without_notifications(row):
    grant(row)
    route = respx.post(f"{API}/calendars/c1/events").mock(
        return_value=httpx.Response(200, json={"id": "new", "updated": "u1"}))
    result = await google_write.call("create_event", {
        "calendarId": "c1", "notificationLevel": "NONE", "summary": "Holiday", "allDay": True,
        "startTime": "2026-12-24T00:00:00Z", "endTime": "2026-12-27T00:00:00Z"})
    assert result.kind == "event" and result.event["id"] == "new"
    request = route.calls.last.request
    assert request.url.params["sendUpdates"] == "none"
    assert json.loads(request.content) == {"summary": "Holiday", "start": {"date": "2026-12-24"}, "end": {"date": "2026-12-27"}}
    await google_write.call("create_event", {
        "calendarId": "c1", "summary": "Call", "timeZone": "Europe/Berlin",
        "startTime": "2026-12-15T10:00:00+01:00", "endTime": "2026-12-15T11:00:00+01:00"})
    assert json.loads(route.calls.last.request.content)["start"] == {
        "dateTime": "2026-12-15T10:00:00+01:00", "timeZone": "Europe/Berlin"}


@respx.mock
async def test_update_patches_and_clears_the_other_date_form(row):
    grant(row)
    route = respx.patch(f"{API}/calendars/c1/events/e%2F1").mock(
        return_value=httpx.Response(200, json={"id": "e/1", "updated": "u2"}))
    result = await google_write.call("update_event", {
        "calendarId": "c1", "eventId": "e/1", "allDay": False, "timeZone": "Europe/Berlin",
        "startTime": "2026-12-15T10:00:00+01:00", "endTime": "2026-12-15T11:00:00+01:00"})
    assert result.kind == "event"
    body = json.loads(route.calls.last.request.content)
    assert body["start"] == {"dateTime": "2026-12-15T10:00:00+01:00", "timeZone": "Europe/Berlin", "date": None}
    await google_write.call("update_event", {"calendarId": "c1", "eventId": "e/1", "location": "Room 2"})
    assert json.loads(route.calls.last.request.content) == {"location": "Room 2"}


@respx.mock
@pytest.mark.parametrize(("status", "kind", "code", "reason"), [
    (204, "event", None, None),
    (410, "failed", 404, "deleted"),
    (404, "failed", 404, "notFound"),
    (403, "failed", 403, "forbidden"),
    (500, "unknown", None, None),
])
async def test_delete_outcomes(row, status, kind, code, reason):
    grant(row)
    body = {"error": {"errors": [{"reason": reason}]}} if status in (403, 404) else None
    respx.delete(f"{API}/calendars/c1/events/e1").mock(return_value=httpx.Response(status, json=body))
    result = await google_write.call("delete_event", {"calendarId": "c1", "eventId": "e1"})
    assert (result.kind, result.status, result.reason) == (kind, code, reason)
    if kind == "event":
        assert result.event == {"id": "e1", "status": "cancelled"}


@respx.mock
async def test_uncertain_delivery_is_unknown_and_a_refused_connection_is_not_sent(row):
    grant(row)
    route = respx.post(f"{API}/calendars/c1/events").mock(side_effect=httpx.ReadTimeout("slow"))
    assert (await google_write.call("create_event", {"calendarId": "c1", "summary": "x"})).kind == "unknown"
    assert route.call_count == 1
    route.mock(side_effect=httpx.ConnectError("refused"))
    assert (await google_write.call("create_event", {"calendarId": "c1", "summary": "x"})).kind == "failed"


async def test_a_write_without_a_sign_in_sends_nothing():
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(url__startswith=API)
        result = await google_write.call("create_event", {"calendarId": "c1", "summary": "x"})
    assert result.kind == "failed"
    assert not route.called


@respx.mock
async def test_get_event_renews_once_and_reports_a_missing_event(row):
    grant(row)
    token_route()
    respx.get(google_oauth.USERINFO).mock(return_value=httpx.Response(200, json={"sub": "subject-1"}))
    respx.get(f"{API}/calendars/c1/events/e1").mock(side_effect=[
        httpx.Response(401), httpx.Response(200, json={"id": "e1", "updated": "u1"})])
    result = await google_write.call("get_event", {"calendarId": "c1", "eventId": "e1"})
    assert result.kind == "event" and result.event["updated"] == "u1"
    respx.get(f"{API}/calendars/c1/events/gone").mock(return_value=httpx.Response(404))
    assert (await google_write.call("get_event", {"calendarId": "c1", "eventId": "gone"})).status == 404


async def test_studio_keeps_the_connector(monkeypatch):
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    calls = []

    async def connector(name, tool, arguments, **_kwargs):
        calls.append((name, tool))
        return json.dumps({"calendars": []})

    from api.mail import connectors
    monkeypatch.setattr(connectors, "_call_tool", connector)
    assert await google.live_call("list_calendars", {}) == {"calendars": []}
    assert calls == [("google_calendar", "list_calendars")]


@respx.mock
async def test_sign_in_binds_one_google_account(row, configured):
    url, pending = await google_oauth.start(ORIGIN, 1)
    query = parse_qs(urlsplit(url).query)
    assert query["redirect_uri"] == [ORIGIN + google_oauth.CALLBACK]
    assert query["scope"] == [google_oauth.SCOPES]
    assert query["code_challenge_method"] == ["S256"] and query["access_type"] == ["offline"]
    assert row.revision == 2
    token = respx.post(google_oauth.TOKEN).mock(return_value=httpx.Response(200, json={
        "access_token": "test-only-access", "refresh_token": "test-only-refresh", "expires_in": 3600}))
    respx.get(google_oauth.USERINFO).mock(return_value=httpx.Response(200, json={"sub": "subject-1"}))
    with pytest.raises(google_oauth.StaleConnection):
        await google_oauth.finish(ORIGIN, code="c", state="wrong", pending=pending)
    await google_oauth.finish(ORIGIN, code="c", state=query["state"][0], pending=pending)
    form = parse_qs(token.calls.last.request.content.decode())
    assert form["code_verifier"] and form["redirect_uri"] == [ORIGIN + google_oauth.CALLBACK]
    assert row.subject == "subject-1" and row.revision == 3
    # Sources of any other identity stop with the sign-in (#309).
    assert configured.stopped == [("google", "other_than", google_oauth._ref("subject-1"))]
    assert "test-only-refresh" not in row.encrypted_grant
    status = await google_oauth.status()
    assert status.connected and not status.needs_reconnect

    _url, pending = await google_oauth.start(ORIGIN, 3)
    state = parse_qs(urlsplit(_url).query)["state"][0]
    respx.get(google_oauth.USERINFO).mock(return_value=httpx.Response(200, json={"sub": "someone-else"}))
    with pytest.raises(google_oauth.WrongAccount):
        await google_oauth.finish(ORIGIN, code="c", state=state, pending=pending)
    assert row.subject == "subject-1"

    with pytest.raises(google_oauth.StaleConnection):
        await google_oauth.disconnect(1)
    out = await google_oauth.disconnect(row.revision)
    assert not out.connected and row.subject is None


@respx.mock
async def test_tokens_and_calendar_ids_stay_out_of_logs(row, caplog):
    grant(row)
    respx.get(url__startswith=API).mock(return_value=httpx.Response(200, json={"kind": "calendar#events", "items": []}))
    with caplog.at_level(logging.DEBUG):
        await google.live_call("list_events", {"calendarId": "private@example.org"})
    assert "test-only-access" not in caplog.text
    assert "private" not in caplog.text


def test_account_routes_need_the_owner(client, monkeypatch):
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    response = client.get("/api/v1/calendar/google-account")
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "google_calendar_owner_required"


def test_unverified_callback_redirects_without_exchanging_a_code(client, monkeypatch):
    from api.owner_access import OwnerVerdict
    from api.routers.api.v1.calendar import google_account

    async def owner_unavailable(_request):
        return OwnerVerdict.UNVERIFIED

    async def unexpected_finish(*_args, **_kwargs):
        raise AssertionError("An unverified owner cannot exchange an OAuth code")

    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    monkeypatch.setattr(google_account, "studio_owner_verdict", owner_unavailable)
    monkeypatch.setattr(google_oauth, "finish", unexpected_finish)
    response = client.get(google_oauth.CALLBACK, params={"code": "test-only-code", "state": "test-only-state"},
                          headers={"Cookie": f"{google_oauth.COOKIE}=test-only-pending"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["Location"] == "/settings/calendar?google=failed"
    assert "Max-Age=0" in response.headers["Set-Cookie"]
    assert "test-only-" not in response.headers["Location"]


async def test_without_an_own_client_nothing_is_connectable(monkeypatch):
    monkeypatch.setattr(mail_env, "mail_oauth_google_client_id", None)
    for call in (google.live_call("list_calendars", {}), google.identity()):
        with pytest.raises(google.GoogleError) as error:
            await call
        assert error.value.code == "connectors_unavailable"
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(url__startswith=API)
        result = await google_write.call("create_event", {"calendarId": "c1", "summary": "x"})
    assert (result.kind, result.reason) == ("failed", "connectors_unavailable")
    assert not route.called


@respx.mock
@pytest.mark.parametrize("body", [{}, {"items": []}, {"kind": "calendar#events", "items": {}}])
async def test_a_listing_without_its_collection_is_no_empty_calendar(row, body):
    grant(row)
    respx.get(url__startswith=API).mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(google.GoogleError) as error:
        await google.live_call("list_events", {"calendarId": "c1"})
    assert error.value.code == "provider_unavailable"


async def test_identity_is_the_bound_subject_not_a_calendar_name(row):
    with pytest.raises(google.GoogleError) as error:
        await google.identity()
    assert error.value.code == "reconnect_required"
    grant(row, subject="subject-1")
    first = await google.identity()
    grant(row, subject="subject-2")
    assert await google.identity() != first
    grant(row, subject="subject-1")
    assert await google.identity() == first
    row.needs_reconnect = True
    with pytest.raises(google.GoogleError):
        await google.identity()


@respx.mock
async def test_get_event_reports_a_deleted_event_as_missing(row):
    grant(row)
    respx.get(f"{API}/calendars/c1/events/e1").mock(return_value=httpx.Response(410))
    result = await google_write.call("get_event", {"calendarId": "c1", "eventId": "e1"})
    assert (result.kind, result.status) == ("failed", 404)


async def test_a_write_keeps_its_overall_deadline(row, monkeypatch):
    import asyncio

    grant(row)
    monkeypatch.setattr(google_oauth, "_WRITE_DEADLINE", 0.05)

    async def slow_send(*_args, on_sending=None, **_kwargs):
        on_sending()
        await asyncio.sleep(1)

    monkeypatch.setattr(google_oauth, "_send", slow_send)
    result = await google_write.call("create_event", {"calendarId": "c1", "summary": "x"})
    assert result.kind == "unknown"

    async def slow_connect(*_args, on_sending=None, **_kwargs):
        # The deadline ends while the connection is still being set up: nothing went out (#305).
        await asyncio.sleep(1)

    monkeypatch.setattr(google_oauth, "_send", slow_connect)
    result = await google_write.call("create_event", {"calendarId": "c1", "summary": "x"})
    assert (result.kind, result.reason) == ("failed", "timeout")

    async def slow_access(**_kwargs):
        await asyncio.sleep(1)

    monkeypatch.setattr(google_oauth, "_access", slow_access)
    result = await google_write.call("create_event", {"calendarId": "c1", "summary": "x"})
    assert (result.kind, result.reason) == ("failed", "timeout")


async def test_removing_the_sign_in_stays_local_and_keeps_the_shared_mail_grant(row):
    # Google revokes the whole grant of the OAuth client, which Gmail shares (PR 301 review).
    grant(row)
    with respx.mock(assert_all_called=False) as mock:
        google_route = mock.route(url__regex=r"https://[a-z0-9.]*google(apis)?\.com/.*")
        out = await google_oauth.disconnect(row.revision)
    assert not google_route.called
    assert not out.connected and row.encrypted_grant is None and row.subject is None


@respx.mock
@pytest.mark.parametrize("items", [[{}], [{"id": ""}], ["e1"], [{"id": "e1"}, {"status": "cancelled"}]])
async def test_entries_without_an_id_are_no_listing(row, items):
    grant(row)
    respx.get(url__startswith=API).mock(return_value=httpx.Response(200, json={"kind": "calendar#events", "items": items}))
    with pytest.raises(google.GoogleError) as error:
        await google.live_call("list_events", {"calendarId": "c1"})
    assert error.value.code == "provider_unavailable"


async def test_removing_the_sign_in_stops_its_calendars(row, configured):
    grant(row, subject="subject-1")
    ref = await google.identity()
    await google_oauth.disconnect(row.revision)
    # Every Google source stops, also those bound before #301 to another identity (#305).
    assert ref and configured.stopped == [("google", None, "reconnect_required")]
    configured.stopped.clear()
    # Removing again also stops sources an earlier removal left running (#309).
    await google_oauth.disconnect(row.revision)
    assert configured.stopped == [("google", None, "reconnect_required")]


async def test_a_stale_removal_stops_nothing_and_keeps_the_grant(row, configured):
    """#309: the revision is checked under the grant lock before any calendar is stopped."""
    grant(row, subject="subject-1")
    with pytest.raises(google_oauth.StaleConnection):
        await google_oauth.disconnect(row.revision - 1)
    assert configured.stopped == [] and row.subject == "subject-1" and row.encrypted_grant


@respx.mock
async def test_a_write_goes_only_to_the_account_it_was_confirmed_for(row):
    grant(row, subject="subject-1")
    confirmed = await google.identity()
    route = respx.post(f"{API}/calendars/c1/events").mock(return_value=httpx.Response(200, json={"id": "new"}))
    grant(row, subject="subject-2")
    result = await google_write.call("create_event", {"calendarId": "c1", "summary": "x"}, connection_ref=confirmed)
    assert (result.kind, result.reason) == ("failed", "reconnect_required")
    assert not route.called
    grant(row, subject="subject-1")
    result = await google_write.call("create_event", {"calendarId": "c1", "summary": "x"}, connection_ref=confirmed)
    assert result.kind == "event"


@respx.mock
async def test_a_grant_with_the_earlier_read_scope_still_renews(row):
    grant(row, expires=1)
    token_route(scope=f"openid {google_oauth.LEGACY_READ_SCOPE} {google_oauth.EVENTS_SCOPE}")
    respx.get(google_oauth.USERINFO).mock(return_value=httpx.Response(200, json={"sub": "subject-1"}))
    respx.get(f"{API}/users/me/calendarList").mock(return_value=httpx.Response(200, json={"kind": "calendar#calendarList"}))
    assert await google.live_call("list_calendars", {}) == {"calendars": [], "nextPageToken": None}
    assert not row.needs_reconnect


@respx.mock
async def test_oversized_answers_are_cut_off(row, monkeypatch):
    grant(row)
    monkeypatch.setattr(google_oauth, "_MAX_BODY", 100)
    respx.get(url__startswith=API).mock(return_value=httpx.Response(200, json={"kind": "calendar#events", "items": [], "pad": "x" * 500}))
    with pytest.raises(google.GoogleError):
        await google.live_call("list_events", {"calendarId": "c1"})
    respx.post(f"{API}/calendars/c1/events").mock(return_value=httpx.Response(200, json={"id": "new", "pad": "x" * 500}))
    assert (await google_write.call("create_event", {"calendarId": "c1", "summary": "x"})).kind == "unknown"


@respx.mock
async def test_the_bound_counts_bytes_on_the_wire_and_refuses_compressed_answers(row, monkeypatch):
    """#305: a small gzip body must not expand past the bound in memory; the answer is requested uncompressed."""
    import gzip

    grant(row)
    monkeypatch.setattr(google_oauth, "_MAX_BODY", 1_000)
    packed = gzip.compress(json.dumps({"kind": "calendar#events", "items": [], "pad": "x" * 50_000}).encode())
    assert len(packed) < 1_000
    route = respx.get(url__startswith=API).mock(return_value=httpx.Response(
        200, content=packed, headers={"Content-Encoding": "gzip", "Content-Type": "application/json"}))
    with pytest.raises(google.GoogleError):
        await google.live_call("list_events", {"calendarId": "c1"})
    assert route.calls.last.request.headers["accept-encoding"] == "identity"


async def test_a_preflight_read_without_a_usable_sign_in_says_reconnect(row, monkeypatch):
    """#309: get_event keeps reconnect_required instead of a generic unavailable."""
    async def lost(*_args, **_kwargs):
        raise google.GoogleError("reconnect_required")

    monkeypatch.setattr(google_oauth, "_get", lost)
    result = await google_write.call("get_event", {"calendarId": "c1", "eventId": "e1"})
    assert (result.kind, result.reason) == ("failed", "reconnect_required")


async def test_studio_never_stops_its_connector_calendars_through_disconnect(row, configured, monkeypatch):
    """#311: in Studio the Google calendars belong to the connector; the own sign-in removal is refused."""
    grant(row, subject="subject-1")
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    with pytest.raises(google_oauth.StaleConnection):
        await google_oauth.disconnect(row.revision)
    assert configured.stopped == [] and row.subject == "subject-1"


def test_studio_refuses_the_sign_in_removal_route_for_the_verified_owner(client, row, configured, monkeypatch):
    """#311: the verified Studio owner's DELETE answers 409 google_calendar_unconfigured and stops nothing."""
    from api.owner_access import OwnerVerdict
    from api.routers.api.v1.calendar import google_account

    async def owner(_request):
        return OwnerVerdict.OWNER

    grant(row, subject="subject-1")
    monkeypatch.setattr(deployment_env, "deployment_profile", "studio")
    monkeypatch.setattr(google_account, "studio_owner_verdict", owner)
    response = client.request("DELETE", "/api/v1/calendar/google-account", json={"revision": row.revision})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "google_calendar_unconfigured"
    assert configured.stopped == [] and row.subject == "subject-1"


async def test_a_selection_inserts_only_while_its_account_is_signed_in(row, monkeypatch):
    """#311: the grant is locked and checked in the transaction that inserts the selection."""
    added = []

    async def add_google(_session, ref, calendars, *, now, interval):
        added.append(ref)
        return [ref]

    monkeypatch.setattr(google_oauth.calendar_source, "add_google", add_google)
    args = {"now": datetime.now(UTC), "interval": 5}
    with pytest.raises(google.GoogleError, match="^reconnect_required$"):
        await google_oauth.connect_sources(google_oauth._ref("subject-1"), [], **args)
    grant(row, subject="subject-2")
    with pytest.raises(google.GoogleError, match="^reconnect_required$"):
        await google_oauth.connect_sources(google_oauth._ref("subject-1"), [], **args)
    row.needs_reconnect = True
    with pytest.raises(google.GoogleError, match="^reconnect_required$"):
        await google_oauth.connect_sources(google_oauth._ref("subject-2"), [], **args)
    assert added == []
    row.needs_reconnect = False
    assert await google_oauth.connect_sources(google_oauth._ref("subject-2"), [], **args) == [google_oauth._ref("subject-2")]


@respx.mock
async def test_a_write_preflight_reads_only_with_the_checked_account(row):
    """#311: after an account switch the get_event preflight refuses instead of reading the other account."""
    grant(row, subject="subject-2")
    google_route = respx.get(url__startswith=API).mock(return_value=httpx.Response(200, json={"id": "e1"}))
    result = await google_write.call("get_event", {"calendarId": "c1", "eventId": "e1"},
                                     connection_ref=google_oauth._ref("subject-1"))
    assert (result.kind, result.reason) == ("failed", "reconnect_required")
    assert not google_route.called
    assert (await google_write.call("get_event", {"calendarId": "c1", "eventId": "e1"},
                                    connection_ref=google_oauth._ref("subject-2"))).kind == "event"
