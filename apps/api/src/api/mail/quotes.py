"""Prepare the confirmed quote without exposing original HTML to chat or the editor."""

import asyncio
import base64
import hashlib
import json
import re
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html import escape
from typing import Any, Literal
from urllib.parse import unquote

import nh3
from db.models.mail_account import MailAccount
from db.models.mail_message import MailMessage

from api.mail import attachments, connectors, original

QuoteFormat = Literal["plain", "html", "source"]


class QuoteUnavailable(Exception):
    """The original cannot be included as advertised. Nothing has been dispatched."""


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
_MAX_HTML = 2_000_000


def sanitize(html: str) -> tuple[str, set[str]]:
    if len(html) > _MAX_HTML:
        raise QuoteUnavailable()
    cids: set[str] = set()
    invalid_cid = False

    def attribute(_tag: str, name: str, value: str) -> str | None:
        nonlocal invalid_cid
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
                if not _CID.fullmatch(cid):
                    invalid_cid = True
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
    if invalid_cid or not clean.strip() or len(cids) > attachments.limits()[1]:
        raise QuoteUnavailable()
    return clean, cids


def graph_images(items: list[dict[str, Any]], cids: set[str], quote: Quote) -> dict[str, str]:
    """Only referenced inline raster images may bypass ordinary file selection."""
    found: dict[str, str] = {}
    per_file, _, maximum = attachments.limits()
    total = 0
    for item in items:
        cid = str(item.get("contentId") or "").strip("<>")
        if item.get("isInline") is not True or cid not in cids:
            continue
        kind = str(item.get("contentType", "")).lower()
        if (kind not in IMAGE_TYPES or cid in found
                or attachments.sanitize_name(item.get("name")) in quote.excluded_names):
            raise QuoteUnavailable()
        size = item.get("size", 0)
        if "contentBytes" in item:
            if not isinstance(item["contentBytes"], str) or len(item["contentBytes"]) > 4 * ((per_file + 2) // 3):
                raise QuoteUnavailable()
            try:
                data = base64.b64decode(item["contentBytes"], validate=True)
            except (ValueError, TypeError):
                raise QuoteUnavailable() from None
            if attachments.viewable_type(data) != kind:
                raise QuoteUnavailable()
            size = len(data)
        if not isinstance(size, int) or not 0 <= size <= per_file:
            raise QuoteUnavailable()
        total += size
        if total > maximum:
            raise QuoteUnavailable()
        found[cid] = str(item["id"])
    if found.keys() != cids:
        raise QuoteUnavailable()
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


MimeQuote = tuple[str, dict[str, attachments.ResolvedAttachment]]


def _from_source(raw: bytes, message: MailMessage, quote: Quote, stored: tuple[str, set[str]] | None) -> MimeQuote | None:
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
    clean, cids = stored
    images = {}
    total = 0
    per_file, _, maximum = attachments.limits()
    for part in _parts(parsed):
        cid = str(part.get("Content-ID", "")).strip("<>")
        if cid not in cids:
            continue
        data = part.get_payload(decode=True)
        name = attachments.sanitize_name(part.get_filename())
        if (cid in images or name in quote.excluded_names or not data or part.defects or len(data) > per_file
                or part.get_content_type() not in IMAGE_TYPES or attachments.viewable_type(data) != part.get_content_type()):
            raise QuoteUnavailable()
        total += len(data)
        if total > maximum:
            raise QuoteUnavailable()
        images[cid] = attachments.ResolvedAttachment(name, part.get_content_type(), data)
    if images.keys() != cids:
        raise QuoteUnavailable()
    return clean, images


async def mime_quote(account: MailAccount, message: MailMessage, quote: Quote) -> MimeQuote | None:
    """Use complete stored HTML locally. Only an unknown body or CID needs the exact MIME."""
    try:
        if message.html_status == "available" and message.body_html:
            stored = sanitize(message.body_html)
            if not stored[1]:
                return stored[0], {}
        else:
            stored = None
        raw, truncated = await original.fetch_raw(account, message, exact=True, max_bytes=attachments.MAX_FETCH_BYTES)
        if truncated:
            raise QuoteUnavailable()
        return await asyncio.to_thread(_from_source, raw, message, quote, stored)
    except Exception:
        # A failed read or decode is a certain pre-dispatch failure. Provider diagnostics
        # and decoding errors can contain private text.
        raise QuoteUnavailable() from None


async def add_alternative(mail: EmailMessage, account: MailAccount, message: MailMessage, quote: Quote,
                          owner: str) -> list[attachments.ResolvedAttachment]:
    result = await mime_quote(account, message, quote)
    if result is None:
        return []
    clean, images = result
    attribution = escape(quote.text.partition("\n")[0])
    mail.add_alternative(f"{owner_html(owner)}<div>{attribution}</div><blockquote>{clean}</blockquote>", subtype="html")
    html = mail.get_payload()[-1]
    for cid, image in images.items():
        html.add_related(image.data, maintype="image", subtype=image.content_type.split("/")[1],
                         cid=f"<{cid}>", disposition="inline")
    return list(images.values())
