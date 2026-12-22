# Audio and live voice

Part of the agent instructions: [AGENTS.md](../../AGENTS.md) links here from its index, and its rules apply here too.

## Speech server (#257)

`api/audio/server.py` picks the speech server for dictation and read-aloud: `AUDIO_PROVIDER`
`mistral` (Voxtral on `api.mistral.ai`) or `openai_compatible` (`AUDIO_BASE_URL`, OpenAI's
`/audio/transcriptions` and `/audio/speech`); unset, it follows `DEPLOYMENT_PROFILE`
(settings in `env/audio_server.py`). `AUDIO_BASE_URL` passes the same check as `LLM_BASE_URL`
(`api.llm.check_base_url`). Mistral accepts only `voxtral-…` model IDs; the OpenAI-compatible
provider accepts exactly the configured `AUDIO_STT_MODEL` and `AUDIO_TTS_MODEL` (plain IDs such as
`Systran/faster-whisper-small`) and sends nothing for any other. Its transcription answer names no
model, so the configured one is reported. Speech returns raw MP3, checked against the same size
bound and MP3 header as Mistral's. The pace goes into `speed` (0.85 slow, 1.15 fast), never as
Mistral's pace tags. The voice catalogue is exactly `AUDIO_TTS_VOICE_DE` and `AUDIO_TTS_VOICE_EN`
(always verified, no request); the catalogue's `defaults` name the voice per language, which the
settings preview uses when none is selected, and the preview uses the selected voice while it is in the catalogue,
else the listed default, and stays off for a language with neither (#307, #309). On the own server the device check runs per language (#298):
transcription with the German and the English synthetic recording, speech for each language with a
configured voice. A language passes recognition when the normalized transcript has as many words as the
sample and at most one differs; Mistral's check needs the exact words. The device check and the audio
settings name the passed and failed languages. The stored probe lists the passed `locales` (empty when
every language failed), and dictation, read-aloud and the
voice preview answer 503 `audio_unavailable` for a language it does not cover (a Mistral probe
carries no `locales` and covers both). `audio_capabilities_get` repeats those `locales` on an available capability, and the composer offers the microphone and read-aloud only in a covered app language (#307); a recording already under way stays until it is uploaded or discarded (#309). A stored probe records `server`
(`openai_compatible:` plus the SHA-256 of `<scheme>://<host>[:<port>]<path>`, so neither credentials
nor a hostname are stored; absent means Mistral) and counts as `server_changed` after the server
changes. `audio_capabilities_get` reports the active `provider`, and the web notices name exactly
that speech service (Mistral or the own speech server), falling back to the neutral text while it
loads. The OpenAI-compatible client runs under the chat
provider's transport-log suppression, so httpx and httpcore log nothing about it.

## Voice mode on own servers (#258)

With `AUDIO_PROVIDER=mistral` live voice mode runs on Mistral's realtime API, and never in the
`selfhosted` profile (#296). With `openai_compatible` it runs on the owner's servers in either profile
and contacts Mistral for no audio. `api/audio/live_own.py` provides the sessions that
`live_provider.mistral_live` provides otherwise; the routes and `voice_turn.py` choose by
`server.own_server()`, and everything below about live voice (owner, origin, switch rechecks, bounds,
logs) applies to both.

- **Settings** (`env/audio_realtime.py`): `AUDIO_REALTIME_BASE_URL` (checked like `AUDIO_BASE_URL`),
  `AUDIO_REALTIME_MODEL`, optional `AUDIO_REALTIME_API_KEY` and `AUDIO_REALTIME_ALLOW_INSECURE_HTTP`,
  and `AUDIO_REALTIME_SILENCE_MS`. Without a valid URL and model `audio_settings_get` reports
  `voice_mode_supported: false`, turning voice mode on answers 409 `audio_voice_mode_unsupported`, and
  `live_voice_allowed` is false even when the stored switch is on.
- **Recognizer** (`recognizer.py`): the turn logic knows only the `Recognizer` protocol. Another
  streaming server gets its own class there and a choice in `get_recognizer()`. `RealtimeRecognizer`
  speaks llama.cpp's `/v1/realtime?intent=transcription`. Words the model holds back at a plain commit move to
  the next item, so every turn has its own connection and ends with `"final": true`. An error
  event, a dropped connection, a malformed event or a `completed` before the end fails the session;
  unknown well-formed events are ignored. When the completed text differs from the streamed one (spaces,
  capitals, punctuation, a corrected word), only the words after the streamed ones are added. No redirect
  is followed, and the WebSocket library's log is dropped. Closing is bounded too, because the library
  first waits until the server has read everything sent.
- **Pauses** (`pauses.py`): Silero VAD (`pysilero-vad`, MIT) runs on the CPU over 32 ms frames
  resampled to 16 kHz. A turn starts after three speech frames and includes about 300 ms before
  them; it ends after `AUDIO_REALTIME_SILENCE_MS` without speech. Audio between turns is never sent.
- **Turns** (`turns.py`): emits the events the browser knows from Mistral (`turn.start`,
  `transcription.text.delta`, `turn.end`, `transcription.done`). A connection is opened and closed once
  before the first frame, so an unreachable server fails early. `turn.end` follows the turn's last
  word. The browser submits 480 ms after it unless the next `turn.start` arrives, so after the first turn
  speech that has begun is announced at once, without waiting for its recognizer connection, but never
  before the previous `turn.end`. The first `turn.start` waits for the connection, so an unreachable
  recognizer does not look like a turn. At most ten seconds of audio wait for the recognizer, each write
  to it may take ten seconds, a turn has at most 8,000 characters, and its last text is due within
  15 seconds of its end, the final commit included.
- **Speech**: one `/v1/audio/speech` request per sentence (longer ones split at spaces within 500
  characters), its MP3 decoded by the image's FFmpeg to 24 kHz float32. The pace goes into `speed`. `audio_live_speech` checks
  voice mode again before each piece of a saved reply is sent and ends the audio when it is off.
- **Availability**: the device check streams both synthetic recordings through a live session and
  stores `live_probe` with its own `server` digest. It also decodes the spoken samples of the speech check
  as live playback does and stores the languages that worked as `playable_locales`; dictation and
  read-aloud do not depend on them. Voice mode is ready when one language passed both
  that check and the speech check and is playable. `live_voice_covers` refuses the other languages in the status,
  transcription, turn and speech routes. `audio_live_status` takes the browser's `locale` and returns
  `shows_words`, with which the overlay shows the words while they are spoken; Mistral's mode shows none.
- Tests use a fake recognizer (`tests/support/realtime_server.py`), a fake speech server and, outside the
  tests of the decoding itself, a fake decoder, because CI has no FFmpeg. No real
  server has been tested through the app yet; the evaluation in #258 measured the model alone.

## Audio operations and live voice

`audio_capabilities_get` and the paid `audio_transcribe` and `audio_speech` operations stay browser-only. The audio subtree verifies the Studio gateway's
caller with the Mistral Users API against the API module's `AUDIO_STUDIO_OWNER` binding.
Workspace keys and missing identity are denied. Audio POSTs also require the configured
browser origin. Dictation (STT) and read-aloud (TTS) are gated independently by the owner's
switches and the device check's stored results ([Audio switches](#audio-switches-228)). STT
validates the container, codec and duration before contacting Mistral. A transient PostgreSQL lock limits transcription to one active request
per app database. The browser appends a successful transcript to the current draft.
Speech takes a conversation and message reference, reads a visible and complete assistant
reply from local history. The effective language selects the saved preset, or `voice_481` for
German and `voice_478` for English by default; the revision-guarded pace selects a provider-only
tag, never stored in history.
Voice settings are revision guarded per language, with `null` selecting the existing default. The
owner-only preset catalogue is cached for ten minutes (failures for one minute), excludes custom voices, and falls back
to the default when the selected preset cannot be verified. A paid owner-and-origin-bound preview
speaks only a fixed localized sample, using the stored passed speech probe for the configured model
(not the read-aloud switch), its bounds and the one-at-a-time database lock. Both operations are browser-only. Live turns select the preset of the resolved
language; its fixed progress phrase and reply use the same voice.
Stored speech results count only within 500 characters, 1,000,000 MP3 bytes and 20 seconds. All audio responses use `Cache-Control: no-store`.
The owner-only `audio_device_test_get`, `audio_device_test_record`, `audio_device_test_inference`
and `audio_device_test_sample` operations are open whenever the bound owner calls them and remain
browser-only; nothing expires.
Live voice is a separate owner-and-origin-bound path that works only while the voice-mode switch
is on; the origin must equal `AUDIO_STUDIO_OWNER`'s `origin`. Its status and speech POSTs
remain browser-only, and the transcription WebSocket is not part of OpenAPI or the agent
facade.
Manual speech accepts only a saved, authorized assistant-message reference. Live voice turns use
an owner- and origin-bound WebSocket running the same chat agent and resolved conversation context.
Its speech provider receives fixed localized progress phrases and visible assistant deltas generated
by that turn, grouped into sentences, with an early first phrase at a safe punctuation or word boundary.
At most one fixed progress phrase precedes reply audio; a timer phrase is suppressed after the first
answer token. Email addresses and URLs with a scheme, www prefix or path are removed from spoken
reply text without changing history; bare hostnames can be sender names and remain. The speech session
opens alongside the model stream and closes on completion, failure, interruption or revocation;
browser-supplied speech text is never accepted. STT receives the effective locale before
audio; the speech voice and pace are fixed for each turn. Content-free timings contain no text or
identifiers; only recognized public model IDs enter timing logs. Scope and the voice-mode switch are rechecked
during synthesis and while playback is outstanding; turning voice mode off ends a turn like a revocation
(`context_revoked`), and the transcription WebSocket checks the switch every five seconds from the accept on, also
while the provider connection is still being set up, and once more after the provider handshake before it forwards the
first queued frame; turning voice mode off closes it with 1008 and ends the provider connection. The socket stays open until playback finishes
or the turn is stopped, disconnected or revoked. A chat error (such as `model_access`) or a stopped
reply is forwarded as the turn's last event; `context_revoked` follows only a real revocation (#225).
Voice mode then ends in the browser. After refused model access its status says so in short
(`audio.liveModelAccess`, „Bei Mistral fehlt Zugang oder Guthaben.“), the chat notice gives the full
reason, and neither offers a retry; every other failure keeps „Sprachmodus nicht verfügbar“
(`audio.liveError`). The chat session reports the turn's code through `send`'s `onError` option (#225). A stopped assistant fragment is not fed back into
the model for a subsequent voice turn. Live transport and provider behavior require Studio verification.
Reply audio reaches the browser as whole float32 samples: the server carries a partial sample over to
the next piece of the same sentence and drops one left at a sentence end, so later sentences stay
aligned. The browser plays all pieces of a turn as one stream on the session's single audio context
and microphone track; between turns only the transcription socket closes and reopens. A piece it
cannot decode, or a failed read, ends reading but never stops audio that is already scheduled. A
context that becomes `suspended` or `interrupted` (WebKit's state for an iOS audio-session
interruption) only pauses the queued audio until it runs again; the browser reports it but does not
resume the context itself.
The acknowledgement `playback_finished` carries `playback` and `reason`: `complete`, optionally with
`trailing_bytes` (a partial sample was left at the end) or `no_audio`; or `cut` with `interrupted` or
`suspended` (the context left `running` while audio was queued), `ended_early`, `playback_error`,
`audio_failed` (the server reported a speech failure) or `user_stop`. `ended_early` means that a source
reported its end more than 250 ms before its own scheduled end, or that one pending period (from
scheduling a source while none is pending to the end of the last pending one) lasted more than 100 ms
less than the audio scheduled in it. Each period is judged on its own: a render callback renders its
frames ahead of real time, so a fully played period can come out up to one callback short, and summed
over a turn those errors would look like a cut. The second check also catches pieces that arrive at
playback rate (at most 250 ms each) and never wait in a queue, but not a lost stretch of 100 ms or
less; pauses between sources count in neither. The server still accepts an acknowledgement with only `event` from
older builds and ends the turn as `invalid_ack` on anything else. It logs one line per turn:
`voice_turn_end=<end> playback=<flag or none> reason=<code or none> audio_ms=<n>
expected_end_ms=<n or none> first_audio_to_ack_ms=<n or none> partial_samples=<n>`, with `<end>` one
of `acked`, `chat_ended`, `revoked`, `cancelled`, `invalid_ack`, `client_disconnect` or `failed`.
`audio_ms` counts all audio sent (filler and reply). `expected_end_ms` is the earliest end of its
playback, counted from the send times so that pauses between sentences are included; an
acknowledgement that comes before it means playback ended early. A later one does not prove that all
audio was heard: when pieces arrive at playback rate, the server sees at most the last piece's shortfall,
so the browser's flag is the primary signal. Each transcription socket logs `voice_transcription_end=<end>
close=<code or none> class=<error class or none>`, with `<end>` one of `client_closed` (the browser's
close code), `switch_off`, `refused`, `busy`, `locale_invalid`, `session_limit`, `failed` or `ended`.
Neither line holds content, close reasons or identifiers (#232).
`ui_settings.voice_model` is revision guarded and defaults to `chat`. A separately selected model
must be available and support chat tools; if it later becomes unavailable or cannot be verified,
voice turns use the conversation's model. Text turns keep the conversation model. Voice turns use
`none` reasoning for verified Small 4 and Medium 3.5, `low` for Large 4, and omit the parameter
for other or unresolved models. When setting the parameter, the resolved model ID is pinned.
The device check's recording and sample routes validate WebM and return a fixed test draft or
bundled sample without calling an inference service. Only the explicit, paid
`audio_device_test_inference` smoke calls Mistral: one at a time under the transcription lock, it
sends the bundled synthetic WebM/Opus recording and the fixed sample sentence with the app's
inference credential. It returns outcome codes, models, durations and sizes, never text or audio,
and stores the outcome per capability in `audio_settings` (`stored: false` when that write failed).
See the [audio probe](../superpowers/probes/2026-11-19-audio-capabilities.md).

## Audio switches (#228)

The owner turns voice mode, dictation and read-aloud on and off in the app under
„Einstellungen → Audio“ (`/settings/audio`); no Studio variable and no module restart is involved.
`audio_settings` is a single-owner row (`owner_scope = installation`; no row means everything off)
with the three switches, one shared `revision` and the device check's stored results. Every
request recomputes what works, so a switch that is off, a changed model or changed app limits
apply to the next request.

- **Who switches** (same as the agent access switch): `audio_settings_enable` needs the bound
  owner's browser session (`AUDIO_STUDIO_OWNER`, Users API identity, configured origin on the
  POST) and `expected_revision`; workspace keys, API-key identities, missing identity and a wrong
  origin are refused before anything changes, an unconfirmed sign-in answers 503. Without a valid
  binding turning on answers 409 `audio_settings_owner_unbound`. `audio_settings_disable` needs no
  identity, no revision and no binding, passes the `/api/v1` caller gate for every caller
  (`ALWAYS_ALLOWED_OPERATIONS`) and always advances the revision, so a pending turn-on from another
  tab goes stale. `audio_settings_get` is browser-only. All three are in `MUTATING_OPERATIONS` or
  the browser-only list and never in the Studio read list.
- **When a stored result counts:** dictation turns on only with a passed STT probe for the
  configured `AUDIO_STT_MODEL` and a passed upload-limit check for the current
  `TRANSCRIPTION_APP_LIMITS`; read-aloud only with a passed TTS probe for `AUDIO_TTS_MODEL`
  (409 `audio_check_required` otherwise, checked on the locked row). Voice mode needs no check with
  Mistral, and the live and speech checks on own servers. The STT probe counts as passed
  only when the transcript matched the sample. A changed model or changed limits invalidate the
  stored result without deleting it (`model_changed`, `limits_changed`); a switch that is on then
  stops working until the check passes again, and the settings page says so. Future `checked_at`
  values, unknown fields and limits outside the app's bounds never count.
- **Recording formats:** dictation offers only the formats a passed STT probe verified. The probe
  sends a WebM/Opus sample, so it lists only `audio/webm;codecs=opus`; a browser that can only
  record `audio/mp4` gets no dictation until a probe verifies that format.
- **Upload limit:** `audio_device_test_record` records a passed check when a recording body of at
  least `max_upload_bytes` reached the app in full (the browser check sends exactly that size), with
  the limits it was checked against. A failed write is logged without content and leaves the answer
  unchanged.
- **Stored data:** model, resolved model, time, outcome, refusal code, formats and limits; never
  audio, transcripts or identities. Writing results keeps the switches and the revision.
- **Removed variables:** `AUDIO_DEVICE_TEST_UNTIL`, `AUDIO_LIVE_TEST_ENABLED`,
  `AUDIO_LIVE_TEST_ORIGIN`, `AUDIO_LIVE_TEST_UNTIL`, `AUDIO_STT_VERIFICATION` and
  `AUDIO_TTS_VERIFICATION` are ignored if still set in Studio and can be deleted there.
  `AUDIO_STUDIO_OWNER`, `AUDIO_STT_MODEL` and `AUDIO_TTS_MODEL` stay.

## Audio session in the web app

A Home Screen web app (standalone PWA) must not interrupt other apps' audio at launch, and only an
explicit audio action may take the audio session. `apps/web/src/audio/session.ts` wraps the W3C
Audio Session API (`navigator.audioSession.type`) and does nothing where the API is missing or
refuses a type. The root route's document (`shell/RootDocument.tsx`, rendered by `routes/__root.tsx`
as its `shellComponent`) sets `ambient` at app start, before any audio
code runs. Dictation (`chat/AudioRecorder.tsx`) and voice mode (`chat/LiveVoice.tsx`) set
`play-and-record` before `getUserMedia`; read-aloud (`chat/SpeechPlayback.tsx`) and the voice sample
in the settings (`settings/LanguageSettings.tsx`) set `playback` before `play()`. Every stop, end,
error, abort and `visibilitychange` cleanup path sets `ambient` again, so other apps' audio can
play once the action is over. The behavior on a real iPhone is not covered by CI; the unit tests
use a fake `navigator.audioSession`. The startup test (`audio/session.test.tsx`) imports the
production `Route` from `routes/__root.tsx` and renders its `shellComponent`, so unwiring the shell
or the `initAudioSession()` call fails it. That is why `routes/__root.tsx` and `shell/RootDocument.tsx`
load without Vite: the service worker's and the stylesheet's bundled URLs are imported lazily where
they are used, and the contributed root screens reach the root route through `RouterContext.rootScreens`
(`router.tsx` fills it from `root-screens-source.ts`, whose `import.meta.glob` is Vite-only).
