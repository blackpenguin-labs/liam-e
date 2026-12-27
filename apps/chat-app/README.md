# Mistral chat app (minimal)

A minimal web app that calls the [Mistral API](https://docs.mistral.ai) through the official TypeScript SDK (`@mistralai/mistralai`). The API key stays exclusively on the server (`MISTRAL_API_KEY` as an environment variable) and is never sent to the browser.

The [liam-e mail app](../../README.md) has its own entry point.

## Prerequisites

- Bun 1.4.0 (to install dependencies from the shared `bun.lock`)
- Node.js >= 20 (used by `tsx` to run `src/server.ts`)
- A Mistral API key ([console.mistral.ai](https://console.mistral.ai))

## Installation

From the repository root, run `bun install --frozen-lockfile`. This installs the chat app dependencies from the shared `bun.lock`.

## Running locally

In `apps/chat-app`, set `MISTRAL_API_KEY` in the server environment.

```bash
# Development (automatically restarts on changes)
bun run dev

# Start without watch mode
bun run start
```

Then open [http://localhost:3000](http://localhost:3000) in your browser.

## Structure

- `src/server.ts` – HTTP server, serves the chat page and forwards chat requests to `mistral-small-latest`
- `public/index.html` – simple chat UI (plain HTML/JS, no build step)
