"""Detect newsletter senders and execute supported unsubscribe methods."""

import asyncio
import functools
import hashlib
import ipaddress
import json
import logging
import unicodedata
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Awaitable, Callable, Literal
from urllib.parse import parse_qsl, unquote, urlsplit

import httpcore
import httpx
from db.accessors import mail_account, mail_message, mail_unsubscribe_attempt as attempts
from db.accessors import mail_unsubscribe_verdict as verdicts
from db.models.mail_account import MailAccount
from env.mail_unsubscribe_grace_days import env
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from api.mail import actions, connector_write_results as write_result, connectors, dkimcheck, headers, netguard, original, providers, send
from api.mail.actions import provider_kind
from api.mail.seed_ids import is_seed_account

logger = logging.getLogger(__name__)
UnsubscribeMethod = Literal['one_click', 'mailto', 'link', 'none']
MAILTO_TEXT_LIMIT = 200
# The chat listing shows and verifies at most this many senders (#570).
CHAT_LIST_LIMIT = 20
CHAT_CHECK_LIMIT = 40  # senders one chat listing checks at most
CHAT_FETCH_LIMIT = 60  # originals one chat listing fetches at most
FETCH_PER_SENDER = 3  # originals a listing fetches for one of several senders
# Originals fetched at the same time while listing: few, since IMAP providers limit connections.
VERIFY_PARALLEL = 4
PRECHECK_FETCH_LIMIT = 10
PRECHECK_SCAN_LIMIT = 40
PRECHECK_INTERVAL = 1.0  # seconds between background originals
# A follow-up chip only needs one usable route; it looks at no more senders than this.
CHIP_SENDER_LIMIT = 5
# Bump when DKIM verification or the one-click display rules change.
VERDICT_RULE_VERSION = 1


async def account_provider_kind(account_id: str) -> str:
    """Resolve the kind for a warning when the account was not already loaded."""
    try:
        return provider_kind(await mail_account.get_account(account_id))
    except Exception:
        return 'unknown'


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
    status: Literal['done', 'manual', 'failed', 'unconfirmed']
    link: str | None = None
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


async def _check_original_one_click(account: MailAccount | None, message, sender_address: str, *,
                                    precheck: bool = False) -> tuple[dkimcheck.OneClickProof | None, bool]:
    """Fetch the exact original of ``message`` read-only (the path behind ``mail_message_original``)
    and verify its one-click DKIM signature over both List-Unsubscribe headers.

    Returns (proof, error): error=True when the original is unavailable, cannot be fetched
    complete (only complete bytes are ever verified; a truncated or reconstructed message does
    not pass), or the verification itself errors — that state is kept, it is not a verdict on
    the message. Logs contain fixed steps, provider kinds and exception types.
    """
    if account is None or message is None or not original.available(account, message):
        return None, True
    try:
        raw, truncated = await original.fetch_raw(account, message, max_bytes=original.MAX_EXACT_BYTES, exact=True)
    except Exception as error:
        if precheck and isinstance(error, original.ImapOriginalMissing):
            logger.debug('unsubscribe_original_fetch_skipped provider=imap error=%s', type(error).__name__)
        else:
            logger.warning('unsubscribe_original_fetch_failed provider=%s error=%s', provider_kind(account), type(error).__name__)
        return None, True
    if truncated:
        return None, True
    try:
        proof = await asyncio.to_thread(dkimcheck.check_one_click, raw, sender_address)
    except dkimcheck.VerificationError:
        return None, True
    except Exception as error:
        # Any other verifier failure is operational, not a verdict: keep the error state.
        logger.warning('unsubscribe_original_verify_failed provider=%s error=%s', provider_kind(account), type(error).__name__)
        return None, True
    return proof, False


class _NotChecked(Exception):
    """The check did not run, so the route stays unknown."""


@dataclass
class _Fetches:
    left: int


_display_checks: dict[tuple[str, str, str, int], asyncio.Task] = {}
_active_checks: set[asyncio.Task] = set()


async def _listing_one_click(account: MailAccount | None, message, sender_address: str,
                             budgets: tuple[_Fetches, ...] = (), *,
                             may_precheck: Callable[[], bool] | None = None) -> tuple[dkimcheck.OneClickProof | None, bool]:
    """Reuse a completed display check while the indexed mail and route still match it."""
    if (account is None or message is None or message.account_id != account.id
            or not original.available(account, message)):
        return None, True
    method, url = unsubscribe_method(message.list_unsubscribe, message.list_unsubscribe_post)
    generation = message.imap_uidvalidity
    if account.provider == 'imap' and generation is None:
        try:
            generation = await mail_message.legacy_imap_uidvalidity(message)
        except (SQLAlchemyError, OSError) as error:
            logger.warning('unsubscribe_verdict_generation_failed provider=%s error=%s', provider_kind(account), type(error).__name__)
    key = None
    if method == 'one_click' and url is not None and (account.provider != 'imap' or generation):
        fingerprint = hashlib.sha256(json.dumps((
            sender_address, message.list_unsubscribe, message.list_unsubscribe_post,
            url, message.provider_uid, generation,
        )).encode('ascii')).hexdigest()
        key = (account.id, message.id, fingerprint, VERDICT_RULE_VERSION)
    elif may_precheck is not None:
        return None, True  # No reusable identity, so leave this read to an on-demand check.

    async def check():
        if key is not None:
            try:
                kept = await verdicts.get(*key)
            except (SQLAlchemyError, OSError) as error:
                logger.warning('unsubscribe_verdict_read_failed provider=%s error=%s', provider_kind(account), type(error).__name__)
                if may_precheck is not None:
                    return None, True
            else:
                if kept is not None:
                    return (dkimcheck.OneClickProof(url, dkimcheck.ONE_CLICK_POST_VALUE) if kept else None), False
        while len(_active_checks) >= VERIFY_PARALLEL:
            if may_precheck is not None or any(budget.left <= 0 for budget in budgets):
                raise _NotChecked
            await asyncio.wait(_active_checks, return_when=asyncio.FIRST_COMPLETED)
        if (may_precheck is not None and not may_precheck()) or any(budget.left <= 0 for budget in budgets):
            raise _NotChecked
        for budget in budgets:
            budget.left -= 1
        task = asyncio.current_task()
        _active_checks.add(task)
        try:
            checked_at = datetime.now(UTC)
            proof, error = await _check_original_one_click(account, message, sender_address, precheck=may_precheck is not None)
            # A cached positive can only reproduce a URL that the index carries verbatim.
            if key is not None and not error and (proof is None or proof.url == url):
                try:
                    await verdicts.put(*key, passed=proof is not None, checked_at=checked_at)
                except (SQLAlchemyError, OSError) as failure:
                    logger.warning('unsubscribe_verdict_write_failed provider=%s error=%s', provider_kind(account), type(failure).__name__)
            return proof, error
        finally:
            _active_checks.remove(task)

    while key is not None and (running := _display_checks.get(key)) is not None:
        if may_precheck is not None:
            return None, True  # The display check already owns this read.
        try:
            return await asyncio.shield(running)
        except _NotChecked:
            # The other caller had no budget or the worker yielded to foreground work.
            if _display_checks.get(key) is running:
                del _display_checks[key]
            continue

    def finished(task: asyncio.Task) -> None:
        if key is not None and _display_checks.get(key) is task:
            del _display_checks[key]
        if not task.cancelled():
            # A disconnected listing may have left this task running without a waiter.
            task.exception()

    task = asyncio.create_task(check())
    task.add_done_callback(finished)
    if key is not None:
        _display_checks[key] = task
    return await (task if may_precheck is not None else asyncio.shield(task))


async def precheck_sender_originals(account_id: str, *, may_fetch: Callable[[], bool],
                                    after_sender: str = '') -> str:
    """Warm display verdicts for the newest inbox mail per sender, returning the scan position."""
    if is_seed_account(account_id):
        return ''
    account = await mail_account.get_account(account_id)
    if (account is None or not account.is_active or account.auth_type == connectors.CONNECTOR
            or account.provider not in (*providers.OAUTH_PROVIDERS, providers.IMAP)):
        return ''
    messages = await mail_message.newest_unsubscribe_mails(account_id, after_sender=after_sender,
                                                           limit=PRECHECK_SCAN_LIMIT)
    budget = _Fetches(PRECHECK_FETCH_LIMIT)
    for message in messages:
        if not may_fetch() or budget.left == 0:
            return after_sender
        if unsubscribe_method(message.list_unsubscribe, message.list_unsubscribe_post)[0] == 'one_click':
            before = budget.left
            try:
                await _listing_one_click(account, message, message.sender_address, (budget,), may_precheck=may_fetch)
            except _NotChecked:
                return after_sender
            if budget.left < before:
                await asyncio.sleep(PRECHECK_INTERVAL)
        after_sender = message.sender_address
    return after_sender if len(messages) == PRECHECK_SCAN_LIMIT else ''


async def _verified_one_click(account: MailAccount | None, message, sender_address: str, *,
                              check=None) -> tuple[dkimcheck.OneClickProof | None, str | None]:
    """The verified one-click route of one exact message: (proof, error_code). A proof is only
    returned when its signed URL also passes the same netguard checks the POST will face;
    error_code is set when the check could not run at all."""
    proof, error = await (check or _check_original_one_click)(account, message, sender_address)
    if error:
        return None, 'unsubscribe_unverified'
    if proof is None:
        return None, None
    if not one_click_url_usable(proof.url):
        return None, 'unsubscribe_blocked'
    return proof, None


async def _resolve_route(account: MailAccount | None, row, *, chat_only: bool, check=None) -> tuple[UnsubscribeMethod, str | None, str | None, str | None]:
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
        proof, error_code = await _verified_one_click(account, message, row.sender_address, check=check)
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
                proof, error_code = await _verified_one_click(account, message, row.sender_address, check=check)
                if error_code is not None:
                    return 'none', None, error_code, None
                if proof is not None:
                    return 'one_click', proof.url, None, row.older_mails[index][0]
            older_method, older_link = unsubscribe_method(older_unsubscribe, older_post, allow_one_click=False)
        if route_usable(older_method, older_link):
            return older_method, older_link, None, None
    return 'none', None, None, None


async def _sender_rows(*, chat_only: bool, account_ids: list[str] | None, sender_address: str | None = None):
    rows = await mail_message.newsletter_senders(account_ids=account_ids, chat_only=chat_only, sender_address=sender_address)
    return rows, {a.id: a for a in await mail_account.list_accounts()}


def _sender(row, account: MailAccount | None, method: UnsubscribeMethod, link: str | None, error_code: str | None = None,
            message_id: str | None = None, *, tracked: set[tuple[str, str]] | None = None) -> NewsletterSender | None:
    """The row as a newsletter sender with this route, or None when it is no newsletter."""
    if not row.list_unsubscribe and method == 'none' and (not tracked or (row.account_id, row.sender_address) not in tracked):
        try:
            labels = json.loads(row.labels_json)
        except (ValueError, TypeError):
            labels = []
        # Only the promotions category counts: CATEGORY_UPDATES also holds order and account mail.
        if (account is None or account.auth_type != connectors.CONNECTOR or not isinstance(labels, list)
                or 'CATEGORY_PROMOTIONS' not in labels):
            return None
        method, link = 'none', None
    return NewsletterSender(f'{row.account_id}|{row.sender_address}', row.account_id, row.sender_address, headers.sender_name(row.sender_display) or row.sender_address, row.total, row.unread, row.last_read_at, method, link, error_code, message_id)


async def find_newsletters(*, chat_only: bool = False, account_ids: list[str] | None = None,
                           sender_address: str | None = None, verify_one_click: bool = False,
                           keep_unverified: bool = False) -> list[NewsletterSender]:
    rows, accounts = await _sender_rows(chat_only=chat_only, account_ids=account_ids, sender_address=sender_address)
    result = []
    for row in rows:
        if verify_one_click:
            # Cards and confirmation resolve through here, so they apply the same DKIM rule as the
            # chat listing: a card is never offered for a one-click route confirmation refuses.
            method, link, error_code, message_id = await _resolve_route(accounts.get(row.account_id), row, chat_only=chat_only)
        else:
            # List the header-derived route when verification was not requested.
            method, link = _route_for_headers(row.list_unsubscribe, row.list_unsubscribe_post, row.older_headers)
            error_code = message_id = None
        # Queue publication needs to distinguish an unavailable verification from a gone sender,
        # including when only an older message carried the one-click headers.
        tracked = {(row.account_id, row.sender_address)} if keep_unverified and error_code == 'unsubscribe_unverified' else None
        sender = _sender(row, accounts.get(row.account_id), method, link, error_code, message_id, tracked=tracked)
        if sender is not None:
            result.append(sender)
    return result


def _may_have_route(row) -> bool:
    """Whether any indexed header could give a route. One-click in an older mail counts: its own
    original can still prove it, although the headers alone never offer it."""
    headers_seen = ((row.list_unsubscribe, row.list_unsubscribe_post), *row.older_headers)
    return any(unsubscribe_method(unsubscribe_header, post)[0] != 'none' for unsubscribe_header, post in headers_seen)


async def has_usable_route(account_ids: list[str]) -> bool:
    """Whether a sender in chat scope has a route that confirmation accepts, looking only at the
    first few whose headers name one."""
    rows, accounts = await _sender_rows(chat_only=True, account_ids=account_ids)
    for row in [row for row in rows if _may_have_route(row)][:CHIP_SENDER_LIMIT]:
        check = functools.partial(_listing_one_click, budgets=(_Fetches(FETCH_PER_SENDER),))
        try:
            method, link, _, _ = await _resolve_route(accounts.get(row.account_id), row, chat_only=True, check=check)
        except _NotChecked:
            continue
        if route_usable(method, link):
            return True
    return False


async def sender_has_usable_route(account_id: str, sender_address: str) -> bool:
    """Resolve the route for the mail detail using the same display verdicts as the listing."""
    rows, accounts = await _sender_rows(chat_only=True, account_ids=[account_id], sender_address=sender_address)
    for row in rows:
        if row.sender_address == sender_address:
            method, link, _, _ = await _resolve_route(
                accounts.get(row.account_id), row, chat_only=True, check=_listing_one_click,
            )
            return route_usable(method, link)
    return False


class NewsletterView(BaseModel):
    """Chat snapshot without unsubscribe URLs or mailto payloads."""

    account_id: str
    address: str
    outcome: Literal['pending', 'manual', 'failed', 'done'] | None
    still_sending: bool
    message_id: str | None
    can_retry: bool


def _query_needle(query: str | None) -> str:
    return query.strip().casefold() if isinstance(query, str) else ''


def matches_sender_query(address: str, display_name: str, query: str | None) -> bool:
    """Whether a narrowed ``find_newsletters`` query matches a sender's address or display name."""
    needle = _query_needle(query)
    return bool(needle) and (needle in address.casefold() or needle in display_name.casefold())


async def newsletter_report(account_ids: list[str], query: str | None = None) -> tuple[list[tuple[NewsletterSender, NewsletterView]], int, int]:
    """At most ``CHAT_LIST_LIMIT`` senders for the chat, how many more newsletters match, and how
    many further senders may be newsletters but were not checked. Includes past requests even
    when archiving emptied the inbox or new mail lacks headers. ``query`` narrows by name or
    address. Original fetches are bounded by ``CHAT_FETCH_LIMIT``."""
    if not account_ids:
        return [], 0, 0
    history = await attempts.history(account_ids)
    rows, accounts = await _sender_rows(chat_only=True, account_ids=account_ids)
    candidates = []  # (sender with its header route, row or None)
    provisional = set()  # listed only if verification finds a route
    for row in rows:
        method, link = _route_for_headers(row.list_unsubscribe, row.list_unsubscribe_post, row.older_headers)
        sender = _sender(row, accounts.get(row.account_id), method, link, tracked=set(history))
        if sender is None and _may_have_route(row):
            # Only an older mail names a route: verification decides whether this is listed.
            sender = NewsletterSender(f'{row.account_id}|{row.sender_address}', row.account_id, row.sender_address, headers.sender_name(row.sender_display) or row.sender_address, row.total, row.unread, row.last_read_at, 'none', None)
            provisional.add((row.account_id, row.sender_address))
        if sender is not None:
            candidates.append((sender, row))
    present = {(sender.account_id, sender.address) for sender, _ in candidates}
    for account, address in sorted(history.keys() - present):
        candidates.append((NewsletterSender(f'{account}|{address}', account, address, address, 0, 0, None, 'none', None), None))
    if _query_needle(query):
        candidates = [(s, r) for s, r in candidates if matches_sender_query(s.address, s.display_name, query)]

    grace = timedelta(days=env.mail_unsubscribe_grace_days)

    def still_sending(sender: NewsletterSender) -> bool:
        receipt = history.get((sender.account_id, sender.address))
        return bool(receipt and receipt.completed_at and receipt.latest_mail_at
                    and receipt.latest_mail_at - receipt.completed_at > grace)

    def rank(candidate) -> int:
        sender = candidate[0]
        if still_sending(sender):
            return 0
        receipt = history.get((sender.account_id, sender.address))
        return 2 if receipt and receipt.outcome == 'done' else 1

    candidates.sort(key=rank)  # stable: the largest senders stay first within a rank
    limit = asyncio.Semaphore(VERIFY_PARALLEL)

    fetches = _Fetches(CHAT_FETCH_LIMIT)
    unknown: list[NewsletterSender] = []  # whether these are newsletters at all stays open

    def unverified(sender: NewsletterSender) -> NewsletterSender | None:
        """A sender whose check did not run: a certain newsletter is listed without a route,
        any other is only counted."""
        if (sender.account_id, sender.address) in provisional:
            unknown.append(sender)
            return None
        return replace(sender, method='none', link=None, error_code='unsubscribe_unverified', message_id=None)

    async def verified(sender: NewsletterSender, row) -> NewsletterSender | None:
        if row is None:
            return sender
        # One sender named by the caller may use every fetch; among several none takes them all.
        budgets = (fetches,) if len(candidates) == 1 else (fetches, _Fetches(FETCH_PER_SENDER))
        check = functools.partial(_listing_one_click, budgets=budgets)
        try:
            async with limit:
                method, link, error_code, message_id = await _resolve_route(accounts.get(row.account_id), row, chat_only=True, check=check)
        except _NotChecked:
            return unverified(sender)
        listed = _sender(row, accounts.get(row.account_id), method, link, error_code, message_id, tracked=set(history))
        return unverified(sender) if listed is None and error_code else listed

    # A sender verification drops must not take a place in the list: keep checking until the list
    # is full, within a budget that bounds the originals one question can fetch.
    senders: list[NewsletterSender] = []
    checked = 0
    budget = min(len(candidates), CHAT_CHECK_LIMIT)
    while len(senders) < CHAT_LIST_LIMIT and checked < budget:
        batch = candidates[checked:min(budget, checked + CHAT_LIST_LIMIT - len(senders))]
        checked += len(batch)
        senders.extend(filter(None, await asyncio.gather(*(verified(sender, row) for sender, row in batch))))
    result = []
    for sender in senders:
        receipt = history.get((sender.account_id, sender.address))
        view = NewsletterView(account_id=sender.account_id, address=sender.address,
                              outcome=receipt.outcome if receipt else None, still_sending=still_sending(sender),
                              message_id=receipt.message_id if receipt else None,
                              can_retry=route_usable(sender.method, sender.link))
        result.append((sender, view))
    # Headers or a past request make an unchecked sender a newsletter for certain; for the
    # others only a check can tell, so they are counted apart.
    rest = unknown + [sender for sender, _ in candidates[checked:]]
    maybe = sum((sender.account_id, sender.address) in provisional for sender in rest)
    return result, len(rest) - maybe, maybe


async def unsubscribe_candidates(account_ids: list[str]) -> tuple[list[NewsletterSender], int]:
    """Resolve the scoped inbox snapshot for bulk cards, returning usable routes and the
    number of senders whose verification could not be completed."""
    if not account_ids:
        return [], 0
    rows, accounts = await _sender_rows(chat_only=True, account_ids=account_ids)
    senders, unchecked = await resolve_candidates(rows, accounts, account_ids)
    return senders, len(unchecked)


async def resolve_candidates(rows, accounts, account_ids: list[str]) -> tuple[list[NewsletterSender], set[tuple[str, str]]]:
    """Use the same bounded route checks for an overview page and an all-newsletters card."""
    scope = set(account_ids)
    candidates = [row for row in rows if row.account_id in scope and _may_have_route(row)]
    fetches = _Fetches(CHAT_FETCH_LIMIT)

    async def resolve(row) -> tuple[NewsletterSender | None, bool]:
        account = accounts.get(row.account_id)
        check = functools.partial(_listing_one_click, budgets=(fetches, _Fetches(FETCH_PER_SENDER)))
        try:
            method, link, error, message_id = await _resolve_route(account, row, chat_only=True, check=check)
        except _NotChecked:
            return None, True
        if not route_usable(method, link):
            return None, error == 'unsubscribe_unverified'
        return _sender(row, account, method, link, message_id=message_id), False

    senders: list[NewsletterSender] = []
    unchecked = set()
    for offset in range(0, len(candidates), VERIFY_PARALLEL):
        batch = candidates[offset:offset + VERIFY_PARALLEL]
        results = await asyncio.gather(*(resolve(row) for row in batch))
        for row, (sender, incomplete) in zip(batch, results, strict=True):
            if incomplete:
                unchecked.add((row.account_id, row.sender_address))
            if sender is not None:
                senders.append(sender)
    return senders, unchecked


async def sender_by_id(sender_id: str, *, chat_only: bool = False, keep_unverified: bool = False) -> NewsletterSender | None:
    parts = sender_id.split('|', 1)
    if len(parts) != 2 or not all(parts):
        return None
    # Resolve one-click routes with the same DKIM rule when preparing a card and at confirmation.
    senders = await find_newsletters(account_ids=[parts[0]], chat_only=chat_only, sender_address=parts[1],
                                     verify_one_click=True, keep_unverified=keep_unverified)
    return next((s for s in senders if s.address == parts[1]), None)


async def unsubscribe(sender: NewsletterSender, account: MailAccount) -> UnsubscribeOutcome:
    """Deliver the unsubscribe request so the caller can record it before archiving."""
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
        try:
            message = await mail_message.get_message(sender.message_id) if sender.message_id else None
            if message is None or message.account_id != sender.account_id:
                outcome.error_code = 'unsubscribe_unverified'
                return outcome
            proof, error_code = await _verified_one_click(account, message, sender.address)
        except Exception as error:
            logger.warning('unsubscribe_preflight_failed provider=%s error=%s', provider_kind(account), type(error).__name__)
            outcome.error_code = 'unsubscribe_unverified'
            return outcome
        if proof is None or proof.url != sender.link:
            outcome.error_code = error_code or 'unsubscribe_unverified'
            return outcome
        try:
            status = await netguard.safe_https_post(proof.url, data=proof.post, max_redirects=0)
            if 200 <= status < 300:
                outcome.status = 'done'
            elif status == 408 or 500 <= status < 600:
                # The sender's server may have processed the POST before returning this status.
                outcome.status = 'unconfirmed'
            else:
                outcome.error_code = 'unsubscribe_rejected'
        except (
            netguard.ResolutionFailedError,
            httpcore.ConnectError, httpcore.ConnectTimeout, httpx.ConnectError, httpx.ConnectTimeout,
        ):
            outcome.error_code = 'unsubscribe_unreachable'
        except netguard.BlockedAddressError:
            outcome.error_code = 'unsubscribe_blocked'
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
        except (send.SendUnconfirmed, write_result.WriteUnconfirmed) as error:
            # The provider may have accepted the send. Keep the receipt pending.
            logger.warning('unsubscribe_mailto_send_unconfirmed provider=%s error=%s', provider_kind(account), type(error).__name__)
            outcome.status = 'unconfirmed'
        except Exception as error:
            logger.warning('unsubscribe_mailto_send_failed provider=%s error=%s', provider_kind(account), type(error).__name__)
            outcome.error_code = 'unsubscribe_send_failed'
    else:
        outcome.status = 'manual'
        outcome.link = sender.link if sender.method == 'link' else None
    return outcome


async def archive_sender(account_id: str, address: str, archived: Callable[[str], Awaitable[None]] | None = None,
                         *, filters: mail_message.ProposalSearchFilters | None = None) -> list[str]:
    """Archive the sender's inbox mail one by one and return the undo IDs.

    ``archived`` receives each undo ID as soon as its archive has succeeded. The returned list
    exists only when the whole run does: a caller that must keep the IDs of a run that breaks
    off later (an error or a cancellation at a later mail) takes them from ``archived``.
    """
    # Archiving is best effort. A failure here does not undo a delivered unsubscribe request.
    try:
        messages = (await mail_message.proposal_search_ids(filters) if filters else
                    await mail_message.message_ids_from_sender(account_id, address))
    except Exception as error:
        logger.warning('unsubscribe_archive_list_failed provider=%s error=%s',
                       await account_provider_kind(account_id), type(error).__name__)
        return []
    ids = []
    provider = None
    for message_id in messages:
        try:
            if filters and not await mail_message.proposal_search_ids(filters, ids=[message_id]):
                continue
            action = await actions.apply_action(message_id, 'archive')
        except Exception as error:
            if provider is None:
                provider = await account_provider_kind(account_id)
            logger.warning('unsubscribe_archive_message_failed provider=%s error=%s', provider, type(error).__name__)
            continue
        ids.append(action.id)
        if archived is not None:
            # A failed checkpoint must stop the run before the next provider action.
            await archived(action.id)
    return ids
