"""Short pips for the scanner's tuner: low at the low end, two octaves higher at the high end."""
from __future__ import annotations

import math
import time
from typing import Any

from ._spatial_synth import SAMPLE_RATE, _encode_wav_mono
from .spatial_beacon import acquire_synthizer_context, release_synthizer_context

MIDDLE_HZ = 600.0
PIP_SECONDS = 0.07
PIP_GAIN = 0.35


def pitch_bend(tuner: float) -> float:
    """0.5 at the low end, 1.0 in the middle, 2.0 at the high end."""
    return 2.0 ** (2.0 * max(0.0, min(1.0, tuner)) - 1.0)


def synth_pip() -> bytes:
    count = int(SAMPLE_RATE * PIP_SECONDS)
    return _encode_wav_mono([
        math.sin(math.tau * MIDDLE_HZ * i / SAMPLE_RATE) * math.sin(math.pi * i / count) for i in range(count)
    ])


class TunerTone:
    def __init__(self) -> None:
        self._sy: Any = None
        self._playing: list[tuple[float, Any]] = []
        self.error: str | None = None

    def _open(self) -> None:
        self._sy, self._ctx = acquire_synthizer_context()
        self._buffer = self._source = None
        try:
            self._buffer = self._sy.Buffer.from_encoded_data(synth_pip())
            self._source = self._sy.ScalarPannedSource(self._ctx, panning_scalar=0.0)
            self._source.gain.value = PIP_GAIN
        except Exception:
            self.close()
            raise

    def play(self, tuner: float) -> None:
        if self.error is not None:
            return
        try:
            if self._sy is None:
                self._open()
            self._release(time.monotonic())
            pip = self._sy.BufferGenerator(self._ctx)
            self._playing.append((time.monotonic() + PIP_SECONDS * 2 + 0.15, pip))
            pip.buffer.value = self._buffer
            pip.pitch_bend.value = pitch_bend(tuner)
            self._source.add_generator(pip)
        except Exception as error:
            self.error = type(error).__name__

    def _release(self, now: float) -> None:
        while self._playing and now >= self._playing[0][0]:
            _until, pip = self._playing.pop(0)
            try:
                self._source.remove_generator(pip)
            except Exception:
                pass
            pip.dec_ref()

    def close(self) -> None:
        if self._sy is None:
            return
        self._release(math.inf)
        for obj in (self._source, self._buffer):
            if obj is not None:
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        self._sy = None
        release_synthizer_context()
