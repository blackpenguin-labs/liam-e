"""One historical page per account and turn, independent of the live inbox worker."""

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from db.accessors import mail_account, mail_message, mail_sync_state
from db.models.mail_account import MailAccount, gmail_studio, inbox_only
from db.models.mail_sync_state import CONNECTOR_CURSOR_PREFIX, MailSyncState
from env.mail import env as mail_env
from env.mail_backfill_days import env

from api.mail import connector_mailbox, connector_throttle, providers, sync_connector, sync_gmail, sync_graph, sync_imap
from api.mail.seed_ids import is_seed_account
from api.mail.sync_types import BODY_VERSION, HistoryCursorExpired, HistoryPage, HistoryRequest

logger = logging.getLogger(__name__)
PAGE_DELAY = timedelta(seconds=30)
RETRY_DELAY = timedelta(minutes=5)
PAGE_TIMEOUT = 120
SPAN_DAYS = {"30d": 30, "90d": 90, "1y": 365, "5y": 1825, "all": None}


def supported(account: MailAccount) -> bool:
    if not account.is_active or is_seed_account(account.id):
        return False
    if gmail_studio(account):
        return not inbox_only(account)
    return (account.provider, account.auth_type) in {
        (providers.GOOGLE, "oauth2"), (providers.MICROSOFT, "oauth2"), (providers.IMAP, "imap_password"),
    }


def available(account: MailAccount, state: MailSyncState | None) -> bool:
    if not supported(account):
        return False
    return not gmail_studio(account) or (
        state is not None and state.connector_verified and state.connector_cursor.startswith(CONNECTOR_CURSOR_PREFIX)
    )


def effective_days(account: MailAccount) -> int | None:
    """Zero stops the import. None means no lower date bound."""
    if not env.mail_backfill_days or not account.backfill_enabled:
        return 0
    if account.backfill_span is None:
        return env.mail_backfill_days
    return SPAN_DAYS.get(account.backfill_span, 0)


@dataclass
class Progress:
    days: int | None
    since: int | None
    until: int
    # Insertion order rotates long listings behind the other folders after each page.
    pages: dict[str, str]
    watermarks: dict[str, str] = field(default_factory=dict)
    next_watermarks: dict[str, str] = field(default_factory=dict)

    @classmethod
    def resume(cls, saved: str, account: MailAccount, now: datetime, last_poll: datetime | None = None) -> "Progress":
        days = effective_days(account)
        previous = cls(**json.loads(saved)) if saved else None
        upper = int(min(now, last_poll).timestamp()) if last_poll else int(now.timestamp())
        if previous and previous.days != days:
            # A different span invalidates page tokens, but Gmail arrivals during
            # the first live poll still belong to its delta, even after re-enabling.
            if account.provider == providers.GOOGLE:
                upper = min(upper, previous.until)
            previous = None
        if previous and previous.pages:
            return previous
        if days == 0:
            # Keep only the Gmail poll boundary, with no pending history pages.
            return cls(0, None, upper, {})
        since = int((now - timedelta(days=days)).timestamp()) if days is not None else None
        folders = ["SENT", "ARCHIVE"]
        # Graph delta and the bound connector's initial scan already page through INBOX.
        gmail_inbox = account.provider == providers.GOOGLE and (since is None or since < upper)
        if not previous and (account.provider == providers.IMAP or gmail_inbox):
            folders.insert(0, "INBOX")
        else:
            upper = int(now.timestamp())
        if previous and account.provider != providers.IMAP:
            since = max(since, previous.until - 1) if since is not None else previous.until - 1
        return cls(days, since, upper, dict.fromkeys(folders, ""),
                   previous.next_watermarks if previous else {})

    def encode(self) -> str:
        return json.dumps(asdict(self))

    def next_folder(self) -> str:
        folder = next(iter(self.pages))
        self.pages[folder] = self.pages.pop(folder)
        return folder

    def advance(self, folder: str, page: HistoryPage) -> None:
        if page.cursor and page.cursor == self.pages[folder]:
            raise ValueError("Repeated history page")
        if page.watermark and (not self.pages[folder] or
                               page.watermark.partition(":")[0] != self.pages[folder].partition(":")[0]):
            self.next_watermarks[folder] = page.watermark
        if page.cursor:
            self.pages[folder] = page.cursor
        else:
            del self.pages[folder]


async def _fetch(account: MailAccount, state: MailSyncState, progress: Progress, request: HistoryRequest) -> HistoryPage:
    if gmail_studio(account):
        with connector_throttle.sync(account.id):
            async with connector_mailbox.bound_mailbox(
                account, cursor=state.connector_cursor, generation=state.connector_generation, observed=state, check_after=True,
            ):
                return await sync_connector.fetch_history(account, request)
    if account.provider == providers.IMAP:
        return await sync_imap.fetch_history(account, request, state.cursor, progress.watermarks.get(request.folder, ""))
    provider = sync_gmail if account.provider == providers.GOOGLE else sync_graph
    return await provider.fetch_history(account, request)


async def run_page(account: MailAccount) -> None:
    if not supported(account) or effective_days(account) == 0:
        return
    now = datetime.now(UTC)
    state = await mail_sync_state.claim_backfill(account, now, now + timedelta(minutes=3))
    if state is None:
        return
    retry_cursor = None
    try:
        if not available(account, state):
            raise mail_sync_state.StaleMailSync
        progress = Progress.resume(state.backfill_cursor, account, now, state.last_sync_at)
        # Save the original continuation at the back of the queue even if the page
        # times out, repeats its cursor or fails during publication.
        folder = progress.next_folder()
        retry_cursor = progress.encode()
        request = HistoryRequest(folder, progress.since, progress.until, max(1, min(25, mail_env.mail_sync_page_size)),
                                 mail_env.mail_sync_max_body_chars, progress.pages[folder])
        try:
            async with asyncio.timeout(PAGE_TIMEOUT):
                page = await _fetch(account, state, progress, request)
        except HistoryCursorExpired:
            # A provider may expire a continuation. Restart just that listing in its original window.
            progress.pages[folder] = ""
            page = None
        refused: list[str] = []
        async with mail_sync_state.backfill_transaction(account, state) as (session, locked):
            if page is not None:
                progress.advance(folder, page)
                refused = await mail_message.insert_history(session, account.id, page.rows,
                                                            imap=account.provider == providers.IMAP, body_version=BODY_VERSION)
            locked.backfill_cursor = progress.encode()
            delay = PAGE_DELAY if progress.pages else timedelta(minutes=max(5, mail_env.mail_sync_interval_minutes))
            locked.backfill_after = datetime.now(UTC) + delay
        for reason in refused:
            # After the commit: the page and its continuation are stored without these mails.
            logger.warning("Mail history: mail skipped, the index cannot hold it (%s)", reason)
    except mail_sync_state.StaleMailSync:
        await mail_sync_state.defer_backfill(state, datetime.now(UTC) + PAGE_DELAY)
    except Exception as error:
        # The live poll owns sign-in status. Even a provider's 403 quota refusal only pauses history.
        delay = RETRY_DELAY
        if isinstance(error, httpx.HTTPStatusError):
            seconds = connector_throttle._retry_after(error.response.headers.get("Retry-After"))
            delay = max(delay, timedelta(seconds=min(seconds, 86400 * 365)))
        await mail_sync_state.defer_backfill(state, datetime.now(UTC) + delay, cursor=retry_cursor)
        logger.warning("Mail history page deferred: %s", type(error).__name__)


async def backfill_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            for account in await mail_account.list_accounts():
                if stop.is_set():
                    return
                await run_page(account)
        except Exception as error:
            logger.warning("Mail history scheduling failed: %s", type(error).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=10)
        except TimeoutError:
            pass
