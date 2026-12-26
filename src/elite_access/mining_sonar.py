"""3D HRTF audio asteroid guidance sonar for Laser Mining (reusing planetary flight cues).

Reuses the planetary surface flight audio vocabulary on the shared Synthizer WASAPI context:
- Primary unprospected asteroid aiming on ``Source3D`` (``PannerStrategy.HRTF``):
  330 Hz soft pure sine wave (``synth_soft_sine_tone``) with near-center angle enhancement,
  elevation pitch bend (above -> higher, below -> lower), and rear-hemisphere pulse
  (``REAR_PULSE_PERIOD_S`` / ``REAR_PITCH_SCALE``). Entering the forward aim cone
  (``<= 11.0 deg``, exit hysteresis ``> 15.0 deg``) plays ``synth_level_chime`` once and
  fades the 330 Hz guide tone to silence; entering optimal laser-mining surface range
  (``180..450 m``, exit ``< 150 m`` or ``> 500 m``) plays ``synth_terrain_ready_chime`` once.
- Up to 3 nearby forward-cone unprospected rocks (``<= 2500 m``): low-gain 3D HRTF periodic
  pings (``synth_proximity_caution_tick``, 1.10..2.40 s cadence).
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Callable, Collection, Sequence

from native.universe.models import ReferenceFrame, RingAsteroidView

from ._spatial_synth import _enhance_near_center_vector
from .horizon_beacon import (
    HORIZON_BASE_HZ,
    synth_level_chime,
    synth_soft_sine_tone,
    synth_terrain_ready_chime,
)
from .mining_sonar_math import (
    AIM_CHIME_GAIN,
    AIM_CONE_ENTER_DEG,
    AIM_CONE_EXIT_DEG,
    MAX_SECONDARY_RANGE_M,
    MAX_SECONDARY_ROCKS,
    MAX_SONAR_RANGE_M,
    OPTIMAL_RANGE_MAX_ENTER_M,
    OPTIMAL_RANGE_MAX_EXIT_M,
    OPTIMAL_RANGE_MIN_ENTER_M,
    OPTIMAL_RANGE_MIN_EXIT_M,
    PRIMARY_TONE_MAX_GAIN,
    RANGE_CHIME_COOLDOWN_S,
    RANGE_CHIME_GAIN,
    SECONDARY_CONE_DEG,
    SECONDARY_PING_MAX_GAIN,
    SECONDARY_PING_MAX_PERIOD_S,
    SECONDARY_PING_MIN_GAIN,
    SECONDARY_PING_MIN_PERIOD_S,
    STALE_TIMEOUT_NS,
    STICKY_SWITCH_MARGIN_M,
    STICKY_SWITCH_RATIO,
    MiningSonarSelection,
    ProjectedAsteroid,
    compute_asteroid_aim_pan,
    compute_asteroid_aim_pitch,
    compute_secondary_ping_params,
    is_aimed_at_asteroid,
    is_in_optimal_mining_range,
    project_ring_asteroids,
    select_sonar_targets,
)
from .proximity_beacon import synth_proximity_caution_tick
from .spatial_beacon import (
    DEFAULT_RADIUS,
    REAR_PITCH_SCALE,
    REAR_PULSE_ON_S,
    REAR_PULSE_PERIOD_S,
    acquire_synthizer_context,
    release_synthizer_context,
)

_UNSET = object()

__all__ = [
    'AIM_CHIME_GAIN',
    'AIM_CONE_ENTER_DEG',
    'AIM_CONE_EXIT_DEG',
    'MAX_SECONDARY_RANGE_M',
    'MAX_SECONDARY_ROCKS',
    'MAX_SONAR_RANGE_M',
    'MiningSonarEngine',
    'MiningSonarSelection',
    'OPTIMAL_RANGE_MAX_ENTER_M',
    'OPTIMAL_RANGE_MAX_EXIT_M',
    'OPTIMAL_RANGE_MIN_ENTER_M',
    'OPTIMAL_RANGE_MIN_EXIT_M',
    'PRIMARY_TONE_MAX_GAIN',
    'ProjectedAsteroid',
    'RANGE_CHIME_COOLDOWN_S',
    'RANGE_CHIME_GAIN',
    'SECONDARY_CONE_DEG',
    'SECONDARY_PING_MAX_GAIN',
    'SECONDARY_PING_MAX_PERIOD_S',
    'SECONDARY_PING_MIN_GAIN',
    'SECONDARY_PING_MIN_PERIOD_S',
    'STALE_TIMEOUT_NS',
    'STICKY_SWITCH_MARGIN_M',
    'STICKY_SWITCH_RATIO',
    'SynthizerMiningSonarBackend',
    'compute_asteroid_aim_pan',
    'compute_asteroid_aim_pitch',
    'compute_secondary_ping_params',
    'is_aimed_at_asteroid',
    'is_in_optimal_mining_range',
    'project_ring_asteroids',
    'select_sonar_targets',
]


class SynthizerMiningSonarBackend:
    """Synthizer backend reusing HorizonAudioBeacon + gentle 3D HRTF ping buffers."""

    def __init__(
        self,
        *,
        sine_wav: bytes,
        aim_chime_wav: bytes,
        range_chime_wav: bytes,
        ping_wav: bytes,
    ) -> None:
        sy, ctx = acquire_synthizer_context()
        self._sy = sy
        self._ctx = ctx
        self._closed = False
        self._oneshots: list[tuple[float, Any, Any]] = []
        self._sine_buf = None
        self._aim_chime_buf = None
        self._range_chime_buf = None
        self._ping_buf = None
        self._primary_src = None
        self._primary_gen = None
        try:
            self._sine_buf = sy.Buffer.from_encoded_data(sine_wav)
            self._aim_chime_buf = sy.Buffer.from_encoded_data(aim_chime_wav)
            self._range_chime_buf = sy.Buffer.from_encoded_data(range_chime_wav)
            self._ping_buf = sy.Buffer.from_encoded_data(ping_wav)

            self._primary_src = sy.Source3D(self._ctx, sy.PannerStrategy.HRTF)
            if hasattr(sy, 'DistanceModel') and hasattr(self._primary_src, 'distance_model'):
                self._primary_src.distance_model.value = sy.DistanceModel.NONE
            self._primary_src.position.value = (0.0, DEFAULT_RADIUS, 0.0)
            self._primary_src.gain.value = 0.0
            self._primary_gen = sy.BufferGenerator(self._ctx)
            self._primary_gen.buffer.value = self._sine_buf
            self._primary_gen.looping.value = True
            self._primary_src.add_generator(self._primary_gen)
        except Exception:
            self.close()
            raise

    def _reap_oneshots(self) -> None:
        now = time.monotonic()
        keep = []
        for expire_at, src, gen in self._oneshots:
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
        self._oneshots = keep

    def set_primary_3d(self, unit_vec: tuple[float, float, float], gain: float, pitch_bend: float) -> None:
        if self._closed or self._primary_src is None or self._primary_gen is None:
            return
        self._reap_oneshots()
        self._primary_src.position.value = (
            float(unit_vec[0]) * DEFAULT_RADIUS,
            float(unit_vec[1]) * DEFAULT_RADIUS,
            float(unit_vec[2]) * DEFAULT_RADIUS,
        )
        self._primary_src.gain.value = max(0.0, min(1.0, float(gain)))
        self._primary_gen.pitch_bend.value = max(0.55, min(1.65, float(pitch_bend)))

    def play_aim_chime(self) -> None:
        if self._closed or self._aim_chime_buf is None:
            return
        self._reap_oneshots()
        src = self._sy.ScalarPannedSource(self._ctx, panning_scalar=0.0)
        src.gain.value = AIM_CHIME_GAIN
        gen = self._sy.BufferGenerator(self._ctx)
        gen.buffer.value = self._aim_chime_buf
        src.add_generator(gen)
        self._oneshots.append((time.monotonic() + 0.55, src, gen))

    def play_range_chime(self) -> None:
        if self._closed or self._range_chime_buf is None:
            return
        self._reap_oneshots()
        src = self._sy.ScalarPannedSource(self._ctx, panning_scalar=0.0)
        src.gain.value = RANGE_CHIME_GAIN
        gen = self._sy.BufferGenerator(self._ctx)
        gen.buffer.value = self._range_chime_buf
        src.add_generator(gen)
        self._oneshots.append((time.monotonic() + 0.60, src, gen))

    def play_secondary_ping(self, unit_vec: tuple[float, float, float], gain: float, pitch_bend: float) -> None:
        if self._closed or self._ping_buf is None:
            return
        self._reap_oneshots()
        src = self._sy.Source3D(self._ctx, self._sy.PannerStrategy.HRTF)
        if hasattr(self._sy, 'DistanceModel') and hasattr(src, 'distance_model'):
            src.distance_model.value = self._sy.DistanceModel.NONE
        src.position.value = (
            float(unit_vec[0]) * DEFAULT_RADIUS,
            float(unit_vec[1]) * DEFAULT_RADIUS,
            float(unit_vec[2]) * DEFAULT_RADIUS,
        )
        src.gain.value = max(0.0, min(1.0, float(gain)))
        gen = self._sy.BufferGenerator(self._ctx)
        gen.buffer.value = self._ping_buf
        gen.pitch_bend.value = max(0.65, min(1.35, float(pitch_bend)))
        src.add_generator(gen)
        self._oneshots.append((time.monotonic() + 0.30, src, gen))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for _exp, src, gen in self._oneshots:
            try:
                src.remove_generator(gen)
            except Exception:
                pass
            for obj in (gen, src):
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        self._oneshots.clear()
        if self._primary_src is not None:
            try:
                self._primary_src.gain.value = 0.0
                if self._primary_gen is not None:
                    self._primary_src.remove_generator(self._primary_gen)
            except Exception:
                pass
        for obj in (
            self._primary_gen,
            self._primary_src,
            self._sine_buf,
            self._aim_chime_buf,
            self._range_chime_buf,
            self._ping_buf,
        ):
            if obj is not None:
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        release_synthizer_context()


class MiningSonarEngine:
    """Thread-safe 3D asteroid guidance sonar with 20 Hz reprojection and 60 Hz smoothing."""

    def __init__(
        self,
        *,
        backend_factory: Callable[..., Any] | None = None,
        lazy_init: bool | None = None,
        clock: Callable[[], float] = time.monotonic,
        clock_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._backend_factory = backend_factory
        self._lazy_init = (backend_factory is None) if lazy_init is None else bool(lazy_init)
        self._clock = clock
        self._clock_ns = clock_ns
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        # Lock order invariant: acquire _backend_lock BEFORE _lock, never _lock -> _backend_lock.
        self._backend_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._backend: Any = None
        self._backend_error: str | None = None
        self._closed = False
        self._wavs: dict[str, bytes] | None = None

        self._enabled = False
        self._in_ring = False
        self._arbiter_allows = False
        self._docked = False
        self._landed = False
        self._supercruise = False
        self._glide_mode = False
        self._interdicted = False
        self._docking_computer = False
        self._gui_focus: int | None = 0
        self._dashboard_open = False
        self._foreground = True

        self._asteroids: tuple[RingAsteroidView, ...] = ()
        self._ref_frame: ReferenceFrame | None = None
        self._excluded_ids: frozenset[tuple[int, int]] = frozenset()
        self._active_mining_id: tuple[int, int] | None = None
        self._last_sample_ns: int | None = None

        self._sticky_primary_id: tuple[int, int] | None = None
        self._selection = MiningSonarSelection()
        self._is_aimed = False
        self._has_been_off_axis = False
        self._in_optimal_range = False
        self._last_range_chime_mono = -999.0
        self._pending_aim_chime = False
        self._pending_range_chime = False
        self._secondary_next_ping: dict[tuple[int, int], float] = {}
        self._phase_t0 = clock()

        self._cur_vec: tuple[float, float, float] = (0.0, 1.0, 0.0)
        self._has_cur_vec = False
        self._cur_gain = 0.0
        self._cur_pitch = 1.0
        self._aim_chime_count = 0
        self._range_chime_count = 0
        self._secondary_ping_count = 0

    def _ensure_backend(self) -> bool:
        with self._lock:
            if self._closed or self._backend_error is not None:
                return False
            if self._backend is not None:
                return True
            wavs = self._wavs
            factory = self._backend_factory
        try:
            if wavs is None:
                wavs = {
                    'sine_wav': synth_soft_sine_tone(HORIZON_BASE_HZ),
                    'aim_chime_wav': synth_level_chime(),
                    'range_chime_wav': synth_terrain_ready_chime(),
                    'ping_wav': synth_proximity_caution_tick(),
                }
            backend = factory(**wavs) if factory is not None else SynthizerMiningSonarBackend(**wavs)
        except Exception as exc:
            with self._cond:
                self._backend_error = type(exc).__name__
                self._enabled = False
                self._cur_gain = 0.0
                self._pending_aim_chime = False
                self._pending_range_chime = False
                self._cond.notify_all()
            return False
        discard = False
        with self._lock:
            self._wavs = wavs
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
        self._thread = threading.Thread(target=self._audio_loop, name='elite-mining-sonar', daemon=True)
        self._thread.start()

    def _context_allows_locked(self) -> bool:
        return (
            self._enabled
            and self._in_ring
            and self._arbiter_allows
            and not self._docked
            and not self._landed
            and not self._supercruise
            and not self._glide_mode
            and not self._interdicted
            and not self._docking_computer
            and not self._dashboard_open
            and self._foreground
            and self._gui_focus in (None, 0)
        )

    def _should_tick_locked(self) -> bool:
        if self._closed or self._stop.is_set() or self._backend_error is not None:
            return False
        if self._cur_gain > 0.0 or self._pending_aim_chime or self._pending_range_chime:
            return True
        return self._context_allows_locked() and self._selection.primary is not None

    def _clear_tracking_latches_locked(self) -> None:
        self._sticky_primary_id = None
        self._selection = MiningSonarSelection()
        self._is_aimed = False
        self._has_been_off_axis = False
        self._in_optimal_range = False
        self._pending_aim_chime = False
        self._pending_range_chime = False
        self._has_cur_vec = False
        self._secondary_next_ping.clear()

    def _recompute_selection_locked(self, *, now_mono: float) -> None:
        if not self._in_ring or not self._asteroids:
            self._clear_tracking_latches_locked()
            return
        projected = project_ring_asteroids(
            self._asteroids,
            ref_frame=self._ref_frame,
            excluded_persist_ids=self._excluded_ids,
            active_mining_persist_id=self._active_mining_id,
        )
        sel = select_sonar_targets(projected, sticky_persist_id=self._sticky_primary_id)
        prev_pid = self._sticky_primary_id
        self._selection = sel
        primary = sel.primary
        if primary is None:
            self._clear_tracking_latches_locked()
            return

        switched = prev_pid is not None and prev_pid != primary.persist_id
        self._sticky_primary_id = primary.persist_id
        if switched or prev_pid is None:
            self._is_aimed = False
            self._has_been_off_axis = False
            self._in_optimal_range = False

        now_aimed = is_aimed_at_asteroid(primary.off_axis_deg, in_front=primary.in_front, was_aimed=self._is_aimed)
        if not now_aimed:
            self._has_been_off_axis = True
            self._is_aimed = False
        elif not self._is_aimed:
            self._is_aimed = True
            if self._has_been_off_axis and self._context_allows_locked():
                self._pending_aim_chime = True
            self._has_been_off_axis = False

        now_range = is_in_optimal_mining_range(primary.surface_m, was_in_range=self._in_optimal_range)
        if now_range and not self._in_optimal_range:
            self._in_optimal_range = True
            if self._context_allows_locked() and (now_mono - self._last_range_chime_mono) >= RANGE_CHIME_COOLDOWN_S:
                self._last_range_chime_mono = now_mono
                self._pending_range_chime = True
        elif not now_range:
            self._in_optimal_range = False

        active_sec_ids = {r.persist_id for r in sel.secondary}
        for stale_id in [k for k in self._secondary_next_ping if k not in active_sec_ids]:
            del self._secondary_next_ping[stale_id]

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> bool:
        want = bool(enabled)
        if not want:
            with self._cond:
                self._enabled = False
                self._pending_aim_chime = False
                self._pending_range_chime = False
                self._is_aimed = False
                self._has_been_off_axis = False
                self._in_optimal_range = False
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
            self._recompute_selection_locked(now_mono=self._clock())
            self._cond.notify_all()
            return True

    def toggle(self) -> bool:
        with self._lock:
            cur = self._enabled
        return self.set_enabled(not cur)

    def update_context(
        self,
        *,
        in_ring: bool | None = None,
        arbiter_allows: bool | None = None,
        docked: bool | None = None,
        landed: bool | None = None,
        supercruise: bool | None = None,
        glide_mode: bool | None = None,
        interdicted: bool | None = None,
        docking_computer: bool | None = None,
        gui_focus: Any = _UNSET,
        dashboard_open: bool | None = None,
        foreground: bool | None = None,
    ) -> None:
        with self._cond:
            prev_ring = self._in_ring
            if in_ring is not None:
                self._in_ring = bool(in_ring)
            if arbiter_allows is not None:
                self._arbiter_allows = bool(arbiter_allows)
            if docked is not None:
                self._docked = bool(docked)
            if landed is not None:
                self._landed = bool(landed)
            if supercruise is not None:
                self._supercruise = bool(supercruise)
            if glide_mode is not None:
                self._glide_mode = bool(glide_mode)
            if interdicted is not None:
                self._interdicted = bool(interdicted)
            if docking_computer is not None:
                self._docking_computer = bool(docking_computer)
            if gui_focus is not _UNSET:
                self._gui_focus = gui_focus
            if dashboard_open is not None:
                self._dashboard_open = bool(dashboard_open)
            if foreground is not None:
                self._foreground = bool(foreground)

            if (prev_ring and not self._in_ring) or self._docked or self._landed or self._supercruise:
                self._asteroids = ()
                self._ref_frame = None
                self._active_mining_id = None
                self._clear_tracking_latches_locked()
            elif not self._context_allows_locked():
                self._pending_aim_chime = False
                self._pending_range_chime = False
            self._cond.notify_all()

    def update_asteroids(
        self,
        asteroids: Sequence[RingAsteroidView] | None,
        *,
        in_ring: bool,
        ref_frame: ReferenceFrame | None = None,
        excluded_persist_ids: Collection[tuple[int, int]] | None = None,
        active_mining_persist_id: Any = _UNSET,
    ) -> MiningSonarSelection:
        """Ingest a fresh UniverseHub ring asteroid snapshot and recompute target selection."""
        now_ns = self._clock_ns()
        now_mono = self._clock()
        with self._cond:
            self._in_ring = bool(in_ring)
            if active_mining_persist_id is not _UNSET:
                self._active_mining_id = active_mining_persist_id
            if not self._in_ring or not asteroids:
                self._asteroids = ()
                if not self._in_ring:
                    self._ref_frame = None
                    self._active_mining_id = None
                self._clear_tracking_latches_locked()
                self._cond.notify_all()
                return self._selection
            self._asteroids = tuple(asteroids)
            if ref_frame is not None and ref_frame.is_valid():
                self._ref_frame = ref_frame
            if excluded_persist_ids is not None:
                self._excluded_ids = frozenset(excluded_persist_ids)
            self._last_sample_ns = now_ns
            self._recompute_selection_locked(now_mono=now_mono)
            if self._should_tick_locked():
                self._ensure_thread_locked()
            self._cond.notify_all()
            return self._selection

    def update_pose(
        self,
        ref_frame: ReferenceFrame | None,
        *,
        excluded_persist_ids: Collection[tuple[int, int]] | None = None,
        active_mining_persist_id: Any = _UNSET,
    ) -> MiningSonarSelection:
        """Reproject cached ring asteroids on every 20 Hz ship pose tick (zero collector IPC)."""
        now_ns = self._clock_ns()
        now_mono = self._clock()
        with self._cond:
            if excluded_persist_ids is not None:
                self._excluded_ids = frozenset(excluded_persist_ids)
            if active_mining_persist_id is not _UNSET:
                self._active_mining_id = active_mining_persist_id
            if ref_frame is None or not ref_frame.is_valid():
                return self._selection
            self._ref_frame = ref_frame
            if not self._in_ring or not self._asteroids:
                return self._selection
            self._last_sample_ns = now_ns
            self._recompute_selection_locked(now_mono=now_mono)
            if self._should_tick_locked():
                self._ensure_thread_locked()
            self._cond.notify_all()
            return self._selection

    def reset(self) -> None:
        """Symmetrically clear all cached asteroids, pose, target latches, and pending chimes."""
        with self._cond:
            self._in_ring = False
            self._asteroids = ()
            self._ref_frame = None
            self._excluded_ids = frozenset()
            self._active_mining_id = None
            self._last_sample_ns = None
            self._clear_tracking_latches_locked()
            self._cond.notify_all()

    def _compute_tick_targets_locked(
        self,
        now_mono: float,
        now_ns: int,
    ) -> tuple[tuple[float, float, float], float, float, bool, bool, list[tuple[tuple[float, float, float], float, float]]]:
        allow = self._context_allows_locked()
        fresh = self._last_sample_ns is not None and (now_ns - self._last_sample_ns) <= STALE_TIMEOUT_NS
        primary = self._selection.primary if (allow and fresh) else None

        fire_aim = False
        fire_range = False
        pings: list[tuple[tuple[float, float, float], float, float]] = []

        if primary is None:
            target_vec = self._cur_vec
            target_gain = 0.0
            target_pitch = self._cur_pitch
            self._pending_aim_chime = False
            self._pending_range_chime = False
        else:
            fire_aim = self._pending_aim_chime
            self._pending_aim_chime = False
            fire_range = self._pending_range_chime
            self._pending_range_chime = False

            target_vec = _enhance_near_center_vector(primary.unit_vec, primary.in_front)
            target_pitch = compute_asteroid_aim_pitch(primary.elevation_deg)
            if self._is_aimed:
                target_gain = 0.0
            else:
                off_frac = min(1.0, max(0.0, (primary.off_axis_deg - AIM_CONE_ENTER_DEG) / 55.0))
                base_gain = 0.22 + (PRIMARY_TONE_MAX_GAIN - 0.22) * (off_frac ** 0.65)
                if not primary.in_front:
                    # Distinct rear pulse & lowered pitch matching 3D compass beacon (Left Alt+C)
                    phase = (now_mono - self._phase_t0) % REAR_PULSE_PERIOD_S
                    target_gain = base_gain if phase < REAR_PULSE_ON_S else 0.0
                    target_pitch = round(max(0.55, target_pitch * REAR_PITCH_SCALE), 4)
                else:
                    target_gain = base_gain

            for idx, sec in enumerate(self._selection.secondary):
                period_s, pgain, ppitch = compute_secondary_ping_params(sec.surface_m)
                nxt = self._secondary_next_ping.get(sec.persist_id)
                if nxt is None:
                    self._secondary_next_ping[sec.persist_id] = now_mono + 0.25 * (idx + 1)
                elif now_mono >= nxt:
                    self._secondary_next_ping[sec.persist_id] = now_mono + period_s
                    pings.append((sec.unit_vec, pgain, ppitch))

        return target_vec, target_gain, target_pitch, fire_aim, fire_range, pings

    def _step_once(self) -> bool:
        """Advance one 60 Hz smoothing tick; returns True if backend was updated."""
        now_mono = self._clock()
        now_ns = self._clock_ns()
        with self._lock:
            if self._closed or self._backend_error is not None:
                return False
            need_backend = self._backend is None and self._should_tick_locked()
        if need_backend:
            with self._backend_lock:
                if not self._ensure_backend():
                    return False

        with self._backend_lock:
            with self._lock:
                if self._closed or self._backend is None:
                    return False
                backend = self._backend
                t_vec, t_gain, t_pitch, fire_aim, fire_range, pings = self._compute_tick_targets_locked(
                    now_mono, now_ns,
                )
                alpha_pos = 0.34
                alpha_gain = 0.32 if t_gain > self._cur_gain else 0.38
                if not self._has_cur_vec and t_gain > 0.0:
                    self._cur_vec = t_vec
                    self._has_cur_vec = True
                else:
                    vx = self._cur_vec[0] + (t_vec[0] - self._cur_vec[0]) * alpha_pos
                    vy = self._cur_vec[1] + (t_vec[1] - self._cur_vec[1]) * alpha_pos
                    vz = self._cur_vec[2] + (t_vec[2] - self._cur_vec[2]) * alpha_pos
                    vlen = math.sqrt(vx * vx + vy * vy + vz * vz)
                    self._cur_vec = (vx / vlen, vy / vlen, vz / vlen) if vlen > 1e-4 else t_vec
                self._cur_pitch += (t_pitch - self._cur_pitch) * alpha_pos
                self._cur_gain += (t_gain - self._cur_gain) * alpha_gain
                if self._cur_gain < 0.002 and t_gain == 0.0:
                    self._cur_gain = 0.0
                vec, gain, pitch = self._cur_vec, self._cur_gain, self._cur_pitch
                if fire_aim:
                    self._aim_chime_count += 1
                if fire_range:
                    self._range_chime_count += 1
                if pings:
                    self._secondary_ping_count += len(pings)
            try:
                if hasattr(backend, 'set_primary_3d'):
                    backend.set_primary_3d(vec, gain, pitch)
                else:
                    backend.set_primary_tone(vec[0], gain, pitch)
                if fire_aim:
                    backend.play_aim_chime()
                if fire_range:
                    backend.play_range_chime()
                for uvec, pgain, ppitch in pings:
                    backend.play_secondary_ping(uvec, pgain, ppitch)
            except Exception as exc:
                with self._cond:
                    self._backend_error = type(exc).__name__
                    self._enabled = False
                    self._cur_gain = 0.0
                    self._cond.notify_all()
                return False
            return True

    def _audio_loop(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                while not self._stop.is_set() and not self._closed and not self._should_tick_locked():
                    self._cond.wait(timeout=0.5)
                if self._stop.is_set() or self._closed:
                    break
            self._step_once()
            self._stop.wait(1.0 / 60.0)

    def primary_target(self) -> tuple[ProjectedAsteroid | None, bool, bool]:
        """Return ``(primary_asteroid, is_aimed, in_optimal_range)`` when active, allowed, and fresh."""
        now_ns = self._clock_ns()
        with self._lock:
            fresh = self._last_sample_ns is not None and (now_ns - self._last_sample_ns) <= STALE_TIMEOUT_NS
            if not (self._context_allows_locked() and fresh):
                return (None, False, False)
            return (self._selection.primary, self._is_aimed, self._in_optimal_range)

    def status(self) -> dict[str, Any]:
        with self._lock:
            p = self._selection.primary
            return {
                'enabled': self._enabled,
                'active': bool(self._context_allows_locked() and p is not None),
                'in_ring': self._in_ring,
                'arbiter_allows': self._arbiter_allows,
                'eligible_count': self._selection.eligible_count,
                'primary_surface_m': round(p.surface_m, 1) if p is not None else None,
                'primary_off_axis_deg': round(p.off_axis_deg, 1) if p is not None else None,
                'primary_azimuth_deg': round(p.azimuth_deg, 1) if p is not None else None,
                'primary_elevation_deg': round(p.elevation_deg, 1) if p is not None else None,
                'primary_in_front': bool(p.in_front) if p is not None else None,
                'is_aimed': self._is_aimed,
                'in_optimal_range': self._in_optimal_range,
                'active_mining_hold': bool(p is not None and p.is_active_mining),
                'secondary_count': len(self._selection.secondary),
                'aim_chime_count': self._aim_chime_count,
                'range_chime_count': self._range_chime_count,
                'secondary_ping_count': self._secondary_ping_count,
                'cur_gain': round(self._cur_gain, 4),
                'backend_error': self._backend_error,
            }

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._enabled = False
            self._clear_tracking_latches_locked()
            self._stop.set()
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.8)
        with self._backend_lock:
            with self._lock:
                backend = self._backend
                self._backend = None
                self._cur_gain = 0.0
            if backend is not None:
                try:
                    backend.close()
                except Exception:
                    pass
