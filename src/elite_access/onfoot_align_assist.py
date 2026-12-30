"""On-foot plain-arrow turn speed damper + magnetic yaw fine-alignment assist.

Combines two strictly read-only/player-binding-backed camera assists in one
single-owner worker thread (so two threads never send synthetic turn keys at
the same time):

1. **Plain-Arrow Turn Speed Damper (PWM `24ms ON / 64ms OFF`):**
   Odyssey's digital keyboard yaw (`HumanoidRotateLeftButton` / `RightButton`)
   spins at ~170-200 deg/s with no in-game sensitivity slider. When active on
   foot (outside menus, dashboard, and text input), physical plain arrow keys
   intercepted by ``DashboardKeyGate`` are translated into smooth 27% duty
   micro-pulses (~45-55 deg/s sustained, ~4-5 deg per single tap) so 3D audio
   and the high-pitched A6 release cue are effortless to track. Holding Shift
   bypasses the damper for native full-speed turning whenever desired.

2. **Magnetic Yaw Fine-Alignment Assist (`<= 38 deg -> <= 3.2 deg`):**
   Modeled directly after ``compass_align_assist.py``: when the on-foot 3D
   beacon is active and the player releases the turn keys inside the soft front
   capture cone, gentle proportional yaw pulses settle dead-center (`<= 3.2 deg`).

Safety guarantees:
- Strictly camera yaw/pitch only: never sends walking (W/A/S/D) or [E] keys.
- Manual arrow turns always respond immediately (never blocked by NVDA speech
  or [E] prompts); magnetic auto-settle yields immediately to any manual key,
  menu, dashboard, focus loss, [E] interaction hotspot, or NVDA speech.
- Uses ``InputGuard`` (``ED_SYNTHETIC_EXTRA_INFO``) so synthetic pulses never
  re-enter ``WH_KEYBOARD_LL`` or corrupt human input tracking.
"""
from __future__ import annotations

from collections import deque
import math
import threading
import time
from typing import Any, Callable


ONFOOT_CAPTURE_CONE_DEG = 38.0
ONFOOT_SETTLE_DEADZONE_DEG = 3.2
# Live-calibrated to Odyssey's smooth digital key yaw ramp (~46ms only moves ~0.5 deg;
# 65..180ms reliably overcomes the ramp-up cleanly without overshooting).
ONFOOT_PULSE_MIN_S = 0.065
ONFOOT_PULSE_MAX_S = 0.180
ONFOOT_PULSE_SETTLE_S = 0.110
ONFOOT_HUMAN_IDLE_DELAY_S = 0.16
ONFOOT_FRESH_TARGET_MAX_AGE_S = 0.55
ONFOOT_STALL_LIMIT = 4
ONFOOT_STALL_BACKOFF_S = 2.0

# Closed-loop constant-speed plain-arrow PWM damper:
# Target steady yaw speed ~45 deg/s (calm ship-yaw feel).
# Live 2026-12-14 measurement showed 46ms ON / 66ms OFF only turned 4.2 deg/s due to
# Odyssey's ~100ms digital key-hold ramp-up; start at 105ms ON / 55ms OFF and let live
# 3D eye-yaw feedback lock smoothly onto 35..55 deg/s (never None indoors!).
DAMPER_TARGET_YAW_DPS = 45.0
DAMPER_TARGET_LOW_DPS = 35.0
DAMPER_TARGET_HIGH_DPS = 55.0
DAMPER_PULSE_YAW_S = 0.075          # Crisp single tap (~2-4 deg)
DAMPER_PULSE_PITCH_S = 0.065
DAMPER_GAP_S = 0.055                # Initial hold OFF gap (55ms)
DAMPER_HOLD_INIT_YAW_S = 0.105      # Live-calibrated initial hold pulse (105ms)
DAMPER_HOLD_INIT_PITCH_S = 0.090
DAMPER_HOLD_MIN_YAW_S = 0.045
DAMPER_HOLD_MAX_YAW_S = 0.220       # Enough to clear Odyssey's ramp-up while strictly capped
DAMPER_HOLD_MIN_GAP_S = 0.025
DAMPER_HOLD_MAX_GAP_S = 0.085
_DAMPER_VEL_MIN_DT_S = 0.14
_DAMPER_VEL_MAX_DT_S = 0.45


def compute_pose_yaw_deg(pose: Any | None) -> float | None:
    """Compute continuous horizontal yaw angle [0..360) directly from live 3D ``(forward, up)``.

    Works identically indoors (Hangars / Concourses where planetary HUD heading is None)
    and outdoors, including tilted Coriolis station frames.
    """
    if pose is None:
        return None
    fwd = getattr(pose, 'forward', None)
    up = getattr(pose, 'up', None)
    if fwd is None or up is None or len(fwd) < 3 or len(up) < 3:
        raw_h = getattr(pose, 'heading_deg', None)
        return float(raw_h) % 360.0 if isinstance(raw_h, (int, float)) and math.isfinite(raw_h) else None
    ux, uy, uz = float(up[0]), float(up[1]), float(up[2])
    um = math.sqrt(ux * ux + uy * uy + uz * uz)
    if um < 0.5:
        return None
    ux, uy, uz = ux / um, uy / um, uz / um
    # Canonical world reference axis perpendicular to up
    ax, ay, az = (1.0, 0.0, 0.0) if abs(uz) > 0.9 else (0.0, 0.0, 1.0)
    da = ax * ux + ay * uy + az * uz
    nx, ny, nz = ax - da * ux, ay - da * uy, az - da * uz
    nm = math.sqrt(nx * nx + ny * ny + nz * nz)
    if nm < 1e-4:
        return None
    nx, ny, nz = nx / nm, ny / nm, nz / nm
    # East = up x north (matches live right = cross(up, fwd))
    ex, ey, ez = uy * nz - uz * ny, uz * nx - ux * nz, ux * ny - uy * nx
    fx, fy, fz = float(fwd[0]), float(fwd[1]), float(fwd[2])
    fn = fx * nx + fy * ny + fz * nz
    fe = fx * ex + fy * ey + fz * ez
    if math.hypot(fe, fn) < 1e-4:
        return None
    return math.degrees(math.atan2(fe, fn)) % 360.0


def compute_damper_pulse_timing(
    axis: str,
    hold_streak: int,
    *,
    tuned_yaw_pulse_s: float = DAMPER_HOLD_INIT_YAW_S,
    tuned_yaw_gap_s: float = DAMPER_GAP_S,
) -> tuple[float, float]:
    """Return constant-speed ``(pulse_on_s, post_gap_s)`` for tap vs governed hold."""
    is_yaw = axis.startswith('yaw_')
    streak = max(0, int(hold_streak))
    if streak == 0:
        return (DAMPER_PULSE_YAW_S if is_yaw else DAMPER_PULSE_PITCH_S), tuned_yaw_gap_s
    if is_yaw:
        p = max(DAMPER_HOLD_MIN_YAW_S, min(DAMPER_HOLD_MAX_YAW_S, float(tuned_yaw_pulse_s)))
        g = max(DAMPER_HOLD_MIN_GAP_S, min(DAMPER_HOLD_MAX_GAP_S, float(tuned_yaw_gap_s)))
        return round(p, 4), round(g, 4)
    return DAMPER_HOLD_INIT_PITCH_S, DAMPER_GAP_S

DEFAULT_ONFOOT_TURN_KEYS: dict[str, str] = {
    'yaw_left': 'Key_LeftArrow',
    'yaw_right': 'Key_RightArrow',
    'pitch_up': 'Key_UpArrow',
    'pitch_down': 'Key_DownArrow',
}
DEFAULT_ONFOOT_YAW_KEYS: dict[str, str] = {
    'yaw_left': 'Key_LeftArrow',
    'yaw_right': 'Key_RightArrow',
}

_ONFOOT_TURN_ACTION_MAP: dict[str, str] = {
    'yaw_left': 'HumanoidRotateLeftButton',
    'yaw_right': 'HumanoidRotateRightButton',
    'pitch_up': 'HumanoidPitchUpButton',
    'pitch_down': 'HumanoidPitchDownButton',
}

_KEY_TO_VK: dict[str, int] = {
    'Key_Up': 0x26, 'Key_UpArrow': 0x26,
    'Key_Down': 0x28, 'Key_DownArrow': 0x28,
    'Key_Left': 0x25, 'Key_LeftArrow': 0x25,
    'Key_Right': 0x27, 'Key_RightArrow': 0x27,
    'Key_Space': 0x20,
    'Key_LeftShift': 0xA0, 'Key_RightShift': 0xA1,
}
for _ch in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
    _KEY_TO_VK[f'Key_{_ch}'] = ord(_ch)
for _d in '0123456789':
    _KEY_TO_VK[f'Key_{_d}'] = ord(_d)


def _norm_az(az_deg: float) -> float:
    return ((float(az_deg) + 180.0) % 360.0) - 180.0


def resolve_onfoot_turn_keys(bindings: dict | None) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Resolve verified on-foot yaw/pitch keyboard bindings, falling back to Arrow keys."""
    resolved: dict[str, tuple[str, tuple[str, ...]]] = {
        k: (v, ()) for k, v in DEFAULT_ONFOOT_TURN_KEYS.items()
    }
    if not isinstance(bindings, dict):
        return resolved
    if 'confirmed' in bindings and not bindings.get('confirmed'):
        return resolved
    by_ctx = bindings.get('actions_by_context')
    onfoot_actions = by_ctx.get('on_foot') if isinstance(by_ctx, dict) else None
    actions = onfoot_actions if isinstance(onfoot_actions, dict) else bindings.get('actions')
    if not isinstance(actions, dict):
        return resolved
    for axis, action_name in _ONFOOT_TURN_ACTION_MAP.items():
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


def resolve_onfoot_yaw_keys(bindings: dict | None) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Resolve verified on-foot yaw keyboard bindings, falling back to Left/RightArrow."""
    full = resolve_onfoot_turn_keys(bindings)
    return {'yaw_left': full['yaw_left'], 'yaw_right': full['yaw_right']}


def resolve_onfoot_turn_vk_map(bindings: dict | None) -> dict[int, str]:
    """Map modifier-free verified on-foot yaw/pitch VKs to damper axes.

    Never includes any key bound to forward/backward/strafe walk, so only genuine
    turn/pitch keys are slowed down by the plain-arrow damper.
    """
    turn_keys = resolve_onfoot_turn_keys(bindings)
    walk_conflict_vks: set[int] = set()
    if isinstance(bindings, dict) and bindings.get('confirmed', True):
        by_ctx = bindings.get('actions_by_context')
        onfoot_actions = by_ctx.get('on_foot') if isinstance(by_ctx, dict) else None
        actions = onfoot_actions if isinstance(onfoot_actions, dict) else bindings.get('actions')
        if isinstance(actions, dict):
            for move_act in (
                'HumanoidForwardButton', 'HumanoidBackwardButton',
                'HumanoidStrafeLeftButton', 'HumanoidStrafeRightButton',
            ):
                for cand in (actions.get(move_act) or ()):
                    if isinstance(cand, dict) and not (cand.get('modifiers') or ()):
                        key = cand.get('key')
                        if isinstance(key, str) and key in _KEY_TO_VK:
                            walk_conflict_vks.add(_KEY_TO_VK[key])
                            break
    vk_map: dict[int, str] = {}
    for axis, (key, mods) in turn_keys.items():
        if mods:
            continue
        vk = _KEY_TO_VK.get(key)
        if vk is not None and vk not in walk_conflict_vks:
            vk_map[vk] = axis
    return vk_map


def resolve_onfoot_walk_vks(bindings: dict | None) -> frozenset[int]:
    """Resolve VK codes for forward walk + sprint so holding W never blocks subtle lane centering.

    Steering/turn VKs are always excluded so pressing Left/Right yields immediately.
    """
    turn_keys = resolve_onfoot_turn_keys(bindings)
    excluded_vks = {
        _KEY_TO_VK[key]
        for key, _mods in turn_keys.values()
        if key in _KEY_TO_VK
    }
    walk_vks: set[int] = {0x10, 0xA0, 0xA1}  # Shift (sprint)
    found_fwd = False
    if isinstance(bindings, dict) and bindings.get('confirmed', True):
        by_ctx = bindings.get('actions_by_context')
        onfoot_actions = by_ctx.get('on_foot') if isinstance(by_ctx, dict) else None
        actions = onfoot_actions if isinstance(onfoot_actions, dict) else bindings.get('actions')
        if isinstance(actions, dict):
            for action_name in ('HumanoidForwardButton', 'HumanoidSprintButton'):
                candidates = actions.get(action_name)
                if not isinstance(candidates, list):
                    continue
                for cand in candidates:
                    if not isinstance(cand, dict):
                        continue
                    key = cand.get('key')
                    mods = cand.get('modifiers') or ()
                    if not mods and isinstance(key, str) and key in _KEY_TO_VK:
                        vk = _KEY_TO_VK[key]
                        if vk not in excluded_vks:
                            walk_vks.add(vk)
                            if action_name == 'HumanoidForwardButton':
                                found_fwd = True
                        break
    if not found_fwd and 0x57 not in excluded_vks:
        walk_vks.add(0x57)  # Default W
    return frozenset(walk_vks - excluded_vks)


def resolve_onfoot_move_vks(bindings: dict | None) -> frozenset[int]:
    """Resolve unmodified keyboard VKs for on-foot W/A/S/D movement (OS repeat filter for NVDA)."""
    turn_keys = resolve_onfoot_turn_keys(bindings)
    excluded_vks = {
        _KEY_TO_VK[key]
        for key, _mods in turn_keys.values()
        if key in _KEY_TO_VK
    }
    defaults = {
        'HumanoidForwardButton': ord('W'),
        'HumanoidBackwardButton': ord('S'),
        'HumanoidStrafeLeftButton': ord('A'),
        'HumanoidStrafeRightButton': ord('D'),
    }
    move_vks: set[int] = set()
    actions = None
    if isinstance(bindings, dict) and bindings.get('confirmed', True):
        by_ctx = bindings.get('actions_by_context')
        onfoot_actions = by_ctx.get('on_foot') if isinstance(by_ctx, dict) else None
        cand_actions = onfoot_actions if isinstance(onfoot_actions, dict) else bindings.get('actions')
        if isinstance(cand_actions, dict):
            actions = cand_actions
    for action_name, default_vk in defaults.items():
        found = False
        if actions is not None:
            for cand in (actions.get(action_name) or ()):
                if isinstance(cand, dict) and not (cand.get('modifiers') or ()):
                    key = cand.get('key')
                    if isinstance(key, str) and key in _KEY_TO_VK:
                        vk = _KEY_TO_VK[key]
                        if vk not in excluded_vks:
                            move_vks.add(vk)
                            found = True
                        break
        if not found and default_vk not in excluded_vks:
            move_vks.add(default_vk)
    return frozenset(move_vks)


def compute_onfoot_align_pulse(
    az_deg: float,
    *,
    capture_cone_deg: float = ONFOOT_CAPTURE_CONE_DEG,
    settle_deadzone_deg: float = ONFOOT_SETTLE_DEADZONE_DEG,
) -> tuple[str, float] | None:
    """Decide one conservative proportional yaw pulse ``(axis, seconds)`` or ``None``."""
    az = _norm_az(az_deg)
    abs_az = abs(az)
    if abs_az <= settle_deadzone_deg or abs_az > capture_cone_deg:
        return None
    axis = 'yaw_right' if az > 0.0 else 'yaw_left'
    # Account for Odyssey's ~60ms initial digital key ramp before steady angular velocity kicks in
    dur = 0.060 + abs_az * 0.0038
    dur = max(ONFOOT_PULSE_MIN_S, min(ONFOOT_PULSE_MAX_S, dur))
    return axis, round(dur, 4)


class OnFootAlignAssist:
    """Thread-safe plain-arrow PWM turn damper + magnetic yaw fine-alignment assist."""

    def __init__(
        self,
        *,
        key_sender: Callable[[str, tuple[str, ...], float], bool],
        human_input_probe: Callable[[], tuple[bool, int]] | None = None,
        damper_probe: Callable[[], tuple[str | None, str | None, float]] | None = None,
        damper_wake: threading.Event | None = None,
        bindings: dict | None = None,
        clock_ns: Callable[[], int] = time.perf_counter_ns,
        capture_cone_deg: float = ONFOOT_CAPTURE_CONE_DEG,
        settle_deadzone_deg: float = ONFOOT_SETTLE_DEADZONE_DEG,
        start_thread: bool = True,
    ) -> None:
        self._key_sender = key_sender
        self._human_input_probe = human_input_probe
        self._damper_probe = damper_probe
        self.damper_wake = damper_wake if damper_wake is not None else threading.Event()
        self._clock_ns = clock_ns
        self._capture_cone_deg = float(capture_cone_deg)
        self._settle_deadzone_deg = float(settle_deadzone_deg)
        self._steering_keys = resolve_onfoot_turn_keys(bindings)
        self._start_thread = bool(start_thread)

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._enabled = False
        self._damper_enabled = False
        self._foreground = False
        self._menu_open = False
        self._dashboard_open = False
        self._interact_ready = False
        self._suspended = False

        self._target_id: str | None = None
        self._target_az_deg: float | None = None
        self._target_updated_ns: int = 0
        self._speech_quiet_until_ns: int = 0

        self._last_auto_pulse_s: float | None = None
        self._last_damper_pulse_end_s: float = -10.0
        self._last_damper_gap_s: float = DAMPER_GAP_S
        self._tuned_yaw_pulse_s: float = DAMPER_HOLD_INIT_YAW_S
        self._tuned_yaw_gap_s: float = DAMPER_GAP_S
        self._heading_history: deque[tuple[float, float]] = deque(maxlen=12)
        self._last_measured_yaw_dps: float | None = None
        self._last_governor_tune_s: float = -10.0
        self._damper_hold_axis: str | None = None
        self._damper_hold_streak: int = 0
        self._last_manual_turn_ns: int = 0
        self._last_damper_release_seen: float = 0.0
        self._prev_abs_az: float | None = None
        self._stall_streak = 0
        self._backoff_until = 0.0
        self._pulse_count = 0
        self._manual_pulse_count = 0

    def set_bindings(self, bindings: dict | None) -> None:
        with self._lock:
            self._steering_keys = resolve_onfoot_turn_keys(bindings)

    def _ensure_thread_locked(self) -> None:
        if (
            self._start_thread
            and (self._enabled or self._damper_enabled)
            and (self._thread is None or not self._thread.is_alive())
        ):
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name='elite-onfoot-align', daemon=True,
            )
            self._thread.start()

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._stall_streak = 0
                self._prev_abs_az = None
            self._ensure_thread_locked()
        self.damper_wake.set()

    def set_damper_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._damper_enabled = bool(enabled)
            self._ensure_thread_locked()
        self.damper_wake.set()

    def update_context(
        self,
        *,
        foreground: bool | None = None,
        menu_open: bool | None = None,
        dashboard_open: bool | None = None,
        interact_ready: bool | None = None,
        suspended: bool | None = None,
    ) -> None:
        with self._lock:
            if foreground is not None:
                self._foreground = bool(foreground)
            if menu_open is not None:
                self._menu_open = bool(menu_open)
            if dashboard_open is not None:
                self._dashboard_open = bool(dashboard_open)
            if interact_ready is not None:
                self._interact_ready = bool(interact_ready)
            if suspended is not None:
                self._suspended = bool(suspended)
        self.damper_wake.set()

    def pause_for_speech(self, text_or_len: str | int, *, min_s: float = 0.65, max_s: float = 4.5) -> None:
        """Defer magnetic auto-align pulses while NVDA speaks (manual arrow turns stay immediate)."""
        chars = len(text_or_len) if isinstance(text_or_len, str) else int(text_or_len)
        if chars <= 0:
            return
        dur_s = max(float(min_s), min(float(max_s), chars * 0.08 + 0.55))
        until_ns = self._clock_ns() + int(dur_s * 1_000_000_000)
        with self._lock:
            if until_ns > self._speech_quiet_until_ns:
                self._speech_quiet_until_ns = until_ns

    def recently_pulsed(self, window_s: float = 0.25) -> bool:
        """True if magnetic auto-align sent a yaw pulse within ``window_s`` (excludes manual damper turns)."""
        with self._lock:
            if self._last_auto_pulse_s is None:
                return False
            now_s = self._clock_ns() / 1_000_000_000.0
            return (now_s - self._last_auto_pulse_s) <= float(window_s)

    def update_heading(self, heading_deg: float | None) -> None:
        """Feed live player heading (deg) to govern held damper speed near ~45 deg/s."""
        if heading_deg is None:
            return
        now_s = self._clock_ns() / 1_000_000_000.0
        h = float(heading_deg) % 360.0
        with self._lock:
            self._heading_history.append((now_s, h))
            if self._damper_hold_axis not in ('yaw_left', 'yaw_right') or self._damper_hold_streak < 2:
                return
            # Find an earlier sample within [0.14s, 0.40s] during this continuous hold
            ref = None
            for ht, hh in self._heading_history:
                dt = now_s - ht
                if _DAMPER_VEL_MIN_DT_S <= dt <= _DAMPER_VEL_MAX_DT_S:
                    ref = (ht, hh)
                    break
            if ref is None:
                return
            dt = now_s - ref[0]
            delta = abs(((h - ref[1] + 180.0) % 360.0) - 180.0)
            dps = delta / dt
            self._last_measured_yaw_dps = round(dps, 1)
            if (now_s - self._last_governor_tune_s) < 0.15:
                return
            self._last_governor_tune_s = now_s
            if dps > DAMPER_TARGET_HIGH_DPS:
                self._tuned_yaw_pulse_s = max(DAMPER_HOLD_MIN_YAW_S, round(self._tuned_yaw_pulse_s - 0.010, 4))
                self._tuned_yaw_gap_s = min(DAMPER_HOLD_MAX_GAP_S, round(self._tuned_yaw_gap_s + 0.008, 4))
            elif dps < DAMPER_TARGET_LOW_DPS:
                self._tuned_yaw_pulse_s = min(DAMPER_HOLD_MAX_YAW_S, round(self._tuned_yaw_pulse_s + 0.012, 4))
                self._tuned_yaw_gap_s = max(DAMPER_HOLD_MIN_GAP_S, round(self._tuned_yaw_gap_s - 0.008, 4))

    def update_target(self, target: Any | None) -> None:
        with self._lock:
            if target is None:
                self._target_id = None
                self._target_az_deg = None
                self._stall_streak = 0
                self._prev_abs_az = None
                return
            tid = getattr(target, 'target_id', None)
            az = _norm_az(getattr(target, 'azimuth_deg', 180.0))
            if tid != self._target_id or abs(az) > self._capture_cone_deg:
                self._stall_streak = 0
                self._prev_abs_az = None
            self._target_id = tid
            self._target_az_deg = az
            self._target_updated_ns = self._clock_ns()
        self.damper_wake.set()

    def _step_internal(self) -> tuple[tuple[str, float] | None, float]:
        """Evaluate manual damper + magnetic settle; returns ``(emitted_pulse_or_None, next_wait_s)``."""
        send_spec: tuple[bool, str, str, tuple[str, ...], float] | None = None
        next_wait_s = 0.20

        with self._lock:
            now_ns = self._clock_ns()
            now_s = now_ns / 1_000_000_000.0
            can_turn_context = (
                self._foreground
                and not self._menu_open
                and not self._dashboard_open
                and not self._suspended
            )

            # Priority 1: Player-held/tapped plain arrow damper (progressive tap -> brisk hold)
            held_axis: str | None = None
            planned_gap_s = DAMPER_GAP_S
            if self._damper_enabled and can_turn_context and self._damper_probe is not None:
                held_axis, tap_axis, rel_mono = self._damper_probe()
                if rel_mono > self._last_damper_release_seen:
                    self._last_damper_release_seen = rel_mono
                    self._last_manual_turn_ns = now_ns
                active_axis = tap_axis or held_axis
                if active_axis is not None:
                    self._stall_streak = 0
                    self._prev_abs_az = None
                    self._last_manual_turn_ns = now_ns
                    if tap_axis is not None or active_axis != self._damper_hold_axis:
                        self._damper_hold_axis = active_axis
                        self._damper_hold_streak = 0
                        self._heading_history.clear()
                    if active_axis in self._steering_keys:
                        gap_elapsed = now_s - self._last_damper_pulse_end_s
                        req_gap = self._last_damper_gap_s
                        if tap_axis is not None or gap_elapsed >= req_gap:
                            key, mods = self._steering_keys[active_axis]
                            dur, planned_gap_s = compute_damper_pulse_timing(
                                active_axis,
                                self._damper_hold_streak,
                                tuned_yaw_pulse_s=self._tuned_yaw_pulse_s,
                                tuned_yaw_gap_s=self._tuned_yaw_gap_s,
                            )
                            send_spec = (True, active_axis, key, mods, dur)
                            next_wait_s = planned_gap_s
                        else:
                            next_wait_s = max(0.005, req_gap - gap_elapsed)
                else:
                    self._damper_hold_axis = None
                    self._damper_hold_streak = 0
                    if self._enabled:
                        next_wait_s = 0.035
            else:
                self._damper_hold_axis = None
                self._damper_hold_streak = 0

            # Priority 2: Subtle magnetic yaw settle (only when beacon active & player is not steering)
            if (
                send_spec is None
                and held_axis is None
                and self._enabled
                and can_turn_context
                and not self._interact_ready
            ):
                next_wait_s = 0.035
                manual_recent = (
                    self._last_manual_turn_ns > 0
                    and (now_ns - self._last_manual_turn_ns) < int(ONFOOT_HUMAN_IDLE_DELAY_S * 1_000_000_000)
                )
                if (
                    not manual_recent
                    and now_s >= self._backoff_until
                    and now_ns >= self._speech_quiet_until_ns
                    and self._target_az_deg is not None
                    and (now_ns - self._target_updated_ns) <= int(ONFOOT_FRESH_TARGET_MAX_AGE_S * 1_000_000_000)
                    and (self._last_auto_pulse_s is None or (now_s - self._last_auto_pulse_s) >= ONFOOT_PULSE_SETTLE_S)
                ):
                    human_busy = False
                    if self._human_input_probe is not None:
                        keys_held, last_human_ns = self._human_input_probe()
                        if keys_held:
                            self._stall_streak = 0
                            self._prev_abs_az = None
                            human_busy = True
                        elif last_human_ns > 0 and (now_ns - last_human_ns) < int(ONFOOT_HUMAN_IDLE_DELAY_S * 1_000_000_000):
                            human_busy = True
                    if not human_busy:
                        decision = compute_onfoot_align_pulse(
                            self._target_az_deg,
                            capture_cone_deg=self._capture_cone_deg,
                            settle_deadzone_deg=self._settle_deadzone_deg,
                        )
                        if decision is None:
                            self._stall_streak = 0
                            self._prev_abs_az = None
                        else:
                            abs_az = abs(self._target_az_deg)
                            stalled = False
                            if self._prev_abs_az is not None:
                                if abs_az >= self._prev_abs_az - 0.8:
                                    self._stall_streak += 1
                                    if self._stall_streak >= ONFOOT_STALL_LIMIT:
                                        self._backoff_until = now_s + ONFOOT_STALL_BACKOFF_S
                                        self._stall_streak = 0
                                        self._prev_abs_az = None
                                        stalled = True
                                else:
                                    self._stall_streak = 0
                            if not stalled:
                                self._prev_abs_az = abs_az
                                axis, dur = decision
                                key, mods = self._steering_keys[axis]
                                send_spec = (False, axis, key, mods, dur)

        if send_spec is None:
            return None, next_wait_s

        is_manual, axis, key, mods, dur = send_spec
        sent = False
        try:
            sent = bool(self._key_sender(key, mods, dur))
        except Exception:
            sent = False

        done_ns = self._clock_ns()
        done_s = done_ns / 1_000_000_000.0
        with self._lock:
            if is_manual:
                self._last_damper_pulse_end_s = done_s
                self._last_damper_gap_s = planned_gap_s
                self._last_manual_turn_ns = done_ns
                if sent:
                    self._manual_pulse_count += 1
                    self._damper_hold_streak = min(20, self._damper_hold_streak + 1)
                    return (f'damper:{axis}', dur), planned_gap_s
                return None, planned_gap_s
            self._last_auto_pulse_s = done_s
            if sent:
                self._pulse_count += 1
                return (axis, dur), 0.035
            return None, 0.035

    def step_once(self) -> tuple[str, float] | None:
        """Evaluate current state and emit at most one yaw/pitch micro-pulse if safe."""
        result, _wait = self._step_internal()
        return result

    def _run(self) -> None:
        while not self._stop.is_set():
            self.damper_wake.clear()
            _res, wait_s = self._step_internal()
            if self._stop.is_set():
                return
            self.damper_wake.wait(max(0.005, min(0.25, wait_s)))

    def status(self) -> dict[str, Any]:
        with self._lock:
            now_s = self._clock_ns() / 1_000_000_000.0
            return {
                'enabled': self._enabled,
                'damper_enabled': self._damper_enabled,
                'manual_pulse_count': self._manual_pulse_count,
                'pulse_count': self._pulse_count,
                'measured_yaw_dps': self._last_measured_yaw_dps,
                'tuned_pulse_ms': round(self._tuned_yaw_pulse_s * 1000.0, 1),
                'tuned_gap_ms': round(self._tuned_yaw_gap_s * 1000.0, 1),
                'stall_streak': self._stall_streak,
                'backing_off': now_s < self._backoff_until,
            }

    def close(self) -> None:
        with self._lock:
            self._enabled = False
            self._damper_enabled = False
            self._stop.set()
            thread = self._thread
            self._thread = None
        self.damper_wake.set()
        if thread is not None and thread.is_alive():
            thread.join(0.5)
