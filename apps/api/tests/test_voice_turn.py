"""Synthetic tests of the authorized live chat-to-speech bridge."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api.audio import voice_turn
from api.mail.chat_events import StartEvent, DeltaEvent, DoneEvent, ErrorEvent

pytestmark = pytest.mark.anyio


class Socket:
    def __init__(self): self.output = asyncio.Queue(); self.input = asyncio.Queue()
    async def send_json(self, value): await self.output.put(value)
    async def receive_json(self): return await self.input.get()


async def test_speaks_each_current_visible_sentence_before_chat_done(monkeypatch):
    release = asyncio.Event()
    spoken = []
    class Provider:
        async def append(self, text): spoken.append(text)
        async def finish(self): self.first = True
        async def receive(self):
            if self.first:
                self.first = False
                return b'\x00\x00\x00\x00'
            return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield StartEvent(conversation_id='c', user_message_id='u', model='test')
        yield DeltaEvent(text='Hallo. ')
        await release.wait()
        yield DeltaEvent(text='Wie geht es dir?')
        yield DoneEvent(conversation_id='c', message_id='new', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    assert (await asyncio.wait_for(socket.output.get(), 1))['event'] == 'start'
    assert (await asyncio.wait_for(socket.output.get(), 1))['event'] == 'delta'
    assert (await asyncio.wait_for(socket.output.get(), 1))['event'] == 'voice_audio'
    assert spoken == ['Hallo.']
    release.set()
    messages = []
    while True:
        event = await asyncio.wait_for(socket.output.get(), 1)
        messages.append(event)
        if event['event'] == 'voice_audio_end': break
    assert ''.join(spoken) == 'Hallo. Wie geht es dir?'
    assert not task.done()  # The server still watches revocation during browser playback.
    await socket.input.put({'event': 'playback_finished'})
    assert (await asyncio.wait_for(socket.output.get(), 1))['message_id'] == 'new'
    await asyncio.wait_for(task, 1)


async def test_revocation_cancels_speech_and_discards_later_content(monkeypatch):
    live = True
    started = asyncio.Event()
    closed = asyncio.Event()
    class Provider:
        async def append(self, text): started.set()
        async def finish(self): pass
        async def receive(self): await asyncio.Future()
    @asynccontextmanager
    async def provider(kind, **kwargs):
        try: yield Provider()
        finally: closed.set()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    async def is_live(_): return live
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', is_live)
    async def events():
        yield DeltaEvent(text='Hallo. ')
        await asyncio.Future()
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(started.wait(), 1)
    live = False
    await asyncio.wait_for(task, 1)
    assert closed.is_set()
    output = []
    while not socket.output.empty(): output.append(await socket.output.get())
    assert any(event.get('code') == 'context_revoked' for event in output)
    assert not any(event['event'] == 'voice_audio' for event in output)


async def test_turning_voice_mode_off_cancels_speech_like_a_revocation(monkeypatch):
    """The voice-mode switch is rechecked during the turn, as the old time window was (#228)."""
    switch = {'on': True}
    started = asyncio.Event()
    closed = asyncio.Event()
    class Provider:
        async def append(self, text): started.set()
        async def finish(self): pass
        async def receive(self): await asyncio.Future()
    @asynccontextmanager
    async def provider(kind, **kwargs):
        try: yield Provider()
        finally: closed.set()
    async def allowed(_): return switch['on']
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', allowed)
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Hallo. ')
        await asyncio.Future()
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(started.wait(), 1)
    switch['on'] = False
    await asyncio.wait_for(task, 1)
    assert closed.is_set()
    output = []
    while not socket.output.empty(): output.append(await socket.output.get())
    assert any(event.get('code') == 'context_revoked' for event in output)
    assert not any(event['event'] == 'voice_audio' for event in output)


async def test_disconnect_cancels_provider_and_chat(monkeypatch):
    started, provider_closed, chat_closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    class Provider:
        async def append(self, text): started.set()
        async def finish(self): pass
        async def receive(self): await asyncio.Future()
    @asynccontextmanager
    async def provider(kind, **kwargs):
        try: yield Provider()
        finally: provider_closed.set()
    class DisconnectedSocket(Socket):
        async def receive_json(self):
            await self.input.get()
            raise ConnectionError('synthetic disconnect')
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        try:
            yield DeltaEvent(text='Hallo. ')
            await asyncio.Future()
        finally: chat_closed.set()
    socket = DisconnectedSocket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(started.wait(), 1)
    await socket.input.put(None)
    with pytest.raises(ConnectionError): await asyncio.wait_for(task, 1)
    assert provider_closed.is_set() and chat_closed.is_set()


async def test_transient_speech_error_keeps_the_saved_chat_reply(monkeypatch):
    class Provider:
        async def append(self, text): raise ValueError('private provider content')
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Hallo. ')
        yield DoneEvent(conversation_id='c', message_id='saved', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    output = []
    while True:
        event = await asyncio.wait_for(socket.output.get(), 1); output.append(event)
        if event['event'] == 'voice_audio_end': break
    assert [item['event'] for item in output] == ['delta', 'voice_text_done', 'voice_audio_error', 'voice_audio_end']
    await socket.input.put({'event': 'playback_finished'})
    assert (await asyncio.wait_for(socket.output.get(), 1))['message_id'] == 'saved'
    await asyncio.wait_for(task, 1)


async def test_revocation_after_audio_is_sent_prevents_done_until_playback(monkeypatch):
    live = True
    class Provider:
        async def append(self, text): pass
        async def finish(self): self.first = True
        async def receive(self):
            if self.first:
                self.first = False
                return bytes(4)
            return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    async def is_live(_): return live
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', is_live)
    async def events():
        yield DeltaEvent(text='Synthetisch.')
        yield DoneEvent(conversation_id='c', message_id='new', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    output = []
    while True:
        event = await asyncio.wait_for(socket.output.get(), 1); output.append(event)
        if event['event'] == 'voice_audio_end': break
    live = False
    event = await asyncio.wait_for(socket.output.get(), 1)
    assert event == {'event': 'error', 'code': 'context_revoked'}
    await asyncio.wait_for(task, 1)
    assert not any(e['event'] == 'done' for e in output)


@pytest.mark.parametrize('ending', [ErrorEvent(code='model_access'), ErrorEvent(code='model_unavailable'),
                                    ErrorEvent(code='context_too_large'), DoneEvent(conversation_id='c', message_id='m', stopped=True)])
async def test_the_chats_own_last_event_ends_the_turn_without_a_revocation(monkeypatch, ending):
    """A chat error or a stopped reply is the turn's last event (#225); `context_revoked` is only
    for a real revocation, which the guard detects."""
    @asynccontextmanager
    async def provider(kind, **kwargs): yield object()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield StartEvent(conversation_id='c', user_message_id='u', model='test')
        yield ending
    socket = Socket()
    await asyncio.wait_for(voice_turn.run_voice_turn(socket, events(), 'context'), 1)
    output = []
    while not socket.output.empty(): output.append(await socket.output.get())
    assert output == [{'event': 'start', 'conversation_id': 'c', 'user_message_id': 'u', 'model': 'test'}, ending.model_dump(mode='json')]


async def test_provider_401_marks_speech_failure_terminal_without_losing_text(monkeypatch):
    from websockets.exceptions import InvalidStatus
    @asynccontextmanager
    async def provider(kind, **kwargs):
        raise InvalidStatus(SimpleNamespace(status_code=401))
        yield
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Hallo. ')
        yield DoneEvent(conversation_id='c', message_id='saved', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    output = []
    while True:
        event = await asyncio.wait_for(socket.output.get(), 1); output.append(event)
        if event['event'] == 'voice_audio_end': break
    assert any(event['event'] == 'voice_audio_error' and event['terminal'] for event in output)
    await socket.input.put({'event': 'playback_finished'})
    assert (await asyncio.wait_for(socket.output.get(), 1))['message_id'] == 'saved'
    await asyncio.wait_for(task, 1)


async def test_proposal_cards_are_forwarded_but_never_sent_to_speech(monkeypatch):
    from datetime import datetime, timezone
    from api.mail.chat_events import ProposalEvent, StatusEvent
    from api.mail.chat_schemas import ChatExtrasOut, ChatMessageOut
    spoken = []
    class Provider:
        async def append(self, text): spoken.append(text)
        async def finish(self): pass
        async def receive(self): return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield StatusEvent(code='preparing_proposal')
        yield DeltaEvent(text='Bitte bestätige die Karte.')
        yield ProposalEvent(message=ChatMessageOut(id='p', conversation_id='c', role='proposal', content='synthetic card payload', tool_name='', created_at=datetime.now(timezone.utc), proposal=None, proposal_status='pending', stopped=False, extras=ChatExtrasOut()))
        yield DoneEvent(conversation_id='c', message_id='saved', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    output = []
    while True:
        event = await asyncio.wait_for(socket.output.get(), 1); output.append(event)
        if event['event'] == 'voice_audio_end': break
    assert any(event['event'] == 'proposal' for event in output)
    assert spoken == ['Bitte bestätige die Karte.']
    await socket.input.put({'event': 'playback_finished'})
    await asyncio.wait_for(task, 1)


@pytest.mark.parametrize(('chunks', 'expected'), [
    (['Um 10.', '30 Uhr.'], ['Um 10.30 Uhr.']),
    (['Der Wert ist 3.', '14 Euro.'], ['Der Wert ist 3.14 Euro.']),
    (['Datum 22.', '11.2026.'], ['Datum 22.11.2026.']),
    (['Zum Beispiel z.', 'B. heute.'], ['Zum Beispiel z.B. heute.']),
])
async def test_sentence_boundaries_do_not_depend_on_delta_chunks(monkeypatch, chunks, expected):
    spoken = []
    class Provider:
        async def append(self, text): spoken.append(text)
        async def finish(self): pass
        async def receive(self): return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        for chunk in chunks: yield DeltaEvent(text=chunk)
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    assert spoken == expected
    await socket.input.put({'event': 'playback_finished'})
    await asyncio.wait_for(task, 1)

@pytest.mark.parametrize(('pace', 'expected'), [('slow', '[pace=slow]Hallo.'), ('normal', 'Hallo.'), ('fast', '[pace=fast]Hallo.')])
async def test_pace_tags_are_only_sent_to_provider(monkeypatch, pace, expected):
    spoken = []
    class Provider:
        async def append(self, text): spoken.append(text)
        async def finish(self): pass
        async def receive(self): return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Hallo.')
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context', locale='de', pace=pace))
    output = []
    while True:
        event = await asyncio.wait_for(socket.output.get(), 1); output.append(event)
        if event['event'] == 'voice_audio_end': break
    assert spoken == [expected]
    assert next(event['text'] for event in output if event['event'] == 'delta') == 'Hallo.'
    await socket.input.put({'event': 'playback_finished'})
    await asyncio.wait_for(task, 1)

async def test_voice_metrics_are_content_free(monkeypatch, caplog):
    import logging
    class Provider:
        async def append(self, text): pass
        async def finish(self): self.sent = False
        async def receive(self):
            if self.sent: return None
            self.sent = True
            return bytes(9600)
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Synthetic private sentence.')
        yield DoneEvent(conversation_id='private-conversation', message_id='private-message', stopped=False)
    caplog.set_level(logging.INFO, logger=voice_turn.__name__)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'private-context', locale='de', pace='slow', stt_elapsed_ms=480))
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    await socket.input.put({'event': 'playback_finished'})
    await asyncio.wait_for(task, 1)
    assert 'voice_metrics locale=de pace=slow stt_elapsed_ms=480' in caplog.text
    assert 'first_token_ms=' in caplog.text and 'first_sentence_ms=' in caplog.text and 'first_audio_ms=' in caplog.text
    assert 'gap_ms=' in caplog.text and 'audio_seconds_per_character=' in caplog.text
    assert 'Synthetic private sentence' not in caplog.text and 'private-conversation' not in caplog.text
    assert 'private-message' not in caplog.text and 'private-context' not in caplog.text

async def test_streamed_sentence_rejects_tag_over_provider_limit(monkeypatch):
    appended = []
    class Provider:
        async def append(self, text): appended.append(text)
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='x' * 8000)
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context', pace='slow'))
    output = []
    while True:
        event = await asyncio.wait_for(socket.output.get(), 1); output.append(event)
        if event['event'] == 'voice_audio_end': break
    assert appended == []
    assert any(event['event'] == 'voice_audio_error' for event in output)
    await socket.input.put({'event': 'playback_finished'})
    await asyncio.wait_for(task, 1)

async def test_provider_is_prewarmed_before_any_chat_text_and_closes_for_empty_reply(monkeypatch):
    connected, closed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    @asynccontextmanager
    async def provider(kind, **kwargs):
        connected.set()
        try: yield object()
        finally: closed.set()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        await release.wait()
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(connected.wait(), 1)
    release.set()
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    assert closed.is_set()
    await socket.input.put({'event': 'playback_finished'})
    await asyncio.wait_for(task, 1)

@pytest.mark.parametrize(('chunks', 'expected'), [
    (['Die Zahl 3,', '5 ist hier ein ausführliches Beispiel, und danach geht es weiter.'], ['Die Zahl 3,5 ist hier ein ausführliches Beispiel,', ' und danach geht es weiter.']),
    (['Ein Beispiel ist z. ', 'B. eine Zeit um 10.', '30 Uhr, danach geht es weiter.'], ['Ein Beispiel ist z. B. eine Zeit um 10.30 Uhr,', ' danach geht es weiter.']),
])
async def test_first_segment_preserves_numbers_and_abbreviations(monkeypatch, chunks, expected):
    spoken = []
    class Provider:
        async def append(self, text): spoken.append(text)
        async def finish(self): pass
        async def receive(self): return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        for chunk in chunks: yield DeltaEvent(text=chunk)
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    assert spoken == expected
    await socket.input.put({'event': 'playback_finished'})
    await asyncio.wait_for(task, 1)

@pytest.mark.parametrize('ending', ['error', 'cancel', 'revoke'])
async def test_prewarmed_provider_is_closed_before_any_text(monkeypatch, ending):
    connected, closed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    live = True
    @asynccontextmanager
    async def provider(kind, **kwargs):
        connected.set()
        try: yield object()
        finally: closed.set()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    async def is_live(_): return live
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', is_live)
    async def events():
        await release.wait()
        if ending == 'error': raise ValueError('synthetic')
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(connected.wait(), 1)
    if ending == 'error':
        release.set()
        with pytest.raises(ValueError): await asyncio.wait_for(task, 1)
    elif ending == 'cancel':
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
    else:
        live = False
        await asyncio.wait_for(task, 1)
    assert closed.is_set()

async def test_first_segment_can_start_after_long_unpunctuated_text(monkeypatch):
    emitted = asyncio.Event()
    release = asyncio.Event()
    spoken = []
    class Provider:
        async def append(self, text): spoken.append(text); emitted.set()
        async def finish(self): pass
        async def receive(self): return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    text = 'Worte ' * 25
    async def events():
        yield DeltaEvent(text=text)
        await release.wait()
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(emitted.wait(), 1)
    assert 120 <= len(spoken[0]) < len(text)
    release.set()
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    assert ''.join(spoken) == text
    await socket.input.put({'event': 'playback_finished'})
    await asyncio.wait_for(task, 1)

async def test_metrics_survive_cancellation_during_provider_cleanup(monkeypatch, caplog):
    entered, cleanup_started, release_cleanup, closed = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
    @asynccontextmanager
    async def provider(kind, **kwargs):
        entered.set()
        try: yield object()
        finally:
            cleanup_started.set()
            await release_cleanup.wait()
            closed.set()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        await asyncio.Future()
        yield
    socket = Socket()
    caplog.set_level('INFO', logger=voice_turn.__name__)
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(entered.wait(), 1)
    await socket.input.put({'event': 'unexpected'})
    await asyncio.wait_for(cleanup_started.wait(), 1)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release_cleanup.set()
    with pytest.raises(asyncio.CancelledError): await task
    assert closed.is_set()
    assert caplog.text.count('voice_metrics ') == 1

@pytest.mark.parametrize('ending', ['normal', 'interrupt', 'disconnect', 'error', 'revoke'])
async def test_metrics_written_once_on_each_turn_end(monkeypatch, caplog, ending):
    live = True
    connected = asyncio.Event()
    @asynccontextmanager
    async def provider(kind, **kwargs):
        connected.set()
        yield object()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    async def is_live(_): return live
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', is_live)
    async def events():
        await connected.wait()
        if ending == 'normal':
            yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
        elif ending == 'error':
            raise ValueError('private detail')
        else:
            await asyncio.Future()
    class DisconnectedSocket(Socket):
        async def receive_json(self):
            await self.input.get()
            raise ConnectionError('private detail')
    socket = DisconnectedSocket() if ending == 'disconnect' else Socket()
    caplog.set_level('INFO', logger=voice_turn.__name__)
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'private-context'))
    await asyncio.wait_for(connected.wait(), 1)
    if ending == 'normal':
        while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
        await socket.input.put({'event': 'playback_finished'})
        await asyncio.wait_for(task, 1)
    elif ending == 'interrupt':
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
    elif ending == 'disconnect':
        await socket.input.put(None)
        with pytest.raises(ConnectionError): await asyncio.wait_for(task, 1)
    elif ending == 'error':
        with pytest.raises(ValueError): await asyncio.wait_for(task, 1)
    else:
        live = False
        await asyncio.wait_for(task, 1)
    assert caplog.text.count('voice_metrics ') == 1
    assert 'private' not in caplog.text
    # One count-only end record per turn, so a cut can be told apart from a completed reply (#232).
    code = {'normal': 'acked', 'interrupt': 'cancelled', 'disconnect': 'client_disconnect', 'error': 'failed', 'revoke': 'revoked'}[ending]
    assert caplog.text.count('voice_turn_end=') == 1
    assert f'voice_turn_end={code} playback=none reason=none audio_ms=0 expected_end_ms=none first_audio_to_ack_ms=none partial_samples=0' in caplog.text

@pytest.mark.parametrize('failure', ['append', 'finish', 'receive'])
async def test_prewarmed_provider_reopens_once_before_audio(monkeypatch, failure, caplog):
    from api.audio.metrics import VoiceMetrics
    opens, closed, spoken = [], [], []
    class Provider:
        def __init__(self, attempt): self.attempt = attempt; self.delivered = False
        async def append(self, text):
            spoken.append((self.attempt, text))
            if self.attempt == 0 and failure == 'append': raise ConnectionError('private')
        async def finish(self):
            if self.attempt == 0 and failure == 'finish': raise ConnectionError('private')
        async def receive(self):
            if self.attempt == 0 and failure == 'receive': raise ConnectionError('private')
            if not self.delivered: self.delivered = True; return bytes(4)
            return None
    @asynccontextmanager
    async def provider(kind, **kwargs):
        attempt = len(opens); opens.append(attempt)
        try: yield Provider(attempt)
        finally: closed.append(attempt)
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Hallo.')
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    metrics = VoiceMetrics()
    caplog.set_level('INFO', logger=voice_turn.__name__)
    socket = Socket(); task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context', metrics=metrics))
    output = []
    while True:
        item = await asyncio.wait_for(socket.output.get(), 1); output.append(item)
        if item['event'] == 'voice_audio_end': break
    assert opens == [0, 1] and closed == [0, 1]
    assert spoken == [(0, 'Hallo.'), (1, 'Hallo.')]
    assert sum(item['event'] == 'voice_audio' for item in output) == 1
    assert not any(item['event'] == 'voice_audio_error' for item in output)
    await socket.input.put({'event': 'playback_finished'}); await asyncio.wait_for(task, 1)
    assert 'tts_reopen=1' in caplog.text

@pytest.mark.parametrize('after_audio', [False, True])
async def test_provider_retry_is_bounded_and_never_repeats_played_audio(monkeypatch, after_audio):
    opens, closed = [], []
    class Provider:
        def __init__(self): self.sent = False
        async def append(self, text): pass
        async def finish(self): pass
        async def receive(self):
            if after_audio and not self.sent: self.sent = True; return bytes(4)
            raise ConnectionError('private')
    @asynccontextmanager
    async def provider(kind, **kwargs):
        opens.append(1)
        try: yield Provider()
        finally: closed.append(1)
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Hallo.')
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket(); task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    output = []
    while True:
        item = await asyncio.wait_for(socket.output.get(), 1); output.append(item)
        if item['event'] == 'voice_audio_end': break
    assert len(opens) == len(closed) == (1 if after_audio else 2)
    assert sum(item['event'] == 'voice_audio' for item in output) == int(after_audio)
    assert any(item['event'] == 'voice_audio_error' for item in output)
    await socket.input.put({'event': 'playback_finished'}); await asyncio.wait_for(task, 1)

async def test_retry_checks_revocation_before_reopening(monkeypatch):
    live = True
    opens, closed = [], []
    class Provider:
        async def append(self, text):
            nonlocal live
            live = False
            raise ConnectionError('private')
    @asynccontextmanager
    async def provider(kind, **kwargs):
        opens.append(1)
        try: yield Provider()
        finally: closed.append(1)
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    async def is_live(_): return live
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', is_live)
    async def events():
        yield DeltaEvent(text='Hallo. ')
        await asyncio.Future()
    socket = Socket(); task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(task, 1)
    output = []
    while not socket.output.empty(): output.append(await socket.output.get())
    assert opens == closed == [1]
    assert any(item.get('code') == 'context_revoked' for item in output)
    assert not any(item['event'] == 'voice_audio' for item in output)

async def test_interrupt_cancels_reopening_and_cleans_sessions(monkeypatch):
    opens, closed = [], []
    reopening = asyncio.Event()
    class Provider:
        async def append(self, text): raise ConnectionError('private')
    @asynccontextmanager
    async def provider(kind, **kwargs):
        attempt = len(opens); opens.append(attempt)
        try:
            if attempt == 1:
                reopening.set()
                await asyncio.Future()
            yield Provider()
        finally: closed.append(attempt)
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Hallo. ')
        await asyncio.Future()
    socket = Socket(); task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(reopening.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert opens == closed == [0, 1]

@pytest.mark.parametrize(('text', 'expected'), [
    ('Anna <anna@example.org> schrieb um 10:30.', 'Anna schrieb um 10:30.'),
    ('Deine Buchung bei Shop.example ist bestätigt.', 'Deine Buchung bei Shop.example ist bestätigt.'),
    ('Mail an test@example.org oder https://example.org/path.', 'Mail an  oder .'),
    ('Öffne www.example.org und example.org/test.', 'Öffne  und .'),
    ('Kontakt mailto:person@example.org oder ftp://example.org/file.', 'Kontakt  oder .'),
    ('Treffen um 10:30, Wert 3,5 und z. B. heute.', 'Treffen um 10:30, Wert 3,5 und z. B. heute.'),
])
async def test_speech_filter_keeps_names_times_and_written_reply(monkeypatch, text, expected):
    spoken = []
    class Provider:
        async def append(self, value): spoken.append(value)
        async def finish(self): pass
        async def receive(self): return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text=text)
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket(); task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    output = []
    while True:
        event = await asyncio.wait_for(socket.output.get(), 1); output.append(event)
        if event['event'] == 'voice_audio_end': break
    assert ''.join(spoken) == expected
    assert ''.join(item['text'] for item in output if item['event'] == 'delta') == text
    await socket.input.put({'event': 'playback_finished'}); await task

@pytest.mark.parametrize(('trigger', 'locale'), [('tool', 'de'), ('timer', 'de'), ('tool', 'en'), ('timer', 'en')])
async def test_one_filler_precedes_reply_without_entering_chat(monkeypatch, trigger, locale, caplog):
    from api.audio.metrics import VoiceMetrics
    import time
    spoken, sent = [], asyncio.Event()
    release = asyncio.Event()
    class Provider:
        async def append(self, text): spoken.append(text); sent.set()
        async def finish(self): self.first = True
        async def receive(self):
            if self.first: self.first = False; return bytes(4)
            return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'FILLER_DELAY_SECONDS', .04)
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    metrics = VoiceMetrics()
    async def events():
        if trigger == 'tool':
            metrics.tool_category = 'mail'; metrics.tool_started.set()
        await release.wait()
        yield DeltaEvent(text='Antwort.')
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    caplog.set_level('INFO', logger=voice_turn.__name__)
    started_at = time.monotonic() - 2 if trigger == 'tool' else None
    pace = 'fast' if locale == 'en' else 'normal'
    socket = Socket(); task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context', locale=locale, pace=pace, metrics=metrics, started_at=started_at))
    await asyncio.wait_for(sent.wait(), 1)
    if trigger == 'tool': assert 'Mail' in spoken[0] if locale == 'de' else 'email' in spoken[0]
    release.set()
    output = []
    while True:
        item = await asyncio.wait_for(socket.output.get(), 1); output.append(item)
        if item['event'] == 'voice_audio_end': break
    assert len(spoken) == 2 and spoken[1] == ('[pace=fast]Antwort.' if locale == 'en' else 'Antwort.')
    if locale == 'en': assert spoken[0].startswith('[pace=fast]')
    assert [item['text'] for item in output if item['event'] == 'delta'] == ['Antwort.']
    await socket.input.put({'event': 'playback_finished'}); await task
    assert f'filler={trigger}' in caplog.text and 'filler_ms=' in caplog.text
    assert spoken[0] not in caplog.text

async def test_no_filler_after_reply_segment_is_ready(monkeypatch):
    spoken, started = [], asyncio.Event()
    class Provider:
        async def append(self, text): spoken.append(text); started.set()
        async def finish(self): self.first = True
        async def receive(self):
            if self.first: self.first = False; return bytes(4)
            return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'FILLER_DELAY_SECONDS', .04)
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Antwort. ')
        await asyncio.sleep(.1)
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket(); task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(started.wait(), 1)
    output = []
    while True:
        event = await asyncio.wait_for(socket.output.get(), 1); output.append(event)
        if event['event'] == 'voice_audio_end': break
    assert any(event['event'] == 'voice_audio' for event in output)
    assert spoken == ['Antwort.']
    await socket.input.put({'event': 'playback_finished'}); await task

async def test_interrupt_during_filler_closes_provider_and_chat(monkeypatch):
    started, closed, chat_closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    class Provider:
        async def append(self, text): started.set()
        async def finish(self): pass
        async def receive(self): await asyncio.Future()
    @asynccontextmanager
    async def provider(kind, **kwargs):
        try: yield Provider()
        finally: closed.set()
    monkeypatch.setattr(voice_turn, 'FILLER_DELAY_SECONDS', .01)
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        try:
            await asyncio.Future()
            yield
        finally: chat_closed.set()
    socket = Socket(); task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert closed.is_set() and chat_closed.is_set()

async def test_address_only_reply_sends_no_pace_tag_or_audio(monkeypatch):
    spoken = []
    class Provider:
        async def append(self, value): spoken.append(value)
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='person@example.org')
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket(); task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context', pace='fast'))
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    assert spoken == []
    await socket.input.put({'event': 'playback_finished'}); await task


async def test_timer_filler_is_suppressed_after_first_reply_token(monkeypatch):
    spoken, release = [], asyncio.Event()
    class Provider:
        async def append(self, text): spoken.append(text)
        async def finish(self): self.first = True
        async def receive(self):
            if self.first: self.first = False; return bytes(4)
            return None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'FILLER_DELAY_SECONDS', .04)
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Die Antwort')
        await release.wait()
        yield DeltaEvent(text=' ist fertig.')
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    assert (await asyncio.wait_for(socket.output.get(), 1))['event'] == 'delta'
    await asyncio.sleep(.08)
    assert spoken == []
    release.set()
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    assert spoken == ['Die Antwort ist fertig.']
    await socket.input.put({'event': 'playback_finished'})
    await task


def _two_sentence_turn(monkeypatch, chunks, pause=0.0):
    """A provider that returns ``chunks[n]`` for the n-th spoken sentence, ``pause`` seconds late for the second."""
    calls = []
    class Provider:
        async def append(self, text): calls.append(text)
        async def finish(self):
            if len(calls) > 1 and pause:
                await asyncio.sleep(pause)
            self.pending = list(chunks[len(calls) - 1])
        async def receive(self): return self.pending.pop(0) if self.pending else None
    @asynccontextmanager
    async def provider(kind, **kwargs): yield Provider()
    monkeypatch.setattr(voice_turn, 'mistral_live', provider)
    monkeypatch.setattr(voice_turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_turn.chat_context, 'is_live', AsyncMock(return_value=True))
    async def events():
        yield DeltaEvent(text='Eins. Zwei.')
        yield DoneEvent(conversation_id='c', message_id='m', stopped=False)
    return events, calls


async def test_voice_audio_is_sent_as_whole_samples_across_sentences(monkeypatch, caplog):
    """The browser plays all sentences as one float32 stream; a partial sample at the end of one
    sentence must not shift every sample of the next (#232)."""
    import base64
    first = [b'\x01\x02\x03', b'\x04\x05\x06\x07\x08\x09']  # two samples and one stray byte
    second = [b'\x0a\x0b', b'\x0c\x0d\x0e\x0f\x10\x11']
    events, calls = _two_sentence_turn(monkeypatch, [first, second])
    caplog.set_level('INFO', logger=voice_turn.__name__)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    audio = []
    while (event := await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end':
        if event['event'] == 'voice_audio':
            audio.append(base64.b64decode(event['audio']))
    assert [call.strip() for call in calls] == ['Eins.', 'Zwei.']
    assert all(chunk and len(chunk) % 4 == 0 for chunk in audio)
    assert b''.join(audio) == bytes(range(1, 9)) + bytes(range(10, 18))
    await socket.input.put({'event': 'playback_finished', 'playback': 'complete'})
    await asyncio.wait_for(task, 1)
    assert 'voice_turn_end=acked playback=complete reason=none audio_ms=0 ' in caplog.text
    assert 'partial_samples=1' in caplog.text


def _turn_end(caplog) -> dict[str, str]:
    line = next(record.getMessage() for record in caplog.records if record.getMessage().startswith('voice_turn_end='))
    return dict(field.split('=', 1) for field in line.split())


VALID_ACKS = [
    ({'event': 'playback_finished'}, 'none', 'none'),  # a browser that still runs an older build
    ({'event': 'playback_finished', 'playback': 'complete'}, 'complete', 'none'),
    ({'event': 'playback_finished', 'playback': 'complete', 'reason': 'trailing_bytes'}, 'complete', 'trailing_bytes'),
    ({'event': 'playback_finished', 'playback': 'complete', 'reason': 'no_audio'}, 'complete', 'no_audio'),
    *[({'event': 'playback_finished', 'playback': 'cut', 'reason': reason}, 'cut', reason)
      for reason in ['interrupted', 'suspended', 'ended_early', 'playback_error', 'audio_failed', 'user_stop']],
]


@pytest.mark.parametrize(('ack', 'playback', 'reason'), VALID_ACKS)
async def test_the_acknowledgement_reports_whether_playback_was_complete_or_cut(monkeypatch, caplog, ack, playback, reason):
    events, _ = _two_sentence_turn(monkeypatch, [[b'\x00' * 4], [b'\x00' * 4]])
    caplog.set_level('INFO', logger=voice_turn.__name__)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    await socket.input.put(ack)
    assert (await asyncio.wait_for(socket.output.get(), 1))['event'] == 'done'
    await asyncio.wait_for(task, 1)
    end = _turn_end(caplog)
    assert (end['voice_turn_end'], end['playback'], end['reason']) == ('acked', playback, reason)


async def test_an_acknowledgement_sooner_than_the_audio_shows_a_cut_in_the_log(monkeypatch, caplog):
    """Playback cannot finish faster than its audio: an acknowledgement that comes sooner after the
    first audio than the audio lasts proves the browser ended playback early (#232)."""
    second = b'\x00' * 96_000  # one second of 24 kHz float32 audio per sentence
    events, _ = _two_sentence_turn(monkeypatch, [[second], [second]])
    caplog.set_level('INFO', logger=voice_turn.__name__)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    await socket.input.put({'event': 'playback_finished', 'playback': 'cut', 'reason': 'ended_early'})
    await asyncio.wait_for(task, 1)
    end = _turn_end(caplog)
    assert end['audio_ms'] == '2000'
    assert 2000 <= int(end['expected_end_ms']) < 2500
    assert 0 <= int(end['first_audio_to_ack_ms']) < 2000
    assert (end['playback'], end['reason']) == ('cut', 'ended_early')


async def test_a_pause_between_sentences_does_not_hide_an_early_acknowledgement(monkeypatch, caplog):
    """The browser cannot play a piece before it arrives, so the expected end counts the pause
    between sentences: an acknowledgement right after the last piece is still early (#232)."""
    piece = b'\x00' * 19_200  # 0.2 seconds of 24 kHz float32 audio
    events, _ = _two_sentence_turn(monkeypatch, [[piece], [piece]], pause=0.5)
    caplog.set_level('INFO', logger=voice_turn.__name__)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    while (await asyncio.wait_for(socket.output.get(), 2))['event'] != 'voice_audio_end': pass
    await socket.input.put({'event': 'playback_finished', 'playback': 'complete'})
    await asyncio.wait_for(task, 1)
    end = _turn_end(caplog)
    ack, expected = int(end['first_audio_to_ack_ms']), int(end['expected_end_ms'])
    # Measured against the audio alone, this acknowledgement would look late enough.
    assert end['audio_ms'] == '400' and ack >= 400
    assert expected >= 650 and ack < expected


@pytest.mark.parametrize('ack', [
    {'event': 'playback_finished', 'playback': 'cut', 'reason': 'Synthetic private text'},
    {'event': 'playback_finished', 'playback': 'cut'},
    {'event': 'playback_finished', 'playback': 'complete', 'reason': 'playback_error'},
    {'event': 'playback_finished', 'playback': 'complete', 'reason': None},
    {'event': 'playback_finished', 'playback': 'Synthetic private text'},
    {'event': 'playback_finished', 'playback': ['complete']},
    {'event': 'playback_finished', 'playback': 'cut', 'reason': ['ended_early']},
    {'event': 'playback_finished', 'playback': 'cut', 'reason': {'code': 'ended_early'}},
    {'event': 'playback_finished', 'reason': 'trailing_bytes'},
    {'event': 'playback_finished', 'playback': 'complete', 'detail': 'Synthetic private text'},
    {'event': 'playback_started'},
    ['playback_finished'],
])
async def test_an_unknown_acknowledgement_is_refused_without_logging_it(monkeypatch, caplog, ack):
    events, _ = _two_sentence_turn(monkeypatch, [[b'\x00' * 4], [b'\x00' * 4]])
    caplog.set_level('INFO', logger=voice_turn.__name__)
    socket = Socket()
    task = asyncio.create_task(voice_turn.run_voice_turn(socket, events(), 'context'))
    while (await asyncio.wait_for(socket.output.get(), 1))['event'] != 'voice_audio_end': pass
    await socket.input.put(ack)
    with pytest.raises(RuntimeError, match='voice_invalid_ack'):
        await asyncio.wait_for(task, 1)
    end = _turn_end(caplog)
    assert (end['voice_turn_end'], end['playback'], end['reason'], end['first_audio_to_ack_ms']) == ('invalid_ack', 'none', 'none', 'none')
    assert 'Synthetic private text' not in caplog.text
