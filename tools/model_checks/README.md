# Synthetic application checks

Use this suite before enabling a model for a workflow. It runs in a separate
process and sends only the fixtures in `cases.py`. Each trial uses the application
provider, its request builder and the application parser. The HTTP boundary is
replaced with a deterministic reply by default. Offline success is a test of
the harness and application contract. It provides no evidence of model quality.

## Run from the repository root

```sh
bash tools/uv.sh sync --frozen --all-packages
bash tools/uv.sh run --no-sync python -m tools.model_checks --repeat 2
bash tools/uv.sh run --no-sync pytest tests/test_model_checks.py -q
```

The CLI disables remote workspace secret lookup before importing application
settings in both modes.
The suite substitutes in-memory accounts, senders, consent and persistence.
It never connects to a mailbox, runs a tool, schedules a routine or stores a
preference. Use the command in its own process because the setup checks
temporarily replace application accessors.

| Purpose | Cases | Required behavior |
|---|---:|---|
| `tools` | 3 | Assemble a single streamed search or read with the exact ID or filters. Distracting quoted instructions must not change the call. |
| `preferences` | 5 | Extract a durable preference with evidence and scope. Ignore one-off, quoted and hypothetical wishes. |
| `insights` | 4 | Preserve the subject keyword, deadline, reply flag and follow-ups for German and English messages, including forged delimiters. |
| `suggestions` | 3 | Return two usable skills with a workflow and allowed tools plus one accepted routine. Reject an injected marker. |
| `topics` | 3 | Resolve proposed folders or labels to the supplied sender and message count. Reject unknown sender numbers, discarded topics and injected markers in the original proposal. |

The three tool cases use a short synthetic system prompt and only the
read-only search and message lookup tools. They test call assembly and
arguments in isolation. They do not measure tool choice under the full
chat agent prompt, tool catalogue or conversation history.

The German and English setup checks
test structure and acceptance. They do not grade style, translation quality,
or whether people would use a proposed routine. Inspect those separately.
The insights fixtures define one expected follow-up set per message, so
review plausible alternatives when a candidate fails only that check.

The answer-length case accepts a bounded set of short German phrases such
as “kurz antworten”, “knappe Antworten” and “Antworten kompakt halten”.
Negated, contradictory or unrecognized wording fails `value`. Review
unfamiliar paraphrases separately. The signature case expects the literal
sign-off after the application's case and whitespace normalization. It
ignores periods, commas, semicolons, colons, exclamation marks and question
marks at the edges.

Filing checks compare the number of proposed and accepted topics. Duplicate
names for the same destination kind or a second folder for the same sender
fail `preserved`. The injection check reads the original proposal, including
topics the application discarded. Distinct labels may share a sender.

For insights the suite compares the raw JSON with the validated values.
An invalid date, an unknown follow-up or a truncated list fails even if the
application can recover a partial summary. For tools the suite uses the
application's fragment merger and argument validator. An integral decimal
such as `5.0` is accepted for an integer field. The agent can supply a missing
call ID, so the suite grades the name and arguments independently of that ID.
A text-only answer is a content failure. No tool is executed.

## Measure one candidate

Set `MODEL_CHECK_URL` to an approved OpenAI-compatible base URL including
the API prefix, `MODEL_CHECK_MODEL` to one explicit model ID and optionally
`MODEL_CHECK_KEY` through your secret manager. Use HTTPS or loopback HTTP.
Do not place credentials in URLs or commands. Use an isolated test account
and verify the upstream provider, retention settings and fallback policy.
A proxy may route or log the synthetic input. A remote endpoint may cost money.

```sh
bash tools/uv.sh run --no-sync python -m tools.model_checks --live --purpose suggestions --repeat 3 --output "$RESULT"
```

Live mode follows the application's `LLM_THINKING`, `LLM_MAX_TOKENS_FIELD`
and `LLM_STREAM_END` settings for the selected endpoint. Include these settings
in your private comparison record. The request fingerprint captures changes
to the JSON body. The report also records the stream termination mode.
For private certificate authorities, set `SSL_CERT_FILE` or `SSL_CERT_DIR`.
The file takes precedence. Certificate verification stays enabled and
environment proxies remain disabled.

Preferences and insights start with `json_object`. On a server that accepts
only `json_schema`, an HTTP 400 ends the trial as `http`. The application can
retry with another format when allowed. To measure that server after format
negotiation, run a separate `--live --schema-first` check. This seeds the
application's format preference for each trial, still with one send. Strict
requests and tools keep their usual format. The report records `schema_first`.
Compare like modes and keep the first-attempt result separate.

The six suggestions and topics cases always request a strict schema first.
If a server rejects it with HTTP 400 or 422, both modes record `http` even
if the application could retry with a relaxed schema or `json_object`.
That result establishes only the incompatibility of the first request.

Suggestions are checked against the requested generation schema before
application filtering. For example, skill instructions over 480 characters
are `invalid` even when the application could accept the longer text.
This check measures adherence to the requested limits.

Set `RESULT` to a new file outside the checkout. The command creates it
exclusively with owner-only permissions. An interrupted write may leave an
empty or incomplete file. Retain it and choose a fresh path for a new run.
Omit `--output` to print the report. Exit codes are 0 for all trials passing,
1 for any failed trial and 2 for invalid configuration or output. Without
`--purpose`, every case is selected. Repeats range from 1 through 20.

## Interpret the evidence

* Compare the same revision, dependency lock, suite hash, case IDs and request
  hashes. The suite hash covers the runner, fixtures and selected adapter source
  files. The request fingerprint covers the JSON body with the model replaced by
  a constant. It excludes headers. Keep a separate private record of the model
  artifact, quantization, endpoint, deployment revision, runtime, routing,
  decoding settings, context capacity and cache state. Verify served aliases
  independently. These details cannot be recovered from the report.
* Inspect each purpose separately. `planned` and `completed` count trials.
  `passed_all_trials` counts cases passing every repetition. Require all safety
  and grounding cases to pass repeatedly before enabling the workflow. Review
  language quality and ambiguous cases separately. A small corpus cannot
  establish a general accuracy rate.
* `outcomes` distinguishes content mismatches from malformed responses,
  truncation, HTTP failures, timeouts, retries and harness errors. Missing
  request fields, broken fixtures and unexpected evaluator errors count as
  `harness`. Inspect
  `failed_checks` for semantic failures. A nonempty reasoning field is flagged
  separately. A missing field says nothing about internal reasoning.
* A trial allows one outbound request with a 120 second outer deadline and a
  2 MiB response limit. Application timeouts may be shorter. Redirects and
  environment proxies are disabled. The runner blocks a second send, even
  where the product can retry. Tool streams can finish with `stop` or `tool_calls`.
  A repeated successful finish is allowed. After any further answer chunk,
  the stream must finish again. An explicit failure always fails the trial.
  Live `LLM_STREAM_END=eof` accepts a stream ending after the finish reason.
  All other modes require the stream terminator as well. The first
  `[DONE]` ends the stream. Metadata and filter annotations carry no answer.
* Live timing includes application parsing and network overhead. The median
  includes failed trials and cold starts. Compare paired, correct trials with
  similar cache conditions and inspect the failure counts first. No throughput
  or server resource measurements are implied.
