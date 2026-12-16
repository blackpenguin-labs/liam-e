"""Find the owner's turns in the microphone stream: Silero VAD on the CPU, frame by frame.

Mistral's realtime API reports ``turn.start`` and ``turn.end`` itself; the documented events of an
own recognizer hold no pause detection, so the API runs it for self-hosted voice mode.

The browser's 24 kHz PCM is cut into 32 ms frames. Each is resampled to the 512 samples at 16 kHz
that Silero expects, while the recognizer gets the original audio. A turn starts after
``_ONSET_FRAMES`` speech frames in a row and includes the audio just before them, so its first word is
not cut off. It ends once ``silence_ms`` passed without speech. Between turns nothing is kept but that
short pre-roll. The model runs through ``pysilero-vad`` (MIT, with Silero's MIT-licensed weights) and
contacts nothing.
"""

import math
import sys
from array import array
from collections import deque
from collections.abc import Callable, Sequence
from operator import mul
from typing import Literal, NamedTuple

SAMPLE_RATE = 24_000
_FRAME_SAMPLES = 768  # 32 ms at 24 kHz, which is Silero's 512 samples at 16 kHz
FRAME_BYTES = _FRAME_SAMPLES * 2
FRAME_MS = 32
# Silero's usual thresholds: speech starts at 0.5 and a pause starts only below 0.35.
_SPEECH, _PAUSE = 0.5, 0.35
_ONSET_FRAMES = 3
_PRE_ROLL_FRAMES = 10  # 320 ms before the first speech frame

Probability = Callable[[Sequence[float]], float]


class TurnAudio(NamedTuple):
    kind: Literal["start", "audio", "end"]
    audio: bytes
    # Position in the session's audio.
    seconds: float


def silero() -> Probability:
    """A fresh detector with its own state; loading it blocks, so call it in a worker thread."""
    from pysilero_vad import SileroVoiceActivityDetector

    return SileroVoiceActivityDetector().process_samples


_TAPS = 24


def _kernel(center: float) -> list[float]:
    """Windowed-sinc low-pass at 7.2 kHz around ``center``, so nothing above 8 kHz folds back."""
    cutoff = 2 * 7_200 / SAMPLE_RATE
    weights = []
    for tap in range(_TAPS):
        offset = tap - center
        sinc = cutoff if offset == 0 else math.sin(math.pi * cutoff * offset) / (math.pi * offset)
        weights.append(sinc * (0.5 + 0.5 * math.cos(2 * math.pi * offset / (_TAPS + 2))))
    total = sum(weights)
    return [weight / total / 32768 for weight in weights]


class _To16k:
    """Streaming 3:2 resampling: every three samples at 24 kHz become two at 16 kHz."""

    _ON, _BETWEEN = _kernel(_TAPS / 2), _kernel(_TAPS / 2 + 0.5)

    def __init__(self) -> None:
        self._tail = [0] * _TAPS

    def frame(self, audio: bytes) -> list[float]:
        pcm = array("h", audio)
        if sys.byteorder == "big":
            pcm.byteswap()
        samples = self._tail + pcm.tolist()
        self._tail = samples[-_TAPS:]
        result = []
        for start in range(0, _FRAME_SAMPLES, 3):
            result.append(sum(map(mul, self._ON, samples[start:start + _TAPS])))
            result.append(sum(map(mul, self._BETWEEN, samples[start + 1:start + 1 + _TAPS])))
        return result


class PauseDetector:
    def __init__(self, silence_ms: int, probability: Probability) -> None:
        self._silence_frames = math.ceil(silence_ms / FRAME_MS)
        self._probability = probability
        self._resample = _To16k()
        self._rest = b""
        self._recent: deque[bytes] = deque(maxlen=_PRE_ROLL_FRAMES + _ONSET_FRAMES)
        self._frames = 0
        self._onset = 0
        self._quiet = 0
        self._speaking = False

    def _seconds(self) -> float:
        return round(self._frames * FRAME_MS / 1000, 3)

    def feed(self, audio: bytes) -> list[TurnAudio]:
        """What ``audio`` adds to the current turn, starts or ends; empty between turns."""
        data = self._rest + audio
        whole = len(data) - len(data) % FRAME_BYTES
        self._rest = data[whole:]
        found: list[TurnAudio] = []
        for offset in range(0, whole, FRAME_BYTES):
            found.extend(self._frame(data[offset:offset + FRAME_BYTES]))
        return found

    def finish(self) -> list[TurnAudio]:
        """End a turn that is still open when the audio ends."""
        if not self._speaking:
            return []
        self._speaking = False
        return [TurnAudio("end", b"", self._seconds())]

    def _frame(self, frame: bytes) -> list[TurnAudio]:
        probability = self._probability(self._resample.frame(frame))
        self._frames += 1
        if not self._speaking:
            self._recent.append(frame)
            self._onset = self._onset + 1 if probability >= _SPEECH else 0
            if self._onset < _ONSET_FRAMES:
                return []
            turn = b"".join(self._recent)
            self._recent.clear()
            self._speaking, self._onset, self._quiet = True, 0, 0
            return [TurnAudio("start", b"", self._seconds()), TurnAudio("audio", turn, self._seconds())]
        found = [TurnAudio("audio", frame, self._seconds())]
        if probability >= _SPEECH:
            self._quiet = 0
        elif self._quiet or probability < _PAUSE:
            # Once a pause has begun, only clear speech ends it.
            self._quiet += 1
        if self._quiet >= self._silence_frames:
            self._speaking = False
            found.append(TurnAudio("end", b"", self._seconds()))
        return found
