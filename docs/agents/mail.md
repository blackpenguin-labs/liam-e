# Mail domain (`apps/api/src/api/mail/`)

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

- `agent.py` — streamed chat turn, tool loop and stored history.
- `agent_tools.py` — read-only agent tools and proposal creation. Task tools delegate to `api/tasks/chat.py`; typed task commands and their local execution live in `api/tasks/proposals.py`.
- `agent_prompt.py` — System instructions for the agent, including app-language defaults and explicit-request and original-mail exceptions.
- `chat_events.py` — typed streaming events; `chat_schemas.py` — chat output models.
- `actions.py` — index changes and one-time undo; `action_backends.py` — provider actions.
- `proposals.py` — store, confirm, cancel and execute proposals after confirmation; a confirmed skill card creates the drafted skill.
- `newsletters.py` — detect newsletters and execute supported unsubscribe methods. The route comes from the sender's newest inbox mail; only if that gives no usable one, from the newest older inbox mail that does (at most the 20 newest with a `List-Unsubscribe` header, whose message refs `NewsletterRow.older_mails` carries). A one-click route additionally requires the carrying mail's original — fetched read-only, complete and never reconstructed (`original.fetch_raw(..., exact=True)`) — to have a valid DKIM signature covering both `List-Unsubscribe` and `List-Unsubscribe-Post`, each present exactly once, from a domain whose organizational domain (Public Suffix List) equals the sender's (`dkimcheck.check_one_click`, RFC 8058); the route's URL is the signed one, and `sender_by_id` and the pre-POST check in `unsubscribe` both enforce it, so a card is never offered for a route confirmation refuses, and the POST goes only to the verified URL, with the signed directive, and without following redirects (`max_redirects=0`). The stored card keeps the id of the message that supplied the route (`ProposalItem.message_id`), and confirmation re-checks exactly that message — another mail carrying the same URL is a changed selection and is rejected before anything is sent. Without a passing check the route falls back to mailto or a manual link, otherwise none; if the check cannot run (original unavailable or not fetchable complete, verification error) the sender keeps its error state (`error_code`, route none) — no POST, no fallback send, nothing archived. Older mails keep one-click eligibility through their own verified original. The chat listing (`newsletter_report`, #570) orders senders (still sending first, unsubscribed last, then by size), lists at most 20 (`CHAT_LIST_LIMIT`), checking senders four at a time until the list is full, never more than 40 (`CHAT_CHECK_LIMIT`) and never fetching more than 60 originals (`CHAT_FETCH_LIMIT`, three per sender when several are listed), reports the unchecked newsletters as `more_senders` and senders only a check could classify as `unchecked_senders`; a certain newsletter whose check did not run is listed without a route (`unsubscribe_unverified`) and takes a `sender` filter. Listings, the follow-up chip check (`has_usable_route`, at most five senders) and the mail detail reuse completed display checks as described under [Newsletter unsubscribe attempts](#newsletter-unsubscribe-attempts).
- `dkimcheck.py` — RFC 8058 DKIM gate: signature validity (RSA and Ed25519), `h=` coverage of both unsubscribe headers, exactly one instance of each, and `d=` alignment with the sender's organizational domain per the Public Suffix List. Returns the signed URL and directive as the proof, `None` on a definitive negative, and raises `VerificationError` when the check itself cannot run — including a failing public-suffix lookup or signed-header parse, which are operational failures, not verdicts. Fails closed and never logs header values or addresses; `netguard` silences the httpx/httpcore loggers so no request URL is logged at any level.
- `insights.py` — generate and cache summaries and deadlines; without mail text there is no model call, but an empty summary. If the model API rejects the call with 401, 402 or 403, the on-demand route answers `503 insight_model_access` (reopening does not help until access is restored) instead of `503 insight_unavailable`, and insight jobs pause ([worker-and-sync.md](worker-and-sync.md)). Follow-ups are keys from `InsightFollowup` (`create_task`, `add_to_calendar`, `unsubscribe`, `sender_mails`), never free text: unknown or duplicate keys from the model are dropped without failing the summary, and every reader goes through `stored_followups`, so text stored before #341 is not returned. The web maps each key to an existing mail-view handler and shows a chip only where the chat turn it starts can act: the mail's account is in the chat grant, `add_to_calendar` needs an active writable default calendar, and `unsubscribe` needs `can_unsubscribe`, which is true only for inbox mail whose sender has a usable route (`newsletters.sender_has_usable_route`). While the mail's account is known to be outside the chat grant, the reader disables every chat-started action (draft, task, forward, unsubscribe) and shows the reason. Add a key only together with that handler.
- `original.py` — retrieve mail headers and source read-only from the provider; none is stored. For an IMAP inbox row the mailbox generation (UIDVALIDITY) is resolved first — from the row or the committed sync cursor — and an unknown or changed generation is rejected before anything is fetched, because a bare UID is a reusable message number.
- `jobs.py` — durable jobs and periodic sync scheduling.
- `backfill.py` — [historical mail](worker-and-sync.md#historical-mail) for older inbox mail, archive and sent mail.
- `sync.py` — apply incremental index changes and reread outdated body text; `sync_connector.py`, `sync_gmail.py`,
  `sync_graph.py`, `sync_imap.py` — fetching, parsing and rereading (`fetch_bodies`) per provider; `sync_types.py` — shared sync types and helpers,
  including `body_text`/`html_to_text` (one text version for all providers: `text/plain` first, unless it is only a short
  placeholder alongside longer HTML; otherwise HTML without styles, scripts, comments and invisible padding characters, with paragraphs and
  bullets), `BODY_VERSION` and `reread_http` (rereading via REST, evaluated per mail).
- `send.py` — sending via SMTP, Gmail, Graph or connector after confirmation.
- `replies.py` — owner-written replies from the reader. Only the browser gets the reply preview
  on `mail_message_get`. The click on Send calls `mail_message_reply` with its revision, mode,
  text, files and a fresh request ID. The server rebuilds the preview from the index and refuses
  changes before dispatch. The chat grant plays no part. The shared parser in `uploads.py` bounds
  both card and reply uploads. Files for a direct reply live only for that request.
  The request ID claims a closed `mail_action` before sending. A repeat with the same input reads
  the receipt, including an unconfirmed outcome if the first request is still running or was
  interrupted. A different input with that ID is refused. No reply has an undo action.
- `drafts.py` — storing a confirmed send card's draft in the provider's drafts folder; never sends ([Drafts at the provider](#drafts-at-the-provider)).
- `attachments.py` — send-card attachments: originals of a forwarded mail are fetched from the original's provider only at send time, browser uploads live in `mail_draft_attachment` until the card is confirmed or cancelled, and per-transport assembly (SMTP/Gmail MIME, Graph and connector payloads) plus the per-account availability check. Limits come from `MAIL_ATTACHMENT_MAX_BYTES`/`_COUNT`/`_TOTAL_BYTES`; file names and contents never reach the logs. The mail view reads a received attachment through the same `fetch_original`, by the browser-only route `mail_message_attachment_get` and only where `original.available` holds. It passes `download=True`, which also serves empty files and attached mails or calendar items; a send refuses those. An IMAP inbox row is read only under its known UIDVALIDITY. The response takes its content type from the leading bytes (`viewable_type`: PDF, PNG, JPEG, GIF, WebP, everything else opaque), never from the sender, and is served as a sandboxed `attachment`; do not add HTML or SVG to the viewable types, and do not serve it inline.
- `connectors.py` — access to Mistral Studio connectors and their tools.
- `providers.py` — provider registry, OAuth endpoints and IMAP/SMTP presets.
- `oauth_intents.py` — one-time own-OAuth sign-ins with PKCE `S256`, stored in `mail_oauth_intent`.
- `service.py` — account and credential management; `crypto.py` — Fernet encryption.
- `secrets.py` — resolve workspace secrets at runtime.
- `netguard.py` — secure outgoing HTTPS calls against private destinations and DNS rebinding.
- `transport.py` — mail host policy and TLS transports that connect only to checked addresses.
- `headers.py` — process address and unsubscribe headers.
- `state.py` — derive account status and colors from accounts, sync status and jobs.
- `models_catalog.py` — cache the workspace's chat/tool-capable models for ten minutes. Public
  uncached text input and output rates are dated snapshots from Mistral's price list or a linked
  model card. A moving alias needs a unique workspace binding to a priced ID. Missing catalogue
  data yields unknown availability. Updating prices requires checking the linked source and date.
- `dev_seed.py` — populate the local database with sample data from the design boards, including a pending skill-creator card bound to the current chat grant. The seed adds its chat-eligible accounts to that grant and keeps other grants; the unverified Studio connector sample stays ungranted, and the first conversation cites only granted mail. Seed accounts never reach a provider: sending and unsubscribing are rejected, actions only change the index, syncs are skipped, and summaries are never generated by a model (only seeded ones are retrievable; otherwise `503 insight_unavailable`).

Data flow: An account connects through a connector, OAuth2 redirect or IMAP app password.
OAuth credentials, the IMAP app password entered in the connect form, or an IMAP secret reference
(operators may still pass `password_secret` through the API) are stored **Fernet-encrypted** in
`mail_credential`; connector accounts need no credential entry there. A sync job fills
`mail_message`. `POST /api/v1/chat` or `/api/v1/chat/stream` lets the agent work on the index.
It creates proposals for changes and sending; `POST /api/v1/chat/proposals/{proposal_id}/confirm`
executes selected entries after confirmation, `.../cancel` discards them. The agent changes or
sends nothing without a confirmed card. Individual inbox actions initiated by the user instead
run directly through the mail action endpoints.

Account responses expose `action_capabilities` for individual actions, including `move` and
`label`. Chat lists those capabilities with `list_accounts` and reads user-created labels on
own-OAuth Gmail with `list_provider_labels`. Proposals bind live label names to IDs per account.
Confirmation checks the same names and IDs again. A move adds the target label and removes
`INBOX`; Undo reverses only the labels changed by the action. Unavailable accounts are named
on mixed cards and have no selectable items. App folders and labels use `propose_filing`.

A new folder or label at the provider itself is a separate confirmed action with its own
capability flag, `create_destination`, and its own card kind, `provider_destination`. The chat
tool `propose_provider_destination` offers it only where the flag is true: own-OAuth Gmail
creates a label (`users.labels.create`), Microsoft Graph a mail folder (`POST /me/mailFolders`)
and IMAP a mailbox (`CREATE`); the Studio Gmail connector has no such tool and never offers it.
The name is a single name (no hierarchy separator) of at most 120 characters; a name that exists
at the provider already is reported (`provider_destination_exists`, or `destination_exists` when
it appears between proposal and confirmation), never duplicated. Confirming creates exactly one
destination; a provider refusal settles the card as failed with `provider_failed` and changes
nothing locally, and the kind is never covered by a standing approval. There is deliberately no
REST route for it: creation happens only through the confirmed proposal card. After the card is
confirmed, a following `move` or `label` proposal can use the new name, because the live lists
see it. The duplicate check reads all live label names on Gmail, system labels (`INBOX`, ...)
included, while the move and label inventory keeps its user-only list; on Graph and IMAP the
check reads the complete live folder inventory, including folders whose key is above the
shared byte limit — the limit applies only to the choices offered for moving and viewing, not
to whether a name is taken — so such a name is still reported as taken, also when Graph
answers a refused create (400/409) for it; an IMAP name containing
the server's hierarchy delimiter from `LIST` is refused before `CREATE`, and a Graph name
conflict found after a refused create is matched case-insensitively.

Renaming and deleting a provider destination are the same kind of confirmed-only action:
`propose_provider_destination_rename` and `propose_provider_destination_delete` resolve a live
destination by name (exact, then case-insensitive) and need the capability flags
`rename_destination` / `delete_destination`, which the same accounts have as `create_destination`.
Proposal and confirmation both exclude system folders, even when the card allows deleting mail.
Graph resolves well-known folder IDs independently of display names. IMAP protects INBOX and
checks special-use attributes, including on the last `LIST` before the write. These lookups ask
for the roles explicitly (`LIST … RETURN (SPECIAL-USE)` or `XLIST`), because a plain `LIST` may
omit them. Only a listing with no special-use attributes falls back to common localized names
at the root or directly under a known namespace, using the delimiter from each mailbox's row.
An IMAP system folder or its ancestor is reported as `folder_protected`. A folder that contains a system
folder is excluded too, because renaming or deleting it also changes the folders below it. On
IMAP what lies above a system mailbox follows the hierarchy delimiter of that mailbox's own
`LIST` row (`NIL`, in any case, is a flat namespace without parents). When a server lists one
mailbox in several rows, a role on any of them makes it a system folder, and an ordinary one is
offered once. On Graph the walk for rename and delete asks for hidden folders as well
(`includeHiddenFolders=true`), because a well-known folder can be hidden. A hidden folder, and
any folder below one, only protects its ancestors and is never offered itself. Rename and
delete require a reliable hierarchy. An ambiguous IMAP `LIST` row, invalid Graph folder count,
incomplete Graph listing or disagreement between a Graph system folder's alias and its
location in the walk blocks the change. Graph defines `childFolderCount` as the immediate-child
count and documents `/me/mailFolders?includeHiddenFolders=true` as listing the root's children,
including hidden and search folders. The walk refuses fewer rows than the count and accepts
extra rows. Continuations must stay on the Graph origin and in the same folder collection.
For a child collection, slash-separated and parenthesized OData keys must match the same
case-sensitive parent ID. The continuation URL is sent as returned.
[Folder count](https://learn.microsoft.com/en-us/graph/api/resources/mailfolder?view=graph-rest-1.0)
[Root listing](https://learn.microsoft.com/en-us/graph/api/user-list-mailfolders?view=graph-rest-1.0)
[OData key syntax](https://learn.microsoft.com/en-us/odata/webapi-8/fundamentals/entity-routing)
[Graph pagination](https://learn.microsoft.com/en-us/graph/paging)

If a well-known folder is missing from the walk, its parent chain
must end outside the walked hierarchy and message root before any change can proceed.
These restrictions leave
reading, moving and duplicate checks unchanged. Their shared `LIST` reader (`imap_mailboxes`)
now reads `NIL` in any case and keeps parenthesized extension data out of a mailbox name, so
the checks before and after `RENAME` and `DELETE` read the same names. Permanent deletion and
empty trash keep their own reader (`imap_listing_entries`), which is unchanged.
Rename and delete carry their own card kinds, `provider_destination_rename` and
`provider_destination_delete`, so a client that only knows the create kind `provider_destination`
cannot render a destructive card as a creation; a rename carries the new name in `new_name` and
keeps the original name in `name`. An existing destination may be nested (`Projects/2026`): its
current name is matched as it is, while a new name (`name` on create, `new_name` on rename) stays
one level, without a hierarchy separator. At confirmation the card's original provider id and name
must both match the live folder; when the id is gone there is no fallback to another folder that
happens to carry the name. IMAP and Graph use `folder_protected` for a matched protected
folder. Renaming never touches the mail inside (Gmail `users.labels.patch`,
Graph `PATCH displayName`, IMAP `RENAME`); after an IMAP `RENAME` the indexed `PROVIDER:` folder
keys are rewritten to the new wire name. Rows under `ARCHIVE`, `TRASH`, `SENT` and `SPAM`
follow the rename whenever the ordinary IMAP LIST used for indexing resolves that key to the
same mailbox. When such rows collide on the indexed UID, extra copies remain available as
read-only references. Deleting a Gmail label removes
only the label and keeps the mail; deleting a Graph or IMAP folder is refused while it is
not empty (`folder_not_empty` at
proposal and again at confirmation) unless the card states `deletes_mail: true`, which makes the
card irreversible. Emptiness must be positively established: an incomplete Graph count answer or an
IMAP `OK [None]` (no EXISTS count) refuses the deletion as well. IMAP otherwise counts the messages
with a readonly `SELECT ... EXISTS`. A confirmed Graph deletion removes the folder tree, including
subfolders and their contents. An IMAP delete targets the selected mailbox and its contents.
The local cleanup retires the deleted folder keys and their indexed mail, insights, undo records,
filings and label assignments for that account. It checks Graph descendants by ID so a folder
moved out of the tree is kept. Confirmation queues the exact folder IDs and aliases before it
dispatches DELETE. A Graph 404 establishes absence for the exact ID. An IMAP NO without an explicit
access denial triggers a strict LIST to distinguish a vanished mailbox from a refusal. A lost reply
triggers a read-back, and the worker retries incomplete index cleanup after verifying absence.
An empty IMAP LIST or one without INBOX leaves absence unconfirmed and the index intact.
A definite refusal cancels the queued cleanup. Temporary lookup or database errors, a folder still
present and a successful IMAP LIST without INBOX get up to three attempts in all.
A permanent error or exhausted retries end recovery
with a recorded error code and a log without mail data. The worker
never issues another delete. If the provider confirmed the delete but index cleanup failed, the card
reports that the folder was deleted and the picker may still show it until cleanup finishes.
Recovery uses the recorded folder IDs and IMAP aliases. The pre-delete cutoff preserves alias
rows indexed after dispatch began. Local inbox disappearance markers stay in the archive view.
A missing entry in ordinary folder discovery alone does not establish a delete. Like creation,
rename and delete have deliberately no REST route
and are never covered by a standing approval.

`flag` and `unflag` set the provider's mark (Gmail `STARRED`, Graph `flag.flagStatus`, IMAP `\Flagged`) and `is_flagged`; their Undo reverses only that mark. The mark before the action is read from the provider (Gmail Studio takes it from the live labels while writing); if that read fails, nothing is changed. Graph has a third status, `complete`, which counts as not flagged; Undo writes back the exact previous status. If the connector refuses `STARRED` as an unsupported label, both actions stop being offered for that account until it is bound to another mailbox. IMAP reads the flags back, because `UID STORE` answers `OK` for a missing UID. An IMAP Inbox row without a known UIDVALIDITY is not flagged. A failed flag change rolls back only `is_flagged`, so a move that finished meanwhile stays. Flags also work in named provider folders.

For Outlook OAuth and IMAP, `list_provider_folders` reads selectable paths per granted account.
The browser reads the same live list per account through `mail_account_provider_folders_list`
(browser-only, named folders only) and filters the message list by the folder key
(`mail_messages_list` accepts `PROVIDER:` keys next to the built-in folders), so mail moved into
a named folder stays reachable without the chat. Browse mode omits the provider's sent and drafts
folders, identified by Graph well-known IDs or IMAP special-use roles. If IMAP rejects the role
lookup, browse mode tries a plain LIST. It uses known localized mailbox names for missing roles
and for stored IMAP keys absent from the live list. The rule editor requests `for_move=true`, which
keeps its existing destination list. An account without folder support answers
409 `provider_action_unsupported` and shows no folder list. Because folder keys are only unique
per account, a `PROVIDER:` filter needs exactly one `account_id` (none or several answer 422
`folder_account_required`), and the named-folder filter stays browser-only: agent callers of
`mail_messages_list` are refused for `PROVIDER:` keys and `SENT` with 403 `agent_operation_refused`.
The same refusal protects sent mail by ID, including original and insight reads. The owner's
chat can search sent mail explicitly within the chat grant. The browser lists the indexed sent,
archive and trash folders for all accounts or a selected account. Sent mail is read-only at the
provider and opening it leaves its read status alone. Folder keys share one byte limit
(`MAX_FOLDER_KEY_BYTES`, 2048, UTF-8 encoded): `mail_message.folder` is indexed and Postgres
refuses a B-tree index row above roughly 2704 bytes, so a key must stay safely below that, and
2048 is well above 1024 characters. The limit applies to new moves and to discovery, not to
reading: a move to a longer key is refused before anything happens at the provider (422
`folder_key_too_long`), and such a folder is not offered in discovery (a Graph folder with an
over-long key is hidden, but its child folders are still traversed and listed when their keys
fit); the list filter accepts every key however long — also above the limit — so mail already
indexed under a longer key stays reachable, and every key just below the limit stays
filterable, however long an IMAP wire name is. The browser-only folder endpoint merges the
live list with the stored keys that already hold indexed mail, so a folder whose key exceeds
the limit stays selectable in the web (new moves to it remain refused) while discovery keeps
not offering it. When live discovery fails for an account that supports folders (timeout or
provider error), the answer still lists ordinary folders that hold indexed mail, so that mail stays
reachable from the picker. An account without folder support keeps its 409. When Outlook's
live list has no name for an indexed key, the endpoint returns an empty name and the browser
gives it a numbered fallback. IMAP keys carry the mailbox name, which the app decodes for display.
Provider moves keep their original undo format. Undo still reads receipts with the old
`moved_to_name` field.
The message detail (`mail_message_get`) never returns a raw `PROVIDER:` key to any caller, agent
callers included: it reduces the folder to a category (`inbox`, `archive`, `sent`, `trash`, `spam`,
`named`), which is enough for the reader to hide the actions the backend refuses in a named
folder. The web compares account and folder key together for the folder menu's checked
state and the heading, which the desktop list's top bar and the phone header share (on
`mobile` the header shows the selected named folder, not „Posteingang“), offers no archive,
trash or spam for mail in a named folder
(the backend refuses them there), and reloads the folder list after a confirmed move and on
the inbox refresh. A completed provider folder creation, rename or deletion refreshes that
account's list as well. Read status, star and undo of the move stay available.
Use the exact path in `propose_action` as `destination`, or in `search_messages` as
`provider_folder` with that account. Search covers indexed mail only. A missing or ambiguous
path in the current turn's list stops the proposal before a provider request. Confirmation
rechecks the source folder and the destination path and ID. The index reserves `PROVIDER:`
for Graph folder IDs and IMAP mailbox names, keeping the existing keys for special folders.
Moves and Undo publish the new message ID under the same sync fence as trash. Undo leaves
read status alone. IMAP checks UIDVALIDITY and Message-ID, prefers UID MOVE, then UID COPY
with UID EXPUNGE. Without either extension, plain EXPUNGE requires an empty deleted set
before copying and only the selected UID flagged afterwards. Another client can still flag
mail between the last check and EXPUNGE.

Confirming a mail card or search reuses one signed-in IMAP session per account across its
messages and search batches. Each new session loads the current credentials and checks the
host. Each mail still checks its source and keeps its own result and undo ID where applicable.
If a connection drops during a read-only preflight, that mail gets one reconnect to repeat
the failed check. A second preflight drop fails the mail before any provider write.
If a connection drops during a write or its readback, the card records that mail as unconfirmed
and continues with the remaining mails. The next mail for that account opens a fresh session.
Permanent deletion uses its checked recovery below if a write may have run. Sessions close when
the run ends, including when a standing approval stops after the current mail.

A verified Gmail Studio binding can change read status and the star, archive, move to Trash and restore.
The first ordinary action confirms the provider change through a current point read; the stored
write evidence applies to that binding. Folder actions and their inverses check the live source
before dispatch. Restore uses that source and preserves the observed read flag. Folder Undo plans
from the saved destination and live labels, and finishes without a write when already there.
Read-status Undo compares the saved flag with the live labels. If the original action left the
flag unchanged, Undo only refreshes the local row. A mixed Undo checks each token separately. If all tokens are
unsupported, the group shows the unsupported hint. When an action only reconciles the local
folder, its response marks that result so the UI can explain it. A recognized permission denial
pauses mail actions immediately with `provider_permission_missing`. Without a receipt, the first
unchanged point readback returns `provider_failed`. The second consecutive unchanged result pauses
the binding and returns `provider_permission_missing` on that request. A positive receipt or an
observed change to a requested label resets the streak. Reauthentication in Studio and an explicit
retry from Accounts allow a new action attempt. Spam, moves to provider folders and provider
labels return `409 provider_action_unsupported` before dispatch. A bulk request with known
unavailable targets is declined before dispatch. If a denial is discovered during a bulk request,
successful actions on other accounts retain their individual results. Read tools and explicitly
confirmed sending retain their existing paths.

A trash action moves the selected provider message and stores its local folder and undo record
together after the provider confirms the move. Trash and undo invalidate older sync batches for
that account. A later listing that repeats a trashed message needs a current, message-specific
INBOX read before it can bring the message back. Gmail uses the message ID, Graph also tracks
the ID from before the move, and IMAP checks the source mailbox's UIDVALIDITY and UID.
Normal polls also check existing INBOX/TRASH duplicates with no new provider events. Label
providers compare the exact message ID, Graph uses the recorded pre-move ID, and IMAP checks
the current INBOX UID flags. An ambiguous Studio thread keeps its existing rows until the
provider supplies message-specific evidence.

Provider spam and externally trashed mail use distinct folder keys in the existing index,
`IMPORTED_SPAM` and `IMPORTED_TRASH`. Only the browser list and detail map them to Spam and
Trash. The reader shows plain text and offers no actions, chat, HTML, original or attachments.
A local spam action keeps its `SPAM` row for undo. Mail moved to `TRASH` in the app keeps its
existing chat, undo and deletion behavior. Both the chat trash search and the empty-trash
proposal select only these local trash rows.

Permanent deletion is a separate, irreversible step that only a confirmed proposal card may run —
there is deliberately no REST route for it, and it is never covered by a standing approval. The
chat tools `propose_action` with `kind=delete` (trash mail only) and `propose_empty_trash` (one
account's indexed trash) create cards of their own kinds, `delete` and `empty_trash`, which older
clients cannot confirm: the confirmation payload must additionally acknowledge the kind
(`acknowledge`), so the payload of an older client is refused with `422 acknowledge_required`.
The card marks the step as irreversible and offers no undo. Only mail
indexed in `TRASH` can be deleted — anything else is refused at proposal time and again at
confirmation (`item_gone` when the mail left the trash meanwhile) — and right before deleting,
the provider is asked again that the message is still in the trash (Gmail: the current `TRASH`
label, Graph: membership in Deleted Items); a local index that still says trash does not make a
message deletable. At confirmation
`actions.apply_delete` asks the provider (Gmail own-OAuth `DELETE users.messages/{id}`, Graph
`permanentDelete`, IMAP `\Deleted` plus `UID EXPUNGE`) and only after the provider confirms
does `mail_message.delete_message` remove the index row with its insight, undo, filing and label
rows under the same sync fence. The index removal matches both the trash folder and provider UID
under a row lock, so a concurrent restore that changed the indexed identity is preserved.
Deletion records no `MailAction`, so no undo toast can appear. An empty-trash card covers up to
10,000 indexed messages. It reports the confirmed count and may leave mail in the provider trash.
If the Graph deletion POST loses its response or returns a 5xx, the card reports the deletion as
unconfirmed and keeps the index row. Gmail reports the same outcome if the DELETE loses its
response, returns 408 or 5xx, or returns an acceptance without confirmation such as 202. A later
confirmed card first reads the live message. A Gmail 404 reports it as gone without sending DELETE.

Gmail OAuth requests the full mailbox scope (`https://mail.google.com/`). The `delete` capability
requires that exact scope in the encrypted OAuth grant. Existing accounts can grant it through
“Sign in again” on the account page. Without the scope, the account keeps its other capabilities,
the destructive tools offer no card for that account, and a pending card refuses the affected
items with `provider_action_unsupported`. If every selected deletion was refused for that reason,
the confirmation endpoint returns 409 and the result remains in chat history. Capability reads
cache the Gmail grant verdict for 30 seconds and discard it after a successful sign-in.
A database error on a cache miss hides only permanent deletion. The backend also checks the scope on
the token it will use, after any refresh. The Studio connector reports `delete` as unsupported.

IMAP refuses permanent deletion without UIDPLUS — a
mailbox-wide `EXPUNGE` could also remove another client's deletions — and also refuses a stored
identity without UIDVALIDITY, where a Message-ID alone is not enough to delete irreversibly.
Before any destructive command IMAP refreshes the capabilities explicitly with `CAPABILITY`
after the login (password and OAuth alike; older imaplib versions keep the pre-login set) and
refuses when that refresh fails or answers nothing. The capabilities the login response cached
in imaplib's `untagged_responses` are dropped first — `capability()` would otherwise pop that
stale entry and answer from it — so only the fresh answer counts: a refresh without UIDPLUS, or
with only a tagged OK and no untagged line, refuses. It then asks for the special-use roles
explicitly (`LIST ... RETURN (SPECIAL-USE)` with the SPECIAL-USE capability, `XLIST` on legacy
servers, sent as a raw command line because imaplib's command table omits `XLIST`; a rejected or
failed role discovery refuses) and resolves the trash mailbox as a positive rule: only the
mailbox the server marks `\Trash` is used — a `\Trash` entry that is not selectable, has a NIL
delimiter or cannot be parsed refuses, and any LIST line whose attribute list is malformed
refuses the whole listing (two flags merged into one atom, as in `\Trash\HasNoChildren`, would
otherwise hide the `\Trash` designation and send the deletion to another mailbox; the blank
trailers imaplib appends after a literal are not entries) — and when the server marks none, the
known trash name is used only on a plain LIST server and only if that mailbox carries nothing
but non-role attributes (`\HasChildren`, `\HasNoChildren`, `\Marked`, `\Unmarked`,
`\Noinferiors`, `\Subscribed`): when the server offers SPECIAL-USE or XLIST and marks no
`\Trash`, the designation may have been removed, and the deletion is refused; any other flag
refuses too. Attributes need a backslash and a single ASCII space between entries. The move paths
keep their own, weaker name fallback. If the server refuses the initial `STORE +FLAGS`, deletion
fails before expunge. If its reply is lost, a fresh session verifies the trash mailbox, its
UIDVALIDITY and the message identity before clearing the flag this attempt may have added.
If the message is verified present and unflagged, the action is reported as failed. Otherwise
its outcome stays unconfirmed. This recovery never issues an expunge. If UID EXPUNGE is refused,
IMAP removes a deletion flag added by this attempt and verifies the previous flag state.
When an expunge result cannot be verified in the session, a fresh session checks the same mailbox
and UIDVALIDITY. Recovery selects the mailbox writable when this attempt may have added the
deletion flag and UID EXPUNGE was refused or never attempted. It rechecks the trash role before
selecting, then verifies UIDVALIDITY and Message-ID before retrying the flag removal. Other expunge
recovery checks select the mailbox read-only. A positive absence check settles the deletion when
expunge did not return a definitive refusal. If the result still cannot be established, the card
reports it as unconfirmed and keeps the index row. It does not retry the expunge. If a later
confirmed card proves that the exact UID is absent in the current trash mailbox with the stored
UIDVALIDITY, it reports the mail as gone without counting it as a new deletion. A UID that still
exists but whose Message-ID does not match blocks deletion.

Studio also rotates point reads through stored trash, so a restore outside the recent search
window can reach the inbox without a new message in the thread. For native moves the action
records the exact departing inbox ID, including an undo that moves a restored message back
to trash. IMAP binds that ID to the source UIDVALIDITY. Its sync cursor stores `UIDVALIDITY:last_uid`.
The worker rechecks `\Deleted` deliveries in `IMAP_DELETED` rows until the flag clears, the UID
disappears, or the mailbox generation changes.

## Newsletter unsubscribe attempts

The list, follow-up chip and mail detail reuse completed DKIM checks from Postgres. A verdict
is valid for seven days after a pass and 24 hours after a definitive failure. The fingerprint
covers the sender address, both indexed unsubscribe headers, the URL and provider message
identity. A passing result is reusable only when the index supplies the same URL as the signed
original. The verdict stores the fingerprint and check rule version without retaining the URL or
original. A check that could not run is retried on the next lookup. Proposing and confirming
always verify the original afresh.

Each selected sender gets a receipt before confirmation rechecks the route. An interrupted attempt
can remain `pending`. A rejection is `failed`. For one-click and mailto, `done` means the request was
accepted or sent. The sender may still deliver mail. A link stays `manual` until the owner uses the
second button beside the link on the result card. The same confirmation endpoint takes
`manual_attempt_id` and an empty selection. It rechecks the grant and context, claims the exact
result and completes that attempt once, then archives the sender's verified inbox mail.
One-click and mailto confirmations record accepted or sent requests on the card before completing
the receipt and archiving the sender's mail. A receipt update is retried once without dispatching
again. A failed receipt update leaves the confirmed delivery on the card.
Opening the page alone changes nothing.

The chat newsletter list includes past attempts even when all mail was archived. It compares the
latest verified inbox or archive mail date with the most recent completion for that account and
sender, including after a later failed retry. Mail strictly more than `MAIL_UNSUBSCRIBE_GRACE_DAYS`
days later (default 7) sets `still_sending`. Each answer keeps the snapshot from that lookup.
The follow-up buttons send a contextual request for an unsubscribe or mail rule proposal.
Both need explicit confirmation. Retry requires a currently usable inbox route.

## Replies and forwards

The editor and send card show a text preview and the quote format. The formatting notice
names the style blocks, CSS classes, unsupported style rules and form contents removed from
HTML. The Outlook notice explains that formatted quotes use the provider's own header block.
Connector accounts, plain originals and cards stored before the format field use the
displayed plain quote.
For formatted or still unknown originals, the revision binds the stored HTML and delivery
identity without putting HTML in chat. The owner's text stays separate until assembly.

The open editor or pending card checks inline images through the browser-only
`mail_message_quote_images` GET. It checks the revision and, for cards, the live context
and bound original. Only the result reaches the browser. The preview distinguishes an
omitted image from an inconclusive check. For Outlook it returns a notice after the access
checks, since the provider's actual draft and its images only exist after confirmation.

Gmail and SMTP sends and Gmail and IMAP drafts share the MIME builder. It keeps the text
alternative and uses `quotes.py` to sanitize HTML and resolve referenced inline images.
Missing HTML or a CID requires a bounded, read-only original through `original.fetch_raw`.
Graph uses the sanitized provider draft below the owner's text and reconciles its inline
images alongside the selected files. Both paths consider up to 100 distinct inline image
references independently of the upload count, with the per-file and total byte limits.
Missing, invalid, oversized and deselected images lose their source in the quote. An
ordinary attachment can travel only as a selected file. Inline images and selected files
share the outbound byte budget, counting an original carried inline only once. The limit
also applies to plain sends through connectors. Gmail send and draft creation check the
assembled MIME against the app's 25 MiB cap. SMTP and IMAP draft saving also check any
numeric server-wide SIZE or APPENDLIMIT advertised on the connection. Graph checks files
that need a new upload against the single-request attachment limit and checks the combined
size before updating or sending the temporary draft.

An unavailable formatted body stops dispatch with `quote_unavailable`. HTML beyond
2,000,000 UTF-8 bytes or a source beyond the read bound stops with `quote_too_large`.
The app requires the confirmed quote format even when the index has plain text available.
A provider read failure before dispatch keeps the cause and reopens the card with its uploads
under the same single-slot rule as a refused draft save. A retry needs another click and a new claim.
An IMAP login refusal without a clear authentication failure becomes a read failure.
If a failed Graph save cannot remove the unfinished draft, the existing
`draft_save_unconfirmed` outcome takes precedence.

## Drafts at the provider

The send card offers „Als Entwurf speichern“ next to „Senden“ (#347).
`POST /api/v1/chat/proposals/{proposal_id}/save-draft` (`chat_proposal_save_draft`, in
`MUTATING_OPERATIONS`) claims the pending card exactly like a confirmation (live turn context,
granted sender account and original mail) and stores one draft through `api/mail/drafts.py`:
Gmail `users.drafts.create` with the thread ID, Graph `createReply`/`createReplyAll`/`createForward`
(a new mail with `POST /me/messages`, which is a draft until sent), IMAP `APPEND` with `\Draft` to
the special-use `\Drafts` folder or one named `Drafts`, `Entwürfe`, `Draft` or `INBOX.Drafts`. The
MIME message, Graph payload and attachments come from the same helpers as a send, so replies carry
`In-Reply-To` and `References` and the selected files. No path in `drafts.py` reaches a send
endpoint or SMTP. The agent cannot save: `create_draft` only creates the card.

- A stored draft settles the card as `done` with `result.draft_saved`; the card cannot be sent
  afterwards, and liam-e does not edit the provider draft.
- A certain failure (a definite refusal, expired sign-in, no drafts folder, missing attachment)
  reopens the card unchanged with its uploads and answers the code: `502 draft_save_failed`,
  otherwise 409 with `draft_save_unsupported`, `draft_credentials_invalid`, `draft_account_gone`,
  `item_gone`, `attachment_unavailable`, `attachment_unsupported` or `host_not_allowed`. A provider
  answer of 401 and a token refresh rejected with `invalid_grant` are `draft_credentials_invalid`
  (`drafts.authentication_failed`), never a retry hint; a 403 stays `draft_save_failed`. After
  `draft_save_unsupported` the reopened card has `draft_save_supported` false and stops offering
  the choice. If a newer card took the conversation's open slot meanwhile, the card is cancelled
  instead (`409 proposal_not_pending`). Which of the two is looked up before the card's one final
  write; a reopening the database refuses all the same is logged and leaves the card `running`
  ([chat.md](chat.md#standing-approvals)).
- When the provider may hold the draft, the card settles as `failed` with
  `draft_save_unconfirmed`, so a retry cannot store a second copy unseen. That covers a write
  without an answer, a Gmail or Graph creation answered with 408 or any 5xx (a gateway timeout
  says nothing about the write), and a Graph reply draft that could be neither completed nor
  removed or whose 2xx answer names no ID. A Gmail or Graph new-mail creation answered 2xx counts
  as saved even when the body is empty or unreadable. A Graph reply or forward draft whose
  content could not be written is deleted again before the save counts as failed. That includes
  an attachment listing with an entry that has no ID (`attachment_unavailable`): such a file could
  not be removed, so the draft might keep a deselected original.
- `SendDraft.draft_save_supported` defaults to false, so cards stored before the field existed
  offer only sending. `create_draft` sets it from `drafts.account_supports_drafts`: true for own
  Gmail and Graph accounts, false for Studio connector accounts (their draft tool is not
  verified), and for an IMAP account only when a read-only folder list (`LIST`, at most
  `FOLDER_LOOKUP_SECONDS`) finds a drafts folder; a refused, failed or slow lookup counts as none.
  Seed accounts never reach a provider.

## Text search

One matcher serves the mail list, the chat tool `search_messages`, bulk search cards and
`liam_mail_search`: `_text_matches` in `db/accessors/mail_message.py`. Results stay ordered by
date; there is no relevance ranking.

- **Fields.** Subject, sender, sender address, recipients, Cc, attachment names and `body_text`.
  Reply-To, labels and stored HTML are not searched.
- **Whole words.** The German search uses `websearch_to_tsquery` on `search_tsv` for subject,
  sender and body. It supports quoted phrases, `-term` and `or`.
- **Wider matching.** In addition, each wanted term matches as a whole word in the other fields,
  as the beginning of a word, as a part of a word from three characters (`pg_trgm`), or as an
  address or code given by its parts (`max.mueller`, `firma.example`, `AB-12345`: the parts in
  this order, the last one as a beginning). A quoted phrase matches its words in order, without
  stemming in the wider search. Every term of an alternative must match.
- **Field boundaries.** Each phrase or multi-part term must match in one field, recipient, Cc
  entry or attachment name. The existing indexes supply candidates. The query checks positions
  inside each value before accepting a positional match. The PostgreSQL query determines whether
  a term has multiple parts. A code such as `Kunde:AB_12345` stays together when passed
  to the German parser. Separate terms can match in different fields.
- **Exclusion.** `-term` applies the whole German word or phrase search to subject, sender and
  body. A query such as `Stromrechnung -Jörg` keeps finding a mail that names Jörg only in Cc.
- **Stop words.** A term the German dictionary drops (`der`, `und`) is ignored beside other terms
  and alone matches by its letters.
- **Query input.** `to_tsquery` receives quoted letter and digit runs. The other paths pass text to
  `websearch_to_tsquery` or `phraseto_tsquery`, or build a `LIKE` pattern from letters and digits.
  The German field checks bind the canonical `tsquery` returned by PostgreSQL. A query with more
  than `MAX_SEARCH_ITEMS` terms matches by whole words only. The mail list accepts up to 500
  characters in `q` and returns 422 for a longer query without repeating it in the response.
- **Exclusion signs in a row.** `websearch_to_tsquery` keeps at most 32 operators waiting and
  fails beyond that, with an internal error on PostgreSQL 16.4 and "too complex" on later
  releases. Only `-` piles up, so `_server_query` shortens a run of them to one or two (an odd
  count excludes, an even one does not) before the server sees it. A possible run with more than
  `MAX_EXCLUSION_RUN` signs that it cannot read with certainty drops the affected `or` alternative.
  Should the server still refuse a query as beyond its limits or with an internal error, a list
  search finds nothing instead of failing.
- **Bulk search cards.** A card stores the number of the matching it was previewed with
  (`ProposalSearch.matcher`, `SEARCH_MATCHER`); a card stored before the field existed counts as 1.
  Confirming a card whose number is not the current one runs no search and changes no mail: the
  card ends as failed with `search_failed`, and the owner asks for the search again to get a new
  preview. A change that lets a query find other mail needs a new number. A card with the current
  number acts on the hits at the moment of confirmation, as the card says.
- **Cost.** A selective term or address is answered from the GIN indexes. A term that occurs in
  most mail, which includes most terms of one or two characters, is checked row by row within the
  account and folder scope. For a phrase or code, the indexes look for its lexemes. The query
  tests the phrase on the indexed vectors first and checks individual values on a hit or when a
  query lexeme has capped positions in those vectors. The body uses its stored vector. If it places
  a query word at position 16,383, or a missed match could involve a word with all 255 positions
  filled, the query checks parser positions across the full stored text. This also applies to
  excluded phrases. The query checks the body and scalar headers before
  checking entries in the stored, sanitized list of recipients, Cc and attachment names. An exact
  email address found as a whole lexeme can skip the positional check.

  On PostgreSQL 16.16, a synthetic inbox of 60,000 mails with 2,166 body characters on average
  produced 48,000 matches per query. Search timings are medians of three warm calls. The list
  returned 50 rows, the preview counted all matches and sampled 10, and the ID query returned all
  matching IDs.

  | Query | List | Preview | Matching IDs |
  | --- | ---: | ---: | ---: |
  | Body phrase | 6.70 s → 242 ms | 7.33 s → 258 ms | 6.64 s → 283 ms |
  | Exact recipient address | 8.03 s → 243 ms | 8.16 s → 250 ms | 8.23 s → 313 ms |
  | Recipient address prefix after the upgrade | 1.15 s | 1.13 s | 1.15 s |

  The generated migration upgraded the populated table in 41.3 s and downgraded it in 1.2 s.
  The table including TOAST grew from 196.6 to 322.4 MiB. Including indexes, it grew from 241.0
  to 366.8 MiB.

  A separate PostgreSQL 16.16 test counted matches for a two-word quoted phrase across 60,000
  synthetic mails with bodies of about 2,000 characters. Both words occurred in every body,
  with 60 adjacent matches. The median of five warm counts was 217 ms before #597, 1,273 ms
  after #597 and 489 ms with the restored positional fast path.
- **Parsing before the search.** The server prepares the German version of the query and each
  term in a plain `SELECT`. Recovering alternatives from an oversized run can also ask how the
  server tokenizes non-ASCII characters. Read-only callers such as the agent read facade use a
  short session with only `SELECT` statements.
- **Changing the indexed text.** The search columns are stored generated columns
  ([data-model.md](data-model.md)). Autogenerate does not compare the expression of an existing
  generated column, so a changed expression needs a new column name. An expression must never
  raise for any stored value: a generated column that fails makes the row unwritable and stops the
  sync of that mail.

## Stored mail HTML

`mail_message_html_get` is browser-only and returns bounded, untrusted stored HTML; it is never
in the agent read list. HTML has its own version and state; only INBOX rows are backfilled by
the existing provider readers, with retry backoff and identity/revision checks. Archived rows
remain pending until restored to INBOX. Text search, insights, chat and speech use `body_text`.
The web view sanitizes HTML and uses a scriptless opaque-origin sandbox. Inline layout and
typography styles and legacy presentation attributes survive (sender stylesheets and positioning do
not), and fixed widths above 320 px become maximum widths so a phone does not cut the message off.
Remote images are off
until explicitly enabled for that view, and CID images are placeholders. Dark appearance adapts
inline colours and accepts only literal colour declarations in simple dark-media selectors;
the original light view is available per message without persisting the choice.

## Studio mail connector binding and Gmail Studio actions

Studio mail connector operations pin the named OAuth credential with `credentials_name`. The
first identity-checked sync verifies existing inbox rows in place by provider UID and follows stored pages. Pre-migration connector
messages, including archived rows, stay outside chat reads until a verified sync rewrites them. It requires a provider
Sent message from the registered mailbox and retains its opaque thread and message IDs as an
anchor alongside the verified pagination cursor. The ordinary sync cursor stays numeric for older workers. Sync and body rereads check it before and after fetching.
Writes check the mailbox immediately before dispatch. For an incoming-only placeholder, a label
action reads the exact thread under a named credential and requires exactly one member with the
indexed provider message ID. The write uses that same credential. The live member's full sender
and subject must match the internal evidence stored by the inbox sync before it shortened or
cleaned the display headers. The evidence binds the exact header strings to the account, thread,
and provider message IDs. Identical display headers can represent different originals. Missing,
malformed or mismatched evidence refuses the action. Older rows start with no evidence, and flag,
label and body-only refreshes leave that state alone. An ordinary full message upsert can record
evidence if it observes the exact member and both headers. Chat cannot use these accounts.

A verified batch publishes rows and progress atomically after checking the stored generation. A sync attempt has its own generation. The last successful proof has a separate revision. A definite mismatch still withdraws the grant while a newer poll is waiting for evidence. A later failure cannot overwrite a newer success. Sync workers renew their job lease during provider reads. Database transactions from older workers cannot insert or overwrite verified provider content. Independent new-mail and historical cursors keep new arrivals visible even when a historical page fails and needs retry. Malformed historical messages go on a per-mailbox retry list. Each poll checks up to five deferred threads alongside its normal pages. The normal scan and deferred reads require evidence that each message belongs in the inbox. When the search result supplies its labels, those labels also set its read and starred state. Historical pages and deferred reads both apply archived-message removals to the index. A single-message inbox match without labels preserves independently established read and star flags. Connector restores and archives reuse the local row for that provider UID. If an old worker already created two copies, the sync keeps the current inbox identity or the verified archive when only an unverified inbox copy left. For two verified copies, the surviving message retains the earlier local IDs as links within the same account and folder permissions. A confirmed mailbox mismatch invalidates these links. When duplicate copies lack this proof, the retired ID opens its cached content as a read-only source in the owner's mail view. Removing the account clears these copies. Chat and bulk actions resolve verified aliases before applying an action once per message. The regular 14-day listing also checks locally archived messages and queues their threads for a bounded, identity-checked content read before restoring them. When a narrow thread listing has no per-message labels, a fresh recent listing can confirm a restored message and its flags after the content read. An ambiguous sibling remains pending even when both scans see the same thread. Incomplete thread responses also remain pending. A 401 or 403 on a full-content read marks the sync as requiring reauthorization and preserves its last successful cursor. Verification and its bounded jobs for invalidated unread insights commit together. Their queue states keep older workers from claiming them during an upgrade. Each job checks the affected messages in the same account before regenerating them.
Gmail Studio message actions and their Undo hold an account-specific gate across provider verification, writes
and the local result. Sync takes that gate between connector tool requests, so a waiting action
can run after the current request and a waiting sync can resume between actions. The gate is local
to the API process. For 429 and read-side 503 responses, an action shares at most two retries and
three seconds to wait and verify before retrying, with backoff and the provider's Retry-After.
The budget does not cancel an in-flight write. An exhausted delay or a throttled sync request
also pauses subsequent requests for that account. Write retries first recheck the pinned mailbox
and affected labels. Only the write response can establish missing write permission. An ambiguous
write-side 503 is never sent again. When the first
write already completed both steps of a move, its confirmed labels suppress the redundant
second write and readback. Exhausted throttling
reports `provider_rate_limited` with a retry only when no write took effect or the remaining
step of a verified partial move was refused before dispatch. A partial move is reflected in the
index without returning success or an Undo token. An unavailable confirmation leaves the last
known state and queues an exact delivery check when no usable point read has settled the write.
If recovery itself is throttled, sync keeps that job queued and the action preserves any confirmed
partial state. The response offers no retry while a write is unverified.
The mutation request also queues that check if its own response may have been lost.
Sync checks a bounded batch on the verified binding, independent of the Inbox search date.
Incomplete point reads stay queued. A verified thread 404 settles absence from the Inbox.
Neither case replays a provider write. If initial history is throttled, sync publishes the new-mail
page it independently verified before backfill and keeps the historical page token. Both
resumed initial import and steady-state sync verify the delta before optional delivery or
deferred-thread reads, retaining that work across cooldowns. The checkpoint holds back conflicting
Inbox and Trash observations. The normal pass alone checks those conflicts and shares one point read
per thread with pending deliveries on the same verified binding. A committed fallback checkpoint
queues exact reads for held-back Inbox removals with no local Trash copy so the checks survive the
recent search window. Those deferred sync checks can use full-content labels for an exact member
whose point read omits them. An uncertain write on the same delivery requires a point read and
takes precedence over that fallback. Ordinary reconciliation excludes every unresolved write on the
verified binding, even when its point read falls outside the current five-job batch.
Undo identifies safely retryable tokens separately from uncertain results.
Action failure warnings carry only a fixed action kind, provider kind and diagnostic code/class.

A confirmed missing or mismatched identity withdraws chat access. Temporary transport or provider failures stop the operation and leave the binding available for a later sync. Incoming-only accounts with a placeholder address can sync the ordinary inbox and keep every row outside chat. Settings show the server’s eligibility for each active account and explain incoming-only and pending-verification states. A checkbox edit preserves grants absent from the cached account list. The owner can reselect the account after a
successful verified sync. A replacement mailbox registers separately and starts without a grant.
After an anchor is lost, the next sync must establish a fresh verified binding before selection and verify indexed messages page by page. A provider reauthorization under the same credential name
between the last check and dispatch remains outside the connector's transaction guarantees.


## Mail navigation

The folder disclosure introduced in #737 queried only the native move-folder inventory. Gmail
exposes labels and has no native move folders in that inventory, so an otherwise healthy Gmail
connection could show no destinations. Browser-only `mail_navigation_account` discovers Gmail
user labels through own OAuth or the Studio connector's `list_labels` tool. Studio discovery
uses the pinned, verified mailbox and checks it again before publishing the response. Incoming-only
connector accounts cannot browse labels. Graph uses parent IDs and IMAP uses each mailbox's LIST
delimiter. Native discovery reuses the named folder browse rules and indexed fallback. A partial
inventory carries an explicit status. The focus-outline work remains in #740.

Label selection uses `provider_label_id` and exactly one account in `mail_messages_list`.
The view shows indexed Inbox, Archive and Sent messages with the selected label and excludes
drafts, spam, trash and unverified connector rows. The account inventory and its unread aggregate
use the same label scope. Counts represent readable indexed messages at the last update, within the
existing sync and backfill coverage. Parent count includes descendants and merges overlapping
membership once per message. `mail_navigation_unread` batches built-in and app folder counts
from the index. The app refreshes the tree after sync and rechecks counts after mail actions.
Viewing the tree or selecting a node issues only reads of provider mail and never creates, moves,
renames or deletes a destination.
