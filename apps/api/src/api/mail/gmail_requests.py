"""Pace native Gmail actions and retry only requests Gmail explicitly refused for quota."""

import logging
from asyncio import Lock, sleep
from contextlib import asynccontextmanager
from contextvars import ContextVar
from time import monotonic
from typing import Never
from weakref import WeakValueDictionary

import httpx

from api.mail import connector_throttle

CODE = connector_throttle.CODE
_QUOTA_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "dailyLimitExceeded"}
_LOG_REASONS = _QUOTA_REASONS | {"authError", "badRequest", "domainPolicy", "forbidden", "insufficientPermissions", "notFound", "concurrentLimitExceeded"}
_QUOTA_CODES = ("TooManyRequests", "ErrorQuotaExceeded", "ErrorTooManyRequests")
# Gmail allows 6,000 units/user/minute. Leave 40% for sync and other clients.
# https://developers.google.com/workspace/gmail/api/reference/quota
_UNITS_PER_SECOND = 60
_BACKOFF = (1, 2, 4, 8, 16, 32)
_RETRY_SECONDS = 65
_gates: WeakValueDictionary[str, Lock] = WeakValueDictionary()
_next_request: dict[str, float] = {}
_cooldowns: dict[str, float] = {}
_stopped: ContextVar[set[str] | None] = ContextVar("gmail_stopped_accounts", default=None)
_private_request: ContextVar[bool] = ContextVar("gmail_private_request", default=False)
logger = logging.getLogger(__name__)


class RateLimited(connector_throttle.RateLimited):
    """Gmail refused the request or the account had already exhausted its retries."""


class _PrivateTransportLog(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _private_request.get()


for _logger in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy"):
    logging.getLogger(_logger).addFilter(_PrivateTransportLog())


@asynccontextmanager
async def private_transport():
    token = _private_request.set(True)
    try:
        yield
    finally:
        _private_request.reset(token)


def _reason(response: httpx.Response) -> str:
    try:
        error = response.json()["error"]
        if error.get("status") == "RESOURCE_EXHAUSTED":
            return "RESOURCE_EXHAUSTED"
        code = error.get("code")
        if isinstance(code, str) and code in _QUOTA_CODES:
            return code
        entries = error.get("errors")
        reasons = [item.get("reason") for item in entries if isinstance(item, dict)] if isinstance(entries, list) else []
        known = [reason for reason in reasons if isinstance(reason, str) and reason in _LOG_REASONS]
        return next((reason for reason in known if reason in _QUOTA_REASONS), known[0] if known else "unknown")
    except (httpx.ResponseNotRead, ValueError, KeyError, TypeError, AttributeError):
        return "unknown"


def quota_refusal(response: httpx.Response) -> bool:
    return response.status_code == 429 or (response.status_code == 403 and _is_quota_reason(_reason(response)))


def _is_quota_reason(reason: str) -> bool:
    return reason in _QUOTA_REASONS or reason in _QUOTA_CODES or reason == "RESOURCE_EXHAUSTED"


def raise_for_status(response: httpx.Response) -> None:
    if response.is_error:
        logger.warning("Gmail HTTP failure status=%d reason=%s", response.status_code, _reason(response))
    response.raise_for_status()


@asynccontextmanager
async def bulk():
    token = _stopped.set(set())
    try:
        yield
    finally:
        _stopped.reset(token)


def check(account_id: str) -> None:
    stopped = _stopped.get()
    if stopped is not None and account_id in stopped:
        raise RateLimited()
    if _cooldowns.get(account_id, 0) > monotonic():
        _stop(account_id)


def _stop(account_id: str) -> Never:
    if (stopped := _stopped.get()) is not None:
        stopped.add(account_id)
    raise RateLimited() from None


async def request(client: httpx.AsyncClient, account_id: str, units: int, method: str, path: str, **kwargs) -> httpx.Response:
    # Concurrent runs share admission and backoff for one account in this API process.
    gate = _gates.get(account_id)
    if gate is None:
        gate = _gates[account_id] = Lock()
    async with gate:
        check(account_id)
        now = monotonic()
        for entries in (_next_request, _cooldowns):
            for key, until in tuple(entries.items()):
                if until <= now:
                    del entries[key]
        deadline = None
        attempt = 0
        while True:
            if (wait := _next_request.get(account_id, 0) - monotonic()) > 0:
                await sleep(wait)
            _next_request[account_id] = monotonic() + units / _UNITS_PER_SECOND
            async with private_transport():
                response = await client.request(method, path, **kwargs)
            try:
                raise_for_status(response)
                return response
            except httpx.HTTPStatusError:
                if not quota_refusal(response):
                    raise
                now = monotonic()
                if deadline is None:
                    deadline = now + _RETRY_SECONDS
                delay = max(_BACKOFF[min(attempt, len(_BACKOFF) - 1)],
                            connector_throttle._retry_after(response.headers.get("Retry-After")))
                if attempt == len(_BACKOFF) or now + delay >= deadline:
                    _cooldowns[account_id] = now + delay
                    _stop(account_id)
                await sleep(delay)
                attempt += 1
                if monotonic() >= deadline:
                    _stop(account_id)
