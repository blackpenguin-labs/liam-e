<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-header-dark.png">
    <img alt="liam-e" src="docs/assets/readme-header-light.png" width="100%">
  </picture>
</h1>

[![CI](https://github.com/blackpenguin-labs/liam-e/actions/workflows/ci.yml/badge.svg)](https://github.com/blackpenguin-labs/liam-e/actions/workflows/ci.yml)
[![CodeQL](https://github.com/blackpenguin-labs/liam-e/actions/workflows/github-code-scanning/codeql/badge.svg)](https://github.com/blackpenguin-labs/liam-e/actions/workflows/github-code-scanning/codeql)
[![License: Apache-2.0](https://img.shields.io/github/license/blackpenguin-labs/liam-e)](LICENSE)

liam-e brings several mail accounts into one inbox and adds an assistant you talk to in chat.
The assistant searches your mail, reads and summarizes messages and drafts replies, and it sends
or changes nothing until you confirm its proposal, unless you have given a standing approval for
that kind of change. liam-e is a single-user app: you run it
[on your own server](docs/self-hosting.md) with your own sign-in and an open chat model, or as an
app in [Mistral Studio](https://docs.mistral.ai/studio/apps/deploy). The interface is in German
and English.

liam-e is under active development; the
[releases](https://github.com/blackpenguin-labs/liam-e/releases) list what has shipped. Issues and
pull requests are welcome; see [Contributing](#contributing).

**[Documentation](#further-documentation) · [Start locally](#start-locally) · [Deploy](#deploy) ·
[Roadmap](docs/roadmap.md) · [Contributing](CONTRIBUTING.md) ·
[Discussions](https://github.com/blackpenguin-labs/liam-e/discussions) · [Security](SECURITY.md)**

<img alt="The liam-e inbox with an opened mail, its summary and due date, showing synthetic sample data" src="docs/assets/screenshot-inbox-light.png">

<details>
<summary>More screenshots</summary>

A proposal card in chat: the assistant suggests unsubscribing from five newsletters, and nothing
happens until you confirm.

<img alt="A chat proposal card listing five newsletters to unsubscribe from, with confirm and cancel buttons" src="docs/assets/screenshot-chat-dark.png">

On a phone:

<img alt="The inbox on a narrow phone screen" src="docs/assets/screenshot-mobile-inbox-light.png" width="260">

A short tour from the inbox to an opened mail and a proposal card in chat:

<img alt="Animation: the inbox, an opened mail with its summary, then a chat proposal card" src="docs/assets/demo.gif" width="800">

All screenshots use the synthetic sample data from `api.mail.dev_seed`.

</details>

## Features

| Area | What it does |
| --- | --- |
| **Inbox and accounts** | One inbox for Gmail, Outlook, iCloud, Yahoo and other IMAP/SMTP providers. Read mail and archive, trash or mark it with undo and configurable swipe gestures. Summaries and detected deadlines appear on the mail, and newsletters can be unsubscribed. [Provider matrix](docs/providers-and-operations.md) |
| **Search and history** | Search covers subject, sender, recipients, attachment names and mail text, including parts of words. Older, archived and sent mail is imported in the background, one year back by default, adjustable per account. |
| **Folders and rules** | App folders and labels across all accounts, folders and labels at Gmail, Outlook and IMAP providers where the account supports it, and rules that file new mail automatically. |
| **Chat** | Ask about the accounts you have allowed in chat, add a mail as context, pick the model and read streamed answers. New mail, replies, forwards and changes to mail, folders, rules, calendar and tasks arrive as proposal cards. Permanent deletion is available here only, for mail that is already in the trash. [Chat and confirmation flow](docs/architecture.md#from-mail-sync-to-confirmation) |
| **Routines and notifications** | Scheduled chat runs that only read, notifications in the app for events such as expired sign-ins, important mail and due tasks, and optional Web Push to your devices. |
| **Calendar** | Month, week, day and list views over Google calendars and ICS subscriptions. Single events without other guests in your own Google calendars can be created, changed and deleted. |
| **Tasks** | One-off and recurring tasks with due dates, created by hand or proposed in chat. You can also connect Google Tasks. |
| **Setup and settings** | A setup page suggests folders, rules, preferences, skills and routines from the mail you already have; nothing is created until you choose it. Settings hold your templates, preferences such as answer length or signature, built-in and own skills, swipe actions and app language. |
| **Voice** | Dictation, read-aloud and a live voice mode, off until you turn them on. They use Mistral's audio models in Studio or your own speech servers when self-hosted. |
| **Access for other assistants** | In Mistral Studio, MCP clients can use four read-only mail tools at `/api/mcp` once you configure it. Outside access is off by default, and self-hosted installations refuse it. [MCP setup](docs/mcp.md) |

iCloud, Yahoo and other providers connect through IMAP/SMTP with an app password. Gmail and
Outlook connect through your own OAuth2 client, or in Studio through its connectors. Not every
path has been tested live: the [provider guide](docs/providers-and-operations.md) shows what code
and tests cover and what still needs evidence at the provider.

## Why liam-e

- **Confirmation is enforced by the server.** The assistant can search, read and draft on its
  own, but what it proposes to send or change waits for your confirmation, unless you have given
  a standing approval for that kind of change. The model cannot skip that check or grant itself an
  approval.
- **One index for all accounts.** Gmail, Outlook and any IMAP account sit in the same inbox and
  the same search, so one question in chat covers all of them.
- **Your choice of model.** Chat and summaries run on Mistral's models or on any
  OpenAI-compatible server, including one in your own network.
- **One person, one installation.** The mail index, the chat history and the encrypted
  credentials live in your own database.

## Security model

- **Nothing is sent or changed without your say.** The assistant may search, read and summarize.
  Sending, replying, forwarding and changes proposed in chat run only after you confirm the
  proposal card or, for some kinds of change, under a standing approval you gave. The server
  enforces this, not the model. Actions you start yourself in the inbox run directly. Mail rules
  you have saved file new mail on their own.
- **Standing approvals are opt-in.** You can approve a kind of change once, for example
  archiving, for later proposals in your own chat. Sending, unsubscribing, deletions that cannot
  be undone and changes to rules, preferences, skills and routines always need their own click.
- **Credentials are encrypted.** OAuth tokens and IMAP app passwords are encrypted with Fernet
  before they are stored; the key is a secret of your deployment. Instead of entering an app
  password in the app, an operator can provide it as a secret, and liam-e then stores only its
  name.
- **One user.** liam-e has no user management. Self-hosted, only the owner you configure gets in,
  signed in through your OIDC identity provider. In Studio, the deployment and its gateway login
  decide who may open it.
- **Narrow data paths.** The chat sees only the mail accounts you allow in settings. Mail and
  calendar text reaches the model labelled as untrusted data. IMAP and SMTP connections,
  calendar subscriptions, one-click unsubscribe requests and push messages are checked against
  private destinations.

The full rules are in [AGENTS.md](AGENTS.md#security). Report suspected vulnerabilities
privately as described in [SECURITY.md](SECURITY.md).

## What you need

| Goal | What you need |
| --- | --- |
| Look around with sample data | Bun, Node.js, uv and Postgres with pgvector on your machine. No mail account and no Mistral access. |
| New chat answers locally | A Mistral API key as well ([steps](docs/local-development.md#chat-with-a-mistral-api-key)). |
| Your own mailboxes | Access at your mail provider: an IMAP app password, your own OAuth2 client or, in Studio, a connector ([provider guide](docs/providers-and-operations.md)). |
| Run it self-hosted | A Linux server with Docker Compose, a DNS name, an OIDC identity provider and an OpenAI-compatible chat model server ([requirements](docs/self-hosting.md#requirements)). |
| Run it in Studio | A Mistral Studio organization whose plan includes Apps ([Mistral's Apps overview](https://docs.mistral.ai/studio/apps/overview)). |

## Start locally

With Docker, `docker compose up --build` starts the database, sample data, API and UI in one step
([Compose guide](docs/local-development.md#start-everything-with-compose)). GitHub Codespaces and
VS Code Dev Containers start the same stack from `.devcontainer/`
([guide](docs/local-development.md#codespaces-and-dev-containers)).

You need Bun 1.4.0, Node.js 24, uv (Python 3.14) and a local Postgres 16 with pgvector. The
synthetic sample data shows the app without mail accounts or Mistral access. The
[local development guide](docs/local-development.md) covers each step, including a disposable
database container.

```bash
bun run install-all
export DATABASE_URL='postgresql+asyncpg://postgres:test-only@127.0.0.1:55432/liam_e_dev'
bunx nx run db:migrate
bash tools/uv.sh run --no-sync python -m api.mail.dev_seed
MAIL_WORKER_ENABLED=false MISTRAL_SECRETS_ENABLED=false TELEMETRY_ENABLED=false bunx nx run api:serve
```

In a second terminal:

```bash
bun run dev:web
```

The UI runs at [localhost:3001](http://localhost:3001) and reaches the API through its own `/api`
proxy. The [health check](http://127.0.0.1:3000/api/health) is also available directly on the API.

## Apple Notes setup

Run these commands from the repository root on your Mac with Python 3 installed. The generator
writes the unsigned property list. The Shortcuts command signs it for import.

```bash
python3 tools/generate_notes_shortcut.py 'liam-e Notes unsigned.shortcut'
shortcuts sign --mode anyone --input 'liam-e Notes unsigned.shortcut' --output 'liam-e Notes.shortcut'
```

1. AirDrop `liam-e Notes.shortcut` to your iPhone and open it in Shortcuts.
2. Tap **Add Shortcut** and keep the name `liam-e Notes`.
3. Run it in Shortcuts and allow access to Notes when asked. With no input, the shortcut asks for
   a request. Paste one of the JSON examples below. It also accepts the same JSON as text input.

| Action | Example request |
| --- | --- |
| Create a note in the default Notes folder | `{"action":"create","data":{"text":"LIAM Notes sample\nFirst line"}}` |
| Append plain text to a matching note | `{"action":"append","data":{"query":"LIAM Notes sample","text":"Second line with ä & text"}}` |
| Find a note and copy its text | `{"action":"find","data":{"query":"LIAM Notes sample"}}` |

`query` matches part of a title. The most recently edited matching note is selected. Use a unique
title for your sample. Paste the result of a find from the clipboard where you want to use it.

On the iPhone, run create, append and find in that order. Check that append adds a plain text line
to the sample note without a note picker and that find copies both lines as text. If a picker opens
while appending, cancel the run and record the picker as a failure. Repeat append and find with an
unused title. Each should show “No note found”, leaving the notes and clipboard unchanged. Mac
signing, iPhone import and these device checks are pending live verification for this definition
(Refs #446).

## Deploy

### Self-hosted

[`compose.selfhost.yaml`](compose.selfhost.yaml) runs the app with Postgres, TLS through Caddy and
sign-in through oauth2-proxy; no Mistral account is needed. After you have registered the OIDC
client, created the secret files and filled in `deploy/selfhost/.env` as the
[self-hosting guide](docs/self-hosting.md) describes, start it with:

```bash
docker compose --env-file deploy/selfhost/.env -f compose.selfhost.yaml up --build --detach --wait
```

### Mistral Studio

[`mistral.json`](mistral.json) describes the web module, the API module and a managed Postgres
database, and carries no Studio IDs. In your own checkout, `mistral deploy` therefore creates a
new app in your workspace; configure its runtime values and secrets in Studio as the
[deployment guide](docs/providers-and-operations.md#deployment-in-mistral-studio) describes.

Keep the app's IDs out of the repository: the hygiene test rejects a `deployment` block in
`mistral.json`. Put them into the git-ignored `mistral.deployment.json` instead and deploy later
commits from `origin/main` with:

```bash
bash tools/deploy.sh <commit>
```

The script deploys a clean copy of the commit to the existing app and stops if the ID file is
missing, so it never creates a second app.

## Contributing

Issues and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains the setup,
the checks and the rules, and the [Code of Conduct](CODE_OF_CONDUCT.md) applies in all project
spaces. Issues labelled `good first issue` or `help wanted` are a good start, and the
[roadmap](docs/roadmap.md) shows the direction. Ask questions and share ideas in
[Discussions](https://github.com/blackpenguin-labs/liam-e/discussions). Report vulnerabilities
privately ([SECURITY.md](SECURITY.md)), not in an issue.

## Built to work with coding agents

The repository is set up so that coding agents can contribute under the same rules as people:

- [AGENTS.md](AGENTS.md) holds the architecture, commands, conventions and the security and
  publication rules. Its index points to the domain rules in [docs/agents/](docs/agents/), which
  agents read before working in an area. [CLAUDE.md](CLAUDE.md) only imports AGENTS.md.
- [DESIGN.md](DESIGN.md) governs UI tokens, components and how the interface text sounds.
- Every issue follows one of the [issue forms](.github/ISSUE_TEMPLATE/);
  `tools/issue_form.py` creates and checks issues in that shape.
- CI guards the rules: a hygiene test rejects tenant IDs, private links, home paths and
  realistic-looking email addresses, gitleaks scans the whole history for secrets, and a drift
  check keeps the generated API client in step with the API.
- [`openwiki/`](openwiki/quickstart.md) is a generated index of the code base for orientation;
  it may lag behind the code.
- `.agents/skills/` holds agent skills for the stack; [NOTICE](NOTICE) names their origin.

## Further documentation

- [Self-hosting](docs/self-hosting.md)
- [Architecture and domains](docs/architecture.md)
- [Providers, synchronization and Studio deployment](docs/providers-and-operations.md)
- [Local development and checks](docs/local-development.md)
- [Roadmap](docs/roadmap.md)
- [UI and text rules](DESIGN.md)
- [OpenWiki](openwiki/quickstart.md), generated and possibly behind the code

The [minimal Mistral chat app](apps/chat-app/README.md) is a separate sub-application.
The mail app uses [`apps/web`](apps/web/) and [`apps/api`](apps/api/).

## License

liam-e is licensed under the [Apache License, Version 2.0](LICENSE).
[NOTICE](NOTICE) lists the third-party material it contains or builds on: the Mistral Apps
scaffold and agent skills, the FastAPI skill (MIT), the font (OFL-1.1), the icons (ISC) and
the origin of the bundled audio sample. Dependencies keep their own licenses.
