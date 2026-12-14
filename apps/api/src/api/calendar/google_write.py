"""Narrow connector write transport; uncertain delivery never implies a retry."""

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Literal

import httpx

TOOLS = frozenset({"get_event", "list_events", "create_event", "update_event", "delete_event"})


@dataclass(frozen=True)
class ToolResult:
    kind: Literal["event", "failed", "unknown"]
    event: dict | None = field(default=None, repr=False)
    status: int | None = None
    reason: str | None = None


def classify(text: str) -> ToolResult:
    try:
        event = json.loads(text)
        if isinstance(event, dict) and isinstance(event.get("id"), str) and event["id"]:
            return ToolResult("event", event=event)
    except (ValueError, TypeError):
        pass
    match = re.match(r"^Google Calendar request failed \(HTTP (\d{3}), reason ([A-Za-z]+), not applied\)", text)
    if match and 400 <= int(match[1]) < 500:
        return ToolResult("failed", status=int(match[1]), reason=match[2])
    if re.match(r"^\d+ validation errors? for call\[", text):
        return ToolResult("failed", reason="schema")
    return ToolResult("unknown")


async def call(tool: str, arguments: dict, *, connection_ref: str | None = None) -> ToolResult:
    """Call one event tool. ``connection_ref`` binds a write to the identity it was checked for;
    the own sign-in (#259) checks it under the grant lock, the connector has no such binding."""
    if tool not in TOOLS:
        raise ValueError("calendar_tool_not_allowed")
    from api.calendar import google_oauth

    if google_oauth.active():
        # Self-hosted (#259): the owner's own Google sign-in, with the same result contract.
        return await google_oauth.write(tool, arguments, connection_ref=connection_ref)
    from api.mail.connectors import ConnectorsUnavailableError, _call_tool
    try:
        # The outer deadline also bounds a slowly streaming response.
        async with asyncio.timeout(30):
            text = await _call_tool("google_calendar", tool, arguments, timeout=30)
        return classify(text)
    except ConnectorsUnavailableError:
        # Raised before any request: nothing reached Google, so the write certainly did not apply.
        return ToolResult("failed", reason="connectors_unavailable")
    except (TimeoutError, httpx.TransportError, httpx.HTTPStatusError):
        return ToolResult("unknown")
