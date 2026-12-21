"""Detect newsletter senders and execute supported unsubscribe methods."""

import asyncio
import ipaddress
import json
import logging
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx
from db.accessors import mail_account, mail_message
from db.models.mail_account import MailAccount

from api.mail import actions, connector_write_results as write_result, connectors, dkimcheck, headers, netguard, original, send
from api.mail.seed_ids import is_seed_account

logger = logging.getLogger(__name__)
UnsubscribeMethod = Literal['one_click', 'mailto', 'link', 'none']
MAILTO_TEXT_LIMIT = 200


@dataclass
class NewsletterSender:
    sender_id: str
    account_id: str
    address: str
    display_name: str
    total: int
    unread: int
    last_read_at: datetime | None
    method: UnsubscribeMethod
    link: str | None


@dataclass
class MailtoTarget:
    recipient: str
    subject: str
    body: str


@dataclass
class UnsubscribeOutcome:
    sender_id: str
    status: Literal['done', 'manual', 'failed']
    link: str | None = None
    archived_action_ids: list[str] = field(default_factory=list)
    error_code: str | None = None


def one_click_url_usable(url: str | None) -> bool:
    """Whether a one-click request may go to ``url``: HTTPS with a host and a numeric port, and no
    credentials in the URL, as ``netguard`` requires at confirmation."""
    try:
        parts = urlsplit(url or '')
        parts.port  # noqa: B018 - raises ValueError for a port that is not a number
    except ValueError:
        return False
    if parts.scheme != 'https' or not parts.hostname or parts.username is not None or parts.password is not None:
        return False
    try:
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        return True  # a name; netguard resolves and checks it at confirmation
    return netguard.is_public_ip(parts.hostname)


def _link_url_usable(url: str | None) -> bool:
    """Whether ``url`` can be offered as a manual unsubscribe link: a web scheme, a host, a
    numeric port and no credentials."""
    try:
        parts = urlsplit(url or '')
        parts.port  # noqa: B018 - raises ValueError for a port that is not a number
    except ValueError:
        return False
    return parts.scheme in ('http', 'https') and bool(parts.hostname) and parts.username is None and parts.password is None


def route_usable(method: str, link: str | None) -> bool:
    """Whether a sender's unsubscribe route can be confirmed: one-click as netguard accepts it,
    a link with a web scheme and a host, a mailto the app can parse."""
    if method == 'one_click':
        return one_click_url_usable(link)
    if method == 'link':
        return _link_url_usable(link)
    if method == 'mailto':
        return parse_mailto(link) is not None
    return False


def unsubscribe_method(list_unsubscribe: str, list_unsubscribe_post: str, *, allow_one_click: bool = True) -> tuple[UnsubscribeMethod, str | None]:
    """The route a single mail's headers give. ``allow_one_click`` is False once the mail's
    DKIM check did not pass: RFC 8058 one-click then falls back to mailto or a manual link."""
    uris = headers.parse_list_unsubscribe(list_unsubscribe)
    https = next((u for u in uris if u.lower().startswith('https://')), None)
    if allow_one_click and list_unsubscribe_post.strip() == 'List-Unsubscribe=One-Click' and https and one_click_url_usable(https):
        return 'one_click', https
    mailto = next((u for u in uris if u.lower().startswith('mailto:') and parse_mailto(u) is not None), None)
    if mailto:
        return 'mailto', mailto
    # A manual link only where it can be offered; a broken one-click URL never falls back to it.
    link = next((u for u in uris if u.lower().startswith(('https://', 'http://')) and _link_url_usable(u)
                 and not (u == https and list_unsubscribe_post.strip() == 'List-Unsubscribe=One-Click')), None)
    if link:
        return 'link', link
    return 'none', None


def _clean_mailto_text(value: str | None) -> str:
    """Flatten an attacker-controlled header value to one short, printable line."""
    if value is None:
        return 'unsubscribe'
    printable = ''.join(' ' if unicodedata.category(char).startswith('C') else char for char in value)
    text = ' '.join(printable.split())[:MAILTO_TEXT_LIMIT]
    return text or 'unsubscribe'


def parse_mailto(link: str | None) -> MailtoTarget | None:
    """Split a ``List-Unsubscribe`` mailto URI into a safe, bounded target.

    The recipient is validated, ``subject``/``body`` are sanitized and capped so a
    hostile header cannot make the user's account send arbitrary text. Never raises:
    malformed URIs (e.g. an invalid IPv6 authority) yield ``None``.
    """
    if not link:
        return None
    try:
        uri = urlsplit(link)
        if uri.scheme.lower() != 'mailto':
            return None
        recipient = unquote(uri.path)
        if not recipient or '@' not in recipient or any(c.isspace() or c == ',' for c in recipient):
            return None
        query: dict[str, str] = {}
        for key, value in parse_qsl(uri.query, keep_blank_values=True):
            query.setdefault(key.lower(), value)
    except ValueError:
        return None
    return MailtoTarget(recipient, _clean_mailto_text(query.get('subject')), _clean_mailto_text(query.get('body')))


def _route_for(list_unsubscribe: str, list_unsubscribe_post: str, older_headers, *, allow_one_click: bool) -> tuple[UnsubscribeMethod, str | None]:
    """The route of one sender: from the newest mail's headers, and only if that gives no
    usable route from the newest older mail that does. One-click comes only from the newest
    mail — older mails have no verified original at hand, so they never give one-click."""
    method, link = unsubscribe_method(list_unsubscribe, list_unsubscribe_post, allow_one_click=allow_one_click)
    if route_usable(method, link):
        return method, link
    for older_unsubscribe, older_post in older_headers:
        older_method, older_link = unsubscribe_method(older_unsubscribe, older_post, allow_one_click=False)
        if route_usable(older_method, older_link):
            return older_method, older_link
    return 'none', None


async def _one_click_dkim_ok(account: MailAccount | None, account_id: str, sender_address: str, *, chat_only: bool) -> bool:
    """Whether the sender's newest inbox mail — the one whose headers carry the one-click URL —
    has a valid DKIM signature covering both List-Unsubscribe headers from a domain aligned
    with the sender's. The original is fetched read-only (the path behind ``mail_message_original``);
    without it (e.g. a connector account), on any fetch or verification error, or on a failed
    signature the answer is False. Never logs header values or addresses, only the error type."""
    if account is None:
        return False
    try:
        message = await mail_message.newest_inbox_from_sender(account_id, sender_address, chat_only=chat_only)
        if message is None or not original.available(account, message):
            return False
        raw, _truncated = await original.fetch_raw(account, message)
    except Exception as error:
        logger.warning('%s', type(error).__name__)
        return False
    return await asyncio.to_thread(dkimcheck.one_click_verified, raw, sender_address)


async def find_newsletters(*, chat_only: bool = False, account_ids: list[str] | None = None,
                           sender_address: str | None = None, verify_one_click: bool = False) -> list[NewsletterSender]:
    rows = await mail_message.newsletter_senders(account_ids=account_ids, chat_only=chat_only, sender_address=sender_address)
    accounts = {a.id: a for a in await mail_account.list_accounts()}
    connector_ids = {a.id for a in accounts.values() if a.auth_type == connectors.CONNECTOR}
    result = []
    for row in rows:
        # With verify_one_click, a one-click candidate needs the newest mail's DKIM check to
        # pass; without it (the polling summary only counts senders) the header-derived route
        # is listed as is.
        allow_one_click = True
        if verify_one_click and unsubscribe_method(row.list_unsubscribe, row.list_unsubscribe_post)[0] == 'one_click':
            allow_one_click = await _one_click_dkim_ok(
                accounts.get(row.account_id), row.account_id, row.sender_address, chat_only=chat_only)
        method, link = _route_for(row.list_unsubscribe, row.list_unsubscribe_post, row.older_headers, allow_one_click=allow_one_click)
        if not row.list_unsubscribe and method == 'none':
            try:
                labels = json.loads(row.labels_json)
            except (ValueError, TypeError):
                labels = []
            # Only the promotions category counts: CATEGORY_UPDATES also holds order and account mail.
            if row.account_id not in connector_ids or not isinstance(labels, list) or 'CATEGORY_PROMOTIONS' not in labels:
                continue
            method, link = 'none', None
        result.append(NewsletterSender(f'{row.account_id}|{row.sender_address}', row.account_id, row.sender_address, headers.sender_name(row.sender_display) or row.sender_address, row.total, row.unread, row.last_read_at, method, link))
    return result


async def sender_by_id(sender_id: str, *, chat_only: bool = False) -> NewsletterSender | None:
    parts = sender_id.split('|', 1)
    if len(parts) != 2 or not all(parts):
        return None
    # Cards and confirmation both resolve through here, so both apply the same DKIM rule:
    # a card is never offered for a one-click route that confirmation would refuse.
    return next((s for s in await find_newsletters(account_ids=[parts[0]], chat_only=chat_only, sender_address=parts[1], verify_one_click=True) if s.address == parts[1]), None)


async def unsubscribe(sender: NewsletterSender, account: MailAccount) -> UnsubscribeOutcome:
    outcome = UnsubscribeOutcome(sender.sender_id, 'failed')
    if is_seed_account(account.id) or is_seed_account(sender.account_id):
        outcome.error_code = 'unsubscribe_blocked'
        return outcome
    if sender.method == 'one_click':
        # RFC 8058: the one-click POST goes only to a URL whose message carries a valid DKIM
        # signature covering both List-Unsubscribe headers from an aligned domain. Re-checked
        # here, at the last moment before the POST; without a passing check nothing is sent
        # and nothing is archived.
        if not await _one_click_dkim_ok(account, sender.account_id, sender.address, chat_only=True):
            outcome.error_code = 'unsubscribe_unverified'
            return outcome
        try:
            status = await netguard.safe_https_post(sender.link, data='List-Unsubscribe=One-Click')
            if 200 <= status < 300:
                outcome.status = 'done'
            else:
                outcome.error_code = 'unsubscribe_rejected'
        except netguard.BlockedAddressError:
            outcome.error_code = 'unsubscribe_blocked'
        except (httpx.HTTPError, OSError):
            outcome.error_code = 'unsubscribe_unreachable'
    elif sender.method == 'mailto':
        target = parse_mailto(sender.link)
        if target is None:
            outcome.error_code = 'unsubscribe_invalid'
            return outcome
        try:
            await send.send_message(account, to=[target.recipient], subject=target.subject, body=target.body)
            outcome.status = 'done'
        except write_result.PermissionMissing as error:
            outcome.error_code = error.code
        except Exception as error:
            logger.warning('%s', type(error).__name__)
            outcome.error_code = 'unsubscribe_send_failed'
    else:
        outcome.status = 'manual'
        outcome.link = sender.link if sender.method == 'link' else None
    if outcome.status != 'failed':
        for message_id in await mail_message.message_ids_from_sender(sender.account_id, sender.address):
            try:
                action = await actions.apply_action(message_id, 'archive')
                outcome.archived_action_ids.append(action.id)
            except Exception as error:
                logger.warning('%s', type(error).__name__)
    return outcome
