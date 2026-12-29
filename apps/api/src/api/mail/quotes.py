"""Prepare the confirmed quote without exposing original HTML to chat or the editor."""

import asyncio
import base64
import hashlib
import imaplib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html import escape
from typing import AbstractSet, Any, Literal
from urllib.parse import unquote

import httpx
import nh3
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import attachments, connectors, netguard, original, service, transport
from api.mail.sync_types import attachment_key

QuoteFormat = Literal["plain", "html", "source"]


class QuoteUnavailable(Exception):
    """The original cannot be included as advertised. Nothing has been dispatched."""


ReadFailure = Literal["credentials_invalid", "provider_timeout", "provider_rate_limited", "quote_read_failed", "host_not_allowed"]


class QuoteReadError(Exception):
    """A provider read failed before dispatch. Only the public cause leaves the read."""

    def __init__(self, code: ReadFailure):
        self.code = code
        super().__init__(code)


@contextmanager
def provider_read() -> Iterator[None]:
    """Scope retryable errors to reads. A lost write response must never reopen a card."""
    try:
        yield
    except service.CredentialError:
        raise QuoteReadError("credentials_invalid") from None
    except (TimeoutError, httpx.TimeoutException):
        raise QuoteReadError("provider_timeout") from None
    except httpx.HTTPStatusError as error:
        from api.mail.drafts import authentication_failed

        if authentication_failed(error):
            raise QuoteReadError("credentials_invalid") from None
        if error.response.status_code == 429:
            raise QuoteReadError("provider_rate_limited") from None
        if error.response.status_code in {408, 504}:
            raise QuoteReadError("provider_timeout") from None
        raise QuoteReadError("quote_read_failed") from None
    except (httpx.RequestError, OSError, imaplib.IMAP4.error, netguard.ResolutionFailedError):
        raise QuoteReadError("quote_read_failed") from None
    except (transport.MailHostNotAllowedError, netguard.BlockedAddressError):
        raise QuoteReadError("host_not_allowed") from None


def preview_format(account: MailAccount, message: MailMessage) -> QuoteFormat:
    if account.auth_type == connectors.CONNECTOR or message.html_status == "absent":
        return "plain"
    if message.html_status in {"available", "too_large"}:
        return "html"
    return "source"


def revision(message: MailMessage) -> str:
    """Bind the preview to the delivery and stored HTML, including changes invisible in text."""
    fields = (message.account_id, message.id, message.provider_uid, message.imap_uidvalidity,
              message.rfc_message_id, message.html_status, message.body_html)
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


@dataclass(frozen=True)
class Quote:
    text: str
    format: QuoteFormat
    excluded_names: frozenset[str] = frozenset()
    excluded_ids: frozenset[str] = frozenset()

    def plain(self, owner: str) -> str:
        return owner + "\n\n" + self.text if self.text else owner


def owner_html(text: str) -> str:
    lines = escape(text).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    return f"<div>{lines}</div><br>"


# Allow common mail layout and typography, with literal CSS values only. In particular
# no positioning, URL functions, escapes, comments, custom properties or expressions.
_STYLES = set("""
    color background-color font-family font-size font-weight font-style line-height
    text-align text-decoration vertical-align white-space word-break width min-width max-width
    height min-height max-height border-collapse border-spacing table-layout
""".split()) | {f"{prop}{side}" for prop in ("border", "padding", "margin") for side in ("", "-top", "-right", "-bottom", "-left")}
_LITERAL = re.compile(r"""[a-zA-Z0-9 #.,%'"_-]+|rgba?\([0-9.,% ]+\)""")
_CID = re.compile(r"[a-zA-Z0-9._+@=-]{1,250}")
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
# Independent of the number of files the owner can upload to a card.
MAX_INLINE_IMAGES = 100
_MAX_HTML = 2_000_000


@dataclass(frozen=True)
class Sanitized:
    html: str
    cids: set[str]
    omitted: bool

    def resolved_html(self, resolved: AbstractSet[str]) -> str:
        """Drop unresolved sources through the HTML parser, preserving alt text and layout."""
        if self.cids == resolved:
            return self.html
        return sanitize(self.html, resolved=resolved).html


def sanitize(html: str, *, resolved: AbstractSet[str] | None = None) -> Sanitized:
    if resolved is None and (len(html) > _MAX_HTML or len(html.encode("utf-8")) > _MAX_HTML):
        raise attachments.MessageSizeError("quote_too_large")
    cids: set[str] = set()
    omitted = False

    def attribute(_tag: str, name: str, value: str) -> str | None:
        nonlocal omitted
        if name == "style":
            safe = []
            for declaration in value.split(";"):
                prop, _, literal = declaration.partition(":")
                prop, literal = prop.lower().strip(), literal.strip()
                if prop in _STYLES and _LITERAL.fullmatch(literal):
                    safe.append(f"{prop}: {literal}")
            return "; ".join(safe) or None
        if name == "href" and not value.strip().lower().startswith(("https://", "http://", "mailto:", "tel:")):
            return None
        if name == "src":
            value = value.strip()
            if value.lower().startswith("cid:"):
                cid = unquote(value[4:])
                if (not _CID.fullmatch(cid) or (resolved is not None and cid not in resolved)
                        or (cid not in cids and len(cids) >= MAX_INLINE_IMAGES)):
                    omitted = True
                    return None
                cids.add(cid)
                return "cid:" + cid
            if not value.lower().startswith(("https://", "http://")):
                return None
        return value

    clean = nh3.clean(
        html, tags=set("""
            a b blockquote br caption center code col colgroup dd del div dl dt em font
            h1 h2 h3 h4 h5 h6 hr i img li ol p pre s small span strong sub sup table
            tbody td tfoot th thead tr u ul
        """.split()),
        attributes={
            "*": {"style", "title", "align", "valign", "width", "height", "bgcolor", "dir"},
            "a": {"href"}, "img": {"src", "alt", "border"}, "font": {"color", "face", "size"},
            "table": {"border", "cellpadding", "cellspacing"}, "td": {"colspan", "rowspan"},
            "th": {"colspan", "rowspan"}, "ol": {"start", "type"},
        },
        clean_content_tags={"script", "style", "template", "title", "iframe", "object", "svg", "math", "form"},
        attribute_filter=attribute, url_schemes={"http", "https", "mailto", "tel", "cid"}, url_relative="deny",
    )
    if not clean.strip():
        raise QuoteUnavailable()
    return Sanitized(clean, cids, omitted)


def graph_images(items: list[dict[str, Any]], cids: set[str], quote: Quote) -> dict[str, tuple[str, int]]:
    """Only referenced inline raster images may bypass ordinary file selection."""
    found: dict[str, tuple[str, int]] = {}
    per_file, _, maximum = attachments.limits()
    total = 0
    for item in items:
        cid = str(item.get("contentId") or "").strip("<>")
        if item.get("isInline") is not True or cid not in cids:
            continue
        kind = str(item.get("contentType", "")).lower()
        name = item.get("name")
        if (kind not in IMAGE_TYPES or cid in found or (name is not None and not isinstance(name, str))
                or attachments.sanitize_name(name) in quote.excluded_names
                or attachment_key(item.get("id")) in quote.excluded_ids):
            continue
        size = item.get("size")
        if "contentBytes" in item:
            if not isinstance(item["contentBytes"], str) or len(item["contentBytes"]) > 4 * ((per_file + 2) // 3):
                continue
            try:
                data = base64.b64decode(item["contentBytes"], validate=True)
            except (ValueError, TypeError):
                continue
            if attachments.viewable_type(data) != kind:
                continue
            size = len(data)
        if type(size) is not int or not 0 < size <= min(per_file, maximum - total):
            continue
        total += size
        found[cid] = (str(item["id"]), size)
    return found


def _parts(message: EmailMessage):
    """Do not search inside attached messages or other attached containers."""
    if message.is_attachment() or message.get_content_maintype() == "message":
        return
    if message.is_multipart():
        for child in message.iter_parts():
            yield from _parts(child)
    else:
        yield message


@dataclass(frozen=True)
class MimeQuote:
    html: str
    images: dict[str, attachments.ResolvedAttachment]
    omitted: bool


def _from_source(raw: bytes, message: MailMessage, quote: Quote, stored: Sanitized | None) -> MimeQuote | None:
    parsed = BytesParser(policy=policy.default).parsebytes(raw)
    if parsed.defects or not raw.strip():
        raise QuoteUnavailable()
    identifier = str(parsed.get("Message-ID", "")).strip("<>")
    if identifier and message.rfc_message_id and identifier != message.rfc_message_id.strip("<>"):
        raise QuoteUnavailable()
    if stored is None:
        part = parsed.get_body(preferencelist=("html",))
        if part is None:
            if quote.format == "source" and parsed.get_body(preferencelist=("plain",)) is not None:
                return None
            raise QuoteUnavailable()
        html = part.get_content(errors="strict")
        if part.defects:
            raise QuoteUnavailable()
        stored = sanitize(html)
    cids = stored.cids
    images = {}
    total = 0
    per_file, _, maximum = attachments.limits()
    for part in _parts(parsed):
        cid = str(part.get("Content-ID", "")).strip("<>")
        if cid not in cids or cid in images or part.get_content_type() not in IMAGE_TYPES:
            continue
        name = attachments.sanitize_name(part.get_filename())
        if name in quote.excluded_names:
            continue
        data = part.get_payload(decode=True)
        if (not data or part.defects or len(data) > min(per_file, maximum - total)
                or attachments.viewable_type(data) != part.get_content_type()):
            continue
        total += len(data)
        images[cid] = attachments.ResolvedAttachment(name, part.get_content_type(), data)
    return MimeQuote(stored.resolved_html(images.keys()), images, stored.omitted or cids != images.keys())


async def mime_quote(account: MailAccount, message: MailMessage, quote: Quote) -> MimeQuote | None:
    """Use complete stored HTML locally. Only an unknown body or CID needs the exact MIME."""
    try:
        if message.html_status == "available" and message.body_html:
            stored = sanitize(message.body_html)
            if not stored.cids:
                return MimeQuote(stored.html, {}, stored.omitted)
        else:
            stored = None
        try:
            with provider_read():
                raw, truncated = await original.fetch_raw(account, message, exact=True, max_bytes=attachments.MAX_FETCH_BYTES)
        except original.ActionUnsupportedError:
            raise QuoteUnavailable() from None
        except RuntimeError:
            # IMAP can refuse a command or return no literal without a transport error.
            raise QuoteReadError("quote_read_failed") from None
        if truncated:
            raise attachments.MessageSizeError("quote_too_large")
        return await asyncio.to_thread(_from_source, raw, message, quote, stored)
    except (QuoteReadError, attachments.MessageSizeError):
        raise
    except Exception:
        # A malformed or incomplete source can contain private text.
        raise QuoteUnavailable() from None


async def add_alternative(mail: EmailMessage, account: MailAccount, message: MailMessage, quote: Quote,
                          owner: str) -> list[attachments.ResolvedAttachment]:
    result = await mime_quote(account, message, quote)
    if result is None:
        return []
    attribution = escape(quote.text.partition("\n")[0])
    mail.add_alternative(f"{owner_html(owner)}<div>{attribution}</div><blockquote>{result.html}</blockquote>", subtype="html")
    html = mail.get_payload()[-1]
    for cid, image in result.images.items():
        html.add_related(image.data, maintype="image", subtype=image.content_type.split("/")[1],
                         cid=f"<{cid}>", disposition="inline")
    return list(result.images.values())
