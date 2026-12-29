"""Soft pure-sine simple stereo-panning artificial horizon audio beacon.

User-selected UX (2026-11-29 KST):
- 1A Guidance panning: sound pans toward the roll direction needed to return to level
  (banked right -> roll left -> panned left; banked left -> roll right -> panned right).
  In the inverted zone (|roll| > 90 deg), full-strength panning points along the shortest
  roll back to upright while a gentle 4.2 Hz sine tremolo unmistakably signals inversion.
- Pitch-to-pitch: smooth frequency bend of a pure 330 Hz sine wave (higher when nose
  above target pitch, lower when nose below target pitch).
- 2A Level fadeout + confirmation chime: when both roll and pitch settle within +-3 deg
  (hysteresis exit > 5 deg), plays a soft two-tone chime once and fades smoothly to silence
  so level flight causes zero listening fatigue.
- Uses Synthizer ScalarPannedSource (simple stereo L/R panner) and shares ref-counted
  process-global Synthizer initialization with SpatialCompassBeacon.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable

from ._beacon_math import (
    DEFAULT_AUDIO_TICK_S,
    exp_smoothing_alpha,
    resolve_inverted_roll_sign,
    roll_guidance_pan_ramp,
    semitone_pitch_bend,
)
from .spatial_beacon import (
    SAMPLE_RATE,
    _encode_wav_mono,
    acquire_synthizer_context,
    release_synthizer_context,
)

_UNSET = object()

HORIZON_BASE_HZ = 330
LEVEL_ENTER_DEG = 3.0
LEVEL_EXIT_DEG = 5.0
INVERTED_DEG = 90.0
HORIZON_MAX_GAIN = 0.36
HORIZON_CHIME_GAIN = 0.58
STALE_TIMEOUT_NS = 2_500_000_000
INVERTED_TREMOLO_HZ = 4.2

# Frame-rate-independent exponential smoothing time constants (matched to 60 Hz feel).
_TAU_HORIZON_GAIN_ATTACK_S = 0.051
_TAU_HORIZON_GAIN_DECAY_S = 0.067
_TAU_HORIZON_PAN_S = 0.051
_TAU_HORIZON_PITCH_S = 0.061


def synth_soft_sine_tone(
    base_hz: int = HORIZON_BASE_HZ,
    *,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize a seamless 1.0s pure soft sine wave (exact integer cycle, zero click)."""
    n = sample_rate
    two_pi_f = 2.0 * math.pi * float(base_hz)
    samples = [math.sin(two_pi_f * (i / sample_rate)) for i in range(n)]
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.68)


def synth_level_chime(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a soft pure-sine two-note level confirmation chime (E5 -> B5)."""
    dur = 0.28
    n = int(sample_rate * dur)
    samples = [0.0] * n
    two_pi = 2.0 * math.pi
    notes = ((0.00, 0.13, 659.25), (0.10, 0.17, 987.77))
    for start_s, length_s, freq in notes:
        i0 = int(start_s * sample_rate)
        sn = int(length_s * sample_rate)
        att = max(1, int(0.014 * sample_rate))
        rel = max(1, int(0.060 * sample_rate))
        for j in range(sn):
            idx = i0 + j
            if idx >= n:
                break
            t = j / sample_rate
            env = 1.0
            if j < att:
                env = 0.5 * (1.0 - math.cos(math.pi * j / att))
            elif j > sn - rel:
                env = 0.5 * (1.0 - math.cos(math.pi * (sn - j) / rel))
            samples[idx] += math.sin(two_pi * freq * t) * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.72)


def synth_terrain_ready_chime(*, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Synthesize a warm pure-sine rising triad chime (C5 -> E5 -> G5) for suitable landing terrain."""
    dur = 0.34
    n = int(sample_rate * dur)
    samples = [0.0] * n
    two_pi = 2.0 * math.pi
    notes = ((0.00, 0.12, 523.25), (0.09, 0.12, 659.25), (0.18, 0.16, 783.99))
    for start_s, length_s, freq in notes:
        i0 = int(start_s * sample_rate)
        sn = int(length_s * sample_rate)
        att = max(1, int(0.012 * sample_rate))
        rel = max(1, int(0.055 * sample_rate))
        for j in range(sn):
            idx = i0 + j
            if idx >= n:
                break
            t = j / sample_rate
            env = 1.0
            if j < att:
                env = 0.5 * (1.0 - math.cos(math.pi * j / att))
            elif j > sn - rel:
                env = 0.5 * (1.0 - math.cos(math.pi * (sn - j) / rel))
            samples[idx] += math.sin(two_pi * freq * t) * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.72)


def compute_roll_guidance_pan(
    roll_deg: float | None,
    *,
    level_enter_deg: float = LEVEL_ENTER_DEG,
    committed_inverted_pan_sign: float | None = None,
) -> float:
    """Map ship roll angle (-180..+180] to 1A guidance stereo pan (-1.0 left .. +1.0 right).

    Positive roll_deg means the ship is banked right (right wing down), so the pilot
    must roll LEFT to return to level -> pan LEFT (< 0.0).
    Negative roll_deg means banked left -> pilot must roll RIGHT -> pan RIGHT (> 0.0).
    Across the inverted hemisphere (|roll| >= 90 deg), keeps full-strength pan (1.0)
    toward the shortest roll back to upright so 180 deg never collapses to center.
    Uses a continuous C0 ramp from ``level_enter_deg`` to avoid a step snap.
    """
    return roll_guidance_pan_ramp(
        roll_deg,
        level_enter_deg=level_enter_deg,
        committed_inverted_pan_sign=committed_inverted_pan_sign,
    )


def compute_pitch_guidance_bend(
    pitch_deg: float | None,
    *,
    target_pitch_deg: float = 0.0,
    pitch_band: tuple[float, float] | None = None,
) -> float:
    """Map pitch error (-90..+90 deg) to symmetric logarithmic semitone pitch_bend (+-7 st)."""
    if pitch_deg is None or isinstance(pitch_deg, bool) or not math.isfinite(pitch_deg):
        return 1.0
    p = float(pitch_deg)
    if pitch_band is not None:
        lo, hi = float(pitch_band[0]), float(pitch_band[1])
        if lo <= p <= hi:
            err = 0.0
        elif p < lo:
            err = p - lo
        else:
            err = p - hi
    else:
        err = p - float(target_pitch_deg)
    return semitone_pitch_bend(
        err,
        max_deg=90.0,
        max_semitones=7.0,
        exponent=0.72,
        deadzone_deg=0.75,
        min_bend=0.65,
        max_bend=1.52,
    )


class SynthizerHorizonBackend:
    """Real-time Synthizer ScalarPannedSource (simple stereo pan) backend for horizon audio."""

    def __init__(self, *, sine_wav: bytes, chime_wav: bytes, terrain_wav: bytes | None = None) -> None:
        sy, ctx = acquire_synthizer_context()
        self._sy = sy
        self._ctx = ctx
        self._closed = False
        self._chime_sources: list[tuple[float, Any, Any]] = []
        self._sine_buf = None
        self._chime_buf = None
        self._terrain_buf = None
        self._src = None
        self._gen = None
        try:
            self._sine_buf = sy.Buffer.from_encoded_data(sine_wav)
            self._chime_buf = sy.Buffer.from_encoded_data(chime_wav)
            self._terrain_buf = sy.Buffer.from_encoded_data(terrain_wav) if terrain_wav else None

            self._src = sy.ScalarPannedSource(self._ctx, panning_scalar=0.0)
            self._src.gain.value = 0.0
            self._gen = sy.BufferGenerator(self._ctx)
            self._gen.buffer.value = self._sine_buf
            self._gen.looping.value = True
            self._src.add_generator(self._gen)
        except Exception:
            for obj in (self._gen, self._src, self._sine_buf, self._chime_buf, self._terrain_buf):
                if obj is not None:
                    try:
                        obj.dec_ref()
                    except Exception:
                        pass
            release_synthizer_context()
            raise

    def _reap_chimes(self) -> None:
        now = time.monotonic()
        keep = []
        for expire_at, src, gen in self._chime_sources:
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
        self._chime_sources = keep

    def set_tone(self, pan: float, gain: float, pitch_bend: float) -> None:
        if self._closed:
            return
        self._reap_chimes()
        self._src.panning_scalar.value = max(-1.0, min(1.0, float(pan)))
        self._src.gain.value = max(0.0, min(1.0, float(gain)))
        self._gen.pitch_bend.value = max(0.55, min(1.65, float(pitch_bend)))

    def play_level_chime(self) -> None:
        if self._closed:
            return
        self._reap_chimes()
        src = self._sy.ScalarPannedSource(self._ctx, panning_scalar=0.0)
        src.gain.value = HORIZON_CHIME_GAIN
        gen = self._sy.BufferGenerator(self._ctx)
        gen.buffer.value = self._chime_buf
        src.add_generator(gen)
        self._chime_sources.append((time.monotonic() + 0.55, src, gen))

    def play_terrain_ready_chime(self) -> None:
        if self._closed or self._terrain_buf is None:
            return
        self._reap_chimes()
        src = self._sy.ScalarPannedSource(self._ctx, panning_scalar=0.0)
        src.gain.value = HORIZON_CHIME_GAIN
        gen = self._sy.BufferGenerator(self._ctx)
        gen.buffer.value = self._terrain_buf
        src.add_generator(gen)
        self._chime_sources.append((time.monotonic() + 0.60, src, gen))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for _exp, src, gen in self._chime_sources:
            try:
                src.remove_generator(gen)
            except Exception:
                pass
            for obj in (gen, src):
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        self._chime_sources.clear()
        try:
            self._src.gain.value = 0.0
            self._src.remove_generator(self._gen)
        except Exception:
            pass
        for obj in (self._gen, self._src, self._sine_buf, self._chime_buf, self._terrain_buf):
            if obj is not None:
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        release_synthizer_context()


class HorizonAudioBeacon:
    """Thread-safe soft-sine simple-panning artificial horizon beacon with 60 Hz smoothing."""

    def __init__(
        self,
        *,
        backend_factory: Callable[..., Any] | None = None,
        level_enter_deg: float = LEVEL_ENTER_DEG,
        level_exit_deg: float = LEVEL_EXIT_DEG,
        lazy_init: bool | None = None,
    ) -> None:
        self._backend_factory = backend_factory
        self._lazy_init = (backend_factory is None) if lazy_init is None else bool(lazy_init)
        self._level_enter_deg = float(level_enter_deg)
        self._level_exit_deg = float(level_exit_deg)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        # Lock order invariant: acquire _backend_lock BEFORE _lock, never _lock -> _backend_lock.
        self._backend_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._backend: Any = None
        self._backend_error: str | None = None
        self._closed = False
        self._sine_wav: bytes | None = None
        self._chime_wav: bytes | None = None
        self._terrain_wav: bytes | None = None

        self._enabled = False
        self._docked = False
        self._landed = False
        self._suspended = False
        self._gui_focus: int | None = 0
        self._dashboard_open = False
        self._foreground = True

        self._orbital_active = False
        self._pitch_deg: float | None = None
        self._roll_deg: float | None = None
        self._target_pitch_deg = 0.0
        self._pitch_band: tuple[float, float] | None = None
        self._inverted_pan_sign: float | None = None
        self._last_sample_ns: int | None = None
        self._has_been_tilted = False
        self._is_level = False
        self._pending_chime = False
        self._pending_terrain_chime = False
        self._phase_t0 = time.monotonic()

        self._cur_pan = 0.0
        self._cur_gain = 0.0
        self._cur_pitch = 1.0
        self._chime_count = 0
        self._terrain_chime_count = 0

    def _ensure_backend(self) -> bool:
        with self._lock:
            if self._closed or self._backend_error is not None:
                return False
            if self._backend is not None:
                return True
            sine_wav = self._sine_wav
            chime_wav = self._chime_wav
            terrain_wav = self._terrain_wav
            factory = self._backend_factory
        try:
            if sine_wav is None:
                sine_wav = synth_soft_sine_tone()
            if chime_wav is None:
                chime_wav = synth_level_chime()
            if terrain_wav is None:
                terrain_wav = synth_terrain_ready_chime()
            if factory is not None:
                try:
                    backend = factory(sine_wav=sine_wav, chime_wav=chime_wav, terrain_wav=terrain_wav)
                except TypeError:
                    backend = factory(sine_wav=sine_wav, chime_wav=chime_wav)
            else:
                backend = SynthizerHorizonBackend(sine_wav=sine_wav, chime_wav=chime_wav, terrain_wav=terrain_wav)
        except Exception as exc:
            with self._cond:
                self._backend_error = type(exc).__name__
                self._enabled = False
                self._cur_gain = 0.0
                self._pending_chime = False
                self._pending_terrain_chime = False
                self._cond.notify_all()
            return False
        discard = False
        with self._lock:
            self._sine_wav = sine_wav
            self._chime_wav = chime_wav
            self._terrain_wav = terrain_wav
            if self._closed:
                discard = True
            else:
                self._backend = backend
        if discard:
            try:
                backend.close()
            except Exception:
                pass
            return False
        return True

    def _ensure_thread_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._audio_loop, name='elite-horizon-beacon', daemon=True)
        self._thread.start()

    def _should_tick_locked(self) -> bool:
        if self._closed or self._stop.is_set() or self._backend_error is not None:
            return False
        if self._cur_gain > 0.0 or self._pending_chime or self._pending_terrain_chime:
            return True
        return self._enabled and self._orbital_active and self._context_allows_locked()

    def _context_allows_locked(self) -> bool:
        return (
            not self._docked
            and not self._landed
            and not self._suspended
            and not self._dashboard_open
            and self._foreground
            and self._gui_focus in (None, 0)
        )

    def _pitch_error_deg_locked(self, pitch_deg: float | None) -> float:
        if pitch_deg is None or not math.isfinite(pitch_deg):
            return 0.0
        p = float(pitch_deg)
        if self._pitch_band is not None:
            lo, hi = self._pitch_band
            if lo <= p <= hi:
                return 0.0
            return abs(p - lo) if p < lo else abs(p - hi)
        return abs(p - self._target_pitch_deg)

    def _reevaluate_level_locked(self) -> None:
        pitch_err = self._pitch_error_deg_locked(self._pitch_deg)
        roll_err = abs(self._roll_deg) if self._roll_deg is not None else 0.0
        if self._is_level:
            if roll_err > self._level_exit_deg or pitch_err > self._level_exit_deg:
                self._is_level = False
                self._has_been_tilted = True
        else:
            if roll_err > self._level_enter_deg or pitch_err > self._level_enter_deg:
                self._has_been_tilted = True
            elif roll_err <= self._level_enter_deg and pitch_err <= self._level_enter_deg:
                self._is_level = True
                if self._has_been_tilted and self._enabled and self._context_allows_locked():
                    self._pending_chime = True

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> bool:
        want = bool(enabled)
        if not want:
            with self._cond:
                self._enabled = False
                self._pending_chime = False
                self._inverted_pan_sign = None
                self._cond.notify_all()
            return False
        with self._lock:
            if self._closed or self._backend_error is not None:
                return False
            need_sync_init = (not self._lazy_init) and (self._backend is None)
        if need_sync_init:
            with self._backend_lock:
                if not self._ensure_backend():
                    return False
        with self._cond:
            if self._closed or self._backend_error is not None:
                return False
            self._enabled = True
            self._ensure_thread_locked()
            self._cond.notify_all()
            return True

    def toggle(self) -> bool:
        with self._lock:
            cur = self._enabled
        return self.set_enabled(not cur)

    def set_pitch_guidance(
        self,
        target_pitch_deg: float = 0.0,
        *,
        band_min_deg: float | None = None,
        band_max_deg: float | None = None,
    ) -> None:
        """Set target pitch or optional safe pitch band (e.g. Glide corridor) and re-evaluate level."""
        clamped = max(-60.0, min(60.0, float(target_pitch_deg)))
        band: tuple[float, float] | None = None
        if (
            band_min_deg is not None
            and band_max_deg is not None
            and not isinstance(band_min_deg, bool)
            and not isinstance(band_max_deg, bool)
            and math.isfinite(float(band_min_deg))
            and math.isfinite(float(band_max_deg))
        ):
            b0 = max(-80.0, min(80.0, float(band_min_deg)))
            b1 = max(-80.0, min(80.0, float(band_max_deg)))
            band = (min(b0, b1), max(b0, b1))
        with self._cond:
            if clamped != self._target_pitch_deg or band != self._pitch_band:
                self._target_pitch_deg = clamped
                self._pitch_band = band
                if self._orbital_active:
                    self._reevaluate_level_locked()
                self._cond.notify_all()

    def set_target_pitch(self, target_pitch_deg: float = 0.0) -> None:
        self.set_pitch_guidance(target_pitch_deg, band_min_deg=None, band_max_deg=None)

    def update_context(
        self,
        *,
        docked: bool | None = None,
        landed: bool | None = None,
        suspended: bool | None = None,
        gui_focus: Any = _UNSET,
        dashboard_open: bool | None = None,
        foreground: bool | None = None,
    ) -> None:
        with self._cond:
            prev = (
                self._docked,
                self._landed,
                self._suspended,
                self._gui_focus,
                self._dashboard_open,
                self._foreground,
            )
            if docked is not None:
                self._docked = bool(docked)
            if landed is not None:
                self._landed = bool(landed)
            if suspended is not None:
                self._suspended = bool(suspended)
            if gui_focus is not _UNSET:
                self._gui_focus = gui_focus
            if dashboard_open is not None:
                self._dashboard_open = bool(dashboard_open)
            if foreground is not None:
                self._foreground = bool(foreground)
            changed = (
                self._docked,
                self._landed,
                self._suspended,
                self._gui_focus,
                self._dashboard_open,
                self._foreground,
            ) != prev
            if not self._context_allows_locked():
                self._inverted_pan_sign = None
                if self._pending_chime or self._pending_terrain_chime:
                    self._pending_chime = False
                    self._pending_terrain_chime = False
                    changed = True
            if changed:
                self._cond.notify_all()

    def notify_terrain_ready(self) -> None:
        """Play a distinct warm triad chime when flat suitable landing terrain appears below."""
        with self._cond:
            if self._closed or self._backend_error is not None or not self._context_allows_locked():
                return
            self._pending_terrain_chime = True
            self._ensure_thread_locked()
            self._cond.notify_all()

    def update_orbital(self, snapshot: Any | None, *, now_ns: int | None = None) -> None:
        ts = time.monotonic_ns() if now_ns is None else int(now_ns)
        with self._cond:
            if snapshot is None or not getattr(snapshot, 'active', False):
                self._orbital_active = False
                self._pitch_deg = None
                self._roll_deg = None
                self._inverted_pan_sign = None
                self._is_level = False
                self._has_been_tilted = False
                self._pending_chime = False
                self._cond.notify_all()
                return

            pitch = getattr(snapshot, 'pitch_deg', None)
            roll = getattr(snapshot, 'roll_deg', None)
            if pitch is None and roll is None:
                self._orbital_active = False
                self._inverted_pan_sign = None
                self._cond.notify_all()
                return

            self._orbital_active = True
            self._pitch_deg = float(pitch) if pitch is not None else None
            self._roll_deg = float(roll) if roll is not None else None
            self._last_sample_ns = ts
            self._inverted_pan_sign = resolve_inverted_roll_sign(self._roll_deg, self._inverted_pan_sign)
            self._reevaluate_level_locked()
            if self._enabled and self._context_allows_locked():
                self._ensure_thread_locked()
            self._cond.notify_all()

    def _compute_targets_locked(self, now_ns: int) -> tuple[float, float, float, bool]:
        """Compute ``(target_pan, target_gain, target_pitch_bend, fire_chime)``."""
        fresh = (
            self._last_sample_ns is not None
            and 0 <= (now_ns - self._last_sample_ns) <= STALE_TIMEOUT_NS
        )
        can_sound = self._enabled and self._orbital_active and fresh and self._context_allows_locked()
        if not can_sound:
            self._pending_chime = False
            return self._cur_pan, 0.0, self._cur_pitch, False

        fire_chime = False
        if self._pending_chime:
            self._pending_chime = False
            fire_chime = True

        pan = compute_roll_guidance_pan(
            self._roll_deg,
            level_enter_deg=self._level_enter_deg,
            committed_inverted_pan_sign=self._inverted_pan_sign,
        )
        pitch_bend = compute_pitch_guidance_bend(
            self._pitch_deg,
            target_pitch_deg=self._target_pitch_deg,
            pitch_band=self._pitch_band,
        )

        if self._is_level:
            return 0.0, 0.0, 1.0, fire_chime

        gain = HORIZON_MAX_GAIN
        if self._roll_deg is not None and abs(self._roll_deg) > INVERTED_DEG:
            # Soft breathing sine tremolo unmistakably distinguishes inverted from upright.
            elapsed = time.monotonic() - self._phase_t0
            mod = 0.22 + 0.78 * (0.5 * (1.0 + math.sin(2.0 * math.pi * INVERTED_TREMOLO_HZ * elapsed)))
            gain *= mod
        return pan, gain, pitch_bend, fire_chime

    def step_once(self, *, now_ns: int | None = None, dt_s: float | None = None) -> None:
        ts = time.monotonic_ns() if now_ns is None else int(now_ns)
        dt = DEFAULT_AUDIO_TICK_S if dt_s is None else float(dt_s)
        with self._backend_lock:
            with self._lock:
                need_init = (
                    self._backend is None
                    and self._backend_error is None
                    and not self._closed
                    and self._context_allows_locked()
                    and (self._pending_terrain_chime or (self._enabled and self._orbital_active))
                )
            if need_init:
                self._ensure_backend()
            with self._lock:
                backend = self._backend
                if backend is None or self._closed or self._backend_error is not None:
                    return
                t_pan, t_gain, t_pitch, fire_chime = self._compute_targets_locked(ts)
                fire_terrain = False
                if self._pending_terrain_chime and self._context_allows_locked():
                    self._pending_terrain_chime = False
                    fire_terrain = True
                else:
                    self._pending_terrain_chime = False
                if t_gain == 0.0 and self._cur_gain < 0.01:
                    self._cur_gain = 0.0
                else:
                    gain_tau = _TAU_HORIZON_GAIN_ATTACK_S if t_gain > self._cur_gain else _TAU_HORIZON_GAIN_DECAY_S
                    g_alpha = exp_smoothing_alpha(dt, gain_tau)
                    self._cur_gain += (t_gain - self._cur_gain) * g_alpha
                pan_alpha = exp_smoothing_alpha(dt, _TAU_HORIZON_PAN_S)
                pitch_alpha = exp_smoothing_alpha(dt, _TAU_HORIZON_PITCH_S)
                self._cur_pan += (t_pan - self._cur_pan) * pan_alpha
                self._cur_pitch += (t_pitch - self._cur_pitch) * pitch_alpha
                pan_out = self._cur_pan
                gain_out = self._cur_gain
                pitch_out = self._cur_pitch
                if fire_chime:
                    self._chime_count += 1
                if fire_terrain:
                    self._terrain_chime_count += 1
            try:
                backend.set_tone(pan_out, gain_out, pitch_out)
                if fire_chime:
                    backend.play_level_chime()
                if fire_terrain:
                    fn = getattr(backend, 'play_terrain_ready_chime', None)
                    if callable(fn):
                        fn()
            except Exception as exc:
                with self._cond:
                    self._backend_error = type(exc).__name__
                    self._enabled = False
                    self._cur_gain = 0.0
                    self._pending_chime = False
                    self._pending_terrain_chime = False
                    self._cond.notify_all()

    def _audio_loop(self) -> None:
        last_tick_mono: float | None = None
        while not self._stop.is_set():
            was_parked = False
            with self._cond:
                while not self._stop.is_set() and not self._should_tick_locked():
                    was_parked = True
                    self._cond.wait(timeout=0.5)
                if self._stop.is_set():
                    break
            now_mono = time.monotonic()
            if was_parked or last_tick_mono is None:
                dt_s = DEFAULT_AUDIO_TICK_S
            else:
                dt_s = now_mono - last_tick_mono
            last_tick_mono = now_mono
            self.step_once(dt_s=dt_s)
            self._stop.wait(DEFAULT_AUDIO_TICK_S)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                'enabled': self._enabled,
                'suspended': self._suspended,
                'orbital_active': self._orbital_active,
                'is_level': self._is_level,
                'inverted': bool(self._roll_deg is not None and abs(self._roll_deg) > INVERTED_DEG),
                'pitch_deg': self._pitch_deg,
                'roll_deg': self._roll_deg,
                'target_pitch_deg': self._target_pitch_deg,
                'pitch_band': self._pitch_band,
                'pan': round(self._cur_pan, 3),
                'gain': round(self._cur_gain, 3),
                'chime_count': self._chime_count,
                'terrain_chime_count': self._terrain_chime_count,
                'backend_error': self._backend_error,
            }

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._enabled = False
            self._orbital_active = False
            self._inverted_pan_sign = None
            self._pending_chime = False
            self._pending_terrain_chime = False
            self._stop.set()
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.6)
        with self._backend_lock:
            with self._lock:
                backend = self._backend
                self._backend = None
            if backend is not None:
                try:
                    backend.close()
                except Exception:
                    pass
