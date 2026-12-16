# Audio capability probe on 2026-11-19 CET

[#26](https://github.com/blackpenguin-labs/liam-e/issues/26) ran against the model configuration for
main at 3388f19. The installed SDK was mistralai 3.7.0. The probe used HTTPX 0.28.1 and the app's
local workspace credential resolver. Each call sent a single short German synthetic sample to
the official provider API. The isolated process kept the credential in memory. Samples and
temporary output stayed in local scratch space except for the direct inference requests.

| Capability and method | UTC time on 18 Nov | Result |
| --- | --- | --- |
| STT, multipart PCM WAV, `POST /v1/audio/transcriptions` with `voxtral-mini-transcribe-3` and `language=de` | 23:08:41 | HTTP 200 in 454 ms. 88,812 B, 2.013 s. Response named `voxtral-mini-transcribe-3` and the normalized transcript matched. |
| STT, Chromium WebM/Opus, same endpoint and model | 23:11:41 | HTTP 200 in 456 ms. 36,038 B, 2.220 s of decoded audio. Same returned model and transcript match. |
| STT, locally encoded fragmented MP4/AAC, same endpoint and model | 23:12:03 | HTTP 200 in 342 ms. 18,464 B, 2.090 s of decoded audio. Same returned model and transcript match. |
| TTS, JSON `POST /v1/audio/speech` with `voxtral-mini-tts-3-0`, German preset `voice_481` and `response_format=mp3` | 23:08:08 | HTTP 200 in 607 ms. The decoded response had 18,576 B of MP3, mono at 22,050 Hz. The response did not identify the resolved model revision. |

The STT response reported the requested model identifier without a separate version suffix.
The SDK has methods for both calls. This run verifies the documented HTTP contracts with the
workspace credential. The measured TTS sample rate was 22,050 Hz, while the general provider
format docs describe 24 kHz.
[File transcription](https://docs.mistral.ai/studio/audio/speech-to-text/transcribe-files),
[speech generation](https://docs.mistral.ai/studio/audio/text-to-speech/generate-speech),
[preset voices](https://docs.mistral.ai/studio/audio/text-to-speech/voices),
[audio formats](https://docs.mistral.ai/studio/audio/specs-and-limits/audio-formats).

## Browser and container evidence

| Check | Evidence |
| --- | --- |
| Chromium 157.0.8103.38 on Linux, Playwright 1.62.0 | Real browser muxer fed by the eSpeak WAV through a fake microphone. One 48 kHz mono track used a programmatic permission grant. Both a default recorder and an explicit `audio/webm;codecs=opus` recorder wrote actual WebM/Opus. This Chromium build rejected the explicit AAC MIME declaration. Closing the probe stopped the fake track. |
| Local Chromium permission and embedding | Loopback was a secure context. The top-level page reported `prompt`, the cross-origin frame without microphone delegation reported `denied`, and the delegated frame reported `prompt`. Real prompts, devices and Studio framing remain open. |
| Chromium MP3 playback | An actual button click with active user activation played the provider MP3 to the `ended` event in headless Chromium with volume set to zero. FFprobe measured a 2.480 s format duration, while the browser exposed 2.691 s. |
| iOS Safari | **BLOCKED** without an iOS device. WebKit documents MP4/AAC in the original recorder implementation and WebM/Opus from Safari 18.4. Verify actual recorder bytes, permissions and playback inside the intended Studio frame on the supported iOS versions. The local MP4 fixture is codec evidence only. |

Microphone access requires a secure context and user permission. A cross-origin frame also
depends on both the embedding policy and document policy.
[Media Capture and Streams](https://www.w3.org/TR/mediacapture-streams/),
[WebKit MediaRecorder](https://webkit.org/blog/11353/),
[WebKit Safari 18.4](https://webkit.org/blog/16574/webkit-features-in-safari-18-4/).

### Candidate duration check

FFmpeg/FFprobe 9.0.2 ran only as offline command-line tools on synthetic local fixtures. The
probe checked the file byte count before invoking a demuxer, checked the WebM EBML DocType or
MP4 `ftyp` header, required exactly one audio stream with the declared container's codec,
and compared decoded sample count with container duration when present. For the decoded count
it resampled to 48 kHz mono signed 16-bit PCM, regenerated timestamps from sample counts and
stopped at 121 seconds. Each tool ran with a three-second subprocess timeout, one decode thread,
64 MiB per-allocation limit and only the local file protocol. PCM and parser stderr stayed local.

- Actual Chromium WebM/Opus and synthetic fragmented MP4/AAC passed. Cross-declared WebM as
  MP4, a 12-byte truncated header and a 10,485,761-byte file failed.
- Both 121-second fixtures failed. Both 119.5-second fixtures passed. The exact 120-second
  WebM fixture was rejected conservatively when its metadata reported 120.008 seconds although
  the decoded sample count measured 120.000 seconds.
- At this stage #27 still needed a bounded production validator with coverage for actual browser
  files, malformed structures, timestamp gaps, codec padding and timeout. The image used for this
  initial check had no audio validator.

The follow-up local check adds `--validate-container` to the probe. It checks the declared
container and codec, packet timestamp span, container duration when present and independently
decoded sample count. It uses FFmpeg and FFprobe with seekable descriptor input, a 10 MiB file
limit, a 50,000-packet limit, a three-second timeout per tool and a 64 MiB limit per allocation.
Results contain only measurements and fixed reason codes.
[FFmpeg descriptor protocol](https://ffmpeg.org/ffmpeg-protocols.html#fd).

| Local follow-up fixture with FFmpeg and FFprobe 9.0.2 | Result |
| --- | --- |
| Chromium 157.0.8103.38 on Linux, default recorder and explicit WebM/Opus, Playwright 1.62.0 with synthetic microphone input | Both accepted. Each decoded duration was 2.220 s. Both runs stopped all microphone tracks. |
| Chromium 157.0.8103.38 on Linux, Playwright 1.61.0, automated probe with Chromium's synthetic microphone | Default and explicit WebM/Opus each produced 16,516 bytes and 1.500 s of decoded audio. Both passed the validator and stopped the microphone track. Explicit MP4/AAC was reported as unsupported. |
| 119.5 s and 121 s of synthetic audio in WebM/Opus and fragmented MP4/AAC | Both formats accepted the shorter sample and rejected the longer sample. |
| WebM without aggregate duration metadata and a packet span of 122.258 s | Rejected based on packet timestamps. |
| WebM with 121 s of samples and a packet span below 120 s | Rejected based on decoded sample count. |
| Exact-duration WebM with 120.008 s in container metadata, wrong container or codec, truncation in the header or media stream, oversized fixture and subprocess timeout | Rejected with fixed reasons. |

## Release decision

At `017a89f` both chat audio capabilities were still disabled on the Studio deployment; the
[release on 2 and 3 December 2026](#studio-release-on-2-and-3-december-2026-26) records how they
were turned on. The owner accepted the effective Mistral data handling for the selected models on
25 November 2026 (see [Mistral data retention](#mistral-data-retention)). Personal or
mail-derived content still waits for the remaining checks below.

| Capability | Remaining Studio evidence |
| --- | --- |
| STT (#27) | Record and upload WebM/Opus on the owner's target device. Check that the deployed gateway carries the intended upload limit and that a synthetic transcribe request succeeds with the deployed API module's credential. List MP4/AAC only after validation in the deployed runtime and a real Safari recording test. |
| TTS (#28) | Check synthesis from the deployed API module, the request and response limits, and playback on the owner's target device. |

The existing Studio owner session opened the device check without a new connector consent.
A fresh session may encounter Studio's app consent. Independently, the audio routes call
only `GET /v1/users/me` to verify the Studio caller and the two audio endpoints at
`https://api.mistral.ai` using the app's inference credential. Inference authorization is
independent of connector grants. STT returns text to the composer for editing. Sending it
explicitly starts a regular chat turn with its existing scopes. TTS reads an eligible reply from
app history, strips Markdown and sends its speech text to Mistral.

To verify inference from production while the features are still off, use an owner-only smoke with a fixed bundled recording and a fixed sample text. Exercise the real
production validator, app credential and provider adapter with those fixtures. Keep the
regular chat routes gated until the applicable checks and data-handling decision are recorded.
The device check's [model check](#synthetic-model-check) is that smoke, and its
[upload limit check](#upload-limit-at-the-gateway) measures the gateway bound. Both are
described below with the order of the remaining owner steps.

### Studio release on 2 and 3 December 2026 (#26)

Status: **Released by owner decision.** On 3 December 2026 the owner retested voice mode,
dictation and read-aloud on the iPhone, reported that they work and accepted the release with the
open items listed below. This record keeps the owner's live checks, the production API log and the
tests with fakes apart, and lists what was not checked. Times are CET. Log figures come from a
redacted, read-only digest of the production API runtime logs with status codes, counts and times
only; it holds no audio, transcripts, identifiers or addresses. Its labels are kept: *log-verified*,
*not in logs* and *inferred*. API paths are under `/api/v1`.

#### The release gate since #228 and #231

#26's step list was written for the earlier gate: `AUDIO_DEVICE_TEST_UNTIL` opened the device
check, and `AUDIO_STT_VERIFICATION` and `AUDIO_TTS_VERIFICATION` carried a `studio_release`
attestation in the API module's configuration. Since #228 and #231 that gate no longer exists.
The app ignores those variables (see [Runtime contract](#runtime-contract)), and this release did
not set them. The [owner device check](#owner-device-check) is open to the bound owner whenever
they call it. Its [upload-limit check](#upload-limit-at-the-gateway) and
[model check](#synthetic-model-check) store their results in `audio_settings`, and the owner turns
dictation, read-aloud and voice mode on under „Einstellungen → Assistent → Audio“
(`/settings/audio`). The stored checks gate only dictation and read-aloud: each works only while
its switch is on and its stored result for the configured model counts, for dictation also the
upload check for the current app limits. Voice mode has no device-check prerequisite. It needs its
switch, the configured browser origin and the owner binding, so an expired or failed check does
not stop it; only its switch does. Read the issue's steps as mapped here:

| #26 step | Current form |
| --- | --- |
| 1. Device check on desktop and iPhone, opened with `AUDIO_DEVICE_TEST_UNTIL` | `/audio-device-test`, also reached through „Geräteprobe öffnen“ in the audio settings; no variable. The owner checks the microphone prompt, recording, upload and sample playback; none of it is stored. |
| 2. Gateway upload bound | The upload-limit check. When the file at the app limit reaches the app in full, it stores a passed check with the app limits. Dictation needs it. |
| 3. Synthetic inference smoke | The model check. It stores one STT and one TTS result for the configured models. Dictation needs a passed STT result, read-aloud a passed TTS result. |
| 4. App consent in a fresh Studio session | Unchanged. |
| 5. Data-handling decision in this report | Unchanged; recorded for 25 November 2026 under [Mistral data retention](#mistral-data-retention). |
| 6. Set `AUDIO_STT_VERIFICATION` and `AUDIO_TTS_VERIFICATION`, confirm `available`, run one transcription and one read-aloud | Replaced by the switches. `GET /api/v1/audio/capabilities` reports `available` from a switch that is on and a stored result that counts. One dictation and one read-aloud follow as before. |
| 7. Follow-up PR with the evidence | This record. |

Voice mode is not in #26's list. It is switched in the same settings and uses the same owner
binding, but needs no device check ([Audio and live voice](../../agents/audio.md)). It was part of
the owner's checklist.

#### Session

| Field | Value |
| --- | --- |
| Dates | 2 December 2026 (the owner's German checklist), 3 December 2026 (retest and acceptance) |
| Devices | The owner named an iPhone with Safari. Device model, iOS and Safari versions and any desktop browser were not recorded. The API log lines carry no User-Agent, and neither the gateway nor the web module logs requests, so the log does not show which device sent a request. |
| Deployed | `f486aeae` (#230 and #231) from 12:25:54–12:28:25 on 2 December; `58884810` (#233) from the API instance switch at 21:05:33–21:06:04 on 2 December. One API instance at a time, verified at deploy. |

The digest covers 2 December 16:00 to 3 December 13:29:43. Two spans could not be read:

| Span | Coverage |
| --- | --- |
| 2 Dec 16:00:00–16:06:32 | Not in logs: already past the log CLI's 500-line limit when first read |
| 2 Dec 16:06:32–17:47:49 | Log-verified at the time by two overlapping reads that agreed; the raw reads were deleted later, so the figures come from the reports written then |
| 2 Dec 17:47:49–20:19:20 | Not in logs: never read, now past the line limit |
| 2 Dec 20:19:20 to 3 Dec 13:29:43 | Log-verified; overlapping reads well under the limit, with no missing line |

#### Results per step

Positive means that the step passed, negative that it failed, open that it was not checked or not
recorded. The owner column holds what the owner observed and reported; the log column holds the
owner's requests in the digest. On 2 December the owner reported that every checklist step passed
except voice-mode playback; that includes the settings showing the upload-limit check and both
model checks as passed.

| Step | Result | Owner live check | Production log |
| --- | --- | --- | --- |
| 1. Device check on the iPhone | Positive | Passed, as part of the checklist | `GET /audio/device-test` 2 × 200 (16:31:00, 16:50:37) and `POST /audio/device-test/recording` 1 × 200 (16:50:49): log-verified. `GET /audio/device-test/sample`: 0 in all readable spans, not in logs. |
| 1. Device check on the desktop | Open | Not recorded | Not distinguishable without a User-Agent |
| 2. Upload-limit check | Positive | Shown as passed in the settings | 415 at 16:50:58, then 413 at 16:51:01: the two app codes the check requires at the limit and one byte above it, so the file at the limit reached the app in full. Statuses log-verified; the verdict is computed in the browser and is inferred. No `upload_limit=not_stored` warning. |
| 3. Model check, STT and TTS | Positive | Both results shown as passed in the settings | `POST /audio/device-test/inference` 1 × 200 at 16:51:07: log-verified. The outcome per capability, `checked_at` and the resolved models are not in logs and were not read back from `audio_settings`. |
| 4. App consent in a fresh Studio session | Open | Not checked | — |
| 5. Data-handling decision | Positive | Recorded for 25 November 2026 in [Mistral data retention](#mistral-data-retention) | The first switch went on at 16:30:43 on 2 December, after the decision: log-verified |
| 6. Switches on | Positive | Voice mode, dictation and read-aloud turned on | `POST /settings/audio/enable` 200 for voice mode at 16:30:43 and 16:51:16, dictation at 16:51:18 and read-aloud at 16:51:20; `POST /settings/audio/disable` 200 for voice mode at 16:30:56: log-verified. Dictation and read-aloud turn on only while their stored check counts (409 otherwise), so the checks counted at 16:51: inferred. |
| 6. Capabilities `available` | Open | Not reported separately | `GET /audio/capabilities` is not in the digest |
| 6. One dictation | Positive | Worked on 2 December and in the retest | `POST /audio/transcriptions` 1 × 200 at 20:54:08.981 on `f486aeae`; 0 in 16:06–17:48 and 0 after 20:54:09: log-verified |
| 6. One read-aloud | Positive (owner only) | Worked on 2 December and in the retest | `POST /audio/speech`: 0 in all readable spans, not in logs. No server-side evidence. |
| Voice mode on 2 December | Negative | A spoken reply stopped midway (#232) | Two voice turns on `f486aeae`, 16:58:42.675–16:59:17.008 (34.3 s) and 20:53:35.907–20:53:57.203 (21.3 s), both ended on the normal acknowledged path; transcription sockets opened at 16:58:34, 16:59:17, 20:53:28 and 20:53:57: log-verified. That code logs no reason for an ending, so the log cannot show the cut. |
| Voice mode after #233 | Positive (owner only) | Worked in the retest on 3 December | 0 voice turns on `58884810`: not in logs. No `voice_turn_end` or `voice_transcription_end` line exists yet. |
| Ignored `AUDIO_*` variables deleted in Studio | Open | Not checked | — The code ignores them since #231. |

The owner's retest on 3 December is not reflected in the production API logs: from 20:54:09 on
2 December to 13:29:43 on 3 December no owner request of any kind reached the production API, and
that span was read in full under the line limit. The playback flag that #233 added (`playback` and
`reason` with the acknowledgement, logged in `voice_turn_end`) is therefore unobserved on a real owner
turn, and read-aloud has no server-side evidence. #232 holds the analysis of the cut and #233 the fix
and its new log lines ([Audio and live voice](../../agents/audio.md)).

#### Tests with fakes

CI runs these on ready pull requests and their later updates, without a device and with the
provider replaced. They check the code paths of the gate, not this deployment:

- `apps/api/tests/test_audio_device_test.py`: the device check's owner boundary, the validated
  recording, the upload-limit codes and the model check, which stores only codes, models and
  limits.
- `apps/api/tests/test_audio_settings.py`, `apps/api/tests/test_audio_capabilities.py` and the
  PostgreSQL suite `packages/py/db/tests/test_audio_settings_pg.py`: the switches, the stored
  results and independent STT and TTS states; passed checks alone switch nothing on.
- `apps/api/tests/test_audio_transcriptions.py`, `apps/api/tests/test_audio_speech.py` and
  `apps/api/tests/test_studio_audio_owner.py`: dictation and read-aloud only for the verified owner,
  with their switch on and a passed check.
- `apps/api/tests/test_voice_turn.py`, `apps/api/tests/test_live_audio_transport.py` and
  `apps/web/src/chat/LiveVoice.test.tsx`: voice turns, the playback acknowledgement and playback
  with a fake `AudioContext` (#233).
- `apps/web/src/audio/device-checks.test.tsx` and `apps/web/src/settings/audioSettings.test.tsx`:
  the upload-limit verdicts and the audio settings page.

#### Not checked

- The device check on a desktop browser; device models, browser and OS versions. The owner named
  an iPhone with Safari only, and the logs carry no User-Agent.
- The app consent screen in a fresh Studio session.
- `GET /api/v1/audio/capabilities` reporting `available`: not in the digest.
- The stored model-check results: outcome per capability, `checked_at` and resolved models. They
  are not in logs and were not read back; the owner saw them as passed in the settings.
- The upload-limit verdict itself, which the browser computes, and the gateway bound above the app
  limit.
- Read-aloud and the device-check sample on the server: no request in the readable spans.
- Voice mode on `58884810`: no voice turn reached it, so #233's playback flag and the
  `voice_turn_end` and `voice_transcription_end` lines were not seen on a real owner turn.
- The owner's retest on 3 December in the logs: no owner request after 20:54:09 on 2 December.
- Owner activity in the unreadable spans 16:00–16:06:32 and 17:47:49–20:19:20 on 2 December.
- Whether the ignored `AUDIO_*` variables were deleted in Studio.
- A failed or missing check leaving the other capability unchanged, live: only the tests with fakes
  cover it.
- Out of scope as in #26: MP4/AAC uploads and other providers. Other devices and browsers were not
  part of this release check.

#### #26 acceptance criteria

#26 closes by owner decision. Criteria that this record cannot show stay open:

| Criterion | State |
| --- | --- |
| Device-check results on desktop and iPhone with date, browser and OS versions, and a result per step | Partly met. Date and a result per step are recorded for the iPhone from the owner's report; the desktop check and all versions are open. |
| Gateway upload bound recorded; the STT limits equal the limits the deployed path enforces | Met for the app limit. The at-limit upload reached the app (statuses log-verified, verdict inferred), and a stored upload check counts only for the current app limits (code). The bound above the app limit was not measured. |
| Synthetic inference smoke passed through the deployed API module for each capability | Met by owner observation: one model check returned 200 (log-verified), and the owner saw both results passed. The outcome per capability is not log-verified. |
| Data-handling decision in this report, dated before the first attestation | Met: 25 November 2026. The switches replace the attestation, and the first went on at 16:30:43 on 2 December. |
| Each capability `available` only after its own check; a missing or failed check leaves the other unchanged | Partly met. Dictation and read-aloud were turned on after both checks (log-verified), and the gate refuses them otherwise (code and tests with fakes). `available` and a failing check were not observed live. |
| No audio content, transcript, token, tenant ID or app URL in the repository, an issue, a PR or a log | Met for this record and its PR: status codes, counts and CET times only. |

## Runtime contract

`GET /api/v1/audio/capabilities` is browser-only and `Cache-Control: no-store`. It verifies the
caller and then reads the owner's switches and the device check's stored results locally
(`audio_settings`, #228). Inference runs only on the audio POSTs. Verified callers receive
independent `stt` and `tts` objects. Each is `unavailable` with `switched_off` while its switch
(dictation, read-aloud) is off, and `unknown` until a stored check for its current model passed.

Set `AUDIO_STUDIO_OWNER` on the API module for the intended deployment. The JSON object contains
`user_id`, `organization_id`, `workspace_id` and the exact HTTPS browser `origin` without a
trailing slash. The server uses the request-scoped Mistral Apps gateway token for the identity
lookup at `GET /v1/users/me`. It matches all three IDs and requires an explicit null `api_key`
field in the authenticated identity response. Workspace API keys, missing or ambiguous identity,
and audio POSTs from another origin return 401. Values belong in the deployment configuration.
[Mistral Users API](https://docs.mistral.ai/api/endpoint/beta/users).

`AUDIO_STT_MODEL` and `AUDIO_TTS_MODEL` default to the candidates above. The device check's
[model check](#synthetic-model-check) stores one result per capability with the probed `model`,
the reported `resolved_model`, a timezone-aware `checked_at`, `outcome`, a fixed `code`, the
checked `formats` and `app_limits`; the [upload limit check](#upload-limit-at-the-gateway) stores
when a full-size recording reached the app. A `failed` outcome reports `unavailable`. Dictation
is available only while its switch is on, the STT result passed for the configured model and the
upload check matches the app's limits of `max_upload_bytes: 10485760`, `max_duration_seconds: 120`
and `max_concurrent_requests: 1`. Read-aloud needs its switch and a passed TTS result for the
configured model, with positive limits within 500 characters, 1,000,000 bytes and 20 seconds. A
changed model or changed app limits invalidate the stored result until the check has run again;
a result dated in the future or with unknown fields never counts. The previous
`AUDIO_STT_VERIFICATION`, `AUDIO_TTS_VERIFICATION`, `AUDIO_DEVICE_TEST_UNTIL` and
`AUDIO_LIVE_TEST_*` variables are ignored.

## Production runtime follow-up

- The existing signed-in Chromium session reached the production gateway on the same origin.
  The probe initiated no new connector consent. A fresh session and the corresponding
  embedded-flow permissions still need separate evidence.
- The documented Users API resolved the deployment workspace key to the same owner and tenant
  and reported an API-key context. That credential is excluded by the app's verifier.
- The production-target API image installs Debian FFmpeg and FFprobe 7.1.5, both with the
  seekable descriptor protocol. As the image's non-root runtime user, the validator accepted
  synthetic WebM/Opus at 1.5 and 119.5 seconds and rejected 121 seconds. FFprobe 7.1.5 omitted
  the first AAC packet's duration on the local fragmented MP4 fixture, so the validator
  rejected it conservatively. Keep fragmented MP4 out of the Studio formats pending a
  compatible, validated runtime.

## Mistral data retention

On 19 November 2026, the Admin organization ID matched the ID in the production deployment
manifest. **Admin → Vibe → Datenschutz** showed no active Zero Data Retention (ZDR) entry.
The API training opt-in and Labs toggle were off in the separate API privacy settings.
The Vibe chat expiry control applies to Vibe chats. Mistral's standard API terms describe
processing followed by 30 rolling days of retention of inputs and outputs for abuse
monitoring, subject to exceptions and any applicable organization agreement. Use that standard
as the release assumption until Mistral confirms a different effective policy for the app's
inference credential. Keep verification calls synthetic.

Owner decision (25 November 2026): the release accepts this standard API retention for audio
requests, as for the chat text the app already sends to Mistral. ZDR is not a release
condition. Revisit the decision if the models, the credential or Mistral's terms change.
[Mistral Privacy Policy](https://legal.mistral.ai/terms/privacy-policy/),
[Admin privacy settings](https://admin.mistral.ai/vibe/privacy).

Mistral covers `/v1/audio/transcriptions` and `/v1/audio/speech` under approved organization
ZDR for eligible stateless requests. It excludes Public Preview and Labs models, even under an
approved organization setting. `voxtral-mini-transcribe-3` aliases `voxtral-mini-transcribe-3-0`
and the configured `voxtral-mini-tts-3-0` uses the same Voxtral 3 generation. Both are Public
Preview. If the release requires ZDR, obtain organization activation and confirm coverage for
the two selected model IDs before attesting. The Audio API's policy is separate from the app's
Postgres chat history and from any Studio Observability traces.
[Mistral zero data retention](https://docs.mistral.ai/admin/monitor-comply/zero-data-retention),
[Voxtral model mapping](https://docs.mistral.ai/studio/audio/migrate-from-voxtral-2),
[Transcribe 3 model card](https://docs.mistral.ai/models/voxtral-mini-transcribe-3-0),
[TTS 3 model card](https://docs.mistral.ai/models/voxtral-mini-tts-3-0).

## App routes with live inference

On 19 November 2026, the production-target API image ran the real audio routes, PostgreSQL
lock and reply lookup against a disposable loopback database. The app used the workspace
inference credential and sent only the bundled synthetic utterance and the same fixed text.
The test supplied a loopback owner fixture and in-process release attestations. Studio gateway
behavior and the deployed module's credential still require the production smoke.

| App route and model | Result |
| --- | --- |
| WebM/Opus STT with `voxtral-mini-transcribe-3` | HTTP 200. The normalized draft matched the synthetic source. |
| TTS with `voxtral-mini-tts-3-0` and `voice_481` | HTTP 200. FFmpeg decoded 19,121 bytes of MP3 to 2.717 seconds. |
| WebM/Opus STT with `voxtral-mini-2602` | HTTP 200. The normalized draft matched the synthetic source. |
| TTS with `voxtral-mini-tts-2603` and `voice_481` | App HTTP 503. Mistral lists this German voice as a Voxtral 3 addition. |
| TTS with `voxtral-mini-tts-2603` and `gb_jane_neutral` in the local process | HTTP 200. FFmpeg decoded 15,947 bytes of MP3 to 2.220 seconds. Acceptability of this preset for German playback remains untested. |

The routes denied a missing owner, missing verification and a stopped assistant reply.
Successful responses had `Cache-Control: no-store`, and the chat message count stayed at two
throughout. A release with the legacy models would require checking model support, retention
coverage and the selected voice.
[Mistral preset voice compatibility](https://docs.mistral.ai/studio/audio/voice-agents/configuration#voxtral-tts-2-voices).

A follow-up Playwright run used Chromium 158.0.8127.18 and the same API image with the configured
Voxtral 3 models. The browser's recorder received the bundled synthetic utterance through a
fake microphone. After the explicit upload, the provider transcript appeared in the editable
composer alongside existing text. A separate manual send reached the synthetic chat fixture.
Reading that fixture's saved assistant reply used Mistral's live MP3, which Chromium played
through the `ended` event. Playwright restricted the browser to the loopback app and API.

## Owner device check

Open `/audio-device-test` in an existing Studio session, or follow „Geräteprobe öffnen“ under
„Einstellungen → Assistent → Audio“. The check is open whenever the bound owner calls it (#228); each request
requires the Studio owner binding, and nothing expires.

The page uses the chat recorder's actual WebM/Opus output and the same multipart upload limits
and FFmpeg checks as transcription. The API releases the temporary file and returns a fixed
editable test draft. Playback uses a bundled German MP3 generated offline with Piper
and FFmpeg's libraries. Recording and playback use no audio model, chat turn or connector. The whole
check stores only the results described in the two sections below; the switches stay as the
owner set them.

### Upload limit at the gateway

“Check the upload limit” uploads two zero-filled files declared as WebM/Opus to the device
check's recording route: exactly the app's `max_upload_bytes` (10,485,760 bytes) and one byte
more. The app rejects both before any model is involved. Only the code each size must produce
proves that the whole body reached the app: 415 `audio_format_unsupported` at the limit, because
the container check runs after the full upload, and 413 `audio_too_large` above it. Any other
app code, for example a busy transcription slot, makes the result unclear. An answer without an
app code, or a dropped connection, means the gateway or the connection stopped the upload. The
page then tries 8, 4, 2 and 1 MiB and reports the largest size that arrived in full. If the
proven bound is below the app limit, lower `MAX_BYTES` in `apps/api/src/api/audio/containers.py`
to it, because a stored check counts only for the current `TRANSCRIPTION_APP_LIMITS`. When the
at-limit file arrives in full, the app stores a passed check with those limits for the settings.
The normal case uploads about 20 MB.

### Synthetic model check

“Run the model check” calls `POST /api/v1/audio/device-test/inference`
(`audio_device_test_inference`). Like every audio POST it requires the Studio owner and the
configured browser origin. It holds the transcription lock, so a second run waits (429). The route validates the bundled synthetic recording
`apps/api/src/api/audio/device-sample.webm` with the production validator. It sends that file
to `/v1/audio/transcriptions` with `AUDIO_STT_MODEL` and the language `de`, and the fixed sample
sentence to `/v1/audio/speech` with `AUDIO_TTS_MODEL` and the default German voice. Speech uses
the largest limits a stored speech result may carry: 500 characters, 1,000,000 bytes and 20 seconds.
Both calls use the deployed API module's own inference credential, one after the other, and a
failure of one does not stop the other.

For each capability the response names the outcome, a fixed code on failure, the configured
model and the duration of the provider call. STT adds the reported model and whether the
normalized transcript equals the sample sentence; TTS adds the MP3 size. The response contains
no transcript text and no audio. The app stores only each capability's result (model, resolved
model, time, outcome, code, formats and limits) and reports `stored`; an STT run counts as passed
only when the transcript matched the sample. Each run is a paid provider call. The tests replace the provider, so CI never calls Mistral.

Both German fixtures hold the same synthetic utterance. Until December 2026 it came from eSpeak NG,
whose robotic voice made a streaming recognizer switch to English (#258). It now comes from Piper
(`piper-tts` 1.9.1) with the voice `de_DE-thorsten-medium` of `rhasspy/piper-voices`, whose model
card names the Thorsten-Voice dataset and its CC0 licence. The model file's SHA-256 is
`fd270eb3d1ebf91d763f8a0f949b1b1bebdfefaea18c3aaf8577dd34536e064f`. The sentence „Eine gelbe Ente
schwimmt im Teich.“ was synthesized with `noise_scale` and `noise_w_scale` 0, then encoded from the
22,050 Hz WAV through PyAV with bit-exact flags:

- `device-sample.mp3`: libmp3lame, 22,050 Hz mono, 48 kbit/s, 11,800 bytes.
- `device-sample.webm`: libopus, 48,000 Hz mono, 32 kbit/s, application `voip`, 8,271 bytes, 1.858
  seconds of decoded audio.

The English fixture `apps/api/src/api/audio/device-sample-en.webm` (#298) is Flite 2.2's CMU US SLT
voice reading "A yellow duck swims in the pond." to WAV, transcoded with the same flags:

```bash
flite -voice slt -t "A yellow duck swims in the pond." /tmp/device-sample-en.wav
ffmpeg -v error -nostdin -i /tmp/device-sample-en.wav -map 0:a:0 -ac 1 -ar 48000 \
  -c:a libopus -b:a 32k -fflags +bitexact -flags:a +bitexact -map_metadata -1 -f webm \
  apps/api/src/api/audio/device-sample-en.webm
```

With FFmpeg 6.1.1, two runs produced the same 9,343-byte file. Only an own speech server runs the
English sample; Mistral's check stays German.

### Remaining owner steps before using audio

1. Open `/audio-device-test` in the Studio session on the desktop and on the iPhone (Safari 18.4
   or later). Record and upload, check the microphone prompt inside the Studio frame, and play
   the sample.
2. Run “Check the upload limit” once and record the verdict and each line.
3. Run “Run the model check” once and record both results with `checked_at`.
4. Open the app in a fresh Studio session and record whether an app consent appears.
5. Under „Einstellungen → Assistent → Audio“ confirm that both checks passed for the configured models and
   the upload limit is checked, then turn on dictation, read-aloud and voice mode as needed.
6. Confirm that `GET /api/v1/audio/capabilities` reports both as `available`, then run one
   regular transcription and one reply read aloud with synthetic speech.
7. Delete the ignored variables `AUDIO_DEVICE_TEST_UNTIL`, `AUDIO_LIVE_TEST_ENABLED`,
   `AUDIO_LIVE_TEST_ORIGIN`, `AUDIO_LIVE_TEST_UNTIL`, `AUDIO_STT_VERIFICATION` and
   `AUDIO_TTS_VERIFICATION` from the API module in Studio.

The owner ran these steps on 2 December 2026; the
[release record](#studio-release-on-2-and-3-december-2026-26) holds the results.

## Repeat the Chromium recording offline

[The browser probe](../../../tools/audio_browser_probe.cjs) exercises Chromium's default recorder
and the supported explicit formats from the audio capability contract. Playwright grants microphone
access in a disposable context using Chromium's synthetic microphone. The container probe checks
the bytes from the real browser muxer. The output is one JSON line per recorder option with versions,
MIME type, track state and validation results. The script deletes the temporary clips after the run.

Install Playwright in a scratch directory or provide an existing installation on `NODE_PATH`.
Use FFmpeg and FFprobe with the descriptor protocol, as in the container check.

```bash
playwright_dir=$(mktemp -d)
npm install --prefix "$playwright_dir" --no-save --no-package-lock playwright@1.61.0
"$playwright_dir/node_modules/.bin/playwright" install chromium
NODE_PATH="$playwright_dir/node_modules" node tools/audio_browser_probe.cjs
```

You can pass an installed Chromium executable as the only argument. An unsupported explicit format
is reported separately. The script exits with status 1 if recording or validation fails or if a
microphone track remains active. This loopback run uses a synthetic input and a programmatic permission
grant. The Studio embedding and real-device checks remain required.

## Reproduce with synthetic data

Create a private temporary directory and use eSpeak NG 1.52.0 to generate the German fixture.
Run the provider probe from the checkout with existing authorized app configuration. Set
`probe_script` to its absolute path if that checkout is separate. Enable `--live` only for this
synthetic data. Every inference call uses the same German utterance.

```bash
scratch=$(mktemp -d)
probe_script=tools/audio_provider_probe.py
espeak-ng -v de -w "$scratch/synthetic.wav" 'Eine gelbe Ente schwimmt im Teich.'
bash tools/uv.sh run --no-sync python "$probe_script" tts "$scratch" --live
bash tools/uv.sh run --no-sync python "$probe_script" wav "$scratch" --live

ffmpeg -v error -i "$scratch/synthetic.wav" -map 0:a:0 -c:a aac \
  -movflags frag_keyframe+empty_moov+default_base_moof "$scratch/recorded.mp4"
bash tools/uv.sh run --no-sync python "$probe_script" mp4 "$scratch" --live
```

The probe script is [audio_provider_probe.py](../../../tools/audio_provider_probe.py). For the
browser pass, launch an isolated Playwright Chromium with `--use-fake-device-for-media-stream`
and `--use-file-for-fake-audio-capture=<scratch>/synthetic.wav`. Serve an empty test page on
loopback, grant its microphone permission in the browser context and call
`getUserMedia({audio:true})`. Record for 2,270 ms, wait for the final data and stop events, then
write the resulting blob as `recorded.webm`. Repeat with explicit WebM/Opus, MP4/AAC and the
default recorder option. Check the top frame and cross-origin test frames with and without
`allow="microphone"` using `isSecureContext`, the document feature policy and the permission
query. Serve the returned `output.mp3` from that origin, play it from a button handler, and
observe the `ended` event. Stop all tracks and close the browser and local servers.

```bash
bash tools/uv.sh run --no-sync python "$probe_script" webm "$scratch" --live
ffprobe -v error -show_entries \
  format=format_name,duration,size:stream=codec_name,sample_rate,channels \
  -of json "$scratch/recorded.webm"
ffprobe -v error -show_entries \
  format=format_name,duration,size:stream=codec_name,sample_rate,channels \
  -of json "$scratch/output.mp3"
```

Check the two fixture files locally with either command. An accepted file exits with 0 and a
rejected file exits with 1. The option runs without provider credentials.

```bash
bash tools/uv.sh run --no-sync python "$probe_script" webm "$scratch" --validate-container
bash tools/uv.sh run --no-sync python "$probe_script" mp4 "$scratch" --validate-container
bash tools/uv.sh run --no-sync pytest -q tests/test_audio_container_probe.py
```

The test suite generates the synthetic boundary fixtures. Close the local processes and delete
the scratch directory after inspecting the results.

## Repository checks

- `bash tools/uv.sh run --no-sync pytest -q apps/api/tests tests` passed 1,172 tests, including the owner boundary, separate capability states, and publication hygiene.
- `bun run check` passed build, type checks, and generated-client drift checks. `bun run test -- --output-style=static` passed the three project test targets. The database target skipped 205 PostgreSQL cases.
- The API suite emitted a pre-existing `Connection._cancel` coroutine warning, which also appeared on the unchanged baseline.
- The follow-up review added offline regression tests for provider-only evidence, exact STT limits, and redaction of invalid probe arguments.
- The container follow-up ran `bash tools/uv.sh run --no-sync pytest tests apps/api/tests packages/py -q`
  with 1,279 passed and 211 skipped. `bun run check` and `bunx nx run web:test` passed.
