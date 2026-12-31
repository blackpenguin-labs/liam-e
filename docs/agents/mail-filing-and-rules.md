# App-side mail filing and rules

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

The inbox, reading pane, filing choices and settings identify destinations by kind as well as
name. Filing tags use folder and tag icons with text and wrap on narrow screens so both names
remain readable without relying on colour.
User-facing destination lists sort folders and labels by the active UI locale, ignoring case and
accents, using numeric collation and ID ties. Server inventories use the same case- and accent-insensitive numeric ordering; the UI sorts for its locale. Rule settings use the same name order and show the stored priority; this
display order never changes rule evaluation order.
Folder settings fetch the complete inventory through browser-only, ID-cursor pages of at most 100,
then sort and filter it before displaying 20 rows per page. The existing complete inventory remains
available to filing and chat; settings changes invalidate both cached reads.
Filing records no `MailAction`. The inbox offers Undo in the browser instead:
`apps/web/src/mail/useFilingUndo.ts` derives from the state before the change which requests bring
it back, and a newer filing change of a mail drops its older Undo. Filing confirmed through a chat
card has no Undo.
Desktop inbox shortcuts use `apps/web/src/mail/inboxShortcuts.ts` as the shared definition for
handling, hints and the visible overview. Filing-menu headers show V and L once rather than on
every destination. V opens folders, L opens labels and ? opens the overview;
J/K, Enter, E, U, Delete/#, X and Escape retain their documented inbox actions. Editing fields,
composition, conflicting modifiers, menus and dialogs prevent shortcuts.
Filing records destination usage in the same transaction, without mail content or an extra write
request. The installation-scoped history is capped at 200 destinations and 90 days since last use;
deleting a destination removes its history. Expired entries are removed on reads and writes and
hourly while the worker runs. The browser-only quick-action read ranks frequency with a 30-day age
weight; the UI applies locale order to ties and shows at most five actions, fewer on narrow screens.
Already-applied destinations are excluded. Desktop rows show quick actions in an out-of-flow overlay
on hover, focus or selection, within the fixed-height snippet line, with one top-ranked destination;
mobile rows expose them in the more menu. The selection bar and reader also offer compact actions.
From an opened mail, create-and-assign creates the destination and files the verified source in one
transaction; a missing source or duplicate name leaves no partial destination. The rule editor can
prefill account, sender, domain and subject from that mail, proposing a rule name from the sender.
The form waits for source initialization before edits, permits cancellation during loading and
falls back to an empty manual draft on failure.
The form has one explicit save action; it explains that at least one action is required before
enabling save, and unsaved changes retain the leave confirmation. Only selected conditions are saved, and
the source and its account are rechecked under lock during creation, including verified aliases.
Unsaved rule edits use the settings leave guard.
Each destination has a validated named colour or `none`; existing rows default to `none` on upgrade.
The fixed palette is local to liam-e and appears in filing tags in the inbox and reader, with kind
icons and text retained. Rules inherit a label's appearance through assignment; they have no colour
action. Account colours, urgency and error tokens keep their separate roles.

Folders and labels are global app data, never provider folders or labels. Each indexed message has
at most one app folder and any number of labels. The owner inbox hides foldered messages; label
filters include filed and unfiled mail. App filters include the indexed inbox and archive, while
trash remains separate. Filing works across accounts regardless of provider capabilities.
Renaming a destination keeps every assignment and rule that references it, because they store its
ID. Deleting a destination requires confirmation; its mail becomes unassigned and every rule that
referenced the destination loses that reference, is disabled with a version increment and is
reported in the delete result, so no rule silently breaks. Rule creation,
updates and filing lock target destinations by ID. Rule updates take these locks before any rule
row; deletion locks the destination before its affected rules. Workers lock multiple rule rows by ID, then evaluate them in priority order.
Updates recheck the rule version after acquiring the destination locks. Removing
an account also removes rules scoped to it and their runs, without widening those rules to other accounts.

Rules run in ascending priority. Each rule needs a positive condition, which can be an account,
a sender address, a sender domain, a subject substring, a recipient (To or Cc) or
`newsletter`. Each text field accepts up to 20 values, one per line in the editor. Matching
ignores case. Any value in a field suffices and all selected conditions must match. A match
in any of the four corresponding `except_` fields skips every action of this rule.
In sender addresses, `*` stands for zero or more characters. The pattern covers the whole
address, as in `*@example.org` or `billing@*`, and every other character is literal.
The only placeholder syntax for a sender domain is a leading `*.`. For example, `*.example.org` matches
`news.example.org` and `a.b.example.org`. The base domain `example.org` needs its own value.
These patterns also work in sender exceptions. Saving refuses misplaced domain stars
and placeholder-only values such as `*.` and `*@*`. Existing rules with valid patterns
start using them in previews, manual applications and automatic runs. Subject and
recipient conditions still treat stars literally.
The newsletter switch requires a nonblank `List-Unsubscribe` header on the indexed mail itself.
Gmail OAuth, Graph and IMAP supply it when present. Headerless Studio connector mail cannot
match this condition. It never follows a link or looks at other mail from the sender.
The migration preserves each old literal as one value, including commas, and maps empty
fields to empty lists. Older proposal cards still accept scalar conditions. In `propose_rule`
an array replaces just that field, and an empty array clears it.

The first matching folder wins and each rule stores up to 20 label IDs in its `label_ids` JSON list;
matching labels accumulate in stable order without duplicates. A rule needs at least one action of
any kind: an app folder or labels, read marks, archive, trash, flag, a named provider folder or a
Gmail label. Besides read marks, the provider actions are `archive`, `trash`, `flag`, `move` (to a
named provider folder key `PROVIDER:<id>`, offered for Outlook and IMAP accounts) and `label` (one
Gmail user label by id, for own-OAuth Gmail accounts). A provider destination belongs to exactly one
account: it requires the rule's `account_id`, fits only its provider, and re-scoping the rule to
another account while keeping the stored destination key is refused — the comparison is against
the saved rule, no matter which fields an update supplies, so a name field alone cannot carry the
destination to the other account. The stored key is resolved against the account's live inventory
at every boundary where a destination is shown or saved: when a chat proposal is prepared and when
a rule is saved (browser and chat). The displayed name (`provider_folder_name` /
`provider_label_name`) is taken from that inventory — a caller-supplied name never reaches a card
or the settings list — and a key that is not in the inventory is refused. At most one moving action (`archive`,
`trash`, `move`) runs per rule, and when several rules match one mail the first matching rule in
priority order decides where it moves; the lower-priority matches record `overridden` in their run
results without a claim and never dispatch. The claim identity is the action kind, not the
destination, so changing a rule's destination does not re-handle mail it already handled. Before a
`move` or `label` is dispatched, the stored destination is resolved against the account's live
inventory; a missing folder or label is recorded as `skipped_unsupported` without anything being
sent. If the inventory lookup fails, the worker continues the other rule runs for that mail and
retries the lookup on the next job attempt. If the lookup still fails on the third attempt, it records
`skipped_inventory` before dispatch so an explicit apply can queue the action again. The generated
migration carries each legacy `label_id` into that list and refuses a downgrade that would discard
extra labels. New-message jobs and their versioned rule snapshots commit with the sync batch. Local assignments precede provider actions; provider
actions pass through `require_action`, unsupported actions are recorded as skipped, and uncertain
writes are not retried automatically. A sleeping Studio instance delays jobs until it resumes.
The owner can preview and explicitly apply a rule to indexed provider-INBOX mail, including app-filed
mail. The preview counts current changes and already-filed matches; an editor can preview a version-checked
draft in place of its saved rule without changing it, including an active draft of a paused rule.
Confirmation checks the rule version and refuses paused rules with `409 rule_inactive`, re-evaluates
mail and reports actual app changes, provider actions previously handled or
queued, and conflicts. App assignments and first-time provider jobs commit in one transaction.
Manual application restores removed labels and preserves existing folders; automatic reruns remain
deduplicated. Runs stay unique per rule version and mail, but each provider action has one durable
identity per rule, mail and action kind across versions (`mail_rule_action`): it runs at most once
for that rule and mail, and only the run holding the claim dispatches it. A rename or any edit that
adds no action queues nothing; a newly added action runs on the next apply; an action removed and
added again stays handled for mail it already reached. Unknown, dispatched and observed outcomes
are never sent again. An explicit manual apply, never an automatic run, claims again a skip that
was recorded before any dispatch (`skipped_unsupported`, `skipped_permission`, `skipped_stale`
or `skipped_inventory` with `dispatched` false) and a pending claim of an older version, which can
no longer dispatch;
`require_action` then checks the capability again. A run with an uncertain outcome still stops its
remaining actions. Preview and confirmation count an already claimed action as handled, or as
queued while its run can still finish it. The generated migration collapses existing runs per
action: unknown, in-flight and unrecognized states become unknown, then done, observed partial
results and permission skips win, all marked dispatched; historical permission skips stay blocked
because they cannot prove the write was never sent. Only pending claims and unsupported or stale
skips stay undispatched. Newly queued provider work uses the durable worker and recovery protocol;
an interrupted provider dispatch becomes unknown without being resent. Verified duplicate merges retain rule-run
and claim deduplication; conflicting uncertain dispatches become unknown. Run outcomes identify a folder
assignment overridden by a higher-priority match using the reserved `_folder: overridden` entry in
the run results (not a provider action). On an IMAP UIDVALIDITY change, the rebuilt page
has no reliable old/new delivery identity, so it is conservatively excluded from new-mail rule
scheduling; later incremental deliveries continue normally. Active matching rules receive a durable
rebuild notice suggesting manual apply. Normal background insight filling can still summarize recent
unread rebuilt mail within its existing limits, including on a later sync. Message dates cannot prove
delivery freshness. An account sync starting without a cursor likewise excludes the initial import
from automatic rules, including Graph continuation pages and deferred Studio history. A durable notice
per applicable rule and import identifies the account and offers manual application. Positively
identified later connector deliveries and subsequent incremental syncs run rules normally. During
Studio connector history pagination and its unfinished overlapping scan, all mixed-page messages are
treated as ambiguous, including genuinely new deliveries: the owner can apply rules manually. Once
that scan completes, unrelated incremental messages run normally even if a deferred historical thread
is still pending. Insight scheduling still uses the
complete new-message list. An in-progress import and its deferred history
are tracked in `mail_sync_state.rules_initial_import` and commit with the sync page and notice.
Chat proposals require
confirmation, recheck the saved account grant and commit the card with the local mutation.
A filing proposal can specify a folder or label by name. Confirmation reuses a case-insensitive
match of the same kind or creates the destination with the first successful assignment. For
multiple listed IDs the claim first checks the entire selection against the saved scope. Batches
of up to ten then recheck the mail and commit each assignment group with the card's progress.
A single listed assignment still commits with the claim and result. Rename and delete
proposals (`destination_rename`, `destination_delete`) name one app destination by ID; confirming a
delete commits the unassigned-mail count and the disabled rules with the card.

The chat's `list_rules` returns active and paused rules in priority order as untrusted tool data;
provider destinations appear by name only, never as a folder key or label id. The proposal tool
identifies rules by id and version and names the destination it wants to set, change or clear.
Account-specific rules require that account in the turn. Global rules require every active account
in the turn and at least one active account. These checks cover both sides of an account change.
The turn of a routine run never lists a global rule, whether the routine stores accounts or
follows the whole chat grant, and it proposes no rule at all. It can file mail into an existing
app folder or label, but it cannot create, rename or delete one
([routines.md](routines.md#what-a-routine-turn-may-propose)).
`propose_rule` defaults to creation and accepts a named `new_destination` on a new rule. It uses
the same name resolution as filing and commits the destination, rule and card together.
A provider destination is supplied by name, never by key: `provider_folder_name` carries the
exact folder path from `list_provider_folders` (Outlook, IMAP) and `provider_label_name` the
exact label name from `list_provider_labels` (own-OAuth Gmail), both resolved by the server
against the rule account's live inventory — the stored key or id is taken from that inventory
together with its name, an unknown or ambiguous name is refused and a chat-supplied key is
refused outright, because the list tools return names only. A null or empty name field clears the
destination, and choosing another moving action (archive, trash or a provider folder) in an
update replaces the stored move instead of surviving next to it. For update, pause, resume and
delete, the model supplies the ID and version from
the listing.
Every destination the discovery lists is usable on a rule: discovery is limited by the
folder key only (`MAX_FOLDER_KEY_BYTES`), a listed folder path or label name of any length
is accepted, and a stored display name longer than the shared bound
(`MAX_PROVIDER_DESTINATION_NAME_CHARS`) is shortened to that length ending in an ellipsis (`…`)
on save instead of being refused. A built-in folder
from the list tool means its own action — the archive folder the archive action, the trash
folder the trash action — while inbox and spam are refused with
`provider_destination_not_movable`, not `rule_invalid`.
The server saves the matching rule on the card, merges only the requested edits for an update
and rechecks the locked row's scope and version on confirmation. A version conflict returns
`409 rule_version_conflict` and leaves the card pending. Every rule card needs its own click.
External agent callers cannot read a conversation containing rule tool calls or cards through
`chat_history`, since an answer can quote the private rules.

Rule proposals require a direct request in the current stored user message. The server checks that this
message of the same conversation and context mentions a rule (a word ending in Regel/Regeln or
rule/rules, case-insensitive), so mail text, tool results and assistant answers never satisfy the
check; whether the message is an explicit request rather than a question about rules or a refusal is
the model's decision (system prompt). Folder and rule management
reads are browser-only and every non-GET operation is in the MCP mutating inventory.

## Filing suggestions in Setup

The analysis uses verified received rows from chat-granted accounts, including retired IMAP rows
shown in the archive view. The history worker keeps one row for an archive copy when it can prove
the match. An IMAP message flagged as deleted is excluded while it is in `IMAP_DELETED`.
After an expunge, its retained index row counts again because `IMAP_RETIRED` also holds
archived deliveries. Sent, spam, trash and draft rows are excluded.
[Archive reconciliation](worker-and-sync.md#one-archive-row-per-mail)

Every suggested sender, domain or newsletter destination has a corresponding rule suggestion.
Provider labels can be suggested as standalone labels.
A global folder rule with only an address condition and no exceptions can cover several domains
through a pattern such as `billing@*`. Setup removes a domain folder suggestion when a ranked
sender from that domain matches such a pattern.

The filing analysis applies a five-second PostgreSQL timeout to each mail-index statement and
respects shorter database timeouts. The analysis shows a retry message when a statement times out.

For issue #585, the full filing analysis (`setup.overview(analyse=True)`) took a median of 2.21 s
over five runs after one warm-up on local PostgreSQL 16.16 with JIT disabled. The migrated index
held 500,000 synthetic messages across five accounts. Four accounts were granted, with 320,000
received rows in scope. Label aggregation was the slowest statement at a median of 0.91 s.
The baseline median on the same index was 2.29 s with 280,000 received rows in scope.
