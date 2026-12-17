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
import time
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from typing import Any
from urllib.parse import quote

import httpx
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage
from env.mail import env as mail_env

from api.mail import connectors, providers, service, transport

logger = logging.getLogger(__name__)

# Upper bound when reading one original attachment back from a provider. Gmail refuses raw
# messages beyond 25 MiB, so a larger original could never be dispatched through it anyway.
MAX_FETCH_BYTES = 25 * 1024 * 1024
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
    """Whether the connector's ``send_email`` tool declares an ``attachments`` argument.

    Cached for a few minutes per connector. A failed tool listing answers "no", so the card says
    attachments are unavailable instead of guessing a payload shape.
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
        schema = next((tool for tool in tools if tool.get("name") == "send_email"), None)
        properties = ((schema or {}).get("input_schema") or {}).get("properties")
        offered = isinstance(properties, dict) and "attachments" in properties
    _tool_cache[provider] = (now, offered)
    return offered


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
        found.append({"id": f"original-{index}", "index": index, "name": name,
                      "size": max(size, 0), "content_type": str(entry.get("content_type") or "")})
    return found


def _decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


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


async def _fetch_gmail(account: MailAccount, message: MailMessage, index: int, name: str, token: str) -> ResolvedAttachment:
    uid = quote(message.provider_uid, safe="")
    async with httpx.AsyncClient(timeout=60, base_url=providers.GMAIL_API) as client:
        headers = {"Authorization": f"Bearer {token}"}
        response = await client.get(f"/messages/{uid}", params={"format": "full"}, headers=headers)
        response.raise_for_status()
        parts = [part for part in _gmail_parts(response.json().get("payload") or {}) if part.get("filename")]
        if len(parts) <= index or parts[index].get("filename") != name:
            raise AttachmentUnavailableError()
        part = parts[index]
        body = part.get("body") or {}
        attachment_id = body.get("attachmentId")
        if not attachment_id:
            raise AttachmentUnavailableError()
        size = body.get("size")
        if isinstance(size, int) and size > MAX_FETCH_BYTES:
            raise AttachmentUnavailableError()
        response = await client.get(f"/messages/{uid}/attachments/{quote(str(attachment_id), safe='')}", headers=headers)
        response.raise_for_status()
        data = _decode(response.json().get("data") or "")
        if len(data) > MAX_FETCH_BYTES:
            raise AttachmentUnavailableError()
        return ResolvedAttachment(name=name, content_type=str(part.get("mimeType") or DEFAULT_CONTENT_TYPE), data=data)


async def _fetch_graph(account: MailAccount, message: MailMessage, index: int, name: str, token: str) -> ResolvedAttachment:
    uid = quote(message.provider_uid, safe="")
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=60, base_url=providers.GRAPH_API) as client:
        response = await client.get(f"/me/messages/{uid}/attachments", headers=headers)
        response.raise_for_status()
        items = [item for item in response.json().get("value", []) if item.get("name")]
        if len(items) <= index or items[index].get("name") != name:
            raise AttachmentUnavailableError()
        item = items[index]
        if isinstance(item.get("size"), int) and item["size"] > MAX_FETCH_BYTES:
            raise AttachmentUnavailableError()
        attachment_id = item.get("id")
        if not attachment_id:
            raise AttachmentUnavailableError()
        response = await client.get(f"/me/messages/{uid}/attachments/{quote(str(attachment_id), safe='')}", headers=headers)
        response.raise_for_status()
        encoded = response.json().get("contentBytes") or ""
        try:
            data = base64.b64decode(encoded)
        except (binascii.Error, ValueError):
            raise AttachmentUnavailableError() from None
        if len(data) > MAX_FETCH_BYTES:
            raise AttachmentUnavailableError()
        return ResolvedAttachment(name=name, content_type=str(item.get("contentType") or DEFAULT_CONTENT_TYPE), data=data)


def _imap_fetch_attachment(account: MailAccount, message: MailMessage, index: int, name: str, host: str, port: int, password: str) -> ResolvedAttachment:
    """Blocking IMAP read of one attachment part; runs in a worker thread."""
    from api.mail.action_backends import _folder, _message_uid, _ok, _quoted, imap_locatable

    if not imap_locatable(message):
        raise AttachmentUnavailableError()
    connection = transport.open_imap(host, port)
    try:
        _ok(connection.login(account.email_address, password))
        listing = _ok(connection.list('""', '"*"')) if message.folder != "INBOX" else []
        _ok(connection.select(_quoted(_folder(message.folder, listing)), readonly=True))
        uid = _message_uid(connection, message)
        if not uid.isdigit():
            raise AttachmentUnavailableError()
        data = _ok(connection.uid("FETCH", uid, f"(BODY.PEEK[]<0.{MAX_FETCH_BYTES}>)"))
        raw = next((item[1] for item in data if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes)), None)
        if raw is None:
            raise AttachmentUnavailableError()
    finally:
        try:
            connection.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    parsed = BytesParser(policy=policy.default).parsebytes(raw)
    parts = [part for part in parsed.walk() if part.get_filename()]
    if len(parts) <= index or parts[index].get_filename() != name:
        raise AttachmentUnavailableError()
    payload = parts[index].get_payload(decode=True)
    if not isinstance(payload, bytes) or not payload or len(payload) > MAX_FETCH_BYTES:
        raise AttachmentUnavailableError()
    return ResolvedAttachment(name=name, content_type=parts[index].get_content_type() or DEFAULT_CONTENT_TYPE, data=payload)


async def fetch_original(account: MailAccount, message: MailMessage, *, index: int, name: str) -> ResolvedAttachment:
    """Fetch one original attachment of ``message`` from its provider, bounded in size.

    Raises :class:`AttachmentUnavailableError` when the provider no longer serves it, so the
    caller can fail the send before dispatch. Never stores the content.
    """
    if account.auth_type == connectors.CONNECTOR:
        raise AttachmentsUnsupportedError()
    credentials = await service.load_credentials(account)
    if account.provider == providers.GOOGLE:
        token = await service.valid_access_token(account, credentials)
        return await _fetch_gmail(account, message, index, name, token)
    if account.provider == providers.MICROSOFT:
        token = await service.valid_access_token(account, credentials)
        return await _fetch_graph(account, message, index, name, token)
    if account.provider == providers.IMAP:
        host = credentials["imap_host"]
        await transport.check_mail_host(host)
        password = await service.imap_password(credentials)
        return await asyncio.to_thread(_imap_fetch_attachment, account, message, index, name, host, int(credentials.get("imap_port", 993)), password)
    raise AttachmentsUnsupportedError()
