# Worker and periodic sync

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

`api/mail/jobs.py` processes the durable `mail_job` queue in the **API process**.
`MAIL_WORKER_ENABLED` (default `true`) starts the worker at API startup;
`MAIL_WORKER_POLL_SECONDS` (default `2`) controls the wait between checks.
`MAIL_SYNC_INTERVAL_MINUTES` (default `5`, `0` disables periodic sync) controls enqueueing
active accounts; recently synced accounts and accounts whose last error was `auth_expired` are
skipped. Manual sync and the OAuth callback after reconnection enqueue these accounts too; the
worker must be running to execute them. `MAIL_SYNC_STALE_MINUTES` (default `10`) determines
when a locked job is stale. A sync that ends with an error fails its job instead of finishing it: connection and
provider errors, including a failed name lookup, run again 30 and then 60 seconds after the failed run ends (three attempts in all), while `auth_expired`,
a missing or unreadable workspace secret, missing Mistral access and a mail host outside the
allowlist fail at once, because only the owner can fix them. The job records the sync error code. After a successful sync with new mails, an insight job is enqueued
to fill in missing summaries. The worker uses the saved language, or the last confirmed browser hint in browser mode;
when no browser hint exists it falls back to English. Each failed summary logs only the cause
class and HTTP status. If the model API rejects a call with 401, 402 or 403, the job stops its
batch and insight jobs pause: the wait starts at five minutes, doubles per consecutive access error
and never exceeds an hour (remembered in the API process, forgotten on restart). That job, and every
insight job (plain or verified) that starts while the pause lasts, goes back into the queue until the
pause ends, without a model call and without using up its three retries (`mail_job.defer`); it then
reads its batch again, so no skipped mail is lost. While a plain job waits, a new request for the same
account joins it, so after the pause it drains what piled up: one batch per run, the next run 30 seconds
later (`INSIGHT_FOLLOW_UP`, to stay clear of rate limits), as long as a run read a full batch and stored
at least one summary. A run that stores nothing ends the drain, so mail that keeps failing cannot hold
the job in a loop; an access error during the drain sends the job back to wait for the pause. A job that
never paused keeps one batch per run. Any answer from the model clears the pause, including an on-demand summary, which
is never paused; jobs already waiting keep their time, at most the pause length. Rate limits, server
errors and timeouts do not pause; the batch continues with the next mail.

When the text version (`body_text` in `sync_types.py`) changes, `BODY_VERSION` is incremented.
Each subsequent sync rereads up to 25 INBOX mails with an older version from the provider
(without marking them read) and overwrites text and snippet in the same row; its summary is
discarded if the text changes or remains empty. If the provider no longer knows the mail or
returns it under a different message ID, the old text remains and only the version increases.
IMAP rereads (text and HTML) read only rows of the live mailbox generation (UIDVALIDITY); a row of
another or an unknown generation keeps its stored text and is asked for again later.
A mail that cannot currently be read (server error, rate limit, connection loss) is retried
later; the others still count. Its wait doubles per failure, from one hour to one day (remembered
in the API process, forgotten on restart), so a few unreadable mails do not hold up the others.
A summary is stored only while the mail still has the text read by the model; new text and
discarding the old summary occur in one transaction. A reread error leaves the sync itself
successful.

When Microsoft Graph rejects the stored delta or next link (`410 Gone`, or an error code such as
`syncStateNotFound`), the sync starts a fresh delta enumeration and keeps the stored mail. Once that
round has reached its delta link, the sync checks the stored INBOX mails one by one against Graph's
inbox, at most 200 per poll and four at a time, and moves to the archive those Graph answers with
`404`. Mail the same poll has just returned needs no check, and an id Graph rejects as unreadable
(`400`) keeps its row. Until every stored mail has been checked, the stored cursor starts with
`inbox-check:<last checked id>|`, so each poll continues where the last one stopped. A Graph error
or timeout during the check pauses it until the next poll: no further check starts, the ones already
sent may finish, and the next poll continues at the first mail without an answer; the poll's delta
changes still count. The checks of one poll get 30 seconds in all; checks still open then are
cancelled and come first on the next poll. When Graph refuses the same mail with a client error
on three polls in a row (a `4xx` other than `400`, `404`, `408` and `429`), that mail keeps its
row, as for an unreadable id, and the check goes on after it; the cursor carries that mail and the
count after the last checked id (`;<id>;<polls>`). Server errors (`5xx`), `408`, `429`, timeouts
and connection errors say nothing about the mail: they only pause the check and never count toward
this, so a mail Graph keeps failing on with a server error holds the check at that mail until Graph
answers. A mail that leaves after its check comes back as a removal in a later delta round.

## Notifications

`api.notifications.notify(kind, params, target, dedupe_key)` is the one function every producer
calls. It stores one `notification` row per `dedupe_key` (`INSERT … ON CONFLICT DO NOTHING` on the
unique key), accepts only an in-app `target` path, never raises, and on any failure logs the cause
class alone and answers `False`, so a producer's job or request never fails because of it. Stored
parameters hold IDs and counts, not mail text; `/api/v1/notifications` renders the current subject
(an account's name) from live data and answers `null` once it is gone.

The first producer is a sync that ends in `auth_expired`. The dedupe key is the account alone
(`account_auth_expired:<account>`), so the unique key holds one entry for the whole expiry, whatever
`last_error` later polls write in between (a timeout turns it into `unreachable`, the next
`auth_expired` still finds the key taken). Only recovery frees the key; it renames the stored
entry's key to `<key>#<id>` (`notification.release`), the entry stays in the list, and expiring
again is a new entry.

`api/mail/expiry.py` is the one place that decides this, and nothing else calls
`mail_sync_state.fail_poll`, `chat_settings.invalidate_connector` or the notification producers
(`test_only_the_expiry_module_records_or_ends_an_expiry` checks it). Recording `auth_expired`:
`expiry.fail_poll` (a poll that failed with that code and was still current) and
`expiry.invalidate_connector` (a lost connector mailbox proof, from a sync *or* a connector mail
action; it answers whether the error was recorded, so a newer proof notifies nothing). A poll that
a lost proof superseded notifies nothing itself: `invalidate_connector` already did. Ending the
expiry, through `expiry.recovered`: a sync that succeeds (end of `sync_account`), a stored new
credential (IMAP connect, both OAuth callbacks, connecting a Studio connector again) and a removed
account.

The routes are browser-only: the list is in `BROWSER_ONLY_GET_OPERATIONS`, marking read is in
`MUTATING_OPERATIONS`, and `/api/mcp` serves only its four mail tools. The worker's hourly cleanup
(`notifications.cleanup`) removes read and dismissed entries older than `notification.RETENTION`
(30 days); unread entries stay. It also keeps an entry whose key still holds an ongoing expiry (a
read entry of an account that has not recovered), because that row is the only dedupe record; the
entry becomes removable once its key is released.

If Studio stops an inactive instance, the worker and thus polling also pause until a new request
restarts the instance. 31 minutes of idle time were measured **without** a stop; behavior for
longer periods has not been measured.
