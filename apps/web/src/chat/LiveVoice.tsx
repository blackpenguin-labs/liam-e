import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { apiBaseUrl } from '../api/client-config'
import { audioLiveSpeech, audioLiveStatus } from '../api/generated/sdk.gen'
import { unwrap } from '../api/unwrap'
import { setAudioSessionType } from '../audio/session'
import { IconButton } from '../ds'
import { useFocusTrap } from '../ds/useFocusTrap'
import { useI18n } from '../i18n/I18n'
import { useUnsavedInput } from '../shell/unsavedInput'
import { createLiveVoice } from './live-voice'
import type { PlaybackReport, VoiceAudio } from './transport'

type Reply = { conversationId: string; messageId: string }
type Props = {
  conversationId?: string
  disabled: boolean
  contextKey: string
  /** Resolves to the saved reply, or to nothing when the turn stopped or failed; `onError` gets a failed turn's code. */
  send: (text: string, audio?: VoiceAudio, sttElapsedMs?: number, conversationId?: string, onConversationId?: (id: string) => void, onError?: (code: string) => void) => Promise<Reply | undefined>
  stopChat: () => void
  registerStop: (stop: (() => void) | null) => void
  onStart?: () => void
  onActiveChange?: (active: boolean) => void
}

/** A voice turn whose chat ended without a reply; `code` is the chat's error code, if it sent one. */
class ChatTurnFailed extends Error {
  constructor(readonly code?: string) { super('chat_failed') }
}

// Transcription input is signed 16-bit little-endian mono at 24 kHz.
function pcm(input: Float32Array, inputRate: number): ArrayBuffer {
  const count = Math.floor(input.length * 24000 / inputRate)
  const output = new ArrayBuffer(count * 2), view = new DataView(output)
  for (let i = 0; i < count; i++) {
    const sample = Math.max(-1, Math.min(1, input[Math.floor(i * inputRate / 24000)] ?? 0))
    view.setInt16(i * 2, sample < 0 ? sample * 32768 : sample * 32767, true)
  }
  return output
}

export async function playReply(context: AudioContext, reply: Reply, signal: AbortSignal, locale?: 'de' | 'en') {
  // The generated schema describes binary output as Blob, but parseAs: stream returns response.body.
  const stream = await unwrap(audioLiveSpeech({ body: { conversation_id: reply.conversationId, message_id: reply.messageId, ...(locale ? { locale } : {}) }, parseAs: 'stream', signal, throwOnError: true })) as unknown as ReadableStream<Uint8Array> | null
  if (!stream) throw new Error('audio_unavailable')
  const outcome = await playPcm(context, stream, signal)
  if (outcome === 'playback_error' || outcome === 'no_audio') throw new Error('audio_unavailable')
}

type PcmOutcome = 'completed' | 'trailing_bytes' | 'no_audio' | 'interrupted' | 'suspended' | 'ended_early' | 'playback_error' | 'aborted'

// A source that reports its end this much sooner than its own scheduled end was stopped early,
// for example by the platform (#232). The margin covers a context clock that lags behind page time.
const EARLY_END_MS = 250
// A pending period runs from scheduling a source while none is pending to the end of the last one.
// It can come out shorter than its audio by up to one render callback, because a callback renders
// its frames ahead of real time; a larger shortfall in one period means audio was lost (#232).
// Unlike the per-source margin, this also catches pieces that arrive at playback rate and never wait
// in a queue. Each period is judged on its own, so callback errors do not add up over a turn.
const MISSING_AUDIO_MS = 100

/**
 * Plays float32 PCM pieces back to back and resolves once the scheduled audio has ended.
 *
 * Only an abort stops audio that is already scheduled. A piece that cannot be decoded, or a failed
 * read, ends reading instead: what was scheduled plays to its end. The outcome says why a reply
 * may have been shorter: an error, audio that ended sooner than its length, or a context that was
 * interrupted (WebKit) or suspended while audio was queued (#232). Such a context only pauses the
 * queued audio and is not resumed here; it is reported so the server log can tell it apart.
 */
async function playPcm(context: AudioContext, stream: ReadableStream<Uint8Array>, signal: AbortSignal): Promise<PcmOutcome> {
  if (signal.aborted) { await stream.cancel(); return 'aborted' }
  const reader = stream.getReader(), sources = new Set<AudioBufferSourceNode>()
  const endings: Promise<void>[] = []
  let next = context.currentTime, remaining = new Uint8Array(0), failed = false, gotAudio = false, early = false
  // The current pending period: when it began and how much audio was scheduled in it.
  let pendingSince = 0, pendingAudioMs = 0
  let interruption: 'interrupted' | 'suspended' | undefined
  const abort = () => { void reader.cancel(); sources.forEach(source => { try { source.stop() } catch { /* already stopped */ } }) }
  const watchState = () => {
    // `interrupted` is WebKit's state for an audio-session interruption.
    const state = context.state as string
    if (!sources.size) return
    if (state === 'interrupted') interruption = 'interrupted'
    else if (state === 'suspended') interruption ??= 'suspended'
  }
  signal.addEventListener('abort', abort, { once: true })
  context.addEventListener?.('statechange', watchState)
  try {
    while (!signal.aborted) {
      try {
        const { value, done } = await reader.read()
        if (done || signal.aborted) break
        let bytes = value
        if (remaining.length) { bytes = new Uint8Array(value.length + remaining.length); bytes.set(remaining); bytes.set(value, remaining.length) }
        const length = Math.floor(bytes.length / 4)
        remaining = bytes.slice(length * 4)
        if (!length) continue
        const buffer = context.createBuffer(1, length, 24000), samples = buffer.getChannelData(0), view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
        // Mistral PCM speech is float32 little-endian, unlike transcription input.
        for (let i = 0; i < length; i++) { const sample = view.getFloat32(i * 4, true); if (!Number.isFinite(sample)) throw new Error('audio_unavailable'); samples[i] = Math.max(-1, Math.min(1, sample)) }
        const source = context.createBufferSource(); source.buffer = buffer; source.connect(context.destination)
        next = Math.max(next, context.currentTime)
        // When this source should end in page time, if the context clock keeps running.
        const scheduledAt = performance.now(), endsAt = scheduledAt + (next + buffer.duration - context.currentTime) * 1000
        if (!sources.size) { pendingSince = scheduledAt; pendingAudioMs = 0 }
        const ended = new Promise<void>(resolve => {
          source.onended = () => {
            const now = performance.now()
            sources.delete(source)
            if (now + EARLY_END_MS < endsAt) early = true
            if (!sources.size && pendingAudioMs - (now - pendingSince) > MISSING_AUDIO_MS) early = true
            resolve()
          }
        })
        source.start(next); next += buffer.duration; pendingAudioMs += buffer.duration * 1000
        sources.add(source); endings.push(ended); gotAudio = true; watchState()
      } catch {
        if (signal.aborted) break
        failed = true; void reader.cancel().catch(() => {}); break
      }
    }
    if (!signal.aborted) {
      await new Promise<void>(resolve => {
        const finish = () => { signal.removeEventListener('abort', finish); resolve() }
        signal.addEventListener('abort', finish, { once: true })
        if (signal.aborted) finish()
        else void Promise.all(endings).then(finish)
      })
    }
  } finally { signal.removeEventListener('abort', abort); context.removeEventListener?.('statechange', watchState); reader.releaseLock() }
  if (signal.aborted) return 'aborted'
  if (failed) return 'playback_error'
  if (!gotAudio) return 'no_audio'
  if (interruption) return interruption
  if (early) return 'ended_early'
  return remaining.length ? 'trailing_bytes' : 'completed'
}

function playbackReport(outcome: PcmOutcome): PlaybackReport {
  switch (outcome) {
    case 'completed': return { playback: 'complete' }
    case 'trailing_bytes': case 'no_audio': return { playback: 'complete', reason: outcome }
    case 'aborted': return { playback: 'cut', reason: 'user_stop' }
    default: return { playback: 'cut', reason: outcome }
  }
}

/** Live voice audio: pieces from the turn socket play as they arrive; `end` reports how playback ended. */
export function liveAudio(context: AudioContext, signal: AbortSignal, onPlaying: () => void): VoiceAudio {
  let writer!: ReadableStreamDefaultController<Uint8Array>, closed = false, terminal = false, failed = false
  const aborter = new AbortController()
  // Playback cancels the stream when it stops reading early; later pieces are then ignored.
  const stream = new ReadableStream<Uint8Array>({ start(controller) { writer = controller }, cancel() { closed = true } })
  const stop = () => { closed = true; aborter.abort() }
  signal.addEventListener('abort', stop, { once: true })
  const playing = playPcm(context, stream, aborter.signal).catch((): PcmOutcome => 'playback_error').finally(() => signal.removeEventListener('abort', stop))
  return {
    push(encoded) {
      if (closed) return
      const raw = atob(encoded), bytes = new Uint8Array(raw.length)
      for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i)
      onPlaying(); writer.enqueue(bytes)
    },
    async end() {
      if (!closed) { closed = true; writer.close() }
      const outcome = await playing
      return failed ? { playback: 'cut', reason: 'audio_failed' } : playbackReport(outcome)
    },
    fail: isTerminal => { failed = true; terminal = isTerminal === true; stop() },
    isTerminal: () => terminal,
  }
}

export function LiveVoice({ conversationId, disabled, contextKey, send, stopChat, registerStop, onStart, onActiveChange }: Props) {
  const { texts, locale, browserLocale } = useI18n()
  const [available, setAvailable] = useState(false)
  // Only an own recognizer asks for its words on screen; Mistral's mode shows none.
  const [showsWords, setShowsWords] = useState(false)
  const [words, setWords] = useState('')
  const [state, setState] = useState<'idle' | 'starting' | 'listening' | 'answering' | 'speaking' | 'resuming' | 'error'>('idle')
  // Refused model access ends voice mode with a short form of the chat's reason (the chat notice
  // says it in full); every other failure keeps the generic status.
  const [modelAccess, setModelAccess] = useState<'mistral' | 'server' | false>(false)
  const active = useRef<{ stop: () => void; interrupt: () => void } | null>(null)
  const control = useRef<HTMLDivElement>(null)
  const endButton = useRef<HTMLButtonElement>(null)
  const restoreFocus = useRef(false)
  const current = useRef({ send, stopChat, onActiveChange }); current.current = { send, stopChat, onActiveChange }
  const stop = useCallback(() => {
    const session = active.current
    active.current = null
    session?.stop()
    // The voice session is over; other apps' audio may play again.
    setAudioSessionType('ambient')
    setModelAccess(false)
    setWords('')
    setState('idle')
    current.current.onActiveChange?.(false)
  }, [])
  useEffect(() => { registerStop(stop); return () => registerStop(null) }, [registerStop, stop])
  useEffect(() => {
    if (!globalThis.isSecureContext || typeof AudioContext === 'undefined' || !navigator.mediaDevices?.getUserMedia) return
    const controller = new AbortController()
    // Own servers offer voice mode only in the languages their check passed for.
    void unwrap(audioLiveStatus({ query: { locale: browserLocale }, signal: controller.signal, throwOnError: true })).then(result => { if (!controller.signal.aborted) { setAvailable(result.available === true); setShowsWords(result.shows_words === true) } }).catch(() => {})
    return () => controller.abort()
  }, [locale, browserLocale])
  useEffect(() => () => stop(), [contextKey, stop, locale, browserLocale])
  useEffect(() => { const hidden = () => { if (document.hidden) stop() }; document.addEventListener('visibilitychange', hidden); return () => document.removeEventListener('visibilitychange', hidden) }, [stop])
  const shown = state !== 'idle' && state !== 'error'
  // Leaving the page ends the voice conversation, so a notification click asks first.
  useUnsavedInput(shown)
  const trap = useFocusTrap(shown, stop)
  useEffect(() => { if (!shown && restoreFocus.current) { control.current?.querySelector('button')?.focus(); restoreFocus.current = false } }, [shown])

  const start = async () => {
    if (disabled || active.current || document.hidden) return
    restoreFocus.current = true
    onStart?.()
    current.current.onActiveChange?.(true)
    setState('starting')
    let stream: MediaStream | undefined, socket: WebSocket | undefined, context: AudioContext | undefined, processor: ScriptProcessorNode | undefined
    let socketClosed: Promise<void> = Promise.resolve(), started = false, silentFailures = 0
    const session = { stop: () => { voice.stop(); processor?.disconnect(); socket?.close(); stream?.getTracks().forEach(track => track.stop()); void context?.close() }, interrupt: () => voice.interrupt() }
    const openSocket = async () => {
      await socketClosed
      if (active.current !== session) return
      const url = new URL(`${apiBaseUrl()}/api/v1/audio/live/transcription`, window.location.href); url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'; url.searchParams.set('locale', browserLocale)
      const candidate = new WebSocket(url); socket = candidate; candidate.binaryType = 'arraybuffer'
      let closed!: () => void
      let opened = false
      socketClosed = new Promise(resolve => { closed = resolve })
      await new Promise<void>((resolve, reject) => {
        candidate.onopen = () => { opened = true; resolve() }
        candidate.onerror = () => reject(new Error('audio_unavailable'))
        candidate.onclose = event => { closed(); if (!opened) reject(new Error('audio_unavailable')); else if (socket === candidate && active.current === session) { socket = undefined; if (!started || event?.code === 1008 || ++silentFailures >= 3) { stop(); setState('error') } else voice.reconnect() } }
      })
      if (active.current !== session || socket !== candidate) { candidate.close(); return }
      candidate.onmessage = message => { if (socket !== candidate) return; try { const event = JSON.parse(message.data); if (!['turn.start', 'turn.end', 'turn.eager_end', 'turn.resume', 'transcription.text.delta', 'transcription.done'].includes(event?.type)) throw new Error('audio_unavailable'); voice.event(event); silentFailures = 0 } catch { stop(); setState('error') } }
    }
    const voice = createLiveVoice({ conversationId, schedule: fn => { const timer = setTimeout(fn, 480); return () => clearTimeout(timer) },
      scheduleTail: fn => { const timer = setTimeout(fn, 400 + silentFailures * 350); return () => clearTimeout(timer) },
      suspendInput: () => { const previous = socket; socket = undefined; previous?.close() },
      resumeInput: async () => {
        for (let attempt = 0; attempt < 3; attempt++) {
          if (active.current !== session) return
          try { await openSocket(); return } catch { if (attempt === 2) throw new Error('audio_unavailable') }
          await new Promise(resolve => setTimeout(resolve, 350 * (attempt + 1)))
        }
      },
      send: async (text, targetConversationId, audio, sttElapsedMs) => {
        let code: string | undefined
        const result = await current.current.send(text, audio, sttElapsedMs, targetConversationId, id => voice.setConversationId(id), failed => { code = failed })
        if (!result) throw new ChatTurnFailed(code)
        return result
      },
      startLiveAudio: signal => liveAudio(context!, signal, () => { if (!signal.aborted) setState('speaking') }),
      speak: (reply, signal) => playReply(context!, reply, signal, browserLocale), stopChat: () => current.current.stopChat(),
      onWords: setWords,
      onState: (next, cause) => { if (next === 'resuming') setWords(''); if (next === 'error') { stop(); setModelAccess(!(cause instanceof ChatTurnFailed) ? false : cause.code === 'model_access' ? 'mistral' : cause.code === 'model_server_access' ? 'server' : false); setState('error') } else setState(next) } })
    active.current = session
    try {
      // One context and one microphone track serve the whole session; between turns only the
      // transcription socket closes and reopens. Voice mode takes the audio session only now and
      // gives it back in stop() on every end, error, abort and visibilitychange path.
      setAudioSessionType('play-and-record')
      context = new AudioContext(); await context.resume()
      if (active.current !== session) return
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } })
      if (active.current !== session || document.hidden) {
        stream.getTracks().forEach(track => track.stop())
        // Only the still-active session gives the audio session back; a stale attempt whose
        // microphone request resolves late must not reset a newer attempt's session.
        if (active.current === session) setAudioSessionType('ambient')
        return
      }
      await openSocket()
      if (active.current !== session) return
      const source = context.createMediaStreamSource(stream); processor = context.createScriptProcessor(4096, 1, 1)
      processor.onaudioprocess = event => {
        if (!voice.acceptsAudio() || socket?.readyState !== WebSocket.OPEN) return
        if (socket.bufferedAmount >= 96000) { stop(); setState('error'); return }
        socket.send(pcm(event.inputBuffer.getChannelData(0), context!.sampleRate))
      }
      source.connect(processor); processor.connect(context.destination)
      started = true; voice.start()
    } catch { if (active.current === session) { stop(); setState('error') } }
  }
  if (!available) return null
  const status = state === 'starting' ? texts.audio.liveStarting : state === 'resuming' ? texts.audio.liveResuming : state === 'listening' ? texts.audio.liveListening : state === 'answering' ? texts.audio.liveAnswering : state === 'speaking' ? texts.audio.liveSpeaking : state === 'error' ? (modelAccess === 'mistral' ? texts.audio.liveModelAccess : modelAccess === 'server' ? texts.audio.liveModelServerAccess : texts.audio.liveError) : ''
  const finish = () => { stop() }
  return <div className="le-audio-controls" ref={control}>{!shown && <><span className="le-audio-status le-voice-status" role="status">{status}</span><IconButton size="lg" icon="audio-lines" label={texts.audio.liveStart} disabled={disabled} onClick={() => void start()} /></>}
    {shown && createPortal(<div className="le-voice-overlay"><div ref={trap} tabIndex={-1} className="le-voice-panel" role="dialog" aria-modal="true" aria-label={texts.audio.liveTitle}>
      <h2 className="heading">{texts.audio.liveTitle}</h2><div className={`le-voice-indicator le-voice-indicator--${state}`} aria-hidden="true"><span /><span /><span /><span /><span /></div>
      <p className="le-voice-state" role="status" aria-live="polite">{status}</p><p className="le-voice-hint">{texts.audio.liveHint}</p>
      {showsWords && words.trim() && (state === 'listening' || state === 'answering') && <p className="le-voice-words">{words.trim()}</p>}
      {(state === 'answering' || state === 'speaking') && <button type="button" className="le-btn le-btn--secondary" onClick={() => { active.current?.interrupt(); endButton.current?.focus() }}>{texts.audio.liveInterrupt}</button>}
      <button ref={endButton} type="button" className="le-btn le-btn--primary" aria-label={texts.audio.liveStop} onClick={finish}>{texts.audio.liveStop}</button>
    </div></div>, document.body)}</div>
}
