"""Odyssey on-foot steering controller: Tier 1 native sensitivity + Tier 2 opt-in world-anchored arcs.

1. **Tier 1 (Default — Zero Synthetic Auto-Turns):** Pure manual keyboard look/walk backed by
   native ``<HumanoidRotateSensitivity>`` / ``<HumanoidPitchSensitivity>``. PWM arrow damper
   is OFF by default and circular entry arcs are forbidden.
2. **Tier 2 (Opt-In ``on_foot_auto_steer`` while holding W):** World-anchored curvature
   feedforward (``omega_assist_max`` 35..45 deg/s, ``R_arc = max(3.0, v / rad(omega_max))``),
   open-field ``45..60 deg`` entry arcs + pre-planned ``45..90 deg`` corner fillets, ``0 ms``
   immediate manual yield, and camera-yaw stall guard (``|measured_camera_dyaw|``).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import threading
import time
from typing import Any, Callable

from elite_access.onfoot_preset_specs import (
    DAMPER_GAP_S,
    DAMPER_HOLD_INIT_PITCH_S,
    DAMPER_HOLD_INIT_YAW_S,
    DAMPER_HOLD_MAX_GAP_S,
    DAMPER_HOLD_MAX_YAW_S,
    DAMPER_HOLD_MIN_GAP_S,
    DAMPER_HOLD_MIN_YAW_S,
    DAMPER_PULSE_PITCH_S,
    DAMPER_PULSE_YAW_S,
    DAMPER_TARGET_HIGH_DPS,
    DAMPER_TARGET_LOW_DPS,
    DAMPER_TARGET_YAW_DPS,
    DEFAULT_ONFOOT_TURN_KEYS,
    DEFAULT_ONFOOT_YAW_KEYS,
    ONFOOT_CAPTURE_CONE_DEG,
    ONFOOT_FRESH_TARGET_MAX_AGE_S,
    ONFOOT_HUMAN_IDLE_DELAY_S,
    ONFOOT_PULSE_MAX_S,
    ONFOOT_PULSE_MIN_S,
    ONFOOT_PULSE_SETTLE_S,
    ONFOOT_SETTLE_DEADZONE_DEG,
    ONFOOT_STALL_BACKOFF_S,
    ONFOOT_STALL_LIMIT,
    ONFOOT_STALL_MIN_CAM_DYAW_DEG,
    _norm_az,
    compute_damper_pulse_timing,
    compute_onfoot_align_pulse,
    compute_pose_yaw_deg,
    resolve_onfoot_move_vks,
    resolve_onfoot_repeat_vks,
    resolve_onfoot_turn_keys,
    resolve_onfoot_turn_vk_map,
    resolve_onfoot_walk_vks,
    resolve_onfoot_yaw_keys,
)

TIER2_OMEGA_MIN_DPS = 35.0
TIER2_OMEGA_MAX_DPS = 45.0
TIER2_OMEGA_DEFAULT_DPS = 40.0
TIER2_MIN_ARC_RADIUS_M = 3.0
TIER2_MIN_SPEED_M_S = 0.4
TIER2_MIN_WALL_CLEAR_M = 0.85
TIER2_OPEN_ARC_MIN_AZ_DEG = 45.0
TIER2_OPEN_ARC_MAX_AZ_DEG = 60.0
TIER2_FILLET_MIN_ANGLE_DEG = 45.0
TIER2_FILLET_MAX_ANGLE_DEG = 90.0
TIER2_FILLET_ENTRY_ALIGN_MAX_DEG = 15.0

_DAMPER_VEL_MIN_DT_S = 0.14
_DAMPER_VEL_MAX_DT_S = 0.45

_FINE_TURN_MOUSE_BASE_YAW = 56.0
_FINE_TURN_MOUSE_BASE_PITCH = 42.0
_FINE_TURN_KEY_YAW_S = 0.032
_FINE_TURN_KEY_PITCH_S = 0.025
FINE_TURN_ACTION_MAP: dict[str, tuple[str, str, int]] = {
    'fine_turn_left': ('HumanoidRotateLeftButton', 'yaw', -1),
    'fine_turn_right': ('HumanoidRotateRightButton', 'yaw', +1),
    'fine_pitch_up': ('HumanoidPitchUpButton', 'pitch', -1),
    'fine_pitch_down': ('HumanoidPitchDownButton', 'pitch', +1),
}


def clamp_omega_assist_dps(omega_dps: float) -> float:
    return max(TIER2_OMEGA_MIN_DPS, min(TIER2_OMEGA_MAX_DPS, float(omega_dps)))


def compute_world_arc_radius_m(
    speed_m_s: float,
    omega_assist_max_dps: float = TIER2_OMEGA_DEFAULT_DPS,
) -> float:
    """Compute world-anchored circular arc radius ``R_arc = max(3.0, v / rad(omega_assist_max))``."""
    omega_rad = math.radians(clamp_omega_assist_dps(omega_assist_max_dps))
    return max(TIER2_MIN_ARC_RADIUS_M, max(0.0, float(speed_m_s)) / max(1e-4, omega_rad))


def check_open_field_arc_feasible(
    az_deg: float,
    speed_m_s: float,
    *,
    lateral_clear_m: float,
    sample_clearances_m: tuple[float, ...] = (),
    omega_assist_max_dps: float = TIER2_OMEGA_DEFAULT_DPS,
) -> tuple[bool, float]:
    """Check if Tier 2 open-field circular entry arc (45..60 deg) clears walls safely."""
    a = abs(_norm_az(az_deg))
    r_arc = compute_world_arc_radius_m(speed_m_s, omega_assist_max_dps)
    if a <= TIER2_OPEN_ARC_MIN_AZ_DEG or a > TIER2_OPEN_ARC_MAX_AZ_DEG or float(speed_m_s) < TIER2_MIN_SPEED_M_S:
        return False, r_arc
    needed_lat = r_arc * (1.0 - math.cos(math.radians(a))) + TIER2_MIN_WALL_CLEAR_M
    if float(lateral_clear_m) < needed_lat or any(float(c) < TIER2_MIN_WALL_CLEAR_M for c in sample_clearances_m):
        return False, r_arc
    return True, round(r_arc, 4)


def compute_corner_fillet_geometry(
    corridor_width_m: float,
    r_arc_m: float,
    beta_deg: float,
) -> tuple[float, float]:
    """Return ``(c_inner_m, t_fillet_m)`` for a pre-planned corridor corner fillet."""
    half_b = math.radians(max(1.0, min(175.0, float(beta_deg)))) * 0.5
    cos_hb = max(0.15, math.cos(half_b))
    c_inner = (float(corridor_width_m) * 0.5) / cos_hb - float(r_arc_m) * (1.0 / cos_hb - 1.0)
    return round(c_inner, 4), round(float(r_arc_m) * math.tan(half_b), 4)


def check_corner_fillet_feasible(
    corridor_width_m: float,
    beta_deg: float,
    leg1_az_deg: float,
    speed_m_s: float,
    *,
    omega_assist_max_dps: float = TIER2_OMEGA_DEFAULT_DPS,
) -> tuple[bool, float, float, float]:
    """Check if Tier 2 pre-planned corner fillet (45 < beta <= 90 deg) has >= 0.85m inner clearance."""
    r_arc = compute_world_arc_radius_m(speed_m_s, omega_assist_max_dps)
    c_inner, t_fillet = compute_corner_fillet_geometry(corridor_width_m, r_arc, beta_deg)
    b = float(beta_deg)
    ok = (
        float(speed_m_s) >= TIER2_MIN_SPEED_M_S
        and TIER2_FILLET_MIN_ANGLE_DEG < b <= TIER2_FILLET_MAX_ANGLE_DEG
        and abs(_norm_az(leg1_az_deg)) <= TIER2_FILLET_ENTRY_ALIGN_MAX_DEG
        and c_inner >= TIER2_MIN_WALL_CLEAR_M
    )
    return ok, round(r_arc, 4), c_inner, t_fillet


@dataclass(frozen=True)
class WorldArcAnchor:
    """Fixed world-space circular arc anchor (prevents vanishing-carrot paradox)."""

    center_xz: tuple[float, float]
    radius_m: float
    turn_sign: int
    start_xz: tuple[float, float]
    end_xz: tuple[float, float]

    def tangent_heading_at_xz(self, pos_xz: tuple[float, float]) -> tuple[float, float]:
        rx, rz = pos_xz[0] - self.center_xz[0], pos_xz[1] - self.center_xz[1]
        mag = math.hypot(rx, rz)
        if mag < 1e-4:
            dx, dz = self.end_xz[0] - self.start_xz[0], self.end_xz[1] - self.start_xz[1]
            m = max(1e-4, math.hypot(dx, dz))
            return (dx / m, dz / m)
        ux, uz = rx / mag, rz / mag
        return (uz, -ux) if self.turn_sign >= 0 else (-uz, ux)

    def curvature_inv_m(self) -> float:
        return (1.0 if self.turn_sign >= 0 else -1.0) / max(TIER2_MIN_ARC_RADIUS_M, self.radius_m)


def build_world_arc_anchor(
    start_xz: tuple[float, float],
    fwd_xz: tuple[float, float],
    turn_sign: int,
    radius_m: float,
    arc_angle_deg: float,
) -> WorldArcAnchor:
    """Anchor a circular arc strictly in world XZ coordinates at entry time."""
    fm = max(1e-4, math.hypot(fwd_xz[0], fwd_xz[1]))
    fx, fz = fwd_xz[0] / fm, fwd_xz[1] / fm
    rx, rz = fz, -fx
    sgn = 1 if turn_sign >= 0 else -1
    r = max(TIER2_MIN_ARC_RADIUS_M, float(radius_m))
    cx, cz = start_xz[0] + sgn * rx * r, start_xz[1] + sgn * rz * r
    ang = math.radians(abs(float(arc_angle_deg))) * sgn
    ox, oz = start_xz[0] - cx, start_xz[1] - cz
    ca, sa = math.cos(ang), math.sin(ang)
    return WorldArcAnchor(
        center_xz=(cx, cz), radius_m=r, turn_sign=sgn,
        start_xz=start_xz, end_xz=(cx + ox * ca + oz * sa, cz - ox * sa + oz * ca),
    )


def compute_tier2_feedforward_omega_dps(
    speed_m_s: float,
    curvature_inv_m: float,
    heading_err_deg: float,
    heading_err_rate_dps: float = 0.0,
    *,
    omega_assist_max_dps: float = TIER2_OMEGA_DEFAULT_DPS,
) -> float:
    """Compute bounded world-anchored curvature feedforward + PD heading rate (deg/s)."""
    ff_dps = math.degrees(max(0.0, float(speed_m_s)) * float(curvature_inv_m))
    omega = ff_dps + 1.4 * float(heading_err_deg) - 0.15 * float(heading_err_rate_dps)
    cap = clamp_omega_assist_dps(omega_assist_max_dps)
    return max(-cap, min(cap, omega))


def filter_deferred_fillet_speech(runtime: Any, pending: list, of_align: Any) -> list:
    """Defer non-urgent speech during active Tier 2 keyboard fillets and flush safely once clear."""
    deferred_buf = getattr(runtime, '_deferred_onfoot_speech', None)
    fillet_active = bool(
        of_align is not None
        and callable(getattr(of_align, 'is_active_fillet', None))
        and of_align.is_active_fillet()
    )
    now_m = time.monotonic()
    if fillet_active and pending:
        kept = []
        if not isinstance(deferred_buf, list):
            deferred_buf = []
            runtime._deferred_onfoot_speech = deferred_buf
        for msg in pending:
            is_urgent = getattr(msg, 'priority', 0) >= 80 or (
                msg.lease is not None and msg.lease.scope == 'current_menu'
            )
            if is_urgent:
                kept.append(msg)
            else:
                deferred_buf.append((now_m, msg))
        if len(deferred_buf) > 8:
            del deferred_buf[:-8]
        return kept
    if isinstance(deferred_buf, list) and deferred_buf:
        flushed = [m for ts, m in deferred_buf if (now_m - ts) <= 2.0 and runtime.message_is_current(m)]
        deferred_buf.clear()
        if flushed:
            return flushed + pending
    return pending


def execute_onfoot_fine_turn(runtime: Any, action: str) -> None:
    """Execute one legacy Shift+Arrow fine camera turn if explicitly triggered."""
    from .ui import UIProvider
    from .windows import InputGuard, foreground_pid

    spec = FINE_TURN_ACTION_MAP.get(action)
    if spec is None or getattr(runtime, 'engine', None) is None:
        return
    if (
        runtime.stop.is_set()
        or not runtime.state.get('product_running')
        or runtime.retained_game().get('status') != 'running'
    ):
        return
    game = runtime.state.get('game')
    gui_val = runtime._read_valid_state('navigation.gui_focus')
    gui_focus = gui_val if type(gui_val) is int else None
    if not isinstance(game, dict) or foreground_pid() != game.get('pid') or runtime._is_onfoot_menu_open(gui_focus):
        return

    bind_action, axis, direction = spec
    bindings = runtime.bindings if isinstance(runtime.bindings, dict) else {}
    mouse_cfg = bindings.get('on_foot_mouse_look') if isinstance(bindings.get('on_foot_mouse_look'), dict) else {}
    x_mode, y_mode = str(mouse_cfg.get('x_mode') or ''), str(mouse_cfg.get('y_mode') or '')
    try:
        sens = float(mouse_cfg.get('sensitivity', 3.0))
    except (TypeError, ValueError):
        sens = 3.0
    sens = max(0.5, min(20.0, sens))

    guard = InputGuard(game, runtime.stop)
    sent_method = ''
    try:
        if axis == 'yaw' and x_mode == 'Bindings_MouseYaw':
            step = max(18, min(140, int(round(_FINE_TURN_MOUSE_BASE_YAW * 3.0 / sens))))
            guard.move_mouse(direction * step, 0)
            sent_method = f'mouse_yaw:{direction * step}'
        elif axis == 'pitch' and y_mode == 'Bindings_MousePitch':
            step = max(14, min(110, int(round(_FINE_TURN_MOUSE_BASE_PITCH * 3.0 / sens))))
            guard.move_mouse(0, direction * step)
            sent_method = f'mouse_pitch:{direction * step}'
        else:
            on_foot_actions = bindings.get('actions_by_context', {}).get('on_foot', {})
            entries = on_foot_actions.get(bind_action) if isinstance(on_foot_actions, dict) else None
            entry = entries[0] if isinstance(entries, list) and entries and isinstance(entries[0], dict) else None
            if entry is None or not entry.get('key'):
                return
            pulse_s = _FINE_TURN_KEY_YAW_S if axis == 'yaw' else _FINE_TURN_KEY_PITCH_S
            guard.press(entry['key'], list(entry.get('modifiers') or []), seconds=pulse_s)
            sent_method = f"key_pulse:{entry['key']}:{pulse_s:.3f}s"
    except Exception:
        return

    runtime.record('system', 'onfoot_fine_turn', {'action': action, 'method': sent_method})
    if not runtime.stop.wait(0.04) and isinstance(runtime.provider, UIProvider):
        fresh = runtime.provider.request_humanoid_snapshot(timeout=0.18)
        if not runtime._refresh_owner_after_blocking_call() or fresh is None:
            return
        runtime._latest_humanoid_snap = fresh
        runtime.onfoot_scanner.update_snapshot(fresh)
        active_beacon = bool(runtime.onfoot_scanner.beacon_enabled and fresh.on_foot)
        tracked = runtime.onfoot_scanner.tracked_target() if active_beacon else None
        guidance = runtime._compute_path_guidance(tracked, snapshot=fresh) if tracked is not None else None
        interact_ready = runtime._is_interact_prompt_ready(fresh, tracked) if tracked is not None else False
        eg = getattr(runtime, '_onfoot_elevator_exit', None)
        exit_tgt = eg.current_target(fresh) if (not active_beacon and eg is not None and eg.active) else None
        beacon = getattr(runtime, 'onfoot_beacon', None)
        if beacon is not None and (active_beacon or exit_tgt is not None):
            steer_tgt = (guidance.steer_target if guidance is not None else tracked) if active_beacon else exit_tgt
            ft_inter = guidance.intermediate_waypoint_count if (active_beacon and guidance is not None) else 0
            ft_blk, ft_sign = runtime._lead_guide_clearance_hints(
                fresh, runtime._latest_humanoid_navmesh(), runtime._ensure_onfoot_detour_tracker(), steer_tgt, inter_cnt=ft_inter,
            )
            beacon.update_target(
                steer_tgt, hard_suppressed=False, directional_muted=interact_ready,
                forward_blocked=ft_blk, preferred_turn_sign=ft_sign,
            )
            if not interact_ready:
                beacon.trigger_immediate()
        events = runtime.onfoot_monitor.update(
            fresh, menu_open=False, foreground=True, tracked_target=tracked,
            guidance=guidance, navmesh=runtime._latest_humanoid_navmesh(),
        )
        if events.play_arrival_cue:
            runtime._ensure_onfoot_beacon().play_arrival_cue()
        runtime._deliver_onfoot_texts(list(events.messages), 'onfoot:fine')


class OnFootSteeringAssist:
    """Thread-safe Tier 1 (pure manual) / Tier 2 (opt-in world-anchored) on-foot steering controller."""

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
        tier2_auto_steer: bool = False,
        omega_assist_max_dps: float = TIER2_OMEGA_DEFAULT_DPS,
        allow_legacy_settle: bool = False,
    ) -> None:
        self._key_sender, self._human_input_probe, self._damper_probe = key_sender, human_input_probe, damper_probe
        self.damper_wake = damper_wake if damper_wake is not None else threading.Event()
        self._clock_ns = clock_ns
        self._capture_cone_deg, self._settle_deadzone_deg = float(capture_cone_deg), float(settle_deadzone_deg)
        self._steering_keys = resolve_onfoot_turn_keys(bindings)
        self._start_thread, self._tier2_auto_steer = bool(start_thread), bool(tier2_auto_steer)
        self._omega_assist_max_dps = clamp_omega_assist_dps(omega_assist_max_dps)
        self._allow_legacy_settle = bool(allow_legacy_settle)

        self._lock, self._stop = threading.Lock(), threading.Event()
        self._thread: threading.Thread | None = None
        self._enabled = self._damper_enabled = self._foreground = self._menu_open = False
        self._dashboard_open = self._interact_ready = self._suspended = False
        self._target_id: str | None = None
        self._target_az_deg: float | None = None
        self._target_updated_ns = self._speech_quiet_until_ns = 0
        self._forward_walk_held = False
        self._player_speed_m_s = self._lateral_clear_m = 0.0
        self._player_xz: tuple[float, float] | None = None
        self._player_fwd_xz: tuple[float, float] | None = None
        self._world_arc: WorldArcAnchor | None = None
        self._active_fillet = False
        self._last_auto_pulse_s: float | None = None
        self._last_damper_pulse_end_s, self._last_damper_gap_s = -10.0, DAMPER_GAP_S
        self._tuned_yaw_pulse_s, self._tuned_yaw_gap_s = DAMPER_HOLD_INIT_YAW_S, DAMPER_GAP_S
        self._heading_history: deque[tuple[float, float]] = deque(maxlen=12)
        self._last_cam_yaw_deg = self._prev_pulse_cam_yaw_deg = self._last_measured_yaw_dps = None
        self._last_governor_tune_s = -10.0
        self._damper_hold_axis: str | None = None
        self._damper_hold_streak = self._last_manual_turn_ns = self._stall_streak = 0
        self._pulse_count = self._manual_pulse_count = 0
        self._last_damper_release_seen = self._backoff_until = 0.0
        self._prev_abs_az: float | None = None

    def _clear_arc_and_stall_locked(self) -> None:
        self._stall_streak = 0
        self._prev_abs_az = self._prev_pulse_cam_yaw_deg = self._world_arc = None
        self._active_fillet = False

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
            self._thread = threading.Thread(target=self._run, name='elite-onfoot-steering', daemon=True)
            self._thread.start()

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._clear_arc_and_stall_locked()
            self._ensure_thread_locked()
        self.damper_wake.set()

    def set_tier2_auto_steer(self, enabled: bool) -> None:
        with self._lock:
            self._tier2_auto_steer = bool(enabled)
            if not self._tier2_auto_steer:
                self._clear_arc_and_stall_locked()
        self.damper_wake.set()

    def set_damper_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._damper_enabled = bool(enabled)
            self._ensure_thread_locked()
        self.damper_wake.set()

    def is_active_fillet(self) -> bool:
        with self._lock:
            return bool(self._active_fillet and self._tier2_auto_steer and self._enabled)

    def update_context(
        self,
        *,
        foreground: bool | None = None,
        menu_open: bool | None = None,
        dashboard_open: bool | None = None,
        interact_ready: bool | None = None,
        suspended: bool | None = None,
        forward_walk_held: bool | None = None,
        speed_m_s: float | None = None,
        lateral_clear_m: float | None = None,
        pose: Any | None = None,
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
            if forward_walk_held is not None:
                self._forward_walk_held = bool(forward_walk_held)
                if not self._forward_walk_held:
                    self._world_arc = None
                    self._active_fillet = False
            if speed_m_s is not None:
                self._player_speed_m_s = max(0.0, float(speed_m_s))
            if lateral_clear_m is not None:
                self._lateral_clear_m = max(0.0, float(lateral_clear_m))
            if pose is not None:
                wp, fwd = getattr(pose, 'world_pos', None), getattr(pose, 'forward', None)
                if wp is not None and len(wp) >= 3:
                    self._player_xz = (float(wp[0]), float(wp[2]))
                if fwd is not None and len(fwd) >= 3:
                    self._player_fwd_xz = (float(fwd[0]), float(fwd[2]))
                yaw = compute_pose_yaw_deg(pose)
                if yaw is not None:
                    self._last_cam_yaw_deg = yaw
        self.damper_wake.set()

    def pause_for_speech(self, text_or_len: str | int, *, min_s: float = 0.65, max_s: float = 4.5) -> None:
        chars = len(text_or_len) if isinstance(text_or_len, str) else int(text_or_len)
        if chars <= 0:
            return
        dur_s = max(float(min_s), min(float(max_s), chars * 0.08 + 0.55))
        until_ns = self._clock_ns() + int(dur_s * 1_000_000_000)
        with self._lock:
            if until_ns > self._speech_quiet_until_ns:
                self._speech_quiet_until_ns = until_ns

    def recently_pulsed(self, window_s: float = 0.25) -> bool:
        with self._lock:
            if self._last_auto_pulse_s is None:
                return False
            return ((self._clock_ns() / 1_000_000_000.0) - self._last_auto_pulse_s) <= float(window_s)

    def update_heading(self, heading_deg: float | None) -> None:
        """Feed live camera yaw (deg) for stall detection and optional damper governor."""
        if heading_deg is None or not math.isfinite(heading_deg):
            return
        now_s = self._clock_ns() / 1_000_000_000.0
        h = float(heading_deg) % 360.0
        with self._lock:
            self._last_cam_yaw_deg = h
            self._heading_history.append((now_s, h))
            if self._damper_hold_axis not in ('yaw_left', 'yaw_right') or self._damper_hold_streak < 2:
                return
            ref = next(((ht, hh) for ht, hh in self._heading_history if _DAMPER_VEL_MIN_DT_S <= (now_s - ht) <= _DAMPER_VEL_MAX_DT_S), None)
            if ref is None:
                return
            dps = abs(_norm_az(h - ref[1])) / (now_s - ref[0])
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
                self._target_id = self._target_az_deg = None
                self._clear_arc_and_stall_locked()
                return
            tid = getattr(target, 'target_id', None)
            az = _norm_az(getattr(target, 'azimuth_deg', 180.0))
            if tid != self._target_id or abs(az) > self._capture_cone_deg:
                self._stall_streak = 0
                self._prev_abs_az = self._prev_pulse_cam_yaw_deg = None
            if tid != self._target_id:
                self._world_arc = None
                self._active_fillet = False
            self._target_id, self._target_az_deg, self._target_updated_ns = tid, az, self._clock_ns()
        self.damper_wake.set()

    def _compute_tier2_pulse_locked(self) -> tuple[str, float] | None:
        if not (self._tier2_auto_steer and self._forward_walk_held) or self._target_az_deg is None:
            self._world_arc = None
            self._active_fillet = False
            return None
        az, abs_az = self._target_az_deg, abs(self._target_az_deg)
        if abs_az <= self._settle_deadzone_deg:
            self._world_arc = None
            self._active_fillet = False
            return None
        if TIER2_OPEN_ARC_MIN_AZ_DEG < abs_az <= TIER2_OPEN_ARC_MAX_AZ_DEG:
            feasible, r_arc = check_open_field_arc_feasible(
                az, self._player_speed_m_s, lateral_clear_m=self._lateral_clear_m,
                omega_assist_max_dps=self._omega_assist_max_dps,
            )
            if not feasible:
                self._world_arc = None
                self._active_fillet = False
                return None
            if self._world_arc is None and self._player_xz is not None and self._player_fwd_xz is not None:
                self._world_arc = build_world_arc_anchor(
                    self._player_xz, self._player_fwd_xz, (1 if az > 0.0 else -1), r_arc, abs_az,
                )
            self._active_fillet = True
            curv = (1.0 if az > 0.0 else -1.0) / max(TIER2_MIN_ARC_RADIUS_M, r_arc)
            err_deg = az
            if self._world_arc is not None and self._player_xz is not None and self._player_fwd_xz is not None:
                tx, tz = self._world_arc.tangent_heading_at_xz(self._player_xz)
                fx, fz = self._player_fwd_xz
                fm = max(1e-4, math.hypot(fx, fz))
                fx, fz = fx / fm, fz / fm
                err_deg = math.degrees(math.atan2(fz * tx - fx * tz, max(-1.0, min(1.0, fx * tx + fz * tz))))
                curv = self._world_arc.curvature_inv_m()
            omega = compute_tier2_feedforward_omega_dps(
                self._player_speed_m_s, curv, err_deg, omega_assist_max_dps=self._omega_assist_max_dps,
            )
            if abs(omega) < 2.0:
                return None
            return ('yaw_right' if omega > 0.0 else 'yaw_left'), round(max(ONFOOT_PULSE_MIN_S, min(ONFOOT_PULSE_MAX_S, 0.055 + abs(omega) * 0.0020)), 4)
        self._world_arc = None
        self._active_fillet = False
        if abs_az <= TIER2_OPEN_ARC_MIN_AZ_DEG:
            return compute_onfoot_align_pulse(
                az, capture_cone_deg=TIER2_OPEN_ARC_MIN_AZ_DEG, settle_deadzone_deg=self._settle_deadzone_deg,
            )
        return None

    def _check_stall_locked(self, now_s: float) -> bool:
        if self._last_cam_yaw_deg is not None and self._prev_pulse_cam_yaw_deg is not None:
            cam_dyaw = abs(_norm_az(self._last_cam_yaw_deg - self._prev_pulse_cam_yaw_deg))
            self._stall_streak = (self._stall_streak + 1) if cam_dyaw < ONFOOT_STALL_MIN_CAM_DYAW_DEG else 0
        elif self._prev_abs_az is not None and self._target_az_deg is not None:
            self._stall_streak = (self._stall_streak + 1) if abs(self._target_az_deg) >= self._prev_abs_az - 0.8 else 0
        if self._stall_streak >= ONFOOT_STALL_LIMIT:
            self._backoff_until = now_s + ONFOOT_STALL_BACKOFF_S
            self._stall_streak = 0
            self._prev_abs_az = self._prev_pulse_cam_yaw_deg = self._world_arc = None
            self._active_fillet = False
            return True
        return False

    def _step_internal(self) -> tuple[tuple[str, float] | None, float]:
        send_spec: tuple[bool, str, str, tuple[str, ...], float] | None = None
        next_wait_s = 0.20

        with self._lock:
            now_ns = self._clock_ns()
            now_s = now_ns / 1_000_000_000.0
            can_turn_context = self._foreground and not self._menu_open and not self._dashboard_open and not self._suspended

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
                    self._prev_abs_az = self._prev_pulse_cam_yaw_deg = self._world_arc = None
                    self._active_fillet = False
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
                                active_axis, self._damper_hold_streak,
                                tuned_yaw_pulse_s=self._tuned_yaw_pulse_s, tuned_yaw_gap_s=self._tuned_yaw_gap_s,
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

            auto_allowed = self._tier2_auto_steer or self._allow_legacy_settle
            if send_spec is None and held_axis is None and auto_allowed and self._enabled and can_turn_context and not self._interact_ready:
                next_wait_s = 0.035
                human_busy = self._last_manual_turn_ns > 0 and (now_ns - self._last_manual_turn_ns) < int(ONFOOT_HUMAN_IDLE_DELAY_S * 1_000_000_000)
                if not human_busy and self._human_input_probe is not None:
                    keys_held, last_human_ns = self._human_input_probe()
                    if keys_held:
                        self._stall_streak = 0
                        self._prev_abs_az = self._prev_pulse_cam_yaw_deg = self._world_arc = None
                        self._active_fillet = False
                        human_busy = True
                    elif last_human_ns > 0 and (now_ns - last_human_ns) < int(ONFOOT_HUMAN_IDLE_DELAY_S * 1_000_000_000):
                        self._world_arc = None
                        self._active_fillet = False
                        human_busy = True
                if (
                    not human_busy
                    and now_s >= self._backoff_until
                    and now_ns >= self._speech_quiet_until_ns
                    and self._target_az_deg is not None
                    and (now_ns - self._target_updated_ns) <= int(ONFOOT_FRESH_TARGET_MAX_AGE_S * 1_000_000_000)
                    and (self._last_auto_pulse_s is None or (now_s - self._last_auto_pulse_s) >= ONFOOT_PULSE_SETTLE_S)
                ):
                    decision = self._compute_tier2_pulse_locked() if self._tier2_auto_steer else compute_onfoot_align_pulse(
                        self._target_az_deg, capture_cone_deg=self._capture_cone_deg, settle_deadzone_deg=self._settle_deadzone_deg,
                    )
                    if decision is None:
                        self._stall_streak = 0
                        self._prev_abs_az = self._prev_pulse_cam_yaw_deg = None
                    elif not self._check_stall_locked(now_s):
                        self._prev_abs_az = abs(self._target_az_deg)
                        self._prev_pulse_cam_yaw_deg = self._last_cam_yaw_deg
                        axis, dur = decision
                        key, mods = self._steering_keys[axis]
                        send_spec = (False, axis, key, mods, dur)

        if send_spec is None:
            return None, next_wait_s
        is_manual, axis, key, mods, dur = send_spec
        try:
            sent = bool(self._key_sender(key, mods, dur))
        except Exception:
            sent = False
        done_ns = self._clock_ns()
        done_s = done_ns / 1_000_000_000.0
        with self._lock:
            if is_manual:
                self._last_damper_pulse_end_s, self._last_damper_gap_s = done_s, planned_gap_s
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
                'tier2_auto_steer': self._tier2_auto_steer,
                'active_fillet': self._active_fillet,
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
            self._enabled = self._damper_enabled = self._active_fillet = False
            self._world_arc = None
            self._stop.set()
            thread, self._thread = self._thread, None
        self.damper_wake.set()
        if thread is not None and thread.is_alive():
            thread.join(0.5)
