"""What kind of caller a request through the Studio app gateway comes from (#200, #229).

The gateway forwards neither ``x-api-key`` nor ``Authorization`` to the app. Browser sessions, MCP
sign-ins and, as far as known, workspace-key calls all arrive with a caller token in
``x-apps-token`` (``docs/superpowers/probes/2026-11-25-mcp-route-sign-in.md``). The one signal
Mistral itself verifies is ``GET {gateway}/v1/users/me`` with that token: a user session answers
with ``api_key: null`` and the user, organization and workspace, and a key-authenticated identity
answers with a non-null ``api_key`` (Mistral Users API). :func:`caller_identity` asks that once per
token and keeps the answer briefly:

- per app instance, keyed by a SHA-256 hash of the gateway URL and the token, never the token;
- a user, an API key or a rejection is reused while fresh (:data:`FRESH_SECONDS`);
- concurrent requests for one token share the lookup in flight;
- a failed lookup never becomes a verdict. It is not repeated within the same request (the caller
  gate and the owner check share one lookup), and for :data:`RETRY_SECONDS` the token is not
  looked up again, so a slow or failing Users API costs one wait per token, not one per request;
- with ``allow_stale=True`` a failed lookup falls back to the token's last definite answer, as
  long as it is younger than its grace period (:data:`STALE_SECONDS`). The answer keeps its kind:
  a stale refusal or API key never turns into a user.

**Pause (#229).** A 429, a 5xx, a timeout or a transport error pauses every lookup of the app
instance, whatever the token: for the answer's ``Retry-After``, or :data:`PAUSE_SECONDS`
(:data:`RATE_LIMIT_PAUSE_SECONDS` for a 429) without one, never longer than
:data:`MAX_PAUSE_SECONDS`. While paused the Users API is not called at all; a request gets what
the cache and the stale grace hold, or no verdict. :func:`retry_after_seconds` tells a refusal how
long the pause still lasts.

**Caller pass (#229).** The gateway sends a new token on (almost) every request of one browser
session, so a cache keyed on the token never hits, and normal browsing costs one Users API call
per request until the Users API answers 429. The web app therefore sends a random value of its
own in :data:`CALLER_PASS_HEADER`, one per tab and held in memory only. With ``allow_pass=True``
(the ``/api/v1`` caller gate only) a pass stands for the user verdict that a lookup gave for a
request bearing it:

- a pass counts only after the request's own token, or a re-check shared with another request
  bearing the same pass, was looked up and answered *user*; an unknown pass changes nothing;
- the verdict is reused for :data:`FRESH_SECONDS` of a user, then the next request bearing the
  pass is looked up again (concurrent ones share that lookup), so a tab costs one lookup a minute;
- a definite non-user answer for a request bearing the pass, from the cache or a lookup, revokes
  the pass, and that request is treated by its own answer; a non-user answer for another request's
  token never applies to this one;
- a token known as a key or a refusal is never lifted by a pass while its answer is within its
  grace (:data:`STALE_SECONDS`), also after its fresh period: it revokes the pass and is asked
  about on its own, never through a re-check shared via the pass;
- with ``allow_stale=True`` a failed re-check falls back to the pass's user verdict within the
  user grace (:data:`STALE_SECONDS`), after the token's own last answer, which wins;
- the store is per app instance, bounded, keyed by a hash, and forgotten on restart;
- every call with ``allow_pass`` that reaches a token logs ``caller_pass_outcome=<class>``:
  ``absent`` (no header), ``malformed`` (ignored), ``accepted`` (the store held the pass and the
  request ended as a user), ``rejected`` (the request ended as a key or a refusal) or ``unknown``
  (anything else, such as a tab's first request). Counting the classes shows whether the header
  crosses the gateway and how often the pass saves a lookup.

The pass is a request header, not a cookie. In the recorded probes no cookie header reached the
app from a signed-in browser session, although the gateway keeps that sign-in in a cookie, while
headers the client sets, such as ``mcp-*`` and ``sec-ch-ua*``, did. No app cookie has been seen
crossing the gateway in either direction.

An owner check never passes ``allow_pass``: it always asks about the request's own token.

A request that brings a gateway token to an app with no gateway configured is not treated as a
local run: the app cannot check the token, so it counts as an unavailable lookup.

Nothing here logs a token, a pass, a hash, an ID or a response body; the log lines carry fixed
codes and counts only.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from functools import partial
import hashlib
import json
import logging
import math
import re
import time
from uuid import UUID

import httpx
from mistralai_capabilities.apps.tokens import token_from
from pydantic import BaseModel, ValidationError
from starlette.requests import HTTPConnection
from utils.mistral import MistralNotConfiguredError, caller_credentials

__all__ = [
    "CALLER_PASS_HEADER",
    "FRESH_SECONDS",
    "MAX_PAUSE_SECONDS",
    "PAUSE_SECONDS",
    "RATE_LIMIT_PAUSE_SECONDS",
    "RETRY_SECONDS",
    "STALE_SECONDS",
    "CallerIdentity",
    "CallerKind",
    "caller_identity",
    "retry_after_seconds",
]

_LOG = logging.getLogger(__name__)
_LOOKUP_SECONDS = 4
_MAX_IDENTITY_BYTES = 16 * 1024
_MAX_ENTRIES = 512
_MAX_PASSES = 64
_CACHE_ATTR = "caller_identity_cache"
_FAILED_ATTR = "caller_identity_failed"  # on request.state: the key whose lookup failed

# The request header the web app sends its per-tab caller pass in (see the module docstring).
CALLER_PASS_HEADER = "x-liam-caller-pass"
# At least 43 base64url characters: the web app sends 32 random bytes. Anything else is ignored.
_PASS_SHAPE = re.compile(r"[A-Za-z0-9_-]{43,128}")


class CallerKind(StrEnum):
    USER = "user"  # a person's session: browser or MCP sign-in
    API_KEY = "api_key"  # a key-authenticated identity, such as a workspace API key
    REJECTED = "rejected"  # the Users API refused the token (401 or 403)
    NO_TOKEN = "no_token"  # a gateway is configured, but the request carries no caller token
    NO_GATEWAY = "no_gateway"  # no gateway in front of the app, such as local development
    UNAVAILABLE = "unavailable"  # no verdict: timeout, transport, status, answer shape, or no gateway configured


# How long a definite answer is reused. An API-key verdict is kept longer: it is the one a caller
# would want to forget, and keeping it makes a later failed lookup for the same token harmless.
FRESH_SECONDS: dict[CallerKind, float] = {
    CallerKind.USER: 60.0,
    CallerKind.REJECTED: 60.0,
    CallerKind.API_KEY: 600.0,
}
# How long, counted from the lookup, a definite answer may stand in for a failed one. A user's
# grace is short: it keeps the owner's browser working through a brief outage, not a long one. A
# refusal or an API key is kept longer, since standing in for it only ever refuses.
STALE_SECONDS: dict[CallerKind, float] = {
    CallerKind.USER: 900.0,
    CallerKind.REJECTED: 3600.0,
    CallerKind.API_KEY: 3600.0,
}
# After a failed lookup, how long the same token goes without a new one.
RETRY_SECONDS = 10.0
# How long every lookup pauses after a 5xx, a timeout or a transport error without Retry-After.
PAUSE_SECONDS = RETRY_SECONDS
# How long every lookup pauses after a 429 without Retry-After.
RATE_LIMIT_PAUSE_SECONDS = 30.0
# The longest pause a Retry-After can ask for. A longer one costs a single lookup per this period.
MAX_PAUSE_SECONDS = 120.0
# What a refusal without a running pause tells the caller to wait.
_DEFAULT_RETRY_AFTER = 5


@dataclass(frozen=True, repr=False)
class CallerIdentity:
    """One request's caller. The IDs are set only for :attr:`CallerKind.USER`."""

    kind: CallerKind
    user_id: UUID | None = None
    organization_id: UUID | None = None
    workspace_id: UUID | None = None

    def __repr__(self) -> str:  # keeps IDs out of tracebacks and test output
        return f"CallerIdentity(kind={self.kind.value!r})"


class _Scope(BaseModel):
    id: UUID


class _User(BaseModel):
    id: UUID
    organization: _Scope
    workspace: _Scope
    api_key: None


@dataclass(frozen=True)
class _Entry:
    identity: CallerIdentity
    fetched_at: float


@dataclass(frozen=True)
class _Answer:
    """One lookup's outcome: the token hash it asked about, its answer and when it was asked."""

    key: str
    identity: CallerIdentity
    asked_at: float


def _joinable(task: asyncio.Task[_Answer], loop: asyncio.AbstractEventLoop) -> bool:
    # A task left on another event loop (an app reused across test clients) is never joined.
    return not task.done() and task.get_loop() is loop


class _Cache:
    """Bounded, least-recently-used maps from a token hash to its last definite answer and to the
    time of its last failed lookup, the lookups still in flight, the pause of all lookups, and the
    caller passes with their user verdicts."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._failures: OrderedDict[str, float] = OrderedDict()
        self._inflight: dict[str, asyncio.Task[_Answer]] = {}
        self._passes: OrderedDict[str, _Entry] = OrderedDict()
        self._pass_inflight: dict[str, asyncio.Task[_Answer]] = {}
        self._paused_until = 0.0

    def lookup(self, key: str, server_url: str, token: str, pass_key: str | None = None) -> asyncio.Task[_Answer]:
        """The lookup in flight for ``key`` on this event loop, started if there is none.

        Concurrent requests for one token share it, so a slow Users API costs one wait per token,
        not one per request. With ``pass_key``, a re-check already running for that pass is joined
        instead, whichever token it asks about; the caller must check :attr:`_Answer.key`. The task
        records its own outcome, so a cancelled request leaves it running for the others.
        """
        loop = asyncio.get_running_loop()
        if pass_key is not None:
            shared = self._pass_inflight.get(pass_key)
            if shared is not None and _joinable(shared, loop):
                return shared
        task = self._inflight.get(key)
        if task is None or not _joinable(task, loop):
            task = loop.create_task(self._run(key, server_url, token))
            task.add_done_callback(_retrieve)
            self._inflight[key] = task
        if pass_key is not None:
            self._pass_inflight[pass_key] = task
            task.add_done_callback(partial(self._forget_pass_lookup, pass_key))
        return task

    def _forget_pass_lookup(self, pass_key: str, task: asyncio.Task[_Answer]) -> None:
        if self._pass_inflight.get(pass_key) is task:
            del self._pass_inflight[pass_key]

    async def _run(self, key: str, server_url: str, token: str) -> _Answer:
        started = _now()
        try:
            identity, pause = await _lookup(server_url, token)
            if identity.kind is CallerKind.UNAVAILABLE:
                self.failed(key, _now())
                if pause is not None:
                    self.pause(_now(), pause)
            else:
                self.put(key, identity, started)
            return _Answer(key, identity, started)
        finally:
            if self._inflight.get(key) is asyncio.current_task():
                del self._inflight[key]

    def pause(self, now: float, seconds: float) -> None:
        """Stop every lookup for ``seconds``; a longer pause already running is kept."""
        if now + seconds > self._paused_until:
            self._paused_until = now + seconds
            _LOG.warning("caller_identity=paused seconds=%d", math.ceil(seconds))

    def paused_for(self, now: float) -> float:
        """Seconds until lookups may run again; 0 when they may run now."""
        return max(0.0, self._paused_until - now)

    def pass_get(self, pass_key: str) -> _Entry | None:
        held = self._passes.get(pass_key)
        if held is not None:
            self._passes.move_to_end(pass_key)
        return held

    def pass_record(self, pass_key: str | None, answer: _Answer) -> None:
        """Keep a user verdict for a request bearing the pass; revoke the pass on any other."""
        if pass_key is None:
            return
        if answer.identity.kind is not CallerKind.USER:
            if self._passes.pop(pass_key, None) is not None:
                _LOG.warning("caller_pass=revoked kind=%s", answer.identity.kind.value)
            return
        held = self._passes.get(pass_key)
        if held is None:
            _LOG.info("caller_pass=registered")
        if held is None or held.fetched_at <= answer.asked_at:
            self._passes[pass_key] = _Entry(answer.identity, answer.asked_at)
        self._passes.move_to_end(pass_key)
        while len(self._passes) > _MAX_PASSES:
            self._passes.popitem(last=False)

    def get(self, key: str) -> _Entry | None:
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
        return entry

    def put(self, key: str, identity: CallerIdentity, now: float) -> None:
        self._entries[key] = _Entry(identity, now)
        self._entries.move_to_end(key)
        while len(self._entries) > _MAX_ENTRIES:
            self._entries.popitem(last=False)
        self._failures.pop(key, None)

    def failed(self, key: str, now: float) -> None:
        self._failures[key] = now
        self._failures.move_to_end(key)
        while len(self._failures) > _MAX_ENTRIES:
            self._failures.popitem(last=False)

    def failed_recently(self, key: str, now: float) -> bool:
        failed_at = self._failures.get(key)
        return failed_at is not None and now - failed_at < RETRY_SECONDS

    def __len__(self) -> int:
        return len(self._entries)


_FALLBACK_CACHE = _Cache()


def _retrieve(task: asyncio.Task[_Answer]) -> None:
    # Every awaiting request may have been cancelled; reading the outcome keeps asyncio from
    # logging an unretrieved exception, whose text could name the gateway.
    if not task.cancelled():
        task.exception()


def _now() -> float:
    return time.monotonic()


def _cache_for(request: HTTPConnection) -> _Cache:
    app = request.scope.get("app")
    state = getattr(app, "state", None)
    if state is None:
        return _FALLBACK_CACHE
    cache = getattr(state, _CACHE_ATTR, None)
    if not isinstance(cache, _Cache):
        cache = _Cache()
        setattr(state, _CACHE_ATTR, cache)
    return cache


def _key(server_url: str, token: str) -> str:
    return hashlib.sha256(f"{server_url}\0{token}".encode()).hexdigest()


def _pass_key(server_url: str, value: str | None) -> str | None:
    """The store key of a well-formed caller pass, in its own namespace; ``None`` for anything else."""
    if value is None or not _PASS_SHAPE.fullmatch(value):
        return None
    return hashlib.sha256(f"{server_url}\0pass\0{value}".encode()).hexdigest()


def _unavailable(reason: str) -> CallerIdentity:
    _LOG.info("caller_identity=unavailable reason=%s", reason)
    return CallerIdentity(CallerKind.UNAVAILABLE)


def _retry_after(value: str | None) -> float | None:
    """Seconds from a ``Retry-After`` header (delta-seconds or HTTP date); ``None`` if unusable."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _pause_after(status: int, retry_after: str | None) -> float | None:
    """How long a failed answer pauses every lookup: only a 429 or a 5xx does."""
    if status == 429:
        default = RATE_LIMIT_PAUSE_SECONDS
    elif status >= 500:
        default = PAUSE_SECONDS
    else:
        return None
    asked = _retry_after(retry_after)
    return min(MAX_PAUSE_SECONDS, max(1.0, asked if asked is not None else default))


def _classify(body: bytes) -> CallerIdentity:
    try:
        data = json.loads(body)
    except ValueError:
        return _unavailable("shape")
    if not isinstance(data, dict):
        return _unavailable("shape")
    if data.get("api_key") is not None:
        return CallerIdentity(CallerKind.API_KEY)
    try:
        user = _User.model_validate(data)
    except ValidationError:
        return _unavailable("shape")
    return CallerIdentity(CallerKind.USER, user.id, user.organization.id, user.workspace.id)


async def _lookup(server_url: str, token: str) -> tuple[CallerIdentity, float | None]:
    """The answer for ``token``, and how long every lookup pauses after it (``None``: no pause)."""
    # The request's own forwarded bearer, never the app's key: the app key names a deployment.
    try:
        async with asyncio.timeout(_LOOKUP_SECONDS), httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            async with client.stream(
                "GET", f"{server_url.rstrip('/')}/v1/users/me",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            ) as response:
                if response.status_code in (401, 403):
                    return CallerIdentity(CallerKind.REJECTED), None
                if response.status_code != 200:
                    pause = _pause_after(response.status_code, response.headers.get("retry-after"))
                    return _unavailable(f"status_{response.status_code}"), pause
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > _MAX_IDENTITY_BYTES:
                        return _unavailable("oversized"), None
                    body.extend(chunk)
    except TimeoutError:
        return _unavailable("timeout"), PAUSE_SECONDS
    except (httpx.HTTPError, httpx.InvalidURL):
        return _unavailable("transport"), PAUSE_SECONDS
    return _classify(bytes(body)), None


async def _ask(
    request: HTTPConnection, cache: _Cache, key: str, server_url: str, token: str, pass_key: str | None
) -> _Answer | None:
    """A lookup for this request, or ``None`` while it must not ask: its own lookup already failed
    in this request, the token failed moments ago, or every lookup is paused."""
    if getattr(request.state, _FAILED_ATTR, None) == key or cache.failed_recently(key, _now()) or cache.paused_for(_now()) > 0:
        return None
    return await asyncio.shield(cache.lookup(key, server_url, token, pass_key))


async def caller_identity(
    request: HTTPConnection, *, allow_stale: bool = False, allow_pass: bool = False
) -> CallerIdentity:
    """The kind of caller ``request`` comes from, looked up at most once per fresh period.

    ``allow_stale`` lets a failed lookup fall back to the token's last definite answer within its
    grace period. ``allow_pass`` lets a caller pass in :data:`CALLER_PASS_HEADER` stand for the
    user verdict a lookup gave for a request bearing it (see the module docstring). Use them only
    where that is safer than no answer, such as the ``/api/v1`` caller gate; an owner check must
    keep both defaults.
    """
    try:
        credentials = caller_credentials()
    except MistralNotConfiguredError:
        return CallerIdentity(CallerKind.NO_TOKEN)
    if credentials is None:
        if token_from(request.headers):
            return _unavailable("gateway_unconfigured")
        return CallerIdentity(CallerKind.NO_GATEWAY)
    if not credentials.token:
        return CallerIdentity(CallerKind.NO_TOKEN)

    server_url, token = credentials.server_url, credentials.token
    cache = _cache_for(request)
    raw_pass = request.headers.get(CALLER_PASS_HEADER) if allow_pass else None
    pass_key = _pass_key(server_url, raw_pass)
    held = cache.pass_get(pass_key) if pass_key is not None else None
    identity = await _decide(request, cache, server_url, token, pass_key, held, allow_stale=allow_stale)
    if allow_pass:
        _LOG.info("caller_pass_outcome=%s", _pass_outcome(raw_pass, pass_key, held, identity))
    return identity


def _pass_outcome(raw: str | None, pass_key: str | None, held: _Entry | None, identity: CallerIdentity) -> str:
    """The class of the pass on one gate request, for counting in the logs; never its value."""
    if raw is None:
        return "absent"
    if pass_key is None:
        return "malformed"
    if identity.kind in (CallerKind.API_KEY, CallerKind.REJECTED):
        return "rejected"
    if identity.kind is CallerKind.USER and held is not None:
        return "accepted"
    return "unknown"


async def _decide(
    request: HTTPConnection,
    cache: _Cache,
    server_url: str,
    token: str,
    pass_key: str | None,
    held: _Entry | None,
    *,
    allow_stale: bool,
) -> CallerIdentity:
    key = _key(server_url, token)
    entry = cache.get(key)
    now = _now()
    # The token's own fresh answer comes first.
    if entry is not None and now - entry.fetched_at < FRESH_SECONDS[entry.identity.kind]:
        cache.pass_record(pass_key, _Answer(key, entry.identity, entry.fetched_at))
        return entry.identity
    # A known key or refusal is never lifted by a pass, not even past its fresh period: while its
    # grace lasts it revokes the pass, and the request goes on by its own token alone, without
    # sharing a re-check through the pass.
    if entry is not None and entry.identity.kind is not CallerKind.USER and now - entry.fetched_at < STALE_SECONDS[entry.identity.kind]:
        cache.pass_record(pass_key, _Answer(key, entry.identity, entry.fetched_at))
        pass_key = held = None
    if held is not None and now - held.fetched_at < FRESH_SECONDS[CallerKind.USER]:
        return held.identity

    answer = await _ask(request, cache, key, server_url, token, pass_key)
    if answer is not None and answer.key != key and answer.identity.kind is not CallerKind.USER:
        # A re-check shared through the pass answered for another request's token; only a user
        # verdict carries over to this request, so it asks about its own token.
        answer = await _ask(request, cache, key, server_url, token, None)
    if answer is not None and answer.identity.kind is not CallerKind.UNAVAILABLE:
        cache.pass_record(pass_key, answer)
        return answer.identity

    setattr(request.state, _FAILED_ATTR, key)
    if allow_stale:
        if entry is not None and now - entry.fetched_at < STALE_SECONDS[entry.identity.kind]:
            _LOG.info("caller_identity=stale kind=%s", entry.identity.kind.value)
            return entry.identity
        if held is not None and now - held.fetched_at < STALE_SECONDS[CallerKind.USER]:
            _LOG.info("caller_identity=stale kind=user source=pass")
            return held.identity
    return CallerIdentity(CallerKind.UNAVAILABLE)


def retry_after_seconds(request: HTTPConnection) -> int:
    """What a refusal for want of an identity tells the caller to wait: the rest of a running
    pause, rounded up, or a short default."""
    remaining = _cache_for(request).paused_for(_now())
    return max(1, math.ceil(remaining)) if remaining > 0 else _DEFAULT_RETRY_AFTER
