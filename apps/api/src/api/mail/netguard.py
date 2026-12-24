"""Guard outbound HTTPS posts against non-public destinations and DNS rebinding.

Every redirect gets a fresh DNS check; all answers must be public. The production
transport pins the connection to a checked numeric address, leaving the original
HTTP origin intact for Host, TLS SNI and certificate verification. Environment
proxies are never used. Response bodies are closed without being consumed.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from collections.abc import Mapping
from contextvars import ContextVar

import httpcore
import httpx


# httpx logs every request line ("HTTP Request: POST <url> ..."); an unsubscribe URL carries
# the recipient's token, and a Web Push endpoint is the address of one browser. Only these
# sensitive POSTs (safe_https_post and safe_https_post_content) set the context-local flag below,
# and the filter then drops exactly that request's httpx/httpcore records. Every other request in
# the process keeps its logs.
_sensitive_post: ContextVar[bool] = ContextVar("netguard_sensitive_post", default=False)


class _SensitivePostFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _sensitive_post.get()


for _http_logger in ("httpx", "httpcore", "httpcore.connection", "httpcore.http11",
                     "httpcore.http2", "httpcore.proxy", "httpcore.socks"):
    logging.getLogger(_http_logger).addFilter(_SensitivePostFilter())
del _http_logger


# Reject IPv4-embedding transition ranges regardless of Python's address tables.
_BLOCKED_IPV6_NETWORKS = tuple(ipaddress.IPv6Network(cidr) for cidr in (
    "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32", "::/96",
))


class BlockedAddressError(ValueError):
    """The destination cannot safely be used for an outbound request."""


class ResolutionFailedError(BlockedAddressError):
    """The name lookup failed; unlike a non-public answer, a later lookup may succeed."""


def is_public_ip(address: str) -> bool:
    """Accept only globally routable unicast addresses, including mapped IPv4."""
    if "%" in address:
        return False
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in network for network in _BLOCKED_IPV6_NETWORKS):
            return False
        # Deprecated site-local addresses are not in the special-purpose registry, so newer Python
        # versions call them global; they still never leave a site.
        if ip.is_site_local:
            return False
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _public_addresses(answers) -> list[str]:
    addresses = list(dict.fromkeys(answer[4][0] for answer in answers))
    if not addresses or any(not is_public_ip(ip) for ip in addresses):
        raise BlockedAddressError("Destination is not public")
    return addresses


async def resolve_public(host: str) -> list[str]:
    """Resolve a host, rejecting failed, empty or partially non-public answers."""
    try:
        answers = await asyncio.get_running_loop().getaddrinfo(
            host, None, type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise ResolutionFailedError("Destination resolution failed") from exc
    except (UnicodeError, ValueError) as exc:
        raise BlockedAddressError("Destination resolution failed") from exc
    return _public_addresses(answers)


def resolve_public_blocking(host: str) -> list[str]:
    """Blocking sibling of :func:`resolve_public` for worker threads; the same rules apply."""
    try:
        answers = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ResolutionFailedError("Destination resolution failed") from exc
    except (UnicodeError, ValueError) as exc:
        raise BlockedAddressError("Destination resolution failed") from exc
    return _public_addresses(answers)


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Dial only a previously checked numeric IP, never the origin's DNS name."""

    def __init__(self, host: str, addresses: list[str]):
        self._host = host
        self._addresses = tuple(addresses)
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(
        self, host: str, port: int, timeout: float | None = None,
        local_address: str | None = None,
        socket_options: list[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if host != self._host or not self._addresses or any(
            not is_public_ip(ip) for ip in self._addresses
        ):
            raise BlockedAddressError("Connection destination is not approved")
        # Numeric literals bypass DNS; httpcore still negotiates TLS on the origin name.
        return await self._backend.connect_tcp(
            self._addresses[0], port, timeout=timeout,
            local_address=local_address, socket_options=socket_options,
        )


class _CoreStream(httpx.AsyncByteStream):
    def __init__(self, response: httpcore.Response):
        self._response = response

    async def __aiter__(self):
        async for chunk in self._response.aiter_stream():
            yield chunk

    async def aclose(self) -> None:
        await self._response.aclose()


class PinnedStreamingTransport(httpx.AsyncBaseTransport):
    """Streaming sibling of the POST transport; callers must close responses.

    No client logging, cookies, proxies, redirects or retries are installed here.
    Each instance binds one checked origin to numeric addresses.
    """

    def __init__(self, host: str, addresses: list[str]):
        self._pool = httpcore.AsyncConnectionPool(
            network_backend=_PinnedBackend(host, addresses),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._pool.handle_async_request(httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme, host=request.url.raw_host,
                port=request.url.port, target=request.url.raw_path,
            ),
            headers=request.headers.raw, content=request.stream,
            extensions=request.extensions,
        ))
        return httpx.Response(response.status, headers=response.headers,
                              stream=_CoreStream(response))

    async def aclose(self) -> None:
        await self._pool.aclose()


class _PinnedTransport(httpx.AsyncBaseTransport):
    """Minimal status/header-only adapter; no response content crosses this boundary."""

    def __init__(self, host: str, addresses: list[str]):
        self._pool = httpcore.AsyncConnectionPool(
            network_backend=_PinnedBackend(host, addresses),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._pool.handle_async_request(httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme, host=request.url.raw_host,
                port=request.url.port, target=request.url.raw_path,
            ),
            headers=request.headers.raw, content=request.stream,
            extensions=request.extensions,
        ))
        try:
            return httpx.Response(response.status, headers=response.headers)
        finally:
            await response.aclose()

    async def aclose(self) -> None:
        await self._pool.aclose()


async def require_public_https(url: str | httpx.URL) -> tuple[httpx.URL, list[str]]:
    """Check one destination: HTTPS, a host, no credentials and only public addresses.

    Returns the parsed URL and the checked addresses. :func:`safe_https_post` and
    :func:`safe_https_post_content` apply it to every hop; a caller that stores a URL for later
    requests (a push endpoint) applies it before storing, so a refused URL is never kept.
    """
    try:
        current = httpx.URL(url) if isinstance(url, str) else url
    except httpx.InvalidURL as exc:
        raise BlockedAddressError("Invalid destination URL") from exc
    if current.scheme != "https" or not current.host or current.userinfo:
        raise BlockedAddressError("Only HTTPS destinations without credentials are allowed")
    addresses = await resolve_public(current.host)
    # Validate again even when tests substitute the resolver or transport.
    if not addresses or any(not is_public_ip(ip) for ip in addresses):
        raise BlockedAddressError("Destination is not public")
    return current, addresses


async def safe_https_post(
    url: str, *, data: str, timeout: float = 10.0, max_redirects: int = 3,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """POST over HTTPS with checked, pinned hops; return only the final status.

    Redirects retain the POST and payload, including 301/302/303. Callers whose
    destination is security-sensitive (the RFC 8058 one-click POST) must pass
    ``max_redirects=0``: a redirect answer is then refused, never followed.
    ``transport`` is a test seam only: it bypasses the pinned backend but not
    destination checks. This is the one-click request: while it runs, the
    context-local filter above keeps its URL out of the HTTP client logs; all
    other requests of the process log normally.
    """
    return await safe_https_post_content(
        url, content=data, headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout, max_redirects=max_redirects, transport=transport,
    )


async def safe_https_post_content(
    url: str, *, content: str | bytes, headers: Mapping[str, str], timeout: float = 10.0,
    max_redirects: int = 0, transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """POST a prepared body with its own headers under the rules of :func:`safe_https_post`.

    For destinations that are secrets themselves, such as a Web Push endpoint: the URL stays out
    of the HTTP client logs, and with the default ``max_redirects=0`` a redirect answer is
    refused, never followed.
    """
    token = _sensitive_post.set(True)
    try:
        return await _safe_https_post(url, content=content, headers=headers, timeout=timeout,
                                      max_redirects=max_redirects, transport=transport)
    finally:
        _sensitive_post.reset(token)


async def _safe_https_post(
    url: str, *, content: str | bytes, headers: Mapping[str, str], timeout: float = 10.0,
    max_redirects: int = 3, transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    if max_redirects < 0:
        raise BlockedAddressError("Invalid redirect limit")
    current: str | httpx.URL = url
    for hop in range(max_redirects + 1):
        current, addresses = await require_public_https(current)
        async with httpx.AsyncClient(
            transport=transport if transport is not None else _PinnedTransport(
                current.raw_host.decode("ascii"), addresses,
            ),
            trust_env=False, follow_redirects=False, timeout=timeout,
        ) as client:
            async with client.stream("POST", current, content=content, headers=dict(headers)) as response:
                status = response.status_code
                location = response.headers.get("location")
        if status not in (301, 302, 303, 307, 308) or location is None:
            return status
        if hop == max_redirects:
            raise BlockedAddressError("Too many redirects")
        try:
            current = current.join(location)
        except httpx.InvalidURL as exc:
            raise BlockedAddressError("Invalid redirect URL") from exc
    raise BlockedAddressError("Too many redirects")  # Defensive: the loop always returns or raises.
