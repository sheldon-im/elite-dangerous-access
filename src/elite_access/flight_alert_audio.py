"""Non-interruptible Synthizer audio chimes for time-critical Supercruise deceleration cues.

Delivers short, unmistakable descending chimes alongside NVDA speech for the
7-second Supercruise deceleration prompt and overspeed warning so active
steering or throttle keypresses cannot silently cancel the warning.

Shares the process-global Synthizer WASAPI Context from ``spatial_beacon`` so
the persisted launcher audio volume scales these chimes automatically.
Strictly silences when docked, landed, outside Supercruise, inside a panel,
inside the ``/`` dashboard, or when the game window is not foregrounded.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable

from .spatial_beacon import (
    DEFAULT_RADIUS,
    SAMPLE_RATE,
    _encode_wav_mono,
    acquire_synthizer_context,
    release_synthizer_context,
)


SC_DECEL_SEVEN_GAIN = 0.78
SC_OVERSPEED_GAIN = 0.82
DEFAULT_CUE_COOLDOWN_S = 1.5
VALID_ALERT_CUES: tuple[str, ...] = ('sc_decel_seven', 'sc_decel_overspeed')


def synth_sc_decel_seven_chime(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a distinct descending 3-note chime (A5 -> F#5 -> D5, ~0.42s)."""
    dur = 0.42
    n = max(1, int(sample_rate * dur))
    samples = [0.0] * n
    two_pi = 2.0 * math.pi
    notes = (
        (0.000, 880.00, 0.140),
        (0.115, 739.99, 0.140),
        (0.230, 587.33, 0.190),
    )
    for start_t, f0, ndur in notes:
        s0 = int(start_t * sample_rate)
        sn = max(1, int(ndur * sample_rate))
        att = max(1, int(0.008 * sample_rate))
        rel = max(1, int(0.045 * sample_rate))
        for j in range(sn):
            idx = s0 + j
            if idx >= n:
                break
            t = j / sample_rate
            env = math.exp(-7.5 * t)
            if j < att:
                env *= 0.5 * (1.0 - math.cos(math.pi * j / att))
            elif j > sn - rel:
                env *= 0.5 * (1.0 - math.cos(math.pi * (sn - j) / rel))
            v = (
                0.86 * math.sin(two_pi * f0 * t)
                + 0.14 * math.exp(-14.0 * t) * math.sin(two_pi * (f0 * 2.0) * t)
            )
            samples[idx] += v * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.72)


def synth_sc_overspeed_chime(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a short urgent descending double-pulse (Bb5 -> Eb5, ~0.34s)."""
    dur = 0.34
    n = max(1, int(sample_rate * dur))
    samples = [0.0] * n
    two_pi = 2.0 * math.pi
    pulses = (
        (0.000, 932.33, 0.068),
        (0.074, 622.25, 0.074),
        (0.176, 932.33, 0.068),
        (0.250, 622.25, 0.082),
    )
    for start_t, f0, ndur in pulses:
        s0 = int(start_t * sample_rate)
        sn = max(1, int(ndur * sample_rate))
        att = max(1, int(0.005 * sample_rate))
        rel = max(1, int(0.022 * sample_rate))
        for j in range(sn):
            idx = s0 + j
            if idx >= n:
                break
            t = j / sample_rate
            env = math.exp(-11.0 * t)
            if j < att:
                env *= 0.5 * (1.0 - math.cos(math.pi * j / att))
            elif j > sn - rel:
                env *= 0.5 * (1.0 - math.cos(math.pi * (sn - j) / rel))
            v = (
                0.82 * math.sin(two_pi * f0 * t)
                + 0.18 * math.exp(-18.0 * t) * math.sin(two_pi * (f0 * 2.0) * t)
            )
            samples[idx] += v * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.76)


class SynthizerFlightAlertBackend:
    """Real-time Synthizer one-shot backend sharing the process-global WASAPI Context."""

    def __init__(self, *, seven_wav: bytes, overspeed_wav: bytes) -> None:
        sy, ctx = acquire_synthizer_context()
        self._sy = sy
        self._ctx = ctx
        self._closed = False
        self._active: list[tuple[float, Any, Any]] = []
        self._buffers: dict[str, Any] = {}
        try:
            self._buffers['sc_decel_seven'] = sy.Buffer.from_encoded_data(seven_wav)
            self._buffers['sc_decel_overspeed'] = sy.Buffer.from_encoded_data(overspeed_wav)
        except Exception:
            for buf in self._buffers.values():
                try:
                    buf.dec_ref()
                except Exception:
                    pass
            self._buffers.clear()
            release_synthizer_context()
            raise

    def _reap(self) -> None:
        now = time.monotonic()
        keep: list[tuple[float, Any, Any]] = []
        for expire_at, src, gen in self._active:
            if now >= expire_at:
                try:
                    src.remove_generator(gen)
                except Exception:
                    pass
                for obj in (gen, src):
                    try:
                        obj.dec_ref()
                    except Exception:
                        pass
            else:
                keep.append((expire_at, src, gen))
        self._active = keep

    def play(self, kind: str) -> None:
        if self._closed:
            return
        buf = self._buffers.get(kind)
        if buf is None:
            return
        self._reap()
        src = self._sy.Source3D(self._ctx, self._sy.PannerStrategy.HRTF)
        src.position.value = (0.0, DEFAULT_RADIUS, 0.0)
        src.gain.value = SC_OVERSPEED_GAIN if kind == 'sc_decel_overspeed' else SC_DECEL_SEVEN_GAIN
        gen = self._sy.BufferGenerator(self._ctx)
        gen.buffer.value = buf
        src.add_generator(gen)
        ttl = 0.55 if kind == 'sc_decel_overspeed' else 0.65
        self._active.append((time.monotonic() + ttl, src, gen))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for _exp, src, gen in self._active:
            try:
                src.remove_generator(gen)
            except Exception:
                pass
            for obj in (gen, src):
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        self._active.clear()
        for buf in self._buffers.values():
            try:
                buf.dec_ref()
            except Exception:
                pass
        self._buffers.clear()
        release_synthizer_context()


def _default_backend_factory() -> SynthizerFlightAlertBackend:
    return SynthizerFlightAlertBackend(
        seven_wav=synth_sc_decel_seven_chime(),
        overspeed_wav=synth_sc_overspeed_chime(),
    )


class FlightAlertAudio:
    """Lazy, fail-safe controller for non-interruptible Supercruise deceleration chimes."""

    def __init__(
        self,
        *,
        backend_factory: Callable[[], Any] | None = None,
        cooldown_s: float = DEFAULT_CUE_COOLDOWN_S,
    ) -> None:
        self._lock = threading.Lock()
        self._backend_factory = backend_factory or _default_backend_factory
        self._cooldown_s = max(0.0, float(cooldown_s))
        self._backend: Any = None
        self._backend_error: str | None = None
        self._closed = False
        self._last_played_mono: dict[str, float] = {}

    @staticmethod
    def context_allows(
        *,
        in_game: bool,
        supercruise: bool,
        docked: bool,
        landed: bool,
        gui_focus: int | None,
        dashboard_open: bool,
        foreground: bool,
    ) -> bool:
        """Allow alert chimes strictly during active foreground Supercruise cockpit flight."""
        return bool(
            in_game
            and supercruise
            and not docked
            and not landed
            and gui_focus in (None, 0)
            and not dashboard_open
            and foreground
        )

    def play_cue(self, kind: str, *, allowed: bool, now_mono: float | None = None) -> bool:
        if not allowed or kind not in VALID_ALERT_CUES:
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            if self._closed or self._backend_error is not None:
                return False
            prev = self._last_played_mono.get(kind)
            if prev is not None and (now - prev) < self._cooldown_s:
                return False
            if self._backend is None:
                try:
                    self._backend = self._backend_factory()
                except Exception as exc:
                    self._backend_error = f'{type(exc).__name__}: {exc}'
                    return False
            try:
                self._backend.play(kind)
            except Exception as exc:
                self._backend_error = f'{type(exc).__name__}: {exc}'
                return False
            self._last_played_mono[kind] = now
            return True

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            backend = self._backend
            self._backend = None
        if backend is not None:
            try:
                backend.close()
            except Exception:
                pass
