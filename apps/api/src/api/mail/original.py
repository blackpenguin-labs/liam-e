"""Fetch a capped original message from its provider without modifying it."""

import asyncio
import base64
import imaplib
import re
from email import policy
from email.parser import BytesParser
from urllib.parse import quote

import httpx
from db.accessors import mail_message as message_access

from api.mail import connectors, providers, service, transport
from api.mail.action_backends import _folder, _headers, _message_uid, _ok, _quoted, imap_locatable
from api.mail.actions import ActionUnsupportedError
from api.mail.seed_ids import is_seed_account

MAX_SOURCE_BYTES = 262_144
# DKIM verification needs the complete original bytes; a larger mail cannot be verified one-click.
MAX_EXACT_BYTES = 1_048_576


class ImapOriginalMissing(RuntimeError):
    """The selected mailbox returned no data for the requested UID."""


def available(account, message) -> bool:
    return bool(account and not is_seed_account(account.id) and account.auth_type != connectors.CONNECTOR
                and (account.provider in (providers.GOOGLE, providers.MICROSOFT)
                     or (account.provider == providers.IMAP and imap_locatable(message))))


def parse_headers(raw: bytes) -> list[dict[str, str]]:
    block = re.split(rb'\r?\n\r?\n', raw, maxsplit=1)[0]
    try:
        parsed = BytesParser(policy=policy.default).parsebytes(block + b'\r\n\r\n', headersonly=True)
        return [{"name": name, "value": str(value)} for name, value in parsed.items()]
    except Exception:
        return []


def _imap_fetch(account, message, host, port, password, max_bytes, expected=None, *, exact=False):
    connection = transport.open_imap(host, port)
    try:
        service.login_for_original(connection, account.email_address, password)
        listing = _ok(connection.list('""', '"*"')) if message.folder != "INBOX" else []
        folder = _folder(message.folder, listing)
        _ok(connection.select(_quoted(folder), readonly=True))
        uid = _message_uid(connection, message, expected=expected)
        if not uid.isdigit():
            raise ActionUnsupportedError()
        data = _ok(connection.uid("FETCH", uid, f"(RFC822.SIZE BODY.PEEK[]<0.{max_bytes}>)"))
        # imaplib returns [None] for a successful UID FETCH without an untagged FETCH response.
        if data in ([], [None]):
            raise ImapOriginalMissing("Missing IMAP message")
        body = next((item[1] for item in data if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes)), None)
        if body is None:
            raise RuntimeError("Incomplete IMAP message")
        # Servers may report the size before or after the body literal, so look at everything but the literal.
        parts = [item[0] if isinstance(item, tuple) else item for item in data]
        size = re.search(rb'RFC822\.SIZE\s+(\d+)', b" ".join(part for part in parts if isinstance(part, bytes)), re.I)
        body = body[:max_bytes]
        if size:
            declared = int(size.group(1))
            if exact and len(body) < declared <= max_bytes:
                raise RuntimeError("Incomplete IMAP message")
            # A literal shorter than the declared size is a short read: an incomplete original,
            # which must never be verified as complete.
            truncated = len(body) < declared
        else:
            truncated = len(body) >= max_bytes
        return body, truncated
    finally:
        try:
            connection.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


async def fetch_raw(account, message, *, max_bytes: int = MAX_SOURCE_BYTES, exact: bool = False) -> tuple[bytes, bool]:
    """Fetch the capped raw source bytes of the original without modifying the message.

    Returns (raw, truncated). With ``exact=True`` the bytes are never reconstructed from
    metadata (Gmail always answers ``format=raw``), because DKIM verification only accepts
    the complete original; a mail larger than ``max_bytes`` comes back truncated and must
    not be verified. Callers that only display the source go through ``fetch``. For an IMAP
    inbox row the mailbox generation (UIDVALIDITY) is resolved first — from the row or the
    committed sync cursor — and an unknown or changed generation is rejected before anything
    is fetched, because a bare UID is a reusable message number. Raises
    ActionUnsupportedError where the original is not available.
    """
    if not available(account, message):
        raise ActionUnsupportedError()
    if account.provider == providers.IMAP:
        credentials = await service.load_credentials(account)
        host = credentials["imap_host"]
        await transport.check_mail_host(host)
        password = await service.imap_password(credentials)
        expected = None
        if message.folder == "INBOX":
            # An older inbox row may carry no mailbox generation of its own: resolve it from the
            # committed sync cursor. Without a known generation the provider UID is a reusable
            # message number, not an identity, so the original is never fetched by it; a changed
            # generation is rejected inside the fetch, before anything is read.
            expected = getattr(message, "imap_uidvalidity", None) or await message_access.legacy_imap_uidvalidity(message)
            if not expected:
                raise ActionUnsupportedError()
        raw, truncated = await asyncio.to_thread(_imap_fetch, account, message, host, int(credentials.get("imap_port", 993)), password, max_bytes, expected, exact=exact)
    else:
        headers = await _headers(account)
        uid = quote(message.provider_uid, safe='')
        if account.provider == providers.GOOGLE:
            async with httpx.AsyncClient(timeout=30, base_url=providers.GMAIL_API, headers=headers) as client:
                path = f"/messages/{uid}"
                response = await client.get(path, params={"format": "minimal", "fields": "sizeEstimate"})
                response.raise_for_status()
                if response.json()["sizeEstimate"] > (max_bytes if exact else 1_048_576):
                    if exact:
                        # Too large to verify: report it truncated without downloading the original.
                        return b"", True
                    response = await client.get(path, params={"format": "metadata"})
                    response.raise_for_status()
                    entries = response.json().get("payload", {}).get("headers", [])
                    raw = b"\r\n".join((entry["name"] + ": " + entry["value"]).encode("utf-8") for entry in entries)[:max_bytes]
                    return raw, True
                response = await client.get(path, params={"format": "raw", "fields": "raw"})
                response.raise_for_status()
                encoded = response.json()["raw"]
                decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
                raw, truncated = decoded[:max_bytes], len(decoded) > max_bytes
        else:
            async with httpx.AsyncClient(timeout=30, base_url=providers.GRAPH_API, headers=headers) as client:
                async with client.stream("GET", f"/me/messages/{uid}/$value") as response:
                    response.raise_for_status()
                    data = bytearray()
                    truncated = False
                    async for chunk in response.aiter_bytes():
                        remaining = max_bytes - len(data)
                        data.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            truncated = True
                            break
                    raw = bytes(data)
    return raw, truncated


async def fetch(account, message):
    raw, truncated = await fetch_raw(account, message)
    return {"headers": parse_headers(raw), "source": raw.decode("utf-8", errors="replace"), "truncated": truncated}
