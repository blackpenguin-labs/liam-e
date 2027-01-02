"""One historical page or one check of loaded mail per account and turn, independent of the live inbox worker."""

import asyncio
import json
import logging
from contextlib import aclosing
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta

import httpx
from db.accessors import mail_account, mail_message, mail_sync_state
from db.models.mail_account import MailAccount, gmail_studio, inbox_only
from db.models.mail_message import IMPORTED_FOLDERS, PROVIDER_FOLDER, MailMessage
from db.models.mail_sync_state import CONNECTOR_CURSOR_PREFIX, MailSyncState
from env.mail import env as mail_env
from env.mail_backfill_days import env

from api.mail import connector_mailbox, connector_throttle, providers, sync_connector, sync_gmail, sync_graph, sync_imap
from api.mail.seed_ids import is_seed_account
from api.mail.sync_types import BODY_VERSION, HTML_VERSION, FolderPage, HistoryCursorExpired, HistoryPage, HistoryRequest

logger = logging.getLogger(__name__)
PAGE_DELAY = timedelta(seconds=30)
# After a failure the account's import pauses this long. The failed step itself waits twice as
# long after each further failure in a row, up to RETRY_DELAY_MAX.
RETRY_DELAY = timedelta(minutes=5)
RETRY_DELAY_MAX = timedelta(hours=6)
# Failures of one step in a row after which the account status shows the import as failing.
VISIBLE_FAILURES = 3
PAGE_TIMEOUT = 120
SPAN_DAYS = {"30d": 30, "90d": 90, "1y": 365, "5y": 1825, "all": None}
# Indexed mail outside the inbox is checked against the provider once per interval, in batches.
# A check that is due begins on the account's next turn, also beside a listing that still
# continues (`Progress.begin_due`).
CHECK_INTERVAL = timedelta(hours=24)
CHECK_FOLDERS = ("SENT", "ARCHIVE")
DISCOVER = "folders:"
CHECK = "check:"
# Moves preserve delivery dates, so incremental date windows miss older arrivals.
# Sweep Graph folders and Gmail spam and trash over the whole span, fetching
# content only for missing IDs. Sweeps rotate alongside pages and removal checks.
SWEEP_INTERVAL = timedelta(hours=24)
SWEEP = "sweep:"
# Rows per check: IMAP reads one FLAGS range, the others ask once per mail or thread.
IMAP_CHECK_ROWS = 2_000
CHECK_ROWS = 50
CONNECTOR_CHECK_ROWS = 20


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


def _round_seconds() -> int:
    return max(5, mail_env.mail_sync_interval_minutes) * 60


def _error_code(error: Exception) -> str:
    """An account status code for a failing import. Never ``auth_expired``: the live poll owns the sign-in."""
    if isinstance(error, (OSError, TimeoutError, httpx.TimeoutException, httpx.ConnectError)):
        return "unreachable"
    return "provider_error"


@dataclass
class Progress:
    days: int | None
    since: int | None
    until: int
    # Insertion order rotates long listings behind the other folders after each page.
    pages: dict[str, str]
    watermarks: dict[str, str] = field(default_factory=dict)
    next_watermarks: dict[str, str] = field(default_factory=dict)
    # The running check of loaded mail: per folder the ID of the last checked row. ``checked``
    # is when that pass began, in Unix seconds like every time below.
    checks: dict[str, str] = field(default_factory=dict)
    checked: int = 0
    # A listing's own [since, until) if it differs from the round's window.
    windows: dict[str, list[int | None]] = field(default_factory=dict)
    # Per step (a folder, or SWEEP or CHECK plus a folder): failures in a row, and the earliest retry.
    failures: dict[str, int] = field(default_factory=dict)
    retry: dict[str, int] = field(default_factory=dict)
    # Per listing (a folder, or SWEEP plus a folder): how often the provider refused its
    # continuation since it last reached its end. The pages a restarted listing reads again do
    # not clear it.
    expired: dict[str, int] = field(default_factory=dict)
    # The account status shows this code while a step has failed VISIBLE_FAILURES times in a row,
    # or a listing has expired that often.
    error: str = ""
    # When this round began. The next one may begin one round interval later.
    started: int = 0
    # Older checkpoints have never listed provider spam and trash.
    includes_imports: bool = False
    # The running sweep: per folder the continuation of its listing, the
    # [since, until) all of them list, and when the sweep began. A checkpoint from before these
    # fields is swept from its next turn on.
    sweeps: dict[str, str] = field(default_factory=dict)
    sweep_window: list[int | None] = field(default_factory=list)
    swept: int = 0
    # Whether the last step behind the pages was a check. A sweep and a check take turns, so
    # neither waits for the end of the other in a large mailbox.
    check_ran: bool = False
    # Whether the last step was a history page. A page and a step behind the pages take turns
    # too: every round begins with fresh pages, and a worker that reaches the account only as
    # often as a round has pages would otherwise never get to a sweep or a check.
    page_ran: bool = False
    # Upper bound retained for Gmail inbox scans after an import span change.
    gmail_inbox_until: int | None = None
    # Named folder key -> end of its last scheduled window. Newly discovered folders
    # need the whole span, even after upgrading an existing checkpoint.
    named: dict[str, int] = field(default_factory=dict)
    systems: dict[str, str] = field(default_factory=dict)
    # Graph child collections already queued this round, including completed ones.
    children: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, saved: str) -> "Progress | None":
        if not saved:
            return None
        known = {item.name for item in fields(cls)}
        return cls(**{key: value for key, value in json.loads(saved).items() if key in known})

    @classmethod
    def resume(cls, saved: str, account: MailAccount, now: datetime, last_sync_at: datetime | None = None,
               *, gmail_rebuild_started: datetime | None = None) -> "Progress":
        days = effective_days(account)
        previous = cls.load(saved)
        stamp = int(now.timestamp())
        poll_boundary = gmail_rebuild_started or last_sync_at
        upper = int(min(now, poll_boundary).timestamp()) if poll_boundary else stamp
        gmail_inbox_until = None
        if account.provider == providers.GOOGLE:
            # For older state with no recorded inbox boundary, account creation predates the
            # live cursor. The last poll's completion time or a later round's upper bound may
            # include arrivals the delta still needs to process. Even a wider span can leave
            # mail between account creation and the lost boundary unindexed until a rebuild.
            legacy_until = int(min(now, account.created_at).timestamp())
            if previous is None:
                gmail_inbox_until = upper if gmail_rebuild_started is not None else legacy_until
            else:
                gmail_inbox_until = previous.gmail_inbox_until
                if gmail_inbox_until is None:
                    # A legacy listing only carries its own inbox window while it is open.
                    gmail_inbox_until = (previous.window("INBOX")[1] if "INBOX" in previous.pages
                                         else legacy_until)
                previous.gmail_inbox_until = gmail_inbox_until
        if previous and previous.days != days:
            if gmail_inbox_until is not None:
                upper = min(upper, previous.until)
            previous = None
        inbox_until = min(upper, gmail_inbox_until) if gmail_inbox_until is not None else upper
        since = int((now - timedelta(days=days)).timestamp()) if days is not None else None
        graph = account.provider == providers.MICROSOFT
        imports = not gmail_studio(account)
        if previous and previous.steps():
            # A round ends with its pages. A page that keeps failing, a sweep or a long check of
            # loaded mail holds the next round back for one round interval only.
            page_due = any(previous.retry.get(folder, 0) <= stamp for folder in previous.pages)
            if page_due or stamp < previous.started + _round_seconds():
                # A listing can go on for longer than a day, and one whose continuation keeps
                # expiring starts over each time. A check or a sweep that is due does not wait
                # for the end of the round: it is queued here and takes the next turn, before
                # the listing continues.
                if previous.begin_due(since, stamp, graph=graph, gmail=account.provider == providers.GOOGLE):
                    previous.page_ran = True
                return previous
        if days == 0:
            # Keep only the Gmail poll boundary, with no pending history pages.
            return cls(0, None, upper, {}, gmail_inbox_until=gmail_inbox_until)
        folders = ["SENT", "ARCHIVE"]
        # Graph delta and the bound connector's initial scan already page through INBOX.
        gmail_inbox = gmail_inbox_until is not None and (since is None or since < inbox_until)
        if not previous and (account.provider == providers.IMAP or gmail_inbox):
            folders.insert(0, "INBOX")
        else:
            upper = stamp
        if graph or account.provider == providers.IMAP:
            folders.append(DISCOVER)
        if imports:
            folders.extend(IMPORTED_FOLDERS)
        span = since
        if previous and account.provider != providers.IMAP:
            since = max(since, previous.until - 1) if since is not None else previous.until - 1
        # The first round lists the whole span itself.
        current = cls(days, since, upper, dict.fromkeys(folders, ""),
                      dict(previous.next_watermarks) if previous else {}, checked=stamp, started=stamp, swept=stamp,
                      gmail_inbox_until=gmail_inbox_until, includes_imports=imports)
        if not previous and gmail_inbox and inbox_until != upper:
            current.windows["INBOX"] = [since, inbox_until]
        if previous:
            current.carry(previous)
            if imports and not previous.includes_imports:
                for folder in IMPORTED_FOLDERS:
                    current.windows[folder] = [span, upper]
            current.begin_due(span, stamp, graph=graph, gmail=account.provider == providers.GOOGLE)
        return current

    def carry(self, previous: "Progress") -> None:
        """Take over what the previous round left open."""
        self.named = dict(previous.named)
        self.systems = dict(previous.systems)
        for folder, cursor in previous.pages.items():
            # Behind the fresh folders, in its own window and position.
            self.pages.pop(folder, None)
            self.pages[folder] = cursor
            if not folder.startswith(DISCOVER):
                self.windows[folder] = previous.windows.get(folder, [previous.since, previous.until])
            for kept, old in ((self.watermarks, previous.watermarks), (self.next_watermarks, previous.next_watermarks)):
                kept.pop(folder, None)
                if folder in old:
                    kept[folder] = old[folder]
        self.checks, self.checked = dict(previous.checks), previous.checked
        self.sweeps, self.sweep_window, self.swept = dict(previous.sweeps), list(previous.sweep_window), previous.swept
        for folder in self.sweeps:
            if SWEEP + folder in previous.windows:
                self.windows[SWEEP + folder] = previous.windows[SWEEP + folder]
        self.check_ran, self.page_ran = previous.check_ran, previous.page_ran
        open_steps = set(self.steps())
        self.failures = {step: count for step, count in previous.failures.items() if step in open_steps}
        self.retry = {step: after for step, after in previous.retry.items() if step in open_steps}
        self.expired = {step: count for step, count in previous.expired.items() if step in open_steps}
        self.error = previous.error if self._standing() else ""

    def begin_due(self, since: int | None, stamp: int, *, graph: bool, gmail: bool = False) -> bool:
        """Queue checks and sweeps for moves that preserve the delivery date. Keep each unfinished folder's position."""
        began = False
        imports = tuple(IMPORTED_FOLDERS) if self.includes_imports else ()
        folders = (*CHECK_FOLDERS, *imports, *self.named)
        # A permanently refused folder must not prevent later passes of the others.
        named_checks = self.named or any(key.startswith(PROVIDER_FOLDER) for key in self.checks)
        if (not self.checks or named_checks or imports) and stamp - self.checked >= CHECK_INTERVAL.total_seconds():
            for folder in folders:
                self.checks.setdefault(folder, "")
            self.checked, began = stamp, True
        sweep_folders = folders if graph else imports if gmail else ()
        if sweep_folders and (not self.sweeps or self.named or imports) and stamp - self.swept >= SWEEP_INTERVAL.total_seconds():
            for folder in self.sweeps:
                self.windows.setdefault(SWEEP + folder, self.sweep_window)
            for folder in sweep_folders:
                self.sweeps.setdefault(folder, "")
            self.sweep_window, self.swept, began = [since, stamp], stamp, True
        return began

    def discovered(self, step: str, page: FolderPage, *, graph: bool) -> None:
        """Queue this collection's children and mail, keeping outstanding listings intact."""
        self.advance(step, HistoryPage(cursor=page.cursor))
        self.systems = page.systems
        seen = set(self.children)
        for parent in page.children:
            if parent not in seen:
                seen.add(parent)
                self.children.append(parent)
                self.pages.setdefault(DISCOVER + parent, "")
        lower = self.started - self.days * 86400 if self.days is not None else None
        for key in page.keys:
            previous = self.named.get(key)
            if previous == self.until:
                continue
            self.named[key] = self.until
            if key not in self.pages:
                since = lower
                if previous is not None and graph:
                    since = max(lower, previous - 1) if lower is not None else previous - 1
                self.windows[key] = [since, self.until]
                self.pages[key] = ""

    def finish_inventory(self, stored: list[str]) -> None:
        """Check vanished keys, including pre-import owner moves. Omission alone deletes nothing."""
        for key in list(self.named):
            if self.named[key] != self.until:
                del self.named[key]
                self.watermarks.pop(key, None)
                self.next_watermarks.pop(key, None)
                for prefix, queue in (("", self.pages), (SWEEP, self.sweeps)):
                    queue.pop(key, None)
                    self.windows.pop(prefix + key, None)
                    self.expired.pop(prefix + key, None)
                    self.succeeded(prefix + key)
        for key in stored:
            if key not in self.named:
                self.checks.setdefault(key, "")

    def encode(self) -> str:
        return json.dumps(asdict(self))

    def publish(self, locked: MailSyncState) -> None:
        locked.backfill_cursor = self.encode()
        locked.backfill_after = datetime.fromtimestamp(self.wake(int(datetime.now(UTC).timestamp())), UTC)

    def steps(self) -> list[str]:
        """What is still open, in the order of its turn.

        History pages come first unless a page ran last: then the steps behind them do, so they
        run at least every second turn. Of those, the sweep and the checks of loaded mail, the
        kind that did not run last comes first.
        """
        behind = [[CHECK + folder for folder in self.checks], [SWEEP + folder for folder in self.sweeps]]
        first, second = reversed(behind) if self.check_ran else behind
        return [*first, *second, *self.pages] if self.page_ran else [*self.pages, *first, *second]

    def _queue(self, step: str) -> tuple[dict[str, str], str]:
        """The steps of this step's kind, and the folder it stands for."""
        for prefix, queue in ((SWEEP, self.sweeps), (CHECK, self.checks)):
            if step.startswith(prefix):
                return queue, step.removeprefix(prefix)
        return self.pages, step

    def next_step(self, stamp: int) -> str | None:
        """Take the first step that may run now and move it behind the others of its kind."""
        step = next((step for step in self.steps() if self.retry.get(step, 0) <= stamp), None)
        if step is not None:
            queue, folder = self._queue(step)
            queue[folder] = queue.pop(folder)
            self.page_ran = queue is self.pages
            if not self.page_ran:
                self.check_ran = queue is self.checks
        return step

    def window(self, folder: str) -> tuple[int | None, int]:
        since, until = self.windows.get(folder, (self.since, self.until))
        return since, until

    def wake(self, stamp: int) -> int:
        """When the worker next has something to do: a step that may run, or the next round."""
        pause = stamp + int(PAGE_DELAY.total_seconds())
        if not self.steps():
            return stamp + _round_seconds()
        return min(max(self.started + _round_seconds(), pause),
                   *(max(self.retry.get(step, 0), pause) for step in self.steps()))

    def _standing(self) -> bool:
        return any(count >= VISIBLE_FAILURES for count in (*self.failures.values(), *self.expired.values()))

    def _wait(self, step: str, stamp: int, count: int, code: str) -> None:
        delay = min(RETRY_DELAY * 2 ** min(count - 1, 16), RETRY_DELAY_MAX)
        self.retry[step] = stamp + int(delay.total_seconds())
        if count >= VISIBLE_FAILURES:
            self.error = code

    def failed(self, step: str, stamp: int, code: str) -> None:
        count = self.failures[step] = self.failures.get(step, 0) + 1
        self._wait(step, stamp, count, code)

    def restart(self, step: str, stamp: int) -> None:
        """The provider refused the continuation: the listing (a page or a sweep step) starts again in its window.

        A listing that expires again and again would otherwise start over without end. Each
        restart waits like a failed step, longer each time, and the account status shows it
        from the third one on. Only the end of the listing clears the count.
        """
        queue, folder = self._queue(step)
        queue[folder] = ""
        count = self.expired[step] = self.expired.get(step, 0) + 1
        self._wait(step, stamp, count, "provider_error")

    def succeeded(self, step: str) -> None:
        self.failures.pop(step, None)
        self.retry.pop(step, None)
        if not self._standing():
            self.error = ""

    def advance(self, folder: str, page: HistoryPage, *, catch_up: bool = False) -> None:
        if page.cursor and page.cursor == self.pages[folder]:
            raise ValueError("Repeated history page")
        if page.watermark and (not self.pages[folder] or
                               page.watermark.partition(":")[0] != self.pages[folder].partition(":")[0]):
            self.next_watermarks[folder] = page.watermark
        if page.cursor:
            self.pages[folder] = page.cursor
            return
        del self.pages[folder]
        self.expired.pop(folder, None)
        window = self.windows.pop(folder, None)
        # A listing that outlived its round ended at an older moment. A provider that lists by
        # date continues from there, so nothing between the two rounds is skipped.
        if catch_up and window and (folder in CHECK_FOLDERS or folder in IMPORTED_FOLDERS or folder.startswith(PROVIDER_FOLDER)) and window[1] < self.until:
            self.windows[folder] = [window[1] - 1, self.until]
            self.pages[folder] = ""

    def swept_page(self, folder: str, page: HistoryPage) -> None:
        """A page of the sweep went through: continue its listing, or end it."""
        if page.cursor and page.cursor == self.sweeps[folder]:
            raise ValueError("Repeated history page")
        if page.cursor:
            self.sweeps[folder] = page.cursor
            return
        del self.sweeps[folder]
        self.windows.pop(SWEEP + folder, None)
        self.expired.pop(SWEEP + folder, None)

    def checked_rows(self, folder: str, rows: list[tuple[str, str, str]], limit: int) -> None:
        if len(rows) < limit:
            del self.checks[folder]
        else:
            self.checks[folder] = rows[-1][0]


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


async def _dead_archive_uids(account: MailAccount, page: HistoryPage) -> set[str]:
    """Graph: which archive rows matching copies in this page have lost their provider IDs.

    Graph gives a mail a new ID when it moves. An archive row from the live poll still holds the
    old inbox ID, and one from an owner action holds an ID that works until the mail moves
    again. Only a row whose ID is gone may take the copy as its own mail
    (`mail_message.insert_history`); a row whose ID still names a mail keeps it, and the copy
    gets its own row. A page without such a row costs no request.
    """
    if account.provider != providers.MICROSOFT:
        return set()
    uids = await mail_message.unproven_archive_uids(account.id, page.rows, body_version=BODY_VERSION)
    return await sync_graph.gone_from(account, "ARCHIVE", uids) if uids else set()


def _check_rows(account: MailAccount) -> int:
    if gmail_studio(account):
        return CONNECTOR_CHECK_ROWS
    return IMAP_CHECK_ROWS if account.provider == providers.IMAP else CHECK_ROWS


async def _gone(account: MailAccount, state: MailSyncState, folder: str, rows: list[tuple[str, str, str]]) -> set[str]:
    """The provider IDs among ``rows`` whose mail the provider proves gone from ``folder``.

    Every provider answers from IDs, flags or labels and reads no mail content. An ID without an
    answer keeps its row, also when the question failed for that one mail or its thread: Gmail
    or Graph refused it, a Studio connector refused the thread or listed a member without an ID
    that can be used, an IMAP server answered with an item that cannot be placed
    (`sync_types.one_mail`). The check still counts as done for these rows. A failure that
    concerns the whole account (`sync_types.concerns_account`) fails the whole check, which is
    then retried.
    """
    if not rows:
        return set()
    if gmail_studio(account):
        threads: dict[str, set[str]] = {}
        for _, uid, thread_id in rows:
            if thread_id:
                threads.setdefault(thread_id, set()).add(uid)
        with connector_throttle.sync(account.id):
            async with connector_mailbox.bound_mailbox(
                account, cursor=state.connector_cursor, generation=state.connector_generation, observed=state, check_after=True,
            ):
                return await sync_connector.gone_from(account, folder, threads)
    provider = {providers.IMAP: sync_imap, providers.GOOGLE: sync_gmail}.get(account.provider, sync_graph)
    return await provider.gone_from(account, folder, [uid for _, uid, _ in rows])


async def _recover_gmail_history_bodies(account: MailAccount, state: MailSyncState, messages: list[MailMessage]) -> None:
    if not messages:
        return
    reads = sync_gmail.reread_history_bodies(account, messages, max_body_chars=mail_env.mail_sync_max_body_chars)
    async with aclosing(reads):
        async for message, parsed, reason in reads:
            # Settle each item under the current lease. A later account failure must not undo an
            # earlier item's refusal and make the next check spend its one retry again.
            async with mail_sync_state.backfill_transaction(account, state) as (session, _):
                try:
                    await mail_message.settle_gmail_history_body(
                        session, message, parsed, body_version=BODY_VERSION, html_version=HTML_VERSION,
                    )
                except mail_message.UnstorableMessage as error:
                    reason = error.reason
            if reason:
                logger.warning("Gmail history body unavailable after reread (%s)", reason)


async def run_page(account: MailAccount) -> None:
    if not supported(account) or effective_days(account) == 0:
        return
    now = datetime.now(UTC)
    state = await mail_sync_state.claim_backfill(account, now, now + timedelta(minutes=3))
    if state is None:
        return
    retry = step = None
    try:
        if not available(account, state):
            raise mail_sync_state.StaleMailSync
        progress = Progress.resume(state.backfill_cursor, account, now, state.last_sync_at)
        step = progress.next_step(int(now.timestamp()))
        if step is None:
            # Every open step waits for its retry, and the next round is not due yet.
            await mail_sync_state.defer_backfill(state, datetime.fromtimestamp(progress.wake(int(now.timestamp())), UTC))
            return
        # Save the original continuation at the back of the queue even if the step
        # times out, repeats its cursor or fails during publication.
        retry = Progress.load(progress.encode())
        if step.startswith(DISCOVER):
            graph = account.provider == providers.MICROSOFT
            try:
                async with asyncio.timeout(PAGE_TIMEOUT):
                    if graph:
                        inventory = await sync_graph.history_folders(
                            account, step.removeprefix(DISCOVER), progress.pages[step], progress.systems,
                        )
                    else:
                        inventory = await sync_imap.history_folders(account)
                progress.discovered(step, inventory, graph=graph)
                if not any(key.startswith(DISCOVER) for key in progress.pages):
                    progress.finish_inventory(await mail_message.stored_provider_folders(account.id))
                progress.succeeded(step)
            except HistoryCursorExpired:
                progress.restart(step, int(datetime.now(UTC).timestamp()))
            async with mail_sync_state.backfill_transaction(account, state) as (_, locked):
                progress.publish(locked)
            return
        if step.startswith(CHECK):
            folder, limit = step.removeprefix(CHECK), _check_rows(account)
            rows = await mail_message.loaded_rows(account.id, folder, after=progress.checks[folder], limit=limit)
            candidates: list[MailMessage] = []
            if rows and account.provider == providers.GOOGLE and account.auth_type == "oauth2":
                candidates = await mail_message.missing_gmail_history_bodies(
                    account.id, folder, [message_id for message_id, _, _ in rows], version=BODY_VERSION,
                )
            async with asyncio.timeout(PAGE_TIMEOUT):
                if candidates:
                    present: set[str] = set()
                    gone = await sync_gmail.gone_from(account, folder, [uid for _, uid, _ in rows], present=present)
                    await _recover_gmail_history_bodies(account, state, [row for row in candidates if row.provider_uid in present])
                else:
                    gone = await _gone(account, state, folder, rows)
            async with mail_sync_state.backfill_transaction(account, state) as (session, locked):
                await mail_message.drop_gone(session, account.id, [folder], gone)
                progress.checked_rows(folder, rows, limit)
                progress.succeeded(step)
                progress.publish(locked)
            return
        sweep, folder = step.startswith(SWEEP), step.removeprefix(SWEEP)
        since, until = progress.windows.get(step, progress.sweep_window) if sweep else progress.window(folder)
        request = HistoryRequest(folder, since, until, max(1, min(25, mail_env.mail_sync_page_size)),
                                 mail_env.mail_sync_max_body_chars, (progress.sweeps if sweep else progress.pages)[folder],
                                 sweep=sweep)
        dead: set[str] = set()
        try:
            async with asyncio.timeout(PAGE_TIMEOUT):
                page = await _fetch(account, state, progress, request)
                dead = await _dead_archive_uids(account, page)
        except HistoryCursorExpired:
            # A provider may expire a continuation. Restart just that listing in its original window.
            progress.restart(step, int(datetime.now(UTC).timestamp()))
            page = None
        refused: list[str] = []
        async with mail_sync_state.backfill_transaction(account, state) as (session, locked):
            if page is not None:
                if sweep:
                    progress.swept_page(folder, page)
                else:
                    progress.advance(folder, page, catch_up=account.provider != providers.IMAP)
                if page.generation:
                    await mail_message.retire_imap_generation(session, account.id, folder, page.generation)
                refused = await mail_message.insert_history(session, account.id, page.rows,
                                                            imap=account.provider == providers.IMAP, body_version=BODY_VERSION,
                                                            dead=dead)
                progress.succeeded(step)
            progress.publish(locked)
        # After the commit: the page and its continuation are stored without these mails.
        for reason in page.skipped if page is not None else ():
            logger.warning("Mail history: mail skipped, it could not be read (%s)", reason)
        for reason in refused:
            logger.warning("Mail history: mail skipped, the index cannot hold it (%s)", reason)
    except mail_sync_state.StaleMailSync:
        await mail_sync_state.defer_backfill(state, datetime.now(UTC) + PAGE_DELAY)
    except Exception as error:
        # The live poll owns sign-in status. Even a provider's 403 quota refusal only pauses history.
        delay = RETRY_DELAY
        if isinstance(error, httpx.HTTPStatusError):
            seconds = connector_throttle._retry_after(error.response.headers.get("Retry-After"))
            delay = max(delay, timedelta(seconds=min(seconds, 86400 * 365)))
        failed_at = datetime.now(UTC)
        until = failed_at + delay
        if retry is not None and step is not None:
            stamp = int(failed_at.timestamp())
            retry.failed(step, stamp, _error_code(error))
            # The other steps go on after the pause. With none left, wait for this step's own retry.
            until = max(until, datetime.fromtimestamp(retry.wake(stamp), UTC))
        await mail_sync_state.defer_backfill(state, until, cursor=retry.encode() if retry is not None else None)
        logger.warning("Mail history step deferred: %s", type(error).__name__)


def import_error(state: MailSyncState | None) -> str:
    """The code of a history step that keeps failing, for the account status; empty otherwise."""
    try:
        progress = Progress.load(getattr(state, "backfill_cursor", "") or "")
    except (TypeError, ValueError):
        return ""
    return progress.error if progress else ""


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
