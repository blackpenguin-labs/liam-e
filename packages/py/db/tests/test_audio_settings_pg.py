"""Live contracts of the audio switches: off by default, CAS to turn on, free turn-off, stored checks."""

import asyncio
import os

import pytest

pytestmark = pytest.mark.skipif(not os.getenv('RUN_PG_CONTRACT'), reason='RUN_PG_CONTRACT is not set')

STT = {'model': 'voxtral-mini-transcribe-3', 'resolved_model': None, 'checked_at': '2026-01-01T10:00:00+00:00',
       'outcome': 'passed', 'code': None}
TTS = {'model': 'voxtral-mini-tts-3-0', 'checked_at': '2026-01-01T10:00:00+00:00', 'outcome': 'failed',
       'code': 'audio_unavailable'}


def _always(_row):
    return True


async def _rows():
    from sqlalchemy import func, select
    from db.engine import get_session_maker
    from db.models.audio_settings import AudioSettings

    async with get_session_maker()() as session:
        return (await session.execute(select(func.count()).select_from(AudioSettings))).scalar_one()


def test_a_missing_row_is_all_off_and_reading_creates_none(pg_db):
    async def run():
        from db.accessors import audio_settings

        current = await audio_settings.state()
        assert (current.voice_mode, current.dictation, current.read_aloud) == (False, False, False)
        assert (current.revision, current.changed_at, current.stt_probe, current.tts_probe, current.upload_limit) == (1, None, None, None, None)
        for feature in ('voice_mode', 'dictation', 'read_aloud'):
            assert await audio_settings.is_enabled(feature) is False
        assert await _rows() == 0

    asyncio.run(run())


def test_turning_off_needs_no_revision_stays_off_and_always_advances(pg_db):
    async def run():
        from db.accessors import audio_settings

        first = await audio_settings.disable('dictation')
        second = await audio_settings.disable('voice_mode')
        assert (first.dictation, first.revision, first.changed_at) == (False, 2, None)
        assert (second.voice_mode, second.revision, second.changed_at) == (False, 3, None)
        assert await _rows() == 1

    asyncio.run(run())


def test_turning_on_is_a_compare_and_swap_per_switch_and_turning_off_wins(pg_db):
    async def run():
        from db.accessors import audio_settings

        on = await audio_settings.enable('voice_mode', 1, _always)
        assert (on.voice_mode, on.dictation, on.read_aloud, on.revision) == (True, False, False, 2)
        assert on.changed_at is not None and await audio_settings.is_enabled('voice_mode') is True
        with pytest.raises(audio_settings.StaleRevision):
            await audio_settings.enable('read_aloud', 1, _always)
        again = await audio_settings.enable('voice_mode', 2, _always)
        assert (again.revision, again.changed_at) == (2, on.changed_at)

        off = await audio_settings.disable('voice_mode')
        assert (off.voice_mode, off.revision) == (False, 3) and off.changed_at >= on.changed_at
        assert await audio_settings.is_enabled('voice_mode') is False
        repeated = await audio_settings.disable('voice_mode')
        assert (repeated.revision, repeated.changed_at) == (4, off.changed_at)
        with pytest.raises(audio_settings.StaleRevision):
            await audio_settings.enable('voice_mode', 3, _always)
        assert await audio_settings.is_enabled('voice_mode') is False

    asyncio.run(run())


def test_a_turn_on_confirmed_before_a_turn_off_cannot_reopen_a_switch(pg_db):
    async def run():
        from db.accessors import audio_settings

        page = await audio_settings.state()
        await audio_settings.disable('dictation')
        with pytest.raises(audio_settings.StaleRevision):
            await audio_settings.enable('dictation', page.revision, _always)
        assert await audio_settings.is_enabled('dictation') is False

    asyncio.run(run())


def test_turning_on_requires_ready_on_the_locked_row_and_changes_nothing_when_refused(pg_db):
    async def run():
        from db.accessors import audio_settings

        seen = []
        with pytest.raises(audio_settings.NotReady):
            await audio_settings.enable('dictation', 1, lambda row: seen.append(row.stt_probe) or False)
        assert seen == [None]
        current = await audio_settings.state()
        assert (current.dictation, current.revision) == (False, 1)

        await audio_settings.record_probes(stt=STT, tts=TTS)
        on = await audio_settings.enable('dictation', 1, lambda row: row.stt_probe == STT)
        assert (on.dictation, on.revision) == (True, 2)

    asyncio.run(run())


def test_unknown_features_and_revisions_are_rejected(pg_db):
    async def run():
        from db.accessors import audio_settings

        for bad in ('everything', 'revision', ''):
            with pytest.raises(ValueError):
                await audio_settings.disable(bad)
            with pytest.raises(ValueError):
                await audio_settings.enable(bad, 1, _always)
            with pytest.raises(ValueError):
                await audio_settings.is_enabled(bad)
        for revision in (0, -1, True, 1.0):
            with pytest.raises(ValueError):
                await audio_settings.enable('voice_mode', revision, _always)
        assert await _rows() == 0

    asyncio.run(run())


def test_storing_check_results_keeps_switches_and_revision(pg_db):
    async def run():
        from db.accessors import audio_settings

        first = await audio_settings.record_probes(stt=STT, tts=TTS)
        assert (first.stt_probe, first.tts_probe, first.upload_limit, first.revision) == (STT, TTS, None, 1)
        on = await audio_settings.enable('read_aloud', 1, _always)
        limit = {'checked_at': '2026-01-02T10:00:00+00:00', 'app_limits': {'max_upload_bytes': 10}}
        stored = await audio_settings.record_upload_limit(limit)
        assert (stored.read_aloud, stored.revision, stored.upload_limit, stored.stt_probe) == (True, on.revision, limit, STT)

        newer = {**STT, 'outcome': 'failed', 'code': 'transcript_mismatch'}
        replaced = await audio_settings.record_probes(stt=newer, tts=TTS)
        assert (replaced.stt_probe, replaced.upload_limit, replaced.read_aloud, replaced.revision) == (newer, limit, True, on.revision)

        live = {**STT, 'model': 'voxtral-realtime-test', 'locales': ['de']}
        assert (await audio_settings.record_probes(stt=newer, tts=TTS, live=live)).live_probe == live
        # A check without a streaming recognizer clears its earlier result.
        assert (await audio_settings.record_probes(stt=newer, tts=TTS)).live_probe is None
        assert await _rows() == 1

    asyncio.run(run())
