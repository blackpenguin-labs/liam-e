"""Own Google Calendar OAuth for the self-hosted profile (#259).

Self-hosted, there is no Studio connector. This module signs the owner in to Google with the
mail OAuth client (``MAIL_OAUTH_GOOGLE_CLIENT_ID``/``_SECRET``), keeps the grant Fernet-encrypted
under ``MAIL_TOKEN_ENCRYPTION_KEY`` in ``google_calendar_connection`` and translates the
connector's read and write tools to the Google Calendar REST API. Callers keep the connector
contract: :func:`read` answers like the connector's JSON and raises
:class:`api.calendar.google.GoogleError`, :func:`write` returns a
:class:`api.calendar.google_write.ToolResult`. A write is sent once; an uncertain outcome is
``unknown`` and never retried here.

Provider bodies, tokens and request URLs never reach logs or errors: requests run with the
quiet transport, and failures carry only fixed codes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import secrets
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from cryptography.fernet import Fernet, InvalidToken
from db import get_session_maker
from db.accessors import calendar_feed_sync, calendar_source
from db.accessors import google_calendar_connection as store
from env.mail import env as mail_env
from pydantic import BaseModel

from api.calendar.google import GoogleError
from api.calendar.google_write import ToolResult
from api.llm.openai_compatible import _quiet_transport
from api.owner_access import selfhosted

AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
API = "https://www.googleapis.com/calendar/v3"
# Discovery needs only the calendar list; events.list and the writes are covered by calendar.events.
READ_SCOPE = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
# Grants issued before PR 301 carry the broader read scope; it also covers discovery.
LEGACY_READ_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events"
SCOPES = f"openid {READ_SCOPE} {EVENTS_SCOPE}"
CALLBACK = "/api/v1/calendar/google-account/callback"
COOKIE = "liam_google_calendar_oauth"
OAUTH_TTL = 600
_TIMEOUT = 30
# The whole write, credential included, stays within the connector's deadline and well inside
# the write claim, so reconciliation never runs while a request is still in flight.
_WRITE_DEADLINE = 30
_MAX_BODY = 2_000_000
_RATE_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"})


class StaleConnection(Exception):
    pass


class WrongAccount(Exception):
    pass


class GoogleCalendarAccountOut(BaseModel):
    active: bool
    configured: bool
    connected: bool
    needs_reconnect: bool
    revision: int


@dataclass(frozen=True, repr=False)
class Grant:
    access: str
    refresh: str
    expires: float


def active() -> bool:
    """Own OAuth replaces the Studio connector only in the self-hosted profile."""
    return selfhosted()


def _cipher() -> Fernet:
    return Fernet((mail_env.mail_token_encryption_key or "").encode())


def configured() -> bool:
    if not mail_env.mail_oauth_google_client_id or not mail_env.mail_oauth_google_client_secret:
        return False
    try:
        _cipher()
    except ValueError:
        return False
    return True


def available() -> bool:
    return active() and configured()


def _seal(value: dict) -> str:
    return _cipher().encrypt(json.dumps(value).encode()).decode()


def _unseal(value: str, *, ttl: int | None = None) -> dict:
    return json.loads(_cipher().decrypt(value.encode(), ttl=ttl))


def _out(row) -> GoogleCalendarAccountOut:
    return GoogleCalendarAccountOut(active=active(), configured=configured(), connected=bool(row.encrypted_grant),
                      needs_reconnect=row.needs_reconnect, revision=row.revision)


async def status() -> GoogleCalendarAccountOut:
    async with get_session_maker()() as session:
        row = await store.get(session)
        await session.commit()
        return _out(row)


def _client() -> httpx.AsyncClient:
    # A short connect timeout lets a refused or unreachable server end as "not sent" well
    # inside the write deadline, instead of an uncertain outcome.
    return httpx.AsyncClient(timeout=httpx.Timeout(_TIMEOUT, connect=10), follow_redirects=False, trust_env=False)


async def _send(method: str, url: str, *, on_sending: Callable[[], None] | None = None, **kwargs) -> httpx.Response:
    """Send one request and read at most ``_MAX_BODY`` bytes of its answer.

    The answer is requested uncompressed and counted as it arrives on the wire, so a compressed
    body can never expand past the bound in memory (#305). ``on_sending`` runs once the connection
    stands and the request starts going out: before that, nothing can have reached Google.
    """
    headers = {**kwargs.pop("headers", {}), "Accept-Encoding": "identity"}
    if on_sending is not None:
        async def trace(event: str, info: dict) -> None:
            if event.endswith("send_request_headers.started"):
                on_sending()
        kwargs["extensions"] = {"trace": trace}
    with _quiet_transport():
        async with _client() as http, http.stream(method, url, headers=headers, **kwargs) as response:
            if response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
                raise httpx.DecodingError("compressed response")
            body = bytearray()
            async for chunk in response.aiter_raw():
                body += chunk
                if len(body) > _MAX_BODY:
                    raise httpx.DecodingError("response too large")
            return httpx.Response(response.status_code, content=bytes(body), request=response.request)


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


async def _token(form: dict, *, previous_refresh: str | None = None) -> Grant:
    try:
        response = await _send("POST", TOKEN, data={
            "client_id": mail_env.mail_oauth_google_client_id or "",
            "client_secret": mail_env.mail_oauth_google_client_secret or "", **form,
        })
    except httpx.HTTPError:
        raise GoogleError() from None
    data = _json(response)
    if isinstance(data, dict) and data.get("error") == "invalid_grant":
        raise GoogleError("reconnect_required")
    if not response.is_success or not isinstance(data, dict):
        raise GoogleError()
    try:
        access = data["access_token"]
        refresh = data.get("refresh_token") or previous_refresh
        seconds = int(data["expires_in"])
        scope = data.get("scope")
        if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh or seconds <= 0:
            raise ValueError
        expires = datetime.now(UTC).timestamp() + seconds
    except (KeyError, TypeError, ValueError, OverflowError):
        raise GoogleError() from None
    granted = set(scope.split()) if isinstance(scope, str) else set()
    if scope is not None and (EVENTS_SCOPE not in granted or not granted & {READ_SCOPE, LEGACY_READ_SCOPE}):
        # Google lets the owner untick scopes on the consent screen.
        raise GoogleError("reconnect_required")
    return Grant(access, refresh, expires)


async def _subject(access: str) -> str:
    try:
        response = await _send("GET", USERINFO, headers={"Authorization": f"Bearer {access}"})
    except httpx.HTTPError:
        raise GoogleError() from None
    data = _json(response)
    value = data.get("sub") if isinstance(data, dict) else None
    if not response.is_success or not isinstance(value, str) or not value or len(value) > 255:
        raise GoogleError()
    return value


async def start(origin: str, revision: int) -> tuple[str, str]:
    """Return Google's consent URL and the sealed, short-lived sign-in intent for the cookie."""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        if row.revision != revision:
            raise StaleConnection()
        row.revision += 1
        pending = _seal({"state": state, "verifier": verifier, "revision": row.revision})
        await session.commit()
    query = urlencode({
        "client_id": mail_env.mail_oauth_google_client_id or "", "redirect_uri": origin + CALLBACK,
        "response_type": "code", "scope": SCOPES, "access_type": "offline", "prompt": "consent",
        "include_granted_scopes": "false", "state": state,
        "code_challenge": digest, "code_challenge_method": "S256",
    })
    return f"{AUTHORIZE}?{query}", pending


async def finish(origin: str, *, code: str, state: str, pending: str) -> None:
    try:
        intent = _unseal(pending, ttl=OAUTH_TTL)
        if not secrets.compare_digest(intent["state"].encode(), state.encode()):
            raise StaleConnection()
    except (InvalidToken, ValueError, KeyError, TypeError, AttributeError):
        raise StaleConnection() from None

    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        if row.revision != intent["revision"]:
            raise StaleConnection()
        grant = await _token({"grant_type": "authorization_code", "code": code,
                              "redirect_uri": origin + CALLBACK, "code_verifier": intent["verifier"]})
        subject = await _subject(grant.access)
        # Connected calendars belong to one Google account; another one needs a disconnect first.
        if row.subject and subject != row.subject:
            raise WrongAccount()
        row.subject = subject
        row.encrypted_grant = _seal(asdict(grant))
        row.needs_reconnect = False
        row.revision += 1
        # Google sources of any other identity, such as those bound before #301 to a calendar name
        # that an earlier removal left running, stop with this sign-in so chat never reads them (#309).
        await calendar_feed_sync.stop_sources(session, "google", None, now=datetime.now(UTC),
                                              code="reconnect_required", other_than=_ref(subject))
        await session.commit()


async def disconnect(revision: int) -> GoogleCalendarAccountOut:
    """Forget the grant locally. Connected calendars stay and report a reconnect until signed in again."""
    if not active():
        # Only the self-hosted sign-in may stop Google sources; in Studio they belong to the connector (#311).
        raise StaleConnection()
    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        if row.revision != revision:
            raise StaleConnection()
        # Removing the grant and stopping the calendars commit together (#302, #305, #309): a crash
        # leaves either both or neither, and a stale revision stops nothing. Every Google source
        # stops, including those bound before #301 to the calendar name and any an earlier removal
        # left running: without a sign-in none of them can sync, and the new revision fences a
        # snapshot or write still in flight. Grant row first, then the sources: no source-lock
        # holder ever waits for the grant row.
        await calendar_feed_sync.stop_sources(session, "google", None, now=datetime.now(UTC), code="reconnect_required")
        row.subject = row.encrypted_grant = None
        row.needs_reconnect = False
        row.revision += 1
        await session.commit()
    # Never revoked at Google: Google revokes the whole grant of the OAuth client, which this
    # sign-in shares with Gmail, so the owner's mail account would stop working too.
    return _out(row)


async def identity() -> str:
    """The connection identity is the bound OpenID subject, never a calendar display name."""
    if not configured():
        raise GoogleError("connectors_unavailable")
    async with get_session_maker()() as session:
        row = await store.get(session)
        await session.commit()
    if row.needs_reconnect or not row.encrypted_grant or not row.subject:
        raise GoogleError("reconnect_required")
    return _ref(row.subject)


async def connect_sources(ref: str, calendars: list[dict], *, now: datetime, interval: int) -> list:
    """Add a calendar selection only while ``ref`` is still the signed-in account.

    The grant row is locked and checked in the transaction that inserts the sources and their
    jobs, grant row first and sources second, like :func:`disconnect` and :func:`finish`. A
    removal or new sign-in therefore either commits first, and the selection is refused here, or
    waits for this commit and then sees, and stops, the new sources (#311).
    """
    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        if row.needs_reconnect or not row.encrypted_grant or not row.subject or _ref(row.subject) != ref:
            raise GoogleError("reconnect_required")
        rows = await calendar_source.add_google(session, ref, calendars, now=now, interval=interval)
        await session.commit()
    return rows


def _ref(subject: str) -> str:
    return f"google_calendar#{hashlib.sha256(('google_oauth:' + subject).encode()).hexdigest()[:16]}"


async def _access(*, force_refresh: bool = False, expected_ref: str | None = None) -> str:
    """A live access token; renewal, its identity check and a reconnect flag are saved under the row lock."""
    if not configured():
        # Without the app's own client nothing can be connected, as with no Studio connector (#255).
        raise GoogleError("connectors_unavailable")
    async with get_session_maker()() as session:
        row = await store.get(session, lock=True)
        if row.needs_reconnect or not row.encrypted_grant:
            raise GoogleError("reconnect_required")
        if expected_ref is not None and (not row.subject or _ref(row.subject) != expected_ref):
            # The write was confirmed for another Google account than the one signed in now.
            raise GoogleError("reconnect_required")
        try:
            grant = Grant(**_unseal(row.encrypted_grant))
        except (InvalidToken, ValueError, TypeError):
            raise GoogleError("reconnect_required") from None
        if not force_refresh and grant.expires > datetime.now(UTC).timestamp() + 60:
            return grant.access
        try:
            grant = await _token({"grant_type": "refresh_token", "refresh_token": grant.refresh},
                                 previous_refresh=grant.refresh)
            if await _subject(grant.access) != row.subject:
                raise GoogleError("reconnect_required")
        except GoogleError as error:
            if error.code == "reconnect_required":
                row.needs_reconnect = True
                await session.commit()
            raise
        row.encrypted_grant = _seal(asdict(grant))
        await session.commit()
        return grant.access


def _reason(response: httpx.Response) -> str | None:
    data = _json(response)
    try:
        reason = data["error"]["errors"][0]["reason"]
    except (KeyError, IndexError, TypeError):
        return None
    return reason if isinstance(reason, str) and re.fullmatch(r"[A-Za-z]{1,64}", reason) else None


async def _get(url: str, params: dict, *, expected_ref: str | None = None) -> httpx.Response:
    """GET with one renewal after an access-token refusal; ``expected_ref`` binds both tries to one account."""
    for attempt in range(2):
        token = await _access(force_refresh=attempt == 1, expected_ref=expected_ref)
        try:
            response = await _send("GET", url, params=params, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError:
            raise GoogleError() from None
        if response.status_code != 401:
            return response
    # Refusal of a newly issued token does not prove the grant was revoked.
    raise GoogleError()


def _calendar(arguments: dict) -> str:
    value = arguments.get("calendarId") or "primary"
    if not isinstance(value, str):
        raise GoogleError()
    return quote(value, safe="")


def _page(arguments: dict, cap: int) -> dict:
    params: dict[str, Any] = {}
    size = arguments.get("pageSize")
    if isinstance(size, int) and size > 0:
        params["maxResults"] = min(size, cap)
    if isinstance(arguments.get("pageToken"), str):
        params["pageToken"] = arguments["pageToken"]
    return params


async def read(tool: str, arguments: dict[str, Any]) -> dict:
    """Answer ``list_calendars`` and ``list_events`` in the connector's shape."""
    if tool == "list_calendars":
        response = await _get(f"{API}/users/me/calendarList", _page(arguments, 250))
    elif tool == "list_events":
        params = {**_page(arguments, 2500), "singleEvents": "true"}
        for key, name in (("startTime", "timeMin"), ("endTime", "timeMax")):
            if isinstance(arguments.get(key), str):
                params[name] = arguments[key]
        response = await _get(f"{API}/calendars/{_calendar(arguments)}/events", params)
    else:
        raise GoogleError()
    status = response.status_code
    if status == 403 and _reason(response) not in _RATE_REASONS:
        raise GoogleError("reconnect_required")
    if status == 404:
        raise GoogleError("reconnect_required" if tool == "list_calendars" else "calendar_unavailable")
    data = _json(response)
    if not response.is_success or not isinstance(data, dict):
        raise GoogleError()
    # Google names the collection; a body without it is no listing, never an empty calendar.
    if data.get("kind") != ("calendar#calendarList" if tool == "list_calendars" else "calendar#events"):
        raise GoogleError()
    items = data.get("items", [])
    # Every entry, cancellations included, needs its id: reconciliation must never read a
    # malformed entry as an absent event.
    if not isinstance(items, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"] for item in items):
        raise GoogleError()
    page: dict[str, Any] = {"nextPageToken": data.get("nextPageToken")}
    if tool == "list_calendars":
        page["calendars"] = items
    else:
        page.update(events=items, summary=data.get("summary"), timeZone=data.get("timeZone"),
                    accessRole=data.get("accessRole"))
    return page


def _when(value: str, all_day: bool, zone: Any) -> dict:
    if all_day:
        return {"date": value[:10], "dateTime": None, "timeZone": None}
    return {"dateTime": value, "timeZone": zone if isinstance(zone, str) else None, "date": None}


def _body(arguments: dict, *, create: bool) -> dict:
    body: dict[str, Any] = {key: arguments[key] for key in ("summary", "location", "description") if key in arguments}
    if "startTime" in arguments and "endTime" in arguments:
        all_day = arguments.get("allDay") is True
        body["start"] = _when(arguments["startTime"], all_day, arguments.get("timeZone"))
        body["end"] = _when(arguments["endTime"], all_day, arguments.get("timeZone"))
        if create:
            # An insert takes only the form in use; nulls are for clearing the other form on a patch.
            body["start"] = {k: v for k, v in body["start"].items() if v is not None}
            body["end"] = {k: v for k, v in body["end"].items() if v is not None}
    return body


async def write(tool: str, arguments: dict[str, Any], *, connection_ref: str | None = None) -> ToolResult:
    """Send one event request; only a definite answer is ``event`` or ``failed``."""
    calendar = _calendar(arguments)
    event = arguments.get("eventId")
    if tool != "create_event" and (not isinstance(event, str) or not event):
        return ToolResult("failed", reason="schema")
    base = f"{API}/calendars/{calendar}/events"
    url = base if tool == "create_event" else f"{base}/{quote(event, safe='')}"
    # Changes never notify guests; liam-e edits only events without other attendees.
    params = {} if tool == "get_event" else {"sendUpdates": "none"}
    method, body = {
        "get_event": ("GET", None),
        "create_event": ("POST", None),
        "update_event": ("PATCH", None),
        "delete_event": ("DELETE", None),
    }.get(tool, (None, None))
    if method is None:
        raise ValueError("calendar_tool_not_allowed")
    if tool in ("create_event", "update_event"):
        body = _body(arguments, create=tool == "create_event")
    sent = False

    async def dispatch() -> ToolResult:
        if tool == "get_event":
            try:
                # A write's preflight reads with the account it was checked for, never another one (#311).
                return _result(tool, event, await _get(url, {}, expected_ref=connection_ref))
            except GoogleError as error:
                # A lost or changed sign-in stays recognizable for the write route (#309).
                return ToolResult("failed", reason="reconnect_required" if error.code == "reconnect_required" else "unavailable")
        try:
            token = await _access(expected_ref=connection_ref)
        except GoogleError as error:
            # Nothing was sent, so the write certainly did not apply.
            return ToolResult("failed", reason=error.code)
        def sending() -> None:
            nonlocal sent
            sent = True

        try:
            response = await _send(method, url, params=params, json=body, on_sending=sending,
                                   headers={"Authorization": f"Bearer {token}"})
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return ToolResult("failed", reason="notsent")
        except httpx.HTTPError:
            return ToolResult("unknown")
        return _result(tool, event, response)

    try:
        async with asyncio.timeout(_WRITE_DEADLINE):
            return await dispatch()
    except TimeoutError:
        # Before dispatch nothing reached Google; afterwards the outcome is open.
        return ToolResult("unknown") if sent else ToolResult("failed", reason="timeout")


def _result(tool: str, event: Any, response: httpx.Response) -> ToolResult:
    status = response.status_code
    if tool == "delete_event" and status in (200, 204):
        return ToolResult("event", event={"id": event, "status": "cancelled"})
    if status == 410:
        # Already deleted: report it like a missing event, which reconciliation checks.
        return ToolResult("failed", status=404, reason="deleted")
    if 400 <= status < 500:
        return ToolResult("failed", status=status, reason=_reason(response))
    data = _json(response)
    if response.is_success and isinstance(data, dict) and isinstance(data.get("id"), str) and data["id"]:
        return ToolResult("event", event=data)
    return ToolResult("unknown")
