#!/usr/bin/env python3
"""Owner-run iCloud evaluation. See docs/superpowers/probes/2026-12-icloud-caldav.md.

Only --write mutates an empty test calendar. Output is an allowlist of measurements.
No persistence, automatic retries, application settings or account lookup.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
import uuid
import warnings
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from xml.sax.saxutils import escape

import httpx

from api.calendar import ics, ics_fetch
from api.mail.netguard import BlockedAddressError, PinnedStreamingTransport, ResolutionFailedError, resolve_public

ENTRY = httpx.URL("https://caldav.icloud.com/")
PARTITION = re.compile(r"p[0-9]+-caldav\.icloud\.com")
DAV = "{DAV:}"
CAL = "{urn:ietf:params:xml:ns:caldav}"
CTAG = "{http://calendarserver.org/ns/}getctag"
COLOR = "{http://apple.com/ns/ical/}calendar-color"
NS = ('xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" '
      'xmlns:s="http://calendarserver.org/ns/" xmlns:a="http://apple.com/ns/ical/"')
PROPERTIES = (
    "<d:resourcetype/><d:displayname/><c:supported-calendar-component-set/>"
    "<a:calendar-color/><c:calendar-timezone/><d:current-user-privilege-set/>"
    "<d:supported-report-set/><c:max-resource-size/>"
)
MARKERS = "<d:sync-token/><s:getctag/>"
MAX_RESOURCES = 10_000


class Stop(Exception):
    """Fixed codes only. Never include remote text."""


def require(condition, code="invalid_response"):
    if not condition:
        raise Stop(code)


def emit(step, **values):
    print(json.dumps({"step": step, **values}), flush=True)


def destination(base: httpx.URL, href: str) -> httpx.URL:
    # Validate before URL joining can normalize traversal. Only absolute DAV paths
    # and HTTPS URLs with simple opaque path segments are needed for this trial.
    require(re.fullmatch(r"(?:https://[a-zA-Z0-9.-]+(:443)?)?/(?:[\w.~-]+/)*[\w.~-]*",
                         href, re.ASCII) and not {".", ".."}.intersection(href.split("/")),
            "unsafe_href")
    url = base.join(href)
    require(url.host == ENTRY.host or PARTITION.fullmatch(url.host), "blocked_host")
    return url


def child(parent: httpx.URL, href: str) -> httpx.URL:
    url = destination(parent, href)
    prefix = parent.path.rstrip("/") + "/"
    segment = url.path.removeprefix(prefix).removesuffix("/")
    require(url.host == parent.host and url.path.startswith(prefix) and segment and "/" not in segment,
            "outside_collection")
    return url


@dataclass(repr=False)
class Reply:
    url: httpx.URL
    status: int
    headers: httpx.Headers
    body: bytes


class Client:
    def __init__(self, user: str, password: str):
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")

    async def request(self, step, method, url, body=b"", *, discovery=False, optional=False,
                      status_only=False, **headers):
        require(destination(ENTRY, str(url)) == url, "unsafe_destination")
        headers.update({"Authorization": self.auth, "Accept-Encoding": "identity"})
        if body:
            headers["Content-Type"] = ("text/calendar" if method == "PUT" else "application/xml") + "; charset=utf-8"
        async with asyncio.timeout(ics_fetch.TOTAL_SECONDS):
            for hop in range(ics_fetch.MAX_REDIRECTS + 1):
                started = time.monotonic()
                host = "entry" if url.host == ENTRY.host else "partition"
                if not status_only:
                    emit(step, host=host, method=method)
                addresses = await resolve_public(url.host)
                require(addresses and all(ics_fetch._public(ip) for ip in addresses), "blocked_address")
                async with PinnedStreamingTransport(url.host, addresses) as wire:
                    request = httpx.Request(method, url, headers=headers, content=body)
                    response = await wire.handle_async_request(request)
                    try:
                        status, fields = response.status_code, response.headers
                        if status_only:
                            return Reply(url, status, fields, b"")
                        challenge = fields.get("www-authenticate", "")
                        retry = fields.get("retry-after", "")
                        metrics = dict(
                            status=status, etag="etag" in fields,
                            challenge=("basic" if re.search(r"(?:^|,)\s*Basic\b", challenge, re.I)
                                       else "other" if challenge else "absent"),
                            retry_after=int(retry) if re.fullmatch("[0-9]{1,6}", retry) else bool(retry),
                        )
                        data = bytearray()
                        if status in (200, 207) and method != "PUT":
                            require(fields.get("content-encoding", "identity").lower() == "identity",
                                    "unexpected_encoding")
                            async for chunk in response.aiter_raw():
                                require(len(data) + len(chunk) <= ics_fetch.MAX_BYTES, "body_limit")
                                data.extend(chunk)
                        emit(step, **metrics, bytes=len(data), ms=round((time.monotonic() - started) * 1000))
                    finally:
                        await response.aclose()
                if status in (301, 302, 307, 308):
                    require(discovery and hop < ics_fetch.MAX_REDIRECTS, "redirect_refused")
                    url = destination(url, fields.get("location", ""))
                    continue
                if not (optional and status in (403, 501)):
                    require(status not in (401, 403), "authentication_or_access_denied")
                    require(status != 429 and status < 500, "provider_error")
                return Reply(url, status, fields, bytes(data))

    async def props(self, step, url, names, depth="0", *, discovery=False):
        body = f'<d:propfind {NS}><d:prop>{names}</d:prop></d:propfind>'
        reply = await self.request(step, "PROPFIND", url, body.encode(), Depth=depth, discovery=discovery)
        return reply.url, multistatus(reply).findall(DAV + "response")


def multistatus(reply: Reply) -> ET.Element:
    require(reply.status == 207, "expected_multistatus")
    xml = reply.body.decode("utf-8")
    require("<!DOCTYPE" not in xml and "\x00" not in xml, "unsafe_xml")
    root = ET.fromstring(xml)
    require(root.tag == DAV + "multistatus" and root.find(".//" + DAV + "error") is None)
    require(len(root.findall(DAV + "response")) <= MAX_RESOURCES, "resource_limit")
    return root


def one(items):
    require(len(items) == 1, "expected_single_result")
    return items[0]


def href(node):
    return one(node.findall(DAV + "href")).text or ""


def properties(row):
    """Ignore failed propstats. A successful property must be unambiguous."""
    result = {}
    require(row.find(DAV + "status") is None)
    for group in row.findall(DAV + "propstat"):
        if (one(group.findall(DAV + "status")).text or "").split()[1:2] != ["200"]:
            continue
        for prop in one(group.findall(DAV + "prop")):
            require(prop.tag not in result, "ambiguous_property")
            result[prop.tag] = prop
    require(result)
    return result


def value(props, key):
    return props[key].text if key in props else None


def select_calendar(home, rows, name):
    choices = [(row, properties(row)) for row in rows]
    row, props = one([(row, p) for row, p in choices if value(p, DAV + "displayname") == name])
    url = child(home, href(row))
    resource = props.get(DAV + "resourcetype")
    components = props.get(CAL + "supported-calendar-component-set")
    event = (resource is not None and resource.find(CAL + "calendar") is not None
             and components is not None and components.find(CAL + "comp[@name='VEVENT']") is not None)
    rights = props.get(DAV + "current-user-privilege-set")
    grants = {p.tag for group in rights.findall(DAV + "privilege") for p in group} if rights is not None else set()
    reports = props.get(DAV + "supported-report-set")
    writable = bool({DAV + "all", DAV + "write"} & grants or
                    {DAV + "write-content", DAV + "bind", DAV + "unbind"} <= grants)
    size = value(props, CAL + "max-resource-size") or ""
    emit("calendar", event=event, name_match=True, colour=bool(value(props, COLOR)),
         timezone=bool(value(props, CAL + "calendar-timezone")), privileges=rights is not None,
         writable=writable, sync_advertised=reports is not None and
         reports.find(".//" + DAV + "sync-collection") is not None,
         max_resource_bytes=int(size) if re.fullmatch("[0-9]{1,10}", size) else None)
    require(event, "not_event_calendar")
    return url, writable


async def discover(client, name, auth_only):
    url, rows = await client.props("principal", ENTRY, "<d:current-user-principal/>", discovery=True)
    principal = destination(url, href(properties(one(rows))[DAV + "current-user-principal"]))
    if auth_only:
        return
    url, rows = await client.props("home", principal, "<c:calendar-home-set/>", discovery=True)
    home = destination(url, href(properties(one(rows))[CAL + "calendar-home-set"]))
    home, rows = await client.props("collections", home, PROPERTIES, "1", discovery=True)
    return select_calendar(home, rows, name)


@dataclass(frozen=True, repr=False)
class Markers:
    token: str | None = None
    ctag: str | None = None
    report: str | None = None


async def markers(client, calendar, step, previous=Markers(), member=None, deleted=False):
    _, rows = await client.props(step, calendar, MARKERS + "<d:resourcetype/>")
    row = one(rows)
    require(destination(calendar, href(row)) == calendar, "target_changed")
    props = properties(row)
    token, ctag = value(props, DAV + "sync-token"), value(props, CTAG)
    emit(step, token=bool(token), ctag=bool(ctag),
         token_changed=token != previous.token if token and previous.token else None,
         ctag_changed=ctag != previous.ctag if ctag and previous.ctag else None)
    old_token = previous.report or previous.token
    returned = None
    if old_token or step == "baseline":
        # An empty token requests the initial collection. The follow-ups exercise
        # incremental sync even if the collection property was missing.
        body = (f'<d:sync-collection {NS}><d:sync-token>{escape(old_token or "")}</d:sync-token>'
                '<d:sync-level>1</d:sync-level><d:prop><d:getetag/></d:prop></d:sync-collection>')
        reply = await client.request("sync", "REPORT", calendar, body.encode(), optional=True, Depth="0")
        if reply.status == 207:
            root = multistatus(reply)
            changes = root.findall(DAV + "response")
            returned = root.findtext(DAV + "sync-token")
            matched = False
            for change in changes:
                if child(calendar, href(change)) == member:
                    matched = ((change.findtext(DAV + "status", "").split()[1:2] == ["404"])
                               if deleted else bool(value(properties(change), DAV + "getetag")))
            emit(step, sync_token=bool(returned), changes=len(changes),
                 sync_changed=returned != old_token if returned and old_token else None,
                 member_reported=matched if member else None)
    return Markers(token, ctag, returned)


def stamp(instant):
    return instant.strftime("%Y%m%dT%H%M%SZ")


async def snapshot(client, calendar, start, end, *, expand=False):
    bounds = f'start="{stamp(start)}" end="{stamp(end)}"'
    expansion = f'<c:expand {bounds}/>' if expand else ""
    body = (f'<c:calendar-query {NS}><d:prop><d:getetag/><c:calendar-data>{expansion}'
            '</c:calendar-data></d:prop><c:filter><c:comp-filter name="VCALENDAR">'
            f'<c:comp-filter name="VEVENT"><c:time-range {bounds}/></c:comp-filter>'
            '</c:comp-filter></c:filter></c:calendar-query>')
    step = "expanded" if expand else "raw"
    reply = await client.request(step, "REPORT", calendar, body.encode(), optional=expand, Depth="1")
    if expand and reply.status != 207:
        return None
    resources = {}
    for row in multistatus(reply).findall(DAV + "response"):
        url = child(calendar, href(row))
        props = properties(row)
        data = value(props, CAL + "calendar-data")
        require(data and url not in resources, "incomplete_snapshot")
        resources[url] = (value(props, DAV + "getetag"), data)
    emit(step, resources=len(resources), etags=sum(bool(tag) for tag, _ in resources.values()))
    return resources


DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


def series(uid, start, revision):
    """Four daily occurrences. Move the second two hours later. Query only three."""
    def event(when, extra):
        return [
            "BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:" + stamp(datetime.now(UTC)),
            "DTSTART:" + stamp(when), "DTEND:" + stamp(when + HOUR),
            f"SEQUENCE:{revision}", f"SUMMARY:Probe {revision}", extra, "END:VEVENT",
        ]

    first = start + 10 * HOUR
    return "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//liam-e//CalDAV probe//EN",
        *event(first, "RRULE:FREQ=DAILY;COUNT=4"),
        *event(first + DAY + 2 * HOUR, "RECURRENCE-ID:" + stamp(first + DAY)),
        "END:VCALENDAR", "",
    ]).encode()


def expanded_matches(data, uid, expected):
    # Check only the known UTC fixture. Never expand untrusted recurrence rules here.
    text = re.sub(r"\r?\n[ \t]", "", data).replace("\r\n", "\n")
    events = text.split("BEGIN:VEVENT\n")[1:]
    if len(events) != len(expected) or text.count("END:VEVENT") != len(expected):
        return False
    actual = []
    for event in events:
        lines = event.partition("END:VEVENT")[0].splitlines()
        if (any(line.startswith(("RRULE:", "RDATE:", "EXDATE:")) for line in lines)
                or "UID:" + uid not in lines):
            return False
        actual.append(sorted(line for line in lines if line.startswith(("DTSTART:", "DTEND:"))))
    return sorted(actual) == [["DTEND:" + stamp(t + HOUR), "DTSTART:" + stamp(t)] for t in expected]


async def check_window(client, calendar, member, uid, start):
    end = start + 3 * DAY
    expected = [start + 10 * HOUR, start + DAY + 12 * HOUR, start + 2 * DAY + 10 * HOUR]
    raw = await snapshot(client, calendar, start, end)
    require(set(raw) == {member}, "unexpected_resources")
    try:
        result = await ics.parse(raw[member][1].encode(), start, end, fallback_zone="UTC")
        local = (result.complete and len(result.events) == 1
                 and result.events[0].recurrence["master"]["uid"] == uid
                 and [(r.start_at, r.end_at) for r in result.occurrences] == [(t, t + HOUR) for t in expected])
    except ics.ICSError:
        local = False
    expanded = await snapshot(client, calendar, start, end, expand=True)
    server = bool(expanded and set(expanded) == {member}
                  and expanded_matches(expanded[member][1], uid, expected))
    emit("recurrence", local_matches=local, server_matches=server)


def strong_etag(reply, *, required=True):
    tag = reply.headers.get("etag", "")
    if re.fullmatch(r'"[!#-~]{1,1024}"', tag):
        return tag
    require(not required, "missing_strong_etag")


async def write_trial(client, calendar, name, start):
    # Check the effective collection again, including its identity and emptiness.
    _, rows = await client.props("empty", calendar, PROPERTIES, "1")
    require(len(rows) == 1, "calendar_not_empty")
    parent = calendar.copy_with(path=calendar.path.rstrip("/").rsplit("/", 1)[0] + "/")
    require(select_calendar(parent, rows, name) == (calendar, True), "target_changed")
    before = await markers(client, calendar, "baseline")
    uid = uuid.uuid4().hex
    member = child(calendar, calendar.path.rstrip("/") + "/" + uid + ".ics")
    original, updated = series(uid, start, 0), series(uid, start, 1)
    cleanup_tag = None

    async def put(step, payload, condition, revision):
        nonlocal cleanup_tag
        reply = await client.request(step, "PUT", member, payload, **condition)
        require(reply.status in (200, 201, 204), "write_failed")
        cleanup_tag = strong_etag(reply, required=False) or cleanup_tag
        read = await client.request(step + "_read", "GET", member)
        require(read.status == 200 and b"UID:" + uid.encode() in read.body.splitlines(), "unexpected_member")
        tag = strong_etag(read)
        cleanup_tag = tag
        sent = reply.headers.get("etag")
        emit(step, rewritten=read.body != payload, etag_matches=sent == tag if sent else None)
        require(f"SUMMARY:Probe {revision}".encode() in read.body.splitlines(), "write_not_visible")
        return read

    async def reject(step, method, payload, condition, current):
        reply = await client.request(step, method, member, payload, **condition)
        require(reply.status == 412, "expected_412")
        read = await client.request(step + "_read", "GET", member)
        require(read.status == 200 and strong_etag(read) == strong_etag(current)
                and read.body == current.body, "member_changed")

    try:
        create = {"If-None-Match": "*"}
        first = await put("create", original, create, 0)
        after_create = await markers(client, calendar, "after_create", before, member)
        await reject("duplicate", "PUT", updated, create, first)
        await check_window(client, calendar, member, uid, start)
        stale = {"If-Match": strong_etag(first)}
        latest = await put("update", updated, stale, 1)
        require(strong_etag(first) != strong_etag(latest), "unchanged_etag")
        after_update = await markers(client, calendar, "after_update", after_create, member)
        await reject("stale_update", "PUT", original, stale, latest)
        await reject("stale_delete", "DELETE", b"", stale, latest)
        deleted = await client.request("delete", "DELETE", member, **{"If-Match": strong_etag(latest)})
        require(deleted.status in (200, 204), "delete_failed")
        cleanup_tag = None
        missing = await client.request("verify_delete", "GET", member)
        require(missing.status in (404, 410), "delete_not_visible")
        await markers(client, calendar, "after_delete", after_update, member, deleted=True)
    finally:
        # The target is the generated child used for the successful conditional PUT.
        # Report hrefs and redirect locations never become cleanup targets.
        if cleanup_tag is not None:
            status = None
            try:
                cleanup = await client.request("cleanup", "DELETE", member, status_only=True,
                                               **{"If-Match": cleanup_tag})
                status = cleanup.status
            except Exception:
                pass
            emit("cleanup", status=status)


async def run(mode):
    require(mode in ("--auth", "--read", "--device", "--write"), "invalid_mode")
    user, password, name = (os.environ.pop("CALDAV_PROBE_" + key, "")
                            for key in ("USER", "PASSWORD", "CALENDAR"))
    require(user.strip() and ":" not in user and password.strip() and name.strip(), "missing_configuration")
    client = Client(user, password)
    target = await discover(client, name, mode == "--auth")
    if mode == "--auth":
        return
    calendar, writable = target
    start, end = ics.default_window()
    if mode == "--write":
        require(writable, "insufficient_privileges")
        await write_trial(client, calendar, name, datetime.now(UTC).replace(
            hour=0, minute=0, second=0, microsecond=0) + DAY)
        return
    before = await markers(client, calendar, "baseline")
    raw = await snapshot(client, calendar, start, end)
    if mode == "--read":
        await snapshot(client, calendar, start, end, expand=True)
        return
    member = one(list(raw))
    emit("edit_on_device_then_press_enter")
    input()
    after = await snapshot(client, calendar, start, end)
    require(set(after) == {member}, "unexpected_resources")
    old_tag, old_body = raw[member]
    new_tag, new_body = after[member]
    emit("device", content_changed=old_body != new_body,
         etag_changed=old_tag != new_tag if old_tag and new_tag else None)
    await markers(client, calendar, "after_device", before, member)


def main(argv):
    try:
        asyncio.run(run(argv[0] if len(argv) == 1 else ""))
    except Stop as exc:
        error = str(exc)
    except ResolutionFailedError:
        error = "dns_failed"
    except BlockedAddressError:
        error = "blocked_address"
    except TimeoutError:
        error = "timeout"
    except (Exception, KeyboardInterrupt):
        error = "probe_failed"
    else:
        emit("finished")
        return 0
    emit("stopped", reason=error)
    return 1


if __name__ == "__main__":
    logging.disable(sys.maxsize)
    warnings.simplefilter("ignore")
    sys.exit(main(sys.argv[1:]))
