"""Resolve and assemble attachments for a confirmed send.

Two sources exist: the original attachments of a forwarded mail, fetched from the provider of
that mail at send time and never stored, and browser uploads of the open card, which live in
``mail_draft_attachment`` until the card is confirmed or cancelled. MIME assembly is one helper
for the SMTP and Gmail transports; Graph carries base64 attachments in its own payload.

Failures raise :class:`AttachmentUnavailableError` (or :class:`AttachmentsUnsupportedError`) so
the send fails before dispatch. Logs never contain file names or contents, only error classes.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import imaplib
import json
import logging
import mimetypes
import re
import time
from dataclasses import dataclass, replace
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from env.mail import env as mail_env

from api.mail import connectors, providers, service, transport
from api.mail.sync_types import attachment_key, gmail_attachment_key, gmail_legacy_attachment_key

logger = logging.getLogger(__name__)

# Upper bound when reading one original attachment back from a provider. Gmail refuses raw
# messages beyond 25 MiB, so a larger original could never be dispatched through it anyway.
MAX_FETCH_BYTES = 25 * 1024 * 1024
# Bounds on one provider answer while it is read, before any of it is parsed: base64 of the
# largest attachment plus room for the JSON around it, and a listing that carries metadata only.
MAX_ENCODED_FETCH_BYTES = MAX_FETCH_BYTES // 3 * 4 + 1024 * 1024
MAX_LISTING_BYTES = 1024 * 1024
DEFAULT_CONTENT_TYPE = "application/octet-stream"


class AttachmentUnavailableError(RuntimeError):
    """An original attachment can no longer be fetched; nothing may be dispatched."""


class AttachmentsUnsupportedError(RuntimeError):
    """The account's transport cannot send attachments at all."""


@dataclass(frozen=True)
class ResolvedAttachment:
    name: str
    content_type: str
    data: bytes
    # The provider's stable ID of an original attachment (Graph attachment id, Gmail attachmentId),
    # used to recognize its copy on a Graph forward draft; uploads have none.
    attachment_id: str | None = None


def limits() -> tuple[int, int, int]:
    """(per-file bytes, file count, total bytes) for browser uploads on one card."""
    return (mail_env.mail_attachment_max_bytes, mail_env.mail_attachment_max_count, mail_env.mail_attachment_max_total_bytes)


def sanitize_name(name: str | None) -> str:
    """A safe file name for MIME and provider payloads: basename, bounded, never empty."""
    cleaned = (name or "").replace("\\", "/").split("/")[-1].strip()
    cleaned = "".join(character for character in cleaned if character.isprintable() and character not in "\r\n\x00")
    cleaned = cleaned[:200].strip()
    return cleaned or "attachment"


def guess_content_type(name: str, declared: str | None) -> str:
    declared = (declared or "").split(";", 1)[0].strip().lower()
    if declared and "/" in declared:
        return declared
    guessed = mimetypes.guess_type(name)[0]
    return guessed or DEFAULT_CONTENT_TYPE


def mime_parts(content_type: str) -> tuple[str, str]:
    maintype, _, subtype = (content_type or DEFAULT_CONTENT_TYPE).partition("/")
    if not maintype or not subtype:
        return "application", "octet-stream"
    return maintype, subtype


def attach_to_message(message: EmailMessage, attachments: list[ResolvedAttachment]) -> None:
    """Turn the plain-text message into multipart/mixed with one part per attachment."""
    for attachment in attachments:
        maintype, subtype = mime_parts(attachment.content_type)
        message.add_attachment(attachment.data, maintype=maintype, subtype=subtype, filename=attachment.name)


def graph_attachment(attachment: ResolvedAttachment) -> dict[str, Any]:
    return {
        "@odata.type": "#microsoft.graph.fileAttachment",
        "name": attachment.name,
        "contentType": attachment.content_type or DEFAULT_CONTENT_TYPE,
        "contentBytes": base64.b64encode(attachment.data).decode(),
    }


def connector_attachment(attachment: ResolvedAttachment) -> dict[str, Any]:
    return {
        "name": attachment.name,
        "contentType": attachment.content_type or DEFAULT_CONTENT_TYPE,
        "contentBase64": base64.b64encode(attachment.data).decode(),
    }


# --- connector capability -------------------------------------------------

_TOOL_CACHE_SECONDS = 300
_tool_cache: dict[str, tuple[float, bool]] = {}


async def connector_offers_attachments(provider: str) -> bool:
    """Whether the connector's documented ``send_email`` schema accepts the attachments we send.

    Cached for a few minutes per connector. A failed tool listing or a schema that does not match
    our payload answers "no", so the card says attachments are unavailable instead of guessing a
    payload shape.
    """
    now = time.monotonic()
    cached = _tool_cache.get(provider)
    if cached is not None and now - cached[0] < _TOOL_CACHE_SECONDS:
        return cached[1]
    offered = False
    try:
        tools = await connectors.list_tools(provider)
    except Exception as error:
        logger.warning("connector tool listing failed: %s", type(error).__name__)
    else:
        tool = next((tool for tool in tools if isinstance(tool, dict) and tool.get("name") == "send_email"), None)
        offered = _send_email_schema_offers_attachments(tool)
    _tool_cache[provider] = (now, offered)
    return offered


def _send_email_schema_offers_attachments(tool: Any) -> bool:
    """Whether the connector's documented ``send_email`` schema accepts the attachments we send.

    Only an ``attachments`` array whose items declare the fields of :func:`connector_attachment`
    counts; anything else (a bare array, an object, missing fields) is reported as unavailable so
    the card says so instead of the send guessing a payload shape.
    """
    if not isinstance(tool, dict):
        return False
    schema = tool.get("input_schema") if isinstance(tool.get("input_schema"), dict) else tool.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        return False
    required = schema.get("required", [])
    guaranteed = {"to", "subject", "body", "attachments"}
    if not isinstance(required, list) or any(not isinstance(key, str) or key not in guaranteed for key in required):
        return False
    properties = schema.get("properties")
    if schema.get("additionalProperties") is False and (not isinstance(properties, dict) or not guaranteed <= properties.keys()):
        return False
    attachments = properties.get("attachments") if isinstance(properties, dict) else None
    if not isinstance(attachments, dict) or attachments.get("type") != "array":
        return False
    # Only advertise unconditional support. Unknown constraints (including compositions,
    # patterns and enums) could reject a user's file at dispatch.
    annotations = {"title", "description", "default", "examples", "type"}
    if schema.keys() - annotations - {"properties", "required", "additionalProperties", "$schema", "$defs"}:
        return False
    if attachments.keys() - annotations - {"items"}:
        return False
    items = attachments.get("items")
    if not isinstance(items, dict) or items.get("type", "object") != "object":
        return False
    if items.keys() - annotations - {"properties", "required", "additionalProperties"}:
        return False
    fields = items.get("properties")
    if not isinstance(fields, dict) or not {"name", "contentBase64"} <= fields.keys():
        return False
    emitted = {"name", "contentBase64", "contentType"}
    required = items.get("required", [])
    if not isinstance(required, list) or any(not isinstance(key, str) or key not in emitted for key in required):
        return False
    for key in emitted:
        field = fields.get(key, items.get("additionalProperties", True))
        if field is True:
            continue
        if not isinstance(field, dict) or field.get("type", "string") != "string" or field.keys() - annotations:
            return False
    return True


async def account_supports_attachments(account: MailAccount) -> bool:
    """Whether sends from this account can carry attachments (the card shows the section)."""
    if account.auth_type == connectors.CONNECTOR:
        return await connector_offers_attachments(account.provider)
    return True


# --- original attachments of a forwarded mail ------------------------------

def _attachment_entries(message: MailMessage) -> list[dict[str, Any]]:
    try:
        entries = json.loads(message.attachments_json or "[]")
    except ValueError:
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def draft_attachments_of_original(message: MailMessage) -> list[dict[str, Any]]:
    """The index metadata of a forwarded mail as draft attachment entries (id, index, name, ...)."""
    found = []
    for index, entry in enumerate(_attachment_entries(message)):
        name = sanitize_name(str(entry.get("name") or ""))
        try:
            size = int(entry.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        found.append({"id": entry.get("id") or f"original-{index}", "index": index, "name": name,
                      "size": max(size, 0), "content_type": str(entry.get("content_type") or "")})
    return found


def _decode(data: str) -> bytes:
    try:
        return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise AttachmentUnavailableError() from None


def _provider_type(value: Any) -> str:
    """The ``type/subtype`` a provider answer names, lowercased, or "" when it names no usable one."""
    if not isinstance(value, str):
        return ""
    cleaned = value.split(";", 1)[0].strip().lower()
    maintype, _, subtype = cleaned.partition("/")
    return cleaned if maintype and subtype else ""


def _same_name(provider_name: Any, name: str) -> bool:
    """Compare a provider's attachment name with the sanitized draft entry name."""
    return sanitize_name(provider_name if isinstance(provider_name, str) else None) == sanitize_name(name)


# --- Graph attachment listings ----------------------------------------------

# Bound on the pages of one Graph attachment listing. A listing cut short by the bound raises, so
# a send never reconciles only part of a draft's attachments.
MAX_GRAPH_PAGES = 100


def graph_next_link_allowed(url: str) -> bool:
    """A Graph next link must stay on the Graph host over https, without credentials in it."""
    parsed = httpx.URL(url)
    base = httpx.URL(providers.GRAPH_API)
    return (parsed.scheme == "https" and parsed.host == base.host
            and (parsed.port or 443) == (base.port or 443)
            and "@" not in urlsplit(url).netloc)


async def _get_json(client: httpx.AsyncClient, url: str, *, headers: dict[str, str], limit: int,
                    params: dict[str, str] | None = None) -> dict[str, Any]:
    """GET one JSON object, refusing a body beyond ``limit`` while it is read.

    The bound applies to the decoded stream, so neither a missing ``Content-Length`` nor a
    compressed body can make the app hold more than ``limit`` bytes of one answer.
    """
    chunks: list[bytes] = []
    total = 0
    async with client.stream("GET", url, headers=headers, params=params) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > limit:
                raise AttachmentUnavailableError()
            chunks.append(chunk)
    try:
        parsed = json.loads(b"".join(chunks))
    except (ValueError, RecursionError):
        raise AttachmentUnavailableError() from None
    if not isinstance(parsed, dict):
        raise AttachmentUnavailableError()
    return parsed


async def graph_list_attachments(client: httpx.AsyncClient, url: str, headers: dict[str, str], *,
                                 limit: int | None = None) -> list[dict[str, Any]]:
    """Read every page of a Graph attachment listing; a partial or unsafe listing raises.

    With ``limit`` each page is refused beyond that many bytes while it is read.
    """
    items: list[dict[str, Any]] = []
    for _ in range(MAX_GRAPH_PAGES):
        if limit is None:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            page = response.json()
        else:
            page = await _get_json(client, url, headers=headers, limit=limit)
        value = page.get("value") or []
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise AttachmentUnavailableError()
        items.extend(value)
        url = page.get("@odata.nextLink")
        if not url:
            return items
        if not graph_next_link_allowed(str(url)):
            raise AttachmentUnavailableError()
    raise AttachmentUnavailableError()


def _gmail_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def walk(part: dict[str, Any]) -> None:
        if part.get("filename"):
            found.append(part)
        for child in part.get("parts") or []:
            if isinstance(child, dict):
                walk(child)

    walk(payload)
    return found


def _original_item(items: list[dict[str, Any]], *, key: str | None, name: str, gmail: bool) -> dict[str, Any]:
    """Legacy cards without IDs are safe only if the name identifies a single live file."""
    matches = []
    for item in items:
        if key is not None:
            # Cards stored before part keys carry the attachmentId key; it still matches while Gmail keeps the ID.
            live_keys = {gmail_attachment_key(item), gmail_legacy_attachment_key(item)} if gmail else {attachment_key(item.get("id"))}
            if key not in live_keys:
                continue
        if _same_name(item.get("filename" if gmail else "name"), name):
            matches.append(item)
    if len(matches) != 1:
        raise AttachmentUnavailableError()
    return matches[0]


async def _fetch_gmail(message: MailMessage, key: str | None, name: str, token: str) -> ResolvedAttachment:
    uid = quote(message.provider_uid, safe="")
    async with httpx.AsyncClient(timeout=60, base_url=providers.GMAIL_API) as client:
        headers = {"Authorization": f"Bearer {token}"}
        full = await _get_json(client, f"/messages/{uid}", params={"format": "full"}, headers=headers, limit=MAX_ENCODED_FETCH_BYTES)
        payload = full.get("payload")
        parts = _gmail_parts(payload if isinstance(payload, dict) else {})
        part = _original_item(parts, key=key, name=name, gmail=True)
        body = part.get("body") if isinstance(part.get("body"), dict) else {}
        attachment_id = body.get("attachmentId")
        size = body.get("size")
        if isinstance(size, int) and size > MAX_FETCH_BYTES:
            raise AttachmentUnavailableError()
        if attachment_id:
            detail = await _get_json(client, f"/messages/{uid}/attachments/{quote(str(attachment_id), safe='')}",
                                     headers=headers, limit=MAX_ENCODED_FETCH_BYTES)
            encoded = detail.get("data")
        else:
            encoded = body.get("data")
        if not isinstance(encoded, str) or not encoded:
            raise AttachmentUnavailableError()
        data = _decode(encoded)
        if not data or len(data) > MAX_FETCH_BYTES:
            raise AttachmentUnavailableError()
        if isinstance(size, int) and len(data) != size:
            raise AttachmentUnavailableError()
        # Gmail names the MIME type only on the part; a part without one stays untyped here, so a
        # card with a stored type never matches a default put in its place.
        return ResolvedAttachment(name=name, content_type=_provider_type(part.get("mimeType")), data=data, attachment_id=attachment_id)


async def _fetch_graph(message: MailMessage, key: str | None, name: str, token: str) -> ResolvedAttachment:
    uid = quote(message.provider_uid, safe="")
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=60, base_url=providers.GRAPH_API) as client:
        # Metadata only: without the selection every listed file would arrive with its content.
        items = await graph_list_attachments(client, f"/me/messages/{uid}/attachments?$select=id,name,size,contentType",
                                             headers, limit=MAX_LISTING_BYTES)
        item = _original_item(items, key=key, name=name, gmail=False)
        if isinstance(item.get("size"), int) and item["size"] > MAX_FETCH_BYTES:
            raise AttachmentUnavailableError()
        attachment_id = item.get("id")
        if not attachment_id:
            raise AttachmentUnavailableError()
        # A missing or undecodable payload must fail the send, never become an empty file.
        detail = await _get_json(client, f"/me/messages/{uid}/attachments/{quote(str(attachment_id), safe='')}",
                                 headers=headers, limit=MAX_ENCODED_FETCH_BYTES)
        if detail.get("id", attachment_id) != attachment_id:
            raise AttachmentUnavailableError()
        encoded = detail.get("contentBytes")
        if not isinstance(encoded, str) or not encoded:
            raise AttachmentUnavailableError()
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise AttachmentUnavailableError() from None
        if not data or len(data) > MAX_FETCH_BYTES:
            raise AttachmentUnavailableError()
        if isinstance(item.get("size"), int) and len(data) != item["size"]:
            raise AttachmentUnavailableError()
        # The bytes come from the detail response, so only its MIME type counts. The listing type
        # never stands in for a missing one: the result then stays untyped and a card with a stored
        # type refuses it. A listing that says something else is conflicting metadata.
        listed_type = _provider_type(item.get("contentType"))
        detail_type = _provider_type(detail.get("contentType"))
        if listed_type and detail_type and listed_type != detail_type:
            raise AttachmentUnavailableError()
        return ResolvedAttachment(name=name, content_type=detail_type, data=data, attachment_id=str(attachment_id))


_RFC822_SIZE = re.compile(rb"RFC822\.SIZE (\d+)")


def _rfc822_size(data: Any) -> int | None:
    for item in data:
        header = item[0] if isinstance(item, tuple) and item else item
        if isinstance(header, bytes):
            match = _RFC822_SIZE.search(header)
            if match:
                return int(match.group(1))
    return None


class _LiteralBudget:
    """Refuse a server-declared IMAP literal beyond the budget before imaplib reads it.

    imaplib reads a literal of whatever size the server announces, so a server that ignores the
    requested window could make the app download any amount before a length check runs. This
    replaces the connection's ``read``, which imaplib calls only for literals, and counts every
    literal of the connection against one budget.
    """

    def __init__(self, connection: Any, limit: int) -> None:
        self.remaining = limit
        self.exceeded = False
        self._read = connection.read
        connection.read = self

    def __call__(self, size: int) -> bytes:
        if size > self.remaining:
            self.exceeded = True
            raise AttachmentUnavailableError()
        self.remaining -= size
        return self._read(size)


def _imap_fetch_attachment(account: MailAccount, message: MailMessage, index: int, name: str, host: str, port: int, password: str) -> ResolvedAttachment:
    """Blocking IMAP read of one attachment part; runs in a worker thread."""
    from api.mail.action_backends import _folder, _message_uid, _ok, _quoted, imap_locatable

    if not imap_locatable(message):
        raise AttachmentUnavailableError()
    connection = transport.open_imap(host, port)
    budget = _LiteralBudget(connection, MAX_FETCH_BYTES + 1)
    try:
        _ok(connection.login(account.email_address, password))
        listing = _ok(connection.list('""', '"*"')) if message.folder != "INBOX" else []
        _ok(connection.select(_quoted(_folder(message.folder, listing)), readonly=True))
        uid = _message_uid(connection, message)
        if not uid.isdigit():
            raise AttachmentUnavailableError()
        # Size first: a message beyond the fetch bound is refused whole, and the full body is then
        # verified against that size, so a truncated read can never become a partial file.
        sized = _ok(connection.uid("FETCH", uid, "(RFC822.SIZE)"))
        size = _rfc822_size(sized)
        if size is None or size > MAX_FETCH_BYTES:
            raise AttachmentUnavailableError()
        # The partial fetch asks for no more than the verified size, even if the message grew
        # after the size query. One byte beyond the reported size is probed, so a size the server
        # understates shows up as a longer body instead of passing as a cut one.
        # The window is only a request: the literal budget refuses a server that announces more,
        # before any of it is read.
        window = min(size + 1, MAX_FETCH_BYTES + 1)
        budget.remaining = window
        data = _ok(connection.uid("FETCH", uid, f"(BODY.PEEK[]<0.{window}>)"))
        raw = next((item[1] for item in data if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes)), None)
        if raw is None or len(raw) != size:
            raise AttachmentUnavailableError()
    finally:
        try:
            if budget.exceeded:
                # The refused literal is still on the wire and LOGOUT would read through it.
                connection.shutdown()
            else:
                connection.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    parsed = BytesParser(policy=policy.default).parsebytes(raw)
    # The sync counts a part as an attachment with or without a file name; retrieval must use the
    # same rule, or unnamed attachments would shift every later index.
    parts = [part for part in parsed.walk() if part.get_filename() or part.get_content_disposition() == "attachment"]
    if len(parts) <= index or not _same_name(parts[index].get_filename(), name):
        raise AttachmentUnavailableError()
    payload = parts[index].get_payload(decode=True)
    if not isinstance(payload, bytes) or not payload or len(payload) > MAX_FETCH_BYTES:
        raise AttachmentUnavailableError()
    return ResolvedAttachment(name=name, content_type=parts[index].get_content_type() or DEFAULT_CONTENT_TYPE, data=payload)


def _matches_card(fetched: ResolvedAttachment, size: int, content_type: str) -> ResolvedAttachment:
    """Cross-check the fetched file against the size and MIME type stored on the card.

    A differing byte size or MIME type means the provider serves another file than the one the
    owner saw; the send then fails before dispatch. A value of 0 or "" (a card without it) passes.
    A card with a stored type needs the type the provider names for these bytes: a fetch that
    came back untyped fails, and only a card without a type sends an untyped file as the default.
    """
    if size > 0 and len(fetched.data) != size:
        raise AttachmentUnavailableError()
    declared = (content_type or "").split(";")[0].strip().lower()
    if declared and declared != _provider_type(fetched.content_type):
        raise AttachmentUnavailableError()
    if not _provider_type(fetched.content_type):
        return replace(fetched, content_type=DEFAULT_CONTENT_TYPE)
    return fetched


async def fetch_original(account: MailAccount, message: MailMessage, *, index: int, name: str, draft_id: str | None = None,
                         size: int = 0, content_type: str = "") -> ResolvedAttachment:
    """Fetch one original attachment of ``message`` from its provider, bounded in size.

    ``size`` and ``content_type`` are the values saved on the card; the fetched file must match
    them for every provider. Raises :class:`AttachmentUnavailableError` when the provider no
    longer serves it, so the caller can fail the send before dispatch. Never stores the content.
    """
    if account.auth_type == connectors.CONNECTOR:
        raise AttachmentsUnsupportedError()
    key = draft_id
    if account.provider in {providers.GOOGLE, providers.MICROSOFT} and draft_id in (None, f"original-{index}"):
        entries = _attachment_entries(message)
        if not 0 <= index < len(entries) or not _same_name(entries[index].get("name"), name):
            raise AttachmentUnavailableError()
        key = entries[index].get("id") if draft_id is None else None
        if key is None and sum(_same_name(entry.get("name"), name) for entry in entries) != 1:
            raise AttachmentUnavailableError()
    credentials = await service.load_credentials(account)
    if account.provider == providers.GOOGLE:
        token = await service.valid_access_token(account, credentials)
        return _matches_card(await _fetch_gmail(message, key, name, token), size, content_type)
    if account.provider == providers.MICROSOFT:
        token = await service.valid_access_token(account, credentials)
        return _matches_card(await _fetch_graph(message, key, name, token), size, content_type)
    if account.provider == providers.IMAP:
        host = credentials["imap_host"]
        await transport.check_mail_host(host)
        password = await service.imap_password(credentials)
        fetched = await asyncio.to_thread(_imap_fetch_attachment, account, message, index, name, host, int(credentials.get("imap_port", 993)), password)
        return _matches_card(fetched, size, content_type)
    raise AttachmentsUnsupportedError()
