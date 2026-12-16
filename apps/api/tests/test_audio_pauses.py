"""Pause detection for self-hosted voice mode: the turn rules with a scripted probability, and
Silero itself on the bundled synthetic samples."""

from array import array
import math
from pathlib import Path
import shutil

import pytest

from api.audio import recording
from api.audio.live_own import decode
from api.audio.pauses import FRAME_BYTES, FRAME_MS, PauseDetector, _To16k, silero

SAMPLES = Path(recording.__file__).parent


def _frames(milliseconds: int, value: int) -> bytes:
    return array("h", [value] * (milliseconds * 24)).tobytes()


def _loud(samples) -> float:
    return 0.9 if max(map(abs, samples)) > 0.1 else 0.1


def _run(*parts: bytes, silence_ms: int = 500, chunk: int = 8192):
    """The turn events of the joined audio, sent in browser-sized chunks."""
    detector, audio, found = PauseDetector(silence_ms, _loud), b"".join(parts), []
    for offset in range(0, len(audio), chunk):
        found += detector.feed(audio[offset:offset + chunk])
    return found


def _kinds(found) -> list[str]:
    return [event.kind for event in found if event.kind != "audio"]


SPEECH, SILENCE = 12_000, 0


def test_a_pause_shorter_than_the_threshold_does_not_end_the_turn():
    found = _run(_frames(640, SPEECH), _frames(400, SILENCE), _frames(640, SPEECH))
    assert _kinds(found) == ["start"]


def test_a_pause_longer_than_the_threshold_ends_the_turn_and_the_next_speech_starts_one():
    found = _run(_frames(640, SPEECH), _frames(800, SILENCE), _frames(640, SPEECH))
    assert _kinds(found) == ["start", "end", "start"]
    start, end = (event.seconds for event in found if event.kind in {"start", "end"} and event.seconds < 1.5)
    assert start < 0.2
    assert 0.64 + 0.5 <= end <= 0.64 + 0.5 + 3 * FRAME_MS / 1000


def test_the_threshold_is_configurable():
    audio = (_frames(640, SPEECH), _frames(800, SILENCE))
    assert _kinds(_run(*audio, silence_ms=1000)) == ["start"]
    assert _kinds(_run(*audio, silence_ms=200)) == ["start", "end"]


def test_silence_and_a_single_click_start_no_turn():
    assert _run(_frames(5000, SILENCE)) == []
    assert _run(_frames(1000, SILENCE), _frames(32, SPEECH), _frames(1000, SILENCE)) == []


def test_a_turn_includes_the_audio_just_before_its_first_word():
    quiet = 100  # too quiet to count as speech, but recognizable in the turn's audio
    found = _run(_frames(2016, quiet), _frames(640, SPEECH))
    audio = b"".join(event.audio for event in found)
    before = array("h", audio).index(SPEECH)
    assert set(array("h", audio)[:before]) == {quiet}
    assert 250 <= before / 24 <= 400


def test_a_turn_gets_every_frame_once_whatever_the_chunk_size():
    speech = _frames(960, SPEECH)
    for chunk in (2, 1000, FRAME_BYTES, 24_000):
        assert b"".join(event.audio for event in _run(speech, chunk=chunk)) == speech


def test_the_end_of_the_input_ends_an_open_turn():
    detector = PauseDetector(500, _loud)
    detector.feed(_frames(640, SPEECH))
    assert [event.kind for event in detector.finish()] == ["end"]
    assert detector.finish() == []


def test_resampling_keeps_speech_and_removes_what_16_khz_cannot_hold():
    def level(frequency: int) -> float:
        resample, result = _To16k(), []
        wave = array("h", [round(16_000 * math.sin(2 * math.pi * frequency * i / 24_000)) for i in range(768 * 4)]).tobytes()
        for offset in range(0, len(wave), FRAME_BYTES):
            frame = resample.frame(wave[offset:offset + FRAME_BYTES])
            assert len(frame) == 512
            result = frame
        return math.sqrt(sum(value * value for value in result) / len(result)) / (16_000 / 32_768 / math.sqrt(2))

    assert level(440) == pytest.approx(1, abs=0.05)
    assert level(3000) == pytest.approx(1, abs=0.05)
    assert level(11_000) < 0.05


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is needed to decode the bundled samples")
@pytest.mark.parametrize("name", ["device-sample.webm", "device-sample-en.webm"])
async def test_silero_finds_one_turn_in_each_bundled_sample(name):
    pcm = await decode((SAMPLES / name).read_bytes(), "matroska", "s16le")
    detector = PauseDetector(500, silero())
    assert _kinds(detector.feed(pcm + _frames(1000, SILENCE))) == ["start", "end"]


def test_silero_starts_no_turn_in_silence():
    assert PauseDetector(500, silero()).feed(_frames(3000, SILENCE)) == []
