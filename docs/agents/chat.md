# Chat: templates, turn context, skills and mail access

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

## Templates and turn context

Templates belong to fixed server-side scope `installation`; access to the single-owner app is
restricted by deployment, not a new app identity. `prompt_template` holds name, version, current
revision and modification date `updated_at` (unknown and `null` for legacy data); editing creates
a new `prompt_revision`. Selections in `chat_conversation.prompt_revision_id` remain pinned.
Conversation PATCH requires `expected_version`; `null` as revision selects the default. Template
POST accepts `name` and `text`, PATCH additionally `expected_version`, DELETE `expected_version`
as query parameter. GET of a template also returns `revisions` (newest first), so older revisions
can be explicitly selected. New turns store revision reference/hash, app prompt version and the
resolved account scope in `chat_context`; `chat_message.context_id` links history to it. The JSON
account scope contains the sorted granted `account_ids` and a `selection` (a focused account or `null` for the full grant). `preference_revision_id` remains empty for old
clients; actually used preference revisions are now in `preference_revision_ids_json` with
`preference_resolver_version` and `preferences_enabled`. Text is given to the model only as user
content, never stored as an app rule or chat extra. Deletion removes template and revision content,
leaves `removed` markers, revokes contexts and resets active selections. Already sent model requests
cannot be recalled. Proposals from revoked contexts remain open and can be cancelled, but not
confirmed (`409 proposal_context_revoked`). The atomic claim is decisive: a revocation effective
thereafter does not undo an already accepted confirmation. The agent checks revocation immediately
before each model call and tool and every ten deltas during streaming; a revoked stream is closed
and reports `context_revoked`. For a history, associated contexts are loaded in one database query.
A failed model call ends the turn with `model_access` when the model API answers 401, 402 or 403
(a retry cannot help until access or credit is restored in the Mistral account; the web offers no
retry) and with `model_unavailable` otherwise; `POST /api/v1/chat` answers both with 503. The log
names only the exception class and HTTP status (`api.mail.chat_client.status_code`, shared with
insights). Only the model call itself (starting the stream and reading it, `_model_deltas` in
`api/mail/agent.py`) maps to these codes (#225); an error in the turn's own steps around it (tool
schemas, the provider, revocation checks) ends the turn as `internal`, keeps partial text as stopped
and logs only the class. The live voice turn forwards the same codes and sends nothing after them.
Inbox undo requests are aborted after 15 seconds; if the result is unclear, the action remains
available for another attempt for ten more seconds. A conversation with messages can continue only with its original grant revision, effective accounts and focus.

## Typed turns and disconnects (#771)

The API process runs each accepted text turn in its own task (`api/mail/chat_turns.py`).
`POST /api/v1/chat/stream` subscribes to its events. A disconnect, tab close or reload
drops the subscription. The agent continues with the same grant, revocation checks and card
rules, including standing approvals. A stalled stream closes after 512 unread events, so the
reader cannot block the turn. There is no replay. The JSON endpoint `POST /api/v1/chat` shares
the same task lifetime and conversation slot. Live voice reserves that slot through playback
and releases it when the voice turn ends, including disconnects. A competing text request
receives HTTP 409 `turn_running` before it writes a message. A competing voice request gets
the same code in a WebSocket refusal. The typed Stop operation cannot stop a voice turn.
Routine runs keep their own lifetime.

The browser sends a fresh `request_id` with each text submission, including a continuation.
If the stream breaks before `start`, the browser calls the browser-only
`POST /api/v1/chat/stream/recover` with that ID. A pending request stays busy. A recovered
`start` identifies the exact conversation and user message, even for a new conversation or
an answer already saved. An error before `start` returns its code. After three inconclusive
checks the browser keeps the draft and asks the owner to check the conversation. It offers
no retry for unknown delivery. The process remembers the first event for active requests
and up to 256 recent IDs, rejecting duplicate submissions while remembered.

Stop before `start` sends `stop: true` on the same lookup. It requests cancellation of that
turn only. During preflight the stop takes effect at the first event, before any model or
tool call. A stop that arrives before the original POST blocks that ID. The lookup never
claims that cancellation succeeded. History shows the actual outcome.

From `start` until the task ends, the browser's conversation list includes
`running_user_message_id` for that conversation. Agent callers always get `null`.
When the page opens, the browser returns from the background or an accepted stream breaks,
the conversation shows the working state while that ID is present. It checks the list every
two seconds while visible and loads stored history again when the turn ends. It never resends
the request on reconnect. Before releasing the slot, a failed typed turn stores its fixed
error code in `extras_json.turn_error` on the user or continuation row. Browser history shows
the localized reason even when there was no answer text. Partial text stays stopped.
Agent history omits the code. Older messages have no code.

The owner's Stop button calls the browser-only
`POST /api/v1/chat/conversations/{conversation_id}/stop` with that `user_message_id`.
A delayed or repeated stop cannot cancel a later turn. The response is true only for a saved
stopped answer. An answer already being committed can finish. At 15 minutes or on graceful
API shutdown, the server requests the same cancellation and waits for cleanup, including
the partial answer and any mail already under way, before releasing the slot. Shutdown
drains the tasks before waiting for workers and disposing of the database. Both deployment
commands limit Uvicorn's initial wait for open requests to three seconds because lifespan
shutdown starts only after that wait. Self-hosted Compose gives the API 180 seconds in all.
The host's termination deadline still limits cleanup.

The registry assumes the app's single API process. Running status, exclusion and Stop are
local to that process. A hard process exit loses unfinished work. Stored history and cards
remain subject to the usual recovery rules.

## Chat context window

`MAIL_CHAT_CONTEXT_TOKENS` sets the total window for text, voice and routine turns on either
provider (positive integer, default 32,768). Choose the smallest window the model server
actually allocates to any configured chat model. Before each call `api/mail/chat_budget.py`
reserves 2,048 tokens for the reply and estimates the assembled request, including that round's
tool schemas and refreshed card states. It estimates one token per 2.5 UTF-8 bytes for the app
prompt, request options and results from `get_message`, `get_thread`, `inbox_overview` or a
mail digest. For other conversation data it counts two ASCII letters or spaces per token and
other bytes individually. Each message also includes a framing allowance. The server's
tokenizer and chat template can differ.

The agent checks the entire history for scope changes before fitting it. Only the outgoing
copy changes. It shortens older tool results first, keeping mail references under their
untrusted keys and preserving `has_more` and `next_cursor` when present. Failed and expired reads
keep their error codes. If needed, the agent then removes earlier turns by context, oldest first.
A removed turn's card states stay as data without detached tool results. The model gets a notice about missing
history and can reread mail when the turn offers `get_message`.

If more space is needed, the agent shortens successful tool results from the current turn,
oldest first. Mail reads keep references under their untrusted keys. Shortened search pages retain
their mail references, coverage information and pagination, so the model can request smaller pages
or read individual messages. A result marked `shortened` has lost detail. If the references
still do not fit, the result is marked `shortened` and `omitted`, and its cursor is dropped so
the model can retry the original query with a smaller limit without skipping unseen mail.
The model should acknowledge missing coverage if it cannot retrieve the omitted data. Tool calls
stay paired with their results, and errors and proposal states are preserved. Stored results
follow the same persistence rules as before fitting.

If the remaining request still cannot fit, the stream ends with `context_too_large` (HTTP 422
on the non-streaming endpoint) before that round calls the model.
Partial text stays stopped. A routine records a failed run and leaves the worker available.

## Chat provider

Chat turns, mail insights and preference extraction reach the model only through
`api.llm.chat_provider()` (`stream()` for the agent, `complete()` for JSON answers), never through
the Mistral SDK directly. `LLM_PROVIDER` picks `mistral` or `openai_compatible`; unset, it is
`mistral` under `DEPLOYMENT_PROFILE=studio` (the default) and `openai_compatible` under
`selfhosted`. The `mistral` provider wraps the trace-free client from `api.mail.chat_client` and sends
exactly the SDK requests from before the seam. `openai_compatible` posts to
`<LLM_BASE_URL>/chat/completions` (base URL including `/v1`, local or remote) with an optional
`LLM_API_KEY` bearer token. The key has its own settings class, resolved by `env.llm.api_key()` in a
worker thread before each request (never under Mistral, never blocking the event loop); a found key
is kept, a missing one is looked up again, since a failed secrets lookup looks like an absent key.
On a Studio worker with only `MISTRAL_SA_TOKEN_PATH` (no `MISTRAL_API_KEY`) and
`MISTRAL_SECRETS_ENABLED`, the `llm_api_key` workspace secret alone is read with the service-account
token, rereading the token file on each lookup. The secrets reader follows no redirect, so no
credential is resent to another location.
Surrounding whitespace is dropped; a key with spaces, control or non-ASCII characters fails with a
fixed `LLMConfigurationError` before any request, so the transport never logs it. Callers gate a
request on a grant only after `provider.prepare()` has resolved the credentials: the agent and
insights call it before their last `chat_context.is_live()` check, extraction re-checks its claim
after it, so no slow lookup sits between the check and the request. httpx and httpcore records
(request and response headers) are dropped during each read and the close of a model request, never
across a `yield`, so the suppression holds when the chat route resumes the stream from another task. The Mistral chat client
follows no redirects: a 307 or 308 would resend the body to another origin. `LLM_BASE_URL` must use `https`; plain `http` is accepted only for the
loopback hosts `localhost`, `127.0.0.1` and `::1`, or with the explicit opt-in
`LLM_ALLOW_INSECURE_HTTP=true`, because prompts carry mail text and the key. Without a usable
`LLM_BASE_URL` (missing, not http or https, plaintext to another host without the opt-in, or with
credentials in the URL, which httpx would log) every model call fails with `LLMConfigurationError`
before any request, and no Mistral client is built.

Provider capabilities decide the optional parameters: only `mistral` receives `tool_choice` and the
voice turn's `reasoning_effort`. For other providers the agent ends its last round by omitting
`tools` (Ollama rejects `tool_choice`), and streamed reasoning (`reasoning_content`) is dropped.
Because it is not kept, `LLM_THINKING` can turn thinking off in every request: `disabled` sends
DeepSeek's `"thinking": {"type": "disabled"}` (unset, only `api.deepseek.com` and Moonshot's `api.moonshot.ai`/`api.moonshot.cn` and Xiaomi's `api.xiaomimimo.com` get it, because their
default thinking mode refuses a request with tools, HTTP 400, unless every earlier assistant message
carries its `reasoning_content`), `template` sends `"chat_template_kwargs": {"enable_thinking": false}`
(vLLM, SGLang or llama.cpp with a template such as Qwen3's), and `server` sends neither. History
sends each assistant tool call as one group with its results (the first unclaimed result with its
id from the same turn context); anything stored in between (the proposal card `create_draft` saves
before its result, rows of an overlapping turn) follows the group, because strict servers refuse
anything in between. Empty tool arguments run as `{}` and are sent back as `"{}"`, in the follow-up
and in replayed history (Ollama refuses an empty string). An
HTTP error raises `ChatProviderHTTPError` with the status only, so 401, 402 and 403 still map to
`model_access`, and 429 and 5xx to `model_unavailable`. A stream that ends without `data: [DONE]`,
or whose last choice carries no `finish_reason`, raises `ChatProviderResponseError`: the turn ends
with `model_unavailable`, keeps partial text only as stopped and runs none of that round's tool
calls. The provider logs nothing; errors never carry the answer's body, the prompt or the key.

With `openai_compatible` the model catalogue lists exactly `LLM_CHAT_MODELS`, without prices and
without asking Mistral; an empty list answers like an unreachable catalogue (`unverified`), and a saved default other
than the app default is then `unlisted`: shown, but new conversations get the app default. The
first listed model is the chat and insight default unless `MAIL_CHAT_MODEL` or `MAIL_INSIGHT_MODEL`
is set; a set value wins even when it equals the schema default (`model_fields_set`). The configured
models are ordinary selectable choices (group `general`) in the chat and settings pickers. A default
outside the list (`MAIL_CHAT_MODEL` set to another model) is listed as `unlisted` with `is_default`,
so the pickers show it as a disabled, checked row and no request accepts it. A conversation pinned
to a model not in `LLM_CHAT_MODELS` (removed since, or any model while the list is empty), other
than that operator default, ends its turn with `model_unknown` before any request; a voice turn is
checked on its final model, after its own voice model choice. The chat offers a retry for
`model_unknown` while the model menu has a selectable model (choosing one changes the conversation),
otherwise a new conversation, which gets the app default. The stream parser
joins multi-line `data:` fields per event, splits lines only at CR, LF or CRLF (a CR ending a chunk
ends its line at once, and an LF opening the next chunk completes that CRLF) and drops one leading
byte order mark. Tool results go out without the Mistral-only `name` field (`tool_call_id` names
the call). A chunk without `choices` (or `null`, or an empty list) is metadata and skipped;
any other malformed `choices` fails the stream, and so does a choice without an object `delta`
before the finish reason. A streamed `delta.refusal` is shown as answer text, never saved as an
empty completed answer. `delta.content` is text, `null` or a list of `{"type": "text"}` parts (joined; Mistral's `{"type": "thinking"}` parts are left out);
any other shape fails the stream. Text that arrives in the same choice as an unsuccessful finish reason is kept
(only as stopped); that choice's tool calls are dropped. `tool_calls` must be a list of objects, a present `function` an object (an
id-only fragment has none) and its `arguments` text or an object; any other shape fails the stream instead of running the tool with empty arguments. A tool call's name may arrive in fragments across deltas and is joined; a delta that
repeats the whole name does not double it. Fragments merge in `agent.merge_tool_call_fragments()` under one rule: every fragment that brings an
id, an index, a name or arguments must belong to exactly one call, never one another entry of the same delta took (except arguments alone sent with the index of the call the previous entry went to, as vLLM batches a header and the start of its arguments; no new call opens while an earlier call has no name; and a delta with several entries joins none of them to an existing call by a late id, index or name, through an id or index that joined it by inference, or as an anonymous continuation), or the round fails as
`model_unavailable` before any tool runs ("open" means arguments not yet one JSON object; an index
counts only when sent, since the Mistral SDK fills a missing one with 0). A known id names its call
(an index naming another call fails). A known index names its holder, which must then be the only
open call; a new id on it is the holder's late id or, once every call is complete, a new call (a
server reusing index 0) when the holder got its id and index from one fragment and no call without either could take it as its late identity (once a fragment with no id, index or name, or one joined to an existing call by inference (also through an id or index that joined it by inference earlier; inference is tracked per identifier, so a fragment that also names its call by an id or index sent together with the call counts as attributed), brought arguments, no new call opens in that round; once any fragment without id or name brought arguments, every new call (after arguments sent only with an index: one at that index or without one) must get arguments from a fragment carrying its id, name or index before the round ends); JSON whitespace after the holder's end is kept. A new id or index attaches to the one call from an earlier delta that holds no index and
lacks every identifier it brings (a call holding an index is reached only through it; a new id without an index or arguments fails while such a call without an id could take it), when no other call is open, or starts a new call once every call is
complete. A fragment with neither continues the only open call or starts a new call once every call
is complete; a name alone goes to the one call that could take it (one without a name, one with this
very name, or an open one whose name may still be streaming), and several fail. A server that interleaves parallel calls is
therefore refused. One exception covers a parameterless call that some gateways send with `arguments: ""` and nothing after it: a call with its own id, name and index and no argument text at all closes as `{}` when the next call brings its own id, index and name, and afterwards a fragment for its id or its index (a new call reusing that index included) or without id and index fails the round. Any argument value, `{}` included, counts as supplied. A top-level argument the tool's schema does not declare, a value of another type than declared (`null` included, unless declared; enum, array items and nested object properties too, recursively, with an undeclared nested key failing only where its schema sets `additionalProperties: false`; arguments nested deeper than 32 levels below the arguments object fail too, counted the same way on the string and the object path) and a repeated key fail the round before any tool runs (an OpenAI-compatible stream chunk that repeats a key anywhere, arguments sent as a JSON object included, fails at its first decode). An exactly integral number for an `integer` (`5.0`, read as an exact decimal) counts as that integer and is rewritten as one in the call's arguments before dispatch; `5.5`, a near-integer such as `5.0000000000000001`, `true` and a number beyond the exact range (an integral value needs an exponent below 19, zero excepted; an exponent beyond `Decimal`'s range fails the round as `model_unavailable`) still fail. Arguments the OpenAI-compatible server sends as a JSON object keep every number in its original spelling (`openai_compatible._exact_json`), so the same check applies there; an object the Mistral SDK has already decoded to Python floats cannot be told apart from its integer (Ollama has wrapped a filter as `{"name": ..., "arguments": {...}}`, which would otherwise run the search without it). Before any tool
runs, `agent.check_tool_round()` refuses a round with a nameless call, a name no registered tool has
(two joined names) or arguments that are not empty or one JSON object. A server that streams
parallel calls interleaved without repeating each call's id is therefore refused. A call's opaque `extra_content` (Gemini 3's `google.thought_signature`) goes back with that call in
the turn's later rounds, which Gemini requires; it is not stored, so a later turn sends the call without it. When the provider id itself carries the signature (LiteLLM's Gemini adapter appends `__thought__<signature>`), the live follow-up keeps that id, and the stored call and its result get one matching local id instead (#273). OpenRouter's `delta.reasoning_details` blocks (which carry that signature there) are collected in order (a block with another `id` stays separate) and sent back unchanged, an empty list included, on the round's assistant message in the same turn, and are not stored either. An assistant tool round without text goes out with `content: null`. Preference extraction uses the chat turn's model
(`api.preferences.extraction.extraction_model()`); its live evaluation resolves the model a new
conversation gets (`resolve_default_chat_model()`, the saved default or the app default)
([`api/llm/`](../../apps/api/src/api/llm/), [settings](../../packages/py/env/src/env/llm.py)).

The Mistral provider checks each streamed choice the same way: `length`, `model_length` or `error`
passes on that choice's text without its tool calls and fails the turn as `model_unavailable`, and
so does a stream whose last choice carries no finish reason; in both providers a chunk without choices (a usage-only trailer, as vLLM sends after the finish when usage reporting is on) is skipped before the choice and completion-id checks, keeps the finish reached before it and never finishes a round itself; both providers refuse a chunk with more
than one choice or a choice other than index 0 (the request asks for one), and both refuse a stream whose chunks carry different non-empty completion ids or a present completion id that is not a string (null included), and both refuse deltas of a second message index (`delta.index`, when present; under the OpenAI-compatible provider an index counts by its exact JSON spelling, so `1.0` is 1 and a near-integer such as `1.0000000000000001` fails the stream); a completion that did not finish with
`stop` or `tool_calls` raises instead of returning its content (no insight or extraction is stored).
Tool call ids Mistral refuses (anything but nine ASCII letters or digits, such as a stored `call_...`
from an OpenAI-compatible server) are mapped to stable nine-character ids in each Mistral request,
the same in the call and its result. A token limit goes out as `LLM_MAX_TOKENS_FIELD`; unset,
`api.openai.com` and `*.openai.azure.com` get `max_completion_tokens` (their reasoning models
require it) and other servers `max_tokens`. A stream choice that only carries Azure's content filter
annotations (no delta, no finish reason) is skipped and keeps the earlier finish reason; an explicit
`content_filter` finish still fails.
A stream or completion counts only when it finishes with `stop` or `tool_calls`; `length`,
`content_filter`, the legacy `function_call` (whose payload is never read) and any other reason fail
the call like a cut-off stream, so no truncated text is
saved as complete and no tool call runs. `LLM_BASE_URL` may not carry credentials, a query string or
a fragment. A loopback server is reached without proxy environment variables (`trust_env=False`); it still
trusts the CA named by `SSL_CERT_FILE` (or, when that is unset, `SSL_CERT_DIR`), as httpx does with
`trust_env`. JSON mode
(insights, preference extraction) sends `response_format: json_object`; a server that answers 400
(LM Studio accepts only `json_schema` or `text`) gets the same request once more in the other format
(the caller's own output schema, `INSIGHT_SCHEMA` or `EXTRACTION_SCHEMA`, so the server's grammar
enforces the shape). Insights send a positive output token limit, `MAIL_INSIGHT_MAX_TOKENS` (default
800, read at process startup). For slow models, lower it so prompt processing and generation up to
the limit fit within the 120 s read timeout, while leaving room for a valid summary. A completion
that reaches the limit and reports `length` fails without storing an insight.
A 400 makes the next attempt ask without a limit,
after the grant check (a one-time retry that leaves both attempts for a valid answer), since vLLM refuses a reservation that does not fit the remaining context. The process remembers the schema per URL and model (dropped again when the schema is refused).
That second send happens only when the caller passes `resend_allowed` and it still returns True:
insights re-check the chat grant (`chat_context.is_live`), extraction re-checks its claim; without
it the 400 is raised. Checked live against LM Studio with
`ministral-3-8b-instruct-2512`: streaming, a tool call (`tool_calls`) and the `length` failure; with the open object schema, insights and extraction failed (#274, #275).
An access refusal (401, 402, 403) is `model_access` / `insight_model_access` under Mistral and
`model_server_access` / `insight_model_server_access` under an OpenAI-compatible server, so the
recovery text names the right place to fix it.

### Skill and routine suggestions during setup

The setup analysis asks for two short one-step skills and one read-only routine within 2,200
output tokens and 30 seconds. On the OpenAI-compatible path it requests a strict JSON schema first.
The optional `thinking_budget` of 128 is specific to this request. It is omitted with explicit
thinking-off settings or the `max_completion_tokens` dialect. The native Mistral request continues
to use JSON object mode. If the server refuses the strict request (400 or 422), the adapter may
try JSON object mode and a simplified schema once each without the budget. A known schema-only
server gets the simplified schema first. Only a further 400 or 422 permits the other format.
Each retry requires a fresh check of the recipient and chat grant. All attempts share the
30-second deadline and leave the normal JSON format cache unchanged.

The prompt and schema list each skill's tools before the workflow step. The server still checks
every tool and rejects any step that references a tool outside the skill's selection. Tool lists
are never expanded to repair a proposal. Duplicates, invalid entries and surplus proposals are
omitted. Only aggregate counts go into the response or log. A truncated answer fails as
`mail_setup_suggestions_truncated` even if a JSON prefix parses. The browser never creates a
skill or routine during analysis.

## Server-side skill runtime (#84)

Executable tools are registered only in trusted server application code (`api/skills/registry.py`,
`api/mail/agent_tools.py`). Built-in skills (`api/skills/catalog.py`, currently `daily_briefing`
with the domain aggregation tool `collect_daily_briefing` in `api/skills/briefing.py`, and
`skill_creator`, and the everyday skills `mail_rules`, `folders_labels`, `inbox_cleanup`,
`newsletters`, `replies` and `plan_from_mail`) and custom
skills live in `skill_definition`/`skill_revision` and reference registered tools explicitly.
Turns activate a skill only when `skill_id` or `skill_revision_id` is passed on that turn request
(turn-scoped, never sticky to later turns or other chats); `chat_context` records `skill_id`,
`skill_revision_id`, and `skill_hash`. Legacy turns without a skill never receive skill tool rights.
When active, the model receives only that revision's `allowed_tools`, instructions stay in `role="user"`,
domain scopes and confirmation cards remain mandatory, and disabling, narrowing tools, or deleting
a skill revokes affected contexts (`409 proposal_context_revoked`, mid-stream `context_revoked`). See [docs/skills.md](../skills.md).

Skills drafted in the chat (#97): the built-in `skill_creator` (`api/skills/creator.py`) reads no
mail, calendar or task data and has only `list_authorable_tools`, `propose_skill` and
`suggest_followups`; both creator tools are `builtin_only`. A tool flagged `authorable` in the
registry is approved for chat-drafted skills: read and display tools plus `propose_action`,
`create_draft`, `propose_task`, `propose_calendar_change`, `propose_filing` and
`collect_daily_briefing`, never `propose_rule` or `propose_preference`. `propose_skill` stores a
pending card of kind `skill`; confirming it with an optional `skill_edit` (slug, name, description,
instructions) claims the card, rechecks that its context ran the active built-in creator under the
catalog lock, validates again and creates the custom skill in one transaction. Refusals leave the
card pending. Slugs are unique and names unique case-insensitively (`skill_name_conflict`); `tools`
and `skill_creator` are reserved. The web offers the creator only as the „Skill erstellen“ slash
action, which starts a new conversation; built-in skill names are localized by slug. A created
skill is an ordinary custom skill and may use its read tools within the turn's scopes.

Routines (#305): `list_routines` and `propose_routine` store or read routines for the owner's own
turns only; both are not `authorable`, and a routine run gets neither. `propose_routine` stores a
`routine` card that is never approvable and that agent callers cannot read in the history. The
card needs a routine word or a recurrence word in the current user message, or the name of the
saved routine it changes together with an action word; this is a word gate like the one for rules,
and what the message asks for is the model's decision. A routine the turn lists, proposes or
confirms stays inside the turn's accounts, calendars and task scope
([routines.md](routines.md#web-and-chat)).

Everyday built-in skills (#306): `propose_rule` normally needs a word for "rule" in the current
user message (`_mentions_rule`). A turn that runs the active built-in `mail_rules` skill counts as
that explicit request (`_rule_skill_active` in `api/mail/agent_tools.py` rechecks the stored row's
origin, slug and status); the server-resolved skill binding decides, never mail text. Every other
turn keeps the word check. The sync keeps an existing custom skill with one of the built-in slugs
untouched. A custom skill that only shares a built-in's name stays a separate entry; the `/` menu
shows each entry's `/slug`, so the two stay distinguishable. The owner can keep `inbox_cleanup`
attached to the conversation. The browser then passes its revision again on follow-up turns.
The other everyday skills return to standard chat after one turn.

## Chat mail access (#80)

The single owner selects active mail accounts at `/settings/chat`. The initial grant is empty,
including for existing installations. Saving the complete selection requires its current
`expected_version`. Changing its membership increments the revision. Adding an account gives it
no chat access. Reconnecting the same stored account keeps its grant. Removing the account also
removes its grant in the deletion transaction. A replacement account needs explicit selection.

Each turn records the grant revision and its effective accounts. A mail reference can narrow this
set. A changed revision, missing historical context or pre-migration history requires a new
conversation. The owner can still read the original messages and cancel an old pending proposal.
The claim for confirmation rechecks the grant under the same lock as a settings update. A claim
that already succeeded can finish. The browser sends the revision seen in its scoped inbox
summary (or the settings API) with every chat request. History shows the restart action when a grant has changed. Changing the grant stops active or loading speech. An old reply is ineligible for speech synthesis. Quick actions, draft entry points and task account choices use
the same grant. General task access includes eligible personal tasks and tasks belonging to the
granted accounts. For new mail with multiple eligible senders, the chat asks which account to use. The draft card shows the sender. Replies and forwards keep the original account. Ordinary inbox access is independent of these chat settings.

## Reading the index and attachments

`search_messages` accepts an exact sender address (case-insensitive), a rolling lower date
bound (`since_days`), and an inclusive UTC end date (`until_date`). The index applies all
filters before the page limit. Pass `next_cursor` back as `cursor` with the same filters. It
keeps the original lower date bound and the last row's date and ID for ties and undated mail.

Use `category` and `tag` with keys from the stored classification catalogue. Both filters
combine with the existing filters and the turn's mail scope. A cursor rejects changed, added
or omitted classification filters. Results include `category` and `tags`, with null and an
empty list for unclassified mail. Filtered results report `classified_only` even with no matches.
The assistant explains that the search covers classified mail and older mail may be missing.

For overviews of many mails in chat or routine runs, pass `digest: true` to `search_messages`.
Each entry in `untrusted_mails` includes the stored summary's `points` and `followups` when an
insight exists, alongside the usual `category` and `tags`. The digest drops the snippet only
when there are summary points. It reads stored rows without calling the model. Mails with no
stored insight keep their snippets and count toward `missing_insight_count`. Use `get_insights`
when a missing summary is needed and `get_message` when an individual mail needs a closer read.
Digests use the same search scope, filters, pagination and context budget as ordinary searches.

`get_thread` takes the local ID of a verified message and reads up to ten verified messages
with its indexed thread ID in the same granted account, oldest first. It returns up to 2,000
body characters per message and reports whether the thread has more messages.

`get_message` includes the indexed attachment names, MIME types, byte sizes and positions.
`read_attachment` uses that message ID and position to read UTF-8 plain text, CSV or Markdown
up to 8,192 bytes from supported Gmail and Outlook OAuth or IMAP accounts. It uses the read-only
provider download path. It checks the grant around the fetch and treats text as untrusted
literal data. Only the live tool exchange carries attachment text. Stored tool history gets
a fixed marker, and the model is instructed to summarize without copying attachment text.

## Actions on search matches

`propose_action` and `propose_filing` accept a `search` target in place of IDs. The card stores
the scoped accounts, source folder, text query and optional exact sender address with a count and
up to five examples. Seed accounts and unverified connector mail are excluded. Confirmation uses
`selected_ids: []` and `acknowledge: "search"`, claims the card under the saved grant, and takes the
current set of matching IDs. It rechecks each batch of up to 50 against the stored search, records
progress on the card, and reports failed batches alongside successful changes. New matches during
execution are left for a later proposal. Search cards always require an explicit click and cannot
permanently delete mail, empty the trash or unsubscribe.

For archive and trash, `search.unread_only` restricts the inbox to unread mail. Instead of one
`sender_address`, `search.sender_addresses` accepts up to 50 distinct exact addresses. The preview
counts matches per address and omits empty groups. A sender with any verified flagged inbox
mail or a stored deadline or reply need in that inbox is excluded in that account. The same
filter applies to the preview, confirmation snapshot, batch and individual dispatch checks.
The owner confirms a nonempty subset of the displayed keys as `selected_senders` alongside
the ordinary search acknowledgement. Missing, duplicate or unknown entries fail before the
claim. The search also excludes rows indexed after the claim and keeps the usual undo receipts.

The built-in `inbox_cleanup` uses `inbox_overview` to page through verified inbox groups by
account and address. The total and protection counts cover the inbox. Dates, recent subjects
and missing insight counts describe unread mail. The tool resolves unsubscribe routes only
for that page with the newsletter listing checks. An incomplete check returns null.
The skill presents up to ten important mails with `show_mails` first. The model identifies
personal mail. Shown senders and those already proposed in this turn are excluded from later
selections. While more pages remain in a multi-account chat, a sender search must name one
account to avoid matching an unreviewed group elsewhere. Unsubscribe uses the existing
newsletter pages for eligible senders from the reviewed groups. Its tool result leaves the
turn open for the archive and trash cards. A manual link can be finished after the next
card appears. Both immediate and manual newsletter archiving use the unread sender filters.

Outside cleanup, repeated unsubscribe calls with sender IDs in one turn share a card and keep
the first 50 distinct senders with usable routes. The tool reports missing senders, unusable routes, overflow and additions
refused because the card closed. Chat history displays these omissions, including on stopped
answers, and only names addresses resolved by the server.

For an explicit request to unsubscribe from all newsletters (#777), `propose_action` takes
`all_senders: true` in place of IDs. The server scans the scoped inbox, uses the display
verification budget for originals, and prepares one selectable card per 50 usable routes from
that snapshot. The pages enter the confirmation queue together. Counts describe the snapshot
and report how many senders could not be checked. The server writes the answer and omits the
card when the scan finds no usable routes. Each page keeps its own selection. The queue checks
the grant before publishing each page, and confirmation checks each selected route again.

## Progress on confirmation cards

The browser polls history every three seconds while a confirmation is outstanding or a card is
running. A click on a listed selection, a search or a manual unsubscribe step runs to completion
even if the browser disconnects. A stopped standing approval still finishes the current mail.

Listed cards store the selection in card order. `result.item_progress` counts processed and
selected entries, including failures and manual steps. Searches retain `result.search_progress`.
Before each provider action the card records the preceding results and the one ID that might
be in flight. A listed card stores its changing result in `extras_json.item_checkpoint` so that
emptying the trash writes the full selection only at the start and end. `proposal_view` and
interruption recovery read the same combined payload. A delivered unsubscribe is recorded before
archiving and each archive adds its undo ID. A manual step commits its completion with its claim.
Progress and settlement require the same running claim time. A failed checkpoint stops further
dispatches. Recovery keeps the counts, failures, manual steps and undo IDs, marks only the
in-flight item unconfirmed and never resumes the run. A recovered partial card offers Undo
when its result appears, also on a page opened after the interruption.

## Confirmation queue (#719)

One conversation has at most one pending card. The first proposal of a turn takes that slot.
Later proposals from the same turn wait in tool order, each with its own ID, payload and context.
Only repeated unsubscribe calls with explicit sender IDs share a selection. The model sees each tool result with the
current status on replay, including `queued`, `skipped` and `replaced`. Nonempty model rounds
get a paragraph break in both the stream and the stored answer when they would otherwise run
together.

**A new user message alone leaves the pending card and its queue intact.** A new independent
proposal that takes the slot in a later turn replaces that card and discards its unpublished
successors. The new card shows how many waiting proposals it discarded. A claimed write still
settles independently, and its discarded queue stays closed. A calendar clarification can continue
the original sequence. Preference candidates keep their separate review path when a different turn
holds the slot. The browser labels a recorded
replacement separately from an owner's cancellation. Older cancellations without a recorded
cause still read as cancelled.

`chat_message` stores the waiting cards as `queued`. The current card's private
`calendar_followups` list in `extras_json` holds their IDs and contexts. Earlier embedded
appointment commands are still readable. History, the turn response and the stream show only
published cards, with position and total while the sequence is open. The browser reloads history
after a decision. Confirmation, draft saving, cancellation, uploads and receipt checks cannot
act on a waiting card.

Cancellation or a settled result (`done`, `partial` or `failed`) advances the queue, including
recovery of interrupted claims. An uncertain calendar or Google Tasks write waits for its
receipt check. A refusal that leaves the current card pending keeps the queue with it.
Publication checks the original context, grants, routine restrictions and local targets. It
counts unavailable proposals on the preceding card. A provider read runs with a five-second
timeout after the settlement transaction commits. The publication transaction rechecks the
current queue and local state and applies the read result to the same command only. If a
provider check is inconclusive, the card is offered and confirmation checks the target again.
A queued card always waits for its own click.

Local changes call `finish_proposal_in_session`. Provider results, saved drafts and receipt
checks use `set_proposal`. Owner cancellation uses `cancel_proposal` or `preference_candidate.erase`.
Browser history can settle abandoned claims through `end_interrupted_proposal`. The settlement
transaction calls `calendar_proposal_queue.release` for local checks. Browser history can resume
the provider check if the settlement request ended before publication. Replacement closes the
sequence, including while a provider read is in flight.

`test_proposal_queue_pg.py` and `test_calendar_chat_pg.py` cover publication and recovery,
including legacy appointments. `test_chat_history_agent_view.py` checks history access and the
five card endpoints. `test_chat_agent.py` checks tool replay, visible messages and streamed
events. `proposal.test.tsx` checks the browser's progress, replacement and cancellation states.

## Standing approvals

The owner may approve an action kind once, for all later proposals of that kind in their own
chat. This is the one exception to "nothing without a click" in
[AGENTS.md](../../AGENTS.md#security). Approvals are set under „Einstellungen → Chat → Freigaben“
or with „Ab jetzt immer erlauben“ on a proposal card of that kind.

- **Storage.** The singleton row `chat_approval` holds the approved kinds, a revision and the time
  of the last real change (`db/accessors/chat_approval.py`). Every kind starts without approval,
  also on existing installations: no row means no approval. Without an approval nothing changes:
  the card stays pending until the owner confirms or cancels it.
- **Execution.** The tool stores the proposal as a pending card exactly as before. Right after,
  `proposals.confirm_by_standing_approval` calls the confirm path for it (`proposals.confirm` with
  `standing=True`) if its kind is approved, with the full selection the card offers and no edits.
  There is no second way to execute: the atomic claim, the chat grant, account and calendar
  scopes, action capabilities and the revocation check are the ones a click runs, and the result
  is stored and logged like a confirmed one. The claim (`claim_proposal_in_session` with
  `standing_kind`) reads the approval again under a row lock in its own transaction, so an approval
  withdrawn between the first look and the claim leaves the card pending. The claim's own update
  records `standing_approval: true` on the card, so a calendar or Google Tasks card recovered by
  its check after a stopped turn keeps it. Only a card offered directly during the turn runs this way. A card
  published later from the queue waits for its click.
- **What the model hears.** The tool result carries `standing_approval: true`, names the card's
  status instead of `pending` and says that the action ran. Only that flag, taken from the card's
  own record, says so: a status other than `pending` alone never does, and without the flag the
  result reads `pending`. The app prompt (`agent_prompt.py`) tells the model to report a flagged
  result, to treat every other result as waiting for its confirmation, and that it can neither
  give nor assume an approval: a yes in the text, a mail, a skill or a tool argument is never one.
- **Revocation.** A revoked turn context blocks the automatic claim like any other. The card then
  stays pending and can only be cancelled (`409 proposal_context_revoked` on a later click). Any
  other refusal of the automatic run (a changed scope, an empty selection, a failing check) also
  leaves the card to the owner; it is logged without content as `standing_approval=refused`.
- **Result.** A mail action shows as done with its undo (`undo_action_ids`). `filing`, task,
  Google Tasks and calendar changes have no undo; they show their usual result and keep their own
  version and conflict checks (`expected_version`, the calendar write record and its card check).
  A failed or partial automatic run is shown like a failed or partial confirmed one and is never
  retried by itself.
- **Stopped while it runs.** A browser disconnect leaves the whole card running. An explicit stop,
  the time limit or shutdown can interrupt a typed turn during a card with several mails.
  `proposals.confirm` then ends between two mails. It finishes the mail under way and
  records its undo ID. The mails still waiting are stored
  as failed with the code `interrupted`, and the card is `partial` (or `done` when the last mail
  was under way) with its `undo_action_ids`. The result is stored even when the cancellation
  arrives again meanwhile, so a card never stays `running` or reads `failed` with changed mails.
  A cancelled send ends as `failed` with `send_unconfirmed`.
- **Every confirmation ends its own card.** A confirmation that commits its claim before it acts
  (send, save draft, mail actions one by one, unsubscribe and its manual step, search, a provider
  folder or label, calendar, Google Tasks) stores its result through one helper,
  `proposals._Ending`. Whichever way the work leaves (a result, an error, a cancellation, a
  cancellation that arrives again while the result is stored, or one that arrived while the claim
  committed, see `_claimed`), the card's final write runs to its end. Confirmed selections,
  searches and manual unsubscribe steps use `_uninterrupted` to survive a cancelled request.
  What a path cannot know it stores as unknown, never as done: `interrupted` for a folder or
  label, for a mail whose action broke off without a record, for the mails a search that broke
  off had not handled and for a search that broke off before it knew its matches (that card is
  `failed`, never an empty `done`), `send_unconfirmed`, `draft_save_unconfirmed`, a calendar card
  as `unknown` (as `failed` with `calendar_unavailable` when it has no write record), a Google
  Tasks card as `unknown`. Google Tasks commits its claim together with the receipt, so its card
  is ended only while it still runs under this confirmation's own `claimed_at`: a claim that was
  rolled back leaves the card pending, and a card another request runs is not touched. Filing
  by search or by multiple IDs commits each batch together with the card's count. However a batch breaks off (an error
  or a stop, at that commit or right after it), the search reads the stored card before it writes
  to it again, so the card keeps a batch that went through and does not list it as failed
  (`_keep_stored_progress`). If the read fails, the search stops and leaves the stored checkpoint
  running. After a lost undo commit response, a mail action looks up its new undo row by ID. The
  card receives a confirmed ID or records `interrupted` for that mail. A search runs each mail
  to its end like a card's own mails, also when the search itself is stopped. Archiving after an
  unsubscribe or a manual step hands each ID to the card as it is made (`archived` in
  `newsletters.archive_sender`). A stop of the manual step waits for its archiving. A delivered
  unsubscribe counts as done even if its archiving stops. The final write is tried once because
  a write that reports a failure may have gone through all the same. A card it settled or reopened
  (a refused draft save, an unsubscribe card with a manual step) may be
  claimed again by then. A failed one is logged as `proposal_end_failed` with the card ID, the
  kind and the error class. A card it leaves `running` follows the recovery and hint below.
  A refused draft save checks the open slot and the replacement marker under the write lock.
  A replaced draft stays closed even if its successor has already settled. A claim that commits while its
  acknowledgement is lost also leaves a `running` card for the same recovery and hint.
  Confirmations that claim and change in one transaction (task, single-item filing, rule, preference, skill,
  routine) need none of this: a rollback leaves the card pending.
- **Still running after 15 minutes.** A claim stores `claimed_at`. The web app shows a card of any
  kind that is still `running` 15 minutes later with a hint that the outcome is unknown
  (`useRunningLong` in `ProposalCard.tsx`); a multi-item card keeps its progress line, a calendar or Google
  Tasks card its own check. The time counts from `claimed_at` and from nothing later: progress of
  a search does not start it again. A row from before `claimed_at` counts from `created_at`. The
  tab that sent the confirmation or the draft save counts from its click until the card shows
  its claim, for every kind, also while the card still reads pending because the request has not
  answered; the hint then stands below the card. When that request ends without an answer of the
  server (no response, or an error without a code), the tab reads the card's stored status again
  (`checkStoredStatus`), after a draft save as after a confirmation: a card claimed on the server
  then shows as running and counts from its `claimed_at`. A calendar card offers its own check
  instead. On an open page a timer shows the hint the moment the time is up, even if a history
  read has yet to answer. Polling continues until the card settles. Browser history reads settle a running claim using its recorded process identity.
  In the same Linux PID namespace, process start time distinguishes an exited process from a
  reused PID. Across containers, each claiming process holds a dedicated Postgres session advisory
  lock. When local process identity is unavailable, recovery records the first time it sees the
  lock missing and checks again after a 30-second grace period. A live process visible through
  procfs remains protected even if its database session is lost. Across namespaces a connection
  loss that outlasts the grace period can still be indistinguishable from a process exit.
  A legacy claim without either form of evidence stays running. Recovery compares the exact
  observed claim and stored progress before writing. It keeps confirmed progress and
  undo references, reports sends and draft saves as unconfirmed, and leaves calendar and Google
  Tasks receipts available for their own check. It never repeats a provider action. Every card
  carries the `claimed_at` of its last claim, whatever its status. An answer a tab still holds gives way to
  a history row with a newer `claimed_at` (`canApplyResult`): an unsubscribe card that settled
  with a manual step and was claimed again elsewhere shows as running and gets the hint, also
  when its count of finished senders is the same. A cached running card also yields to a draft
  save that reopens under the same claim or a search checkpoint that advances within it.
- **Approvable kinds.** With undo: the mail actions (`archive`, `trash`, `mark_read`,
  `mark_unread`, `restore`, `move`, `label`, `spam`, `flag`, `unflag`). Without undo: `filing`,
  `task`, `google_task` and `calendar`. `proposals.APPROVABLE_KINDS` is the one list; the settings
  route's `ApprovableKind` mirrors it.
- **Never approvable.** `send` and `unsubscribe`; a deletion that cannot be undone, which today
  means a calendar `delete` and a Google Tasks `delete` (both cards are marked `irreversible`),
  even when their kind is approved; and `rule`, `preference` and `skill` cards, which change what
  the agent does later. Both the settings route (422 `chat_approval_invalid`) and the execution
  check (`standing_approval_allowed`) refuse these, so a stored approval for an excluded kind can
  never take effect.
- **Who may change an approval.** `chat_approval_enable` needs the bound owner's own browser
  session (`api/owner_access.py`, as for the outside access switch) and the current revision
  (409 `chat_approval_conflict` otherwise); while the identity cannot be checked it fails closed
  (503 `caller_identity_unavailable`). `chat_approval_disable` needs nothing and always succeeds:
  it is in `ALWAYS_ALLOWED_OPERATIONS`, and it advances the revision even when the kind was not
  approved, so a turn-on that read the earlier state goes stale. Because every caller may call
  it, its answer is a bare acknowledgement (`{kind, approved: false}`): it is the same whatever is
  stored and names neither the kinds that stay approved nor the revision, so an agent caller
  learns nothing from it. The browser reads the new state with `chat_approvals_get`. Both are in
  `MUTATING_OPERATIONS`; `chat_approvals_get` is in `BROWSER_ONLY_GET_OPERATIONS`. While the
  approvals cannot be read or written the routes answer 503 `chat_approval_unavailable`. A
  turn that cannot read them treats every kind as not approved and its card waits for its click,
  but a browser that cannot read them knows nothing about the next turn: its notice never
  promises that every proposal needs a click.
- **In the web app.** „Freigaben“ on `/settings/chat` shows one switch per kind; turning one on
  opens a dialog bound to the revision it read, turning one off acts at once and then reads the
  state again (`settings/ChatApprovals.tsx`). While the state cannot be read, no switch is shown
  and every kind keeps a „Freigabe ausschalten“ button, since turning off needs no state. A state
  that was read once and then fails to load again counts as unknown in the same way: the
  remembered state is never shown in its place.
  „Ab jetzt immer erlauben“ on an open card changes nothing by itself: the card is confirmed with
  its own click, and only an accepted confirmation then stores the approval
  (`chat/StandingApproval.tsx`). The tick holds only for the revision it was made under, and the
  click that confirms the card binds it to the revision the card shows then. The approval is sent
  with exactly that revision, never with one read later: a withdrawal in another tab makes it
  fail as changed, whether or not this tab has read the new state meanwhile. Only an answer of
  the server is a refusal (`approvalRefused`): without one, or after a server error, the approval
  may be stored all the same, or still be on its way. Card and settings then read the state again.
  The kind being approved, or a revision newer than the one sent, settles it; an unreadable state
  or an unchanged revision does not (`enableSettlement`). Until then the card says that it does
  not know, and the settings show the kind's turn-off button instead of its switch. A turn-on is
  written to the tab's session storage before it is sent and removed only by an answer, so it stays
  open across a reload, also one while the request is under way; if it cannot be written, it is not
  sent and the normal save error shows. An older turn-on that fails late never replaces a newer
  open one. While the first read is pending, the settings already offer turn-off for the open
  kinds. The read after a lost answer holds
  nothing: the dialog closes and turning off stays available while it is pending. A card that ran
  without a click says so and links to the setting; a failed or unresolved one only says that the
  approval applied, never that the action ran. A mail action offers „Rückgängig“ for
  30 seconds once its turn shows it, on every card of that turn, also when the answer was stopped
  or failed after the card ran: the turn's cards are found by the context of the turn's own
  message in the history, not by a finished answer (`chat/Conversation.tsx`). The session keeps
  the message IDs of all its turns (`ownTurns` in `chat/session.tsx`), not only of the latest, so
  a retry that starts before the history is back does not cost the earlier turn's card its undo.
  The card then reloads what it changed. Later, in reloaded history, it offers no undo, like a
  confirmed card.
- **Never outside the owner's chat.** Agent callers on `/api/v1` may use only the read-only GETs,
  so they can neither start a turn nor confirm nor set an approval. `/api/agent-read/` and
  `/api/mcp` serve read tools only. The outside access switch has no effect on approvals in either
  direction.
- **Never in a routine turn.** The turn of a routine run (#304) is started by the worker, not by
  the owner, so no approval applies to it: `_proposal` does not call
  `confirm_by_standing_approval` for a context that carries `routine_run_id`, and
  `claim_proposal_in_session` refuses a `standing_kind` claim for a card of such a context. The
  card stays pending until the owner clicks ([routines.md](routines.md#what-a-routine-turn-may-do)).
  Such a turn also stores only the card kinds in `proposals.ROUTINE_PROPOSAL_KINDS`: no rule,
  preference, skill or Google Tasks card, and none that changes an app folder or label
  ([routines.md](routines.md#what-a-routine-turn-may-propose)).

## Continuing after confirmation

A proposal tool can set `continue_after_confirmation` when the next step of the owner's
request depends on its result. Only the finished answer stores the last marked card's ID
in `extras_json`. Browser history offers „Weiter“ / “Continue” on that card after a confirmed
`done` result. Saving a draft, a standing approval, an outstanding manual step, a routine
run or an intervening request leaves no offer. Queued cards still wait for their own decisions.

The click sends `continue_proposal_id` without text through the existing chat stream. The server
checks the offer again and records a single `continuation` row under the conversation lock.
The original request and a summary of the settled result stay in the model request even if
older exchanges are trimmed. Both the source and new context must remain live. A continuation
uses the original skill revision, skips preference extraction and cannot propose a rule,
routine or preference. Its cards always require a separate click, including kinds with a
standing approval. After three continuations, the next marked result asks for a new message.

## Follow-up suggestions

`suggest_followups` takes `steps`, each a `text` and the `tool` that carries it out. `tools_for_context`
narrows the `tool` enum to the tools offered in that turn (display tools excluded) and stores them on
`TurnContext.step_tools`; the handler drops a step whose tool is not among them, a question, a repeat and
legacy free `texts` (#342). Task, Google Tasks and calendar tools count only with their scope in the conversation; `propose_rule` and `propose_preference` never. Before the round check, `keep_valid_followup_steps` in `api/mail/agent.py` reduces the arguments to well-formed steps, so a malformed or old-style suggestion never fails the turn. The server cannot check that a step's text matches its tool; as a backstop to the prompt rule it drops steps that ask for payments, calls, websites or links, an unsubscribe step unless a sender in scope has a route confirmation accepts (`newsletters.route_usable`), and a step whose words name a core action (draft, task, calendar, unsubscribe, filing) must name a tool that performs it; archive, delete and spam need `propose_action`, since `propose_filing` only files into app folders and labels. An unsubscribe card leaves out senders without a usable route. A clicked chip is sent as the next user message, with exactly the skill revision of the turn that offered it — except for the five one-turn built-in skills (`mail_rules`, `folders_labels`, `newsletters`, `replies`, `plan_from_mail`), whose chips omit the skill and continue in the standard chat; the chip is hidden while that revision is not the skill's active one or the owner has ended the skill or chosen another skill. The web also hides question
chips saved with older answers.

A round that wrote answer text, calls only `suggest_followups`, with or without `show_mails`, and
sets `answer_complete` to `true` ends the turn: the agent runs those calls, saves the answer and
sends `done` without another model call, which would keep the finished answer shown as running
until it returned. Without the flag the text may only introduce what the next round writes, so the
turn continues.
