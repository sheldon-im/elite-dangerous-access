"""3D HRTF spatial audio compass beacon using Synthizer.

Implements the user-approved A-option audio design:
- Seamless 155 Hz thick, rounded harmonic solid tone positioned in 3D HRTF space
  (Synthizer PannerStrategy.HRTF, right-handed Z-up: +X right, +Y forward, +Z up).
- Low-frequency fundamental diffracts naturally around the head so opposite-side
  targets remain audible even when listening with a single earphone, while subtle
  upper partials engage head-shadow and pinna spectral cues.
- When the ship enters the aligned cone (in front & off_axis <= 6.5 deg), the
  solid tone smoothly fades out and plays a warm, low-fatigue ascending two-tone
  chime (G4 -> D5) dead center once, with hysteresis exit at > 9.5 deg.
- Immediately silences on toggle off, no active target, docking, open panels,
  open '/' dashboard, foreground loss, or shutdown.
"""
from __future__ import annotations

import atexit
import math
import threading
import time
from typing import Any, Callable

from native.core.compass_geometry import COMPASS_ALIGN_ENTER_DEG

from ._beacon_math import DEFAULT_AUDIO_TICK_S, exp_smoothing_alpha, slerp_unit_vec
from ._spatial_synth import (
    DEFAULT_BASE_HZ,
    DEFAULT_UPPER_AIR,
    SAMPLE_RATE,
    _elevation_pitch_bend,
    _encode_wav_mono,
    _enhance_near_center_vector,
    synth_ascending_two_tone,
    synth_thick_solid_tone,
)


_UNSET = object()

DEFAULT_RADIUS = 2.0
ALIGN_ENTER_DEG = COMPASS_ALIGN_ENTER_DEG
ALIGN_EXIT_DEG = 9.5
ABEAM_HYSTERESIS_VY = 0.045
# Cargo scoop: predicted miss / allowed miss at which a locked beacon starts sounding again.
SCOOP_PATH_EXIT_ERROR = 1.25
STALE_TIMEOUT_NS = 2_500_000_000
SOLID_MAX_GAIN = 0.68
CHIME_GAIN = 0.68
REAR_PULSE_PERIOD_S = 0.42
REAR_PULSE_ON_S = 0.14
REAR_PITCH_SCALE = 0.92

# Frame-rate-independent exponential smoothing time constants (matched to 60 Hz feel).
_TAU_POS_NORMAL_S = 0.030
_TAU_POS_COMBAT_S = 0.013
_TAU_GAIN_ATTACK_S = 0.047
_TAU_GAIN_DECAY_S = 0.028
_TAU_REAR_ATTACK_S = 0.021
_TAU_REAR_DECAY_S = 0.0146
_TAU_PITCH_NORMAL_S = 0.047
_TAU_PITCH_COMBAT_S = 0.021
_TAU_DUCK_DOWN_S = 0.058
_TAU_DUCK_UP_S = 0.110


_SYNTHIZER_LOCK = threading.Lock()
_SYNTHIZER_REFS = 0
_SYNTHIZER_MOD: Any = None
_SYNTHIZER_ATEXIT_REGISTERED = False
_SYNTHIZER_CTX_REFS = 0
_SYNTHIZER_CTX: Any = None
_AUDIO_MASTER_GAIN: float = 1.0


def audio_volume_percent_to_gain(percent: int | float) -> float:
    """Convert persisted volume percentage (5-100) to bounded Synthizer Context gain."""
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        return 1.0
    val = float(percent)
    if not math.isfinite(val):
        return 1.0
    return max(0.05, min(1.0, val / 100.0))


def get_synthizer_master_gain() -> float:
    """Return the current process-global Synthizer master gain multiplier."""
    with _SYNTHIZER_LOCK:
        return _AUDIO_MASTER_GAIN


def set_synthizer_master_gain(gain: float) -> float:
    """Update the process-global Synthizer Context gain live and for future contexts."""
    global _AUDIO_MASTER_GAIN
    if isinstance(gain, bool) or not isinstance(gain, (int, float)):
        clamped = 1.0
    else:
        val = float(gain)
        clamped = max(0.0, min(1.0, val)) if math.isfinite(val) else 1.0
    with _SYNTHIZER_LOCK:
        _AUDIO_MASTER_GAIN = clamped
        ctx = _SYNTHIZER_CTX
    if ctx is not None:
        try:
            ctx.gain.value = clamped
        except Exception:
            pass
    return clamped


def _shutdown_synthizer_at_exit() -> None:
    """Shut down Synthizer once at OS process exit (never mid-process)."""
    global _SYNTHIZER_MOD, _SYNTHIZER_CTX, _SYNTHIZER_CTX_REFS, _SYNTHIZER_REFS
    with _SYNTHIZER_LOCK:
        ctx = _SYNTHIZER_CTX
        _SYNTHIZER_CTX = None
        _SYNTHIZER_CTX_REFS = 0
        mod = _SYNTHIZER_MOD
        _SYNTHIZER_MOD = None
        _SYNTHIZER_REFS = 0
    if ctx is not None:
        try:
            ctx.dec_ref()
        except Exception:
            pass
    if mod is not None:
        try:
            mod.shutdown()
        except Exception:
            pass


def acquire_synthizer() -> Any:
    """Thread-safe process-global synthizer.initialize() (once per OS process).

    Synthizer C++ only permits a single ``initialize()`` / ``shutdown()`` cycle
    per process; calling ``shutdown()`` mid-process and later ``initialize()``
    again raises ``SynthizerError: Library has already been initialized in this
    process [1]`` (breaking reconnects/restarts in the persistent GUI launcher).
    """
    global _SYNTHIZER_REFS, _SYNTHIZER_MOD, _SYNTHIZER_ATEXIT_REGISTERED
    import synthizer as sy

    with _SYNTHIZER_LOCK:
        if _SYNTHIZER_MOD is None:
            try:
                sy.initialize()
            except Exception as exc:
                if 'already been initialized' not in str(exc).lower():
                    raise
            _SYNTHIZER_MOD = sy
            if not _SYNTHIZER_ATEXIT_REGISTERED:
                atexit.register(_shutdown_synthizer_at_exit)
                _SYNTHIZER_ATEXIT_REGISTERED = True
        _SYNTHIZER_REFS += 1
        return _SYNTHIZER_MOD


def release_synthizer() -> None:
    """Decrement active Synthizer reference count without mid-process shutdown."""
    global _SYNTHIZER_REFS
    with _SYNTHIZER_LOCK:
        if _SYNTHIZER_REFS <= 0:
            _SYNTHIZER_REFS = 0
            return
        _SYNTHIZER_REFS -= 1


def acquire_synthizer_context() -> tuple[Any, Any]:
    """Thread-safe ref-counted process-global single synthizer.Context().

    On Windows WASAPI, creating a second synthizer.Context() in the same process
    silences the first Context's output stream. Sharing one Context lets both
    Source3D (HRTF 3D compass) and ScalarPannedSource (stereo horizon beacon)
    mix cleanly onto a single OS audio stream without mutual interference.
    """
    global _SYNTHIZER_CTX_REFS, _SYNTHIZER_CTX
    sy = acquire_synthizer()
    init_err: BaseException | None = None
    with _SYNTHIZER_LOCK:
        if _SYNTHIZER_CTX is None:
            ctx = None
            try:
                ctx = sy.Context()
                ctx.default_panner_strategy.value = sy.PannerStrategy.HRTF
                ctx.position.value = (0.0, 0.0, 0.0)
                ctx.orientation.value = (0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
                if hasattr(ctx, 'gain'):
                    try:
                        ctx.gain.value = _AUDIO_MASTER_GAIN
                    except Exception:
                        pass
                _SYNTHIZER_CTX = ctx
            except BaseException as exc:
                if ctx is not None:
                    try:
                        ctx.dec_ref()
                    except Exception:
                        pass
                init_err = exc
        if init_err is None:
            _SYNTHIZER_CTX_REFS += 1
            return sy, _SYNTHIZER_CTX
    release_synthizer()
    raise init_err


def release_synthizer_context() -> None:
    """Release one reference to the shared synthizer.Context(), freeing when 0."""
    global _SYNTHIZER_CTX_REFS, _SYNTHIZER_CTX
    should_release_sy = False
    try:
        with _SYNTHIZER_LOCK:
            if _SYNTHIZER_CTX_REFS <= 0:
                _SYNTHIZER_CTX_REFS = 0
                return
            _SYNTHIZER_CTX_REFS -= 1
            should_release_sy = True
            if _SYNTHIZER_CTX_REFS == 0 and _SYNTHIZER_CTX is not None:
                ctx_to_free = _SYNTHIZER_CTX
                try:
                    ctx_to_free.dec_ref()
                except Exception:
                    pass
                finally:
                    _SYNTHIZER_CTX = None
    finally:
        if should_release_sy:
            release_synthizer()


class SynthizerHrtfBackend:
    """Real-time Synthizer HRTF audio backend for the 3D compass beacon."""

    def __init__(self, *, solid_wav: bytes, chime_wav: bytes) -> None:
        sy, ctx = acquire_synthizer_context()
        self._sy = sy
        self._ctx = ctx
        self._closed = False
        self._chime_sources: list[tuple[float, Any, Any]] = []
        self._solid_buf = None
        self._chime_buf = None
        self._src = None
        self._gen = None
        try:
            self._solid_buf = sy.Buffer.from_encoded_data(solid_wav)
            self._chime_buf = sy.Buffer.from_encoded_data(chime_wav)

            self._src = sy.Source3D(self._ctx, sy.PannerStrategy.HRTF)
            self._src.position.value = (0.0, DEFAULT_RADIUS, 0.0)
            self._src.gain.value = 0.0
            self._gen = sy.BufferGenerator(self._ctx)
            self._gen.buffer.value = self._solid_buf
            self._gen.looping.value = True
            self._src.add_generator(self._gen)
        except Exception:
            for obj in (self._gen, self._src, self._solid_buf, self._chime_buf):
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

    def set_solid(self, position: tuple[float, float, float], gain: float, pitch_bend: float) -> None:
        if self._closed:
            return
        self._reap_chimes()
        self._src.position.value = position
        self._src.gain.value = max(0.0, min(1.0, float(gain)))
        self._gen.pitch_bend.value = max(0.60, min(1.55, float(pitch_bend)))

    def play_lock_chime(self) -> None:
        if self._closed:
            return
        self._reap_chimes()
        src = self._sy.Source3D(self._ctx, self._sy.PannerStrategy.HRTF)
        src.position.value = (0.0, DEFAULT_RADIUS, 0.0)
        src.gain.value = CHIME_GAIN
        gen = self._sy.BufferGenerator(self._ctx)
        gen.buffer.value = self._chime_buf
        src.add_generator(gen)
        self._chime_sources.append((time.monotonic() + 0.65, src, gen))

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
        for obj in (self._gen, self._src, self._solid_buf, self._chime_buf):
            if obj is not None:
                try:
                    obj.dec_ref()
                except Exception:
                    pass
        release_synthizer_context()


class SpatialCompassBeacon:
    """Thread-safe 3D HRTF compass beacon controller with hysteresis & 60 Hz smoothing."""

    def __init__(
        self,
        *,
        backend_factory: Callable[..., Any] | None = None,
        radius: float = DEFAULT_RADIUS,
        align_enter_deg: float = ALIGN_ENTER_DEG,
        align_exit_deg: float = ALIGN_EXIT_DEG,
        lazy_init: bool | None = None,
    ) -> None:
        self._backend_factory = backend_factory
        self._lazy_init = (backend_factory is None) if lazy_init is None else bool(lazy_init)
        self._radius = float(radius)
        self._align_enter_deg = float(align_enter_deg)
        self._align_exit_deg = float(align_exit_deg)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        # Lock order invariant: acquire _backend_lock BEFORE _lock, never _lock -> _backend_lock.
        self._backend_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._backend: Any = None
        self._backend_error: str | None = None
        self._closed = False
        self._solid_wav: bytes | None = None
        self._chime_wav: bytes | None = None

        self._enabled = False
        self._docked = False
        self._gui_focus: int | None = 0
        self._dashboard_open = False
        self._foreground = True

        self._target_active = False
        self._target_in_front = True
        self._effective_in_front = True
        self._target_vec: tuple[float, float, float] = (0.0, 1.0, 0.0)
        self._target_el_deg = 0.0
        self._last_compass_ns: int | None = None
        self._locked_aligned = False
        self._pending_chime = False
        self._suppress_lock_chime = False
        self._target_duck_scale = 1.0
        self._combat_pursuit = False
        self._yield_to_crosshair = False
        self._phase_t0 = time.monotonic()

        # Smoothed audio state
        self._cur_vec: tuple[float, float, float] = (0.0, 1.0, 0.0)
        self._cur_gain = 0.0
        self._cur_pitch = 1.0
        self._cur_duck_scale = 1.0
        self._chime_count = 0

    def _ensure_backend(self) -> bool:
        """Initialize WAV buffers and audio backend under _backend_lock (never while holding _lock)."""
        with self._lock:
            if self._closed or self._backend_error is not None:
                return False
            if self._backend is not None:
                return True
            solid_wav = self._solid_wav
            chime_wav = self._chime_wav
            factory = self._backend_factory
        try:
            if solid_wav is None:
                solid_wav = synth_thick_solid_tone()
            if chime_wav is None:
                chime_wav = synth_ascending_two_tone()
            if factory is not None:
                backend = factory(solid_wav=solid_wav, chime_wav=chime_wav)
            else:
                backend = SynthizerHrtfBackend(solid_wav=solid_wav, chime_wav=chime_wav)
        except Exception as exc:
            with self._cond:
                self._backend_error = type(exc).__name__
                self._enabled = False
                self._cur_gain = 0.0
                self._locked_aligned = False
                self._pending_chime = False
                self._cond.notify_all()
            return False
        discard = False
        with self._lock:
            self._solid_wav = solid_wav
            self._chime_wav = chime_wav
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
        self._thread = threading.Thread(target=self._audio_loop, name='elite-spatial-beacon', daemon=True)
        self._thread.start()

    def _is_stale_locked(self, now_ns: int | None = None) -> bool:
        if self._last_compass_ns is None:
            return True
        ts = time.monotonic_ns() if now_ns is None else now_ns
        return (ts - self._last_compass_ns) > STALE_TIMEOUT_NS

    def _should_tick_locked(self) -> bool:
        if self._closed or self._stop.is_set() or self._backend_error is not None:
            return False
        if self._pending_chime or self._cur_gain > 0.0:
            return True
        if not self._enabled:
            return False
        if self._backend is None:
            return True
        return (
            self._context_allows_audio_locked()
            and self._target_active
            and not self._is_stale_locked()
            and not self._yield_to_crosshair
        )

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> bool:
        """Enable or disable the 3D beacon.

        Returns True when enabled (with synchronous backend init when ``lazy_init=False``,
        or scheduled for background worker init when ``lazy_init=True`` where any init
        failure later clears ``enabled`` and populates ``status()['backend_error']``).
        """
        want = bool(enabled)
        if not want:
            with self._cond:
                changed = (
                    self._enabled
                    or self._locked_aligned
                    or self._pending_chime
                    or self._suppress_lock_chime
                    or self._target_duck_scale != 1.0
                    or self._cur_duck_scale != 1.0
                    or self._cur_gain != 0.0
                )
                self._enabled = False
                self._locked_aligned = False
                self._pending_chime = False
                self._suppress_lock_chime = False
                self._effective_in_front = True
                self._target_duck_scale = 1.0
                self._cur_duck_scale = 1.0
                self._cur_gain = 0.0
                if changed:
                    self._cond.notify_all()
            with self._backend_lock:
                with self._lock:
                    backend = (
                        self._backend
                        if (changed and not self._enabled and not self._closed and self._backend_error is None)
                        else None
                    )
                if backend is not None:
                    try:
                        backend.set_solid((0.0, self._radius, 0.0), 0.0, 1.0)
                    except Exception:
                        pass
            return False

        with self._lock:
            if self._closed or self._backend_error is not None:
                self._enabled = False
                return False
            need_sync_init = (not self._lazy_init) and (self._backend is None)

        if need_sync_init:
            with self._backend_lock:
                if not self._ensure_backend():
                    with self._lock:
                        self._enabled = False
                    return False

        with self._cond:
            if self._closed or self._backend_error is not None:
                self._enabled = False
                return False
            was_ticking = self._should_tick_locked()
            was_enabled = self._enabled
            self._enabled = True
            self._locked_aligned = False
            self._pending_chime = False
            self._ensure_thread_locked()
            now_ticking = self._should_tick_locked()
            if (not was_ticking and now_ticking) or (not was_enabled and now_ticking):
                self._cond.notify_all()
            return True

    def toggle(self) -> bool:
        with self._lock:
            want = not self._enabled
        return self.set_enabled(want)

    def update_context(
        self,
        *,
        docked: bool | None = None,
        gui_focus: Any = _UNSET,
        dashboard_open: bool | None = None,
        foreground: bool | None = None,
    ) -> None:
        with self._cond:
            was_ticking = self._should_tick_locked()
            prev = (self._docked, self._gui_focus, self._dashboard_open, self._foreground)
            if docked is not None:
                self._docked = bool(docked)
            if gui_focus is not _UNSET:
                self._gui_focus = gui_focus
            if dashboard_open is not None:
                self._dashboard_open = bool(dashboard_open)
            if foreground is not None:
                self._foreground = bool(foreground)
            if not self._context_allows_audio_locked():
                self._locked_aligned = False
                self._pending_chime = False
            changed = (self._docked, self._gui_focus, self._dashboard_open, self._foreground) != prev
            now_ticking = self._should_tick_locked()
            if (was_ticking != now_ticking) or (changed and now_ticking):
                self._cond.notify_all()

    def _context_allows_audio_locked(self) -> bool:
        if not self._enabled or self._docked or self._dashboard_open or not self._foreground:
            return False
        if self._gui_focus not in (None, 0):
            return False
        return True

    def set_duck_scale(self, scale: float) -> None:
        """Smoothly duck the 3D guide beacon during collider soundscapes without ever cutting it off."""
        if not isinstance(scale, bool) and isinstance(scale, (int, float)) and math.isfinite(scale):
            clamped = max(0.25, min(1.0, float(scale)))
        else:
            clamped = 1.0
        with self._cond:
            if clamped != self._target_duck_scale:
                self._target_duck_scale = clamped
                if self._should_tick_locked():
                    self._cond.notify_all()

    def set_combat_state(self, *, pursuit: bool = False, yield_to_crosshair: bool = False) -> None:
        """Switch between navigation (silence-on-align) and combat pursuit / crosshair yield."""
        with self._cond:
            was_ticking = self._should_tick_locked()
            p = bool(pursuit)
            y = bool(yield_to_crosshair)
            changed = (p != self._combat_pursuit) or (y != self._yield_to_crosshair)
            self._combat_pursuit = p
            self._yield_to_crosshair = y
            if self._combat_pursuit or self._yield_to_crosshair:
                self._locked_aligned = False
                self._pending_chime = False
            now_ticking = self._should_tick_locked()
            if (was_ticking != now_ticking) or (changed and now_ticking):
                self._cond.notify_all()

    def update_compass(self, snapshot, *, suppress_lock_chime: bool = False) -> None:
        """Feed a fresh CompassSnapshot from UIProvider (or None when unavailable)."""
        with self._cond:
            now_ns = time.monotonic_ns()
            was_ticking = self._should_tick_locked()
            was_chime = self._pending_chime
            if snapshot is None or not getattr(snapshot, 'active', False):
                changed = (
                    self._target_active
                    or self._locked_aligned
                    or self._pending_chime
                    or self._suppress_lock_chime
                )
                self._target_active = False
                self._effective_in_front = True
                self._locked_aligned = False
                self._pending_chime = False
                self._suppress_lock_chime = False
                now_ticking = self._should_tick_locked()
                if (was_ticking != now_ticking) or (changed and now_ticking):
                    self._cond.notify_all()
                return
            was_active = self._target_active
            self._target_active = True
            self._last_compass_ns = now_ns
            in_front = bool(getattr(snapshot, 'in_front', False))
            vec = tuple(float(c) for c in snapshot.vector)
            vy_raw = vec[1]
            if not was_active or getattr(snapshot, 'source', None) == 'cargo_scoop':
                self._effective_in_front = in_front
            elif vy_raw >= ABEAM_HYSTERESIS_VY:
                self._effective_in_front = True
            elif vy_raw <= -ABEAM_HYSTERESIS_VY:
                self._effective_in_front = False
            eff_in_front = self._effective_in_front
            self._target_in_front = eff_in_front
            self._target_vec = _enhance_near_center_vector((vec[0], vec[1], vec[2]), eff_in_front)
            if not was_active:
                self._cur_vec = self._target_vec
            self._target_el_deg = float(getattr(snapshot, 'elevation_deg', 0.0))
            self._suppress_lock_chime = bool(suppress_lock_chime)

            if self._combat_pursuit or self._yield_to_crosshair:
                # Combat never silences on alignment or plays the navigation chime.
                self._locked_aligned = False
                self._pending_chime = False
            else:
                off_deg = float(getattr(snapshot, 'off_axis_deg', 180.0))
                lined_up = in_front and off_deg <= self._align_enter_deg
                drifted = not in_front or off_deg > self._align_exit_deg
                path_error = getattr(snapshot, 'scoop_path_error', None)
                if path_error is not None:
                    # A small angle can still miss the scoop, so a canister is judged by the path.
                    lined_up = in_front and path_error <= 1.0
                    drifted = not in_front or path_error > SCOOP_PATH_EXIT_ERROR
                if self._suppress_lock_chime:
                    # While curving around a collider detour, keep guiding smoothly without
                    # firing the final-destination lock chime prematurely.
                    self._locked_aligned = False
                    self._pending_chime = False
                elif self._locked_aligned:
                    if drifted:
                        self._locked_aligned = False
                else:
                    if lined_up:
                        self._locked_aligned = True
                        if self._context_allows_audio_locked():
                            self._pending_chime = True

            now_ticking = self._should_tick_locked()
            if (was_ticking != now_ticking) or (not was_chime and self._pending_chime):
                self._cond.notify_all()

    def step_once(self, *, dt_s: float | None = None) -> None:
        """Advance smoothing & backend audio by one tick (also callable directly in tests)."""
        dt = DEFAULT_AUDIO_TICK_S if dt_s is None else float(dt_s)
        with self._backend_lock:
            with self._lock:
                need_init = (
                    self._backend is None
                    and self._enabled
                    and not self._closed
                    and self._backend_error is None
                )
            if need_init and not self._ensure_backend():
                return

            play_chime = False
            with self._lock:
                backend = self._backend
                if backend is None or self._closed or self._backend_error is not None:
                    return
                stale = self._is_stale_locked()
                can_play = (
                    self._context_allows_audio_locked()
                    and self._target_active
                    and not stale
                    and not self._yield_to_crosshair
                )
                duck_tau = _TAU_DUCK_DOWN_S if self._target_duck_scale < self._cur_duck_scale else _TAU_DUCK_UP_S
                duck_alpha = exp_smoothing_alpha(dt, duck_tau)
                self._cur_duck_scale += (self._target_duck_scale - self._cur_duck_scale) * duck_alpha
                if abs(self._target_duck_scale - self._cur_duck_scale) < 0.005:
                    self._cur_duck_scale = self._target_duck_scale

                if not can_play:
                    target_gain = 0.0
                    self._pending_chime = False
                elif self._locked_aligned:
                    target_gain = 0.0
                    if self._pending_chime:
                        play_chime = True
                        self._pending_chime = False
                        self._chime_count += 1
                else:
                    if self._target_in_front:
                        target_gain = SOLID_MAX_GAIN * self._cur_duck_scale
                    else:
                        # Unmistakable steady single-pulse with full silence gaps when target is behind.
                        phase = (time.monotonic() - self._phase_t0) % REAR_PULSE_PERIOD_S
                        target_gain = (SOLID_MAX_GAIN * 0.92 * self._cur_duck_scale) if phase < REAR_PULSE_ON_S else 0.0

                # Frame-rate-independent SLERP position smoothing (snappier in combat pursuit).
                pos_tau = _TAU_POS_COMBAT_S if self._combat_pursuit else _TAU_POS_NORMAL_S
                alpha_pos = exp_smoothing_alpha(dt, pos_tau)
                vx, vy, vz = slerp_unit_vec(self._cur_vec, self._target_vec, alpha_pos)
                self._cur_vec = (vx, vy, vz)

                if not self._target_in_front and can_play and not self._locked_aligned:
                    gain_tau = _TAU_REAR_DECAY_S if target_gain == 0.0 else _TAU_REAR_ATTACK_S
                else:
                    gain_tau = _TAU_GAIN_DECAY_S if target_gain == 0.0 else _TAU_GAIN_ATTACK_S
                alpha_gain = exp_smoothing_alpha(dt, gain_tau)
                self._cur_gain += (target_gain - self._cur_gain) * alpha_gain
                if target_gain == 0.0 and self._cur_gain < 0.008:
                    self._cur_gain = 0.0

                target_pitch = _elevation_pitch_bend(self._target_el_deg)
                if not self._target_in_front:
                    # Preserve clear up/down pitch contrast behind the ship; pulsing cadence already signals rear.
                    target_pitch = max(0.60, min(1.42, target_pitch * REAR_PITCH_SCALE))
                pitch_tau = _TAU_PITCH_COMBAT_S if self._combat_pursuit else _TAU_PITCH_NORMAL_S
                alpha_pitch = exp_smoothing_alpha(dt, pitch_tau)
                self._cur_pitch += (target_pitch - self._cur_pitch) * alpha_pitch

                pos = (vx * self._radius, vy * self._radius, vz * self._radius)
                gain = self._cur_gain
                pitch = self._cur_pitch

            try:
                backend.set_solid(pos, gain, pitch)
                if play_chime:
                    backend.play_lock_chime()
            except Exception as exc:
                with self._cond:
                    self._backend_error = type(exc).__name__
                    self._enabled = False
                    self._cur_gain = 0.0
                    self._locked_aligned = False
                    self._pending_chime = False
                    self._cond.notify_all()

    def _audio_loop(self) -> None:
        last_tick_mono: float | None = None
        while True:
            with self._cond:
                was_parked = False
                while not self._stop.is_set() and not self._should_tick_locked():
                    was_parked = True
                    self._cond.wait()
                if self._stop.is_set():
                    return
            now_mono = time.monotonic()
            if was_parked or last_tick_mono is None:
                dt_s = DEFAULT_AUDIO_TICK_S
            else:
                dt_s = now_mono - last_tick_mono
            last_tick_mono = now_mono
            self.step_once(dt_s=dt_s)
            with self._cond:
                if self._stop.is_set():
                    return
                if self._should_tick_locked():
                    self._cond.wait(DEFAULT_AUDIO_TICK_S)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                'enabled': self._enabled,
                'backend_ready': self._backend is not None,
                'backend_error': self._backend_error,
                'target_active': self._target_active,
                'locked_aligned': self._locked_aligned,
                'combat_pursuit': self._combat_pursuit,
                'yield_to_crosshair': self._yield_to_crosshair,
                'chime_count': self._chime_count,
                'gain': round(self._cur_gain, 3),
                'duck_scale': round(self._cur_duck_scale, 3),
                'detour_active': self._suppress_lock_chime,
                'vector': [round(c, 3) for c in self._cur_vec],
            }

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._enabled = False
            self._locked_aligned = False
            self._pending_chime = False
            self._effective_in_front = True
            self._cur_gain = 0.0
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
