# Mail providers and operations

## Connection methods

The accounts view offers Gmail and Outlook as soon as the appropriate Studio connector is listed
or own OAuth login is configured. A listed connector takes precedence in the form. The list
indicates its existence. Login and tool scope depend on the connection in Studio. iCloud, Yahoo
and other IMAP providers are available through “Anderer Anbieter” (UI text), which takes the
account's app password directly in the form.
[Accounts form](../apps/web/src/accounts/ConnectPanel.tsx),
[Accounts API](../apps/api/src/api/routers/api/v1/mail/accounts.py).

| Provider and access | Evidenced by code and isolated tests | Evidence in Studio or at the provider |
| --- | --- | --- |
| Gmail through Studio (`gmail`, `google_mail`) | Sync through search and full thread. Read and folder actions through labels. Sending through `send_email`, replies with `replyToMessageId`. Original view missing. Without Reply-To, the reply goes to the sender. `CATEGORY_PROMOTIONS` can identify a newsletter. | The read probe of 13.11.2026 demonstrates the response format, documented system labels and `replyToMessageId` parameter. Successful sending and changes such as trash or spam require separate live evidence. |
| Gmail through own Google OAuth2 | Incremental sync via Gmail History, read and folder actions via labels or Gmail trash, sending via Gmail API and read-only original view. | Registered OAuth client with suitable callback URL and authorized scopes. Check login, token refresh and mail actions in the intended account. |
| Outlook through own Microsoft OAuth2 | Microsoft Graph Delta for the inbox, read and folder actions via Graph, sending via Graph including reply or forwarding draft at the provider, read-only original view. | Registered OAuth client with suitable callback URL. Login, consent and mail actions depend on the account and its tenant rules. |
| Outlook through Studio (`outlook`) | Listing and registration are implemented. Sync, sending and labels use the shared connector path with the tool format evidenced for Gmail. | The tool list responded with HTTP 401 on 13.11.2026. Authentication and compatible tool scope for this path remain open. |
| iCloud and Yahoo through IMAP/SMTP | Host presets, including Yahoo's regional domains such as `yahoo.de`, and the shared IMAP/SMTP path. Sync via IMAP UIDs, read and folder actions via IMAP, sending via SMTP and read-only original view. The app password is entered in the connect form and stored Fernet-encrypted. | Check the account's app password and permissions. Tests use an IMAP fake and simulate TLS/SMTP transport. |
| Fastmail through IMAP/SMTP | Presets for Fastmail's published domains, including `fastmail.com`, `fastmail.fm` and regional domains. Uses the shared IMAP/SMTP path. | Settings and domain list verified against official documentation; no live authentication or provider connectivity tested. |
| Other IMAP/SMTP providers | The same IMAP/SMTP path with own allowed hosts. Different ports and SMTP STARTTLS are configurable through the API. Folder actions depend on identifiable system folders and server capabilities. | Check host approval, public DNS resolution, TLS, login and folder behavior with the respective provider. |

Saving a chat draft in the provider's drafts folder (#347,
[mail.md](agents/mail.md#drafts-at-the-provider)) is implemented for Gmail through own Google
OAuth2 (`users.drafts.create`, covered by the granted `gmail.modify` scope), Outlook through own
Microsoft OAuth2 (Graph reply, forward or new-message draft, `Mail.ReadWrite`) and IMAP (`APPEND`
with `\Draft`). Only isolated tests with fake providers cover it. Open at the provider: that the
draft appears once in the drafts folder of each of the three, that a Gmail and Graph reply draft
stays in its thread, the drafts folder name on IMAP servers without the `\Drafts` special-use
flag, how long the folder list takes that decides whether an IMAP card offers saving, which
statuses Gmail and Graph really answer when a creation times out behind their gateway, and
Graph's size limit for attachments sent inline. Accounts through a Studio connector and IMAP
accounts without a recognisable drafts folder do not offer it.

Fastmail's provider-owned domains are listed explicitly in the
[provider registry](../apps/api/src/api/mail/providers.py), following its official
[domain list](https://www.fastmail.help/hc/en-us/articles/6239365719055-What-domains-can-I-use-with-Fastmail).
Custom domains and unlisted subdomains are not inferred; explicit server settings for those
addresses can be submitted through the API. Only the two standard mail servers are added to
the default host allowlist:

| Protocol | Server | Port | Encryption |
| --- | --- | --- | --- |
| IMAP | `imap.fastmail.com` | 993 | Implicit TLS, not STARTTLS |
| SMTP | `smtp.fastmail.com` | 465 | Implicit TLS, not STARTTLS |

These are Fastmail's [official server settings](https://www.fastmail.help/hc/en-us/articles/1500000278342-Server-names-and-ports).
For SMTP port 587 with STARTTLS, submit `smtp_host`, `smtp_port` and `smtp_starttls` through
the API; the web form does not expose port or STARTTLS fields. The preset uses port 465.
Connect with the account's full Fastmail sign-up/login address: liam-e uses that address as
the login username, and Fastmail does not accept aliases for authentication. A matching
preset domain selects server settings; it does not make an alias a valid login address.
External access requires an app-specific password, not the normal account password, and is
unavailable on Basic plans. See [IMAP, POP, and SMTP](https://www.fastmail.help/hc/en-us/articles/1500000279921-IMAP-POP-and-SMTP).

The [provider registry](../apps/api/src/api/mail/providers.py) defines OAuth scopes and host
presets. The shared paths for [mail actions](../apps/api/src/api/mail/action_backends.py),
[sending](../apps/api/src/api/mail/send.py) and
[original view](../apps/api/src/api/mail/original.py) are covered by
[sync tests](../apps/api/tests/test_mail_sync.py),
[action tests](../apps/api/tests/test_mail_action_backends.py),
[sending tests](../apps/api/tests/test_mail_send_replies.py) and
[original-view tests](../apps/api/tests/test_mail_original.py).
The [Studio probes of 13.11.2026](superpowers/probes/2026-11-13-studio-proben.md) document
individual measurements in a test app. They apply to the state at that time.

The live sync retrieves the inbox. `MAIL_SYNC_FOLDERS` is unused. The account's
[historical import](agents/worker-and-sync.md#historical-mail) covers sent and archived mail
and, for Outlook with own OAuth and for IMAP, named provider folders and their subfolders.
The mail view and the owner's chat search the local index. Provider moves can take until the
next check and, on Outlook, the next full scan of the selected span to appear.
The Gmail connector lacks unsubscribe headers.
Automatic unsubscription requires the one-click headers or a supported `mailto:` link and a
confirmed proposal card.
[List API](../apps/api/src/api/routers/api/v1/mail/messages.py),
[Connector sync](../apps/api/src/api/mail/sync_connector.py),
[Newsletter](../apps/api/src/api/mail/newsletters.py).

## Credentials and configuration

- **Studio connector.** Sign in to the mail account under “Auth” (UI text) on the connector in Studio. The API module calls the tools with its own Mistral access, normally via `MISTRAL_API_KEY`. The account receives no local entry in `mail_credential`. Expired connector access is renewed in Studio. [Connector client](../apps/api/src/api/mail/connectors.py), [Mistral access](../packages/py/utils/src/utils/mistral.py).
- **Own OAuth2.** Provide the client ID and client secret as `MAIL_OAUTH_GOOGLE_CLIENT_ID` and `MAIL_OAUTH_GOOGLE_CLIENT_SECRET`, or as the corresponding `MAIL_OAUTH_MICROSOFT_*` variables. Set `MAIL_OAUTH_REDIRECT_BASE_URL` to the app's base URL. Register the callback URL with the provider using the pattern `<App-Basis-URL>/api/v1/mail/accounts/oauth/<provider>/callback` with `google` or `microsoft`, respectively. Each sign-in uses a one-time `state` that the callback accepts once, for its provider and within ten minutes, plus a PKCE `S256` challenge. liam-e encrypts OAuth tokens before it creates the account and also stores refreshed tokens encrypted. It refreshes an account's tokens once at a time, starting from the stored ones, so a new sign-in is never replaced by an older refresh. [OAuth routes](../apps/api/src/api/routers/api/v1/mail/accounts.py), [Credential service](../apps/api/src/api/mail/service.py).
- **IMAP/SMTP.** The connect form takes the account's app password directly and sends it as `password`; liam-e checks the IMAP login and stores the password Fernet-encrypted in `mail_credential` together with the server configuration. Connecting again with the same address replaces the stored password. Operators who prefer a reference can still create one workspace secret per account with the app password, for example `yahoo-app-password`, and pass its name as `password_secret` through the API; only the reference is stored, resolved at runtime, so a new value under the same name takes effect on next access. Presets cover iCloud, Yahoo including its regional domains such as `yahoo.de` (source: Yahoo Help, "IMAP server settings for Yahoo Mail", SLN4075, and Yahoo's country sites; not re-verified live on 2026-12-21), Fastmail and Outlook. Put own server names, comma-separated, in the runtime variable `MAIL_IMAP_ALLOWED_HOSTS`. The application checks the host against the allowlist and for public DNS addresses. When it connects, the transport resolves the name once, checks every address in that answer and dials only those checked addresses; it checks TLS certificates against the server name. [Secret resolution](../apps/api/src/api/mail/secrets.py), [Mail transport](../apps/api/src/api/mail/transport.py).
- **Fernet key.** `MAIL_TOKEN_ENCRYPTION_KEY` protects credential payloads and the PKCE verifiers of open OAuth sign-ins; without it, OAuth sign-in does not start. Keep the same key available across updates. Changing it makes data already encrypted with it unreadable and ends open sign-ins. [Fernet use](../apps/api/src/api/mail/crypto.py), [OAuth sign-ins](../apps/api/src/api/mail/oauth_intents.py).

- **Chat model provider.** Studio needs nothing: chat, insights and preference extraction use the Mistral SDK. To use an OpenAI-compatible server instead (vLLM, Ollama, llama.cpp, local or remote), set `LLM_PROVIDER=openai_compatible` (or `DEPLOYMENT_PROFILE=selfhosted`), `LLM_BASE_URL` to its base URL including `/v1`, `LLM_CHAT_MODELS` to its chat models, comma-separated, and optionally the secret `LLM_API_KEY` (workspace secret `llm_api_key`). `LLM_BASE_URL` must use `https` unless its host is `localhost`, `127.0.0.1` or `::1`; plain `http` to another host needs `LLM_ALLOW_INSECURE_HTTP=true`, because prompts, mail text and the key would travel unencrypted. `LLM_THINKING` turns the server's thinking off, whose output the app drops: `disabled` for DeepSeek's, Moonshot's or Xiaomi's API (the default for `api.deepseek.com`, `api.moonshot.ai`, `api.moonshot.cn` and `api.xiaomimimo.com`, whose thinking mode refuses tool follow-ups without replayed reasoning), `template` for vLLM, SGLang or llama.cpp serving a model such as Qwen3 (`chat_template_kwargs.enable_thinking=false`), `server` to leave the server's default. `LLM_MAX_TOKENS_FIELD` (`max_tokens` or `max_completion_tokens`) names the token-limit field for a custom gateway; unset, OpenAI's API and Azure OpenAI get `max_completion_tokens`. `LLM_STREAM_END=eof` accepts a stream that closes cleanly after a successful finish reason without `data: [DONE]` (Hugging Face Transformers Serve); unset or `done`, the `[DONE]` line is required. The model list then shows exactly these models, without prices. [Provider seam](../apps/api/src/api/llm/), [LLM settings](../packages/py/env/src/env/llm.py), [Chat provider rules](agents/chat.md#chat-provider).
- **Sign-in when self-hosted (#253).** With `DEPLOYMENT_PROFILE=selfhosted` there is no Studio gateway, so the app trusts the signed-in user only from a reverse proxy in front of it. The setup: Caddy `forward_auth` (or Traefik ForwardAuth) asks oauth2-proxy, which is the OIDC client of an existing, separately run OIDC provider. The proxy must strip any client-supplied `X-Auth-Request-*` headers and the secret header, pass the subject in `SELFHOST_USER_HEADER` (default `x-auth-request-user`) only after a successful sign-in, and add the shared secret `SELFHOST_PROXY_SECRET` (at least 32 characters, a secret: `.env` or the environment only) in `SELFHOST_PROXY_SECRET_HEADER` (default `x-liam-proxy-secret`) to every protected API request it forwards, overwriting any client value. `SELFHOST_OWNER` binds the owner as JSON, `{"subject": "<OIDC subject>", "origin": "https://<host>"}`; the subject is preferred over the email, which can change. `SELFHOST_PROXY_ADDRESSES` optionally limits the transport peers the API accepts, as comma-separated addresses or networks. When using it, start Uvicorn with `--forwarded-allow-ips=""` (or set `FORWARDED_ALLOW_IPS=""` in the API process environment) so that `X-Forwarded-For` cannot replace the proxy's address with the browser's. The peer allowlist still requires the shared secret. The self-hosted profile alone loads this secret. A `/api/v1` HTTP request without the right secret, or with a missing, empty or repeated identity header, gets a generic 401 before the API reads its body. CORS preflight `OPTIONS` and unsupported `HEAD` requests are handled by CORS middleware and routing, respectively, and return no application data. Another subject, a missing or malformed binding, or an `x-api-key` header gets 403, and so does a write or websocket without the bound origin. Limit access to the owner at the provider as well, for example through the client's allowed groups. Not yet checked live: the exact claims and forwarded headers of a given provider and oauth2-proxy version. The [public MCP endpoints](self-hosting.md#7-connect-an-mcp-client-optional) receive no proxy credentials. [Self-hosted sign-in](../apps/api/src/api/selfhost_auth.py), [Settings](../packages/py/env/src/env/selfhost.py).
- **Studio services when self-hosted (#255).** With `DEPLOYMENT_PROFILE=selfhosted` the app calls no Studio service, even when a `MISTRAL_API_KEY` is set for the chat model; `MISTRAL_SECRETS_ENABLED` is ignored, so workspace secrets are not read either. Studio connectors raise before any request: the connector routes answer 503 `connectors_unavailable`, the Google Calendar routes answer 503 `connectors_unavailable` and a Google Calendar write ends as certainly not applied unless the app's own Google OAuth client is set (#259, [self-hosting.md](self-hosting.md)), and the sync of a connector account stops with the final error `connectors_unavailable`. The account options report `studio_connectors: false`, so the web app hides the Gmail and Outlook connectors; it shows the Google Calendar button only with `google_calendar_oauth: true`. Connect mail through own OAuth or IMAP, and calendars as ICS subscriptions or through the own Google sign-in. Log export is off unless `TELEMETRY_ENABLED=true`. The Mistral key is sent only to Mistral's own endpoint: a `TELEMETRY_ENDPOINT` of your own receives no credential and exports without one, and Mistral's endpoint without a key stays inert. Only `/api/mcp` accepts [self-hosted OAuth](mcp.md#self-hosted-oauth). `/api/agent-read` stays closed. [Connectors](../apps/api/src/api/mail/connectors.py), [Telemetry settings](../packages/py/env/src/env/telemetry.py), [Agent access](../apps/api/src/api/mcp/access.py).
- **Running the self-hosted stack (#256).** [self-hosting.md](self-hosting.md) covers `compose.selfhost.yaml`: Caddy with TLS, oauth2-proxy, the API, the web app, Postgres and migrations, with every secret as a file.
- **Notifications on devices (#468).** Web Push needs a VAPID key pair and a contact: the secret `PUSH_VAPID_PRIVATE_KEY` (workspace secret `push_vapid_private_key`, or `PUSH_VAPID_PRIVATE_KEY_FILE`), `PUSH_VAPID_PUBLIC_KEY` and `PUSH_VAPID_SUBJECT` (a `mailto:` address, or the `https://` address of a site without a path), plus `MAIL_TOKEN_ENCRYPTION_KEY`, which encrypts the stored subscriptions. The private key is a P-256 key as PEM or as the base64url text of its raw 32 bytes; the public key is the base64url text of the uncompressed point. [self-hosting.md](self-hosting.md#notifications-on-your-devices-optional) has the `openssl` commands; `api.notifications.push.new_key_pair()` returns both values as single lines for a workspace secret and a variable. With a value missing, a key pair that does not belong together or a contact in another form, `push_get` reports `available: false`, the settings page offers no control and the log says `push=misconfigured` with the reason. The API sends to the push service of the browser's maker, whose address the browser supplies: only `https`, only public addresses, no redirect, through the same checks as other outbound requests ([netguard](../apps/api/src/api/mail/netguard.py)). A message holds a kind and a count, and the account's name only for a device with „Details auf dem Sperrbildschirm zeigen“. A new key pair ends every subscription. Not checked live: delivery to a real browser, the Home Screen app on iPhone and iPad, and the service worker behind the Studio gateway. [Sender](../apps/api/src/api/notifications/push.py), [Routes](../apps/api/src/api/routers/api/v1/notifications/push.py).

For fields marked `WorkspaceSecret` in settings, the API can load workspace secrets at startup.
To do so, set `MISTRAL_SECRETS_ENABLED=true` in the API module and `MISTRAL_API_KEY` from the
same workspace with access to secret values. The workspace secrets there are named, for example,
`mail_token_encryption_key` and `mail_oauth_google_client_secret`. Nonempty runtime values and
the local `.env` take precedence. `MAIL_IMAP_ALLOWED_HOSTS` and `MAIL_OAUTH_REDIRECT_BASE_URL`
are ordinary runtime variables. An IMAP account connected by secret reference resolves its
password at runtime through a separate retrieval path; one connected with a directly entered app
password stores it encrypted in `mail_credential`.

Without Studio (#254), a field marked `WorkspaceSecret` can also come from a file: set
`<NAME>_FILE` to its path, for example `MAIL_TOKEN_ENCRYPTION_KEY_FILE=/run/secrets/mail_token_encryption_key`
for Docker or Podman secrets. The environment and the `.env` still win; the file ranks above the
workspace secret. Trailing line breaks are dropped and an empty file leaves the setting unset; a
path that cannot be read fails startup with the variable's name, never the value. Unmarked settings
never read a file. In the `selfhosted` profile an IMAP account's reference, such as
`yahoo-app-password`, resolves locally instead of through Studio: first the file of that name in
`SELFHOST_SECRETS_DIR`, read on every use so a changed file takes effect without reconnecting, then
the environment variable `YAHOO_APP_PASSWORD` (upper case, hyphens as underscores; a change needs a
restart) — the fallback matches the reference's name, so every `*_APP_PASSWORD` variable passed to
the API process can serve as an IMAP password (for example `BACKUP_APP_PASSWORD` for
`backup-app-password`); pass only variables meant for IMAP accounts. The reference must end in
`-app-password` and contain only lowercase letters, digits and hyphens, so it cannot name a path.
The entry's links are followed by the operating system and must resolve to a regular file inside
the secrets directory — the rotation layouts of Docker and Kubernetes keep working, and a link
that leads out is refused. The environment is used only when the entry is absent; every other
lookup failure is the usual "secret not found" error, without path or value, and only the
reference is stored.
[Secret files](../packages/py/env/src/env/_secret_files.py),
[Mail settings](../packages/py/env/src/env/mail.py),
[Configuration order](../packages/py/env/src/env/_base.py),
[Workspace secrets](../packages/py/env/src/env/_mistral_secrets.py).

## Sync and data storage

A manual sync queues a job in Postgres. A `202` response means the job was accepted. Pending
jobs for the same account are deduplicated. The worker runs in the API process. By default, it
waits two seconds when the queue is empty and queues due syncs for active accounts every five
minutes. Periodic sync skips accounts whose last sync was less than half an interval ago, as
well as accounts with `auth_expired`. A manual sync or renewed OAuth login can queue them again.
`MAIL_SYNC_INTERVAL_MINUTES=0` disables periodic sync. `MAIL_WORKER_ENABLED=false` stops job
execution.
[Worker startup](../apps/api/src/api/lifespan/startup/mail_worker.py),
[Job loop](../apps/api/src/api/mail/jobs.py),
[Postgres queue](../packages/py/db/src/db/accessors/mail_job.py).

Sync stores the provider cursor and last state per account. The index holds metadata, shortened
text versions and attachment metadata. The original view retrieves supported originals on demand
from the provider read-only and does not store them. A successful sync with new mails queues a
job for missing AI summaries. The mail index and chat history are application data in Postgres.
Fernet is limited to credential payloads. Removing an account deletes the local credentials,
indexed mails, summaries, actions, jobs and sync state. The mails remain at the provider.
[Sync](../apps/api/src/api/mail/sync.py),
[Mail model](../packages/py/db/src/db/models/mail_message.py),
[Remove account](../apps/api/src/api/routers/api/v1/mail/accounts.py).

Jobs remain in the database even if the API process stops. Processing pauses during a stop.
After `MAIL_SYNC_STALE_MINUTES` (default ten minutes), a worker can reclaim an orphaned job.
In the Studio probe on 13.11.2026 the same process was still running at the end of the
31-minute idle window. [Measurements](superpowers/probes/2026-11-13-studio-proben.md).

## Deployment in Mistral Studio

1. Merge the approved commit into `main` on the GitHub repository configured as `origin`. The
   GitHub Actions in this repository check code, tests and secrets. [CI](../.github/workflows/ci.yml).
2. Configure runtime values and secrets in Studio. Runtime configuration comes from Studio; the
   deploy copy holds no `.env`. In particular, check access to the API module and the intended Studio
   workspace. liam-e is designed for a single user. The versioned API relies on gateway login
   and access restrictions. [API access rule](../apps/api/src/api/routers/api/v1/__init__.py),
   [Security policy](../SECURITY.md).
3. Run `mistral login`, then `bash tools/deploy.sh <commit>` from a checkout of this
   repository. The commit must be on `origin/main`. `mistral.json` carries no `deployment`
   block, so the script reads `<organization-id>`, `<workspace-id>` and `<app-id>` from the
   git-ignored file `mistral.deployment.json` at the checkout root, or from the file that
   `LIAM_E_DEPLOYMENT_FILE` names:

   ```json
   {"organizationId": "<organization-id>", "workspaceId": "<workspace-id>", "appId": "<app-id>"}
   ```

   Without that file the script stops, because a deploy without the block creates a new app.
   Disk deploy and probe staging uses a private directory under `$XDG_CACHE_HOME/liam-e`
   (default `$HOME/.cache/liam-e`) or an explicit `TMPDIR`. The CLI receives the private
   directory as its own `TMPDIR` and the wrapper removes it on exit. A `.git` entry anywhere
   above the staging directory stops the deploy before any CLI request. Allocate staging
   for a sandboxed release preflight before launching the sandbox, as shown below.
   It clones the commit into a temporary directory outside the working tree (tracked files
   only, so no `.env`), writes the block into that copy's `mistral.json`, checks with
   `mistral apps list` that the app exists and runs `mistral deploy --from-disk` there without
   `--yes`. Check the target the CLI displays. The copy cannot push and is removed afterwards.
   A plain `mistral deploy` in another checkout creates an app of its own, which is how a
   separate installation starts. `--from-disk` is experimental in the CLI;
   [Publication](publishing.md#deploying-without-ids-in-the-repository) describes the way back.
   [Script](../tools/deploy.sh), [Manifest](../mistral.json),
   [Studio deployment](https://docs.mistral.ai/studio/apps/deploy).
4. Through the manifest, Studio provides the API under `/api`, web under `/` and managed
   Postgres. The API module uses injected `POSTGRES_*` values unless `DATABASE_URL` is set.
   Its pre-start step waits for Postgres and runs Alembic to `heads`. Check module status in
   Studio, API startup logs with `mistral apps logs api` and `/api/health` at the authenticated
   gateway. Test web, sync and confirmed actions with synthetic data in a designated test
   workspace. [DB settings](../packages/py/env/src/env/db.py),
   [Pre-start](../packages/py/cli/src/cli/commands/pre_start.py),
   [Migrations at startup](../packages/py/cli/src/cli/commands/migrations.py),
   [Health](../apps/api/src/api/routers/api/internal/health.py).

**Upgrading to the mail search columns.** The migration `4e689517385f` needs PostgreSQL 16 or
later and creates the `pg_trgm` extension (`CREATE EXTENSION IF NOT EXISTS pg_trgm`). `pg_trgm` is
a trusted extension that ships with PostgreSQL, so the database owner may create it without being
a superuser; a managed service may still restrict it. If the database refuses the extension or is
older, the migration fails without changing anything and the API does not start: create the
extension as an administrator, then start again. This has been checked on PostgreSQL 16.4 and
16.16, the major version of the self-hosted stack and of CI; it has not yet been checked on
Studio's managed Postgres. The upgrade rewrites `mail_message` once and builds three indexes: on
60,000 synthetic mails it took about a minute and a half and the table with its indexes grew from
487 MB to 1,055 MB. The app is not reachable during that step, so take a backup first and expect
a longer first start.

**Rolling back past the Graph inbox check.** While a Microsoft account works through the inbox
check that follows a Graph delta reset, its sync cursor starts with `inbox-check:`. Releases
without that check refuse such a cursor as an invalid delta link, so every sync of the account
fails. Before deploying such a release, strip the prefix in the app's database:
`UPDATE mail_sync_state SET cursor = substr(cursor, strpos(cursor, '|') + 1) WHERE cursor LIKE 'inbox-check:%';`
The account then continues from its Graph delta link without the check.
[Graph sync](../apps/api/src/api/mail/sync_graph.py), [Worker and sync](agents/worker-and-sync.md).

**Upgrading or rolling back across the preference recipient binding.** Revision `714a0719a474`
binds preference opt-ins and turns that loaded preferences to a model recipient. Code from before
it cannot tell recipients apart, so do not run old and new replicas side by side: stop (drain)
every older API and worker before the new release's pre-start runs the migration (and so before it
serves chat). The revision takes the preference lock `380038` before its first table change, so a
turn that is still finishing waits instead of deadlocking. The database still guards a mixed
window: the legacy flags stay false, and any settings write by older code ends every grant.
Rolling back below it is supported but keeps no consent: it turns both opt-ins off, revokes the
turns that loaded preferences and makes their conversations impossible to continue (their history
may carry preferences granted for another recipient); after upgrading again the owner opts in
again and starts new conversations. Databases migrated by an unreleased draft of this binding
(revisions `41d0babf1b41`, `38dd36890196`, `5d8865caf72b`, `a7ccf835debf`) are refused by Alembic;
recreate such a development database. [Preferences](agents/preferences.md).

Studio provides the app and its API. Releasing operations as MCP tools is a separate step.
The full OpenAPI also includes operations that perform actions. For HTTP connectors follow
the read-only allowlist in the [agent rules](../AGENTS.md#security) and the
[MCP inventory](../apps/api/tests/test_mcp_exposure.py).

### Sandboxed release preflight

Define this function in a Bash shell outside the sandbox. Start in the release checkout at
the revision to check, with a home directory outside the shared system temporary directory.
The helper checks the staging ancestry and creates a `0700` directory under
`$HOME/.cache/liam-e`. The function sets `TMPDIR` before it creates the checkout or starts
the sandbox launcher, and removes the staging directory when the launcher exits.

```bash
sandboxed_release_preflight() (
  staging="$(env -u TMPDIR -u XDG_CACHE_HOME python3 -I tools/deploy_temp.py liam-e-preflight)" || exit
  trap 'rm -rf -- "$staging"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  export TMPDIR="$staging"
  git clone --quiet --no-local -- . "$TMPDIR/checkout" || exit
  cd -- "$TMPDIR/checkout" || exit
  "$@"
)
```

Pass your sandbox launcher and its arguments to `sandboxed_release_preflight`. Run the
launcher in the foreground. If it sets its own working directory or environment, give it
the current checkout and a temporary directory writable inside the sandbox.

On Linux, `sandbox_workspace_write.exclude_slash_tmp=true` removes the host `/tmp` from
Codex's default writable roots. Codex 0.149.0 can still mount a protected `.git` at an
exported `TMPDIR` that it treats as a writable root. The staging helper rejects that
marker. [Codex configuration reference](https://developers.openai.com/codex/config-reference/),
[Codex writable-root selection](https://github.com/openai/codex/blob/rust-v0.149.0/codex-rs/protocol/src/permissions.rs),
[Linux metadata mounts](https://github.com/openai/codex/blob/rust-v0.149.0/codex-rs/linux-sandbox/src/bwrap.rs).

Use a private, marker-free guest `/tmp` for the Gitless staging check. This Linux example
uses Bubblewrap, system Bash and Python 3, and requires permission to create namespaces.
It mounts the checkout read-only, isolates the network, and verifies that the helper
creates a `0700` directory inside the guest `TMPDIR`.

```bash
gitless_staging_check() {
  bwrap --unshare-all --die-with-parent --clearenv \
    --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind /lib /lib \
    --ro-bind-try /lib64 /lib64 --dev /dev \
    --ro-bind "$PWD" /checkout --tmpfs /tmp --setenv TMPDIR /tmp \
    --chdir /checkout /bin/bash -eu -c '
      test ! -e "$TMPDIR/.git"
      stage="$(/usr/bin/python3 -I tools/deploy_temp.py liam-e-preflight-check)"
      test -d "$stage"
      test "$(/usr/bin/stat -c %a "$stage")" = 700
      printf "Gitless staging check passed.\n"
    '
}
sandboxed_release_preflight gitless_staging_check
```

The guest `/tmp` disappears with the sandbox. The outer function removes its checkout
after the launcher exits.
