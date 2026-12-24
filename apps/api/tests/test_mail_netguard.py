"""Outbound URL checks, redirect boundaries and pinned network connections."""

import asyncio
import ipaddress
import logging
import socket

import httpcore
import httpx
import pytest
import respx

from api.mail import netguard


@pytest.fixture
def dns(monkeypatch):
    records = {"news.example": ["8.8.8.8"]}

    async def getaddrinfo(self, host, port, **kwargs):
        values = records[host]
        if isinstance(values, Exception):
            raise values
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in values]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    return records


@pytest.mark.parametrize(("ip", "public"), [
    ("10.0.0.1", False), ("127.0.0.1", False), ("169.254.169.254", False),
    ("192.168.1.5", False), ("100.64.0.1", False), ("0.0.0.0", False),
    ("::1", False), ("fe80::1", False), ("fd00::1", False),
    ("::ffff:127.0.0.1", False), ("224.0.0.1", False), ("ff02::1", False),
    ("240.0.0.1", False), ("::", False), ("::ffff:100.64.0.1", False),
    ("64:ff9b::a9fe:a9fe", False), ("64:ff9b::808:808", False),
    ("64:ff9b:1::a00:1", False),
    ("2002:a9fe:a9fe::", False), ("2002:808:808::", False),
    ("2001:0:4136:e378:8000:63bf:3fff:fdd2", False),
    ("::127.0.0.1", False), ("::8.8.8.8", False),
    ("8.8.8.8", True), ("2a00:1450:4001::1", True),
    ("::ffff:8.8.8.8", True), ("invalid", False), ("fe80::1%eth0", False),
])
def test_is_public_ip(ip, public):
    assert netguard.is_public_ip(ip) is public


@pytest.mark.parametrize("ip", [
    "64:ff9b::a9fe:a9fe", "64:ff9b::808:808", "64:ff9b:1::a00:1",
    "2002:a9fe:a9fe::", "2002:808:808::",
    "2001:0:4136:e378:8000:63bf:3fff:fdd2", "::127.0.0.1", "::8.8.8.8",
])
def test_ipv4_embedding_rejected_independently_of_stdlib_tables(ip, monkeypatch):
    # Model permissive classifications across Python versions.
    for name, value in (("is_global", True), ("is_private", False), ("is_reserved", False)):
        monkeypatch.setattr(netguard.ipaddress.IPv6Address, name, value)
    assert netguard.is_public_ip(ip) is False


def _site_local() -> ipaddress.IPv6Address:
    """No address is written down here: the first one the standard library itself calls site-local."""
    candidates = (ipaddress.IPv6Address(prefix << 112 | 1) for prefix in range(1 << 16))
    return next(ip for ip in candidates if ip.is_site_local)


def test_a_site_local_ipv6_address_is_not_public_whatever_the_stdlib_tables_say(monkeypatch):
    site_local = _site_local()
    # Model a Python version whose tables call the deprecated range global.
    for name, value in (("is_global", True), ("is_private", False), ("is_reserved", False)):
        monkeypatch.setattr(netguard.ipaddress.IPv6Address, name, value)
    assert netguard.is_public_ip(str(site_local)) is False
    assert netguard.is_public_ip(site_local.compressed.upper()) is False


@pytest.mark.anyio
async def test_a_host_that_resolves_to_a_site_local_address_is_refused(dns):
    dns["news.example"] = [str(_site_local())]
    with pytest.raises(netguard.BlockedAddressError):
        await netguard.require_public_https("https://news.example/push")


@pytest.mark.anyio
@pytest.mark.parametrize(("answer", "transient"), [
    (socket.gaierror(socket.EAI_AGAIN, "test-only"), True),
    (UnicodeError("test-only"), False),
    (["10.0.0.5"], False),
], ids=["lookup-failed", "invalid-name", "not-public"])
async def test_only_a_failed_lookup_is_reported_as_transient(dns, monkeypatch, answer, transient):
    dns["news.example"] = answer
    def getaddrinfo(host, port, **kwargs):
        if isinstance(answer, Exception):
            raise answer
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in answer]
    monkeypatch.setattr(netguard.socket, "getaddrinfo", getaddrinfo)
    for resolve in (netguard.resolve_public, netguard.resolve_public_blocking):
        with pytest.raises(netguard.BlockedAddressError) as caught:
            result = resolve("news.example")
            if asyncio.iscoroutine(result):
                await result
        assert isinstance(caught.value, netguard.ResolutionFailedError) is transient


@pytest.mark.anyio
async def test_safe_https_post_rejects_http_scheme():
    with pytest.raises(netguard.BlockedAddressError):
        await netguard.safe_https_post("http://news.example/u", data="x")


@pytest.mark.anyio
async def test_safe_https_post_rejects_private_resolution(dns):
    dns["news.example"] = ["10.0.0.5"]
    with respx.mock(assert_all_called=False) as router:
        route = router.post("https://news.example/u").respond(200)
        with pytest.raises(netguard.BlockedAddressError):
            await netguard.safe_https_post("https://news.example/u", data="x",
                                          transport=httpx.MockTransport(router.handler))
        assert not route.called


@pytest.mark.anyio
async def test_safe_https_post_rejects_redirect_to_private(dns):
    dns["intern.example"] = ["127.0.0.1"]
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": "https://intern.example/x"})

    with pytest.raises(netguard.BlockedAddressError):
        await netguard.safe_https_post("https://news.example/u", data="x",
                                      transport=httpx.MockTransport(respond))
    assert len(calls) == 1


@pytest.mark.anyio
async def test_safe_https_post_stops_after_max_redirects(dns):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": "/again"})

    with pytest.raises(netguard.BlockedAddressError):
        await netguard.safe_https_post("https://news.example/u", data="x",
                                      transport=httpx.MockTransport(respond))
    assert len(calls) == 4


@pytest.mark.anyio
async def test_safe_https_post_with_zero_redirects_never_follows(dns):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": "https://news.example/next"})

    with pytest.raises(netguard.BlockedAddressError):
        await netguard.safe_https_post("https://news.example/u", data="x", max_redirects=0,
                                      transport=httpx.MockTransport(respond))
    assert len(calls) == 1


@pytest.mark.anyio
async def test_safe_https_post_never_logs_the_request_url(dns, caplog):
    secret = "https://news.example/u?token=secret-token-123"
    with caplog.at_level(logging.DEBUG):
        status = await netguard.safe_https_post(
            secret, data="x", transport=httpx.MockTransport(lambda request: httpx.Response(204)),
        )
    assert status == 204
    assert "secret-token-123" not in caplog.text
    assert "news.example/u" not in caplog.text


@pytest.mark.anyio
async def test_url_logging_is_suppressed_only_during_the_sensitive_post(dns, caplog):
    # The suppression is scoped to the one-click request: before and after it, the HTTP
    # client logs of the process flow normally. (at_level without a logger name only sets
    # the root level, so the httpx logger's own level is left as the module set it.)
    httpx_logger = logging.getLogger("httpx")
    with caplog.at_level(logging.DEBUG):
        httpx_logger.info("HTTP Request: GET https://other.example/before")
        assert "https://other.example/before" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        status = await netguard.safe_https_post(
            "https://news.example/u?token=secret-token-123", data="x",
            transport=httpx.MockTransport(lambda request: httpx.Response(204)),
        )
        assert status == 204
        assert "secret-token-123" not in caplog.text
        assert "news.example/u" not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        httpx_logger.info("HTTP Request: GET https://other.example/after")
        assert "https://other.example/after" in caplog.text


@pytest.mark.anyio
async def test_safe_https_post_returns_status_only(dns):
    class Unreadable(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("Response bodies must not be consumed")
            yield b""

    result = await netguard.safe_https_post(
        "https://news.example/u", data="x",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Unreadable())),
    )
    assert type(result) is int
    assert result == 200


@pytest.mark.anyio
@pytest.mark.parametrize("addresses", [["8.8.8.8", "10.0.0.1"], [], socket.gaierror()])
async def test_resolve_public_fails_closed(dns, addresses):
    dns["news.example"] = addresses
    with pytest.raises(netguard.BlockedAddressError):
        await netguard.resolve_public("news.example")


@pytest.mark.anyio
async def test_resolve_public_deduplicates(dns):
    dns["news.example"] = ["8.8.8.8", "8.8.8.8", "1.1.1.1"]
    assert await netguard.resolve_public("news.example") == ["8.8.8.8", "1.1.1.1"]


@pytest.mark.anyio
async def test_real_transport_pins_ip_and_preserves_tls_hostname(dns, monkeypatch):
    connections = []
    tls_names = []

    class Stream(httpcore.AsyncMockStream):
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            tls_names.append(server_hostname)
            assert ssl_context.check_hostname
            return self

    async def connect_tcp(self, host, port, **kwargs):
        connections.append((host, port))
        # A later DNS answer cannot change the already pinned destination.
        dns["news.example"] = ["127.0.0.1"]
        return Stream([b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"])

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)
    assert await netguard.safe_https_post("https://news.example/u", data="x") == 200
    assert connections == [("8.8.8.8", 443)]
    assert tls_names == ["news.example"]


@pytest.mark.anyio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_relative_redirect_preserves_post(dns, status):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(status, headers={"location": "next"})
        return httpx.Response(204)

    assert await netguard.safe_https_post(
        "https://news.example/u", data="x", max_redirects=1,
        transport=httpx.MockTransport(respond),
    ) == 204
    assert [str(request.url) for request in calls] == [
        "https://news.example/u", "https://news.example/next",
    ]
    assert all(request.method == "POST" and request.content == b"x" for request in calls)


@pytest.mark.anyio
async def test_same_host_redirect_resolves_again(dns):
    def respond(request):
        dns["news.example"] = ["127.0.0.1"]
        return httpx.Response(302, headers={"location": "/next"})

    with pytest.raises(netguard.BlockedAddressError):
        await netguard.safe_https_post(
            "https://news.example/u", data="x", transport=httpx.MockTransport(respond),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(("host", "addresses"), [
    ("other.example", ["8.8.8.8"]),
    ("news.example", ["127.0.0.1"]),
    ("news.example", []),
])
async def test_backend_rejects_unapproved_destination(host, addresses, monkeypatch):
    async def unexpected_connect(*args, **kwargs):
        pytest.fail("An unapproved destination must not be dialed")

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", unexpected_connect)
    backend = netguard._PinnedBackend("news.example", addresses)
    with pytest.raises(netguard.BlockedAddressError):
        await backend.connect_tcp(host, 443)


@pytest.mark.anyio
async def test_redirect_rejects_http(dns):
    transport = httpx.MockTransport(lambda request: httpx.Response(
        302, headers={"location": "http://news.example/x"},
    ))
    with pytest.raises(netguard.BlockedAddressError):
        await netguard.safe_https_post("https://news.example/u", data="x", transport=transport)


@pytest.mark.anyio
async def test_safe_https_post_content_sends_the_prepared_body_and_headers(dns, caplog):
    seen = []

    def respond(request):
        seen.append((str(request.url), request.content, request.headers["content-encoding"], request.headers["ttl"]))
        return httpx.Response(201)

    with caplog.at_level(logging.DEBUG):
        status = await netguard.safe_https_post_content(
            "https://news.example/push/device-token", content=b"\x00\x01sealed",
            headers={"Content-Encoding": "aes128gcm", "TTL": "60"}, transport=httpx.MockTransport(respond),
        )

    assert status == 201
    assert seen == [("https://news.example/push/device-token", b"\x00\x01sealed", "aes128gcm", "60")]
    # The destination is a secret of its own, so it stays out of the HTTP client logs.
    assert "device-token" not in caplog.text and "news.example" not in caplog.text


@pytest.mark.anyio
async def test_safe_https_post_content_refuses_a_redirect_by_default(dns):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(307, headers={"location": "https://news.example/elsewhere"})

    with pytest.raises(netguard.BlockedAddressError):
        await netguard.safe_https_post_content("https://news.example/push", content=b"x", headers={},
                                              transport=httpx.MockTransport(respond))
    assert len(calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("url", ["http://news.example/push", "https:///push", "ftp://news.example/push", "not a url"])
async def test_require_public_https_refuses_what_is_no_plain_https_url(dns, url):
    with pytest.raises(netguard.BlockedAddressError):
        await netguard.require_public_https(url)


@pytest.mark.anyio
async def test_require_public_https_honours_the_resolver_and_returns_what_it_checked(dns, monkeypatch):
    url, addresses = await netguard.require_public_https("https://news.example/push")
    assert (url.host, addresses) == ("news.example", dns["news.example"])

    async def refuse(host):
        raise netguard.BlockedAddressError("Destination is not public")

    monkeypatch.setattr(netguard, "resolve_public", refuse)
    with pytest.raises(netguard.BlockedAddressError):
        await netguard.require_public_https("https://news.example/push")
    # The POST applies the same check to its destination before it connects.
    with pytest.raises(netguard.BlockedAddressError):
        await netguard.safe_https_post_content("https://news.example/push", content=b"x", headers={},
                                              transport=httpx.MockTransport(lambda request: pytest.fail("no request")))
