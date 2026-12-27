"""Detect newsletter senders and execute supported unsubscribe methods."""

import asyncio
import ipaddress
import json
import logging
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Literal
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx
from db.accessors import mail_account, mail_message, mail_unsubscribe_attempt as attempts
from db.models.mail_account import MailAccount
from env.mail_unsubscribe_grace_days import env
from pydantic import BaseModel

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
    # Set when the one-click check could not run (original unavailable or not fetchable complete,
    # verification error): no route is offered then, and confirmation fails without sending
    # or archiving anything.
    error_code: str | None = None
    # The message whose original supplied the one-click route; confirmation re-verifies exactly
    # this message and posts only its signed URL.
    message_id: str | None = None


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


def _route_for_headers(list_unsubscribe: str, list_unsubscribe_post: str, older_headers) -> tuple[UnsubscribeMethod, str | None]:
    """The header-derived route of one sender without verification: from the newest mail's
    headers, and only if that gives no usable route from the newest older mail that does."""
    method, link = unsubscribe_method(list_unsubscribe, list_unsubscribe_post)
    if route_usable(method, link):
        return method, link
    for older_unsubscribe, older_post in older_headers:
        older_method, older_link = unsubscribe_method(older_unsubscribe, older_post, allow_one_click=False)
        if route_usable(older_method, older_link):
            return older_method, older_link
    return 'none', None


async def _check_original_one_click(account: MailAccount | None, message, sender_address: str) -> tuple[dkimcheck.OneClickProof | None, bool]:
    """Fetch the exact original of ``message`` read-only (the path behind ``mail_message_original``)
    and verify its one-click DKIM signature over both List-Unsubscribe headers.

    Returns (proof, error): error=True when the original is unavailable, cannot be fetched
    complete (only complete bytes are ever verified; a truncated or reconstructed message does
    not pass), or the verification itself errors — that state is kept, it is not a verdict on
    the message. Never logs header values or addresses, only the error type.
    """
    if account is None or message is None or not original.available(account, message):
        return None, True
    try:
        raw, truncated = await original.fetch_raw(account, message, max_bytes=original.MAX_EXACT_BYTES, exact=True)
    except Exception as error:
        logger.warning('%s', type(error).__name__)
        return None, True
    if truncated:
        return None, True
    try:
        proof = await asyncio.to_thread(dkimcheck.check_one_click, raw, sender_address)
    except dkimcheck.VerificationError:
        return None, True
    except Exception as error:
        # Any other verifier failure is operational, not a verdict: keep the error state.
        logger.warning('%s', type(error).__name__)
        return None, True
    return proof, False


async def _verified_one_click(account: MailAccount | None, message, sender_address: str) -> tuple[dkimcheck.OneClickProof | None, str | None]:
    """The verified one-click route of one exact message: (proof, error_code). A proof is only
    returned when its signed URL also passes the same netguard checks the POST will face;
    error_code is set when the check could not run at all."""
    proof, error = await _check_original_one_click(account, message, sender_address)
    if error:
        return None, 'unsubscribe_unverified'
    if proof is None:
        return None, None
    if not one_click_url_usable(proof.url):
        return None, 'unsubscribe_blocked'
    return proof, None


async def _resolve_route(account: MailAccount | None, row, *, chat_only: bool) -> tuple[UnsubscribeMethod, str | None, str | None, str | None]:
    """The DKIM-verified route of one sender: the newest mail first, then older mails newest
    first. One-click comes only from a mail whose own original carries a valid signature over
    both unsubscribe headers from an aligned domain — including an older mail, verified
    against its own original. Returns (method, link, error_code, message_id): message_id is
    the message whose original supplied a one-click route. A verification error keeps its
    error state (no route at all) instead of falling back, so no route is offered that was
    not checked."""
    method, link = unsubscribe_method(row.list_unsubscribe, row.list_unsubscribe_post)
    if method == 'one_click':
        message = await mail_message.newest_inbox_from_sender(row.account_id, row.sender_address, chat_only=chat_only)
        proof, error_code = await _verified_one_click(account, message, row.sender_address)
        if error_code is not None:
            return 'none', None, error_code, None
        if proof is not None:
            return 'one_click', proof.url, None, getattr(message, 'id', None)
        method, link = unsubscribe_method(row.list_unsubscribe, row.list_unsubscribe_post, allow_one_click=False)
    if route_usable(method, link):
        return method, link, None, None
    for index, (older_unsubscribe, older_post) in enumerate(row.older_headers):
        older_method, older_link = unsubscribe_method(older_unsubscribe, older_post)
        if older_method == 'one_click':
            if index < len(row.older_mails):
                message = await mail_message.get_message(row.older_mails[index][0])
                proof, error_code = await _verified_one_click(account, message, row.sender_address)
                if error_code is not None:
                    return 'none', None, error_code, None
                if proof is not None:
                    return 'one_click', proof.url, None, row.older_mails[index][0]
            older_method, older_link = unsubscribe_method(older_unsubscribe, older_post, allow_one_click=False)
        if route_usable(older_method, older_link):
            return older_method, older_link, None, None
    return 'none', None, None, None


async def find_newsletters(*, chat_only: bool = False, account_ids: list[str] | None = None,
                           sender_address: str | None = None, verify_one_click: bool = False,
                           tracked: set[tuple[str, str]] | None = None) -> list[NewsletterSender]:
    rows = await mail_message.newsletter_senders(account_ids=account_ids, chat_only=chat_only, sender_address=sender_address)
    accounts = {a.id: a for a in await mail_account.list_accounts()}
    connector_ids = {a.id for a in accounts.values() if a.auth_type == connectors.CONNECTOR}
    result = []
    for row in rows:
        if verify_one_click:
            # Cards, the chat listing and confirmation all resolve through here, so they apply
            # the same DKIM rule: a card is never offered for a one-click route confirmation refuses.
            method, link, error_code, message_id = await _resolve_route(accounts.get(row.account_id), row, chat_only=chat_only)
        else:
            # The polling summary only counts senders; the header-derived route is listed as is.
            method, link = _route_for_headers(row.list_unsubscribe, row.list_unsubscribe_post, row.older_headers)
            error_code = message_id = None
        if not row.list_unsubscribe and method == 'none' and (not tracked or (row.account_id, row.sender_address) not in tracked):
            try:
                labels = json.loads(row.labels_json)
            except (ValueError, TypeError):
                labels = []
            # Only the promotions category counts: CATEGORY_UPDATES also holds order and account mail.
            if row.account_id not in connector_ids or not isinstance(labels, list) or 'CATEGORY_PROMOTIONS' not in labels:
                continue
            method, link = 'none', None
        result.append(NewsletterSender(f'{row.account_id}|{row.sender_address}', row.account_id, row.sender_address, headers.sender_name(row.sender_display) or row.sender_address, row.total, row.unread, row.last_read_at, method, link, error_code, message_id))
    return result


class NewsletterView(BaseModel):
    """Chat snapshot without unsubscribe URLs or mailto payloads."""

    account_id: str
    address: str
    outcome: Literal['pending', 'manual', 'failed', 'done'] | None
    still_sending: bool
    message_id: str | None
    can_retry: bool


async def newsletter_report(account_ids: list[str]) -> list[tuple[NewsletterSender, NewsletterView]]:
    """Include past requests even when archiving emptied the inbox or new mail lacks headers."""
    if not account_ids:
        return []
    history = await attempts.history(account_ids)
    senders = await find_newsletters(account_ids=account_ids, chat_only=True, verify_one_click=True, tracked=set(history))
    present = {(s.account_id, s.address) for s in senders}
    for account, address in sorted(history.keys() - present):
        senders.append(NewsletterSender(f'{account}|{address}', account, address, address, 0, 0, None, 'none', None))

    grace = timedelta(days=env.mail_unsubscribe_grace_days)
    rows = []
    for sender in senders:
        receipt = history.get((sender.account_id, sender.address))
        still_sending = bool(receipt and receipt.completed_at and receipt.latest_mail_at
                             and receipt.latest_mail_at - receipt.completed_at > grace)
        view = NewsletterView(account_id=sender.account_id, address=sender.address,
                              outcome=receipt.outcome if receipt else None, still_sending=still_sending,
                              message_id=receipt.message_id if receipt else None,
                              can_retry=route_usable(sender.method, sender.link))
        rows.append((sender, view))
    return sorted(rows, key=lambda row: not row[1].still_sending)


async def sender_by_id(sender_id: str, *, chat_only: bool = False) -> NewsletterSender | None:
    parts = sender_id.split('|', 1)
    if len(parts) != 2 or not all(parts):
        return None
    # Cards and confirmation both resolve through here, so both apply the same DKIM rule:
    # a card is never offered for a one-click route that confirmation would refuse.
    return next((s for s in await find_newsletters(account_ids=[parts[0]], chat_only=chat_only, sender_address=parts[1], verify_one_click=True) if s.address == parts[1]), None)


async def unsubscribe(sender: NewsletterSender, account: MailAccount,
                      archived: Callable[[str], None] | None = None) -> UnsubscribeOutcome:
    """Send the unsubscribe request and archive the sender's mail once it went through.

    ``archived`` is passed on to :func:`archive_sender`.
    """
    outcome = UnsubscribeOutcome(sender.sender_id, 'failed')
    if is_seed_account(account.id) or is_seed_account(sender.account_id):
        outcome.error_code = 'unsubscribe_blocked'
        return outcome
    if sender.error_code:
        # The one-click check could not run when the route was resolved: the error state is
        # kept — nothing is sent (also not through a fallback route) and nothing is archived.
        outcome.error_code = sender.error_code
        return outcome
    if sender.method == 'one_click':
        # RFC 8058: the one-click POST goes only to the signed URL of the exact message that was
        # offered (its original carries a valid DKIM signature covering both List-Unsubscribe
        # headers from an aligned domain). The same message is re-verified here, at the last
        # moment before the POST, and the POST goes to exactly the URL and directive that were
        # verified and offered — never to a redirect. If the selected message or the target
        # changed, or the check could not run, the confirmation is rejected before sending:
        # no POST and no archiving.
        message = await mail_message.get_message(sender.message_id) if sender.message_id else None
        if message is None or message.account_id != sender.account_id:
            outcome.error_code = 'unsubscribe_unverified'
            return outcome
        proof, error_code = await _verified_one_click(account, message, sender.address)
        if proof is None or proof.url != sender.link:
            outcome.error_code = error_code or 'unsubscribe_unverified'
            return outcome
        try:
            status = await netguard.safe_https_post(proof.url, data=proof.post, max_redirects=0)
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
    if outcome.status == 'done':
        outcome.archived_action_ids = await archive_sender(sender.account_id, sender.address, archived)
    return outcome


async def archive_sender(account_id: str, address: str, archived: Callable[[str], None] | None = None) -> list[str]:
    """Archive the sender's inbox mail one by one and return the undo IDs.

    ``archived`` receives each undo ID as soon as its archive has succeeded. The returned list
    exists only when the whole run does: a caller that must keep the IDs of a run that breaks
    off later (an error or a cancellation at a later mail) takes them from ``archived``.
    """
    # Archiving is best effort. A failure here does not undo a delivered unsubscribe request.
    try:
        messages = await mail_message.message_ids_from_sender(account_id, address)
    except Exception as error:
        logger.warning('%s', type(error).__name__)
        return []
    ids = []
    for message_id in messages:
        try:
            action = await actions.apply_action(message_id, 'archive')
            ids.append(action.id)
            if archived is not None:
                archived(action.id)
        except Exception as error:
            logger.warning('%s', type(error).__name__)
    return ids
