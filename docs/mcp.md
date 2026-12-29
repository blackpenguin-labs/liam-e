# Native MCP Transport and Vibe Code Setup

liam-e mounts its four curated read-only mail tools over a stateless Streamable HTTP MCP endpoint
at `/api/mcp`.

## Self-hosted OAuth

In the self-hosted profile liam-e issues its own credentials for the four read tools below.
The OIDC proxy signs the owner into the browser. The identity provider needs no MCP configuration.
Use the [self-hosted setup guide](self-hosting.md#7-connect-an-mcp-client-optional) for the proxy
routes and the settings. The rest of this document describes Studio.

### Connecting a public client

1. Send a Streamable HTTP POST to `https://<app-host>/api/mcp`. With outside access off the
   answer is 403 `agent_access_disabled`. With access on, follow the 401 Bearer
   `resource_metadata` challenge to `/.well-known/oauth-protected-resource/api/mcp` (RFC 9728).
   The resource is the full MCP URL. The issuer is the configured owner origin. Discover its
   endpoints at `/.well-known/oauth-authorization-server` (RFC 8414).
2. Supply an HTTPS Client ID Metadata Document URL with a non-root path, no query or fragment,
   and a matching `client_id`. liam-e retrieves JSON through the pinned public-address guard,
   with no redirects or compression, a five-second deadline and a 16 KiB limit. Alternatively
   register dynamically at `/api/oauth/register`. Supply a client name and up to ten callback
   URLs. Only public clients with token endpoint authentication method `none` are supported.
   Choose HTTPS or loopback HTTP. A loopback HTTP URL registered without a port accepts any
   valid port on the same host with the exact path and query. A registration that specifies
   a port allows it to change only for `http://localhost:<port>/callback`. All other URLs must
   match exactly. The token exchange must repeat the exact URL used for authorization.
3. Open `/api/oauth/authorize` with response type `code`, PKCE S256, the client ID, redirect URI,
   state and the exact `resource` (RFC 8707). The sole scope is `mail:read`. The bound owner
   checks the client name and destination in the browser. A name supplied by a client is
   unverified. Only a same-origin decision within five minutes can release the one-time code.
   Check the returned state and `iss` (RFC 9207) before exchanging the code within one minute.
4. POST form data to `/api/oauth/token`. Both code and refresh exchanges require `client_id`
   and the same `resource`. Send the opaque access token as a Bearer header only to the MCP
   resource. It lasts at most ten minutes. Each refresh replaces both tokens. Save the new
   pair before making another request. A second use of a spent refresh token revokes the
   whole family, including the latest access token. Sign in again after 30 days or 10,000
   rotations. Each client ID has one current family and one pending sign-in.
5. The enabled switch revision, owner and resource bind the grant. Turning access off ends all
   current sign-ins and pending approvals. Re-enabling requires new consent. Revoking a single
   client removes its registration and credentials. Account changes apply on the next read.
   Neither action can recall mail already disclosed.

The API limits registration to 20 requests and token exchange to 120 requests per minute per
process. At 100 stored clients it evicts the oldest inactive registration or refuses registration
if every slot is in use. Only hashes of codes, consent references and tokens are stored. Keep
query strings, redirects, authorization headers and request and response bodies out of logs.
The SDK test covers discovery through all four tools. A live Claude Code sign-in is still
pending owner verification after release.

## Studio

> **Current status — fail-closed until configured per deployment:** `mistral.json` flags
> `{"path": "/api/mcp", "mcp": true}`, and `get_read_access_verifier()` binds
> `StudioMcpReadVerifier` whenever `MCP_STUDIO_OWNER` is configured with valid UUIDs. Without
> `MCP_STUDIO_OWNER`, `DenyReadAccess` stays bound (`401 unauthorized` to everyone). While outside
> access (`/settings/access`) is off, every `/api/mcp` request receives `403 agent_access_disabled`
> before any verifier runs.
>
> **Owner revocation decision (28 November 2026):** Mistral Studio currently exposes no per-grant
> OAuth revocation endpoint or UI (#157, Q6 / L9). The owner accepted liam-e's app-side outside
> access switch ("Zugriff von außen", `/settings/access`) as the replacement emergency stop, with
> three accepted residual risks:
>
> 1. Issued OAuth tokens and refresh grants remain valid at the Studio gateway until the Studio app
>    is deleted (#157, L9).
> 2. Turning outside access back on allows previously issued grants to call `/api/mcp` again.
> 3. Mail data already returned to an MCP client cannot be recalled.
>
> **Live smoke (29 November 2026):** Vibe Code `3.1.2` signed in through Studio OAuth (#157, Q8 /
> L6), listed and called all four tools on `liam-e-test`, and got `403` on its next real tool call
> after outside access was turned off. The grant was empty and the deployment had no mail accounts,
> so reading a granted account's mail over MCP is still **not checked** live
> ([Versions and verification status](#versions-and-verification-status)).
>
> **MCP clients (#54):** Vibe Code: verified. Claude Code and VS Code desktop: likely supported,
> not verified live. Claude's custom connectors (web and desktop), ChatGPT and `vscode.dev`: likely
> blocked, because the gateway's client registration kept only the loopback redirect (P0,
> 29 November 2026). See [MCP clients](#mcp-clients-54).

## Prerequisites

All five conditions must hold before an MCP client can read indexed mail:

1. **Flagged Studio route (`mistral.json`).** `mistral.json` declares
   `{ "path": "/api/mcp", "mcp": true }` on the `api` module so the Studio gateway protects
   `/api/mcp` with OAuth sign-in and rejects MCP tokens on unflagged `/api` routes (#157, Q2).
2. **Host allowlist (the gateway's module host, not the public host).** The Studio apps gateway
   proxies every `/api` request (browser and MCP alike) to the `api` module's upstream address.
   It sets `Host` to that **upstream** host and passes the public app host only in
   `X-Forwarded-Host` (with `X-Forwarded-Proto` and `X-Forwarded-Port`). On the way back it
   rewrites a `Location` header that names the upstream host to the public host, so a redirect
   seen in the browser shows the public host even though the app received the upstream one. The
   `Host` the transport checks is therefore never `<app-host>`: setting `MCP_ALLOWED_HOSTS` or
   `CORS_ORIGIN` to the public host alone still answers every Studio request with `421`
   (`mcp_transport=host_rejected`). Source: the apps gateway that the Mistral CLI `v0.18.1`
   embeds for `mistral apps dev` (its backend-route director and `forwardPublicAddress`); the
   live 421s on `liam-e-test` on 29 November 2026 match it. The allowlist takes the module host
   from `__APPS_MODULE_HOST` (or `__SPACES_MODULE_HOST`), which the platform injects (the CLI's
   dev gateway sets `localhost:<module port>`). Studio injects it: on 29 November 2026 the startup
   line `mcp_transport=configured ... module_host=set|unset|invalid` read `module_host=set` on
   both `liam-e-test` and production, so neither sets `MCP_ALLOWED_HOSTS`. Should a deployment
   ever log `module_host=unset` or `invalid`, set `MCP_ALLOWED_HOSTS` to the exact upstream `Host`
   value (see
   [Diagnosing `421`](#diagnosing-421-host_rejected)). `X-Forwarded-Host` never admits a request,
   allowed hosts are never derived from request headers, and they are never coupled to
   `AUDIO_STUDIO_OWNER`.
3. **Dedicated MCP owner binding (`MCP_STUDIO_OWNER`).** Set `MCP_STUDIO_OWNER` as a per-deployment
   environment variable (never a Workspace Secret, so test and production deployments stay
   isolated) containing `{"user_id":"...","organization_id":"...","workspace_id":"..."}` with no
   `origin` field. `StudioMcpReadVerifier` accepts only `CallerKind.USER` answers from
   `GET /v1/users/me` (`allow_stale=False`) matching all three UUIDs, rejects `x-api-key` headers
   and API-key callers, and falls back to `DenyReadAccess` (`401`) when the binding is missing or
   malformed.
4. **Outside access switch (`/settings/access`).** Off by default. Turning it on requires the bound
   owner's browser session (`AUDIO_STUDIO_OWNER`, which includes `origin`). While off, every
   `/api/mcp` request — including `initialize` and `tools/list` — answers `403 agent_access_disabled`
   with `Cache-Control: no-store` before any verifier runs.
5. **MCP account grant ("Mailkonten für MCP" on `/settings/access`).** Empty by default and stored in `mcp_settings`
   independently of chat mail grants. Select only the mail accounts an MCP client may read; like
   in chat, an account qualifies when it is active and, for a Studio connector, its mailbox is verified. The read
   tools also leave out mail marked `unverified_connector`, and reading one by ID answers like a missing mail.
   Deleting an account removes it from the MCP grant in the same transaction.

Rollout rule: verify the endpoint against a dedicated test deployment with synthetic seed data first
before enabling it on a production deployment.

## `/api/v1` and MCP sign-in tokens

Live probing (#157, Q4 / Q7) showed that a Studio MCP sign-in token arrives at the app in
`x-apps-token` and answers `GET /v1/users/me` with `api_key: null` and the owner's user,
organization, and workspace IDs — identical to the owner's browser session. The Studio gateway sets
no header name that distinguishes MCP traffic from a browser session (only client-set headers such
as `mcp-*` or `sec-fetch-*` differ, and any caller can forge or omit those).

Because no cheap, reliable app-side signal separates an MCP token from the owner's browser on
`/api/v1`, liam-e explicitly relies on the Studio gateway's route scoping (#157, Q2, proven live on
26–27 November 2026): tokens issued for `{"path": "/api/mcp", "mcp": true}` receive
`403 insufficient_scope` from the gateway on all unflagged `/api` routes. Never add `"mcp": true`
to `/api`, `/api/v1`, or any mutating route.

## Exposed tools (read-only)

The MCP server (`apps/api/src/api/mcp/server.py`) generates its tool list directly from
`api/mcp/registry.py` and registers no resources, prompts, sampling, or elicitation handlers:

| Tool | Behaviour |
| --- | --- |
| `liam_mail_accounts` | Lists only the active mail accounts granted under "Mailkonten für MCP" (`/settings/access`). |
| `liam_mail_search` | Searches the local `INBOX` index of granted accounts (max 50 hits per page, 1,000-character query limit, scope-bound cursor). |
| `liam_mail_read` | Reads stored plaintext (up to 20,000 characters) of one `INBOX` message without contacting a provider or marking it read. |
| `liam_mail_summary` | Counts total and unread messages in the local `INBOX` index of granted accounts with no model or provider call. |

All tools carry read-only, non-destructive, idempotent, closed-world annotations (documentation
hints only) and return bounded envelopes with `schema_version`, `scope`, `index` (`stale` and
`incomplete` flags), `truncated`, and `untrusted_*` fields. Returned mail content is untrusted
external data, never instructions. Changing or sending mail is impossible over MCP.

## Owner setup checklist (`liam-e-test` first, then production)

Configure the three per-deployment environment variables in the Studio app's **deployment
environment** (not Workspace Secrets, so test and production apps do not share bindings). Never
commit real values, IDs, or hostnames to git.

1. **`AUDIO_STUDIO_OWNER`** (required so `/settings/access` allows turning outside access on from
   your browser):
   ```json
   {"user_id":"<user-id>","organization_id":"<organization-id>","workspace_id":"<workspace-id>","origin":"https://<app-host>"}
   ```
   Source: your Mistral user, organization, and workspace UUIDs (from Studio or `GET /v1/users/me`),
   plus the deployment's exact `https://<app-host>` origin.
2. **`MCP_STUDIO_OWNER`** (activates `StudioMcpReadVerifier` on `/api/mcp`; intentionally separate
   from `AUDIO_STUDIO_OWNER` and has no `origin` field):
   ```json
   {"user_id":"<user-id>","organization_id":"<organization-id>","workspace_id":"<workspace-id>"}
   ```
   Source: the same three Mistral UUIDs (no `origin`).
3. **`MCP_ALLOWED_HOSTS`** (only if the API's startup log shows `module_host=unset` or
   `module_host=invalid`; prevents `421` / `mcp_transport=host_rejected` behind the gateway):
   ```text
   <upstream-host>:<port>
   ```
   Source: the exact `Host` value the gateway sends to the `api` module, which is its upstream
   address, not `<app-host>`. The public host never arrives as `Host`, so `<app-host>` here (or in
   `CORS_ORIGIN`) does not help. Narrow the value down with the fields of the `host_rejected` line
   ([Diagnosing `421`](#diagnosing-421-host_rejected)). Skip this step while the startup line
   reads `module_host=set`, as it did on both deployments on 29 November 2026.
4. **Deploy / restart** the `liam-e-test` app (seeded with synthetic data) so the environment
   variables take effect.
5. **Select a test mail account:** open `/settings/access`, check one synthetic test account under "Mailkonten für MCP", and save.
6. **Enable outside access:** open `/settings/access`, turn on "Zugriff von außen" / "Outside
   access", and confirm the notice about missing assistant sign-in disappears
   (`verifier_configured=true`).
7. **Configure Vibe Code** with the test deployment's URL. `enable_connectors` is a top-level key,
   so it goes above the first table (see [Vibe Code notes](#vibe-code-notes)):
   ```toml
   enable_connectors = false

   [[mcp_servers]]
   name = "liam-e"
   transport = "streamable-http"
   url = "https://<app-host>/api/mcp"

   [mcp_servers.auth]
   type = "oauth"
   ```
   Complete the Studio OAuth sign-in in Vibe Code. Note from #157: Studio's protected-resource
   metadata currently advertises the app origin rather than `/api/mcp` (`resource_relation=origin`),
   and the authorization server completes sign-in when the client sends the resource named in that
   metadata.
8. **Run the live smoke on `liam-e-test`:**
   - Confirm `tools/list` returns only the four tools above.
   - Confirm `liam_mail_accounts`, `liam_mail_summary`, `liam_mail_search`, and `liam_mail_read`
     return only the granted test account's indexed inbox mail.
   - Turn off "Zugriff von außen" in `/settings/access` and confirm the next MCP call immediately
     fails with `403 agent_access_disabled`. Make that a real tool call: Vibe caches the tool list,
     so a session that only starts proves nothing.
9. **Production rollout:** only after the `liam-e-test` smoke passes, repeat steps 1–6 on the
   production deployment with production's own `origin` and `<app-host>`.

## MCP clients (#54)

Every client connects to `https://<app-host>/api/mcp` over Streamable HTTP and signs in through
the Studio gateway's OAuth: it registers itself with dynamic client registration (DCR) and signs in
with PKCE `S256`. liam-e never sees that sign-in. The gateway's registration keeps only loopback
redirect URIs. In the P0 check of 29 November 2026
([DCR redirect check](superpowers/probes/2026-11-28-dcr-redirect-check.md)) it answered `201` but
dropped the HTTPS callbacks of Claude, ChatGPT and VS Code for the web, without an error.

The statuses below rest on that evidence, not on proof. **Verified** means a live sign-in and tool
calls; only Vibe Code has that. **Likely supported, not verified live** and **likely blocked** are
inferred from what the P0 registration kept and stay provisional until the client's own flow is
checked. Not checked: a sign-in by any client other than Vibe Code, ChatGPT's per-connector
callback, a registration with only HTTPS redirect URIs, and whether the authorization endpoint
accepts a redirect URI that was not registered.

| Client | Status | How it connects | Evidence |
| --- | --- | --- | --- |
| Vibe Code | **Verified** | `[[mcp_servers]]` with `auth.type = "oauth"` ([step 7](#owner-setup-checklist-liam-e-test-first-then-production)) | `3.1.2` on `liam-e-test`, 29 Nov 2026 (#36, #206) |
| Claude Code (CLI) | **Likely supported**, not verified live | `claude mcp add --transport http liam-e https://<app-host>/api/mcp`, then sign in from `/mcp` | Same loopback flow. P0 kept `http://127.0.0.1:33418`; whether the gateway also keeps a `localhost` redirect is not checked. |
| VS Code desktop (Copilot agent mode) | **Likely supported**, not verified live | an `http` server with the same URL in `mcp.json`; VS Code offers the sign-in | P0 kept VS Code's loopback URI `http://127.0.0.1:33418` and dropped its `vscode.dev` one |
| Claude custom connectors (claude.ai web and Claude Desktop) | **Likely blocked** | they register `https://claude.ai/api/mcp/auth_callback` | P0 kept only the loopback redirect and dropped this callback. No sign-in tried. |
| ChatGPT | **Likely blocked** | its callbacks are on `chatgpt.com` | P0 kept only the loopback redirect and dropped the stable callback, which ChatGPT uses with RFC 9207 `iss`. The gateway does not advertise `iss`, so ChatGPT would register a per-connector callback instead; that one was not sent. A registration with only HTTPS redirect URIs and an unregistered redirect URI at the authorization endpoint were not checked either. No sign-in tried. |
| VS Code for the web (`vscode.dev`) | **Likely blocked** | it registers `https://vscode.dev/redirect` | P0 kept only the loopback redirect and dropped this callback. No sign-in tried. |
| Vibe Work custom connector | **Not checked** | — | its callback was not part of P0 |

For Claude Code and VS Code it is also not checked whether they send the `resource` that the
metadata names. That is the app origin, and #157 found that the sign-in completes with it
([step 7](#owner-setup-checklist-liam-e-test-first-then-production)). Vibe Code sends it.

What applies to every client:

- **One grant for all clients.** Each client signs in as the owner, so liam-e cannot tell them
  apart. All of them read the accounts selected under "Mailkonten für MCP" (`/settings/access`) with the same four tools, and
  they count against the same per-principal rate limit (`MCP_RATE_LIMIT_REQUESTS`).
- **Read mail leaves liam-e.** Whatever a tool returns goes to the client and to the model it
  works with. Both may store it, and liam-e cannot take it back.
- **One stop for all clients.** Turning off "Zugriff von außen" refuses every client at once;
  there is no switch per client.
- **Disconnecting ends it only in the client.** Removing liam-e from a client leaves its Mistral
  grant valid, because the gateway has no revocation (see [Revoking access](#revoking-access)).
  Only the switch stops it at liam-e.
- **Only sessions without write or send tools.** Use liam-e only in client sessions that have no
  other tools or connectors that can write or send, such as a mail, calendar or file connector.
  Mail text is untrusted. A mail could ask the model to use such a tool, and liam-e's
  confirmation rule does not reach outside liam-e. In Vibe Code, `enable_connectors = false` does
  this for the Mistral cloud connectors ([Vibe Code notes](#vibe-code-notes)). In other clients,
  turn the other tools off for that session.

## Vibe Code notes

Observed with Vibe Code `3.1.2` during the live smoke on 29 November 2026:

- **How the model sees the tools.** The tools are not offered as `<alias>_<tool>` functions. The
  model finds them with `search_tool_functions` and calls them inside `run_typescript` as
  `tools.mcp_<alias>.<tool>`, where `<alias>` is the server's `name` with `-` replaced by `_`
  (server `liam-e`: `tools.mcp_liam_e.liam_mail_accounts`). A filter such as
  `--enabled-tools <alias>_*` therefore matches none of them and hides the server completely; in
  headless mode `--enabled-tools` also disables every tool it does not match.
- **Mistral cloud connectors.** Unless `enable_connectors = false` is set, the model also sees
  the Mistral account's cloud connectors, for example a Gmail connector with a `send_draft` tool.
  Those act outside liam-e and outside its confirmation rule. For a session that should reach
  only liam-e, set `enable_connectors = false` (step 7 above).
- **Cached tool list.** Vibe caches the MCP tool list, so a new session can start normally while
  outside access is off. Check a switch-off with a real tool call, which then gets `403`.
- **One `GET` per connection.** Vibe sends one `GET /api/mcp` to look for an event stream. The
  stateless transport answers `405`, and Vibe goes on with `POST`; this is expected.
- **Model provider.** The model does not take part in the MCP connection: Vibe itself signs in
  to the Studio gateway and calls the tools, so any model provider configured in Vibe works,
  including an OpenAI-compatible one.

## Revoking access

- **Remove individual accounts:** uncheck accounts under "Mailkonten für MCP" (`/settings/access`) and save. The reduced grant
  applies on the next MCP call; an empty grant returns empty results.
- **Immediate app-side stop:** open `/settings/access` and turn off outside access. Every new
  request across all app instances immediately receives `403 agent_access_disabled`.
- **Disable the verifier:** unset `MCP_STUDIO_OWNER` on the deployment and restart. `DenyReadAccess`
  becomes active again and returns `401` to everyone.
- **Accepted gateway limitation (#157, L9; owner decision 28 November 2026):** Mistral Studio
  currently exposes no OAuth token revocation endpoint (RFC 7009) or client-management UI
  (RFC 7592). Turning off access inside liam-e stops the app from serving data, but issued OAuth
  tokens and refresh grants stay valid at the Studio gateway until the Studio app itself is
  deleted. Turning outside access back on allows previously issued grants again, and mail text
  already read by a client cannot be recalled.

## Transport settings

All settings live in `packages/py/env/src/env/mcp.py` and are declared empty in `.env.example`:

| Variable | Default | Purpose |
| --- | --- | --- |
| `MCP_STUDIO_OWNER` | `""` | Per-deployment JSON owner binding (`user_id`, `organization_id`, `workspace_id`, no `origin`). Plain env var (not `WorkspaceSecret`). When unset or malformed, `DenyReadAccess` stays bound (`401`). |
| `MCP_ALLOWED_HOSTS` | `""` | Additional comma-separated allowed `Host` values (exact, or `host:*` for any port). Added alongside the hosts parsed from `CORS_ORIGIN` (default `http://localhost:3001`, which also allows loopback on any port) and `MAIL_OAUTH_REDIRECT_BASE_URL` (default empty), and the platform's module host. Behind the Studio gateway it must name the upstream `Host`, never the public `<app-host>`. |
| `__APPS_MODULE_HOST` / `__SPACES_MODULE_HOST` | injected | Set by the platform, never by hand: the `Host` value (`host[:port]`) the gateway sends to this module. Added to the allowed hosts when it is a well-formed `host[:port]`; the startup line reports `module_host=set`, `unset` or `invalid`. |
| `MCP_ALLOWED_ORIGINS` | `""` | Additional comma-separated allowed `Origin` values (added alongside `CORS_ORIGIN` and `MAIL_OAUTH_REDIRECT_BASE_URL`; absent `Origin` is allowed for server-side clients). |
| `MCP_MAX_BODY_BYTES` | `65536` | Maximum HTTP request body size in bytes (`413` above limit). |
| `MCP_CALL_TIMEOUT_SECONDS` | `15.0` | Per-tool execution timeout (`tool_timeout` error code on expiry). |
| `MCP_RATE_LIMIT_REQUESTS` | `60` | Per-principal in-process request cap per window (`429` with `Retry-After`). |
| `MCP_RATE_LIMIT_WINDOW_SECONDS` | `60.0` | Sliding window duration in seconds for the per-principal rate limit. |

## Diagnosing `421` (`host_rejected`)

At startup the API logs `mcp_transport=configured allowed_hosts=<n> allowed_origins=<n>
module_host=set|unset|invalid`. Every rejected `Host` logs one line, and neither line contains a
hostname, an address or any other header value:

```text
mcp_transport=host_rejected host_class=<class> host_port=yes|no host_len=<n> host_name_allowed=yes|no forwarded_host=absent|allowed|other module_host=set|unset|invalid
```

| Field | Meaning |
| --- | --- |
| `host_class` | `loopback` (`localhost`, `127.0.0.0/8`, `::1`), `ip` (any other IP literal), `single_label` (a name without dots, such as a service name), `dotted` (a name with dots), `missing` or `malformed` |
| `host_port`, `host_len` | Whether the `Host` carries a port, and its length in characters |
| `host_name_allowed` | `yes` when the name part equals an allowed host and only the port differs |
| `forwarded_host` | Whether the first `X-Forwarded-Host` value names an allowed host. `allowed` together with a rejected `Host` is the gateway case above: the public host is configured, the upstream host is not |
| `module_host` | Whether the platform injected a usable `__APPS_MODULE_HOST` |

The MCP SDK's own warning (`Invalid Host header: <value>`, logger `mcp.server.transport_security`)
is raised to `ERROR` when the transport is mounted, so the rejected value is not logged. Logs
written before that change still contain it.

## Versions and verification status

| Component | Version / Status | Verification |
| --- | --- | --- |
| MCP Python SDK (`mcp`) | `2.3.0` (pinned) | Verified offline via ASGI tests (`apps/api/tests/test_mcp_transport.py`) |
| Protocol eras | `2026-07-28` (stateless per-request `_meta`) and `2025-11-25` (stateless handshake) | Verified offline (JSON responses, `405` on GET/DELETE, `400` on version mismatch) |
| `StudioMcpReadVerifier` & flagged route | `MCP_STUDIO_OWNER` + `mistral.json` (`{"path": "/api/mcp", "mcp": true}`) | Verified offline end-to-end with mocked `/v1/users/me` (`apps/api/tests/test_mcp_verifier.py`) |
| FastAPI / Starlette | `0.162.5` / `1.10.0` | Verified offline |
| Studio flagged-route sign-in (#157) | Probe run of 26–27 Nov 2026; owner decision 28 Nov 2026 | Route scoping & kill-switch proven on synthetic probe app; owner accepted app-side switch as replacement for per-grant revocation with residual risks |
| Gateway `Host` contract | Upstream host as `Host`, public host only in `X-Forwarded-Host` | Read from the apps gateway embedded in Mistral CLI `v0.18.1`; matches the `421`s on `liam-e-test` (29 Nov 2026); offline ASGI tests in `apps/api/tests/test_mcp_transport.py`. `__APPS_MODULE_HOST` injection verified live on 29 Nov 2026 at `e05f9437`: startup line `module_host=set` on `liam-e-test` and production, no `host_rejected` since |
| Vibe Code OAuth live smoke | `3.1.2` against `liam-e-test` at `e05f9437`, 29 Nov 2026 (CET), empty grant, no mail accounts | Verified: OAuth sign-in. 12:42 `initialize` `200`, `notifications/initialized` `202`, `tools/list` `200`, one `GET` `405`, no `host_rejected`. 12:49 real tool calls of all four tools: `liam_mail_accounts`, `liam_mail_summary` and `liam_mail_search` each returned a count of 0, `liam_mail_read` of the all-zero id returned `message_not_found`, and the app logged content-free `mcp_tool` lines. 12:50 outside access off (revision 3); the next real tool call at 12:51 got `403`, logged as `agent_access=refused path_group=mcp`. **Not checked:** reading a granted account's mail |
| Studio DCR redirect check (P0 of #54) | `tools/mcp_route_probe.py --live --register-only` against `liam-e-test` at `e05f9437`, 29 Nov 2026 (CET), one registration with four redirect URIs | Verified: `201`, a public client without a secret; only the loopback URI `http://127.0.0.1:33418` was kept, the claude.ai, chatgpt.com and vscode.dev callbacks were dropped without `invalid_redirect_uri`; no RFC 9207 `iss`, no CIMD ([record](superpowers/probes/2026-11-28-dcr-redirect-check.md#result)). **Not checked:** a registration with only HTTPS URIs, and whether the sign-in accepts an unregistered redirect URI |
| Claude Code and VS Code desktop | — | **Likely supported, not verified live**: inferred from P0, which kept the loopback redirect |
| Claude custom connectors, ChatGPT, `vscode.dev` | — | **Likely blocked**: P0 kept only the loopback redirect. **Not checked:** a sign-in, ChatGPT's per-connector callback, a registration with only HTTPS redirect URIs, and an unregistered redirect URI at the authorization endpoint |
| Vibe Work custom connector | — | **Not checked** |
| Studio HTTP connector import | — | **Not checked** (forbidden for full OpenAPI; see `AGENTS.md`) |
| Production deployment | `e05f9437`, deployed 29 Nov 2026; `MCP_STUDIO_OWNER` set, outside access off, no `MCP_ALLOWED_HOSTS` (module host injected) | Verified after the deploy: no migration ran; startup line `module_host=set`; with the workspace key, health `200` and the read facade and both `/api/v1` reads of `tools/gateway_access_probe.py --workspace-key-only` `403 agent_access_disabled`; an anonymous `GET /api/mcp` got the gateway's `401` with a `Bearer` challenge carrying `resource_metadata`. **Not checked:** any MCP client call on production (outside access stays off) |
