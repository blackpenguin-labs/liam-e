# Self-hosting with open models: inventory and decisions

Status: draft for the owner's review, 2026-12-12. Nothing here is implemented yet.

## Goal

liam-e can run **outside Mistral Studio**, on the owner's own machine or server, with **open
models** served by a model server that runs locally or on another host. Mistral Studio stays a
**fully supported** deployment target; the Studio path must not change behaviour. Self-hosted audio
(dictation, read-aloud, ideally voice mode) is wanted but optional.

Non-goals for now: multi-user support, a hosted SaaS offering, and rewriting the existing IMAP/SMTP
and own-OAuth mail adapters. The adapters themselves need no Studio; what they still depend on is
credential retrieval: IMAP app-password accounts resolve their secret reference through Studio, so
they need the local resolver from D4 before they work self-hosted.

## Inventory: where liam-e depends on Mistral today

| # | Coupling | Where | Without Studio today |
| --- | --- | --- | --- |
| 1 | **Chat model** for the agent, mail summaries and preference extraction, via the `mistralai` SDK: `chat.stream_async` (tools, `tool_choice="none"` on the last round, `reasoning_effort`, thinking chunks) and `chat.complete_async` (`response_format={"type": "json_object"}`) | `utils/mistral.py`, `api/mail/chat_client.py`, `api/mail/agent.py`, `api/mail/insights.py`, `api/preferences/extraction.py` | Needs a Mistral API key |
| 2 | **Model catalogue and prices**: `models.list_async()` plus a fixed table of Mistral model names and list prices | `api/mail/models_catalog.py` | Mistral-only |
| 3 | **Caller identity and owner binding**: the Studio gateway authenticates browsers; the app asks `GET {gateway}/v1/users/me` to tell the owner from API keys and compares against `AUDIO_STUDIO_OWNER` | `api/caller_identity.py`, `api/owner_access.py`, `api/routers/api/v1/__init__.py`, `env/gateway.py` | **No authentication at all**: without a gateway the versioned API is open to anyone who reaches it |
| 4 | **Workspace secrets**: settings marked `WorkspaceSecret` and IMAP app passwords (`password_secret`, resolved via `GET /v1/secrets/values`) | `env/_mistral_secrets.py`, `api/mail/secrets.py` | Settings fall back to environment and `.env`; IMAP secret references cannot be resolved |
| 5 | **Studio connectors**: Gmail mail connector, Google Calendar read and write | `api/mail/connectors.py`, `api/mail/connector_mailbox.py`, `api/calendar/google.py`, `api/calendar/google_write.py` | Unavailable. Gmail has an own-OAuth path; **Google Calendar has none** (ICS subscriptions still work) |
| 6 | **Audio**: transcription and speech against `https://api.mistral.ai` (Voxtral models), live voice over `wss://api.mistral.ai/v1/audio/{transcriptions,speech}/realtime`, Mistral voice catalogue | `api/audio/provider.py`, `api/audio/live_provider.py`, `api/audio/voices.py`, `env/audio.py` | Mistral-only, base URL hard-coded |
| 7 | **MCP sign-in** at `/api/mcp`: `StudioMcpReadVerifier` trusts Studio gateway tokens and `MCP_STUDIO_OWNER` | `api/mcp/access.py`, `api/mcp/verifier.py` | Falls back to `DenyReadAccess` (401), which is safe |
| 8 | **Managed Postgres** module | `mistral.json` | Any Postgres 16 with pgvector works; `compose.yaml` already runs one |
| 9 | **Telemetry and observability** default to Mistral endpoints | `env/telemetry.py`, `env/observability.py` | Export is inert without a credential; read is off by default |
| 10 | **Deployment**: `mistral.json`, `tools/deploy.sh` | repository root, `tools/` | `compose.yaml` exists but is a dev stack (seed data, dev servers, no auth, no TLS) |

## Decisions (proposed)

### D1. Two deployment profiles, chosen explicitly

A new setting `DEPLOYMENT_PROFILE` with `studio` (default) and `selfhosted`. Each seam below picks
its implementation from the profile once at startup; nothing guesses from the presence of
variables. The Studio profile keeps today's code paths, guarded by the existing tests.

### D2. Chat model behind a provider seam with an OpenAI-compatible backend

- A small `ChatProvider` interface with `stream()` and `complete()` that the agent, insights and
  preference extraction use instead of `mistral_client()` directly. Two implementations:
  `mistral` (today's SDK, default) and `openai_compatible` (any `/v1/chat/completions` server).
- Settings: `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_API_KEY` (secret, optional), `LLM_CHAT_MODELS`
  (allowed model IDs). The base URL may point to localhost or to another host, so the model can run
  anywhere.
- The model catalogue lists the configured models and shows no price for them.
- Mistral-specific parameters (`reasoning_effort`, thinking chunks) are sent only where the provider
  declares support.
- **Known gap:** Ollama's OpenAI-compatible endpoint does not accept `tool_choice`
  ([Ollama docs](https://docs.ollama.com/api/openai-compatibility)). The agent's last round must
  therefore be able to end without tools by omitting `tools` instead of sending `tool_choice="none"`.
- Recommended model servers: **vLLM** on a GPU host (tool calling with a Mistral parser,
  [vLLM docs](https://docs.vllm.ai/en/v0.22.0/features/tool_calling/)), **Ollama** or llama.cpp
  for smaller setups. Which open model is good enough for the agent's tool calls and JSON output is
  **not known yet** and is decided by an evaluation (see issues below), not assumed.

### D3. Authentication through a trusted reverse proxy with OIDC

Without the Studio gateway the app has no login. Proposal:

- A reverse proxy (Caddy or Traefik) terminates TLS and uses forward-auth with an OIDC provider
  (oauth2-proxy in front of an existing provider, or Authelia/Authentik).
- **Trust boundary.** The proxy strips every incoming identity header (and the proxy secret header)
  from client requests, and sets the identity header only after a successful authentication.
- The app accepts the authenticated user from the configured header **only** when the request also
  carries the shared proxy secret and comes from an allowed peer if a proxy address allowlist is
  configured. It compares the user with a new owner binding `SELFHOST_OWNER`. A missing, empty,
  repeated or otherwise ambiguous identity header is refused like a wrong one, so a misconfigured
  proxy fails closed.
- An `OwnerVerifier` / caller-identity implementation for the self-hosted profile replaces the
  Users API lookup; the Studio implementation stays as is.
- Outside agent access (`x-api-key` callers) stays **off** in the self-hosted profile at first.

**Identity provider (decided 2026-12-12):** liam-e uses an existing, separately run OIDC provider
(for example Pocket ID, Authelia or Authentik); the compose file ships none. Target setup:

- liam-e is registered as an OIDC client at the provider; access is limited to the owner at the
  provider (for example through the client's allowed groups).
- oauth2-proxy is that OIDC client and answers Caddy's `forward_auth` (or Traefik's ForwardAuth),
  passing the signed-in user upstream in its `X-Auth-Request-*` headers
  ([oauth2-proxy with Caddy](https://oauth2-proxy.github.io/oauth2-proxy/configuration/integrations/caddy)).
- `SELFHOST_OWNER` binds the OIDC subject (preferred over the email, which can change).

To verify during implementation: the exact claims the provider issues (subject, email, groups) and
the header names oauth2-proxy forwards with the chosen flags. Nothing in the app may depend on one
particular provider; the requirements are standard OIDC claims and the configured header.

### D4. Secrets from environment, `.env` or files

- `WorkspaceSecret` settings keep working from environment and `.env`; additionally support
  `<NAME>_FILE` pointing to a file (Docker or Podman secrets).
- IMAP accounts keep storing only a **reference**. In the self-hosted profile the reference
  resolves to an environment variable or a file under a configured secrets directory, so rotation
  still works without reconnecting.

### D5. Studio connectors are off; Google Calendar gets an own-OAuth adapter later

- The connector routes report "not available" in the self-hosted profile instead of failing.
- Gmail uses the existing own-OAuth path. Google Calendar falls back to ICS subscriptions until an
  own-OAuth calendar adapter exists (separate, later issue).

### D6. Postgres, telemetry, MCP

- Postgres runs as its own container (the pgvector image from `compose.yaml`) with a volume and a
  documented backup command.
- Telemetry export defaults to off in the self-hosted profile; the OTLP endpoint stays configurable.
- `/api/mcp` stays fail-closed (`DenyReadAccess`) in the self-hosted profile. A verifier against the
  same OIDC provider is a later step and relates to remote MCP clients (#54).

### D7. Audio behind a provider seam, self-hosted through OpenAI-compatible audio servers

- `AUDIO_PROVIDER` with `mistral` (default) and `openai_compatible`, plus `AUDIO_BASE_URL`,
  `AUDIO_API_KEY`, and model and voice settings.
- Dictation and read-aloud map to `/v1/audio/transcriptions` and `/v1/audio/speech`. Candidates:
  [Speaches](https://speaches.ai/) (faster-whisper for speech-to-text, Kokoro or Piper for speech),
  or vLLM serving open Voxtral weights for transcription.
- Live voice mode (decided 15 December 2026 after the evaluation in #258) keeps Mistral's realtime
  protocol in Studio and uses own servers when self-hosted: llama.cpp's
  `/v1/realtime?intent=transcription` for streaming transcription, pause detection in the API
  (Silero VAD on the CPU), and `/v1/audio/speech` per sentence for the reply. The recognizer sits
  behind an interface (`api/audio/recognizer.py`), so another one does not touch the turn logic.
  - Voxtral Mini 4B Realtime (Q8_0, llama.cpp b13331, about 5 GB of GPU memory on a 12 GB card) is the first
    target: 6 word errors in 304 synthetic German words and 2 in 76 words of one real speaker, against 9 and 2
    for Whisper large-v3-turbo (not streaming) and 11 and 3 for Nemotron 3.5 ASR Streaming. With
    added noise (10 dB) on the real speaker: 4, 3 and 9. The samples are small.
  - The final text came about 0.34 s after the end of speech, the first words about 1.5 s after its
    start. `--temp 0` is required. The server command is in
    [self-hosting.md](../../self-hosting.md#voice-mode-optional).
  - The documented events hold no pause detection and no language setting for this model.
  - vLLM's realtime endpoint for the same model
    ([recipe](https://recipes.vllm.ai/mistralai/Voxtral-Mini-4B-Realtime-2602.md)) stays **unverified**.
- Model validation is provider-specific today: `api/audio/capabilities.py` and `provider.py`
  accept only model IDs matching `^voxtral-…` (`MODEL_PATTERN`), and the voice catalogue is
  Mistral's. The OpenAI-compatible provider needs its own model and voice validation (configured
  allowlist, the same size and time bounds); switching the endpoint alone would make self-hosted
  models such as Whisper or Kokoro fail the existing checks.
- The device check (#228) must run against the configured self-hosted models, as it does today for
  Mistral models.

### D8. A production compose file for self-hosting

`compose.selfhost.yaml`: API (production image target), web, Postgres, reverse proxy with TLS and
forward-auth, migrations as a one-shot service, and optional profiles for a model server (vLLM or
Ollama) and an audio server. No seed data, worker enabled. A guide `docs/self-hosting.md` and a
smoke test (start, log in, sync an IMAP test account against a local test server, one chat turn).

## Issues

Created on 2026-12-12 after the owner's review, from the forms in `.github/ISSUE_TEMPLATE/`.

| Plan step | Issue | Title |
| --- | --- | --- |
| 2 | #251 | Chat provider seam with an OpenAI-compatible backend (D1, D2) |
| 2 | #252 | Eval: open models for agent tool calls and JSON output |
| 3 | #253 | Self-hosted authentication through a trusted OIDC proxy (D3) |
| 3 | #254 | Secrets and IMAP secret references without Studio (D4) |
| 3 | #255 | Studio connectors, telemetry and MCP in the self-hosted profile (D5, D6) |
| 4 | #256 | Production compose file and self-hosting guide (D8) |
| 4 | #257 | Self-hosted dictation and read-aloud through an OpenAI-compatible audio server (D7) |
| later | #258 | Eval: self-hosted live voice over a realtime endpoint (D7) |
| later | #259 | Google Calendar through own OAuth (D5) |

## Risks

- Open models may call tools less reliably than the Mistral models the agent was tuned with. The
  confirmation rule (nothing is sent or changed without a confirmed proposal) limits the damage, but
  answer quality may drop. The evaluation decides the recommended model.
- Self-hosting moves security duties to the operator: TLS, the identity provider, backups, updates.
  The guide must say so plainly.
- Every seam adds a second code path. Tests must cover both profiles, and the Studio profile must
  stay the default.
