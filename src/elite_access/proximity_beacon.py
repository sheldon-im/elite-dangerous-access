"""Non-verbal rhythmic Synthizer proximity & spatial obstacle-evasion audio beacon.

Replaces repetitive mid-proximity ``PROX`` / ``IMPACT`` voice spam with distinct,
low-fatigue non-verbal rhythmic cues sharing the process-global Synthizer WASAPI
context from ``spatial_beacon``:

- **Spatial forward obstacle evasion** (when native ``CollisionWarning`` reports
  ``impact_state in (1, 2)`` with a 3D wall surface normal):
  - Plays the crisp double-tick ("띠링띠링") **panned toward the safe escape
    direction** (stereo left/right pan from ship-local escape right axis ``nr``,
    pitch up/down from escape vertical axis ``nu``, and distance-adaptive cadence).
  - Following the sound moves the double-tick to center and immediately silences
    it once the flight path clears the obstacle (``impact_state == 0``).
  - For head-on flat walls (``escape_direction_code == 'reverse'``), plays a
    distinct low descending double-thump (~260 -> 215 Hz, centered) so head-on
    blocking is never mistaken for centered evasion alignment.
- **Omnidirectional proximity fallback** (when no forward obstacle evasion vector
  is active):
  - Level 1 (``proximity_alarm_state == 1``, caution): gentle centered woodblock/
    sine tick (~440 Hz, period ~0.68 s).
  - Level 2 (``proximity_alarm_state >= 2`` or ``impact=True``, danger): urgent
    centered rounded double-tick (~690 Hz, period ~0.24 s).

Silences immediately when cleared, ``suppressed=True``, or ``enabled=False``,
and parks its worker thread with zero idle CPU usage.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable

from .spatial_beacon import (
    SAMPLE_RATE,
    _encode_wav_mono,
    acquire_synthizer_context,
    release_synthizer_context,
)


PROX_CAUTION_HZ = 440.0
PROX_DANGER_HZ = 690.0
PROX_REVERSE_HI_HZ = 265.0
PROX_REVERSE_LO_HZ = 210.0
PROX_CAUTION_PERIOD_S = 0.68
PROX_DANGER_PERIOD_S = 0.24
PROX_CAUTION_GAIN = 0.44
PROX_DANGER_GAIN = 0.58
PROX_REVERSE_GAIN = 0.60


def synth_proximity_caution_tick(
    *,
    freq_hz: float = PROX_CAUTION_HZ,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize a gentle ~440 Hz rounded woodblock/sine caution tick (mono 16-bit WAV)."""
    dur = 0.095
    n = max(1, int(sample_rate * dur))
    samples = [0.0] * n
    two_pi = 2.0 * math.pi
    att = max(1, int(0.006 * sample_rate))
    rel = max(1, int(0.025 * sample_rate))
    f0 = float(freq_hz)
    for i in range(n):
        t = i / sample_rate
        env = math.exp(-28.0 * t)
        if i < att:
            env *= 0.5 * (1.0 - math.cos(math.pi * i / att))
        elif i > n - rel:
            env *= 0.5 * (1.0 - math.cos(math.pi * (n - i) / rel))
        v = (
            0.88 * math.sin(two_pi * f0 * t)
            + 0.12 * math.exp(-48.0 * t) * math.sin(two_pi * (f0 * 2.0) * t)
        )
        samples[i] = v * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.58)


def synth_proximity_danger_tick(
    *,
    freq_hz: float = PROX_DANGER_HZ,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize an urgent ~690 Hz crisp rounded danger/evasion double-tick (mono 16-bit WAV)."""
    dur = 0.140
    n = max(1, int(sample_rate * dur))
    samples = [0.0] * n
    two_pi = 2.0 * math.pi
    f0 = float(freq_hz)
    pulses = (
        (0.000, 0.050, f0),
        (0.064, 0.062, f0 * 1.05),
    )
    for start_s, plen_s, pf in pulses:
        s0 = int(start_s * sample_rate)
        sn = max(1, int(plen_s * sample_rate))
        att = max(1, int(0.004 * sample_rate))
        rel = max(1, int(0.016 * sample_rate))
        for j in range(sn):
            idx = s0 + j
            if idx >= n:
                break
            t = j / sample_rate
            env = math.exp(-34.0 * t)
            if j < att:
                env *= 0.5 * (1.0 - math.cos(math.pi * j / att))
            elif j > sn - rel:
                env *= 0.5 * (1.0 - math.cos(math.pi * (sn - j) / rel))
            v = (
                0.82 * math.sin(two_pi * pf * t)
                + 0.16 * math.exp(-42.0 * t) * math.sin(two_pi * (pf * 2.0) * t)
            )
            samples[idx] += v * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.68)


def synth_proximity_reverse_tick(
    *,
    hi_hz: float = PROX_REVERSE_HI_HZ,
    lo_hz: float = PROX_REVERSE_LO_HZ,
    sample_rate: int = SAMPLE_RATE,
) -> bytes:
    """Synthesize a distinct low descending double-thump for head-on wall reverse/brake cues."""
    dur = 0.155
    n = max(1, int(sample_rate * dur))
    samples = [0.0] * n
    two_pi = 2.0 * math.pi
    pulses = (
        (0.000, 0.060, float(hi_hz)),
        (0.072, 0.072, float(lo_hz)),
    )
    for start_s, plen_s, pf in pulses:
        s0 = int(start_s * sample_rate)
        sn = max(1, int(plen_s * sample_rate))
        att = max(1, int(0.005 * sample_rate))
        rel = max(1, int(0.018 * sample_rate))
        for j in range(sn):
            idx = s0 + j
            if idx >= n:
                break
            t = j / sample_rate
            env = math.exp(-22.0 * t)
            if j < att:
                env *= 0.5 * (1.0 - math.cos(math.pi * j / att))
            elif j > sn - rel:
                env *= 0.5 * (1.0 - math.cos(math.pi * (sn - j) / rel))
            v = (
                0.80 * math.sin(two_pi * pf * t)
                + 0.20 * math.sin(two_pi * (pf * 1.5) * t)
            )
            samples[idx] += v * env
    return _encode_wav_mono(samples, sample_rate=sample_rate, peak_target=0.68)


def compute_evasion_audio_params(
    *,
    impact_state: int,
    escape_local_ruf: tuple[float, float, float] | None = None,
    escape_direction_code: str | None = None,
    distance_m: float | None = None,
) -> tuple[float, float, float, str] | None:
    """Map ship-local escape vector & distance into ``(pan, pitch_bend, period_s, cue_kind)``.

    Returns ``None`` when ``impact_state <= 0`` or no directional/reverse cue is available.
    - ``pan`` in ``[-1.0, +1.0]`` (negative = evade left, positive = evade right).
    - ``pitch_bend`` in ``[0.70, 1.42]`` (>1.0 = evade up, <1.0 = evade down).
    - ``period_s`` scales smoothly with obstacle distance (faster when closer).
    - ``cue_kind`` is ``'evade'`` (spatialized double-tick) or ``'reverse'`` (head-on low cue).
    """
    st = int(impact_state or 0)
    if st not in (1, 2):
        return None

    # Distance-adaptive cadence: urgent when close (< 15m), steadier when further away (80m+).
    has_dist = isinstance(distance_m, (int, float)) and math.isfinite(distance_m) and distance_m > 0.0
    if has_dist:
        d_clamped = max(10.0, min(90.0, float(distance_m)))
        frac = (d_clamped - 10.0) / 80.0
        if st >= 2:
            period_s = 0.16 + frac * 0.14  # 0.16s .. 0.30s
        else:
            period_s = 0.21 + frac * 0.21  # 0.21s .. 0.42s
    else:
        period_s = PROX_DANGER_PERIOD_S if st >= 2 else 0.34

    if escape_direction_code == 'reverse':
        return (0.0, 1.0, period_s, 'reverse')

    nr: float | None = None
    nu: float | None = None
    if (
        isinstance(escape_local_ruf, tuple)
        and len(escape_local_ruf) == 3
        and all(math.isfinite(x) for x in escape_local_ruf)
    ):
        r, u, f = escape_local_ruf
        nlen = math.sqrt(r * r + u * u + f * f)
        if nlen > 0.2:
            nr = r / nlen
            nu = u / nlen
    elif escape_direction_code in ('up', 'down', 'left', 'right', 'up_left', 'up_right', 'down_left', 'down_right'):
        nr = 0.75 if 'right' in escape_direction_code else (-0.75 if 'left' in escape_direction_code else 0.0)
        nu = 0.75 if 'up' in escape_direction_code else (-0.75 if 'down' in escape_direction_code else 0.0)

    if nr is None or nu is None:
        return None

    # Gentle 1.15x lateral gain makes moderate angles unmistakable in left/right ear while
    # smoothly converging to 0.0 (center) as the pilot steers toward the escape direction.
    pan = max(-1.0, min(1.0, nr * 1.15))
    pitch_bend = max(0.70, min(1.42, 2.0 ** (0.48 * nu)))
    return (pan, pitch_bend, period_s, 'evade')


def compute_star_evasion_audio_params(
    *,
    active: bool,
    escape_local_ruf: tuple[float, float, float] | None = None,
    escape_direction_code: str | None = None,
    urgency: int = 1,
    behind_safe: bool = False,
) -> tuple[float, float, float, str] | None:
    """Map 3D radar star-escape vector into ``(pan, pitch_bend, period_s, cue_kind)``.

    Returns ``None`` when inactive or once the star is already safely behind the ship
    (``behind_safe=True``) so silence immediately confirms safe outbound alignment.
    """
    if not active or behind_safe or escape_direction_code == 'forward_clear':
        return None
    urg = max(1, int(urgency or 1))
    period_s = 0.22 if urg >= 2 else 0.34
    params = compute_evasion_audio_params(
        impact_state=2 if urg >= 2 else 1,
        escape_local_ruf=escape_local_ruf,
        escape_direction_code=escape_direction_code,
        distance_m=None,
    )
    if params is None:
        return None
    pan, pitch_bend, _p, cue_kind = params
    return (pan, pitch_bend, period_s, cue_kind)


class SynthizerProximityBackend:
    """Stereo-panned Synthizer ScalarPannedSource backend sharing the global WASAPI Context."""

    def __init__(
        self,
        *,
        caution_wav: bytes,
        danger_wav: bytes,
        reverse_wav: bytes | None = None,
        _synthizer_factory: Callable[[], tuple[Any, Any]] | None = None,
        _clock: Callable[[], float] | None = None,
    ) -> None:
        self._clock = time.monotonic if _clock is None else _clock
        self._owns_global_context = _synthizer_factory is None
        if _synthizer_factory is not None:
            sy, ctx = _synthizer_factory()
        else:
            sy, ctx = acquire_synthizer_context()
        self._sy = sy
        self._ctx = ctx
        self._closed = False
        self._active_sources: list[tuple[float, Any, Any]] = []
        self._caution_buf = None
        self._danger_buf = None
        self._reverse_buf = None
        try:
            self._caution_buf = sy.Buffer.from_encoded_data(caution_wav)
            self._danger_buf = sy.Buffer.from_encoded_data(danger_wav)
            if reverse_wav is not None:
                self._reverse_buf = sy.Buffer.from_encoded_data(reverse_wav)
        except Exception:
            for obj in (self._caution_buf, self._danger_buf, self._reverse_buf):
                if obj is not None:
                    try:
                        obj.dec_ref()
                    except Exception:
                        pass
            if self._owns_global_context:
                release_synthizer_context()
            raise

    def _reap_expired(self) -> None:
        now = self._clock()
        keep: list[tuple[float, Any, Any]] = []
        for expire_at, src, gen in self._active_sources:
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
        self._active_sources = keep

    def play_tick(
        self,
        level: int,
        *,
        pan: float = 0.0,
        pitch_bend: float = 1.0,
        cue_kind: str | None = None,
    ) -> None:
        if self._closed or level <= 0:
            return
        self._reap_expired()
        if cue_kind == 'reverse' and self._reverse_buf is not None:
            buf = self._reverse_buf
            gain = PROX_REVERSE_GAIN
            ttl = 0.28
        else:
            is_danger = (cue_kind == 'evade') or (int(level) >= 2)
            buf = self._danger_buf if is_danger else self._caution_buf
            gain = PROX_DANGER_GAIN if is_danger else PROX_CAUTION_GAIN
            ttl = 0.26 if is_danger else 0.22
        clamped_pan = max(-1.0, min(1.0, float(pan))) if math.isfinite(pan) else 0.0
        clamped_pitch = max(0.60, min(1.55, float(pitch_bend))) if math.isfinite(pitch_bend) else 1.0
        src = self._sy.ScalarPannedSource(self._ctx, panning_scalar=clamped_pan)
        src.gain.value = gain
        gen = self._sy.BufferGenerator(self._ctx)
        gen.buffer.value = buf
        if abs(clamped_pitch - 1.0) > 1e-4 and hasattr(gen, 'pitch_bend'):
            gen.pitch_bend.value = clamped_pitch
        src.add_generator(gen)
        self._active_sources.append((self._clock() + ttl, src, gen))

    def silence(self) -> None:
        if not self._active_sources:
            return
        for _exp, src, gen in self._active_sources:
            try:
                src.gain.value = 0.0
            except Exception:
                pass
            try:
                src.remove_generator(gen)
            except Exception:
                pass
            for obj in (gen, src):
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        self._active_sources.clear()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.silence()
        for obj in (self._caution_buf, self._danger_buf, self._reverse_buf):
            if obj is not None:
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        self._caution_buf = None
        self._danger_buf = None
        self._reverse_buf = None
        if self._owns_global_context:
            release_synthizer_context()


class ProximityAudioBeacon:
    """Thread-safe non-verbal rhythmic proximity & spatial evasion tick beacon."""

    def __init__(
        self,
        enabled: bool = True,
        *,
        caution_period_s: float = PROX_CAUTION_PERIOD_S,
        danger_period_s: float = PROX_DANGER_PERIOD_S,
        backend_factory: Callable[..., Any] | None = None,
        _synthizer_factory: Callable[[], tuple[Any, Any]] | None = None,
        _clock: Callable[[], float] | None = None,
        lazy_init: bool | None = None,
        start_thread: bool | None = None,
    ) -> None:
        self._caution_period_s = max(0.05, float(caution_period_s))
        self._danger_period_s = max(0.05, float(danger_period_s))
        self._backend_factory = backend_factory
        self._synthizer_factory = _synthizer_factory
        self._clock = time.monotonic if _clock is None else _clock
        self._lazy_init = (
            (backend_factory is None and _synthizer_factory is None)
            if lazy_init is None
            else bool(lazy_init)
        )
        self._start_thread = (_clock is None) if start_thread is None else bool(start_thread)

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        # Lock order invariant: acquire _backend_lock BEFORE _lock, never _lock -> _backend_lock.
        self._backend_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._backend: Any = None
        self._backend_error: str | None = None
        self._closed = False
        self._caution_wav: bytes | None = None
        self._danger_wav: bytes | None = None
        self._reverse_wav: bytes | None = None

        self._enabled = bool(enabled)
        self._raw_level = 0
        self._impact = False
        self._suppressed = False
        self._effective_level = 0
        self._celestial_audio_mode = 'auto'

        # Spatial forward obstacle evasion overlay (takes priority over omnidirectional PROX).
        self._evasion_impact_state = 0
        self._evasion_pan = 0.0
        self._evasion_pitch_bend = 1.0
        self._evasion_period_s: float | None = None
        self._evasion_cue_kind: str | None = None

        # Spatial 3D radar star/celestial-body evasion overlay (priority 2 after obstacle evasion).
        self._star_evasion_urgency = 0
        self._star_evasion_pan = 0.0
        self._star_evasion_pitch_bend = 1.0
        self._star_evasion_period_s: float | None = None
        self._star_evasion_cue_kind: str | None = None

        self._last_tick_at: float | None = None
        self._tick_count = 0
        self._caution_tick_count = 0
        self._danger_tick_count = 0
        self._evasion_tick_count = 0
        self._star_evasion_tick_count = 0

    def _compute_effective_level_locked(self) -> int:
        if self._closed or not self._enabled or self._suppressed or self._backend_error is not None:
            return 0
        if self._evasion_cue_kind is not None and self._evasion_impact_state > 0:
            return 2
        if self._star_evasion_cue_kind is not None and self._star_evasion_urgency > 0:
            return 2 if self._star_evasion_urgency >= 2 else 1
        if self._impact or self._raw_level >= 2:
            return 2
        if self._raw_level == 1:
            return 1
        return 0

    def _current_period_locked(self, level: int) -> float:
        if self._evasion_cue_kind is not None and self._evasion_period_s is not None:
            return self._evasion_period_s
        if self._star_evasion_cue_kind is not None and self._star_evasion_period_s is not None:
            return self._star_evasion_period_s
        return self._danger_period_s if level >= 2 else self._caution_period_s

    def _ensure_backend(self) -> bool:
        """Initialize WAV buffers and backend under _backend_lock (never holding _lock)."""
        with self._lock:
            if self._closed or self._backend_error is not None:
                return False
            if self._backend is not None:
                return True
            caution_wav = self._caution_wav
            danger_wav = self._danger_wav
            reverse_wav = self._reverse_wav
            backend_factory = self._backend_factory
            sy_factory = self._synthizer_factory
        try:
            if caution_wav is None:
                caution_wav = synth_proximity_caution_tick()
            if danger_wav is None:
                danger_wav = synth_proximity_danger_tick()
            if reverse_wav is None:
                reverse_wav = synth_proximity_reverse_tick()
            if backend_factory is not None:
                try:
                    backend = backend_factory(
                        caution_wav=caution_wav,
                        danger_wav=danger_wav,
                        reverse_wav=reverse_wav,
                    )
                except TypeError:
                    backend = backend_factory(caution_wav=caution_wav, danger_wav=danger_wav)
            else:
                backend = SynthizerProximityBackend(
                    caution_wav=caution_wav,
                    danger_wav=danger_wav,
                    reverse_wav=reverse_wav,
                    _synthizer_factory=sy_factory,
                    _clock=self._clock,
                )
        except Exception as exc:
            with self._cond:
                self._backend_error = type(exc).__name__
                self._effective_level = 0
                self._cond.notify_all()
            return False
        discard = False
        with self._lock:
            self._caution_wav = caution_wav
            self._danger_wav = danger_wav
            self._reverse_wav = reverse_wav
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
        if not self._start_thread:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._audio_loop,
            name='elite-proximity-beacon',
            daemon=True,
        )
        self._thread.start()

    def _should_tick_locked(self) -> bool:
        return not self._closed and not self._stop.is_set() and self._effective_level > 0

    def _silence_backend_now(self) -> None:
        with self._backend_lock:
            with self._lock:
                backend = self._backend if (self._effective_level == 0 and not self._closed) else None
            if backend is not None:
                try:
                    backend.silence()
                except Exception:
                    pass

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        want = bool(enabled)
        need_silence = False
        need_sync_init = False
        with self._cond:
            if self._closed:
                return
            self._enabled = want
            prev_eff = self._effective_level
            new_eff = self._compute_effective_level_locked()
            self._effective_level = new_eff
            if new_eff == 0:
                self._last_tick_at = None
                need_silence = True
            else:
                if new_eff > prev_eff:
                    self._last_tick_at = None
                need_sync_init = (not self._lazy_init) and (self._backend is None)
                self._ensure_thread_locked()
            self._cond.notify_all()
        if need_silence:
            self._silence_backend_now()
        elif need_sync_init:
            with self._backend_lock:
                self._ensure_backend()

    def toggle(self) -> bool:
        with self._lock:
            want = not self._enabled
        self.set_enabled(want)
        return self.enabled

    def update_proximity(
        self,
        level: int,
        *,
        impact: bool = False,
        suppressed: bool = False,
    ) -> None:
        """Update live proximity level (0=clear, 1=caution, 2=danger) and impact/suppression flags."""
        norm_level = max(0, int(level or 0))
        norm_impact = bool(impact)
        norm_suppressed = bool(suppressed)
        need_silence = False
        need_sync_init = False
        with self._cond:
            if self._closed:
                return
            prev_eff = self._effective_level
            self._raw_level = norm_level
            self._impact = norm_impact
            self._suppressed = norm_suppressed
            if norm_suppressed:
                self._evasion_impact_state = 0
                self._evasion_cue_kind = None
                self._evasion_period_s = None
                self._evasion_pan = 0.0
                self._evasion_pitch_bend = 1.0
                self._star_evasion_urgency = 0
                self._star_evasion_cue_kind = None
                self._star_evasion_period_s = None
                self._star_evasion_pan = 0.0
                self._star_evasion_pitch_bend = 1.0
            new_eff = self._compute_effective_level_locked()
            self._effective_level = new_eff
            if new_eff == 0:
                self._last_tick_at = None
                need_silence = (prev_eff > 0) or (self._backend is not None)
            else:
                if new_eff > prev_eff:
                    self._last_tick_at = None
                need_sync_init = (not self._lazy_init) and (self._backend is None)
                self._ensure_thread_locked()
            self._cond.notify_all()
        if need_silence:
            self._silence_backend_now()
        elif need_sync_init:
            with self._backend_lock:
                self._ensure_backend()

    def update_obstacle_evasion(
        self,
        *,
        impact_state: int,
        escape_local_ruf: tuple[float, float, float] | None = None,
        escape_direction_code: str | None = None,
        distance_m: float | None = None,
        suppressed: bool = False,
    ) -> bool:
        """Update spatial evasion guidance from native CollisionWarning.

        Returns True when spatial evasion audio is actively driving ticks.
        """
        params = None if suppressed else compute_evasion_audio_params(
            impact_state=impact_state,
            escape_local_ruf=escape_local_ruf,
            escape_direction_code=escape_direction_code,
            distance_m=distance_m,
        )
        need_silence = False
        need_sync_init = False
        evasion_live = False
        with self._cond:
            if self._closed:
                return False
            prev_eff = self._effective_level
            prev_ev_state = self._evasion_impact_state
            if suppressed:
                self._suppressed = True
            elif params is not None:
                self._suppressed = False
            if params is None:
                self._evasion_impact_state = 0
                self._evasion_pan = 0.0
                self._evasion_pitch_bend = 1.0
                self._evasion_period_s = None
                self._evasion_cue_kind = None
            else:
                pan, pitch_bend, period_s, cue_kind = params
                self._evasion_impact_state = int(impact_state)
                self._evasion_pan = pan
                self._evasion_pitch_bend = pitch_bend
                self._evasion_period_s = period_s
                self._evasion_cue_kind = cue_kind

            new_eff = self._compute_effective_level_locked()
            self._effective_level = new_eff
            evasion_live = bool(
                new_eff > 0
                and self._evasion_cue_kind is not None
                and self._backend_error is None
            )
            if new_eff == 0:
                self._last_tick_at = None
                need_silence = (prev_eff > 0) or (self._backend is not None)
            else:
                if new_eff > prev_eff or self._evasion_impact_state > prev_ev_state:
                    self._last_tick_at = None
                need_sync_init = (not self._lazy_init) and (self._backend is None)
                self._ensure_thread_locked()
            self._cond.notify_all()
        if need_silence:
            self._silence_backend_now()
        elif need_sync_init:
            with self._backend_lock:
                self._ensure_backend()
        return evasion_live

    def set_celestial_audio_mode(self, mode: str) -> str:
        """Configure celestial audio mode ('off' | 'emergency_only' | 'auto')."""
        norm = mode.strip().casefold() if isinstance(mode, str) else 'auto'
        if norm not in ('off', 'emergency_only', 'auto'):
            norm = 'auto'
        need_silence = False
        with self._cond:
            self._celestial_audio_mode = norm
            if norm == 'off' or (norm == 'emergency_only' and self._star_evasion_urgency < 2):
                self._star_evasion_urgency = 0
                self._star_evasion_pan = 0.0
                self._star_evasion_pitch_bend = 1.0
                self._star_evasion_cue_kind = None
                self._star_evasion_period_s = None
                prev_eff = self._effective_level
                self._effective_level = self._compute_effective_level_locked()
                if self._effective_level == 0:
                    self._last_tick_at = None
                    need_silence = prev_eff > 0
            self._cond.notify_all()
        if need_silence:
            self._silence_backend_now()
        return norm

    def update_celestial_decision(self, decision: Any, *, suppressed: bool = False) -> bool:
        """Drive celestial evasion audio strictly from a ``SafetyDecision``."""
        if decision is None or suppressed or not bool(getattr(decision, 'audio_cue_active', False)):
            return self.update_star_evasion(active=False, behind_safe=True, suppressed=suppressed)
        lvl = int(getattr(decision, 'audio_level', 1) or 1)
        pan = float(getattr(decision, 'audio_pan', 0.0) or 0.0)
        pitch = float(getattr(decision, 'audio_pitch_bend', 1.0) or 1.0)
        period_s = 0.22 if lvl >= 2 else 0.34
        need_silence = False
        need_sync_init = False
        star_live = False
        with self._cond:
            if self._closed:
                return False
            prev_eff = self._effective_level
            prev_urg = self._star_evasion_urgency
            if self._celestial_audio_mode == 'off' or (self._celestial_audio_mode == 'emergency_only' and lvl < 2):
                self._star_evasion_urgency = 0
                self._star_evasion_pan = 0.0
                self._star_evasion_pitch_bend = 1.0
                self._star_evasion_period_s = None
                self._star_evasion_cue_kind = None
            else:
                self._suppressed = False
                self._star_evasion_urgency = max(1, lvl)
                self._star_evasion_pan = max(-1.0, min(1.0, pan)) if math.isfinite(pan) else 0.0
                self._star_evasion_pitch_bend = max(0.70, min(1.42, pitch)) if math.isfinite(pitch) else 1.0
                self._star_evasion_period_s = period_s
                self._star_evasion_cue_kind = 'evade'
            new_eff = self._compute_effective_level_locked()
            self._effective_level = new_eff
            star_live = bool(
                new_eff > 0
                and self._evasion_cue_kind is None
                and self._star_evasion_cue_kind is not None
                and self._backend_error is None
            )
            if new_eff == 0:
                self._last_tick_at = None
                need_silence = (prev_eff > 0) or (self._backend is not None)
            else:
                if new_eff > prev_eff or self._star_evasion_urgency > prev_urg:
                    self._last_tick_at = None
                need_sync_init = (not self._lazy_init) and (self._backend is None)
                self._ensure_thread_locked()
            self._cond.notify_all()
        if need_silence:
            self._silence_backend_now()
        elif need_sync_init:
            with self._backend_lock:
                self._ensure_backend()
        return star_live

    def update_star_evasion(
        self,
        *,
        active: bool,
        escape_local_ruf: tuple[float, float, float] | None = None,
        escape_direction_code: str | None = None,
        urgency: int = 1,
        behind_safe: bool = False,
        suppressed: bool = False,
    ) -> bool:
        """Update spatial star/celestial-body escape guidance from 3D radar spheres.

        Steers the pilot away from the star until ``behind_safe=True`` silences the turn cue.
        Returns True when star evasion audio is actively driving ticks.
        """
        params = None if suppressed else compute_star_evasion_audio_params(
            active=active,
            escape_local_ruf=escape_local_ruf,
            escape_direction_code=escape_direction_code,
            urgency=urgency,
            behind_safe=behind_safe,
        )
        need_silence = False
        need_sync_init = False
        star_live = False
        with self._cond:
            if self._closed:
                return False
            prev_eff = self._effective_level
            prev_urg = self._star_evasion_urgency
            mode_blocks = (
                self._celestial_audio_mode == 'off'
                or (self._celestial_audio_mode == 'emergency_only' and int(urgency or 1) < 2)
            )
            eff_params = None if mode_blocks else params
            if suppressed:
                self._suppressed = True
            elif eff_params is not None:
                self._suppressed = False
            if eff_params is None:
                self._star_evasion_urgency = 0
                self._star_evasion_pan = 0.0
                self._star_evasion_pitch_bend = 1.0
                self._star_evasion_period_s = None
                self._star_evasion_cue_kind = None
            else:
                pan, pitch_bend, period_s, cue_kind = eff_params
                self._star_evasion_urgency = max(1, int(urgency or 1))
                self._star_evasion_pan = pan
                self._star_evasion_pitch_bend = pitch_bend
                self._star_evasion_period_s = period_s
                self._star_evasion_cue_kind = cue_kind

            new_eff = self._compute_effective_level_locked()
            self._effective_level = new_eff
            star_live = bool(
                new_eff > 0
                and self._evasion_cue_kind is None
                and self._star_evasion_cue_kind is not None
                and self._backend_error is None
            )
            if new_eff == 0:
                self._last_tick_at = None
                need_silence = (prev_eff > 0) or (self._backend is not None)
            else:
                if new_eff > prev_eff or self._star_evasion_urgency > prev_urg:
                    self._last_tick_at = None
                need_sync_init = (not self._lazy_init) and (self._backend is None)
                self._ensure_thread_locked()
            self._cond.notify_all()
        if need_silence:
            self._silence_backend_now()
        elif need_sync_init:
            with self._backend_lock:
                self._ensure_backend()
        return star_live

    def step_once(self) -> bool:
        """Evaluate tick schedule once and emit a tick if due. Returns True when a tick fired."""
        with self._backend_lock:
            with self._lock:
                level = self._effective_level
                if self._closed or self._backend_error is not None:
                    return False
                if level <= 0:
                    backend = self._backend
                    need_init = False
                else:
                    backend = self._backend
                    need_init = backend is None

            if level <= 0:
                if backend is not None:
                    try:
                        backend.silence()
                    except Exception:
                        pass
                return False

            if need_init and not self._ensure_backend():
                return False

            now = self._clock()
            fire_level = 0
            fire_pan = 0.0
            fire_pitch = 1.0
            fire_cue: str | None = None
            with self._lock:
                backend = self._backend
                if backend is None or self._closed or self._effective_level <= 0:
                    return False
                cur_level = self._effective_level
                period = self._current_period_locked(cur_level)
                due = (
                    self._last_tick_at is None
                    or (now - self._last_tick_at) >= period - 1e-6
                    or now < self._last_tick_at
                )
                if due:
                    fire_level = cur_level
                    if self._evasion_cue_kind is not None:
                        fire_cue = self._evasion_cue_kind
                        fire_pan = self._evasion_pan
                        fire_pitch = self._evasion_pitch_bend
                        self._evasion_tick_count += 1
                    elif self._star_evasion_cue_kind is not None:
                        fire_cue = self._star_evasion_cue_kind
                        fire_pan = self._star_evasion_pan
                        fire_pitch = self._star_evasion_pitch_bend
                        self._star_evasion_tick_count += 1
                    self._last_tick_at = now
                    self._tick_count += 1
                    if cur_level >= 2:
                        self._danger_tick_count += 1
                    else:
                        self._caution_tick_count += 1

            if fire_level > 0:
                try:
                    if fire_cue is not None:
                        try:
                            backend.play_tick(
                                fire_level,
                                pan=fire_pan,
                                pitch_bend=fire_pitch,
                                cue_kind=fire_cue,
                            )
                        except TypeError:
                            backend.play_tick(fire_level)
                    else:
                        backend.play_tick(fire_level)
                    return True
                except Exception as exc:
                    with self._cond:
                        self._backend_error = type(exc).__name__
                        self._effective_level = 0
                        self._cond.notify_all()
                    return False
            return False

    def _audio_loop(self) -> None:
        while True:
            with self._cond:
                while not self._stop.is_set() and not self._should_tick_locked():
                    self._cond.wait()
                if self._stop.is_set():
                    return
            self.step_once()
            with self._cond:
                if self._stop.is_set():
                    return
                if not self._should_tick_locked():
                    continue
                period = self._current_period_locked(self._effective_level)
                if self._last_tick_at is None:
                    wait_s = 0.01
                else:
                    elapsed = self._clock() - self._last_tick_at
                    wait_s = max(0.01, min(period, period - elapsed))
                self._cond.wait(wait_s)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                'enabled': self._enabled,
                'level': self._effective_level,
                'raw_level': self._raw_level,
                'impact': self._impact,
                'suppressed': self._suppressed,
                'active': self._effective_level > 0,
                'evasion_active': self._effective_level > 0 and self._evasion_cue_kind is not None,
                'evasion_cue': self._evasion_cue_kind,
                'evasion_pan': round(self._evasion_pan, 3),
                'evasion_pitch_bend': round(self._evasion_pitch_bend, 3),
                'evasion_period_s': round(self._evasion_period_s, 3) if self._evasion_period_s is not None else None,
                'star_evasion_active': self._effective_level > 0 and self._evasion_cue_kind is None and self._star_evasion_cue_kind is not None,
                'star_evasion_pan': round(self._star_evasion_pan, 3),
                'star_evasion_pitch_bend': round(self._star_evasion_pitch_bend, 3),
                'tick_count': self._tick_count,
                'caution_tick_count': self._caution_tick_count,
                'danger_tick_count': self._danger_tick_count,
                'evasion_tick_count': self._evasion_tick_count,
                'star_evasion_tick_count': self._star_evasion_tick_count,
                'backend_ready': self._backend is not None,
                'backend_error': self._backend_error,
            }

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._enabled = False
            self._effective_level = 0
            self._evasion_impact_state = 0
            self._evasion_cue_kind = None
            self._evasion_period_s = None
            self._star_evasion_urgency = 0
            self._star_evasion_cue_kind = None
            self._star_evasion_period_s = None
            self._last_tick_at = None
            self._stop.set()
            self._cond.notify_all()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(1.0)
        with self._backend_lock:
            with self._lock:
                backend = self._backend
                self._backend = None
            if backend is not None:
                try:
                    backend.close()
                except Exception:
                    pass
