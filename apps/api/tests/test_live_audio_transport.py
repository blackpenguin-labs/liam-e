"""Browser boundary with synthetic frames and a stub provider."""
from contextlib import asynccontextmanager
import asyncio
import json
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import pytest

from conftest import build_app


def test_live_transcription_requires_owner_voice_mode_and_origin(monkeypatch, ui_locale_in_browser_mode, audio_store):
    from unittest.mock import Mock
    from api.audio.access import get_audio_owner_verifier
    from env.audio import env
    from api.routers.api.v1.audio.live import transcription

    ui_locale_in_browser_mode.return_value.locale = 'de'
    selected = []
    class Provider:
        async def append(self, data): assert data == b'\x00\x01'
        async def receive(self):
            await asyncio.sleep(0.01)
            return {'type': 'turn.start', 'time_s': 1.0}

    @asynccontextmanager
    async def fake_live(kind, **kwargs):
        assert kind == 'transcription'
        selected.append(kwargs['locale'])
        yield Provider()

    app = build_app()
    async def allow(_): return True
    app.dependency_overrides[get_audio_owner_verifier] = lambda: allow
    monkeypatch.setattr(transcription, 'mistral_live', fake_live)
    warm = Mock()
    monkeypatch.setattr(transcription, 'prewarm_catalog', warm)
    monkeypatch.setattr(transcription, 'prewarm_voices', lambda: None)
    monkeypatch.setattr(env, 'audio_studio_owner', json.dumps({'user_id': '00000000-0000-0000-0000-000000000001', 'organization_id': '00000000-0000-0000-0000-000000000002', 'workspace_id': '00000000-0000-0000-0000-000000000003', 'origin': 'https://test.example'}))
    # Leftover window variables from the old Studio setup open nothing (#228).
    monkeypatch.setenv('AUDIO_LIVE_TEST_ENABLED', 'true')
    monkeypatch.setenv('AUDIO_LIVE_TEST_ORIGIN', 'https://test.example')
    monkeypatch.setenv('AUDIO_LIVE_TEST_UNTIL', '2099-01-01T00:00:00+00:00')
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect('/api/v1/audio/live/transcription', headers={'origin': 'https://test.example'}): pass
        # Voice mode needs no time window: the switch alone opens it.
        audio_store.put(voice_mode=True)
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect('/api/v1/audio/live/transcription', headers={'origin': 'https://other.example'}): pass
        warm.assert_not_called()
        with client.websocket_connect('/api/v1/audio/live/transcription?locale=en', headers={'origin': 'https://test.example'}) as ws:
            ws.send_bytes(b'\x00\x01')
            assert ws.receive_json() == {'type': 'turn.start', 'time_s': 1.0}
            ws.close()
        assert selected == ['de']
        warm.assert_called_once_with()


def test_leaving_the_connect_block_survives_a_cleanup_still_in_flight(monkeypatch, ui_locale_in_browser_mode, audio_store):
    """Leaving a ``websocket_connect`` block sends the disconnect and cancels the app's scope at
    once, so it races the handler's cleanup. The session must still finish while the block is
    being left, with one truthful end line and the slot released, and the cancellation must not
    escape into the test session."""
    from api.audio.access import get_audio_owner_verifier
    from env.audio import env
    from api.routers.api.v1.audio.live import transcription

    ui_locale_in_browser_mode.return_value.locale = 'de'
    class Provider:
        async def append(self, data): pass
        async def receive(self): await asyncio.Future()

    @asynccontextmanager
    async def parked_live(kind, **kwargs):
        yield Provider()

    ends = []
    monkeypatch.setattr(transcription, '_log_end', lambda end, close, error=None: ends.append((end, close, type(error).__name__ if error else 'none')))
    app = build_app()
    async def allow(_): return True
    app.dependency_overrides[get_audio_owner_verifier] = lambda: allow
    monkeypatch.setattr(transcription, 'mistral_live', parked_live)
    monkeypatch.setattr(transcription, 'prewarm_catalog', lambda: None)
    monkeypatch.setattr(transcription, 'prewarm_voices', lambda: None)
    monkeypatch.setattr(env, 'audio_studio_owner', json.dumps({'user_id': '00000000-0000-0000-0000-000000000001', 'organization_id': '00000000-0000-0000-0000-000000000002', 'workspace_id': '00000000-0000-0000-0000-000000000003', 'origin': 'https://test.example'}))
    audio_store.put(voice_mode=True)
    with TestClient(app) as client:
        with client.websocket_connect('/api/v1/audio/live/transcription', headers={'origin': 'https://test.example'}) as ws:
            ws.send_bytes(b'\x00\x01')
    # Either the queued disconnect or the cancellation wins the race; both ends are truthful.
    # What must always hold: the session finished before the block returned, with one end line,
    # and the cancellation never escaped into the test session.
    assert [end for end, _, _ in ends] in (['client_closed'], ['failed'])
    assert not transcription._slot.locked()


@pytest.mark.anyio
async def test_a_session_cancelled_mid_flight_still_logs_failed(monkeypatch, caplog):
    """A cancellation that really cuts a running session short keeps its truthful end line."""
    from api.routers.api.v1.audio.live import transcription

    class Socket:
        async def close(self, code): pass
        async def accept(self): pass
        async def receive_bytes(self): await asyncio.Future()
        async def send_json(self, value): pass
    class Provider:
        async def append(self, data): pass
        async def receive(self): await asyncio.Future()
    @asynccontextmanager
    async def fake_live(kind, **kwargs):
        yield Provider()
    monkeypatch.setattr(transcription, 'mistral_live', fake_live)
    monkeypatch.setattr(transcription, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(transcription, 'prewarm_catalog', lambda: None)
    monkeypatch.setattr(transcription, 'prewarm_voices', lambda: None)
    monkeypatch.setattr(transcription, 'resolve_locale', AsyncMock(return_value='de'))
    caplog.set_level('INFO', logger=transcription.__name__)
    task = asyncio.create_task(transcription.transcribe(Socket()))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ends = [record.getMessage() for record in caplog.records if record.getMessage().startswith('voice_transcription_end=')]
    assert ends == ['voice_transcription_end=failed close=1011 class=none']
    assert not transcription._slot.locked()


@pytest.mark.anyio
@pytest.mark.parametrize("outlasts_budget", [False, True])
async def test_cancel_during_provider_exit_preserves_slot(monkeypatch, outlasts_budget):
    from api.routers.api.v1.audio.live import transcription

    slot = asyncio.Semaphore(1)
    closing, finish, closed, ended = (asyncio.Event() for _ in range(4))
    ends = []

    class Socket:
        async def accept(self): pass
        async def close(self, code): pass
        async def receive_bytes(self): raise WebSocketDisconnect(1000)
        async def send_json(self, value): pass

    class Provider:
        async def receive(self): await asyncio.Future()
        async def append(self, value): pass

    @asynccontextmanager
    async def fake_live(*args, **kwargs):
        try:
            yield Provider()
        finally:
            closing.set()
            await finish.wait()
            closed.set()

    def log_end(*args):
        ends.append(args)
        ended.set()

    for name, value in {
        "_slot": slot, "_SHUTDOWN_WAIT_SECONDS": 0.02 if outlasts_budget else 1,
        "_log_end": log_end, "mistral_live": fake_live,
        "live_voice_allowed": AsyncMock(return_value=True), "resolve_locale": AsyncMock(return_value="de"),
        "prewarm_catalog": lambda: None, "prewarm_voices": lambda: None,
    }.items():
        monkeypatch.setattr(transcription, name, value)

    task = asyncio.create_task(transcription.transcribe(Socket()))
    try:
        await asyncio.wait_for(closing.wait(), 1)
        task.cancel()
        if outlasts_budget:
            done, _ = await asyncio.wait({task}, timeout=0.5)
            assert task in done
        else:
            await asyncio.sleep(0)
            assert not task.done()
        assert slot.locked() and not closed.is_set() and not ends
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(ended.wait(), 1)
    assert closed.is_set() and not slot.locked()
    assert len(ends) == 1 and ends[0][0] == "failed"


@pytest.mark.anyio
async def test_reconnect_waits_for_previous_provider_cleanup(monkeypatch):
    from api.routers.api.v1.audio.live import transcription

    slot = asyncio.Semaphore(1)
    await slot.acquire()  # The previous session still owns the slot while its provider closes.
    monkeypatch.setattr(transcription, '_slot', slot)
    monkeypatch.setattr(transcription, 'live_voice_allowed', AsyncMock(return_value=True))
    accepted = asyncio.Event()
    class Socket:
        async def accept(self): accepted.set()
        async def close(self, code): pass
        async def receive_bytes(self): raise RuntimeError('synthetic disconnect')
        async def send_json(self, value): pass
    class Provider:
        async def receive(self): await asyncio.Future()
        async def append(self, value): pass
    @asynccontextmanager
    async def fake_live(kind, **kwargs):
        yield Provider()
    monkeypatch.setattr(transcription, 'mistral_live', fake_live)
    task = asyncio.create_task(transcription.transcribe(Socket()))
    await asyncio.sleep(0.02)
    assert not accepted.is_set()
    slot.release()
    await asyncio.wait_for(task, timeout=1)
    assert accepted.is_set()
    assert not slot.locked()


@pytest.mark.anyio
async def test_reconnect_timeout_and_expired_window_fail_closed(monkeypatch):
    from api.routers.api.v1.audio.live import transcription

    class Socket:
        def __init__(self): self.closed = None; self.accepted = False
        async def close(self, code): self.closed = code
        async def accept(self): self.accepted = True
    slot = asyncio.Semaphore(1)
    await slot.acquire()
    monkeypatch.setattr(transcription, '_slot', slot)
    monkeypatch.setattr(transcription, '_SLOT_WAIT_SECONDS', 0.02)
    monkeypatch.setattr(transcription, 'live_voice_allowed', AsyncMock(return_value=True))
    waiting = Socket()
    await transcription.transcribe(waiting)
    assert waiting.closed == 1013 and not waiting.accepted
    slot.release()
    # Turned off between the first check and the accept.
    monkeypatch.setattr(transcription, 'live_voice_allowed', AsyncMock(side_effect=[True, False]))
    switched_off = Socket()
    await transcription.transcribe(switched_off)
    assert switched_off.closed == 1008 and not switched_off.accepted and not slot.locked()


@pytest.mark.anyio
async def test_turning_voice_mode_off_ends_a_running_transcription(monkeypatch):
    from api.routers.api.v1.audio.live import transcription

    received = asyncio.Event()
    class Socket:
        def __init__(self): self.closed = None; self.accepted = False
        async def close(self, code): self.closed = code
        async def accept(self): self.accepted = True
        async def receive_bytes(self):
            await asyncio.Future()
        async def send_json(self, value): received.set()
    class Provider:
        async def receive(self): await asyncio.Future()
        async def append(self, value): pass
    @asynccontextmanager
    async def fake_live(kind, **kwargs):
        yield Provider()
    switch = {'on': True}
    async def allowed(_): return switch['on']
    monkeypatch.setattr(transcription, 'mistral_live', fake_live)
    monkeypatch.setattr(transcription, 'prewarm_catalog', lambda: None)
    monkeypatch.setattr(transcription, 'prewarm_voices', lambda: None)
    monkeypatch.setattr(transcription, 'resolve_locale', AsyncMock(return_value='de'))
    monkeypatch.setattr(transcription, 'live_voice_allowed', allowed)
    monkeypatch.setattr(transcription, '_SWITCH_RECHECK_SECONDS', 0.01)
    socket = Socket()
    task = asyncio.create_task(transcription.transcribe(socket))
    await asyncio.sleep(0.05)
    assert socket.accepted and socket.closed is None and not task.done()
    switch['on'] = False
    await asyncio.wait_for(task, timeout=1)
    assert socket.closed == 1008
    assert not transcription._slot.locked()


@pytest.mark.anyio
@pytest.mark.parametrize(('ending', 'line'), [
    ('client', 'voice_transcription_end=client_closed close=1005 class=none'),
    ('switch', 'voice_transcription_end=switch_off close=1008 class=none'),
    ('error', 'voice_transcription_end=failed close=1011 class=RuntimeError'),
    ('limit', 'voice_transcription_end=session_limit close=1011 class=TimeoutError'),
])
async def test_each_transcription_session_logs_how_it_ended(monkeypatch, caplog, ending, line):
    """One line per session with fixed codes only, so a voice turn's audio can be told apart from
    the microphone socket closing around it (#232)."""
    from fastapi import WebSocketDisconnect
    from api.routers.api.v1.audio.live import transcription

    class Socket:
        def __init__(self): self.closed = None
        async def close(self, code): self.closed = code
        async def accept(self): pass
        async def receive_bytes(self):
            await asyncio.sleep(0.02)
            if ending == 'client':
                raise WebSocketDisconnect(code=1005, reason='Synthetic private text')
            if ending == 'error':
                raise RuntimeError('Synthetic private text')
            await asyncio.Future()
        async def send_json(self, value): pass
    class Provider:
        async def receive(self): await asyncio.Future()
        async def append(self, value): pass
    @asynccontextmanager
    async def fake_live(kind, **kwargs):
        yield Provider()
    switch = {'on': True}
    async def allowed(_): return switch['on']
    monkeypatch.setattr(transcription, 'mistral_live', fake_live)
    monkeypatch.setattr(transcription, 'prewarm_catalog', lambda: None)
    monkeypatch.setattr(transcription, 'prewarm_voices', lambda: None)
    monkeypatch.setattr(transcription, 'resolve_locale', AsyncMock(return_value='de'))
    monkeypatch.setattr(transcription, 'live_voice_allowed', allowed)
    monkeypatch.setattr(transcription, '_SWITCH_RECHECK_SECONDS', 0.01)
    if ending == 'limit':
        monkeypatch.setattr(transcription, '_MAX_SESSION_SECONDS', 0.05)
    caplog.set_level('INFO', logger=transcription.__name__)
    task = asyncio.create_task(transcription.transcribe(Socket()))
    if ending == 'switch':
        await asyncio.sleep(0.03)
        switch['on'] = False
    await asyncio.wait_for(task, timeout=1)
    ends = [record.getMessage() for record in caplog.records if record.getMessage().startswith('voice_transcription_end=')]
    assert ends == [line]
    assert 'Synthetic private text' not in caplog.text
    assert not transcription._slot.locked()


@pytest.mark.anyio
async def test_refused_and_busy_transcription_sockets_log_their_close_code(monkeypatch, caplog):
    from api.routers.api.v1.audio.live import transcription

    class Socket:
        async def close(self, code): pass
        async def accept(self): pass
    caplog.set_level('INFO', logger=transcription.__name__)
    monkeypatch.setattr(transcription, 'live_voice_allowed', AsyncMock(return_value=False))
    await transcription.transcribe(Socket())
    slot = asyncio.Semaphore(1)
    await slot.acquire()
    monkeypatch.setattr(transcription, '_slot', slot)
    monkeypatch.setattr(transcription, '_SLOT_WAIT_SECONDS', 0.02)
    monkeypatch.setattr(transcription, 'live_voice_allowed', AsyncMock(return_value=True))
    await transcription.transcribe(Socket())
    ends = [record.getMessage() for record in caplog.records if record.getMessage().startswith('voice_transcription_end=')]
    assert ends == ['voice_transcription_end=refused close=1008 class=none', 'voice_transcription_end=busy close=1013 class=none']


_STAGES = ('connect', 'session.created', 'session.updated')


def _handshake_case(monkeypatch, *, held, recheck_seconds):
    """Run the real provider session over a fake provider socket whose ``held`` stage waits on a gate.

    The stages are the connection itself, ``session.created`` and ``session.updated``; every other
    stage completes at once. Returns the route module, the browser socket, the provider log, the
    gate and the switch.
    """
    from api.audio import live_provider
    from api.routers.api.v1.audio.live import transcription

    gates = {stage: asyncio.Event() for stage in _STAGES}
    for stage in _STAGES:
        if stage != held:
            gates[stage].set()
    log = {'sent': [], 'closed': False}
    replies = iter([
        ('session.created', {'type': 'session.created'}),
        ('session.updated', {'type': 'session.updated', 'session': {
            'audio_format': {'encoding': 'pcm_s16le', 'sample_rate': 24000}, 'turn_detection': {}}}),
    ])

    class ProviderSocket:
        async def recv(self):
            stage, event = next(replies, (None, None))
            if stage is None:
                await asyncio.Future()  # no transcript events in these tests
            await gates[stage].wait()
            return json.dumps(event)
        async def send(self, value): log['sent'].append(json.loads(value)['type'])

    @asynccontextmanager
    async def fake_connect(url, **kwargs):
        try:
            await gates['connect'].wait()
            yield ProviderSocket()
        finally:
            log['closed'] = True

    class Socket:
        def __init__(self): self.closed = None; self.accepted = False
        async def close(self, code): self.closed = code
        async def accept(self): self.accepted = True
        async def receive_bytes(self):
            await asyncio.sleep(0.001)
            return b'\x00\x01'  # frames the browser queued meanwhile
        async def send_json(self, value): pass

    switch = {'on': True}
    async def allowed(_): return switch['on']
    monkeypatch.setattr(live_provider, 'connect', fake_connect)
    monkeypatch.setattr(live_provider, 'mistral_app_token', lambda: 'test-only')
    monkeypatch.setattr(transcription, 'prewarm_catalog', lambda: None)
    monkeypatch.setattr(transcription, 'prewarm_voices', lambda: None)
    monkeypatch.setattr(transcription, 'resolve_locale', AsyncMock(return_value='de'))
    monkeypatch.setattr(transcription, 'live_voice_allowed', allowed)
    monkeypatch.setattr(transcription, '_SWITCH_RECHECK_SECONDS', recheck_seconds)
    return transcription, Socket(), log, gates[held], switch


@pytest.mark.anyio
async def test_the_relay_forwards_frames_once_the_handshake_completed(monkeypatch):
    """Control case for the tests below: with voice mode on, the same setup forwards frames."""
    transcription, socket, log, gate, _ = _handshake_case(monkeypatch, held='session.updated', recheck_seconds=60)
    task = asyncio.create_task(transcription.transcribe(socket))
    await asyncio.sleep(0.02)
    gate.set()
    await asyncio.sleep(0.05)
    assert 'input_audio.append' in log['sent'] and not task.done()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert log['closed'] and not transcription._slot.locked()


@pytest.mark.anyio
@pytest.mark.parametrize('held', _STAGES)
async def test_turning_voice_mode_off_during_connection_setup_closes_the_socket(monkeypatch, held):
    """The switch is watched from the accept on, while the provider connects and during its handshake."""
    transcription, socket, log, _, switch = _handshake_case(monkeypatch, held=held, recheck_seconds=0.01)
    task = asyncio.create_task(transcription.transcribe(socket))
    await asyncio.sleep(0.05)
    assert socket.accepted and socket.closed is None and not task.done()
    switch['on'] = False  # the held stage never completes
    await asyncio.wait_for(task, timeout=1)
    assert socket.closed == 1008
    assert log['closed']  # the provider connection is torn down, not left to the session timeout
    assert 'input_audio.append' not in log['sent']
    assert not transcription._slot.locked()


@pytest.mark.anyio
@pytest.mark.parametrize('held', _STAGES)
async def test_setup_that_completes_after_voice_mode_was_turned_off_forwards_no_frame(monkeypatch, held):
    """The relay checks the switch right before it forwards the first queued frame."""
    transcription, socket, log, gate, switch = _handshake_case(monkeypatch, held=held, recheck_seconds=60)
    task = asyncio.create_task(transcription.transcribe(socket))
    await asyncio.sleep(0.05)
    assert socket.accepted and not task.done()
    switch['on'] = False
    gate.set()  # completes before the next periodic recheck
    await asyncio.wait_for(task, timeout=1)
    assert socket.closed == 1008
    assert 'input_audio.append' not in log['sent']
    assert log['closed']
    assert not transcription._slot.locked()


@pytest.mark.parametrize(('locale', 'chosen'), [('de', 'voice_123'), ('en', 'voice_456')])
def test_voice_turn_requires_owner_origin_and_speaks_server_deltas(monkeypatch, capsys, audio_store, locale, chosen):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from api.audio.access import get_audio_owner_verifier
    from api.audio import voice_turn as voice_bridge
    from api.mail.chat_events import StartEvent, DeltaEvent, DoneEvent
    from api.routers.api.v1.audio.live import turn
    from env.audio import env

    spoken = []
    agent_options = []
    voice_options = []
    class Provider:
        async def append(self, text): spoken.append(text)
        async def finish(self): self.first = True
        async def receive(self):
            if self.first:
                self.first = False
                return bytes(4)
            return None
    @asynccontextmanager
    async def fake_live(kind, **kwargs):
        voice_options.append(kwargs)
        yield Provider()
    async def fake_events(**kwargs):
        agent_options.append(kwargs)
        yield StartEvent(conversation_id='c', user_message_id='u', model='test')
        yield DeltaEvent(text='Hallo.')
        yield DoneEvent(conversation_id='c', message_id='new', stopped=False)
    monkeypatch.setattr(turn.chat_conversation, 'get_conversation', AsyncMock(return_value=object()))
    monkeypatch.setattr(turn, 'resolve_context', AsyncMock(return_value=(object(), SimpleNamespace(id='ctx'), None)))
    monkeypatch.setattr(turn, 'run_turn_events', fake_events)
    monkeypatch.setattr(turn.ui_settings, 'get_or_create', AsyncMock(return_value=SimpleNamespace(locale='browser', browser_locale=None, speech_pace='normal', voice_model='mistral-small-latest', voice_de='voice_123', voice_en='voice_456')))
    monkeypatch.setattr(turn, 'resolve_locale', AsyncMock(return_value=locale))
    monkeypatch.setattr(turn, 'effective_voice', AsyncMock(side_effect=lambda value, lang: value))
    monkeypatch.setattr(voice_bridge, 'mistral_live', fake_live)
    monkeypatch.setattr(voice_bridge.chat_context, 'is_live', AsyncMock(return_value=True))
    monkeypatch.setattr(env, 'audio_studio_owner', json.dumps({'user_id': '00000000-0000-0000-0000-000000000001', 'organization_id': '00000000-0000-0000-0000-000000000002', 'workspace_id': '00000000-0000-0000-0000-000000000003', 'origin': 'https://test.example'}))
    audio_store.put(voice_mode=True)
    app = build_app()
    async def allow(_): return True
    async def deny(_): return False
    app.dependency_overrides[get_audio_owner_verifier] = lambda: deny
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect('/api/v1/audio/live/turn', headers={'origin': 'https://test.example'}): pass
        app.dependency_overrides[get_audio_owner_verifier] = lambda: allow
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect('/api/v1/audio/live/turn', headers={'origin': 'https://other.example'}): pass
        with client.websocket_connect('/api/v1/audio/live/turn', headers={'origin': 'https://test.example'}) as ws:
            ws.send_json({'conversation_id': 'c', 'text': 'Synthetische Frage', 'voice_response': True})
            events = []
            while True:
                event = ws.receive_json(); events.append(event)
                if event['event'] == 'voice_audio_end': break
            assert [e['event'] for e in events] == ['start', 'delta', 'voice_text_done', 'voice_audio', 'voice_audio_end']
            assert spoken == ['Hallo.']
            ws.send_json({'event': 'playback_finished'})
            assert ws.receive_json()['message_id'] == 'new'
    assert voice_options[0]['voice'] == chosen and voice_options[0]['locale'] == locale
    assert agent_options[0]['voice_model'] == 'mistral-small-latest'
    assert agent_options[0]['live_voice_turn'] is True
    assert capsys.readouterr().err.count('voice_metrics ') == 1


def test_voice_turn_preserves_context_refusals_and_missing_conversation(monkeypatch, capsys):
    from unittest.mock import AsyncMock
    from api.audio.access import get_audio_owner_verifier
    from api.errors import refuse
    from api.routers.api.v1.audio.live import turn

    monkeypatch.setattr(turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(turn.chat_conversation, 'get_conversation', AsyncMock(return_value=object()))
    monkeypatch.setattr(turn, 'resolve_context', AsyncMock(side_effect=refuse(409, 'chat_settings_changed', 'private detail')))
    app = build_app()
    async def allow(_): return True
    app.dependency_overrides[get_audio_owner_verifier] = lambda: allow
    with TestClient(app) as client:
        with client.websocket_connect('/api/v1/audio/live/turn') as ws:
            ws.send_json({'conversation_id': 'c', 'text': 'synthetic', 'voice_response': True})
            assert ws.receive_json() == {'event': 'refusal', 'code': 'chat_settings_changed'}
        monkeypatch.setattr(turn.chat_conversation, 'get_conversation', AsyncMock(return_value=None))
        with client.websocket_connect('/api/v1/audio/live/turn') as ws:
            ws.send_json({'conversation_id': 'missing', 'text': 'synthetic', 'voice_response': True})
            assert ws.receive_json() == {'event': 'refusal', 'code': 'conversation_not_found'}
    assert capsys.readouterr().err.count('voice_metrics outcome=pre_turn') == 2


def test_voice_turn_creates_conversation_when_started_from_empty_chat(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from api.audio.access import get_audio_owner_verifier
    from api.audio import voice_turn as voice_bridge
    from api.errors import refuse
    from api.mail.chat_events import StartEvent, DeltaEvent, DoneEvent
    from api.routers.api.v1.audio.live import turn

    spoken = []
    class Provider:
        async def append(self, text): spoken.append(text)
        async def finish(self): self.first = True
        async def receive(self):
            if self.first:
                self.first = False
                return bytes(4)
            return None
    @asynccontextmanager
    async def fake_live(kind, **kwargs): yield Provider()
    async def fake_events(**kwargs):
        assert kwargs.get('conversation_id') is None
        yield StartEvent(conversation_id='created-conv', user_message_id='u1', model='mistral-small-latest')
        yield DeltaEvent(text='Erste Antwort.')
        yield DoneEvent(conversation_id='created-conv', message_id='m1', stopped=False)

    monkeypatch.setattr(turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(voice_bridge, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(turn, 'list_chat_models', AsyncMock(return_value=[SimpleNamespace(id='mistral-small-latest', resolved_id=None, availability='available')]))
    resolve_mock = AsyncMock(return_value=(SimpleNamespace(id='created-conv'), SimpleNamespace(id='ctx-new'), None))
    monkeypatch.setattr(turn, 'resolve_context', resolve_mock)
    monkeypatch.setattr(turn, 'run_turn_events', fake_events)
    monkeypatch.setattr(voice_bridge, 'mistral_live', fake_live)
    monkeypatch.setattr(voice_bridge.chat_context, 'is_live', AsyncMock(return_value=True))
    app = build_app()
    async def allow(_): return True
    app.dependency_overrides[get_audio_owner_verifier] = lambda: allow
    with TestClient(app) as client:
        with client.websocket_connect('/api/v1/audio/live/turn') as ws:
            ws.send_json({'text': 'Erster gesprochener Beitrag', 'voice_response': True, 'model': 'mistral-small-latest'})
            events = []
            while True:
                event = ws.receive_json(); events.append(event)
                if event['event'] == 'voice_audio_end': break
            assert events[0] == {'event': 'start', 'conversation_id': 'created-conv', 'user_message_id': 'u1', 'model': 'mistral-small-latest'}
            assert spoken == ['Erste Antwort.']
            ws.send_json({'event': 'playback_finished'})
            done = ws.receive_json()
            assert done['conversation_id'] == 'created-conv' and done['message_id'] == 'm1'
            assert resolve_mock.await_args.kwargs['conversation_id'] is None
            assert resolve_mock.await_args.kwargs['model'] == 'mistral-small-latest'

        monkeypatch.setattr(turn, 'require_available_model', lambda *_: (_ for _ in ()).throw(refuse(404, 'model_unknown', 'unknown')))
        with client.websocket_connect('/api/v1/audio/live/turn') as ws:
            ws.send_json({'text': 'Mit unbekanntem Modell', 'voice_response': True, 'model': 'gone'})
            assert ws.receive_json() == {'event': 'refusal', 'code': 'model_unknown'}


def test_voice_client_disconnect_is_not_logged_as_provider_failure(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from api.audio.access import get_audio_owner_verifier
    from api.routers.api.v1.audio.live import turn

    monkeypatch.setattr(turn, 'live_voice_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(turn.chat_conversation, 'get_conversation', AsyncMock(return_value=object()))
    monkeypatch.setattr(turn, 'resolve_context', AsyncMock(return_value=(object(), SimpleNamespace(id='ctx'), None)))
    monkeypatch.setattr(turn, 'run_voice_turn', AsyncMock(side_effect=WebSocketDisconnect(code=1000)))
    logger = Mock()
    monkeypatch.setattr(turn, '_LOG', logger)
    app = build_app()
    async def allow(_): return True
    app.dependency_overrides[get_audio_owner_verifier] = lambda: allow
    with TestClient(app) as client:
        with client.websocket_connect('/api/v1/audio/live/turn') as ws:
            ws.send_json({'conversation_id': 'c', 'text': 'synthetic', 'voice_response': True})
            with pytest.raises(WebSocketDisconnect): ws.receive_json()
    logger.warning.assert_not_called()
    assert any(call.args[0] == 'live voice turn ended code=client_disconnect' for call in logger.info.call_args_list)


@pytest.mark.anyio
async def test_caller_cancel_during_session_timeout_preserves_cleanup_and_reason(monkeypatch):
    from api.routers.api.v1.audio.live import transcription

    slot = asyncio.Semaphore(1)
    closing, finish, closed, ended = (asyncio.Event() for _ in range(4))
    ends = []

    class Socket:
        async def accept(self): pass
        async def close(self, code): pass
        async def receive_bytes(self): await asyncio.Future()
        async def send_json(self, value): pass

    class Provider:
        async def receive(self): await asyncio.Future()
        async def append(self, value): pass

    @asynccontextmanager
    async def fake_live(*args, **kwargs):
        try:
            yield Provider()
        finally:
            closing.set()
            await finish.wait()
            closed.set()

    def log_end(*args):
        ends.append(args)
        ended.set()

    for name, value in {
        "_slot": slot, "_MAX_SESSION_SECONDS": 0.02, "_SHUTDOWN_WAIT_SECONDS": 0.02,
        "_log_end": log_end, "mistral_live": fake_live,
        "live_voice_allowed": AsyncMock(return_value=True), "resolve_locale": AsyncMock(return_value="de"),
        "prewarm_catalog": lambda: None, "prewarm_voices": lambda: None,
    }.items():
        monkeypatch.setattr(transcription, name, value)

    task = asyncio.create_task(transcription.transcribe(Socket()))
    try:
        # Neither relay direction disconnects, so this event necessarily follows the deadline.
        await asyncio.wait_for(closing.wait(), 1)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.5)
        assert task in done
        assert slot.locked() and not closed.is_set() and not ends
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(ended.wait(), 1)
    assert closed.is_set() and not slot.locked()
    assert len(ends) == 1 and ends[0][0] == "session_limit"
