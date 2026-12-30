"""Subtle magnetic fine-alignment assist for the 3D compass beacon.

When the 3D compass beacon is active and the pilot steers the ship into the
soft front capture cone (default <= 25 deg off-axis) and releases the steering
keys, this controller sends gentle, proportional micro-pulses on the active
pitch/yaw bindings to ease the ship smoothly into dead center (<= 2.5 deg) so
it feels natural and unobtrusive.

Safety guarantees:
- Yields immediately if any human key is held or was pressed within 0.22s.
- Never runs while docked, in any cockpit panel (GuiFocus != 0), in the '/'
  dashboard, when the game window is not foreground, or when no target is active.
- Uses InputGuard (ED_SYNTHETIC_EXTRA_INFO) so its own micro-pulses never
  cancel NVDA speech or corrupt human key tracking.
- Backs off cleanly if consecutive pulses do not reduce off-axis angle.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from native.core.compass_geometry import compass_display_horizontal_deg

_UNSET = object()


CAPTURE_CONE_DEG = 30.0
PITCH_CAPTURE_DEG = 89.0
YAW_CAPTURE_DEG = 30.0
SETTLE_DEADZONE_DEG = 4.5
AXIS_DEADZONE_DEG = 2.5
SCOOP_CAPTURE_CONE_DEG = 45.0
SCOOP_SETTLE_DEADZONE_DEG = 1.6
SCOOP_AXIS_DEADZONE_DEG = 1.0
SCOOP_PULSE_MIN_S = 0.04
SCOOP_PITCH_PULSE_MAX_S = 0.16
SCOOP_YAW_PULSE_MAX_S = 0.18
SCOOP_PULSE_SETTLE_S = 0.12
HUMAN_IDLE_DELAY_S = 0.22
FRESH_COMPASS_MAX_AGE_S = 0.65
PULSE_MIN_S = 0.05
PULSE_MAX_S = 0.26
PITCH_PULSE_MAX_S = 0.42
ESCAPE_PITCH_PULSE_MAX_S = 0.55
ESCAPE_YAW_PULSE_MAX_S = 0.42
PULSE_SETTLE_S = 0.20
ESCAPE_PULSE_SETTLE_S = 0.10
STALL_LIMIT = 4
ESCAPE_STALL_LIMIT = 8
STALL_BACKOFF_S = 2.5

DEFAULT_STEERING_KEYS: dict[str, str] = {
    'pitch_up': 'Key_I',
    'pitch_down': 'Key_K',
    'yaw_left': 'Key_A',
    'yaw_right': 'Key_D',
}

_BINDING_ACTION_MAP: dict[str, str] = {
    'pitch_up': 'PitchUpButton',
    'pitch_down': 'PitchDownButton',
    'yaw_left': 'YawLeftButton',
    'yaw_right': 'YawRightButton',
}


def resolve_steering_keys(bindings: dict | None) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Resolve active ship keyboard bindings for pitch/yaw, falling back to EliteAccessKeyboard."""
    resolved: dict[str, tuple[str, tuple[str, ...]]] = {
        k: (v, ()) for k, v in DEFAULT_STEERING_KEYS.items()
    }
    if not isinstance(bindings, dict):
        return resolved
    if 'confirmed' in bindings and not bindings.get('confirmed'):
        return resolved
    by_ctx = bindings.get('actions_by_context')
    ship_actions = by_ctx.get('ship') if isinstance(by_ctx, dict) else None
    actions = ship_actions if isinstance(ship_actions, dict) else bindings.get('actions')
    if not isinstance(actions, dict):
        return resolved
    for axis, action_name in _BINDING_ACTION_MAP.items():
        candidates = actions.get(action_name)
        if not isinstance(candidates, list):
            continue
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            dev = cand.get('device')
            key = cand.get('key')
            if dev in (None, 'Keyboard') and isinstance(key, str) and key.strip() and key != '{NoDevice}':
                mods = tuple(m for m in (cand.get('modifiers') or ()) if isinstance(m, str) and m)
                resolved[axis] = (key, mods)
                break
    return resolved


def compute_align_pulse(
    snapshot,
    *,
    capture_cone_deg: float = CAPTURE_CONE_DEG,
    settle_deadzone_deg: float = SETTLE_DEADZONE_DEG,
    pitch_capture_deg: float = PITCH_CAPTURE_DEG,
    full_360: bool = False,
    orbital_active: bool = False,
    orbital_pitch_deg: float | None = None,
    supercruise: bool = False,
    orbital_hold_level: bool = False,
    glide_mode: bool = False,
) -> tuple[str, float] | None:
    """Compute the next steering pulse ``(axis_name, duration_s)`` or None.

    In normal mode (``full_360=False``):
    - Vertical pitch (up/down) auto-levels across the entire front hemisphere
      (up to ``pitch_capture_deg``, e.g. 89 deg).
    - Horizontal yaw auto-centers smoothly once within ``capture_cone_deg`` (30 deg).

    In Planetary mode (``orbital_active=True``):
    - Never performs an inverted pitch-flip for behind-ship targets; turns
      horizontally via yaw instead so the ship never flips upside down.
    - Aligns horizontal yaw BEFORE vertical pitch to minimize 3D gimbal roll
      coupling while pitched.
    - Blocks ``pitch_down`` in Orbital Cruise once ``orbital_pitch_deg <= -46 deg``
      to prevent triggering a -60 deg 'Too Steep' emergency drop.

    In Escape Vector mode (``full_360=True``):
    - In open space, turns across all 360 degrees via pitch (fastest turn axis).
    - Stops cleanly once ``off_axis_deg <= settle_deadzone_deg`` (4.5 deg).
    """
    if snapshot is None or not getattr(snapshot, 'active', False):
        return None
    in_front = bool(getattr(snapshot, 'in_front', False))
    off_deg = float(getattr(snapshot, 'off_axis_deg', 180.0))
    az = float(getattr(snapshot, 'azimuth_deg', 0.0))
    el = float(getattr(snapshot, 'elevation_deg', 0.0))

    if not in_front:
        if not full_360:
            return None
        if orbital_active:
            # Near a planet, turn horizontally with yaw instead of pitching over +-90 deg (which inverts the ship).
            axis = 'yaw_right' if az >= 0.0 else 'yaw_left'
            return axis, ESCAPE_YAW_PULSE_MAX_S
        # Pitch is 2-3x faster than yaw in Elite Dangerous; flip toward the escape hemisphere.
        axis = 'pitch_up' if el >= 0.0 else 'pitch_down'
        return axis, ESCAPE_PITCH_PULSE_MAX_S

    is_scoop = (getattr(snapshot, 'source', 'compass') == 'cargo_scoop') and not full_360
    eff_settle = min(settle_deadzone_deg, SCOOP_SETTLE_DEADZONE_DEG) if is_scoop else settle_deadzone_deg
    if off_deg <= eff_settle:
        return None

    axis_dz = SCOOP_AXIS_DEADZONE_DEG if is_scoop else AXIS_DEADZONE_DEG
    yaw_limit = 89.0 if full_360 else (SCOOP_CAPTURE_CONE_DEG if is_scoop else capture_cone_deg)
    pitch_max = (
        ESCAPE_PITCH_PULSE_MAX_S if full_360
        else (SCOOP_PITCH_PULSE_MAX_S if is_scoop else PITCH_PULSE_MAX_S)
    )
    yaw_max = (
        ESCAPE_YAW_PULSE_MAX_S if full_360
        else (SCOOP_YAW_PULSE_MAX_S if is_scoop else PULSE_MAX_S)
    )
    pulse_min = SCOOP_PULSE_MIN_S if is_scoop else PULSE_MIN_S
    pitch_div = 95.0 if is_scoop else 60.0
    yaw_div = 60.0 if is_scoop else 35.0

    can_pitch = abs(el) > axis_dz and abs(el) <= pitch_capture_deg
    if can_pitch and orbital_active and (supercruise or glide_mode) and el < 0.0:
        if supercruise and orbital_hold_level and (orbital_pitch_deg is None or orbital_pitch_deg <= 1.0):
            # Target is still too far for Glide (depression < 32 deg): align Yaw only,
            # never pull the nose below the horizon (0 deg) into an early Glide drop!
            can_pitch = False
        elif orbital_pitch_deg is not None and orbital_pitch_deg <= -46.0:
            # Never push Orbital Cruise or Glide below -46 deg toward the -60 deg Too Steep drop limit.
            can_pitch = False
    lat_deg = compass_display_horizontal_deg(az, el)[0]
    eff_yaw_deg = az if is_scoop else compass_display_horizontal_deg(az, el)[1]
    can_yaw = abs(eff_yaw_deg) > axis_dz and abs(eff_yaw_deg) <= yaw_limit

    if orbital_active:
        # Escape the high-elevation gimbal pole via pitch first when lateral error is already small.
        if abs(el) >= 60.0 and can_pitch and abs(lat_deg) < 12.0:
            axis = 'pitch_up' if el > 0.0 else 'pitch_down'
            dur = max(pulse_min, min(pitch_max, abs(el) / pitch_div))
            return axis, round(dur, 3)
        # Near planets, prefer yaw before pitch to avoid 3D gimbal roll drift.
        if can_yaw:
            axis = 'yaw_right' if eff_yaw_deg > 0.0 else 'yaw_left'
            dur = max(pulse_min, min(yaw_max, abs(eff_yaw_deg) / yaw_div))
            return axis, round(dur, 3)
        if can_pitch:
            axis = 'pitch_up' if el > 0.0 else 'pitch_down'
            dur = max(pulse_min, min(pitch_max, abs(el) / pitch_div))
            return axis, round(dur, 3)
        return None

    # Level vertical pitch first when vertical error dominates or horizontal is outside yaw cone.
    if can_pitch and (not can_yaw or abs(el) >= abs(eff_yaw_deg)):
        axis = 'pitch_up' if el > 0.0 else 'pitch_down'
        dur = max(pulse_min, min(pitch_max, abs(el) / pitch_div))
        return axis, round(dur, 3)
    if can_yaw:
        axis = 'yaw_right' if eff_yaw_deg > 0.0 else 'yaw_left'
        dur = max(pulse_min, min(yaw_max, abs(eff_yaw_deg) / yaw_div))
        return axis, round(dur, 3)
    return None


class CompassAlignAssist:
    """Background gentle auto-centering loop that yields immediately to human steering."""

    def __init__(
        self,
        *,
        key_sender: Callable[[str, tuple[str, ...], float], bool],
        human_input_probe: Callable[[], tuple[bool, int]] | None = None,
        on_escape_aligned: Callable[[], None] | None = None,
        bindings: dict | None = None,
        capture_cone_deg: float = CAPTURE_CONE_DEG,
        settle_deadzone_deg: float = SETTLE_DEADZONE_DEG,
        clock_ns: Callable[[], int] = time.perf_counter_ns,
    ) -> None:
        self._key_sender = key_sender
        self._human_input_probe = human_input_probe
        self._on_escape_aligned = on_escape_aligned
        self._steering_keys = resolve_steering_keys(bindings)
        self._capture_cone_deg = float(capture_cone_deg)
        self._settle_deadzone_deg = float(settle_deadzone_deg)
        self._clock_ns = clock_ns

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._enabled = False
        self._escape_vector_mode = False
        self._escape_aligned_fired = False
        self._docked = False
        self._gui_focus: int | None = 0
        self._dashboard_open = False
        self._foreground = True
        self._suspended = False
        self._orbital_active = False
        self._orbital_pitch_deg: float | None = None
        self._supercruise = False
        self._orbital_hold_level = False
        self._glide_mode = False

        self._latest_snap = None
        self._latest_snap_ns: int = 0
        self._speech_quiet_until_ns: int = 0
        self._last_pulse_s: float | None = None
        self._prev_off_deg: float | None = None
        self._stall_streak = 0
        self._backoff_until = 0.0
        self._pulse_count = 0

    def set_bindings(self, bindings: dict | None) -> None:
        with self._lock:
            self._steering_keys = resolve_steering_keys(bindings)

    def _ensure_thread_locked(self) -> None:
        if (self._enabled or self._escape_vector_mode) and (self._thread is None or not self._thread.is_alive()):
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name='elite-compass-align', daemon=True,
            )
            self._thread.start()

    def _should_poll_locked(self) -> bool:
        if self._stop.is_set() or not (self._enabled or self._escape_vector_mode):
            return False
        if self._suspended and not self._escape_vector_mode:
            return False
        if self._docked or self._dashboard_open or not self._foreground or self._gui_focus not in (None, 0):
            return False
        snap = self._latest_snap
        if snap is None or not getattr(snap, 'active', False):
            return False
        now_ns = self._clock_ns()
        if (now_ns - self._latest_snap_ns) > int(FRESH_COMPASS_MAX_AGE_S * 1_000_000_000):
            return False
        return True

    def set_enabled(self, enabled: bool) -> None:
        with self._cond:
            self._enabled = bool(enabled)
            self._stall_streak = 0
            self._prev_off_deg = None
            self._ensure_thread_locked()
            self._cond.notify_all()

    def set_escape_vector_mode(self, active: bool) -> None:
        """Enable or disable automatic 360-degree Escape Vector alignment during Supercruise FSD charging."""
        with self._cond:
            active_bool = bool(active)
            if active_bool == self._escape_vector_mode:
                return
            self._escape_vector_mode = active_bool
            self._escape_aligned_fired = False
            self._stall_streak = 0
            self._prev_off_deg = None
            self._backoff_until = 0.0
            self._ensure_thread_locked()
            self._cond.notify_all()

    def update_context(
        self,
        *,
        docked: bool | None = None,
        gui_focus: Any = _UNSET,
        dashboard_open: bool | None = None,
        foreground: bool | None = None,
        suspended: bool | None = None,
        orbital_active: bool | None = None,
        orbital_pitch_deg: float | None = None,
        supercruise: bool | None = None,
        orbital_hold_level: bool | None = None,
        glide_mode: bool | None = None,
    ) -> None:
        with self._cond:
            if docked is not None:
                self._docked = bool(docked)
            if gui_focus is not _UNSET:
                self._gui_focus = gui_focus
            if dashboard_open is not None:
                self._dashboard_open = bool(dashboard_open)
            if foreground is not None:
                self._foreground = bool(foreground)
            if suspended is not None:
                self._suspended = bool(suspended)
            if orbital_active is not None:
                self._orbital_active = bool(orbital_active)
                if not self._orbital_active:
                    self._orbital_pitch_deg = None
                    self._orbital_hold_level = False
            if orbital_pitch_deg is not None:
                self._orbital_pitch_deg = float(orbital_pitch_deg)
            if supercruise is not None:
                self._supercruise = bool(supercruise)
            if orbital_hold_level is not None:
                self._orbital_hold_level = bool(orbital_hold_level)
            if glide_mode is not None:
                self._glide_mode = bool(glide_mode)
            self._cond.notify_all()

    def pause_for_speech(self, text_or_len: str | int, *, min_s: float = 0.45, max_s: float = 2.4) -> None:
        """Briefly defer non-emergency SendInput pulses while NVDA speaks so synthetic keys don't cut speech."""
        chars = len(text_or_len) if isinstance(text_or_len, str) else int(text_or_len)
        if chars <= 0:
            return
        dur_s = max(float(min_s), min(float(max_s), chars * 0.055 + 0.35))
        until_ns = self._clock_ns() + int(dur_s * 1_000_000_000)
        with self._lock:
            if until_ns > self._speech_quiet_until_ns:
                self._speech_quiet_until_ns = until_ns

    def update_compass(self, snapshot) -> None:
        with self._cond:
            self._latest_snap = snapshot
            self._latest_snap_ns = self._clock_ns()
            if snapshot is None or not getattr(snapshot, 'active', False):
                self._stall_streak = 0
                self._prev_off_deg = None
            elif not self._escape_vector_mode and not getattr(snapshot, 'in_front', False):
                self._stall_streak = 0
                self._prev_off_deg = None
            self._cond.notify_all()

    def step_once(self) -> tuple[str, float] | None:
        """Evaluate current state and send at most one steering pulse if safe."""
        aligned_cb = None
        send_spec: tuple[str, str, tuple[str, ...], float] | None = None
        with self._lock:
            now_ns = self._clock_ns()
            now_s = now_ns / 1_000_000_000.0
            escape_mode = self._escape_vector_mode
            if ((not self._enabled and not escape_mode) or (self._suspended and not escape_mode)
                    or self._docked or self._dashboard_open
                    or not self._foreground or self._gui_focus not in (None, 0)):
                return None
            if now_s < self._backoff_until:
                return None
            if not escape_mode and now_ns < self._speech_quiet_until_ns:
                self._stall_streak = 0
                return None
            snap = self._latest_snap
            snap_ns = self._latest_snap_ns
            if snap is None or (now_ns - snap_ns) > int(FRESH_COMPASS_MAX_AGE_S * 1_000_000_000):
                return None

            off_deg = float(getattr(snap, 'off_axis_deg', 180.0))
            if getattr(snap, 'source', 'compass') == 'location_pointer' and not escape_mode:
                return None
            is_scoop = (getattr(snap, 'source', 'compass') == 'cargo_scoop') and not escape_mode
            settle_gap = (
                ESCAPE_PULSE_SETTLE_S if (escape_mode and off_deg > 20.0)
                else (SCOOP_PULSE_SETTLE_S if is_scoop else PULSE_SETTLE_S)
            )
            if self._last_pulse_s is not None and (now_s - self._last_pulse_s) < settle_gap:
                return None

            if self._human_input_probe is not None:
                keys_held, last_human_ns = self._human_input_probe()
                if keys_held:
                    self._stall_streak = 0
                    self._prev_off_deg = None
                    return None
                if last_human_ns > 0 and (now_ns - last_human_ns) < int(HUMAN_IDLE_DELAY_S * 1_000_000_000):
                    return None

            decision = compute_align_pulse(
                snap,
                capture_cone_deg=self._capture_cone_deg,
                settle_deadzone_deg=self._settle_deadzone_deg,
                full_360=escape_mode,
                orbital_active=self._orbital_active,
                orbital_pitch_deg=self._orbital_pitch_deg,
                supercruise=self._supercruise,
                orbital_hold_level=self._orbital_hold_level,
                glide_mode=self._glide_mode,
            )
            if decision is None:
                self._stall_streak = 0
                self._prev_off_deg = None
                if (
                    escape_mode
                    and not self._escape_aligned_fired
                    and getattr(snap, 'active', False)
                    and getattr(snap, 'in_front', False)
                    and off_deg <= self._settle_deadzone_deg
                ):
                    self._escape_aligned_fired = True
                    aligned_cb = self._on_escape_aligned
            else:
                stall_limit = ESCAPE_STALL_LIMIT if escape_mode else STALL_LIMIT
                if self._prev_off_deg is not None:
                    if off_deg >= self._prev_off_deg - 0.8:
                        self._stall_streak += 1
                        if self._stall_streak >= stall_limit:
                            self._backoff_until = now_s + STALL_BACKOFF_S
                            self._stall_streak = 0
                            self._prev_off_deg = None
                            return None
                    else:
                        self._stall_streak = 0
                self._prev_off_deg = off_deg

                axis, dur = decision
                key, mods = self._steering_keys[axis]
                send_spec = (axis, key, mods, dur)

        if aligned_cb is not None:
            try:
                aligned_cb()
            except Exception:
                pass
            return None

        if send_spec is None:
            return None

        axis, key, mods, dur = send_spec
        sent = False
        try:
            sent = bool(self._key_sender(key, mods, dur))
        except Exception:
            sent = False

        with self._lock:
            self._last_pulse_s = self._clock_ns() / 1_000_000_000.0
            if sent:
                self._pulse_count += 1
                return axis, dur
            return None

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stop.is_set() and not self._should_poll_locked():
                    self._cond.wait()
                if self._stop.is_set():
                    return
            self.step_once()
            with self._cond:
                if self._stop.is_set():
                    return
                if self._should_poll_locked():
                    self._cond.wait(0.05)

    def status(self) -> dict[str, Any]:
        with self._lock:
            now_s = self._clock_ns() / 1_000_000_000.0
            return {
                'enabled': self._enabled,
                'escape_vector_mode': self._escape_vector_mode,
                'orbital_active': self._orbital_active,
                'orbital_hold_level': self._orbital_hold_level,
                'pulse_count': self._pulse_count,
                'stall_streak': self._stall_streak,
                'backing_off': now_s < self._backoff_until,
            }

    def close(self) -> None:
        with self._cond:
            self._enabled = False
            self._escape_vector_mode = False
            self._escape_aligned_fired = False
            self._stop.set()
            self._cond.notify_all()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(0.5)
