"""Coordinate one authorized chat stream and its server-derived spoken sentences."""
import asyncio
import base64
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, suppress

from db.accessors import chat_context
from fastapi import WebSocket, WebSocketDisconnect
from websockets.exceptions import InvalidStatus

from api.audio.live_access import live_voice_allowed
from api.audio.live_own import own_live
from api.audio.live_provider import LiveAudioError, mistral_live
from api.audio.pace import paced_text
from api.audio.metrics import VoiceMetrics
from api.audio.filler import FILLER_DELAY_SECONDS, phrase
from api.audio.server import own_server
from api.audio.spoken_text import spoken_text
from api.mail.chat_events import ChatEvent

_LOG = logging.getLogger(__name__)
_MAX_AUDIO = 24_000_000
_SAMPLE_BYTES = 4  # float32 PCM
# The browser's fixed playback report, sent with its acknowledgement (#232): `complete` may name a
# harmless detail, `cut` always names why the reply did not play to its end.
_COMPLETE_REASONS = frozenset({'trailing_bytes', 'no_audio'})
_CUT_REASONS = frozenset({'interrupted', 'suspended', 'ended_early', 'playback_error', 'audio_failed', 'user_stop'})
_ABBREVIATION = re.compile(r'(?:\bz\.\s*B\.|\b[A-Za-z]\.)$', re.IGNORECASE)


def _boundary(buffer: str, first: bool) -> int | None:
    """Choose a boundary only once the following character is known."""
    for match in re.finditer(r'[.!?,:;—–](?=\s)', buffer):
        end = match.end()
        punctuation = buffer[end - 1]
        if punctuation == '.' and _ABBREVIATION.search(buffer[:end]):
            continue
        if punctuation in '.!?' or (first and end >= 40):
            return end
    if first and len(buffer) > 120:
        for match in re.finditer(r'\s+', buffer[120:]):
            end = 120 + match.start()
            if not _ABBREVIATION.search(buffer[:end]):
                return end
    return None


class VoiceRevoked(Exception):
    pass


def _playback_report(message: object) -> tuple[str, str] | None:
    """Return the fixed playback flag and reason of a valid acknowledgement, else ``None``.

    An acknowledgement with only its ``event`` comes from a browser that still runs an older build
    and reports nothing about its playback.
    """
    if not isinstance(message, dict) or message.get('event') != 'playback_finished' or not set(message) <= {'event', 'playback', 'reason'}:
        return None
    if len(message) == 1:
        return 'none', 'none'
    playback, reason = message.get('playback'), message.get('reason')
    if reason is not None and not isinstance(reason, str):
        return None
    if playback == 'complete' and ('reason' not in message or reason in _COMPLETE_REASONS):
        return 'complete', reason or 'none'
    if playback == 'cut' and reason in _CUT_REASONS:
        return 'cut', reason
    return None


class VoiceChatEnded(VoiceRevoked):
    """The chat already sent this turn's last event (its error or a stopped reply), so the bridge
    stops like a revocation but must not add `context_revoked` after it (#225)."""


class VoiceProviderFailure(Exception):
    """A failure of a provider operation, rather than local delivery or validation."""


async def run_voice_turn(socket: WebSocket, events: AsyncIterator[ChatEvent], context_id: str, locale: str = "en", pace: str = "normal", voice: str | None = None, stt_elapsed_ms: int | None = None, started_at: float | None = None, metrics: VoiceMetrics | None = None) -> None:
    """Only deltas produced by this turn can enter the speech provider.

    Keep the socket open until the browser acknowledges playback completion, so revocation
    and voice-mode switch checks also cover audio already queued in the browser.
    """
    started_at = started_at if started_at is not None else time.monotonic()
    metrics = metrics or VoiceMetrics()
    first_token_ms = first_sentence_ms = first_audio_ms = None
    filler_kind = 'none'
    filler_ms = None
    gap_ms = 0.0
    audio_seconds = 0.0
    characters = 0
    last_audio_end = None
    sentences: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue(maxsize=16)
    send_lock = asyncio.Lock()
    done = None
    chat_finished = False
    audio_ended = asyncio.Event()
    acknowledged = asyncio.Event()
    playback = ('none', 'none')
    partial_samples = audio_samples = 0
    first_sent_at = acked_at = playback_end = None
    own = own_server()

    def open_speech():
        options = {'voice': voice} if voice else {}
        if own:
            return own_live('speech', locale=locale, pace=pace, **options)
        return mistral_live('speech', locale=locale, **options)

    async def send(event: dict) -> None:
        async with send_lock:
            await socket.send_json(event)

    async def check() -> None:
        if not await live_voice_allowed(socket) or not await chat_context.is_live(context_id):
            raise VoiceRevoked()

    async def chat() -> None:
        nonlocal done, chat_finished, first_token_ms, first_sentence_ms, characters
        buffer = ''
        first = True
        async for event in events:
            if event.event == 'error':
                chat_finished = True
                await send(event.model_dump(mode='json'))
                raise VoiceChatEnded()
            if event.event == 'done':
                chat_finished = True
                if event.stopped:
                    await send(event.model_dump(mode='json'))
                    raise VoiceChatEnded()
                done = event
                await send({'event': 'voice_text_done', 'conversation_id': event.conversation_id, 'message_id': event.message_id})
                if buffer.strip():
                    if first_sentence_ms is None: first_sentence_ms = (time.monotonic() - started_at) * 1000
                    await sentences.put((buffer, 'reply'))
                await sentences.put(None)
                return
            if event.event == 'delta' and event.text and first_token_ms is None:
                first_token_ms = (time.monotonic() - started_at) * 1000
            await send(event.model_dump(mode='json'))
            if event.event == 'delta':
                characters += len(event.text)
                buffer += event.text
                while (end := _boundary(buffer, first)) is not None:
                    if first_sentence_ms is None: first_sentence_ms = (time.monotonic() - started_at) * 1000
                    await sentences.put((buffer[:end], 'reply'))
                    buffer = buffer[end:]
                    first = False
                if len(buffer) > 16_384:
                    raise RuntimeError('voice_text_limit')
        raise RuntimeError('voice_chat_incomplete')

    async def filler() -> None:
        delay = max(0, FILLER_DELAY_SECONDS - (time.monotonic() - started_at))
        try:
            if not metrics.tool_started.is_set():
                await asyncio.wait_for(metrics.tool_started.wait(), timeout=delay)
            kind, category = 'tool', metrics.tool_category
        except TimeoutError:
            kind = 'tool' if metrics.tool_started.is_set() else 'timer'
            category = metrics.tool_category if kind == 'tool' else 'general'
        # No await between the guard and enqueue: a completed or already queued
        # reply always takes precedence over a late progress message.
        if not chat_finished and first_sentence_ms is None and (kind != 'timer' or first_token_ms is None):
            sentences.put_nowait((phrase(locale, category), kind))

    async def speech() -> None:
        nonlocal first_audio_ms, gap_ms, audio_seconds, last_audio_end, filler_kind, filler_ms, partial_samples, audio_samples, first_sent_at, playback_end
        total = 0
        sent_audio = False
        failed = False
        async def provider_call(operation, *args):
            try:
                return await operation(*args)
            except Exception as error:
                raise VoiceProviderFailure() from error
        try:
            async with AsyncExitStack() as stack:
                await check()
                connect_started = time.monotonic()
                try:
                    async with asyncio.timeout(15):
                        session = await stack.enter_async_context(open_speech())
                finally:
                    metrics.tts_connect_ms = round((time.monotonic() - connect_started) * 1000)
                item = await sentences.get()
                if item is not None:
                    while item is not None:
                        sentence, kind = item
                        async with asyncio.timeout(60):
                            await check()
                            text = spoken_text(sentence) if kind == 'reply' else sentence
                            if not text.strip():
                                item = await sentences.get()
                                continue
                            # An own server would read Mistral's pace tags aloud; it gets the pace itself.
                            text = paced_text(text, 'normal' if own else pace, 8000)
                            while True:
                                try:
                                    await provider_call(session.append, text)
                                    await provider_call(session.finish)
                                    first_of_sentence = True
                                    # The provider may split a sample between its events. The
                                    # browser plays every sentence of the turn as one stream, so
                                    # only whole samples are sent and a partial sample left at a
                                    # sentence's end is dropped rather than shifting the next one.
                                    carry = b''
                                    while True:
                                        audio = await provider_call(session.receive)
                                        if audio is None:
                                            if carry:
                                                partial_samples += 1
                                            break
                                        now = time.monotonic()
                                        if kind == 'reply' and first_audio_ms is None: first_audio_ms = (now - started_at) * 1000
                                        duration = len(audio) / 96000
                                        if first_of_sentence and last_audio_end is not None: gap_ms += max(0, now - last_audio_end) * 1000
                                        first_of_sentence = False
                                        last_audio_end = max(now, last_audio_end or now) + duration
                                        if kind == 'reply': audio_seconds += duration
                                        total += len(audio)
                                        if total > _MAX_AUDIO:
                                            raise RuntimeError('voice_audio_limit')
                                        audio = carry + audio
                                        whole = len(audio) - len(audio) % _SAMPLE_BYTES
                                        audio, carry = audio[:whole], audio[whole:]
                                        for offset in range(0, len(audio), 24_000):  # 24,000 is a whole number of samples
                                            await check()
                                            piece = audio[offset:offset + 24_000]
                                            await send({'event': 'voice_audio', 'audio': base64.b64encode(piece).decode('ascii')})
                                            sent_audio = True
                                            sent_at = time.monotonic()
                                            first_sent_at = first_sent_at or sent_at
                                            audio_samples += len(piece) // _SAMPLE_BYTES
                                            # The browser plays a piece no sooner than it is sent and
                                            # after the pieces before it, so this is the earliest end
                                            # of its playback, pauses between sentences included.
                                            playback_end = max(sent_at, playback_end or sent_at) + len(piece) / 96000
                                            if kind != 'reply' and filler_kind == 'none':
                                                filler_kind, filler_ms = kind, round((time.monotonic() - started_at) * 1000)
                                    break
                                except VoiceProviderFailure as error:
                                    if sent_audio or metrics.tts_reopen:
                                        raise error.__cause__ from None
                                    metrics.tts_reopen = 1
                                    await stack.aclose()
                                    await check()
                                    async with asyncio.timeout(15):
                                        session = await stack.enter_async_context(open_speech())
                        item = await sentences.get()
        except VoiceRevoked:
            raise
        except Exception as error:
            terminal = isinstance(error, InvalidStatus) and getattr(error.response, 'status_code', None) in (401, 403)
            code = 'provider_auth' if terminal else 'provider_protocol' if isinstance(error, LiveAudioError) else 'timeout' if isinstance(error, TimeoutError) else 'stream_failure'
            _LOG.warning('live voice speech failed code=%s class=%s', code, type(error).__name__)
            failed = True
            await send({'event': 'voice_audio_error', 'terminal': terminal})
        if failed:
            while await sentences.get() is not None:
                pass
        audio_ended.set()
        await send({'event': 'voice_audio_end'})

    async def guard() -> None:
        while True:
            await check()
            await asyncio.sleep(.25)

    async def receive() -> None:
        nonlocal playback, acked_at
        while True:
            report = _playback_report(await socket.receive_json())
            if report is None or not audio_ended.is_set() or acknowledged.is_set():
                raise RuntimeError('voice_invalid_ack')
            playback, acked_at = report, time.monotonic()
            acknowledged.set()

    tasks = [asyncio.create_task(chat()), asyncio.create_task(speech()), asyncio.create_task(guard()), asyncio.create_task(receive()), asyncio.create_task(filler())]
    async def finish() -> None:
        await asyncio.gather(*tasks[:2])
        await acknowledged.wait()
        await check()
        if done is None:
            raise RuntimeError('voice_chat_incomplete')
        await send(done.model_dump(mode='json'))
    completion = asyncio.create_task(finish())
    end = 'failed'
    try:
        finished, _ = await asyncio.wait({completion, tasks[2], tasks[3]}, return_when=asyncio.FIRST_COMPLETED)
        for task in finished:
            task.result()
        end = 'acked'
    except VoiceChatEnded:
        end = 'chat_ended'
    except VoiceRevoked:
        end = 'revoked'
        with suppress(Exception):
            await send({'event': 'error', 'code': 'context_revoked'})
    except asyncio.CancelledError:
        end = 'cancelled'
        raise
    except Exception as error:
        if isinstance(error, RuntimeError) and str(error) == 'voice_invalid_ack':
            end = 'invalid_ack'
        elif isinstance(error, (WebSocketDisconnect, ConnectionError)):
            end = 'client_disconnect'
        raise
    finally:
        # Emit before asynchronous cleanup: a second cancellation during provider
        # shutdown must not lose this turn's only metrics record.
        metrics.logged = True
        now = time.monotonic()
        catalog_wait = round((now - metrics.catalog_wait_started) * 1000) if metrics.catalog_wait_started is not None else metrics.catalog_wait_ms
        model_time = metrics.model_ms + ((now - metrics.model_started) * 1000 if metrics.model_started is not None else 0)
        tool_time = metrics.tool_ms + ((now - metrics.tool_started_at) * 1000 if metrics.tool_started_at is not None else 0)
        _LOG.info('voice_metrics locale=%s pace=%s stt_elapsed_ms=%s first_token_ms=%s first_sentence_ms=%s first_audio_ms=%s gap_ms=%s audio_seconds_per_character=%s model=%s model_source=%s catalog_wait_ms=%s reasoning_effort=%s model_ms=%s tool_ms=%s tool_rounds=%s thinking_chunks=%s tts_connect_ms=%s tts_reopen=%s filler=%s filler_ms=%s',
                  locale, pace, stt_elapsed_ms, round(first_token_ms) if first_token_ms is not None else None,
                  round(first_sentence_ms) if first_sentence_ms is not None else None,
                  round(first_audio_ms) if first_audio_ms is not None else None, round(gap_ms),
                  round(audio_seconds / characters, 4) if characters else None, metrics.resolved_model, metrics.model_source, catalog_wait,
                  metrics.reasoning_effort, round(model_time), round(tool_time), metrics.tool_rounds, metrics.thinking_chunks, metrics.tts_connect_ms, metrics.tts_reopen, filler_kind, filler_ms)
        # Fixed codes and numbers only (#232): how the turn ended, what the browser reported about
        # its playback, how long the sent audio was (24 kHz), the earliest end of its playback and
        # when the acknowledgement came, both in ms after the first audio (an acknowledgement before
        # that end means playback ended early), and how many sentences ended on a partial sample.
        def since_first(at: float | None) -> int | str:
            return round((at - first_sent_at) * 1000) if at is not None and first_sent_at is not None else 'none'
        _LOG.info('voice_turn_end=%s playback=%s reason=%s audio_ms=%s expected_end_ms=%s first_audio_to_ack_ms=%s partial_samples=%s',
                  end, *playback, round(audio_samples / 24), since_first(playback_end), since_first(acked_at), partial_samples)
        completion.cancel()
        for task in tasks:
            task.cancel()
        async def cleanup() -> None:
            await asyncio.gather(completion, *tasks, return_exceptions=True)
            with suppress(Exception):
                await events.aclose()
        cleanup_task = asyncio.create_task(cleanup())
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            await asyncio.shield(cleanup_task)
            raise
