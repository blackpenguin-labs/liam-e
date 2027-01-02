# Domain model (tables in Postgres)

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

- `calendar_source`, `calendar_event`, `calendar_occurrence`, `calendar_sync_state` — calendar source with connection reference and permission (`is_active`), series master per source, occurrence as half-open interval or instant without duration (all-day as date with positive interval, otherwise UTC with timezone; unique per source and `external_id`) and coverage, last success and incompleteness per source.
- `calendar_feed_config`, `calendar_feed_validation` — encrypted feed configuration and short-lived, single-use validations; no public output models.
- `calendar_write` — one record per `write_id`: source, operation, target event, request hash, status (`running`, `done`, `failed`, `unknown`, `not_applied`), fixed error code and result event; the request text is kept only while the outcome is open. A partial unique index allows one running write per target.
- `task_series`, `task_schedule_revision`, `task_occurrence` — task series, schedule revision and materialized due date; creation ID and occurrence key are unique.
- `mail_account` — connected account: `provider` e.g. `google`, `microsoft`, `imap` or connector name such as `gmail`; `auth_type` is `oauth2`, `imap_password` or `mistral_connector`. The [historical import](worker-and-sync.md#historical-mail) uses `backfill_enabled` (default true) and `backfill_span` (null inherits the deployment default).
- `mail_credential` — encrypted payload per account+kind (`oauth2_tokens` | `imap_password`), unique (`account_id`, `kind`).
- `mail_oauth_intent` — open own-OAuth sign-in: SHA-256 of its one-time `state` (never the state itself), provider, redirect URI, optional reconnect `account_id` and the encrypted PKCE verifier. The callback removes it before any token exchange; it expires after ten minutes, and at most 20 stay open.
- `mail_message` — mail index with `folder`, `provider_uid`, `thread_id`, `subject`, `sender`, `sender_address`, `recipients_json`, `cc_json`, `reply_to_json` (Reply-To addresses; replies go there instead of the sender; the Gmail connector does not provide them), `snippet`, `body_text`, `body_version` (text version, 0 = before versioning), `body_complete` (true only when the sync that stored `body_text` knows it lost nothing of it: it did not cut it at `MAIL_SYNC_MAX_BODY_CHARS`, removed no character from it and, for IMAP, replaced no byte while decoding it, and the mail has a structure known to keep everything, which an invitation with its calendar part is not; false also means unknown, as for every row from before the column; the only proof by which the history import takes two rows for one mail, [worker-and-sync.md](worker-and-sync.md#one-archive-row-per-mail)), `internal_date`, read/priority flags, `labels_json`, `attachments_json`, `list_unsubscribe` and `list_unsubscribe_post`; unique (`account_id`, `folder`, `provider_uid`). `backfilled` keeps historical imports out of automatic triage. Four stored generated columns have GIN indexes for finding search candidates: `search_tsv` (German configuration over subject, sender and `body_text`, unchanged since it was introduced), `search_words` (German configuration over sender address, recipients, Cc and attachment names), `search_parts` (`simple` configuration over all seven fields with addresses and codes split at punctuation, for word beginnings and address parts) and `search_terms` (the distinct words of `search_parts` as text, indexed with `pg_trgm` for parts of words). The generated `search_body_words` and `search_body_parts` vectors hold the German and `simple` positions of the body alone for checking individual candidates. `search_json_values` keeps the sanitized list entries for the same check. The JSON columns are read as text, never cast as stored: only their strings are kept (for attachments the `name` values), without the escapes `jsonb` refuses (`\u0000`, a surrogate without its pair), from the first 20,000 characters of each column, so stored JSON of any shape leaves the row writable. The search needs PostgreSQL 16 (`IS JSON`), a UTF-8 database and the `pg_trgm` extension, which the migration creates. All search columns except `search_tsv` are deferred on reads ([mail.md](mail.md#text-search)).
  For `html_status=available`, `body_complete` also attests to the exact `body_html` when `html_version`
  carries the HTML identity revision. An independent refresh of just one body field cannot supply that proof.
  `connector_inbox_header_proof` holds a nullable internal SHA-256 digest for incoming-only connector
  label actions. It covers a versioned encoding of the account, thread and provider message IDs and
  the two original headers before display normalization. The migration leaves existing rows null.
  Full message upserts replace the evidence with their own observation or null. Body, flag and label
  refreshes supply no evidence. The model excludes the digest from serialization and its representation.
  See [connector binding](mail.md#studio-mail-connector-binding-and-gmail-studio-actions).
- `mail_reference_snapshot` — read-only copy (subject, sender, recipients, snippet, body text, date, read and flag state, attachments) of a duplicate mail that the index merges away without proof that it is the same message; one row per message ID and connector alias ID. Reads return it as an unverified archived mail, outside the live index and provider actions. Unlike the other tables, `account_id` is a foreign key to `mail_account.id` with `ON DELETE CASCADE`.
- `mail_sync_state` — cursor, status, error and last sync per account. `backfill_cursor` holds the historical window, per-folder continuations, the position of the running check of loaded mail, the listings of a running Graph sweep with their window and the time the last sweep began, and per step the failures in a row with the earliest retry. `backfill_after` holds the next due time or current page lease. `auth_epoch` numbers the account's sign-in episode: it advances in the commit of a successful sync or of a new sign-in, never on an error. `sign_in_expired` says that the sign-in expired in the current episode: the commit that records `auth_expired` sets it, and only the commit that advances `auth_epoch` clears it, whatever `last_error` holds in between.
- `notification_settings` — the single row of the owner's notification switches: `important_mail_since` and `due_tasks_since` (empty = the kind is off; otherwise the moment it was turned on, before which nothing is reported), the owner's IANA `timezone` as the browser reported it, and a `version` that guards concurrent changes. `mail_message.important_candidate_at` holds the provider's delivery time of a new delivery the important-mail notification has not decided yet (set by the sync, emptied by the decision; the partial index `ix_mail_message_important_candidate` covers only those rows), `mail_message.important_batch` names the sync run that marked it (one notification per run), `mail_message.important_waiting_since` is the moment a notification step first found it without a summary (it waits a bounded time from then), and `mail_message.important_notified_at` marks mail a notification already counted, which no later sync marks again ([worker-and-sync.md](worker-and-sync.md#important-mail-and-due-tasks)).
- `notification` — one in-app notification: `kind`, `params_json` (IDs and counts only, never mail text), the in-app `target` path, a unique `dedupe_key`, `created_at`, `read_at` and `dismissed_at`. The unique key is the database's guard against a producer storing one event twice; it is never changed or released, and the entry about an expired sign-in carries the account's `auth_epoch` in it ([worker-and-sync.md](worker-and-sync.md#notifications)).
- `push_subscription` — one browser the owner subscribed to Web Push: the unique `endpoint_hash` (SHA-256 of the endpoint URL), `encrypted_payload` (the endpoint, the browser's two keys and the VAPID public key the browser subscribed with, Fernet-encrypted like a mail credential; a row counts as subscribed only while that key is the configured one), `details` (whether this device's notifications may name what they are about) and both timestamps. Subscribing again with the same endpoint replaces the keys and keeps `details`; only the newest 20 rows are kept ([worker-and-sync.md](worker-and-sync.md#web-push)).
- `mail_unsubscribe_attempt` — one confirmed sender selection with account, sender address, method, attempt time, outcome and optional completion time. No unsubscribe URL or mail body. Removing the account removes its attempts.
- `mail_unsubscribe_verdict` — one display check per indexed message. Its account, rule version and fingerprint bind the result to the original's indexed identity, sender, both unsubscribe headers and URL. It stores the verdict and its timestamps. Removing the message or account removes the verdict.
- `mail_action` — executed action with `previous_json` and `undone_at` for undo. A direct reply
  uses a namespaced request ID as the primary key, sets `undone_at` on insert to exclude it from
  undo and keeps only a request digest and the send outcome in `previous_json`.
- `mail_folder` — owner-defined app folders and labels, independent of providers: `kind` is `folder` or `label`, `name` is unique per kind, and `color` is one of `none`, `moss`, `olive`, `teal`, `lake`, `denim`, `indigo`, `plum` or `berry`.
- `mail_filing` — the one app folder of an indexed mail (`message_id` as key, `folder_id`); deleting the folder clears `folder_id`.
- `mail_label_assignment` — any number of app labels per indexed mail, key (`message_id`, `label_id`); deleting the label removes its assignments.
- `mail_filing_usage` — content-free filing history per destination with `use_count` (above 0) and `last_used_at`, capped at 200 destinations and 90 days since last use; deleting the destination removes its row.
- `mail_rule` — versioned owner rule with `name`, `position` and `is_active`, an optional `account_id`, the `newsletter` switch and JSON lists for `sender_address`, `sender_domain`, `subject_contains`, `recipient` and their `except_` counterparts, and the actions `folder_id`, up to 20 `label_ids`, `mark_read` or `mark_unread`, and `archive`; updates and deletion require `expected_version`. Filing and rule behaviour: [mail-filing-and-rules.md](mail-filing-and-rules.md).
- `mail_rule_run`, `mail_rule_action` — one run per rule version and mail with its local result and per-action outcomes; one provider-action claim per rule, mail and action kind across versions with the owning run, status and whether a dispatch may have happened.
- `mail_insight` — summary (`points_json`), deadline, reply need, follow-up keys (`InsightFollowup`, older rows may hold free text that readers drop) and model per mail.
- `mail_classification` — one row per indexed message with a category and up to three tags from the
  fixed catalogue, plus the model and creation time. The insight call can store both rows in the
  same transaction and keeps the first valid classification for that body. The category has a B-tree
  index and the tag array has a GIN index for containment queries. Body changes and insight
  invalidation clear the classification, as do index removals and duplicate merges.
- `mail_job` — durable sync/insight queue with status, deduplication, attempts and lock time.
- `mail_draft_attachment` — one browser-uploaded file of an open send proposal (`proposal_id`, `name`, `content_type`, `size`, `content` bytes, `created_at`); rows live only until the proposal card is confirmed or cancelled and are never a mail store.
- `chat_conversation`, `chat_message` — history with proposals in `proposal_json` and `proposal_status`, mail references, proposals and model in `extras_json`. Older drafts carry `draft_json`. A `continuation` row records the clicked card in the unique, nullable `continues_proposal_id` ([chat.md](chat.md#continuing-after-confirmation)).
- `chat_context` — content-free, revocable provenance of a turn in `conversation_id`: prompt revision and hash, `app_prompt_version`, mail scope version and account scope, calendar scope and feed bindings, local task scope, Google Tasks binding and selected list scope, the preference revisions used with `preference_resolver_version` and `preferences_enabled`, skill ID, revision and hash, and `revoked`; `chat_message.context_id` points to it ([chat.md](chat.md#templates-and-turn-context)). `routine_run_id` marks the turn of a routine run, and `chat_conversation.routine_id` the conversation it started; the account scope of such a turn may carry a `limit` ([routines.md](routines.md#what-a-routine-turn-may-do)).
- `chat_settings` — installation-wide chat mail grant: `account_ids`, which survive credential renewal, and `version` ([chat.md](chat.md#chat-mail-access-80)).
- `routine` — a stored prompt the worker runs as a read-only chat turn on a schedule: `name`, `prompt`, optional `skill_id`, the scope ceilings `account_ids` and `calendar_source_ids` (`null` follows the chat grant, or every readable calendar, at run time), `task_source` and `task_source_account_id`, the schedule (`start_local`, `timezone`, `rrule`), `is_active`, `version` and `next_run_at`, the next planned time in UTC ([routines.md](routines.md)).
- `routine_run` — one run of a routine, and the queue of the routine lane: `routine_id`, `origin` (`schedule|manual`), `planned_at`, `status` (`queued|running|done|failed|skipped`), a fixed `error_code`, `conversation_id`, `attempts` and `locked_at`. Partial unique indexes keep one open run per routine and one scheduled run per planned time.
- `chat_approval` — singleton with the action kinds the owner approved once for all later proposals in their chat: `kinds`, a `revision` that every change and every turn-off advances, and `changed_at`. No row means no approval ([chat.md](chat.md#standing-approvals)).
- `chat_model_settings` — the owner’s default model for new conversations (`default_model`, nullable) and `version`; updates require the expected version, and a stored model ID stays visible after the workspace removes that model.
- `chat_task_settings` — the owner’s default task access for new conversations: `task_source` (`none|all|unlinked|account`), `task_source_account_id`, `google_tasks_enabled` and `version`. It is a starting value only; each turn still stores and checks its own scope in `chat_context` ([tasks.md](tasks.md#default-task-access-of-new-conversations)).
- `prompt_template` — template metadata in owner scope `installation`: `name`, `version`, current `revision_id` and `updated_at` (`null` for legacy data).
- `prompt_revision` — immutable numbered revisions per template (`template_id` and `number` unique) with `content` and `content_hash`; deleting the template clears both and sets `removed` ([chat.md](chat.md#templates-and-turn-context)).
- `skill_definition`, `skill_revision` — versioned built-in and custom skills within `installation`, immutable revisions (`instructions`, `workflow_steps_json`, `allowed_tools_json`, `content_hash`) and content-free deletion tombstones.
- `user_preference` — server-side owner `installation`, key, canonical scope (`*` global or account ID), status, revision pointer and object version; removed rows remain as content-free suppression references.
- `preference_revision` — immutable value, key/scope at the time, source `manual` or `confirmed_candidate` and confirmation time per revision; deletion removes the value and sets `removed`.
- `preference_candidate` — unconfirmed value with own source message, conversation, field/scope, expected target version/revision and optional card ID; status `pending|accepted|rejected|expired`. Rejected and invalidated candidates retain only content-free references.
- `personalization_settings` — server-side singleton with independent `use_preferences` and `suggest_preferences` (both default false), version and ID and time of the last suggestion activation.
- `preference_extraction` — content-free one-time ID per source message and extractor version; binds activation and prevents repeated model calls even after errors or restart.
- `calendar_settings` — the owner’s default writable calendar for new chat proposals and its settings version. Clearing the default keeps calendar reads available.
- `ui_settings` — the single cross-device interaction configuration with fixed server-side scope (`installation`, unique): `swipe_left`/`swipe_right` from allowlist `none`, `archive`, `toggle_read`, `trash`, `revision` for conditional updates and `updated_at`; initial assignment left `archive`, right `toggle_read`, plus `locale=browser`. The last browser hint, speech pace and voice model are stored separately, with pace and model revision-guarded. Language overrides are `de` or `en`.
- `agent_access` — the owner’s switch for agent access from outside liam-e (#197): `owner_scope` (`installation`) as key, `enabled` (default false), `revision` and `changed_at`. A missing row means off, and reading never creates one. Turning off needs no revision and always advances it, also when access is already off or no row exists yet (a missing row is written as off with revision 2), so an older turn-on fails as stale; turning on requires the expected revision. No identity or request data is stored ([agent-read-facade.md](agent-read-facade.md)).
- `audio_settings` — the owner's audio switches (#228): `owner_scope` (`installation`) as key, `voice_mode`, `dictation` and `read_aloud` (default false), one shared `revision` and `changed_at`, and the device check's stored results `stt_probe`, `tts_probe`, `live_probe` (the own streaming recognizer, else null) and `upload_limit` (JSON, nullable: model, resolved model, time, outcome, code, formats and limits; never audio, transcripts or identities). A missing row means everything off, and reading never creates one. Turning a switch off needs no revision and always advances it (a missing row is written with revision 2); turning on requires the expected revision and, for dictation, read-aloud and voice mode on own servers, a passed result for the configured model, checked on the locked row. Writing results keeps the switches and the revision ([audio.md](audio.md#audio-switches-228)).
- `mcp_client` — one public OAuth registration per client ID, pending consent, code and rotating token hashes, spent refresh hashes and expiry times. The binding covers the owner, MCP resource and switch revision. No mail account IDs.
- `mcp_settings` — installation-wide MCP read account grant (#36): `owner_scope` (`installation`) as key, `account_ids` (JSON array, server default `[]`), and `version` (starts at 1). Missing rows default to an empty grant without inserting a row; `mail_account.delete_account` removes a deleted account's ID in the same grant-locked transaction ([agent-read-facade.md](agent-read-facade.md)).

The list covers every table in `packages/py/db/src/db/models/`, which holds one model per table and stays the authoritative set. Add an entry here with every new table.

- `google_calendar_connection` — self-hosted only (#259): singleton owner Google sign-in for calendars with
  the bound OpenID subject, the grant sealed with `MAIL_TOKEN_ENCRYPTION_KEY`, revision and reconnection status.
- `google_tasks_connection` — singleton owner connection with a bound Google subject, separately
  encrypted grant, revision, selected lists, reconnection status and cached snapshot.
- `google_task_write` — durable receipt per write ID for changes to existing Google tasks. A partial
  unique index limits each account, list and task to one running or uncertain write. Request and
  target hashes support replay and read-back. Conflict details are cleared on disconnect.
- `google_task_export` — durable export attempt keyed by write ID, unique per Google account, selected destination, local occurrence and attempt.
  Each occurrence can have at most one dispatched, uncertain, or completed attempt that can still block a replay. Stores the confirmed title and date, task versions,
  fixed status and a Google task ID only when received. No token or mail reference.

## Deleting a mail account

`mail_account.delete_account` removes the account and its rows in one transaction, the account row
last, so a failed delete changes nothing and can be repeated. A new table that stores an account ID
or a mail ID is added to that function, or to the retained entries in this list.

The delete locks the account before sweeping its rows. Transactions that create credentials,
reconnect intents, undo receipts or standalone account jobs check the same lock before writing.
Sync and history publishing already use it. Filing and summaries lock their live message, so the
delete waits for those locks before sweeping the dependent rows. Scoped rule mutations, rule
workers and sync also use the installation lock because a scoped rule can have runs from an
earlier scope.

- Removed by account ID: `mail_message`, `mail_credential`, `mail_sync_state`, `mail_oauth_intent`,
  `mail_action`, `mail_unsubscribe_attempt`, `mail_unsubscribe_verdict`, `mail_rule_run`, `mail_rule` (only rules of this
  account), `mail_job` (payload `account_id`) and, through its foreign key, `mail_reference_snapshot`.
- By mail ID, the delete clears `mail_filing` and `mail_label_assignment` for the account's indexed
  mail and reference snapshots. It clears `mail_insight` and `mail_classification` for the account's
  indexed mail and removes any orphaned rows from both tables. It also clears `mail_rule_action`
  for the account's rules, indexed mail and runs. A rule for every account stays, with the other
  accounts' runs and actions.
- Taken out of stored selections: the account's entry in `chat_settings.account_ids` and
  `mcp_settings.account_ids`. Preferences scoped to the account become content-free removed rows,
  and their open candidates expire (`user_preference`, `preference_revision`, `preference_candidate`).
- Kept chat history (`chat_conversation`, `chat_context`, `chat_message`): the history stays and can
  still contain excerpts of the deleted account's mail, because `api/mail/agent.py` stores mail tool
  results in `chat_message.content`, alongside assistant answers, proposal cards (`proposal_json`,
  legacy `draft_json`) and `extras_json`. Stored tool-call arguments in
  `chat_message.tool_payload_json` can also contain mail text, such as a draft subject and body.
  `chat_conversation.title` can contain an excerpt from the opening prompt. Open send cards
  retain uploaded attachment names and bytes (`mail_draft_attachment.name` and `content`).
- Kept task series (`task_series`): `title` and `description` can contain mail text, and
  `source_account_id` and `source_message_id` retain the source references.
- Kept rule criteria: rules that apply across accounts can retain mail-derived names, sender
  addresses and domains, recipients, and subject fragments in `name`, `sender_address`,
  `sender_domain`, `recipient`, `subject_contains` and the corresponding `except_*` criteria.
- Mail text copied into independent records also stays, including folder and label names
  (`mail_folder.name`), prompts (`prompt_template.name`, `prompt_revision.content`,
  `routine.name` and `prompt`), skills (`skill_definition.name` and `description`, and
  `skill_revision.name`, `description`, `instructions` and `workflow_steps_json`), and preference
  values outside the deleted account's scope
  (`preference_revision.value`, `preference_candidate.value`). This also covers copies in
  calendar titles (`calendar_event.title`, `calendar_occurrence.title`) and open calendar writes
  (`calendar_write.request_json`), and copies in Google Tasks export titles, cached tasks and
  write conflict details (`google_task_export.title`, `google_tasks_connection.snapshot`,
  `google_task_write.conflict`).
- Other retained references: `notification` (reads as a neutral entry), the saved chat task default
  in `chat_task_settings` (`task_source_account_id`), and `routine` (`account_ids`,
  `task_source_account_id`).
