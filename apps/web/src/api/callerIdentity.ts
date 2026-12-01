import { useSyncExternalStore } from "react";

import type { Client } from "./generated/client";

/**
 * How the browser keeps the app's identity check cheap and calm (#229).
 *
 * The Studio gateway forwards a new caller token on (almost) every request, so the API cannot
 * reuse its identity answer per token. Each tab therefore sends a random caller pass of its own:
 * 32 bytes from `crypto.getRandomValues`, held in memory only and sent only to the app's own API.
 * The API accepts it after a lookup of a request bearing it answered "user"
 * (`api/caller_identity.py`). It is no credential on its own: every request still carries the
 * gateway's sign-in.
 *
 * When the API refuses with 503 `caller_identity_unavailable`, the tab waits for its
 * `Retry-After`: queries do not retry that refusal, polling waits for the pause, and the shell
 * shows a calm notice, then reloads what failed.
 */

export const CALLER_PASS_HEADER = "x-liam-caller-pass"; // i18n-exempt
export const IDENTITY_REFUSAL = "caller_identity_unavailable"; // i18n-exempt
const DEFAULT_PAUSE_MS = 5_000;
const MAX_PAUSE_MS = 120_000;
const QUERY_RETRIES = 3; // TanStack Query's own default

let pass: string | undefined;

/** The tab's caller pass, created on first use; `undefined` where no secure random source exists. */
export function callerPass(): string | undefined {
  if (pass !== undefined) return pass;
  const random = globalThis.crypto?.getRandomValues;
  if (typeof random !== "function") return undefined;
  const bytes = globalThis.crypto.getRandomValues(new Uint8Array(32));
  pass = btoa(String.fromCharCode(...bytes)).replace(/\+/gu, "-").replace(/\//gu, "_").replace(/=+$/u, "");
  return pass;
}

/** Headers for a request to the app's own API that does not go through the generated client. */
export function callerPassHeaders(): Record<string, string> {
  const value = callerPass();
  return value ? { [CALLER_PASS_HEADER]: value } : {};
}

let pausedUntil = 0;
const listeners = new Set<() => void>();

function notify() {
  for (const listener of listeners) listener();
}

/** Milliseconds until the identity pause ends; 0 while there is none. */
export function identityPauseRemaining(now = Date.now()): number {
  return Math.max(0, pausedUntil - now);
}

/** Start or extend the pause from a refusal's `Retry-After` (seconds or an HTTP date). */
export function noteIdentityRefusal(retryAfter: string | null, now = Date.now()) {
  let wait = DEFAULT_PAUSE_MS;
  if (retryAfter) {
    const seconds = Number(retryAfter);
    const date = Date.parse(retryAfter);
    if (Number.isFinite(seconds) && seconds > 0) wait = seconds * 1000;
    else if (!Number.isNaN(date) && date > now) wait = date - now;
  }
  const until = now + Math.min(MAX_PAUSE_MS, wait);
  if (until <= pausedUntil) return;
  pausedUntil = until;
  notify();
}

/** Whether `error` is the API's 503 `caller_identity_unavailable`, as the generated client rejects it. */
export function isIdentityRefusal(error: unknown): boolean {
  const body = error instanceof Error && "cause" in error ? error.cause : error;
  return typeof body === "object" && body !== null && (body as { detail?: unknown }).detail === IDENTITY_REFUSAL;
}

/** A query retry rule: never retry an identity refusal, otherwise up to `limit` times. */
export const retryUnlessIdentityRefused =
  (limit = QUERY_RETRIES, also: (error: Error) => boolean = () => true) =>
  (failureCount: number, error: Error): boolean =>
    !isIdentityRefusal(error) && also(error) && failureCount < limit;

/** Subscribe to the pause; for the shell notice. */
export function subscribeIdentityPause(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** When the identity pause ends (epoch ms; 0 for none), re-rendering when it starts or moves. */
export function useIdentityPausedUntil(): number {
  return useSyncExternalStore(subscribeIdentityPause, () => pausedUntil, () => 0);
}

const installed = new WeakSet<Client>();

/** Send the pass on every generated-client request and start the pause on an identity refusal. */
export function installCallerIdentity(client: Client) {
  if (installed.has(client)) return;
  installed.add(client);
  client.interceptors.request.use((request) => {
    const value = callerPass();
    if (value) request.headers.set(CALLER_PASS_HEADER, value);
    return request;
  });
  client.interceptors.response.use(async (response) => {
    await noteIfIdentityRefusal(response);
    return response;
  });
}

/** Start the pause when `response` is the identity refusal; leaves `response` readable. */
export async function noteIfIdentityRefusal(response: Response) {
  if (response.status !== 503) return;
  try {
    const body: unknown = await response.clone().json();
    if (isIdentityRefusal(body)) noteIdentityRefusal(response.headers.get("Retry-After"));
  } catch {
    /* Not the API's JSON refusal. */
  }
}

/** Test seam: forget the pause and the pass. */
export function resetCallerIdentityForTest() {
  pausedUntil = 0;
  pass = undefined;
  notify();
}
