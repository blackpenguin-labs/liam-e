"""Offline DAV protocol and disclosure checks. No external account or DNS needed."""

import base64
import ipaddress
import json
import re
import sys
from pathlib import Path
from xml.sax.saxutils import escape

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/probes"))
import icloud_caldav_probe as probe
sys.path.pop(0)


USER = "synthetic@example.org"
NAME = "Private & Synthetic"
HOME = "/account/calendars/"
CALENDAR = HOME + "target/"
HOST = "partition.example.org"
TAG = '"private-tag"'
PUBLIC = str(ipaddress.IPv4Address(0x08080808))
PRIVATE = str(ipaddress.IPv4Address(0x0A000001))


def row(path, props, failed=""):
    return (f'<d:response><d:href>{path}</d:href><d:propstat><d:prop>{props}</d:prop>'
            '<d:status>HTTP/1.1 200 OK</d:status></d:propstat>'
            f'<d:propstat><d:prop>{failed}</d:prop><d:status>HTTP/1.1 404 Missing</d:status>'
            '</d:propstat></d:response>')


def collection(path=CALENDAR, name=NAME):
    return row(path, f"""
        <d:displayname>{escape(name)}</d:displayname>
        <d:resourcetype><d:collection/><c:calendar/></d:resourcetype>
        <c:supported-calendar-component-set><c:comp name="VEVENT"/></c:supported-calendar-component-set>
        <d:current-user-privilege-set><d:privilege><d:write/></d:privilege></d:current-user-privilege-set>
        <d:supported-report-set><d:supported-report><d:report><d:sync-collection/></d:report>
        </d:supported-report></d:supported-report-set>
        <a:calendar-color>private-colour</a:calendar-color>
        """, "<c:calendar-timezone>private-zone</c:calendar-timezone>")


def response(status, body="", **headers):
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body.encode()))


def multi(rows):
    return response(207, f'<d:multistatus {probe.NS}>{rows}</d:multistatus>')


class Server:
    listing = collection() + collection(HOME + "other/", "Other")
    empty = collection()
    path = CALENDAR + "existing.ics"
    content = ""
    version = 0

    def __init__(self):
        self.calls = []
        self.writes = []

    @property
    def tag(self):
        return f'"private-{self.version}"'

    def handle(self, request):
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        assert request.headers["authorization"] == "Basic " + base64.b64encode(f"{USER}:test-only".encode()).decode()
        if path == "/":
            return multi(row("/", '<d:current-user-principal><d:href>/principal/</d:href></d:current-user-principal>'))
        if path == "/principal/":
            return multi(row(path, f'<c:calendar-home-set><d:href>https://{HOST}{HOME}</d:href></c:calendar-home-set>'))
        assert request.url.host == HOST
        if path == HOME:
            return multi(self.listing)
        if path == CALENDAR:
            if method == "PROPFIND":
                if request.headers["depth"] == "1":
                    return multi(self.empty)
                return multi(row(path, f'<d:sync-token>token&amp;{self.version}</d:sync-token>'
                                       f'<s:getctag>opaque-{self.version}</s:getctag>'))
            assert method == "REPORT"
            if b"sync-collection" in request.content:
                change = row(self.path, f'<d:getetag>{self.tag}</d:getetag>') if self.content else ""
                if self.version == 3:
                    change = (f'<d:response><d:href>{self.path}</d:href>'
                              '<d:status>HTTP/1.1 404 Gone</d:status></d:response>')
                return multi(change + f'<d:sync-token>token&amp;{self.version}</d:sync-token>')
            assert b"time-range" in request.content
            if not self.content:
                return multi("")
            return multi(row(self.path, f'<d:getetag>{self.tag}</d:getetag>'
                                        f'<c:calendar-data>{escape(self.content)}</c:calendar-data>'))
        if method == "GET":
            assert path == self.path
            return response(200, self.content, etag=self.tag) if self.content else response(404)
        self.writes.append((method, path))
        assert re.fullmatch(CALENDAR + r"[a-f0-9]{32}\.ics", path)
        if not self.version:
            assert request.headers["if-none-match"] == "*"
            self.path = path
        else:
            assert path == self.path
            if request.headers.get("if-none-match") == "*" or request.headers["if-match"] != self.tag:
                return response(412)
        self.version += 1
        self.content = request.content.decode().replace("VERSION:2.0", "VERSION:2.0\r\nX-TEST:private-text")
        return response(201 if self.version == 1 else 204, etag=TAG)


@pytest.fixture
def server(monkeypatch):
    fake = Server()

    async def resolve(host):
        assert host in ("entry.example.org", HOST)
        return [PUBLIC]

    def wire(host, addresses):
        assert addresses == [PUBLIC]
        return httpx.MockTransport(fake.handle)

    monkeypatch.setattr(probe, "ENTRY", httpx.URL("https://entry.example.org/"))
    monkeypatch.setattr(probe, "PARTITION", re.compile(re.escape(HOST)))
    monkeypatch.setattr(probe, "resolve_public", resolve)
    monkeypatch.setattr(probe, "PinnedStreamingTransport", wire)
    monkeypatch.setenv("CALDAV_PROBE_USER", USER)
    monkeypatch.setenv("CALDAV_PROBE_PASSWORD", "test-only")
    monkeypatch.setenv("CALDAV_PROBE_CALENDAR", NAME)
    return fake


def output(capsys):
    out, err = capsys.readouterr()
    assert not err
    for private in (USER, NAME, "test-only", "example.org", "private-", "/account", "token&", "opaque-",
                    "Probe 0", "VEVENT", "UID:", ".ics", "https:", "Basic "):
        assert private not in out
    return [json.loads(line) for line in out.splitlines()]


def test_writes_only_one_new_member_and_compares_real_ics_expansion(server, capsys):
    assert probe.main(["--write"]) == 0
    events = output(capsys)
    assert [method for method, _ in server.writes] == ["PUT"] * 4 + ["DELETE"] * 2
    assert len({path for _, path in server.writes}) == 1
    assert server.content == ""
    assert [e["step"] for e in events if e.get("status") == 412] == ["duplicate", "stale_update", "stale_delete"]
    assert any(e.get("event") and e["colour"] and not e["timezone"] and e["sync_advertised"] for e in events)
    assert any(e.get("rewritten") and not e["etag_matches"] for e in events)
    assert any(e.get("local_matches") and not e["server_matches"] for e in events)
    assert sum(e.get("token_changed") is True and e["ctag_changed"] for e in events) == 3
    assert sum(e.get("sync_changed") is True and e["member_reported"] for e in events) == 3


@pytest.mark.parametrize("listing", [
    collection(name="Other"), collection() * 2, collection("/other/target/"),
    collection(HOME + "../target/"), collection(HOME + "%2e%2e/target/"),
    collection("https://entry.example.org" + CALENDAR), collection().replace("VEVENT", "VTODO"),
    collection().replace("<d:write/>", "<d:read/>"),
    collection().replace("200 OK", "403 Forbidden"),
])
def test_unsafe_selection_never_reaches_member(server, listing, capsys):
    server.listing = listing
    assert probe.main(["--write"]) == 1
    assert server.calls[-1] == ("PROPFIND", HOME)
    assert output(capsys)[-1]["step"] == "stopped"


@pytest.mark.parametrize("check", [collection(name="Other"), collection() + row(CALENDAR + "existing.ics", "<d:getetag/>")])
def test_recheck_refuses_renamed_or_nonempty_target(server, check):
    server.empty = check
    assert probe.main(["--write"]) == 1
    assert server.calls[-1] == ("PROPFIND", CALENDAR)


def test_device_change_compares_same_resource_without_writing(server, capsys, monkeypatch):
    server.content = "private-before"

    def edit():
        server.content = "private-after"
        server.version += 1

    monkeypatch.setattr("builtins.input", edit)
    assert probe.main(["--device"]) == 0
    assert not server.writes
    events = output(capsys)
    assert any(e.get("etag_changed") and e["content_changed"] for e in events)
    assert any(e.get("sync_changed") and e["member_reported"] for e in events)


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_auth_and_retry_metadata_only(server, capsys, status):
    server.handle = lambda request: response(status, USER, **{
        "WWW-Authenticate": f'Basic realm="{USER}"', "Retry-After": "45", "ETag": TAG,
    })
    assert probe.main(["--auth"]) == 1
    result = output(capsys)[1]
    assert result["status"] == status and result["challenge"] == "basic" and result["retry_after"] == 45


def test_transport_diagnostics_never_escape(server, capsys):
    def fail(request):
        raise RuntimeError(f"{USER} {request.headers['authorization']} {request.url}")

    server.handle = fail
    assert probe.main(["--read"]) == 1
    assert output(capsys)[-1]["reason"] == "probe_failed"


@pytest.mark.parametrize("href", [
    "https://other.example.org/path", "http://caldav.icloud.com/", "//other.example.org/",
    "https://caldav.icloud.com.example.org/", "https://caldav.icloud.com:444/",
    "https://user@caldav.icloud.com/", "/path?query", "/path#fragment",
])
def test_destination_rejects_untrusted_hops(href):
    with pytest.raises(probe.Stop):
        probe.destination(probe.ENTRY, href)


def test_mixed_dns_after_redirect_is_blocked(server, monkeypatch, capsys):
    async def resolve(host):
        return [PUBLIC, PRIVATE] if host == HOST else [PUBLIC]

    monkeypatch.setattr(probe, "resolve_public", resolve)
    server.handle = lambda request: response(307, location=f"https://{HOST}/")
    assert probe.main(["--auth"]) == 1
    assert output(capsys)[-1]["reason"] == "blocked_address"


@pytest.mark.parametrize("body", ['<!DOCTYPE foo><foo/>', '<broken>', '<response/>'])
def test_invalid_xml_is_redacted(server, capsys, body):
    server.handle = lambda request: response(207, body + USER)
    assert probe.main(["--auth"]) == 1
    assert output(capsys)[-1]["step"] == "stopped"


def test_expanded_requires_moved_time_and_correct_duration():
    start, _ = probe.ics.default_window()
    expected = [start, start + probe.DAY + probe.HOUR]
    data = "".join(f"BEGIN:VEVENT\nUID:test-only\nDTSTART:{probe.stamp(t)}\n"
                   f"DTEND:{probe.stamp(t + probe.HOUR)}\nEND:VEVENT\n" for t in reversed(expected))
    assert probe.expanded_matches(data, "test-only", expected)
    assert not probe.expanded_matches(data, "test-only", [start, start + probe.DAY])


@pytest.mark.parametrize("status", [200, 307, 412])
def test_bad_precondition_result_cleans_up_with_latest_readback_tag(server, capsys, status):
    original = server.handle
    deletes = []

    def misbehave(request):
        if request.method == "PUT" and server.version == 2:
            server.content = "private-unexpected-change"
            return response(status, location=HOME + "other/")
        if request.method == "DELETE":
            deletes.append((request.url.path, request.headers["if-match"]))
        return original(request)

    server.handle = misbehave
    assert probe.main(["--write"]) == 1
    assert deletes == [(server.path, '"private-2"')]
    assert server.version == 3 and not server.content
    cleanup, stop = output(capsys)[-2:]
    assert cleanup == {"step": "cleanup", "status": 204}
    assert stop["reason"] == {
        200: "expected_412", 307: "redirect_refused", 412: "member_changed",
    }[status]


@pytest.mark.parametrize(("foreign_path", "reason"), [
    (CALENDAR + "existing.ics", "unexpected_resources"),
    (HOME + "other/existing.ics", "outside_collection"),
])
def test_cleanup_ignores_reported_members_and_redirects(server, capsys, foreign_path, reason):
    original = server.handle
    deletes = []

    def misreport(request):
        if b"time-range" in request.content:
            return multi(row(foreign_path, "<c:calendar-data>private-text</c:calendar-data>"))
        if request.method == "DELETE":
            deletes.append((request.url, request.headers["if-match"]))
            return response(307, location=foreign_path)
        return original(request)

    server.handle = misreport
    assert probe.main(["--write"]) == 1
    assert deletes == [(httpx.URL(f"https://{HOST}{server.path}"), server.tag)]
    assert output(capsys)[-2:] == [
        {"step": "cleanup", "status": 307}, {"step": "stopped", "reason": reason},
    ]


@pytest.mark.parametrize("cleanup_times_out", [False, True])
def test_create_readback_timeout_cleans_up_with_put_tag(server, capsys, cleanup_times_out):
    original = server.handle
    deletes = []

    def time_out(request):
        if request.method == "GET":
            raise TimeoutError(USER)
        if request.method == "DELETE":
            deletes.append((request.url.path, request.headers["if-match"]))
            if cleanup_times_out:
                raise TimeoutError(USER)
        reply = original(request)
        if request.method == "PUT":
            reply.headers["etag"] = server.tag
        return reply

    server.handle = time_out
    assert probe.main(["--write"]) == 1
    assert deletes == [(server.path, '"private-1"')]
    assert output(capsys)[-2:] == [
        {"step": "cleanup", "status": None if cleanup_times_out else 204},
        {"step": "stopped", "reason": "timeout"},
    ]


def test_failed_create_does_not_clean_up(server, capsys):
    original = server.handle

    def refuse_create(request):
        if request.method == "PUT":
            return response(412, etag=TAG)
        return original(request)

    server.handle = refuse_create
    assert probe.main(["--write"]) == 1
    assert not server.writes
    assert output(capsys)[-1] == {"step": "stopped", "reason": "write_failed"}


def test_stop_after_successful_delete_does_not_repeat_delete(server, capsys):
    original = server.handle

    def fail_verification(request):
        if request.method == "GET" and server.version == 3:
            raise TimeoutError(USER)
        return original(request)

    server.handle = fail_verification
    assert probe.main(["--write"]) == 1
    assert [path for method, path in server.writes if method == "DELETE"] == [server.path] * 2
    events = output(capsys)
    assert all(event["step"] != "cleanup" for event in events)
    assert events[-1] == {"step": "stopped", "reason": "timeout"}


def test_missing_credentials_or_invalid_arguments_do_not_start_discovery(server, monkeypatch, capsys):
    monkeypatch.delenv("CALDAV_PROBE_PASSWORD")
    assert probe.main(["--write"]) == 1
    assert probe.main(["--write", USER]) == 1
    assert not server.calls
    assert [item["reason"] for item in output(capsys)] == ["missing_configuration", "invalid_mode"]


def test_read_only_survives_unsupported_optional_reports(server, capsys):
    original = server.handle

    def limited(request):
        if b"sync-collection" in request.content:
            return response(501)
        if b"c:expand" in request.content:
            return response(403)
        return original(request)

    server.handle = limited
    assert probe.main(["--read"]) == 0
    assert not server.writes
    events = output(capsys)
    assert any(e.get("resources") == 0 for e in events)
    assert [e["status"] for e in events if e.get("status", 0) >= 400] == [501, 403]


def test_bounded_response(server, monkeypatch, capsys):
    monkeypatch.setattr(probe.ics_fetch, "MAX_BYTES", 10)
    assert probe.main(["--read"]) == 1
    assert output(capsys)[-1]["reason"] == "body_limit"


def test_numbered_partition_host_only():
    assert probe.PARTITION.fullmatch("p" + str(42) + "-caldav.icloud.com")
    assert not probe.PARTITION.fullmatch("p-other-caldav.icloud.com")


@pytest.mark.parametrize("tag", ["", 'W/"weak"', "*"])
def test_no_update_or_delete_without_any_strong_validator(server, capsys, tag):
    original = server.handle

    def weak(request):
        if request.method == "GET":
            return response(200, server.content, etag=tag)
        reply = original(request)
        if request.method == "PUT":
            reply.headers["etag"] = tag
        return reply

    server.handle = weak
    assert probe.main(["--write"]) == 1
    assert len(server.writes) == 1
    assert output(capsys)[-1]["reason"] == "missing_strong_etag"
