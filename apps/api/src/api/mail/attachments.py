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
import quopri
import re
import time
from dataclasses import dataclass
from email import policy
from email.errors import (
    InvalidBase64CharactersDefect,
    InvalidBase64LengthDefect,
    InvalidBase64PaddingDefect,
    MissingHeaderBodySeparatorDefect,
)
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx
from db.accessors import mail_message as message_access
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from env.mail import env as mail_env

from api.mail import connectors, providers, service, transport
from api.mail.sync_types import attachment_key, attachments as graph_attachment_metadata, gmail_attachment_key, gmail_legacy_attachment_key

logger = logging.getLogger(__name__)

# Upper bound when reading one original attachment or quote source back from a provider.
MAX_FETCH_BYTES = 25 * 1024 * 1024
GRAPH_SINGLE_UPLOAD_BYTES = 3 * 1024 * 1024
DEFAULT_CONTENT_TYPE = "application/octet-stream"
SizeFailure = Literal["quote_too_large", "attachment_too_large", "message_too_large"]
SIZE_FAILURE_MESSAGES: dict[str, str] = {
    "quote_too_large": "Die ursprüngliche Mail ist zu groß, um sie als Zitat zu übernehmen.",
    "attachment_too_large": "Eine Datei oder die Anhänge zusammen mit den eingebetteten Bildern sind zu groß.",
    "message_too_large": "Die gesamte Mail ist zu groß für den Versandweg.",
}


class MessageSizeError(RuntimeError):
    """A local preflight rejected the message before dispatch."""

    def __init__(self, code: SizeFailure):
        self.code = code
        super().__init__(code)


class AttachmentUnavailableError(RuntimeError):
    """An original attachment can no longer be fetched; nothing may be dispatched."""


class AmbiguousLegacyAttachment(AttachmentUnavailableError):
    """A forward has same-named originals without keys on the card."""


class AttachmentTooLarge(AttachmentUnavailableError):
    """A read with a caller-specific size limit exceeded that limit."""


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
    original: bool = False
    inline_cid: str | None = None


def limits() -> tuple[int, int, int]:
    """(per-file bytes, file count, total bytes) for browser uploads on one card."""
    return (mail_env.mail_attachment_max_bytes, mail_env.mail_attachment_max_count, mail_env.mail_attachment_max_total_bytes)


def check_total_bytes(total: int) -> None:
    if total > limits()[2]:
        raise MessageSizeError("attachment_too_large")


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


# Types the mail view may show, told apart by their leading bytes. HTML and SVG can run scripts
# and are deliberately absent.
_VIEWABLE_SIGNATURES = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def viewable_type(data: bytes) -> str:
    """The content type to serve a received attachment with; unknown content stays opaque."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return next((kind for signature, kind in _VIEWABLE_SIGNATURES if data.startswith(signature)), DEFAULT_CONTENT_TYPE)


def mime_parts(content_type: str) -> tuple[str, str]:
    maintype, _, subtype = (content_type or DEFAULT_CONTENT_TYPE).partition("/")
    if not maintype or not subtype:
        return "application", "octet-stream"
    return maintype, subtype


def attach_to_message(message: EmailMessage, attachments: list[ResolvedAttachment]) -> None:
    """Turn the message into multipart/mixed with one part per attachment."""
    for attachment in attachments:
        maintype, subtype = mime_parts(attachment.content_type)
        message.add_attachment(attachment.data, maintype=maintype, subtype=subtype, filename=attachment.name)


def graph_attachment(attachment: ResolvedAttachment) -> dict[str, Any]:
    # Larger files need a separate Graph upload session.
    if len(attachment.data) >= GRAPH_SINGLE_UPLOAD_BYTES:
        raise MessageSizeError("attachment_too_large")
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

def indexed_attachments(message: MailMessage) -> dict[int, dict[str, Any]]:
    """Return stored metadata with its original positions, including for legacy rows."""
    try:
        entries = json.loads(message.attachments_json or "[]")
    except ValueError:
        return {}
    if not isinstance(entries, list):
        return {}
    return {index: entry for index, entry in enumerate(entries) if isinstance(entry, dict)}


def draft_attachments_of_original(message: MailMessage) -> list[dict[str, Any]]:
    """The index metadata of a forwarded mail as draft attachment entries (id, index, name, ...)."""
    found = []
    for index, entry in indexed_attachments(message).items():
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


def _check_fetch_size(size: Any, *, download: bool, max_bytes: int | None = None) -> None:
    if max_bytes is not None and isinstance(size, int) and size > max_bytes:
        raise AttachmentTooLarge()
    if isinstance(size, int) and size > MAX_FETCH_BYTES:
        if download:
            raise AttachmentUnavailableError()
        raise MessageSizeError("attachment_too_large")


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


async def graph_list_attachments(client: httpx.AsyncClient, url: str, headers: dict[str, str],
                                 *, metadata_only: bool = False) -> list[dict[str, Any]]:
    """Read every page of a Graph attachment listing; a partial or unsafe listing raises."""
    items: list[dict[str, Any]] = []
    for index in range(MAX_GRAPH_PAGES):
        if metadata_only:
            params = {"$select": "id,name,size,contentType"} if index == 0 else None
            page = json.loads(await _bounded_get(client, url, headers, max_bytes=1024 * 1024, params=params))
        else:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            page = response.json()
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


async def reread_original_metadata(account: MailAccount, message: MailMessage) -> list[dict[str, Any]]:
    """Read the attachment inventory of one OAuth message without downloading separate files."""
    credentials = await service.load_credentials(account)
    token = await service.valid_access_token(account, credentials)
    uid = quote(message.provider_uid, safe="")
    headers = {"Authorization": f"Bearer {token}"}
    if account.provider == providers.GOOGLE:
        async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API) as client:
            data = json.loads(await _bounded_get(
                client, f"/messages/{uid}", headers, max_bytes=MAX_FETCH_BYTES, params={"format": "full"},
            ))
        if data.get("id") != message.provider_uid or not isinstance(data.get("payload"), dict):
            raise AttachmentUnavailableError()
        return [{"id": gmail_attachment_key(part), "name": part["filename"],
                 "size": (part.get("body") or {}).get("size", 0), "content_type": part.get("mimeType", "")}
                for part in _gmail_parts(data["payload"])]
    async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API) as client:
        items = await graph_list_attachments(client, f"/me/messages/{uid}/attachments", headers, metadata_only=True)
    return graph_attachment_metadata(items)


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


# The mail view's download (``download=True``) also serves what a forward cannot carry: empty files
# and attached mails or calendar items.

async def _bounded_get(client: httpx.AsyncClient, path: str, headers: dict[str, str], *,
                       max_bytes: int, params: dict[str, str] | None = None) -> bytes:
    headers = {**headers, "Accept-Encoding": "identity"}
    async with client.stream("GET", path, headers=headers, params=params) as response:
        response.raise_for_status()
        if response.status_code != httpx.codes.OK or response.headers.get("content-encoding", "identity").lower() != "identity":
            raise AttachmentUnavailableError()
        data = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=8192):
            if len(data) + len(chunk) > max_bytes:
                raise AttachmentTooLarge()
            data.extend(chunk)
    return bytes(data)


async def _fetch_gmail(message: MailMessage, key: str | None, name: str, token: str,
                       download: bool = False, *, max_bytes: int | None = None) -> ResolvedAttachment:
    uid = quote(message.provider_uid, safe="")
    async with httpx.AsyncClient(timeout=60, base_url=providers.GMAIL_API) as client:
        headers = {"Authorization": f"Bearer {token}"}
        path = f"/messages/{uid}"
        params = {"format": "full"}
        if max_bytes is None:
            response = await client.get(path, params=params, headers=headers)
            response.raise_for_status()
            message_data = response.json()
        else:
            message_data = json.loads(await _bounded_get(client, path, headers, max_bytes=MAX_FETCH_BYTES, params=params))
        parts = _gmail_parts(message_data.get("payload") or {})
        part = _original_item(parts, key=key, name=name, gmail=True)
        body = part.get("body") or {}
        attachment_id = body.get("attachmentId")
        size = body.get("size")
        _check_fetch_size(size, download=download, max_bytes=max_bytes)
        if attachment_id:
            path = f"/messages/{uid}/attachments/{quote(str(attachment_id), safe='')}"
            if max_bytes is None:
                response = await client.get(path, headers=headers)
                response.raise_for_status()
                encoded = response.json().get("data")
            else:
                encoded = json.loads(await _bounded_get(
                    client, path, headers, max_bytes=4 * ((max_bytes + 2) // 3) + 1024,
                )).get("data")
        else:
            encoded = body.get("data")
        # An empty file is confirmed by its declared size; a missing payload alone is not.
        empty = download and size == 0 and not encoded
        if not empty and (not isinstance(encoded, str) or not encoded):
            raise AttachmentUnavailableError()
        if max_bytes is not None and isinstance(encoded, str) and len(encoded) > 4 * ((max_bytes + 2) // 3):
            raise AttachmentTooLarge()
        data = b"" if empty else _decode(encoded)
        _check_fetch_size(len(data), download=download, max_bytes=max_bytes)
        if not data and not empty:
            raise AttachmentUnavailableError()
        if isinstance(size, int) and len(data) != size:
            raise AttachmentUnavailableError()
        return ResolvedAttachment(name=name, content_type=str(part.get("mimeType") or DEFAULT_CONTENT_TYPE), data=data, attachment_id=attachment_id)


async def _fetch_graph(message: MailMessage, key: str | None, name: str, token: str,
                       download: bool = False, *, max_bytes: int | None = None) -> ResolvedAttachment:
    uid = quote(message.provider_uid, safe="")
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=60, base_url=providers.GRAPH_API) as client:
        items = await graph_list_attachments(client, f"/me/messages/{uid}/attachments", headers, metadata_only=max_bytes is not None)
        item = _original_item(items, key=key, name=name, gmail=False)
        _check_fetch_size(item.get("size"), download=download)
        attachment_id = item.get("id")
        if not attachment_id:
            raise AttachmentUnavailableError()
        url = f"/me/messages/{uid}/attachments/{quote(str(attachment_id), safe='')}"
        if download:
            return await _download_graph(client, url, headers, item, name, max_bytes=max_bytes)
        response = await client.get(url, headers=headers)
        response.raise_for_status()
        # A missing or undecodable payload must fail the send, never become an empty file.
        detail = response.json()
        if detail.get("id", attachment_id) != attachment_id:
            raise AttachmentUnavailableError()
        encoded = detail.get("contentBytes")
        if not isinstance(encoded, str) or not encoded:
            raise AttachmentUnavailableError()
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise AttachmentUnavailableError() from None
        _check_fetch_size(len(data), download=download)
        if not data:
            raise AttachmentUnavailableError()
        if isinstance(item.get("size"), int) and len(data) != item["size"]:
            raise AttachmentUnavailableError()
        cid = str(detail.get("contentId") or "").strip("<>") if detail.get("isInline") is True else None
        return ResolvedAttachment(name=name, content_type=str(item.get("contentType") or DEFAULT_CONTENT_TYPE),
                                  data=data, attachment_id=str(attachment_id), inline_cid=cid)


async def _download_graph(client: httpx.AsyncClient, url: str, headers: dict[str, str], item: dict[str, Any],
                          name: str, *, max_bytes: int | None = None) -> ResolvedAttachment:
    """The raw bytes of one Outlook attachment for the mail view.

    Graph counts its own overhead into the listed ``size``, which therefore proves nothing about
    completeness. The raw form is framed by HTTP instead: a body cut short fails the request.
    """
    kind = item.get("@odata.type")
    if kind == "#microsoft.graph.referenceAttachment":
        raise AttachmentUnavailableError()  # A link to a cloud file, not a file.
    if max_bytes is None:
        response = await client.get(url + "/$value", headers=headers)
        response.raise_for_status()
        if response.status_code != httpx.codes.OK:  # Partial content is not the file.
            raise AttachmentUnavailableError()
        data = response.content
    else:
        data = await _bounded_get(client, url + "/$value", headers, max_bytes=max_bytes)
    if len(data) > MAX_FETCH_BYTES:
        raise AttachmentUnavailableError()
    content_type = str(item.get("contentType") or DEFAULT_CONTENT_TYPE)
    if kind == "#microsoft.graph.itemAttachment":
        # An attached Outlook item comes as MIME, iCalendar or vCard and needs a matching suffix.
        if not data:
            raise AttachmentUnavailableError()
        suffix = ".ics" if data.startswith(b"BEGIN:VCALENDAR") else ".vcf" if data.startswith(b"BEGIN:VCARD") else ".eml"
        name = name if name.lower().endswith(suffix) else sanitize_name(name)[:200 - len(suffix)] + suffix
        content_type = DEFAULT_CONTENT_TYPE
    return ResolvedAttachment(name=name, content_type=content_type, data=data, attachment_id=str(item["id"]))


def _attached_message(part: EmailMessage) -> bytes:
    """The bytes of an attached mail, which the parser reads as a nested message."""
    inner = part.get_payload(0)
    raw = inner.as_bytes()
    # A transfer-encoded nested message is parsed with its encoded text as the inner body.
    encoding = str(part.get("content-transfer-encoding", "")).strip().lower()
    if encoding == "quoted-printable":
        # An encoded header line ends the parsed headers early, and re-serializing would insert a blank line there.
        if any(isinstance(defect, MissingHeaderBodySeparatorDefect) for defect in inner.defects) and not inner.is_multipart():
            headers = "".join(f"{key}: {value}\n" for key, value in inner.raw_items())
            raw = (headers + inner.get_payload()).encode("ascii", "surrogateescape")
        return quopri.decodestring(raw)
    if encoding == "base64":
        try:
            return base64.b64decode(b"".join(raw.split()), validate=True)
        except (binascii.Error, ValueError):
            raise AttachmentUnavailableError() from None
    return raw


_BASE64_DEFECTS = (InvalidBase64CharactersDefect, InvalidBase64LengthDefect, InvalidBase64PaddingDefect)
_RFC822_SIZE = re.compile(rb"RFC822\.SIZE (\d+)")


def _rfc822_size(data: Any) -> int | None:
    for item in data:
        header = item[0] if isinstance(item, tuple) and item else item
        if isinstance(header, bytes):
            match = _RFC822_SIZE.search(header)
            if match:
                return int(match.group(1))
    return None


def _imap_fetch_attachment(account: MailAccount, message: MailMessage, index: int, name: str, host: str, port: int, password: str,
                           expected: str | None = None, download: bool = False, *, max_bytes: int | None = None) -> ResolvedAttachment:
    """Blocking IMAP read of one attachment part; runs in a worker thread."""
    from api.mail.action_backends import _folder, _message_uid, _ok, _quoted, imap_locatable

    if not imap_locatable(message):
        raise AttachmentUnavailableError()
    connection = transport.open_imap(host, port)
    try:
        service.login_for_original(connection, account.email_address, password)
        listing = _ok(connection.list('""', '"*"')) if message.folder != "INBOX" else []
        _ok(connection.select(_quoted(_folder(message.folder, listing)), readonly=True))
        try:
            uid = _message_uid(connection, message, expected=expected)
        except RuntimeError:
            raise AttachmentUnavailableError() from None
        if not uid.isdigit():
            raise AttachmentUnavailableError()
        # Size first: a message beyond the fetch bound is refused whole, and the full body is then
        # verified against that size, so a truncated read can never become a partial file.
        sized = _ok(connection.uid("FETCH", uid, "(RFC822.SIZE)"))
        size = _rfc822_size(sized)
        _check_fetch_size(size, download=download)
        if size is None:
            raise AttachmentUnavailableError()
        data = _ok(connection.uid("FETCH", uid, "(BODY.PEEK[])"))
        raw = next((item[1] for item in data if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes)), None)
        if raw is None or len(raw) < size:
            raise AttachmentUnavailableError()
        _check_fetch_size(len(raw), download=download)
    finally:
        try:
            connection.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    parsed = BytesParser(policy=policy.default).parsebytes(raw)
    # The sync counts a part as an attachment with or without a file name; retrieval must use the
    # same rule, or unnamed attachments would shift every later index.
    parts = [part for part in parsed.walk() if part.get_filename() or part.get_content_disposition() == "attachment"]
    if len(parts) <= index or not _same_name(parts[index].get_filename(), name):
        raise AttachmentUnavailableError()
    part = parts[index]
    if download and part.get_content_type() in ("message/rfc822", "message/global") and part.is_multipart():
        payload = _attached_message(part)
    else:
        payload = part.get_payload(decode=True)
        # The parser decodes broken Base64 to whatever is left, even to nothing.
        if download and any(isinstance(defect, _BASE64_DEFECTS) for defect in part.defects):
            raise AttachmentUnavailableError()
    if not isinstance(payload, bytes) or (not payload and not download):
        raise AttachmentUnavailableError()
    _check_fetch_size(len(payload), download=download, max_bytes=max_bytes)
    return ResolvedAttachment(name=name, content_type=parts[index].get_content_type() or DEFAULT_CONTENT_TYPE, data=payload)


async def fetch_original(account: MailAccount, message: MailMessage, *, index: int, name: str, draft_id: str | None = None,
                         download: bool = False, max_bytes: int | None = None) -> ResolvedAttachment:
    """Fetch one original attachment of ``message`` from its provider, bounded in size.

    Raises :class:`AttachmentUnavailableError` when the provider no longer serves it, so the
    caller can fail the send before dispatch. A download can pass a smaller ``max_bytes`` limit.
    The fetched content stays in memory.
    """
    if account.auth_type == connectors.CONNECTOR:
        raise AttachmentsUnsupportedError()
    key = draft_id
    if account.provider in {providers.GOOGLE, providers.MICROSOFT} and draft_id in (None, f"original-{index}"):
        entries = indexed_attachments(message)
        if index not in entries or not _same_name(entries[index].get("name"), name):
            raise AttachmentUnavailableError()
        key = entries[index].get("id") if draft_id is None else None
        if key is None and sum(_same_name(entry.get("name"), name) for entry in entries.values()) != 1:
            raise AttachmentUnavailableError()
    credentials = await service.load_credentials(account)
    if account.provider == providers.GOOGLE:
        token = await service.valid_access_token(account, credentials)
        return await _fetch_gmail(message, key, name, token, download, max_bytes=max_bytes)
    if account.provider == providers.MICROSOFT:
        token = await service.valid_access_token(account, credentials)
        return await _fetch_graph(message, key, name, token, download, max_bytes=max_bytes)
    if account.provider == providers.IMAP:
        expected = None
        if message.folder == "INBOX":
            # A bare inbox UID is a reusable message number: without the mailbox generation it
            # could name another mail's attachment.
            expected = message.imap_uidvalidity or await message_access.legacy_imap_uidvalidity(message)
            if not expected:
                raise AttachmentUnavailableError()
        host = credentials["imap_host"]
        await transport.check_mail_host(host)
        password = await service.imap_password(credentials)
        return await asyncio.to_thread(_imap_fetch_attachment, account, message, index, name, host,
                                       int(credentials.get("imap_port", 993)), password, expected, download, max_bytes=max_bytes)
    raise AttachmentsUnsupportedError()
