# Self-hosting liam-e

liam-e can run without a Mistral account on your own server. You get the same app as in
Mistral Studio, signed in through your own OIDC identity provider and with an open chat model on any
OpenAI-compatible server. This guide covers [`compose.selfhost.yaml`](../compose.selfhost.yaml),
which is the supported way to run it. The design behind it is in
[the self-hosting design](superpowers/specs/2026-12-12-self-hosting-design.md).

Self-hosting moves duties to you that Studio otherwise covers: the identity provider, TLS, backups,
updates and the server itself. Read [What you are responsible for](#what-you-are-responsible-for)
before you put real mail into it.

Before connecting mail, run the [synthetic model checks](../tools/model_checks/README.md)
to test the workflows you plan to use.

## What runs

| Service | Image | Role |
| --- | --- | --- |
| `caddy` | `caddy:2.11-alpine` | The only service with published ports (80 and 443). TLS through Let's Encrypt for `LIAM_DOMAIN`; checks browser sign-in through oauth2-proxy and passes the public MCP routes below directly to the API. The three app icons are served without sign-in. |
| `oauth2-proxy` | `quay.io/oauth2-proxy/oauth2-proxy` | OIDC client of your identity provider; handles `/oauth2/*` (sign-in, callback, sign-out). |
| `api` | built from `deploy/docker/Dockerfile.api` (`api` target) | FastAPI with the mail worker, `DEPLOYMENT_PROFILE=selfhosted`. |
| `web` | built from `deploy/docker/Dockerfile.web` (`runtime` target) | The web app; calls `/api` on its own origin. |
| `db` | `pgvector/pgvector:0.8.0-pg16` | Postgres with pgvector, data in the `db-data` volume. |
| `migrate` | same as `api` | Runs `alembic upgrade heads` on every start and exits. |
| `ollama` | `ollama/ollama` | Optional model server, only with `--profile ollama`. |

The API trusts a browser identity only when Caddy forwards it with the shared proxy secret and the OIDC
subject of the bound owner. Caddy removes any `X-Auth-Request-*` and `X-Liam-Proxy-Secret` header a
client sends before it asks oauth2-proxy. The details are in
[providers-and-operations.md](providers-and-operations.md#credentials-and-configuration) under
"Sign-in when self-hosted".

## Requirements

- A Linux server with Docker Engine and the Compose plugin (BuildKit), about 4 GB RAM for the app
  without a model, and ports 80 and 443 reachable for the TLS certificate.
- A DNS name for the app, `LIAM_DOMAIN`, pointing at the server.
- An OIDC identity provider you already run or use. None is shipped.
- An OpenAI-compatible chat model server, local or remote. The model evaluation in #252 accepted
  Inkling 2 mini (SQ-15 quantization, 32k context) at about 16 GB VRAM; smaller models failed
  tool selection or JSON output. The Mistral API remains usable as a model server too.

## 1. Register the OIDC client

At your identity provider, create a confidential OIDC client (authorization code flow with PKCE):

- Redirect URI: `https://<LIAM_DOMAIN>/oauth2/callback`
- Scopes: `openid email profile`
- Note the issuer URL, the client ID and the client secret.

Limit sign-in to yourself at the provider as well, for example with a group that only you are in.
Name that group in `OIDC_ALLOWED_GROUPS` and enable the `groups` scope for the client at your
provider. The stack requests that scope when the setting is filled in.

You also need your own subject, the `sub` claim the provider issues for your account. Many providers
show it on the user's page. Otherwise start the stack with any placeholder subject, sign in, and
open `https://<LIAM_DOMAIN>/oauth2/userinfo`: oauth2-proxy shows the `user` value, which is the `sub`
claim. Put it into `SELFHOST_OWNER_SUBJECT` and restart. The app refuses every other subject with
403.

## 2. Create the secret files

Secret values never go into the compose file or the `.env`. Each one is a file under
`deploy/selfhost/secrets/` (git-ignored and excluded from image builds). Write them without a
trailing newline (oauth2-proxy requires that for the client secret):

```bash
cd deploy/selfhost
mkdir -m 0700 secrets && mkdir -m 0755 secrets/mail secrets/optional
rand() { python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")'; }
key() { python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode(), end="")'; }
rand > secrets/postgres_password
rand > secrets/selfhost_proxy_secret
key  > secrets/mail_token_encryption_key
key  > secrets/oauth2_proxy_cookie_secret
IFS= read -rsp 'OIDC client secret: ' oidc_client_secret &&
  printf '%s' "$oidc_client_secret" > secrets/oidc_client_secret
printf '\n'
unset oidc_client_secret
chmod 0444 secrets/*_*
```

The containers run as their own users, so the files must be world-readable. The `0700` folder keeps
other users on the host out.

| File | Used by | Note |
| --- | --- | --- |
| `postgres_password` | `db`, `api`, `migrate` | Set once: Postgres stores it in the volume on first start. |
| `mail_token_encryption_key` | `api` | Fernet key for stored mail credentials. **Back it up**: without it, connected accounts cannot be decrypted. |
| `selfhost_proxy_secret` | `caddy`, `api` | At least 32 characters; shared between Caddy and the API. |
| `oauth2_proxy_cookie_secret` | `oauth2-proxy` | 32 random bytes, base64 encoded. |
| `oidc_client_secret` | `oauth2-proxy` | From your identity provider. |
| `mail/<name>-app-password` | `api` | Operator alternative for an IMAP account's app password, see [Connect mail](#4-connect-mail). Not needed when the password is entered in the app. |
| `optional/…` | `api` | Own OAuth client secrets or a model server key, named in the `.env` as `/run/secrets/optional/<file>`. |

Every setting the app marks as a secret can be given as a file this way: `<NAME>_FILE` names the file
([providers-and-operations.md](providers-and-operations.md#credentials-and-configuration)).

## 3. Configure and start

```bash
cp deploy/selfhost/env.example deploy/selfhost/.env
# fill in LIAM_DOMAIN, OIDC_*, SELFHOST_OWNER_SUBJECT, LLM_BASE_URL, LLM_CHAT_MODELS
docker compose --env-file deploy/selfhost/.env -f compose.selfhost.yaml up --build --detach --wait
```

Open `https://<LIAM_DOMAIN>`: you are sent to your provider, and after sign-in the app opens.

For two self-hosted checkouts on the same Docker host, give the second one a distinct
`COMPOSE_PROJECT_NAME` in `deploy/selfhost/.env`. Use that name for every operation on that
checkout. Keep the existing project's name to retain access to its volumes. Set distinct
`LIAM_HTTP_PORT` and `LIAM_HTTPS_PORT` values for the second stack to avoid port conflicts.

The model server settings:

- `MAIL_CHAT_CONTEXT_TOKENS` sets the [chat context window](agents/chat.md#chat-context-window)
  in tokens (default 32,768, including 2,048 reserved for the reply). On the Docker host, use
  the account that manages the stack. Check the context allocated to each chat model on the
  server, set the smallest value in `deploy/selfhost/.env`, then run the Compose command above
  from the repository root. For example, use 65,536 if every configured chat model is allocated
  at least that many tokens. The larger budget keeps more history and tool output. When needed,
  the app shortens older history first and then current tool results, keeping mail references
  and pagination where they fit. The app estimates token use. Lower the setting if the server still
  cuts off long requests. To restore the default, clear the value and run the same command again.
- `LLM_BASE_URL` is the server's base URL including `/v1`, for example
  `http://192.0.2.10:8080/v1` for a server elsewhere on your network.
- Plain `http` to a host other than localhost needs `LLM_ALLOW_INSECURE_HTTP=true`, because prompts
  and mail text travel unencrypted. Use it only on a network you trust.
- Inside the stack, `localhost` is the API container, not the server. Reach a model server on the
  Docker host through its address on the Docker network or the host's LAN address.
- With `--profile ollama`, set `LLM_BASE_URL=http://ollama:11434/v1` and
  `LLM_ALLOW_INSECURE_HTTP=true`, then pull a model with
  `docker compose ... exec ollama ollama pull <model>`. A GPU needs a device reservation in an
  override file; see the Docker documentation on GPU access.

## Speech (optional)

Dictation and read-aloud work with any speech server that offers OpenAI's
`/v1/audio/transcriptions` and `/v1/audio/speech`, for example [Speaches](https://speaches.ai)
(faster-whisper for recognition; Kokoro or Piper for speech) or vLLM serving open Voxtral weights.
Without `AUDIO_BASE_URL` both stay off.

- `AUDIO_BASE_URL` includes `/v1`. As with the model server, plain `http` to another host needs
  `AUDIO_ALLOW_INSECURE_HTTP=true`: recordings and reply text travel unencrypted.
- `AUDIO_STT_MODEL` and `AUDIO_TTS_MODEL` are the server's model IDs, for example
  `Systran/faster-whisper-small` and `speaches-ai/Kokoro-82M-v1.0-ONNX`. The app sends only these
  two. Speaches loads a model only after it was downloaded on the server (`speaches-cli model download <id>`).
- `AUDIO_TTS_VOICE_DE` and `AUDIO_TTS_VOICE_EN` are the voices for German and English replies, for
  example `af_heart` for English with Kokoro. They are the only voices the settings offer. One speech
  model serves both languages: pick one that has a voice for each language you use (Kokoro has no
  German voice).
- An optional key goes into a file under `secrets/optional/`, named in `AUDIO_API_KEY_FILE`.

Then run the device check under „Einstellungen → Audio“: it sends a German and an English
synthetic sample to recognition and a sample sentence per configured voice to speech, and stores
which languages passed. Dictation and read-aloud turn on only after it passed, and only work in
the languages that passed. The pace setting is
sent as OpenAI's `speed`.

### Voice mode (optional)

In voice mode you talk with the chat: your words appear while you speak, a pause ends your turn, and
the reply is spoken sentence by sentence. It needs the speech server above for the replies and a
second server that recognizes speech while it streams, with an OpenAI-style WebSocket at
`/v1/realtime?intent=transcription`. The app was built for llama.cpp's `llama-server`
([server documentation](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md))
with Voxtral Mini Realtime. Nothing goes to Mistral's API.

- `AUDIO_REALTIME_BASE_URL` includes `/v1` and is written with `https` or `http`; the app derives the
  WebSocket address. Plain `http` to another host needs `AUDIO_REALTIME_ALLOW_INSECURE_HTTP=true`.
- `AUDIO_REALTIME_MODEL` is the server's model ID (`--alias` in llama.cpp): letters, digits and `._:/-`.
- `AUDIO_REALTIME_SILENCE_MS` is the pause that ends your turn, 500 ms by default. Raise it if you
  are cut off while thinking; every reply then starts that much later.
- An optional key goes into a file under `secrets/optional/`, named in `AUDIO_REALTIME_API_KEY_FILE`.

The server command, with the model files of the evaluation on 15 December 2026 (#258):

```bash
llama-server --host 127.0.0.1 --port 8080 --alias voxtral-realtime --temp 0 \
  -m Voxtral-Mini-4B-Realtime-2602-Q8_0.gguf --mmproj mmproj-Voxtral-Mini-4B-Realtime-2602-Q8_0.gguf
```

The evaluation ran llama.cpp b13331 with the model and its `mmproj` file, both Q8_0, on a consumer
GPU with 12 GB; Voxtral used about 5 GB of its memory. `--temp 0` is required: with the default
sampling the same recording gave different texts and twice as many errors. The first words came about
1.5 s after speech began, the last ones about 0.3 s after it ended. Host, port, alias and file names
are examples. A server on the same machine is not `127.0.0.1` for the containers: let it listen on an
address they reach, and keep that address off public networks or set a key.

The app finds the pauses itself on the CPU (Silero VAD), because the server reports none. llama.cpp
documents no language setting for this model, so it can answer in the wrong language when speech is
unclear.

Then run the device check again: it also sends both synthetic samples through a live session. Voice
mode turns on once a language passed the live recognition and the speech check, and only works in
such languages. Without the settings or the check it stays off, and the audio settings say what is
missing.

## Notifications on your devices (optional)

liam-e can notify a browser or the installed web app when something new happens, for example when
an account needs a new sign-in, even while the app is closed. It uses Web Push: the API sends an
encrypted message to the push service of the browser's maker, which wakes the device. Without the
three settings below this stays off, and the list of notifications in the app works unchanged.

Create a key pair once. The private key is a secret file; the last command prints the public key:

```bash
cd deploy/selfhost
openssl ecparam -name prime256v1 -genkey -noout -out secrets/optional/push_vapid_private_key
chmod 0444 secrets/optional/push_vapid_private_key
openssl ec -in secrets/optional/push_vapid_private_key -pubout -outform DER 2>/dev/null |
  tail -c 65 | base64 | tr -d '=\n' | tr '/+' '_-'
```

Then set in `deploy/selfhost/.env` and start the stack again:

- `PUSH_VAPID_PRIVATE_KEY_FILE=/run/secrets/optional/push_vapid_private_key`
- `PUSH_VAPID_PUBLIC_KEY` is the printed line.
- `PUSH_VAPID_SUBJECT` is a `mailto:` address at which a push service can reach you about your
  server, or the `https://` address of your site without a path. Push services refuse requests
  without one.

On each device, open „Einstellungen → Benachrichtigungen“, choose „Auf diesem Gerät einschalten“
and allow notifications when the browser asks. „Test senden“ sends one to that device.

- **iPhone and iPad** receive notifications only in the app on the Home Screen, from iOS and iPadOS
  16.4 on ([WebKit](https://webkit.org/blog/13878/web-push-for-web-apps-on-ios-and-ipados/)): in
  Safari choose „Teilen“ → „Zum Home-Bildschirm“, open liam-e from there and turn them on.
- **Outbound access.** The `api` container needs outbound HTTPS to the push services of the
  browsers you use, for example `fcm.googleapis.com` (Chrome),
  `updates.push.services.mozilla.com` (Firefox), `*.push.apple.com` (Safari, iPhone, iPad) and
  `*.notify.windows.com` (Edge). The address comes from the browser; the app sends only to public
  `https` addresses and follows no redirect.
- **What a message holds.** By default only the kind and the count („Für ein Konto ist eine neue
  Anmeldung nötig.“), never a sender, subject or mail text. With „Details auf dem Sperrbildschirm
  zeigen“ that device also gets the name of the account concerned. The message is encrypted for the
  device; the push service sees the device's address, the time and the size.
- **Stored data.** Up to 20 devices; each subscription is stored encrypted with
  `mail_token_encryption_key`. A device whose push service reports it gone is removed after that
  one attempt.
- **Keep the key pair.** A new one ends every subscription: each device has to turn notifications on
  again. Its settings page shows it as off until then, and the app sends it nothing.
- With a key pair that does not belong together, or a contact in another form, notifications stay
  off and the `api` log says `push=misconfigured` with the reason, never the value.

## 4. Connect mail

On the Accounts page you can turn the import of older mail on or off for each account and
choose how far back it goes. Accounts without a custom span use `MAIL_BACKFILL_DAYS` from
`deploy/selfhost/.env` (365 by default). Zero stops the import for every account. Shortening
the span or stopping the import keeps mail already indexed.

Once the mail worker and model are configured, an operator can set
`MAIL_CLASSIFICATION_ENABLED=true` in `deploy/selfhost/.env` on the self-hosted server. Run the
Compose startup command from the repository root on that server to apply it. The model
classifies indexed inbox and archive mail in the background. Set the value to `false` and run the
same command to stop future passes. Existing classifications stay in the index.

- **IMAP (iCloud, Yahoo and others).** Enter the account's app password directly in the app's
  connect form; liam-e checks the login and stores the password encrypted, and no secret file is
  needed. As the operator alternative, write the app password into
  `deploy/selfhost/secrets/mail/<name>-app-password` (for example `yahoo-app-password`, lowercase
  letters, digits and hyphens) and pass that name as `password_secret` through the API; the file
  is read on every use, so replacing it rotates the password without reconnecting. Own
  server names go into `MAIL_IMAP_ALLOWED_HOSTS`.
- **Gmail and Outlook.** Register your own OAuth client with the redirect URI
  `https://<LIAM_DOMAIN>/api/v1/mail/accounts/oauth/<google|microsoft>/callback`, set its client ID
  in the `.env`, and its secret as a file under `secrets/optional/` named in
  `MAIL_OAUTH_GOOGLE_CLIENT_SECRET_FILE` or `MAIL_OAUTH_MICROSOFT_CLIENT_SECRET_FILE`.
- **Calendars** come in as ICS subscriptions, or from Google through your own sign-in (#259). Studio
  connectors (Gmail, Outlook and Google Calendar through Mistral) do not exist when self-hosted.

### Classification concurrency

The API reads `MAIL_CLASSIFICATION_CONCURRENCY` at startup. It accepts `1` (default), `2` and
`4` (maximum). With the mail worker and classification enabled, first measure the current model
route at `1`. After rollout approval, start production at `2`. Consider `4` only after measuring
capacity on the configured local model and getting approval for the increase.

On the self-hosted server, use the account that manages the stack. From the repository root, add
the setting below to the `api` service in a local `compose.override.yaml`.

```yaml
services:
  api:
    environment:
      MAIL_CLASSIFICATION_CONCURRENCY: "2"
```

Run this command to apply the override to the API service.

```bash
docker compose --env-file deploy/selfhost/.env -f compose.selfhost.yaml -f compose.override.yaml up --build --detach --wait api
```

To roll back to serial classification, set the value in the override to `"1"` and run the same
command. Existing classifications stay in the index.

Compare equal time windows using aggregate pending counts, new classification rows per minute,
peak concurrent requests at the model server, request duration and timeout or error counts by
status. Summary queue wait and completion latency show whether the model has capacity for both
workloads. Inserts can come from summaries too, so count them as overall classification progress.
Use counts, durations and fixed error codes in reports. Keep message identifiers, headers, bodies
and model payloads out of logs and reports.

## 5. Connect Google Calendar (optional)

Google Calendar uses the same Google OAuth client as Gmail (`MAIL_OAUTH_GOOGLE_CLIENT_ID` and its
secret file) and `MAIL_TOKEN_ENCRYPTION_KEY`. In the Google Cloud project of that client:

1. Enable the Google Calendar API.
2. Add the scopes `calendar.calendarlist.readonly` and `calendar.events` to the consent screen.
3. Add the redirect URI `https://<LIAM_DOMAIN>/api/v1/calendar/google-account/callback`.

Then sign in under "Settings → Calendar → Google account for calendars" and choose the calendars
under "Connect Google Calendar". The grant is stored Fernet-encrypted in
`google_calendar_connection`; removing the sign-in forgets it locally only. It is not revoked at Google, because Google would
revoke the grant of the whole OAuth client and Gmail would stop too; to end it there, remove the
app under "Third-party apps" in your Google account (this also ends its Gmail access). Changes to events still need your confirmation in the calendar or on a proposal card.
Without the client settings the option stays hidden.

## 6. Connect Google Tasks (optional)

Google Tasks has its own OAuth settings and its own grant, separate from mail and calendar. You can
use the same Google OAuth client as for Gmail or a second one. In the Google Cloud project of that
client:

1. Enable the Google Tasks API.
2. Add the scope `https://www.googleapis.com/auth/tasks` to the consent screen.
3. Add the redirect URI `https://<LIAM_DOMAIN>/api/v1/google-tasks/callback`.

Store the client secret and a new encryption key for the Tasks tokens as files:

```bash
cd deploy/selfhost
IFS= read -rsp 'Google Tasks client secret: ' tasks_secret &&
  printf '%s' "$tasks_secret" > secrets/optional/google_tasks_oauth_client_secret
printf '\n'
unset tasks_secret
# Keeps an existing key: a new one would make a stored grant unreadable.
[ -s secrets/optional/google_tasks_token_encryption_key ] ||
  python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode(), end="")' \
    > secrets/optional/google_tasks_token_encryption_key
chmod 0444 secrets/optional/google_tasks_*
```

Then set in `deploy/selfhost/.env` and start the stack again:

- `GOOGLE_TASKS_OAUTH_CLIENT_ID` is the client's ID.
- `GOOGLE_TASKS_OAUTH_CLIENT_SECRET_FILE=/run/secrets/optional/google_tasks_oauth_client_secret`
- `GOOGLE_TASKS_TOKEN_ENCRYPTION_KEY_FILE=/run/secrets/optional/google_tasks_token_encryption_key`

Connect under „Einstellungen → Aufgaben“ and choose the lists. Back up the key with the other
secrets: without it you have to connect again. Disconnecting removes the local grant and the cached
lists only. To revoke it at Google, remove the app under "Third-party apps" in your Google account.
That revokes the grant of the whole OAuth client: if you reuse the Gmail client, Gmail and Google
Calendar access ends too. This path has not been tested live against Google with a self-hosted
installation.

## 7. Connect an MCP client (optional)

In **Settings → Outside access**, turn on the switch and save the mail accounts you want to
share. The initial selection is empty. Add `https://<LIAM_DOMAIN>/api/mcp` to your MCP client
as a Streamable HTTP server with OAuth. Start sign-in there, sign in through your usual OIDC
provider and check both the client name and the redirect host before allowing access. Only
approve a sign-in you started. Claude Code uses a local callback with a changing port. A live
sign-in with that client remains to be checked after release.

Every connected client can list, search, count and read indexed inbox mail from the selected
accounts. Changes to the selection apply to every client. The client and its model can keep
what they read. Use a session without tools that can change or send data. In **Connected MCP
clients**, revoke access for one client to remove its registration. Turning off outside access
disconnects all clients. Turning it back on requires fresh consent.

If you replace Caddy, preserve the public host and pass only the following paths directly to
the API without OIDC, cookies, proxy secret or identity headers. Preserve the Bearer header
for the MCP transport.

- `/api/mcp`
- `/.well-known/oauth-protected-resource/api/mcp`
- `/.well-known/oauth-authorization-server`
- `/api/oauth/register`
- `/api/oauth/token`

Also serve `GET` and `HEAD` of `/app-180.png`, `/app-192.png` and `/app-512.png` from the web app
without sign-in. iOS loads the home screen icon without the session cookie and shows a letter if it
is redirected. After changing the proxy, remove the app from the home screen and add it again.

Keep `/api/oauth/authorize`, `/mcp-consent`, the settings and every other app route behind
sign-in. Preserve the authorization GET query across login. Restrict consent to the configured
origin, block framing and keep query strings, headers, bodies and redirect locations out of logs.
Only liam-e issues MCP tokens. The proxy login identifies the owner. See the [protocol and
token lifetimes](mcp.md#self-hosted-oauth).

## What is different from Studio

- No Studio connectors, no agent read facade (`/api/agent-read` stays closed), no log
  export unless you set `TELEMETRY_ENABLED=true`. Without a `TELEMETRY_ENDPOINT` of your own the
  export then goes to Mistral's public endpoint, where it stays idle without a `MISTRAL_API_KEY`.
  With the key set it travels as the bearer, and only to the API origin that `MISTRAL_BASE_URL`
  names — or, for the default endpoint, Mistral's public API origin, which always counts as
  Mistral's; a `TELEMETRY_ENDPOINT` of your own receives no credential.
- Dictation and read-aloud need your own speech server (see "Speech"); live voice mode also needs a
  streaming recognizer (see "Voice mode").
- Model prices are not shown; the model list holds exactly `LLM_CHAT_MODELS`.

## Backups

The database holds the mail index, chat history and encrypted credentials. Write backups to a
folder **outside the checkout**: files inside it are part of the build context. Build exclusions
for `*.dump` and `*.partial` are a fallback for the names used below.

```bash
(
  set -e
  backups=/path/outside/the/checkout   # replace with your backup folder
  mkdir -m 0700 -p "$backups"
  umask 077
  partial=$(mktemp "$backups/liam-e-$(date +%Y%m%dT%H%M%S)-XXXXXXXX.partial")
  trap 'rm -f -- "$partial"' EXIT
  docker compose --env-file deploy/selfhost/.env -f compose.selfhost.yaml exec -T db \
    pg_dump -U liam -d liam_e --format=custom > "$partial"
  mv -- "$partial" "${partial%.partial}.dump"
)
```

Restore into an empty stack with `pg_restore -U liam -d liam_e --clean --if-exists` through
`exec -T db`. Keep `deploy/selfhost/secrets/` backed up separately and encrypted: the dump is useless
for mail accounts without `mail_token_encryption_key`, and anyone with both can read your mail
credentials.

## Updates

```bash
git pull
docker compose --env-file deploy/selfhost/.env -f compose.selfhost.yaml up --build --detach --wait
```

`migrate` applies new migrations before the API starts. Take a backup first. The default Compose
project is `liam-e-selfhost`, separate from the development stack in `compose.yaml`, so commands
for one never touch the other's containers or volumes. Images are pinned by
digest in the compose file; updating them is a change to that file.

The update that adds the mail search columns rewrites the mail index once, so `migrate` runs
longer than usual (about a minute and a half per 60,000 mails in a test) and the index takes about twice
the space. It creates the `pg_trgm` extension, which the `db` image includes
([details](providers-and-operations.md)).

Google calendars connected through the own sign-in before PR #301 used a different connection
identity: after that update they show "Verbindung prüfen". Remove them under "Settings → Calendar"
and connect them again with "Connect Google Calendar". The calendar view no longer shows their
events, and removing the Google sign-in stops them as well.

Speech checks stored before the update for #298 recorded the speech server differently: after that
update they count as checks for another server. Run the device check under „Einstellungen → Audio“
again before using dictation or read-aloud.

## What you are responsible for

- **The identity provider**: who can sign in, multi-factor authentication, and that only your
  subject is bound in `SELFHOST_OWNER_SUBJECT`.
- **TLS and exposure**: only Caddy should be reachable; keep ports 3000, 3001, 4180 and 5432
  closed. Caddy renews certificates automatically when ports 80 and 443 are reachable.
- **Secrets**: the files under `deploy/selfhost/secrets/`, their backups and rotation. A leaked proxy
  secret together with network access to the API would bypass sign-in.
- **Backups and updates**, including security updates of the host and Docker.
- **The model server**: where mail text goes when the agent or a summary runs.

## Checking the stack

`bash tools/selfhost_smoke.sh` starts an isolated Compose project with temporary synthetic secrets
and mock OIDC and chat servers. It checks the published ports, deep-link sign-in, owner-only API
access, the public MCP routes, a chat turn and proxy log filtering. It uses Docker Compose, curl, jq and Python 3. CI runs
it on ready pull requests. Real identity providers, public certificates and mail sync are outside
this test.
