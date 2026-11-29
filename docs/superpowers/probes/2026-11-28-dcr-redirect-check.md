# Studio DCR redirect check (P0 of #54, prepared 2026-11-28)

Status: **run once on 29 November 2026: `altered`.** The authorization server registered only the
loopback redirect URI and silently dropped the HTTPS callbacks of Claude, ChatGPT and `vscode.dev`
(G1). P1 and P2 would therefore most likely fail and are on hold. This file is the runbook and the result record for the P0 check of
#54 (remote MCP clients); "Result" below has the details.

## Why this check exists

#157 ([2026-11-25-mcp-route-sign-in.md](2026-11-25-mcp-route-sign-in.md)) measured the Studio
gateway's authorization server: anonymous dynamic client registration (DCR) works, with a public
client, auth method `none` and no secret, but only with a loopback redirect URI on `127.0.0.1`.
Hosted MCP hosts register their own HTTPS callback instead. If the authorization server refuses
those, that host cannot connect through DCR at all (gap G1 of the #54 remote-clients plan). The same
metadata also decides two other host choices:

- ChatGPT uses its stable callback only when the authorization server supports the RFC 9207 `iss`
  parameter (`authorization_response_iss_parameter_supported`). Otherwise it registers a
  per-connector callback that cannot be known in advance, and this check cannot cover that one.
- Claude uses a client ID metadata document only when the metadata advertises it together with the
  auth method `none`; #157 found no CIMD.

## What the check sends

`tools/mcp_route_probe.py --live --register-only` sends four requests, and nothing else:

1. `POST /api/mcp` without a credential (a `tools/list` message). A flagged route answers with the
   bearer challenge that names the protected-resource metadata.
2. `GET` that protected-resource metadata.
3. `GET` the authorization server metadata of the issuer it names.
4. One `POST` to the registration endpoint: client name "liam-e DCR redirect check (test-only)",
   grant types `authorization_code` and `refresh_token`, response type `code`, auth method `none`,
   and these redirect URIs:

| Key | Redirect URI | Host | Source (read 2026-11-28) |
| --- | --- | --- | --- |
| `claude_ai` | `https://claude.ai/api/mcp/auth_callback` | Claude | <https://claude.com/docs/connectors/building/authentication> |
| `claude_com` | `https://claude.com/api/mcp/auth_callback` | Claude, if its callback moves | same |
| `chatgpt` | `https://chatgpt.com/connector_platform_oauth_redirect` | ChatGPT, with RFC 9207 `iss` | <https://developers.openai.com/plugins/build/auth> |
| `vscode_33418` | `http://127.0.0.1:33418` | VS Code | <https://code.visualstudio.com/api/extension-guides/ai/mcp> |
| `vscode_loopback` | `http://127.0.0.1/` | VS Code (anecdotal third-party reports) | <https://github.com/microsoft/vscode/issues/279955>, <https://github.com/mctlhq/mctl-gitops/pull/1702> |
| `vscode_web` | `https://vscode.dev/redirect` | VS Code | <https://code.visualstudio.com/api/extension-guides/ai/mcp> |
| `vscode_insiders` | `https://insiders.vscode.dev/redirect` | VS Code (anecdotal third-party reports) | same |

The tool opens no browser, requests no token, calls no other route and reads no mail. The values
are in `HOST_REDIRECTS` in the tool. `--redirect-host <key>` (repeatable) sends only some of them.

## Effect and approvals

The registration creates one client at the target app's authorization server. Nothing can delete
it afterwards: the authorization server offers no client management (RFC 7592). The client has no
secret and no grant. Using it would still need the owner's consent at Mistral.

The issuer sits on the app's own host (#157, `issuer_same_host=yes`), so the check needs a deployed
app with a flagged `/api/mcp`. The owner chooses the target and approves each line by name:

| # | Step | Effect |
| --- | --- | --- |
| P0-T | Target **liam-e's test deployment**, once the #36 activation PR has flagged `/api/mcp` there and is deployed | No deploy for this check. The client stays at the test deployment's authorization server. Deleting the test deployment may remove it (not checked). |
| P0-A | Or target the **probe app**: deploy it again as in steps 1 and 2 of the #157 runbook (L1), then delete it after the run with `deploy.sh --delete --apply` as in its step 8 | One more app for the time of the check. L9 deleted the probe app on 27 November, so it must be created again. Whether the deletion also removes the client is not known. |
| P0-R | Run the register-only check once against the chosen target | One client registration, as above |
| P0-H | Only after `refused`, never after `inconclusive`, and approved separately for each run: the check again with `--redirect-host` for one host | One more client per accepted run |

Never run the check against liam-e's production app.

## Steps

1. Preconditions (no approval needed): a checkout with this tool version; the offline tests pass:
   `bash tools/uv.sh run --no-sync pytest apps/api/tests/test_probe_mcp_route.py tests/test_public_repo_hygiene.py -q`.
   `bash tools/uv.sh run --no-sync python tools/mcp_route_probe.py` (without `--live`) lists the P0
   case and sends nothing.
2. P0-A only: deploy the probe app as in steps 1 and 2 of the #157 runbook, with
   `--create-app liam-e-mcp-route-probe` and a commit on `origin/main`. The probe app is unchanged
   since #157. Stop at that runbook's stop conditions.
3. P0-R: run, with the target's HTTPS origin in the variable (never in a log or a file):

   ```bash
   MCP_ROUTE_PROBE_URL=<target-origin> bash tools/uv.sh run --no-sync python tools/mcp_route_probe.py --live --register-only
   ```

   It prints up to five lines and exits. Do not repeat it: every accepted run adds a client.
4. P0-A only: delete the probe app with the dry run `deploy.sh --delete` and then
   `deploy.sh --delete --apply`, as in step 8 of the #157 runbook.
5. Record the printed lines and the result below in a follow-up PR.

The tool does not pause between discovery and registration. If `/api/mcp` is not flagged, the
challenge line shows no `resource_metadata`, no authorization server metadata is found, and the
tool registers nothing (`P0 result: not_sent`).

## Reading the output

| Line | What it shows |
| --- | --- |
| `Q1 challenge /api/mcp, no credential` | `401` and `challenge=bearer[resource_metadata,…]` on a flagged route |
| `Q1 resource metadata /api/mcp` | `200`, `resource_relation` (#157 found `origin`) and the number of authorization servers |
| `Q1 authorization server` | the flags as in #157, plus `iss_parameter` (RFC 9207) and `auth_methods` (known method names, anything else `other`) |
| `P0 host registration` | the status, a known `error` code, `client_id` and `secret_issued` as yes/no, the `auth_method` of the answer, `sent` URIs, one field per key with `yes` (listed unchanged), `slash` (only a trailing slash differs), `no` (missing) or `absent` (the answer lists no URIs), and `unexpected`, the number of listed URIs that were not sent |
| `P0 result` | the answer to G1, with the keys sent, the `status` of a `4xx` answer and a known error code |

| `P0 result` | Meaning | Next |
| --- | --- | --- |
| `accepted` | The registration took every URI unchanged | G1 is no blocker for these hosts. P1 (Claude) and P2 (ChatGPT) can follow; whether the sign-in itself works is checked there. |
| `accepted_unechoed` | Accepted, but the answer lists no redirect URIs, although RFC 7591 §3.2.1 says it returns the registered metadata | Whether the URIs were stored unchanged stays open until a sign-in |
| `altered` | Accepted, but at least one URI is missing or changed, or the answer adds one | The hosts whose key is not `yes` will most likely fail the redirect check at sign-in |
| `refused` | `4xx` with `invalid_redirect_uri` or `invalid_client_metadata` (RFC 7591 §3.2.2) | At least one URI or metadata value is refused, but one request cannot tell which. Next: P0-H, one host per run, beginning with `claude_ai`, then `chatgpt` |
| `inconclusive` | any other `4xx`, for example `401` (authorization) or `429` (rate limit), with its `status` and a known error code | Says nothing about the redirect URIs. Do not register again: find the cause from the status and code first, and ask the owner before any new run |
| `not_sent` | The metadata names no HTTPS registration endpoint | Nothing was registered |
| `unclear` | The connection failed, a `5xx`, or `2xx` without a client ID | A client may have been registered anyway. Do not repeat without approval. |

The output never holds a URL, a client ID, a secret, an issuer or a response text. Hosts appear only
by their keys.

## Not checked by this design

- Whether the authorization server checks the redirect URI at sign-in the same way it stores it.
- ChatGPT's per-connector callback, used when `iss_parameter=no`.
- Whether deleting an app removes its registered clients.
- Whether the probe app's and the test deployment's authorization servers behave the same. Both are
  the Studio gateway's, but on different hosts.

## Result

Run once on 29 November 2026 at 16:41 CET against the test deployment (`liam-e-test`, at
`e05f9437`), with the owner's approval of P0 (O2) the same day. The owner chose four URIs, so the
run used `--redirect-host claude_ai --redirect-host chatgpt --redirect-host vscode_33418
--redirect-host vscode_web`. `claude_com`, `vscode_loopback` and `vscode_insiders` were not sent.
The tool sent one registration and printed:

```text
Q1 challenge /api/mcp, no credential: 401 content=json error=unauthorized challenge=bearer[resource_metadata] headers=set-cookie,www-authenticate
Q1 resource metadata /api/mcp: 200 source=challenge same_host=yes fields=authorization_servers,bearer_methods_supported,resource,scopes_supported resource_relation=origin authorization_servers=1 scopes=openid+email+profile
Q1 authorization server: 200 issuer_same_host=yes issuer_matches=yes s256=yes plain=no registration_endpoint=yes cimd=no iss_parameter=no refresh_grant=yes auth_method_none=yes auth_methods=none revocation_endpoint=no endpoints_https=yes scopes=openid+email+profile
P0 host registration: 201 content=json headers=set-cookie client_id=yes secret_issued=no auth_method=none sent=4 claude_ai=no chatgpt=no vscode_33418=yes vscode_web=no unexpected=0
P0 result: altered hosts=claude_ai,chatgpt,vscode_33418,vscode_web
```

| Key | Redirect URI | Answer |
| --- | --- | --- |
| `claude_ai` | `https://claude.ai/api/mcp/auth_callback` | missing from the answer, no error code |
| `chatgpt` | `https://chatgpt.com/connector_platform_oauth_redirect` | missing from the answer, no error code |
| `vscode_33418` | `http://127.0.0.1:33418` | listed unchanged |
| `vscode_web` | `https://vscode.dev/redirect` | missing from the answer, no error code |

What it shows:

- **G1 holds for every HTTPS callback in the registration.** The registration succeeded (`201`, a public client with
  auth method `none` and no secret), but the answer lists only the loopback URI and nothing else
  (`unexpected=0`). RFC 7591 §3.2.1 says the answer contains all registered metadata, so the
  authorization server most likely registered only the loopback URI. It dropped the other three
  without the `invalid_redirect_uri` error of §3.2.2; that silent drop is the unexpected part. The
  kept URI was the third of four, so the filter goes by the kind of URI, not by its position.
- **Per host.** These are inferences from the registration answer; no client signed in. Claude's
  custom connectors, which register the claude.ai callback: likely blocked. ChatGPT: likely
  blocked, but not shown; with `iss_parameter=no` it would register its per-connector callback,
  also HTTPS on its own domain, and that one was not sent. VS Code on the web: likely blocked. VS
  Code desktop, with the loopback URI: not blocked by G1. Clients with loopback redirects fit this
  server: Vibe Code is verified in the #206 smoke; for VS Code desktop and Claude Code that is an
  inference from this answer, not a check.
- **Metadata.** No RFC 9207 `iss` and no CIMD; `none` is the only token endpoint auth method. The
  other fields, the challenge and the resource metadata match #157, including `set-cookie` on the
  anonymous answers and `resource_relation=origin`.
- **Effect.** One client stays registered at the test deployment's authorization server, with the
  loopback redirect only, no secret and no grant. The tool kept its client ID only as `yes`; it was
  neither printed nor stored. It cannot be deleted (no RFC 7592).

Not checked: whether a registration with only HTTPS URIs is refused or creates a client without a
redirect URI, and whether the sign-in would accept an unregistered redirect URI. Both need another
registration or a sign-in attempt, and with them the owner's approval. The ways forward that the
#54 plan lists for G1 (asking Mistral, or a relay with liam-e's own authorization server) are open
owner decisions.
