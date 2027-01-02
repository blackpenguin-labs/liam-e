# Worker and periodic sync

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

`api/mail/jobs.py` processes the durable `mail_job` queue in the **API process**.
`MAIL_WORKER_ENABLED` (default `true`) starts both lanes at API startup. The mail lane handles
sync (including calendar sync), rules, folder cleanup and push. The summary lane handles
`insights` and `verified_insights`, one job at a time. Both claim from `mail_job` with disjoint
kind filters, including when reclaiming stale jobs. Sync and push can run while a summary waits
for the model. `MAIL_WORKER_POLL_SECONDS` (default `2`) controls each lane's wait between checks.
At shutdown the API signals both lanes and waits for them to exit before disposing of the
database. After ten seconds it cancels any lane still working and waits for cancellation to finish.
`MAIL_SYNC_INTERVAL_MINUTES` (default `5`, `0` disables periodic sync) controls enqueueing
active accounts; recently synced accounts and accounts whose last error was `auth_expired` are
skipped. Manual sync and the OAuth callback after reconnection enqueue these accounts too; the
worker must be running to execute them. A new sign-in of the owner, or a Studio connector registered
again for its proven mailbox, clears the stored `auth_expired` ([Notifications](#notifications)), so
periodic sync covers the account again. `MAIL_SYNC_STALE_MINUTES` (default `10`) determines
when a locked job is stale. A sync that ends with an error fails its job instead of finishing it: connection and
provider errors, including a failed name lookup, run again 30 and then 60 seconds after the failed run ends (three attempts in all), while `auth_expired`,
a missing or unreadable workspace secret, missing Mistral access and a mail host outside the
allowlist fail at once, because only the owner can fix them. The job records the sync error code. A sync that stores new mail, or drops an insight because the
text changed, stores the account's insight job in the same transaction (`mail_job.queue_insights`,
key `insights:<account>`), so the mail and the job that fills in its summary exist together or not
at all; never queue it in a second step after the commit. A queued job waiting for a later moment
is moved to now. If the job is already running, the sync marks it for a follow-up because it may
have read its batch already. A retry or deferral covers the new mail on its next claim. If the
running job finishes or fails for good, its settlement queues a fresh job in the same transaction.
The summary worker uses the saved language, or the last confirmed browser hint in browser mode;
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
never paused keeps one batch per run. An answer to a request started after the most recent access
error clears the pause. On-demand summaries can make that request during the pause. A background
summary already in flight can still be stored, and the next request checks the pause again. Jobs
already waiting keep their scheduled time. Rate limits, server errors and timeouts leave the access
pause alone, and the summary batch continues with the next mail.

With `MAIL_CLASSIFICATION_ENABLED=true` (default off), the summary lane also classifies indexed
inbox and archive mail in active accounts, including read and backfilled mail. It skips sample
accounts, unverified connector rows and mail without text. Each pass selects up to 20 distinct
unclassified messages, newest first, with at least 30 seconds between passes.
`MAIL_CLASSIFICATION_CONCURRENCY` accepts `1` (the default), `2` or `4` (the hard maximum).
The single batch refills each slot as it finishes and checks each selected row again before
classifying it. Due or running sync and summary jobs take precedence before each model request,
including retries, format fallback and probes. A batch that observes a higher-priority job stops
dispatching requests for that pass. The summary worker keeps polling while classification requests
are in flight, so it can claim a summary even while those requests finish. During shutdown started
requests can finish within the worker's existing grace period. Forced cancellation joins all
classification tasks before database disposal. Classification asks the configured insight model
for category and tags with `MAIL_INSIGHT_MAX_TOKENS` and retries once without the limit if the
provider returns HTTP 400.
It writes only `mail_classification`, keeping the first answer and discarding a result if the
message changed while it was being classified. It shares the model access pause with summaries.
After a final HTTP 400, 413, 422 or 5xx, the worker asks the same model to classify a short
synthetic mail with the same request options. A usable answer counts the original refusal as
one attempt and the batch continues. The probe contains no mailbox data and stores nothing.
If the probe fails or the worker must yield before sending it, the pass ends without charging
an attempt. Other model service failures also stop new requests for the pass without charging
an attempt to the affected mail. Already-started requests can finish and save guarded results.
Unusable answers to mail requests still count. After three counted attempts the worker skips
that mail on later passes. Failures are logged without message details. A worker restart resets
the retry counts and the access pause. The [operator guide](../self-hosting.md#classification-concurrency)
covers rollout, rollback and aggregate measurements.

The [synthetic worker test](../../apps/api/tests/test_mail_classification_job.py) ran the same
20 mails through `summary_loop` at each cap. The test uses in-memory storage and a provider stub
with request delays of 10–40 ms. Timing covers one pass and excludes the 30-second quiet interval.

| Cap | Elapsed | Mail/s | Peak active requests | Errors |
| --- | ---: | ---: | ---: | ---: |
| 1 | 0.510 s | 39.2 | 1 | 0 |
| 2 | 0.269 s | 74.2 | 2 | 0 |
| 4 | 0.150 s | 133.0 | 4 | 0 |

These measurements verify worker concurrency with the stub. Actual model capacity and end-to-end
backfill throughput require separate measurement. The priority test holds a classification
request open and verifies that the worker claims and starts a queued summary before that request
completes, with no further classification dispatch in the pass.

Routine runs (#304) use their own queue (`routine_run`) and loop beside the two mail job lanes
([routines.md](routines.md#the-lane)).

When a sync job finishes, the mail worker queues an in-memory newsletter precheck for its account.
One account runs at a time, starting when the mail lane is idle. The precheck runs alongside that
lane and starts new reads only while the lane is idle. It checks only the newest inbox mail per sender
with a one-click candidate, up to 40 candidates and ten originals per run, with a one-second pause
after each fetch. Later runs resume from the last sender checked until the scan reaches the end.
It skips seed accounts and providers without originals. Incomplete checks stay eligible at the
next successful sync. The precheck shares in-flight reads and the four-check process limit with
newsletter listings and writes the same display verdicts.

One mail never costs the page it came with. Every provider parser returns its row through
`sync_types.storable`, which removes the characters no Postgres text value takes (U+0000 and
half a surrogate pair), caps subject and sender at 2,000 characters and stores a sender address
above 320 characters as none. A text it removed a character from loses `body_complete`, so
the history import takes its row for the mail of no other row
([One archive row per mail](#one-archive-row-per-mail)). `upsert_message` writes each row
inside a savepoint. A row the database still refuses (SQLSTATE class 22 or 54000; the driver
reports a value it cannot encode as 22000) raises `UnstorableMessage`: the live poll and the
history import leave that mail out, log the reason code and nothing of the mail, store the
rest of the page and move the cursor on.
A stored row whose refresh is refused keeps its old values, and the read and star state the same
poll reports beside the row is not applied to it either; leaving the inbox still is. Every other
database error still fails the page.

A page changes a stored row before it writes that row's mail: a mail back in the inbox moves its
row there from the archive or the trash, changes its labels and merges its copies
(`reconcile_label_folders`, `reconcile_native_trash`, `restore_imap_flagged`). So the live poll
applies a page inside a savepoint (`mail_message.savepoint`). When a mail is refused, the
savepoint takes the whole page back and `sync._apply_changes` applies it again without doing
anything for that mail: its stored row stays in its folder, with its labels and copies as they
were. The second pass refuses nothing, because every refused mail is known by then.

The provider's own ids (message id, thread id) are never cleaned: they are compared with the
provider's answers and sent back to it, so a changed id would name another mail or none. A mail
whose thread id the index cannot hold is refused with its row as above. Only IMAP has no thread
id of its own: the `Message-ID` header stands in, and one the index cannot hold is left out, so
that mail is stored without a thread link.

The live poll leaves out an entry whose id no request or query can carry (`sync_types.usable_id`:
missing, no text, empty, or text with U+0000 or half a surrogate pair; an entry that is no object
has no id), at the place where the provider answer is parsed and before the id is put into a
request, bound in a query or stored:

- Gmail: the message id of a history entry, of a line of the rebuild listing and of the full
  message answer, before an HTML part is asked for under it (`sync_gmail._usable`).
- Graph: the message id of a delta entry, a removal included (`sync_graph._delta`).
- IMAP: a token of the UID search answer that is no UID (`sync_imap._fetch`).
- Studio connector: the thread id of a listed thread and the message id of a listed member, both
  before the thread is read in full (`_thread_page`; the member list then counts as unknown), the
  thread id of a full thread answer (`_thread_messages`: an answer that does not name its thread
  by a usable id, a missing one included, gives no members), and the message id of a member in a
  thread answer (`_indexed_message`).

Two entries are skipped without marking the page, as they were before this rule
(`sync_types.absent_id`: the message id is missing, null or empty, so the entry names no mail): a
Gmail history entry (`sync_gmail._names_no_message`) and a Studio thread member, in a listing or
in a thread answer (`sync_connector._no_member_id`). The poll stays complete and the scan position
advances. The valid members beside a skipped one keep the labels the listing gave them, the member
list still counts as partial, so nothing is inferred from its size, and a thread answer with such
a member is read again later as a deferred thread. A message id that is stated but cannot be used,
and every other entry above (a thread id, a line of the Gmail rebuild listing, the full message
answer), keeps the page incomplete.

One rule applies to the page such an entry was on (`SyncChanges.incomplete`, applied in
`sync._sync_account` and `sync._apply_page`). The left-out entry may have named any stored mail,
so the page only adds or updates the mail it could use (`SyncChanges.keep_additions`): it
removes, moves, trashes and archives nothing, a rebuild deletes no stored row, and the scan
position stays where it was (the cursor, the connector's progress and deferred threads, the
first-import state). A mail the page saw leave the inbox is not stored as inbox mail either.

Nor does such a page bring a stored row into the inbox. A mail whose row the index holds outside
the inbox is left out of it, and its row is neither moved nor merged with a copy: for Gmail and
the Studio connector a mail held in any other folder (`mail_message.held_uids`; the label
reconciliation is not run), for Graph and IMAP a mail the app moved to the trash (the native
trash reconciliation is not run), and for IMAP a mail whose row a `\Deleted` flag hides (the row
is not restored). The page asks the provider for no confirmation of such a mail either (Gmail's
label read, the Graph and IMAP inbox check, the connector's point read for a trash conflict), so
a failing confirmation cannot stop the usable mail from being saved. A rebuild after a new IMAP
UIDVALIDITY that lists a UID an inbox row of the old generation also carries leaves that row as
it is and does not store the delivery; a log line counts such deliveries, and the rebuild of the
first complete answer stores them.

Two connector cases follow from the same rule. A search for unread threads that left an entry out
marks no stored mail read: it names its unread threads and proves nothing about the others. And a
verified poll that falls back to its checkpoint after a throttled read publishes that checkpoint
as an incomplete page when any answer of the poll left an entry out, also an answer read after
the checkpoint was taken.

A poll can drop the page it was building and build another, and the page built last then does not
know the entry an earlier answer left out. One flag per poll (`sync_types.PollFlag`) therefore
outlives the page: it is only ever set, it holds no mail, and it marks the page that is published
incomplete (`PollFlag.mark`). Once an unusable ID was seen anywhere in the poll, nothing is
removed, moved, merged or rebuild-deleted and no scan position advances:

- Gmail: a history page followed by a 404. The rebuild that starts over deletes nothing and keeps
  the cursor.
- Graph: a delta page followed by a reset request. The round that starts over keeps the cursor
  and moves nothing out.
- Studio connector: the historical scan of an import whose continuation is refused, whether it
  starts over (400, 410) or is deferred (any other failure, `sync_connector.fetch_changes`), and
  the fallback of a verified poll to its checkpoint (`sync._sync_account`).
- IMAP: one search answer builds one page, with no restart or fallback in between, so the page's
  own flag is the poll's.

The flag carries no rows. A restart, reset or fallback publishes only what its own run read: the
usable mail of a page that was dropped is not stored by this poll. Since the scan position stays,
a later poll reads from the same place again, and the mail is indexed once a poll reads it on a
page it publishes (#666 tracks this limit).

An incomplete first poll of an inbox-only connector saves no scan position at all, so the next
poll is a first import again.

One unusable entry never discards what the answer says about usable ones. A connector listing
that names a member without a usable ID still gives the labels of its other members, each for
exactly that member (`sync_connector._Members`). It no longer says which members the thread has,
so nothing is inferred from its size: a thread with one mail is not taken for an inbox mail, and
an archived mail is not brought back.

The next poll therefore reads the same page again, and what that page reported beyond additions
is applied once the answer can be used whole. While the provider keeps returning the unusable
entry, the account takes in the mail of that page and nothing after it. The rule also leaves
cases open: an unusable thread id on a Gmail or Graph mail (its row is refused by the write, as
above), an answer of another shape than expected, and a rebuild that stops at its limit. #666
tracks what goes beyond this rule.

The history import also leaves out a mail it cannot read or parse
([A mail that cannot be read](#a-mail-that-cannot-be-read)).

The store of a history page (`mail_message.insert_history`) goes further. Its lookups over
the rows of a page (the stored rows under the page's provider IDs, the rows of an earlier IMAP
generation and the stored rows a mail may be, `_mail_keys`; also `unproven_archive_uids`
before it) leave out every value that holds U+0000 or a surrogate (`_bindable`): no stored row
holds one, so the lookup misses nothing, and the mail is then refused by its own write. An
archive row also never remembers a copy whose provider ID it could not hold (`_rememberable`,
2,048 bytes): that copy takes the ordinary path, where the database stores or refuses it alone.

A Graph history listing, a round's page or a sweep, keeps only the entries whose ID has the
form of a Graph message ID (`sync_graph._listed`: Base64 text in either alphabet, at most 1,024
characters). Any other entry is left out before its ID is looked up in the index
(`held_uids`), put into a request URL or stored. It only skips itself: the page goes on with
the mail listed after it, and a log line counts the skipped entries without their values. An
ID of that form that Graph then refuses to read is left out as well
([A mail that cannot be read](#a-mail-that-cannot-be-read)). A Gmail history listing leaves
out a listed ID that holds U+0000 or a surrogate before its own lookup (`known_uids`) binds
the IDs of the page. The live poll leaves such an ID out as described above.

Subject and From are stored cleaned and capped, so for such a mail the stored header differs
from the one the provider returns. `connector_mailbox.bound_inbox_message`, which proves a mail
by these two headers before a label change on an incoming-only connector mailbox, compares them
as they are: it refuses the change for a mail whose stored headers were cleaned or capped.

The ids a mail states in its own headers (`rfc_message_id`, `references`) are compared as whole
values: a copy in another folder is recognised by its Message-ID and a reply names it. Removing
characters could make two different values equal, so `storable` stores one the index cannot hold
as none instead of cleaning it.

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

## Historical mail

With periodic sync enabled, `api/mail/backfill.py` runs in its own task. `MAIL_BACKFILL_DAYS`
defaults to 365. Zero disables the task for every account. The browser-only
`mail_account_update` operation accepts a `backfill` choice with `enabled` and `span`.
An empty span (`null`) follows the deployment default. The other choices are `30d`, `90d`,
`1y` (365 days), `5y` (1825 days) and `all` (no lower date bound). Switching off keeps the
span and checkpoint. A changed effective span starts a new scan at the next due page.
Neither change removes indexed mail or resets a provider cooldown. The worker checks the
account choice both when claiming a page and before publishing it.

Each account needs a successful live poll first. The worker rotates
through folders, newest first within each folder, with at most 25 messages per request
(`MAIL_SYNC_PAGE_SIZE` if smaller) or ten Studio threads. It waits 30 seconds between pages.
After a round it checks for newer sent, archived and named-folder mail at the sync interval, at least
five minutes apart. Search and chat accept `folder=SENT` explicitly. The default inbox,
unread counts, newsletter detection and the INBOX-only agent read facade exclude sent mail.

Native Gmail, Outlook and IMAP include spam and trash in the same page rotation and
removal checks. Gmail and Graph also sweep the configured span for moves that keep the
delivery date. IMAP follows mailbox UIDs and checks the special-use roles before falling
back to conventional names. Imported spam and trash stay outside chat, automation and
the inbox count. Studio connectors have no such import.

On Outlook with own OAuth and on IMAP each round also discovers named folders, including
subfolders. Discovery uses a leased step (`folders:`) and Graph queues each continuation and
child collection separately. A new folder starts with the account's full span even when the
other folders already have checkpoints. The mail view and the owner's chat use the existing
`PROVIDER:` keys and the chat's `provider_folder` path. These imports start no automatic
summary, classification, important-mail notification or rule. With import off the worker
does no discovery. The browser and chat can still request the live folder list.

- Gmail lists messages in a fixed time window and follows page tokens. A complete live poll
  that establishes a fresh Gmail history cursor bounds the inbox scan at the poll's start,
  so the next delta handles arrivals during the poll.
  Even with history import off, the live poll saves that boundary without queuing pages.
  Later rounds keep the poll boundary for an inbox scan after a span change. A legacy import
  checkpoint can reuse its open inbox window on a span change. When no inbox boundary or open
  inbox window is available, the inbox scan ends at account creation so the live delta can
  still process new arrivals. Older inbox mail between account creation and the lost boundary
  can remain unindexed, even after a span increase, until a complete Gmail cursor rebuild
  establishes a new boundary.
  A delivery to oneself with both INBOX and SENT stays in the inbox, including on Studio.
  Archive includes user-labelled mail outside INBOX, SENT, drafts, spam and trash.
- Microsoft Graph already pages the inbox by delta. The worker follows same-origin next
  links for archive and named folders ordered by receipt time and for sent items by sending time. A move
  into one of these folders leaves that time as it was and gives the mail a new ID, so a
  later round, which lists only the time since the round before, never meets a mail that
  was moved in. Once every 24 hours (`SWEEP_INTERVAL`) the worker therefore lists the whole
  span of these folders again (a sweep). It requests up to 25 IDs, dates and draft flags
  per page and reads the content of each missing mail. For named folders it checks IDs in
  that folder (`mail_message.known_uids`), for sent and archive across the account
  (`mail_message.held_uids`). A listed entry whose ID
  is no Graph message ID is left out and the page goes on (`sync_graph._listed`), and so is a
  mail Graph refuses to read ([A mail that cannot be read](#a-mail-that-cannot-be-read)). A mail
  that enters the archive or the sent folder with an older date is found within that
  interval plus the time the listing takes. A sweep is a listing of its own
  (`sweep:<folder>` steps) with its own window and position.
  It runs one request per turn behind the round's pages, in turn with
  the check of loaded mail below, and holds back the next round no longer than a check
  does. With named folders, each day the worker queues the folders that finished and keeps
  any unfinished listing in its original window. A refused continuation restarts only that
  listing, with the same growing wait as a
  page. A checkpoint from before sweeps existed is swept from its next turn on.

  Pages and the steps behind them take turns as well (`Progress.page_ran`): while a sweep or
  a check is open and may run, it gets at least every second turn of the account. Every
  round begins with fresh pages, so a worker that reaches the account only as often as a
  round has pages would otherwise never get to them. A step that waits for its retry leaves
  its turn to a page.

  A sweep or a check whose interval has passed is queued on the account's next turn, also
  while a listing of the round still continues (`Progress.begin_due`). A listing can go on
  for longer than a day, and one whose continuation keeps expiring starts over each time,
  so the end of the round is no condition. A step queued beside a continuing listing takes
  that turn, before the listing's next page.
- IMAP opens each selectable mailbox read-only and uses descending UID ranges, the server's
  INTERNALDATE and BODY.PEEK. It checks the inbox generation and stops at the live poll's
  highest UID. Archive, sent and each named folder have independent UIDVALIDITY and UIDNEXT
  values. A role-aware LIST and fallback names separate ordinary mailboxes from system
  mailboxes. The live poll reads the
  flags of indexed inbox mail to see what was read, flagged, moved or deleted elsewhere: of
  every indexed mail while the inbox holds at most 400; beyond that of the newest 200 on
  every poll and of one slice of the older ones, which is 2,000 mails or a sixth of them,
  whichever is more. A change to indexed inbox mail therefore shows on the next poll for up
  to 2,200 indexed mails and within six polls (`FLAG_ROTATION_POLLS`) for any number. The
  slice follows the account's poll counter, which a confirmed folder action also advances;
  such a poll can skip a slice, which then waits one more rotation.
- A verified Studio Gmail binding already pages the inbox. The other folders use
  `search_threads` and per-message labels, with the same mailbox proof before and after each
  page. Unbound accounts and other Studio connectors have no additional scan.

### One archive row per mail

An IMAP archive action stores the destination UIDVALIDITY and UID when COPYUID supplies them.
A legacy or external IMAP or Graph move leaves an archive row without the mail's ID in the
archive. The copy the scan meets there is that mail and gets no second row. `_same_mail` in
`db/accessors/mail_message.py` decides it. All of these must hold:

- Message-ID (also when both have none), sender address and subject agree.
- Both bodies are proven whole and exactly equal. A body is whole only when the mail has a
  structure of which the extraction is known to lose nothing
  ([below](#structures-known-to-keep-everything)) and the sync that stored it lost nothing
  on the way: it did not cut it at `MAIL_SYNC_MAX_BODY_CHARS`, removed no character from it
  and, for IMAP, replaced no byte while decoding it.
  `mail_message.body_complete` records that: the stored row must carry it, and the scan must
  know the same of the copy's body. With `html_status=available`, both rows must also carry
  the same HTML extraction revision (at least `HTML_IDENTITY_VERSION`) and identical stored
  HTML. Old HTML and independently refreshed text or HTML carry no joint proof. For a body
  stored as plain text, old attachment metadata that lists a text file leaves it unclear
  whether that part was inline. The length of a text proves nothing, because the limit can change.
- The mails share a Message-ID or a date.

The Message-ID and the date never decide without the body, because a sender sets both: two
mails that agree in Message-ID, sender, subject and date but not in their text both keep
their row, and so do two mails that share only subject, sender and date. A common beginning
is no agreement, however long it is: a longer mail can begin like a shorter one. Two texts
that are equal up to a cut are no agreement either, because the mails can differ behind
it. On any doubt both mails keep their row.

Texts are compared within one extraction version (`BODY_VERSION`), because another
extraction can turn the same mail into any other text. An archive row without a provider ID
is never re-read and keeps the text of the extraction that stored it. An IMAP or Graph
archive page therefore also carries each mail's text as every earlier extraction stored it
(`earlier_texts` in `sync_imap.py` and `sync_graph.py`), and the stored row is compared with
the text of its own version. An IMAP sent page carries the same, for the rows of an earlier
UIDVALIDITY ([below](#loaded-mail-the-provider-no-longer-has)). This holds with and without
a Message-ID. These cases are not recognized and can get a second row, because nothing
proves the mail is the same:

- The earlier extraction kept no text. Version 0 stored nothing for an IMAP mail without a
  text part.
- The stored text comes from an extraction the code can no longer reproduce. A change of
  `BODY_VERSION` has to keep the replaced extraction in `earlier_texts`.
- The loaded copy and the row that later joins it in the archive were stored by different
  extractions. Both texts are stored then, and loaded mail is not re-read.
- The stored row has no proof that its text is whole (`body_complete` is false). That is
  every row stored before the column existed, which includes every row of extraction
  version 0; a row whose text sync cut at `MAIL_SYNC_MAX_BODY_CHARS` (200,000 characters by
  default), at whatever limit applied then; and a row whose text is older than its version
  says, because a re-read found its mail gone (`set_body` without a text). A refresh by the
  live poll and a re-read that stores a text store the proof for it too, so an indexed inbox
  mail gains it with the next change of `BODY_VERSION`. An archive row without a provider ID
  is never re-read and never gains it.
- The scan cut the copy's text, or the text an earlier extraction would have stored for it.
  A cut earlier text is not carried at all (`earlier_texts`).
- The parser removed a character from the text to store it (`sync_types.storable`): U+0000
  or half a surrogate pair, which no text value takes. Without it the text can equal the
  whole text of another mail, so neither the stored row of such a mail nor the copy the
  scan reads of it carries the proof. A live refresh and a re-read decide it anew for the
  text they store.
- IMAP decoding lost something (`sync_imap._part_text`). The app decodes an IMAP mail
  itself, and the email package replaces every byte a part's charset cannot decode by
  U+FFFD, so two mails with different bytes read the same afterwards. A mail carries the
  proof only when every body part also decodes with errors refused and
  passes the exact transfer encoding and charset checks (`_exact_text`). These reject
  malformed quoted-printable soft breaks and encodings such as uuencode that can silently
  drop content. A part in an unknown charset is decoded as a guess, and a part that cannot
  be read at all is missing from the text. Both leave the proof off.
  The text an earlier extraction would have stored is not carried for such a mail either
  (`earlier_texts`). A text that holds U+FFFD because the sender wrote that character keeps
  the proof.
- The mail has a structure that is not known to keep everything
  ([below](#structures-known-to-keep-everything)): an invitation with its calendar part, a
  mail with an attached mail or a signature, a mail whose MIME structure has a defect, a
  meeting request in Graph.

Such a mail gets a second archive row, the loaded copy stays beside the row that joins it in
the archive, and after a new UIDVALIDITY the row of the old generation stays beside the new
one. A text of exactly the limit's length is whole and is compared. Only the IMAP and Graph
parsers set the proof (`parse_rfc822`, `parse_message`), for every folder including the
inbox; Gmail and connector rows are never compared and stay without it. The proof says that
this app's sync lost nothing of the text: the mail has a structure known to keep everything,
and the sync did not cut the text, removed no character from it and replaced no byte while
decoding it. Whether a provider returns a shortened body of its own, or one in which it
replaced what it could not decode, is not checked: Graph decodes the mail itself and returns
text. The proof covers the stored body. Subject, sender address and Message-ID are
compared as `storable` left them, the first two cleaned and capped, the last as it came or
as none. HTML comparison includes markup and link targets even when plain text takes precedence
for search. Whitespace-only, oversized, partially decoded and otherwise unproven HTML leaves
both rows in the index.

#### Structures known to keep everything

The proof is an allowlist. A text counts as whole only for the structures listed here;
every other one leaves `body_complete` off and the earlier text out (`earlier_texts`),
whether or not a loss is known for it. A new kind of mail is therefore never compared until
it is added here.

IMAP (`sync_imap._lossless`), all of these:

- The mail is a single `text/plain` or `text/html` part, or `multipart/*` containers
  whose leaves are body parts of those types or attachments. A text leaf filed as an attachment
  needs an explicit `attachment` disposition. A file name suffices for other leaf types.
  A mail without a `Content-Type` is `text/plain`.
- HTML comparison requires one HTML part stored whole, plus at most one plain part kept
  exactly in the searchable text. Joining HTML parts would lose their boundaries. Trimming
  whitespace from a plain alternative leaves identical mails without a match too.
- The parser reports no defect for any part. The email package reads past a structure it
  cannot follow and reports a defect for the part it belongs to: a multipart without its
  opening boundary, without a boundary parameter or without its closing boundary, a part
  whose headers do not end in an empty line. A multipart without its opening boundary has
  no parts at all, so nothing of its body reaches the text. The defect is the container's,
  and no text part carries it, so every part is asked. A defect the package reports for the
  wording of one header field is not counted: common harmless forms have one, an encoded
  file name inside quotes for example. What such a header changes shows in the other rules:
  the type of the part, the boundary, the charset.
- Every body part decodes without loss (`_part_text`, above), including for `earlier_texts`.

That leaves the proof off for a part of any other type that is no attachment: the
`text/calendar` part of an invitation, alone or beside a text part, another `text/*` type,
an image without a file name, a signature (`multipart/signed`), a delivery report. Two
invitations that differ only in their calendar part read the same. It also leaves it off
for an attached mail (`message/rfc822`, also in a `multipart/digest` and also when it is
marked as an attachment), because the extraction reads the text parts of that mail and
leaves its headers out, for a container that is itself marked as an attachment, and for a
type the parser cannot read as plain text. The text before the first and
after the last boundary of a multipart is no part of the mail (RFC 2046 has a reader ignore
it) and is not looked at.

Graph (`sync_graph._lossless`): the answer is an ordinary message, so it names no type or
`#microsoft.graph.message`, and its body has content of the kind `text` or `html`. A
meeting request, response or cancellation (`eventMessage` and its kinds) keeps its time and
place in fields of its own and not in the body, so two invitations that differ only there
read the same; it carries no proof, and neither does a type or a body kind this code does
not know. That Graph marks such a message with its type in a listing is taken from the
Graph documentation and not checked live. Which parts of a mail Graph puts into the body is
not visible in its answer.

The comparison never redirects a stored reference or authorizes actions on the new provider
ID. It only lets the row remember where the scan saw its copy: the row's `provider_uid`
becomes `archive:` plus the copy's provider ID (`SEEN_IN_ARCHIVE`). No provider accepts that
as an ID. A row that remembers a copy stands for that copy alone, so a second identical copy
in the archive gets its own row. A row never takes a copy as its own mail without
remembering it, because only the remembered ID lets the check below notice that the copy
is gone:

- An IMAP row in `IMAP_RETIRED` holds an old inbox UID and remembers the copy as soon as
  the scan meets it. No action reaches that folder.
- An IMAP row that an archive action without COPYUID left in the `ARCHIVE` folder holds
  the old inbox UID too and remembers the copy the same way. It stays in that folder, and
  actions find its mail by Message-ID as before (`action_backends._message_uid`), never by
  the remembered UID. An older row in that folder with the marker of an observed inbox
  removal (`inbox:` or `retired:`), which no action could locate, moves to `IMAP_RETIRED`
  when it remembers the copy.
- A Graph archive row holds either the old inbox ID, from the live poll, or an ID that
  works, from an owner action. Before a page is stored, the worker asks Graph for the IDs
  of the stored rows a copy of that page may belong to (`backfill._dead_archive_uids`,
  one `$select=id` read each, and none for a page without such a row). A row whose ID
  Graph no longer has in the archive lost its mail to a new ID and remembers the copy. A
  row whose ID still names a mail there is that mail: it keeps its ID, and the identical
  copy under another ID gets its own row. `actions._unaddressable` refuses every provider
  action on a Graph row that remembers a copy.

A mail that is still in the inbox or in another folder does not hold back its archive copy:
the scan stores the copy beside it, so the copy is found also after the other row is deleted.
When the live poll later turns that other row into the archive row (the mail left the inbox),
`absorb_loaded_copies` removes the loaded copy in the same commit. The row that stays keeps
its ID, filing, labels and summary, and remembers the copy's provider ID as above (IMAP and
Graph). When the scan meets the copy only after the other row moved, that row remembers it
at that moment, as the list above says.

### Loaded mail the provider no longer has

Rows the scan loaded carry the mail's own ID in the archive, sent or named folder, so the provider
can say whether that mail is still there. The same holds for an archive row that remembers
the copy the scan saw ([above](#one-archive-row-per-mail)): it is checked under the copy's
ID, whether the live poll or the scan first stored that row. Once every 24 hours
(`CHECK_INTERVAL`) the worker goes through these rows of an account in
batches, one batch per turn like a page, and removes the rows whose mail the provider
proves gone. The removal check reads IDs, flags or labels. A mail without
an answer keeps its row, also when the question fails for that one mail or its thread:
Gmail or Graph refuses it, the Studio connector refuses the thread or lists the mail
without an ID that can be used
([A mail that cannot be read](#a-mail-that-cannot-be-read)). The batch still counts as
checked, so the check moves on and is not held at that mail. A failure that concerns the
whole account fails the batch, which is retried like a page. A
row removed this way loses its filing, labels and summary, also when the mail only moved
back to the inbox, where the live poll then indexes it as a new row.

Named folders also include rows from owner moves, which carry the destination ID. A key
missing from discovery gets a check even before the daily pass. Graph checks each message
in the exact folder. An IMAP rename changes the wire name, so the new key starts a fresh
scan. Only a strict LIST including INBOX can establish that the old name is gone. A refused
SELECT or a mailbox still listed as non-selectable leaves the rows in place. A Graph rename
that keeps the folder ID needs only the new display path from the live folder list.
When the inbox poll and history see a move to a named folder in either order, a matching
inbox disappearance in the archive view becomes a read-only reference. This uses the same
whole-mail comparison as archive copies. A Graph ID already in the archive view must also
be confirmed gone there. The named row keeps its own ID for provider actions.

- IMAP reads the flags of one UID range, up to 2,000 rows per batch. A UID missing from the
  answer is expunged. A mail that only carries `\Deleted` still exists and keeps its row.
  Only presence counts, so the flags themselves are not read: an item that names its UID
  stands for a mail that exists, also when the server left its FLAGS out. An item that
  names no UID cannot be placed, and a UID missing from the answer may be the mail it
  stands for. Such an answer proves no mail gone: every row of the batch stays, a log line
  counts those items, the batch is stored as checked, and the next check asks again
  (`sync_imap._gone`). A server may send such an item unasked when another client changes a
  flag meanwhile, so on a busy mailbox a batch can pass without a result. A range read the
  server refuses fails the batch.
  After a new UIDVALIDITY of the archive or sent mailbox the scan lists that mailbox again.
  A row it loaded in the old generation is removed in the commit that stores the same mail
  under the new one (`insert_history`, decided by `_same_mail` as
  [above](#one-archive-row-per-mail)), so one row per mail remains. Until then the row
  stays, and it stays for good when the scan does not meet its mail again: the listing has
  a lower date bound, and a mail that is older than the current span by then is not listed.
  Such a row keeps the indexed mail readable and searchable. Its UID names no mail any
  more, so the check proves nothing for it, also when the mail was deleted since, and a
  provider action on it or a read of its original or attachments fails
  (`action_backends._message_uid`). A mail the scan meets again but that
  nothing proves to be the mail of the old row keeps both rows, for example one without
  Message-ID and date, or one whose stored text is not proven whole (`body_complete`). A
  replaced row loses filing, labels and summary.
  An archive row from an owner action keeps its ID, filing and summary as a row without
  provider ID, and the copy the scan meets is recognized as that mail. A row that remembers
  a copy of the old generation forgets it and remembers the copy the scan meets next; one
  in the `ARCHIVE` folder stays there (`UNBOUND_IN_ARCHIVE`).
- Gmail checks 50 messages per batch using minimal label reads. A 404 removes the row.
  An imported spam or trash row also leaves that view when Gmail confirms another folder.
  The live poll can move an existing delivery into either restricted view or back to the inbox.
- Microsoft Graph asks for each ID in its folder (`$select=id`), 50 per batch. Only `404`
  removes the row. A mail that moved back in under a new ID is loaded again by the next
  sweep.
- The Studio Gmail connector reads each thread without content (`get_thread`, `MINIMAL`), 20
  rows per batch. A missing thread removes its rows, and so does a `TRASH` or `SPAM` label
  on a listed message. A message missing from the members of a thread that still exists
  keeps its row: the answer may be a partial member list, and nothing in it says that it is
  complete. A thread whose read fails for a reason of its own only leaves itself out: the
  connector refuses it with a client error (`400` for an ID it rejects, for example), or
  answers with something that is no member list of that thread (another thread, no
  members). Nothing is known about its mails, which keep their rows, the threads after it
  still count, and the batch is stored as checked. The same holds for a member without an
  ID that can be used (none, an empty one, one that is no text, or an entry that is no
  object): it names no mail, the row it may stand for has no answer and stays, and the
  other members of that thread still count
  ([A mail that cannot be read](#a-mail-that-cannot-be-read)). Known limit: a permanently
  deleted message of a thread that still exists stays in the index. The connector has no
  read of a single message (its read tools are `search_threads`, `get_thread`,
  `list_labels` and `list_drafts`), so nothing short of reading the whole thread again
  could show it, and that answer could be partial too.

An archive row that neither was loaded nor remembers a copy is never checked: its old inbox
ID proves nothing about the archive. That is a row whose mail the scan has not met in the
archive: the mail was deleted, lies in another folder or outside the span, or is one of the
[unrecognized cases](#one-archive-row-per-mail).

### A mail that cannot be read

One mail or one thread never costs the import its page, its sweep or its check. Everything a
history step does for one item runs inside `sync_types.one_mail`: the request for it, the
handling of its IDs, its parsing. An item is one mail, one thread of the Studio connector
with all its mails, or one entry of an answer that lists several. An item that fails there
for a reason of its own is left out, and the step goes on with the next one. On a page or a
sweep it is not loaded, the rest is stored and the listing continues. In a check nothing is
known about it, its rows stay, and the batch is stored as checked. After the commit of a page
a log line per item gives a reason code, the class of the error and for HTTP the status, and
nothing of the mail (`HistoryPage.skipped`); a check logs its items itself, by the same codes
or, for IMAP, by their number.

Only a failure that concerns the whole account fails the step, which is retried as described
under [Leases and failures](#leases-and-failures), because the next item would fail the same
way. One function decides that for every provider and every step,
`sync_types.concerns_account`, and no provider keeps a list of its own:

- HTTP (Gmail, Graph, Studio connector): `401`, `403`, `408`, `429` and every status outside
  `4xx`. Any other `4xx` in answer to the request for one mail or thread is that item's.
- A request without an answer: a timeout, a lost connection and any other transport failure.
- IMAP: a lost connection, a command the server rejects as such (`BAD`), and a `NO` that
  carries a response code (`[UNAVAILABLE]`, `[SERVERBUG]`, ...) or the wording of a limit. A
  plain `NO` to the FETCH of one mail is that mail's only when the server still returns the
  flags of the same mail; the import asks for them before it leaves the mail out
  (`sync_imap._history_mail`). A server that refuses those too fails the page.
- Studio connector: the pause after a rate limit (`connector_throttle.RateLimited`), and an
  answer that is no JSON. The connector words a missing permission as text with HTTP `200`
  ([studio-probes.md](studio-probes.md)), and nothing in such a text tells that from a
  failure of the one thread.

Everything else is the item's own, including another client error, a malformed JSON response
to a Gmail or Graph message read, and an ID or content the code cannot handle. A malformed
listing response still fails the step because the import has no usable page or continuation.

What that covers per provider:

- Graph: a mail of a page or a sweep that cannot be parsed, for example for the ID of an
  attachment; a mail a sweep asks for that Graph refuses to read, such as an ID of the right
  form that names no mail (`400`); and each question about a stored mail (`gone_from`), for a
  page and for the check.
- Gmail: a listed entry without an ID or with one no query can bind, a mail Gmail refuses to
  return, a mail with an HTML part Gmail refuses to return, a mail that cannot be parsed, and
  each question of the check.
- IMAP: a non-numeric token in a history SEARCH reply, a mail whose FETCH is answered with
  a plain `NO` or without its UID or INTERNALDATE, and a mail that cannot be parsed. The
  check skips an item of the flags answer that names no UID (`sync_imap._gone`).
- Studio Gmail connector: a thread the connector refuses (`400`, for example) or answers
  with something that is no member list of that thread, on a page and in the check; a member
  of a thread answer without an ID or one that cannot be parsed, on a page; and in the check
  a member without an ID that can be used (`sync_connector._member_id`).

A left-out mail is not loaded. A Graph sweep asks for it again every 24 hours. Gmail, IMAP
and the connector do not list its place again in a later round; only a changed span starts a
new scan. In a check, a mail without an answer keeps its row, and the next check asks again.

A loaded mail's text has to be there when its page is stored. Gmail returns a large HTML part by
reference, and the import fetches it with a
request of its own (`sync_gmail._hydrate_html_parts`). Every failure of that request is
raised there, and so is an answer that holds no content, and the same rule decides. A failure
of the account fails the page, which is read again like any failed page; nothing of it is
stored. Any other one (a `400` or `404` for that part, an answer without the content) is the
mail's own: the mail is left out and reported, and the page goes on. A history page therefore
skips a Gmail mail when fetching one of its parts fails.

The regular check of loaded mail gives older own-OAuth Gmail imports one more chance to recover
their bodies (#878). It considers only stored, backfilled rows in sent, archive, imported spam or
imported trash with empty text and pending, missing HTML. Positive folder confirmation is required.
A full response has to match the provider ID, folder and any stored thread ID and Message-ID before
the worker fetches referenced parts. Each settled reread takes effect under the history lease and
account and row identity guards. A success stores text and HTML together. An individual refusal
marks the HTML unavailable and logs the reason code, so later checks spend no more body reads on
that row. An account-wide failure leaves the affected row pending and defers the check with the
normal history backoff. Recovery uses the existing history schedule and batch size.

Known limits:

- A provider that answers a problem of the whole account with a plain client error for each
  mail (`400` for every read, or a plain `NO` for every FETCH of a text while the flags are
  still returned) makes the import leave those mails out. So does a Studio connector that
  answers one with JSON of another shape for each thread. Only the log shows it.
- An IMAP server that reports one unreadable mail with a response code, as some do with
  `[SERVERBUG]`, still holds that listing at the mail: nothing tells it from a server
  error. The step backs off and the account status shows it.
- A thread the Studio connector answers with text that is no JSON still fails the page or
  the check, also when the text speaks of that thread alone. A failed listing of a page
  fails the page as before: no thread is known yet.
- A Gmail mail left out for its HTML part follows the same listing rules as every left-out mail.
- The live poll and the reread of stored bodies are not part of this rule.

### Leases and failures

The worker leases a page for three minutes in `mail_sync_state.backfill_after`. It holds no
database locks during provider reads. The lease and live sync generation must still match
when the page and `backfill_cursor` commit together. A failed page keeps its continuation
behind the other folders. Any error other than an expired continuation
pauses the account's scan for five minutes, or longer when Retry-After says so. The failed
step itself, one folder's page or one folder's check, waits five minutes after its first
failure and twice as long after each further failure in a row, up to six hours. The other
folders keep loading meanwhile, and a new round starts on time: the failing listing keeps
its own window and position, and a provider that lists by date then lists from the end of
that window, so nothing between the two rounds is skipped. After three failures in a row
the checkpoint holds an error code, `unreachable` or `provider_error` and never
`auth_expired`. `state.account_status` shows it as the account's error while the account's
own fetch works and the import is switched on; the first success of that step clears it.

An expired continuation restarts just that folder's listing in its window and does not pause
the account's scan. The restart waits like a failed step: five minutes after the first
expiry of a listing and twice as long after each further one, up to six hours, and from the
third expiry on the account status shows `provider_error`. The pages the restarted listing
reads again do not clear that count, since it would otherwise expire and start over without
end. Only the end of the listing clears the count and the error.
The account stays signed in and its inbox keeps syncing. A quota refusal
never expires a sign-in. On timeout the IMAP thread stops after the outstanding command.
Only the independent history worker marks rows as backfilled. Its imports receive no rule job,
notification marker or automatic insight job.
`mail_message.backfilled` also excludes them from later automatic insight batches.
An explicit summary request still works.

## Notifications

`api.notifications.notify(kind, params, target, dedupe_key)` is the one function every producer
calls. It stores one `notification` row per `dedupe_key` (`INSERT … ON CONFLICT DO NOTHING` on the
unique key), accepts only an in-app `target` path, never raises, and on any failure logs the cause
class alone and answers `False`, so a producer's job or request never fails because of it. A key is
never changed or released. Stored parameters hold IDs and counts, not mail text;
`/api/v1/notifications` renders the current subject (an account's name) from live data and answers
`null` once it is gone.

The routine lane stores one entry per settled run (`routine_run_done`, `routine_run_failed`); its
subject is the routine's name ([routines.md](routines.md#the-lane)). It does not call `notify`: a
run must never be settled without its entry, so the lane builds the entry with
`api.notifications.entry` (the same target check, raising on an invalid entry) and
`routine_run.finish` and `routine_run.fail_stale` store it in the transaction that settles the run
(`notification.create_in_session`).

The first producer reports an account whose sign-in expired. One idempotent function owns it,
`api/mail/expiry.py` `reconcile`: it reads the accounts whose sign-in expired in their current
episode and stores the notification each one is missing. The worker runs it every minute for every
account, also for one that expired long ago, so an expiry that no sync reported (a connector mail
action that lost the mailbox proof) and a notification whose write failed are stored by a later run.
A sync calls it once at its end only to be early. Nothing that records `auth_expired` calls a
notification function, and no call site is needed for correctness.

Two methods of the `MailSyncState` model are the only places that decide. `record_error` stores how
a poll or a mail action failed (`fail_poll`, `chat_settings.invalidate_connector`); with
`auth_expired` it also sets `sign_in_expired`, the marker of the episode. `start_sign_in_episode`
advances `auth_epoch` and clears the marker. A sync records `auth_expired` for a rejected IMAP
login, a missing credential, a lost connector mailbox proof, HTTP 401, HTTP 403 that is no quota
refusal, and a revoked OAuth grant, which the token endpoint answers with HTTP 400 `invalid_grant`
(`drafts.authentication_failed`).

The marker stays set whatever a later poll stores: claiming a poll empties `last_error`, and a
timeout turns it into `unreachable`, but the account has not recovered and `reconcile` still
covers it. The migration that added the marker set it on every row that was `auth_expired` then.
A stored `auth_expired` without the marker counts too (the sample data).

The dedupe key is `account_auth_expired:<account>:<auth_epoch>`. `mail_sync_state.auth_epoch` is
the number of the account's sign-in episode. `start_sign_in_episode` runs only in the commit that
proves the sign-in works again:

- a successful sync, in the transaction that publishes its page (`sync_account`);
- a new sign-in of the owner, in the transaction that stores its credential
  (`mail_credential.store_sign_in`: IMAP connect and both OAuth callbacks);
- registering a Studio connector again (`mail_sync_state.renew_sign_in`), when two reads succeed.
  The registration reads the mailbox's own sent mail through the connector's default credential and
  so names the account. Then `connector_mailbox.sync_sign_in_works` reads that mailbox's sent mail
  on the credential the account's sync uses: the one pinned in its verified cursor, or else the
  default one a sync would pin. A sync pinned to an expired credential keeps failing whatever the
  default credential can read, so without the second read the episode stays open. A registration
  that could not read the mailbox falls back to the placeholder address, proves no sign-in and
  changes nothing. Under the row lock, `renew_sign_in` rechecks the sync state that proof was
  based on and leaves the episode open when it changed meanwhile, so a newer expiry recorded in
  between is not ended before `reconcile` reports it.

The last two (`mail_sync_state.end_sign_in_episode`) also clear a stored `auth_expired`, which
described the replaced sign-in, and fence a poll still running on it like a folder change, so its
late error is not recorded.

An error never advances the episode. Every `auth_expired` of one episode therefore has the same key
and one notification, whatever a later poll stores in between. A token refresh
(`mail_credential.store_credential`) is no new sign-in.

The routes are browser-only: the list is in `BROWSER_ONLY_GET_OPERATIONS`, marking read is in
`MUTATING_OPERATIONS`, and `/api/mcp` serves only its four mail tools. One response carries a page
and the unread count from one database snapshot (`notification.listing`, `REPEATABLE READ`). The web
app uses one query for the badge and the list: it asks for the newest entries, with a larger `limit`
instead of a cursor when the owner wants older ones, polls every minute in every state and never
retries in between. No page size caps that `limit`, so every entry stays reachable from the list.

A read or dismissed entry is listed for `notification.RETENTION` (30 days); unread entries stay.
After that the list no longer returns it, and the worker's hourly cleanup (`notifications.cleanup`)
removes its row, unless the row carries the key of an account's current episode
(`expiry.held_keys`): that row is the only record that the ongoing expiry was reported, so it stays,
hidden, until a recovery or the account's removal ends the episode.

### Important mail and due tasks

Two more producers (`api/notifications/triggers.py`) report what the app already stores. Each kind
is off until the owner turns it on under „Einstellungen → Benachrichtigungen“
(`/api/v1/notifications/settings`, browser-only; `notification_settings_get` is in
`BROWSER_ONLY_GET_OPERATIONS`, `notification_settings_update` in `MUTATING_OPERATIONS`). Turning a
kind on stores that moment in `notification_settings`; with the kind off nothing is stored, sent or
marked. Neither producer calls a model.

- **Important mail** works on new deliveries only, never on a scan of the account.
  - *Marking.* The sync that indexes a mail marks it as a candidate in the same transaction
    (`mail_message.mark_important_candidates` sets `important_candidate_at` and gives every mail
    of that sync run the same `important_batch`). The insight job is stored in that transaction
    too. These columns are the only record of what is still to report: no job payload carries
    message IDs, so a lost or failed job loses nothing. Only a row that sync
    inserted can be one (`upsert_message(created=...)`), and never mail of an IMAP mailbox that was
    reset. A mail is marked only while the kind is on, when it arrived unread and verified
    (`unverified_connector` is false), and when the provider delivered it at or after both the
    moment the kind was turned on and the moment the account was added. The delivery time
    separates old mail from new mail, not the kind of sync: a first import and an initial history
    page mark what arrived since the account was added and nothing older (the mail rules still
    skip those pages). The delivery time is the provider's own: IMAP `INTERNALDATE`
    (`sync_imap._internal_date`), Gmail `internalDate`, Graph `receivedDateTime`, the connector's
    date. The sender's `Date` header never decides, so a late delivery is reported and old or
    future-dated mail is not. Mail without a delivery time is never marked.
  - *Returned mail is no delivery.* Mail that comes back from the archive or the trash keeps its
    old delivery time. Where the provider keeps the message's ID (Gmail, a Studio connector, a
    return the app itself made), the stored row moves back and is refreshed, not inserted, so it
    is not marked. Where the provider renumbers on a move (IMAP, Graph), the sync inserts a new
    row; the row the mail left behind carries the same Message-ID, and a mail whose Message-ID the
    account already holds in a row from before that sync is not marked. A mail that was reported
    once (`important_notified_at`) is never marked again.
  - *Deciding.* `notify_important_mail` runs at the end of every insight job for its account, also
    when the model is paused. `mail_message.settle_important_candidates` gives each candidate one
    verdict: reported when it is still unread INBOX mail outside every app folder (what the entry's
    target lists) and important as the Important filter defines it (`mail_message._important`:
    flagged by the provider, or a stored `mail_insight` with a deadline or a reply request);
    dropped when it was read, moved or filed, was delivered before the kind was turned on again or
    before the account was created, or has an insight that does not make it important; waiting
    while it has no insight. Never reported: mail of a seed account or of an inactive account.
  - *One entry per sync run.* A batch is reported once none of its candidates waits. Its important
    mails are then one `important_mail` entry `{account_id, count}` (key
    `important_mail:<account>:<hash of the reported message IDs>`, with its push job). Two syncs
    that one insight job summarizes stay two entries, and a sync larger than one insight batch
    stays one. Until then the important mails of an open batch keep their marker and are judged
    again by the step that finishes it, so mail read meanwhile is not counted.
  - *Bounded wait.* The first step that finds a candidate without an insight stores that moment
    (`important_waiting_since`). After `triggers.INSIGHT_PATIENCE` (one hour) from then the mail
    is ruled out for good, so mail no model run can summarize never holds its batch back for
    longer. With `MAIL_INSIGHT_BATCH_LIMIT=0` nothing waits past the next step.
  - *Summaries for candidates.* `mail_message.unread_without_insight` reads a candidate whatever
    its date says and before other mail: the marker holds the delivery time, while `internal_date`
    is the sender's `Date` header for IMAP and may be far older than `MAIL_INSIGHT_DAYS` or
    missing. While candidates wait, the insight job does not finish: it defers itself by
    `INSIGHT_FOLLOW_UP` after a run that stored summaries and by `INSIGHT_RETRY` (five minutes)
    after a run in which the model summarized none, without spending an attempt. A passing model
    failure is therefore retried until the patience ends.
  - *One transaction.* The step empties the markers of what it reported or dropped, sets
    `important_notified_at` on the reported mail and stores the entries in one transaction, under
    row locks and a shared lock on the switch. A failure leaves every candidate as it was, so a
    retry reports each mail exactly once, and mail marked unread again is never looked at twice.
    With the kind off the step changes nothing.
  - *Retries.* The step raises when it failed; the insight job then fails with
    `notification_failed` and is tried again. The worker also runs
    `triggers.reconcile_important_mail` every minute: while the kind is on, it decides the
    candidates of every account that has no open `insights:<account>` job (`mail_job.has_open`)
    and queues that job again where candidates still wait for their summary. That covers a job
    that failed for good or never ran.
- **Due tasks** (`notify_due_tasks`) is an idempotent check in the worker loop, every minute. From
  `SUMMARY_HOUR` (8:00) on the owner's local wall clock (`notification_settings.timezone`, sent with
  the switch) it stores `due_tasks` `{count, date}`, target `/tasks`, key `due_tasks:<local date>`.
  The local date is the only thing that counts, so a daylight saving change neither skips nor repeats
  a day. The count (`api/tasks/due.py`) is every open task of a live series due before the end of
  that local day: a timed task by its instant (`task_occurrence.due_at`), whatever zone the task
  itself is in, a date-only task by its date. It also counts what nobody materialized yet: for each
  current open-ended schedule (`task_schedule_revision.open_ended`) whose stored progress does not
  cover the day, it expands the schedule up to that day and counts the keys without a row
  (`task_occurrence.existing_keys`). A schedule is expanded by wall time, which runs backwards
  where its zone repeats an hour, so the expansion reaches a day past the wall time of the cut-off
  and only the instant decides what is due. All reads of one count share one `REPEATABLE READ`
  snapshot: an occurrence a reconcile stores in between is seen by all of them or by none, never
  left out as "stored meanwhile". It writes no occurrence; materializing stays with the Tasks
  page. A day without due tasks stores nothing. The first summary is the one of the local day after
  the kind was turned on, also when it was turned on before 8:00, as the switch says. Without a
  stored zone nothing is reported. The entry is stored only while the same activation is still on
  (`notification_settings.store_due_summary` rechecks the activation moment in the entry's
  transaction), and a failed write is made up by the next check.
- A push for a single entry also carries `items` (the entry's count), see Web Push below.

### Web Push

`notify` passes `push.job_kind()` to `notification.create`, which writes the new row and one
`mail_job` of kind `push` (`dedupe_key` `push:<notification id>`) in the same transaction
(`mail_job.queue_for_notification`). Either both exist afterwards or neither, so a failure or a
stop between the two can never leave an entry that is stored but not announced; do not queue the
job in a second step. A row that already existed stores no job. If the transaction fails, `notify`
reports `False` like any other failure to store, and the producer's next call with the same key
stores both. Without the VAPID settings (`PUSH_VAPID_PRIVATE_KEY`, `PUSH_VAPID_PUBLIC_KEY`,
`PUSH_VAPID_SUBJECT`) and `MAIL_TOKEN_ENCRYPTION_KEY`, `push.configuration()` is `None`: no job is
stored, the routes report the feature as unavailable and the list above works unchanged.

- **Payload.** The job reads the entry and the unread count of its kind in one snapshot
  (`notification.unread_of_kind`) and sends `{v, kind, count, target, tag}`: the target is the
  entry's own for a single entry and `/notifications` for several. An entry that was read or removed
  in the meantime sends nothing, and neither does an entry of a kind the owner turned off since
  (the switch behind the kind, `triggers.SWITCHES`, is read in that snapshot at every run, so a
  queued job and a retry both stop). An entry belongs to the activation that stored it: once the
  kind was turned off and on again, an entry stored before that moment sends nothing and is not
  counted with the entries stored since. A producer never dates an entry before the moment its
  kind was turned on. A device with
  `push_subscription.details` also gets `subject`, the current name from `subjects_of`, for a
  single entry. No payload holds mail text. The service
  worker turns kind and count into the sentence (`apps/web/src/i18n/push.ts`).
- **Endpoint.** The browser supplies it, so it is untrusted. `check_endpoint` applies
  `netguard.require_public_https` before a subscription is stored, and every send goes through
  `netguard.safe_https_post_content`: `https` only, public addresses only, the connection pinned to
  the checked address, no redirect. Do not open a connection for push any other way, and do not use
  the HTTP clients of `pywebpush`; it only encrypts (RFC 8291) and `py_vapid` only signs (RFC 8292).
- **Deadline.** `send` gives one message `push._DEADLINE` seconds of wall-clock time, name lookup
  included. The HTTP client's timeout only bounds each single step and the lookup has none, and
  the job runs in the mail lane, so without the deadline one slow endpoint would hold up mail
  sync. A job sends to all its subscriptions at the same time, so that one deadline bounds the job.
- **Key.** A push service accepts a message only when it is signed with the key the browser
  subscribed with (RFC 8292). `push_subscribe` therefore names that key: `push.subscribe` answers
  409 `push_key_changed` when it is not the configured one and stores it inside the encrypted
  payload otherwise. After the key pair changes, `push.bound_to` is false for every earlier row,
  and for a row stored without a key: `push.enrolled` (the check, details and test routes) reports
  the device as not subscribed, and `send` posts nothing to it. The row stays until the device is
  turned on again or newer devices take its place.
- **Outcomes.** 404 or 410 removes the subscription after that one attempt. 429, 5xx, a
  connection failure and a passed deadline are tried again for that subscription alone: the
  handler raises `JobDeferred` with the remaining subscription IDs, `push.MAX_TRIES` times in all.
  A refused address and every other status end the attempt and keep the subscription. `send`
  turns every failure of the request into one of these outcomes and raises none: the pinned
  transport passes HTTP Core's errors on as they are, not as `httpx` errors
  (`push._TRANSPORT_ERRORS`), and an error that escaped would answer the test route with a 500 or
  fail the job, whose next run would message the devices it had already reached again. Removing
  a gone subscription is part of that: when the database refuses it, `send` logs
  `push=gone … kept`, still answers gone, and the row is removed the next time a message for it
  is answered with 404 or 410.
- **Logs** carry fixed codes, an HTTP status and an exception class: never an endpoint, a key, a
  name or a payload.
- **Routes.** `/api/v1/notifications/push` and its `subscribe`, `check`, `details`, `unsubscribe`
  and `test` are browser-only: `push_get` is in `BROWSER_ONLY_GET_OPERATIONS`, the others are in
  `MUTATING_OPERATIONS`. A device is named by its endpoint in the request body, never in a URL.
  `push_subscription.store` keeps the newest `push.MAX_SUBSCRIPTIONS` devices.

If Studio stops an inactive instance, the worker and thus polling also pause until a new request
restarts the instance. 31 minutes of idle time were measured **without** a stop; behavior for
longer periods has not been measured.
