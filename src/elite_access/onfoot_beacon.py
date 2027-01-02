"""A-note baseline Odyssey on-foot audio beacon (1D stereo lead-guide default + 3D HRTF).

Shares the process-global Synthizer WASAPI Context from ``spatial_beacon.py`` via
``onfoot_beacon_audio.py``. Lead-guide default uses Request #67 matched bell tones:
- Center (``|az| <= 6.5°`` / 8.5° hysteresis, clear ahead): A5 (880.0 Hz) center pan, 0.205 s single ping.
- Gentle steer (``<= 45°`` / 38° hysteresis): G#5 (830.6 Hz, -1 semitone) curved pan, 0.205 s single ping.
- Sharp turn / wall ahead (``> 45°`` or ``forward_blocked``): G#5 hard pan +-1.0, 0.265 s compact double-ping.
- Predictive A6 (1760 Hz) release ping gated by measured camera yaw angular velocity or active manual turn.
"""
from __future__ import annotations

from collections import deque
import math
import threading
import time
from typing import Any, Callable

from elite_access.onfoot_beacon_audio import (
    BASE_A_HZ,
    BELL_ATTACK_S,
    BELL_HARMONICS,
    BELL_PEAK_TARGET,
    CLOSE_DISTANCE_M,
    DOUBLE_PING_FIRST_DUR_S,
    DOUBLE_PING_SECOND_DUR_S,
    DOUBLE_PING_SECOND_START_S,
    DOUBLE_PING_TOTAL_S,
    FAR_DISTANCE_M,
    FRONT_ALIGN_CONE_DEG,
    FRONT_HEMISPHERE_MAX_DEG,
    MAX_GAIN,
    MAX_INTERVAL_S,
    MIN_GAIN,
    MIN_INTERVAL_S,
    REAR_HEMISPHERE_MIN_DEG,
    RELEASE_CUE_HZ,
    SEMITONE_RATIO,
    SINGLE_PING_DURATION_S,
    SynthizerChimeBackend,
    compute_chime_gain,
    compute_chime_interval_s,
    compute_chime_pitch_mode,
    compute_proximity_factor,
    default_backend_factory as _default_backend_factory,
    local_to_synthizer_pos,
    magnify_drift_azimuth_deg,
    synth_aligned_two_tone_wav,
    synth_arrival_cue_wav,
    synth_clear_chime_wav,
    synth_double_ping_wav,
    synth_release_cue_wav,
    synth_waypoint_cue_wav,
)
from elite_access.onfoot_nav_solution import (
    ForwardBlockSchmitt,
    LEAD_FWD_BLOCK_ENTER_M,
    LEAD_FWD_BLOCK_EXIT_M,
    LEAD_OPEN_SIDE_DIFF_M,
    LEAD_OPEN_TURN_WINDOW_DEG,
    compute_lead_guide_hints_schmitt,
    compute_lead_guide_hints_with_clearance,
)
from elite_access.onfoot_vernier_audio import (
    VERNIER_REAR_TREMOLO_HZ, VERNIER_WALL_ALERT_COOLDOWN_S, compute_ols_yaw_rate_dps,
    compute_vernier_pan, compute_vernier_pitch_ratio, compute_walk_hold_tick_interval_s,
    default_vernier_backend_factory as _default_vernier_backend_factory, evaluate_tzero_release,
)
from elite_access.onfoot_wedge import WalkHoldWedgeState
from elite_access.spatial_beacon import DEFAULT_RADIUS
from native.hubs.humanoid_state.views import OnFootTarget

# Beacon mode defaults (60 Hz continuous Vernier default; legacy lead_guide / hrtf_3d selectable)
DEFAULT_BEACON_MODE = 'vernier_60hz'
DEFAULT_PITCH_PROFILE = 'request_67'
LEAD_CENTER_DEADZONE_DEG = 6.5
LEAD_CENTER_EXIT_DEG = 8.5
LEAD_CLOSE_CW_MAX_DIST_M = 2.5
LEAD_CLOSE_CW_HALF_WIDTH_M = 0.25
LEAD_CLOSE_CW_MIN_DIST_M = 0.55
LEAD_CLOSE_CW_MIN_DEG = 5.5
LEAD_CLOSE_CW_MAX_SIN = 0.42
LEAD_GENTLE_MAX_DEG = 45.0
LEAD_PIVOT_EXIT_DEG = 38.0
LEAD_TIER1_PIVOT_ENTER_DEG = 38.0
LEAD_TIER1_PIVOT_EXIT_DEG = 32.0

LEAD_MIN_OFFCENTER_PAN = 0.34
LEAD_RETRIGGER_DEG = 12.0
LEAD_CENTER_MIN_INTERVAL_S = 0.28
LEAD_STEER_MIN_INTERVAL_S = 0.38
LEAD_PIVOT_MIN_INTERVAL_S = 0.50
LEAD_PIVOT_MAX_INTERVAL_S = 0.58
LEAD_CENTER_RETRIGGER_GAP_S = 0.14
LEAD_STEER_RETRIGGER_GAP_S = 0.26
LEAD_PIVOT_RETRIGGER_GAP_S = 0.34

MIN_RETRIGGER_GAP_S = 0.11

RELEASE_LEAD_TIME_S = 0.18
RELEASE_MIN_LEAD_DEG = 8.5
RELEASE_MAX_LEAD_DEG = 34.0
RELEASE_ARM_MIN_AZ_DEG = 14.0
RELEASE_MIN_CLOSING_DPS = 20.0
RELEASE_MIN_CAM_YAW_DPS = 20.0
RELEASE_COOLDOWN_S = 0.45
RELEASE_POST_CHIME_GAP_S = 0.14
_RELEASE_DT_MIN_S = 0.015
_RELEASE_DT_MAX_S = 0.35
_RELEASE_WINDOW_MIN_S = 0.08
_RELEASE_WINDOW_MAX_S = 0.28


def _wrap_deg(deg: float) -> float:
    return ((float(deg) + 180.0) % 360.0) - 180.0


def compute_release_lead_deg(closing_dps: float) -> float:
    """Predictive lead angle (deg before 0) for human reaction time during an active turn."""
    speed = max(0.0, float(closing_dps))
    return max(RELEASE_MIN_LEAD_DEG, min(RELEASE_MAX_LEAD_DEG, speed * RELEASE_LEAD_TIME_S))


def compute_center_deadzone_deg(distance_m: float | None = None) -> tuple[float, float]:
    """Return ``(enter_deg, exit_deg)`` center deadband, widening to constant 0.25m width inside 2.5m."""
    if distance_m is not None and math.isfinite(distance_m) and 0.0 < float(distance_m) <= LEAD_CLOSE_CW_MAX_DIST_M:
        d = max(LEAD_CLOSE_CW_MIN_DIST_M, float(distance_m))
        cw_deg = math.degrees(math.asin(min(LEAD_CLOSE_CW_MAX_SIN, LEAD_CLOSE_CW_HALF_WIDTH_M / d)))
        enter_deg = max(LEAD_CLOSE_CW_MIN_DEG, cw_deg)
        return enter_deg, enter_deg + (LEAD_CENTER_EXIT_DEG - LEAD_CENTER_DEADZONE_DEG)
    return LEAD_CENTER_DEADZONE_DEG, LEAD_CENTER_EXIT_DEG


def classify_lead_guide_mode(
    abs_az_deg: float,
    *,
    forward_blocked: bool = False,
    prev_mode: str = '',
    distance_m: float | None = None,
    tier1_steering: bool = False,
) -> str:
    """Classify ``|az_deg|`` into ``'center' | 'steer' | 'pivot'`` with 2-angle Schmitt-Trigger."""
    if forward_blocked:
        return 'pivot'
    a = abs(float(abs_az_deg))
    c_enter, c_exit = compute_center_deadzone_deg(distance_m)
    p_enter = LEAD_TIER1_PIVOT_ENTER_DEG if tier1_steering else LEAD_GENTLE_MAX_DEG
    p_exit = LEAD_TIER1_PIVOT_EXIT_DEG if tier1_steering else LEAD_PIVOT_EXIT_DEG
    if prev_mode == 'center':
        if a <= c_exit:
            return 'center'
    elif a <= c_enter:
        return 'center'
    if prev_mode == 'pivot':
        if a > p_exit:
            return 'pivot'
    elif a > p_enter:
        return 'pivot'
    return 'steer'


STALE_TARGET_TIMEOUT_S = 3.0
TURN_RETRIGGER_DEG = 12.0


def compute_lead_guide_interval_s(
    distance_m: float, mode: str, *, az_deg: float | None = None,
) -> float:
    """Mode-aware lead-guide cadence with calm proximity floors (0.28s / 0.38s / 0.50s)."""
    base = compute_chime_interval_s(distance_m)
    if mode == 'pivot':
        if az_deg is None:
            return max(base, LEAD_PIVOT_MIN_INTERVAL_S)
        a = abs(_wrap_deg(az_deg))
        u = max(0.0, min(1.0, (a - LEAD_GENTLE_MAX_DEG) / (180.0 - LEAD_GENTLE_MAX_DEG)))
        return max(
            base,
            round(LEAD_PIVOT_MIN_INTERVAL_S + u * (LEAD_PIVOT_MAX_INTERVAL_S - LEAD_PIVOT_MIN_INTERVAL_S), 4),
        )
    if mode == 'steer':
        return max(base, LEAD_STEER_MIN_INTERVAL_S)
    return max(base, LEAD_CENTER_MIN_INTERVAL_S)


def compute_lead_guide_pan(az_deg: float, *, center_deadzone_deg: float | None = None) -> float:
    """Map signed relative steering error (deg) into unmistakable 1D stereo pan ``[-1.0, +1.0]``."""
    az = _wrap_deg(az_deg)
    a = abs(az)
    dz = LEAD_CENTER_DEADZONE_DEG if center_deadzone_deg is None else max(0.5, float(center_deadzone_deg))
    if a <= dz:
        return 0.0
    sign = 1.0 if az >= 0.0 else -1.0
    if a >= LEAD_GENTLE_MAX_DEG:
        return sign
    u = (a - dz) / max(1.0, LEAD_GENTLE_MAX_DEG - dz)
    pan = LEAD_MIN_OFFCENTER_PAN + (1.0 - LEAD_MIN_OFFCENTER_PAN) * (u ** 0.78)
    return sign * min(1.0, pan)


def compute_lead_guide_cue(
    az_deg: float,
    *,
    forward_blocked: bool = False,
    preferred_turn_sign: int = 0,
    sticky_pivot_sign: int = 0,
    distance_m: float | None = None,
    prev_mode: str = '',
    tier1_steering: bool = False,
    extra_semi: bool = False,
    pitch_profile: str = DEFAULT_PITCH_PROFILE,
) -> tuple[str, float, float, bool]:
    """Classify steering error into ``(mode, pitch_ratio, stereo_pan, double_ping)``."""
    az = _wrap_deg(az_deg)
    a = abs(az)
    c_enter, _c_exit = compute_center_deadzone_deg(distance_m)
    mode = classify_lead_guide_mode(
        a,
        forward_blocked=forward_blocked,
        prev_mode=prev_mode,
        distance_m=distance_m,
        tier1_steering=tier1_steering,
    )
    g_sharp = 1.0 / SEMITONE_RATIO
    three_pitch = (pitch_profile == 'three_pitch')
    if mode == 'center':
        return 'center', (SEMITONE_RATIO if three_pitch else 1.0), 0.0, False
    if mode == 'steer':
        ratio = 1.0 if three_pitch else g_sharp
        return 'steer', ratio, compute_lead_guide_pan(az, center_deadzone_deg=c_enter), False
    # Never invert front/side pan sign for |az| < 145 deg; only honor rear latch >= 145 deg (held > 120).
    if sticky_pivot_sign in (-1, 1) and a > 120.0:
        sign = float(sticky_pivot_sign)
    elif a >= 145.0 and preferred_turn_sign in (-1, 1):
        sign = float(preferred_turn_sign)
    elif forward_blocked and a <= c_enter:
        sign = 0.0
    else:
        sign = 1.0 if az >= 0.0 else -1.0
    if extra_semi and not three_pitch:
        drop = max(0.0, min(1.0, (a - LEAD_GENTLE_MAX_DEG) / (180.0 - LEAD_GENTLE_MAX_DEG)))
        ratio = g_sharp / (SEMITONE_RATIO ** drop)
    else:
        ratio = g_sharp
    return 'pivot', ratio, sign, True


class OnFootChimeBeacon:
    """Thread-safe timed A-note beacon (1D stereo lead-guide default, optional 3D HRTF)."""

    def __init__(
        self,
        *,
        backend_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
        start_thread: bool = True,
        beacon_mode: str = DEFAULT_BEACON_MODE,
        pitch_profile: str = DEFAULT_PITCH_PROFILE,
        extra_semi: bool = False,
        tier1_steering: bool = False,
    ) -> None:
        self._beacon_mode = beacon_mode if beacon_mode in ('vernier_60hz', 'lead_guide', 'hrtf_3d') else DEFAULT_BEACON_MODE
        self._backend_factory = backend_factory or (
            _default_vernier_backend_factory if self._beacon_mode == 'vernier_60hz' else _default_backend_factory
        )
        self._clock = clock or time.monotonic
        self._pitch_profile = pitch_profile if pitch_profile in (DEFAULT_PITCH_PROFILE, 'three_pitch') else DEFAULT_PITCH_PROFILE
        self._extra_semi, self._tier1_steering = bool(extra_semi), bool(tier1_steering)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._backend: Any = None
        self._backend_failed = self._enabled = self._hard_suppressed = self._directional_muted = self._closed = False
        self._target: OnFootTarget | None = None
        self._target_updated_at = self._next_chime_at = self._last_chime_mono = 0.0
        self._last_chime_az_deg: float | None = None
        self._last_aligned = self._forward_blocked = self._release_armed = False
        self._last_mode = ''
        self._preferred_turn_sign = self._sticky_pivot_sign = self._rear_turn_sign = 0
        self._prev_az_deg: float | None = None
        self._prev_az_time = self._prev_cam_yaw_time = 0.0
        self._prev_cam_yaw_deg: float | None = None
        self._az_history: deque[tuple[float, float]] = deque(maxlen=8)
        self._yaw_history: deque[tuple[float, float]] = deque(maxlen=12)
        self._last_release_mono = self._last_wall_alert_mono = -10.0
        self._wedge_min_az_deg: float | None = None
        self._wedge_max_az_deg: float | None = None
        self._wedge_half_width_deg = self._next_walk_tick_at = 0.0
        self._acquire_deg = 2.8
        self._walk_hold = WalkHoldWedgeState()
        self._thread: threading.Thread | None = None
        if start_thread:
            self._thread = threading.Thread(target=self._run_loop, name='onfoot-chime-beacon', daemon=True)
            self._thread.start()

    @property
    def _suppressed(self) -> bool:
        return self._hard_suppressed or self._directional_muted

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def _ensure_backend(self) -> Any:
        if self._backend is not None:
            return self._backend
        if self._backend_failed or self._closed:
            return None
        try:
            self._backend = self._backend_factory()
        except Exception:
            self._backend_failed = True
            self._backend = None
        return self._backend

    def set_tier1_steering(self, enabled: bool) -> None:
        with self._lock:
            self._tier1_steering = bool(enabled)

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            was = self._enabled
            self._enabled = bool(enabled)
            if self._enabled and not was:
                self._next_chime_at = self._target_updated_at = self._next_walk_tick_at = 0.0
                self._prev_az_deg = self._prev_cam_yaw_deg = None
                self._prev_az_time = self._prev_cam_yaw_time = 0.0
                self._az_history.clear()
                self._yaw_history.clear()
                self._release_armed = False
                self._walk_hold.reset()
            self._cond.notify_all()

    def _evaluate_release_gate_locked(
        self, now: float, cur_az: float, abs_cur: float, cam_yaw: float | None, manual_turn_active: bool,
    ) -> Any:
        if abs_cur >= RELEASE_ARM_MIN_AZ_DEG:
            self._release_armed = True
        if self._beacon_mode == 'vernier_60hz':
            if not self._release_armed or (now - self._last_release_mono) < RELEASE_COOLDOWN_S:
                return None
            ols_dps = compute_ols_yaw_rate_dps(list(self._yaw_history) + ([(now, cam_yaw)] if cam_yaw is not None else []))
            hit = evaluate_tzero_release(cur_az, ols_dps, armed=self._release_armed)
            if not hit and cam_yaw is None and manual_turn_active and self._prev_az_deg is not None:
                dt_m = now - self._prev_az_time
                if _RELEASE_DT_MIN_S <= dt_m <= _RELEASE_DT_MAX_S:
                    vel = _wrap_deg(cur_az - self._prev_az_deg) / dt_m
                    hit = evaluate_tzero_release(cur_az, -vel, armed=self._release_armed)
            if hit:
                self._release_armed = False
                self._last_release_mono = now
                return self._ensure_backend()
            return None
        ref_t, ref_az = self._prev_az_time, self._prev_az_deg
        for ht, haz in self._az_history:
            span = now - ht
            if _RELEASE_WINDOW_MIN_S <= span <= _RELEASE_WINDOW_MAX_S:
                ref_t, ref_az = ht, haz
                break
        if ref_az is None or ref_t <= 0.0:
            return None
        dt = now - ref_t
        if not (_RELEASE_DT_MIN_S <= dt <= _RELEASE_DT_MAX_S):
            return None
        delta = _wrap_deg(cur_az - ref_az)
        yaw_vel_dps = delta / dt
        closing_toward_zero = (ref_az * yaw_vel_dps) < 0.0
        closing_dps = abs(yaw_vel_dps) if closing_toward_zero else 0.0

        cam_converging = False
        cam_dps = 0.0
        if cam_yaw is not None:
            y_ref_t, y_ref = self._prev_cam_yaw_time, self._prev_cam_yaw_deg
            for yt, yy in self._yaw_history:
                span = now - yt
                if _RELEASE_WINDOW_MIN_S <= span <= _RELEASE_WINDOW_MAX_S:
                    y_ref_t, y_ref = yt, yy
                    break
            if y_ref is not None and y_ref_t > 0.0:
                y_dt = now - y_ref_t
                if _RELEASE_DT_MIN_S <= y_dt <= _RELEASE_DT_MAX_S:
                    cam_delta = _wrap_deg(cam_yaw - y_ref)
                    cam_dps = cam_delta / y_dt
                    cam_converging = bool(
                        (ref_az * cam_delta) > 0.0 and abs(cam_dps) >= RELEASE_MIN_CAM_YAW_DPS
                    )

        # Gate A6 strictly by measured camera yaw angular velocity or active manual turn input.
        turn_gate_ok = cam_converging or bool(manual_turn_active and closing_dps >= RELEASE_MIN_CAM_YAW_DPS)
        if not turn_gate_ok:
            return None

        crossed_zero = (
            self._prev_az_deg is not None
            and (self._prev_az_deg * cur_az) <= 0.0
            and abs(self._prev_az_deg) >= 6.0
            and abs(_wrap_deg(cur_az - self._prev_az_deg)) < 120.0
        )
        eff_dps = abs(cam_dps) if cam_converging else closing_dps
        if (
            self._release_armed
            and eff_dps >= RELEASE_MIN_CLOSING_DPS
            and (now - self._last_release_mono) >= RELEASE_COOLDOWN_S
        ):
            lead_deg = compute_release_lead_deg(eff_dps)
            if abs_cur <= lead_deg or crossed_zero:
                self._release_armed = False
                self._last_release_mono = now
                self._next_chime_at = max(self._next_chime_at, now + RELEASE_POST_CHIME_GAP_S)
                return self._ensure_backend()
        return None

    def update_target(
        self,
        target: OnFootTarget | None,
        *,
        suppressed: bool = False,
        hard_suppressed: bool | None = None,
        directional_muted: bool | None = None,
        pose_fresh: bool = True,
        allow_release_cue: bool = True,
        forward_blocked: bool | None = False,
        preferred_turn_sign: int | None = 0,
        camera_yaw_deg: float | None = None,
        manual_turn_active: bool = False,
        wedge_min_az_deg: float | None = None,
        wedge_max_az_deg: float | None = None,
        wedge_half_width_deg: float = 0.0,
        acquire_deg: float | None = None,
        rear_turn_sign: int | None = None,
    ) -> None:
        now = self._clock()
        release_backend = None
        stop_dir_backend = None
        cam_yaw = (float(camera_yaw_deg) % 360.0) if (camera_yaw_deg is not None and math.isfinite(camera_yaw_deg)) else None
        with self._lock:
            prev_id = self._target.target_id if self._target is not None else None
            prev_dir_sup = self._hard_suppressed or self._directional_muted
            self._target = target
            self._hard_suppressed = bool(suppressed) if hard_suppressed is None else bool(hard_suppressed)
            self._directional_muted = bool(directional_muted) if directional_muted is not None else False
            if (self._hard_suppressed or self._directional_muted) and not prev_dir_sup:
                stop_dir_backend = self._backend
            if forward_blocked is not None:
                self._forward_blocked = bool(forward_blocked)
            if preferred_turn_sign is not None:
                self._preferred_turn_sign = preferred_turn_sign if preferred_turn_sign in (-1, 1) else 0
            self._wedge_min_az_deg, self._wedge_max_az_deg = wedge_min_az_deg, wedge_max_az_deg
            self._wedge_half_width_deg = max(0.0, float(wedge_half_width_deg or 0.0))
            if acquire_deg is not None and math.isfinite(acquire_deg):
                self._acquire_deg = max(2.8, min(6.5, float(acquire_deg)))
            if rear_turn_sign is not None:
                self._rear_turn_sign = rear_turn_sign if rear_turn_sign in (-1, 1) else 0
            if target is None:
                self._prev_az_deg = self._prev_cam_yaw_deg = None
                self._prev_az_time = self._prev_cam_yaw_time = 0.0
                self._az_history.clear()
                self._yaw_history.clear()
                self._release_armed = False
                self._sticky_pivot_sign = self._rear_turn_sign = 0
                self._last_mode = ''
                self._walk_hold.reset()
                self._cond.notify_all()
                return
            if pose_fresh or target.target_id != prev_id or self._target_updated_at <= 0.0:
                self._target_updated_at = now
            cur_az = _wrap_deg(target.azimuth_deg)
            abs_cur = abs(cur_az)
            if target.target_id != prev_id:
                self._next_chime_at = self._next_walk_tick_at = 0.0
                self._last_chime_az_deg = None
                self._last_aligned = False
                self._last_mode = ''
                self._sticky_pivot_sign = 0
                self._walk_hold.reset()
                self._prev_az_deg, self._prev_az_time = cur_az, now
                self._az_history.clear()
                self._az_history.append((now, cur_az))
                self._prev_cam_yaw_deg = cam_yaw
                self._prev_cam_yaw_time = now if cam_yaw is not None else 0.0
                self._yaw_history.clear()
                if cam_yaw is not None:
                    self._yaw_history.append((now, cam_yaw))
                if abs_cur >= 145.0:
                    self._sticky_pivot_sign = self._preferred_turn_sign if self._preferred_turn_sign in (-1, 1) else (1 if cur_az >= 0.0 else -1)
                self._release_armed = abs_cur >= RELEASE_ARM_MIN_AZ_DEG
                self._cond.notify_all()
                return
            if abs_cur >= 145.0:
                if self._sticky_pivot_sign not in (-1, 1):
                    self._sticky_pivot_sign = self._preferred_turn_sign if self._preferred_turn_sign in (-1, 1) else (1 if cur_az >= 0.0 else -1)
            elif abs_cur <= 120.0:
                self._sticky_pivot_sign = 0

            if pose_fresh:
                if self._enabled and not self._suppressed and not self._closed and allow_release_cue:
                    release_backend = self._evaluate_release_gate_locked(
                        now, cur_az, abs_cur, cam_yaw, bool(manual_turn_active),
                    )
                self._prev_az_deg = cur_az
                self._prev_az_time = now
                self._az_history.append((now, cur_az))
                if cam_yaw is not None:
                    self._prev_cam_yaw_deg = cam_yaw
                    self._prev_cam_yaw_time = now
                    self._yaw_history.append((now, cam_yaw))

            if self._enabled and not self._suppressed and self._last_chime_az_deg is not None and release_backend is None:
                az_delta = abs(_wrap_deg(cur_az - self._last_chime_az_deg))
                if self._beacon_mode == 'lead_guide':
                    eff_sign = self._sticky_pivot_sign or self._preferred_turn_sign
                    cur_mode, _, _, _ = compute_lead_guide_cue(
                        cur_az,
                        forward_blocked=self._forward_blocked,
                        preferred_turn_sign=eff_sign,
                        sticky_pivot_sign=self._sticky_pivot_sign,
                        distance_m=target.distance_m,
                        prev_mode=self._last_mode,
                        tier1_steering=self._tier1_steering,
                        extra_semi=self._extra_semi,
                        pitch_profile=self._pitch_profile,
                    )
                    mode_changed = bool(self._last_mode and cur_mode != self._last_mode)
                    retrigger_deg = LEAD_RETRIGGER_DEG
                    if cur_mode == 'center' and mode_changed:
                        gap_s = LEAD_CENTER_RETRIGGER_GAP_S
                    elif cur_mode == 'pivot' or self._last_mode == 'pivot':
                        gap_s = LEAD_PIVOT_RETRIGGER_GAP_S
                    else:
                        gap_s = LEAD_STEER_RETRIGGER_GAP_S
                else:
                    mode, _ = compute_chime_pitch_mode(cur_az)
                    mode_changed = (mode == 'aligned') != self._last_aligned
                    retrigger_deg = TURN_RETRIGGER_DEG
                    gap_s = MIN_RETRIGGER_GAP_S
                if mode_changed or az_delta >= retrigger_deg:
                    earliest = max(now, self._last_chime_mono + gap_s)
                    if earliest < self._next_chime_at:
                        self._next_chime_at = earliest
            self._cond.notify_all()

        if stop_dir_backend is not None:
            self._call_backend(stop_dir_backend, 'stop_directional')
        if release_backend is not None:
            self._call_backend(release_backend, 'play_release')

    @staticmethod
    def _call_backend(backend: Any, method: str) -> None:
        fn = getattr(backend, method, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def trigger_immediate(self) -> None:
        """Schedule the next chime immediately (used right after a manual fine-turn tap)."""
        with self._lock:
            if self._enabled and not self._suppressed and self._target is not None:
                self._next_chime_at = 0.0

    def play_arrival_cue(self) -> None:
        with self._lock:
            if self._closed or self._hard_suppressed:
                return
            backend = self._ensure_backend()
        if backend is not None:
            self._call_backend(backend, 'play_arrival')

    def play_waypoint_cue(self) -> None:
        with self._lock:
            if self._closed or self._hard_suppressed:
                return
            backend = self._ensure_backend()
        if backend is not None:
            self._call_backend(backend, 'play_waypoint')

    def play_slowdown_cue(self) -> None:
        with self._lock:
            if self._closed or self._hard_suppressed:
                return
            backend = self._ensure_backend()
        if backend is not None:
            self._call_backend(backend, 'play_slowdown')

    def step(self) -> bool:
        """Evaluate one scheduler tick; returns True if an audio cue/frame was emitted."""
        now = self._clock()
        with self._lock:
            if self._beacon_mode == 'vernier_60hz':
                return self._step_vernier_locked(now)
            if self._closed or not self._enabled or self._suppressed:
                return False
            tgt = self._target
            if tgt is None:
                return False
            if self._target_updated_at > 0.0 and (now - self._target_updated_at) > STALE_TARGET_TIMEOUT_S:
                return False
            if now < self._next_chime_at:
                return False
            backend = self._ensure_backend()
            if backend is None:
                return False
            gain = compute_chime_gain(tgt.distance_m)
            lead_mode = self._beacon_mode == 'lead_guide'
            pan = 0.0
            double_ping = False
            if lead_mode:
                eff_sign = self._sticky_pivot_sign or self._preferred_turn_sign
                mode, pitch_ratio, pan, double_ping = compute_lead_guide_cue(
                    tgt.azimuth_deg,
                    forward_blocked=self._forward_blocked,
                    preferred_turn_sign=eff_sign,
                    sticky_pivot_sign=self._sticky_pivot_sign,
                    distance_m=tgt.distance_m,
                    prev_mode=self._last_mode,
                    tier1_steering=self._tier1_steering,
                    extra_semi=self._extra_semi,
                    pitch_profile=self._pitch_profile,
                )
                interval_s = compute_lead_guide_interval_s(tgt.distance_m, mode, az_deg=tgt.azimuth_deg)
                pos = (pan * DEFAULT_RADIUS, DEFAULT_RADIUS, 0.0)
                self._last_mode = mode
                self._last_aligned = (mode == 'center')
            else:
                mode, pitch_ratio = compute_chime_pitch_mode(tgt.azimuth_deg)
                interval_s = compute_chime_interval_s(tgt.distance_m)
                ux, uy, uz = tgt.unit_local_xyz
                horiz = math.hypot(ux, uz)
                if horiz > 1e-4 and mode == 'front':
                    mag_az = math.radians(magnify_drift_azimuth_deg(tgt.azimuth_deg))
                    unit_audio = (math.sin(mag_az) * horiz, uy, math.cos(mag_az) * horiz)
                else:
                    unit_audio = (ux, uy, uz)
                pos = local_to_synthizer_pos(unit_audio)
                self._last_mode = mode
                self._last_aligned = (mode == 'aligned')
            self._next_chime_at = now + interval_s
            self._last_chime_mono = now
            self._last_chime_az_deg = tgt.azimuth_deg

        try:
            if lead_mode and callable(getattr(backend, 'play_lead_guide', None)):
                backend.play_lead_guide(
                    pan=pan, gain=gain, pitch_ratio=pitch_ratio, double_ping=double_ping, mode=mode,
                )
            else:
                backend.play_chime(
                    position=pos, gain=gain, pitch_ratio=pitch_ratio,
                    aligned=(mode in ('aligned', 'center')),
                )
            return True
        except Exception:
            return False

    def _step_vernier_locked(self, now: float) -> bool:
        tgt = self._target
        stale = bool(tgt is not None and self._target_updated_at > 0.0 and (now - self._target_updated_at) > STALE_TARGET_TIMEOUT_S)
        if self._closed or not self._enabled or self._suppressed or tgt is None or stale:
            if self._backend is not None and callable(getattr(self._backend, 'update_vernier', None)):
                try:
                    self._backend.update_vernier(pan=0.0, pitch_ratio=1.0, gain=0.0, active=False, now=now)
                except Exception:
                    pass
            return False
        backend = self._ensure_backend()
        if backend is None:
            return False
        cur_az = _wrap_deg(tgt.azimuth_deg)
        abs_cur = abs(cur_az)
        locked, just_acquired = self._walk_hold.update(
            target_id=tgt.target_id, az_deg=cur_az, acquire_deg=self._acquire_deg,
            wedge_min_az_deg=self._wedge_min_az_deg, wedge_max_az_deg=self._wedge_max_az_deg,
            wedge_half_width_deg=self._wedge_half_width_deg, forward_blocked=self._forward_blocked,
        )
        prox = compute_proximity_factor(tgt.distance_m)
        tick_fn = getattr(backend, 'play_walk_hold_tick', None)
        vernier_fn = getattr(backend, 'update_vernier', None)
        if just_acquired:
            self._last_mode = 'locked'
            self._last_aligned = True
            self._next_walk_tick_at = now + compute_walk_hold_tick_interval_s(tgt.distance_m)
            self._call_backend(backend, 'play_lock_confirm')
            if callable(vernier_fn):
                vernier_fn(pan=0.0, pitch_ratio=1.0, gain=0.0, active=False, now=now)
        elif locked:
            self._last_mode = 'locked'
            self._last_aligned = True
            if callable(vernier_fn):
                vernier_fn(pan=0.0, pitch_ratio=1.0, gain=0.0, active=False, now=now)
            if now >= self._next_walk_tick_at and callable(tick_fn):
                self._next_walk_tick_at = now + compute_walk_hold_tick_interval_s(tgt.distance_m)
                try:
                    tick_fn(gain=round(0.18 + 0.10 * prox, 3))
                except Exception:
                    pass
        else:
            self._last_mode = 'vernier'
            self._last_aligned = False
            eff_rear = self._rear_turn_sign or self._sticky_pivot_sign or self._preferred_turn_sign
            pan = compute_vernier_pan(cur_az, rear_turn_sign=eff_rear)
            pitch_ratio = compute_vernier_pitch_ratio(abs_cur)
            gain = round(0.24 + 0.34 * prox, 3)
            tremolo = VERNIER_REAR_TREMOLO_HZ if abs_cur > 90.0 else 0.0
            if callable(vernier_fn):
                try:
                    vernier_fn(pan=pan, pitch_ratio=pitch_ratio, gain=gain, tremolo_hz=tremolo, active=True, now=now)
                except Exception:
                    pass
        if self._forward_blocked and (now - self._last_wall_alert_mono) >= VERNIER_WALL_ALERT_COOLDOWN_S:
            self._last_wall_alert_mono = now
            self._call_backend(backend, 'play_wall_ahead')
        return True

    def _run_loop(self) -> None:
        while True:
            with self._lock:
                if self._closed:
                    return
                wait_s = 0.016 if (self._enabled and not self._suppressed and self._beacon_mode == 'vernier_60hz') else (
                    0.015 if (self._enabled and not self._suppressed) else 0.10
                )
                self._cond.wait(wait_s)
                if self._closed:
                    return
            self.step()

    def stop(self) -> None:
        with self._lock:
            self._enabled = False
            self._target = None
            self._walk_hold.reset()
            backend = self._backend
            self._cond.notify_all()
        if backend is not None:
            self._call_backend(backend, 'stop_directional')

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._enabled = False
            self._target = None
            self._walk_hold.reset()
            backend = self._backend
            self._backend = None
            self._cond.notify_all()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        if backend is not None:
            self._call_backend(backend, 'close')
