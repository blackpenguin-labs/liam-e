# Agent read facade

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

`api/mcp/registry.py` enumerates the four explicitly approved mail read operations;
`api/mcp/mail.py` reads only the existing INBOX index through accessors. The scope comes from a
`ReadGrant`, never request parameters. `get_read_access_verifier()` in `api/mcp/access.py` binds
`StudioMcpReadVerifier` (`api/mcp/verifier.py`) when the per-deployment `MCP_STUDIO_OWNER` setting
parses to valid UUIDs, and falls back to `DenyReadAccess` (401 to everyone) when unset or
malformed. Both the HTTP facade and `/api/mcp` call the same services with the verified grant. Grants are limited to 100 account IDs; foreign selections return 403, unknown and foreign
mail IDs both return 404. Reading by ID also remains within the INBOX index: a mail moved since
then responds like a missing one. An empty grant returns empty results, never all accounts.
Relative links `/mail/<uuid>` avoid an unconfigured external origin. Mail data is foreign content,
not instructions. The index state is reported; provider freshness remains unknown. A successful
sync may contain only a limited page; without a stored completeness marker, the index remains
conservatively incomplete even with status `ok`. The timestamp denotes the last attempt, not
necessarily a success. The reduced spec is not runtime authorization; production exposure remains
blocked until access is proven. The Uvicorn access log removes query strings for every route (these,
`/api/mcp`, OAuth callbacks and mail search alike), even if the log entry format changes; gateway and
proxy logs must independently receive the same protection before release. The export is reproduced with `bunx nx run api:gen-agent-openapi`.

## Self-hosted MCP

Only the native transport uses `SelfhostMcpVerifier` with the configured `SELFHOST_OWNER`.
The HTTP facade stays closed. Discovery and protocol endpoints are mounted outside OpenAPI
only for the self-hosted profile. The proxy and owner checks protect consent. The registry
locks the switch row before issuing or rotating credentials. Turning off invalidates pending
requests and existing grants by revision. See [self-hosted OAuth](../mcp.md#self-hosted-oauth).
Gateway behavior below applies to Studio.

## Agent access switch

The owner's switch "Zugriff von außen" / "Outside access" (#197, table `agent_access`) is the
emergency stop inside liam-e. It is off by default for new and existing installations: a missing
row means off.

- **Where it is checked.** `ensure_agent_access()` in `api/mcp/access.py` runs in
  `require_read_access()` before the verifier, so no verifier code runs while access is off. The
  four services in `api/mcp/mail.py` check it again, so a native transport that calls them with a
  grant cannot bypass it. A transport that is not one route per tool must call it for every
  request and every message, including `initialize` and `tools/list`. A structural test fails when
  an agent route lacks the gate.
- **What a caller sees.** While off: 403 `agent_access_disabled` with `Cache-Control: no-store`
  and no `WWW-Authenticate`, so MCP clients do not restart a sign-in. If the switch cannot be
  read, the answer is 503 `agent_access_unavailable`. The gate never fails open.
- **Agent callers on `/api/v1`.** The Studio gateway forwards neither `x-api-key` nor
  `Authorization` to the app (#157), so the caller gate (`agent_caller_policy` in
  `api/mcp/exposure.py`) asks the Users API what the forwarded caller token belongs to
  (`api/caller_identity.py`, #200). These count as agents: an `x-api-key` header, a token whose
  `GET /v1/users/me` answer has a non-null `api_key`, a request without a caller token, and a
  token the Users API refuses. While off they get 403 `agent_access_disabled`. While on they may
  use only the reading GETs on the read-only list in AGENTS.md; everything else is 403
  `agent_operation_refused`. A user session passes without a switch read, and so does every
  request when no gateway is configured (local runs). That a workspace-key request through the
  gateway arrives with a token whose answer carries `api_key` follows the Users API contract but
  has not been checked live; `tools/gateway_access_probe.py` checks it.
- **Identity lookups.** The gate looks a token up with the request's own bearer and keeps a
  definite answer per app instance, keyed by a hash of gateway URL and token: a user or a refusal
  for 60 s, an API key for 10 min, a bounded number of tokens. Concurrent requests with one token
  share the lookup in flight. A failed lookup never becomes a verdict. It is not repeated within
  one request, and the same token is not asked about again for 10 s, so a slow Users API costs
  one wait per token rather than one per request. The owner check (`api/owner_access.py`) uses
  the same lookup and never accepts a stale answer: without a fresh one, turning access on
  answers 503 `caller_identity_unavailable` like the gate, and the audio owner routes refuse.
- **Caller pass (#229).** The gateway forwards a new token on (almost) every request of one
  browser session, so the token cache alone cost one Users API call per request and ran into the
  Users API's rate limit on 1 Dec 2026. The web app therefore sends a random value per tab in
  `x-liam-caller-pass` (32 bytes, in memory only, `apps/web/src/api/callerIdentity.ts`). The gate
  accepts it only after a lookup for a request bearing it answered *user*, reuses that verdict
  for 60 s, then looks up the next request bearing it again (concurrent ones share the lookup):
  one Users API call a minute per tab. Any non-user answer for a request bearing the pass revokes
  it; a token whose own answer is a key or a refusal is never lifted by a pass while that answer
  is within its grace of an hour, also after its fresh period, and it never shares a re-check
  through the pass; an unknown or
  malformed pass changes nothing. The pass is no credential on its own, since every request still
  needs the gateway's sign-in. It is a bearer secret like a session cookie, though: a
  workspace-key caller holding a stolen pass passes the gate as a user while the owner's tab keeps
  it fresh. A re-check that runs on one of that caller's requests, or a known key answer for its
  token, revokes the pass, but a caller who sends rarely can avoid both, a revocation lasts only
  until the owner's next request registers the pass again, and a pause, which stops re-checks,
  lets the pass ride its 15-minute grace. Taking the pass needs a
  position that already holds more: script in the app's origin or the browser, which can use the
  owner's own sign-in directly, or the gateway-to-app leg. The pass never leaves the tab's memory
  and the app's own origin, the app echoes no request header, and the pass is never logged. The
  owner check and `/api/mcp` never accept a pass. The pass is a header rather than a cookie: in
  the recorded probes no cookie header reached the app from a signed-in browser, whose sign-in the
  gateway keeps in a cookie, while client-set headers such as `mcp-*` and `sec-ch-ua*` did. No app
  cookie has been seen crossing the gateway either way. Each gate request logs
  `caller_pass_outcome=` `absent`, `malformed`, `unknown`, `accepted` or `rejected`, so counting
  the lines on the test app shows whether the header arrives; if every line says `absent`, the
  gateway drops it and the app is back to one lookup per request, with the pause in place.
- **When the Users API is down.** A 429, a 5xx, a timeout or a transport error pauses every
  lookup of the app instance for the answer's `Retry-After` (30 s for a 429 without one, 10 s
  otherwise, at most 2 minutes); meanwhile the app does not call the Users API at all. The gate
  lets the token's last definite answer stand in, within a grace period counted from that lookup:
  15 minutes for a user, an hour for an API key or a refusal; after that, the pass's user verdict
  within 15 minutes of its last lookup. The stand-in keeps its kind, so a known key or refusal
  stays refused and never becomes a user. Without such an answer the request fails closed: every
  method, reads included, gets 503 `caller_identity_unavailable` with `Retry-After` set to the
  rest of the pause (5 s without one), logged as `agent_caller=unverified outcome=refused`. So an
  open tab keeps working through an outage of up to 15 minutes, and a new token without a known
  pass gets nothing until the lookup works again. The web app does not retry that refusal, waits
  for its `Retry-After`, shows one calm notice and then reloads the failed reads; it never repeats
  a change on its own. A gateway token on an app without a configured gateway counts as such a
  failed lookup, so a deployment that lacks the gateway setting refuses every gateway request.
- **What the owner binding does here.** Nothing: the gate never reads `AUDIO_STUDIO_OWNER`. A
  missing or malformed binding only makes turning access on answer 409
  `agent_access_owner_unbound` and refuses the audio owner routes.
- **How fast it applies.** The switch has no cache. Every gated request reads the one row, so a
  change applies to the next request on every app instance. A request that already passed the gate
  finishes with at most one bounded response.
- **Who switches.** `agent_access_disable` passes the caller gate for every caller, takes no
  revision and makes no identity lookup, so it always works, also during a Users API outage, and
  the settings page offers it even when it cannot load the switch state. It always advances the
  revision, also when access is already off, so a turn-on confirmed earlier (say in another tab,
  while its identity lookup was still running) fails with
  409 `agent_access_conflict` instead of reopening access. `agent_access_enable` needs the bound
  owner's own browser session (`api/owner_access.py`, binding `AUDIO_STUDIO_OWNER`) and the
  current revision. Both changes take the same row lock. All three switch operations are
  browser-only.
  The always-allowed operations are `agent_access_disable`, `audio_settings_disable` and
  `chat_approval_disable`. Turning audio off never waits for the Users API, and
  `audio_settings_get` is in `BROWSER_ONLY_GET_OPERATIONS`, so no agent reads the switches or the
  stored device-check results ([audio.md](audio.md#audio-switches-228)).

The switch does not revoke anything at the gateway. Tokens and refresh grants stay valid there;
only deleting the app ends them (#157, L9), turning the switch back on allows previously issued
grants again, and data an agent has already read cannot be recalled. On 28 November 2026 the owner
accepted this app-side switch with those residual risks as the replacement for per-grant gateway
revocation (#157 Q6).
Callers the Users API reports as user sessions, such as an MCP sign-in token (#157 Q4/Q7), arrive
with no distinguishing gateway header and pass the `/api/v1` gate like the owner's browser, so
`/api/v1` explicitly relies on the Studio gateway rejecting MCP tokens on unflagged routes
(`403 insufficient_scope`, proven live in #157 Q2), and the AGENTS.md import rule still applies.
With the switch on, the read facade and `/api/mcp` still answer 401 to everyone unless
`MCP_STUDIO_OWNER` is configured on the deployment (which sets `verifier_configured=true` and
hides the notice on `/settings/access`), while workspace-key callers can already use the read-only
`/api/v1` GETs.

## Native MCP transport (`/api/mcp`, #36)

- **Server (`api/mcp/server.py`):** stateless `MCPServer` (`mcp==2.3.0`, JSON responses, both
  `2026-07-28` and `2025-11-25` protocol eras) whose tools are generated strictly from
  `registry.OPERATIONS` with read-only annotations and fixed error codes. No resources, prompts,
  subscriptions, sampling, or elicitation handlers are registered. SDK loggers are kept off `DEBUG`
  so tool arguments are never logged.
- **Mount (`api/mcp/transport.py`) and Studio flag (`mistral.json`):** mounted in `api/main.py` as
  a single non-OpenAPI route at `/api/mcp` with `session_manager.run()` inside the app lifespan,
  and flagged `{"path": "/api/mcp", "mcp": true}` in `mistral.json`. Every request passes through
  `ensure_agent_access(path_group="mcp")`, explicit `TransportSecuritySettings` (Host 421, Origin
  403; absent Origin allowed for server-side clients; fixed-code logs without header values),
  POST-only enforcement (405 `Allow: POST` for GET/DELETE), a body size cap (413), the shared
  `get_read_access_verifier()` dependency bound into a request-scoped `ContextVar`, and an
  in-process per-principal rate limit (429).
- **Verifier (`api/mcp/verifier.py`):** `StudioMcpReadVerifier` binds when `MCP_STUDIO_OWNER`
  (per-deployment env var, separate from `AUDIO_STUDIO_OWNER`, no `origin`) is valid. It rejects
  `x-api-key` headers, calls `caller_identity(request, allow_stale=False)`, requires
  `CallerKind.USER` matching `user_id`, `organization_id`, and `workspace_id`, and loads the grant
  from `mcp_settings.effective_account_ids()` (503 `mcp_grant_unavailable` on DB failure).
- **Grant (`mcp_settings`):** installation-wide account list managed under "Mailkonten für MCP" on `/settings/access`
  (`GET`/`PATCH /api/v1/settings/mcp`, browser-only GET and mutating PATCH), intersected with
  chat-eligible accounts and cleaned up in the same transaction when `mail_account.delete_account` runs.
- **Chat rule for agent reads (owner decision 2026-12-26):** agent reads follow the chat rule for an
  unverified Studio connector mailbox ([mail.md](mail.md), "Studio mail connector binding"). The grant
  accepts and returns only accounts `chat_settings.eligibility` calls `eligible` (active, and for a
  connector verified and not inbox-only), and the settings list offers only those. `liam_mail_search`,
  `liam_mail_read` and `liam_mail_summary` leave out rows with `unverified_connector`; reading one
  by ID answers `404 message_not_found` like a missing mail.
- **Guards:** `apps/api/tests/test_mcp_transport.py` verifies the closed non-OpenAPI route/mount
  inventory, both protocol eras, access/security rejections, side-effect spies, and log privacy;
  `apps/api/tests/test_mcp_verifier.py` drives the real `StudioMcpReadVerifier` binding and the
  flagged `mistral.json` route end-to-end and across all negative cases. Setup and revocation
  details live in [docs/mcp.md](../mcp.md).
