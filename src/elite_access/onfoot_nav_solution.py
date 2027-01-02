"""Canonical single-tick application-layer navigation solution for Odyssey on-foot."""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any

from elite_access.i18n import pick
from native.hubs.humanoid_state.views import (
    HumanoidStateSnapshot,
    OnFootInteractionPrompt,
    OnFootTarget,
)

WAYPOINT_CUE_COOLDOWN_S = 1.6
PATH_VOICE_CUE_COOLDOWN_S = 4.0
STAIR_VOICE_COOLDOWN_S = 18.0

CHAR_INTERACT_MAX_DIST_M = 4.5
CHAR_INTERACT_MAX_AZ_DEG = 48.0
CHAR_INTERACT_MAX_PITCH_DEG = 35.0
ELEVATOR_INTERACT_MAX_DIST_M = 6.5
ELEVATOR_INTERACT_MAX_AZ_DEG = 55.0
SHIP_BOARDING_RING_MAX_DIST_M = 1.2
LEAD_FWD_BLOCK_ENTER_M = 1.25
LEAD_FWD_BLOCK_EXIT_M = 1.60
LEAD_OPEN_TURN_WINDOW_DEG = 35.0
LEAD_OPEN_SIDE_DIFF_M = 0.80
ONFOOT_TARGET_INTERACTION_ROOTS = frozenset({
    'HumanoidDialogueApp',
    'HumanoidServiceGiverApp',
    'HumanoidMissionGiverApp',
    'HumanoidConflictFactionPickerApp',
    'HumanoidAccessApp',
    'HumanoidBoardingPanelApp',
    'StationMenu2App',
    'MissionBoardApp',
    'ShipShop2App',
    'Outfitting3App',
    'TradeCargoMenu2App',
    'StationContactApp',
    'LiveryApp',
})


def _norm_az(deg: float) -> float:
    return ((float(deg) + 180.0) % 360.0) - 180.0


def match_interaction_prompt(
    snapshot: HumanoidStateSnapshot | None,
    target: OnFootTarget | None,
    *,
    active_root: str | None = None,
    resolved_floor_relation: str | None = None,
) -> OnFootInteractionPrompt | None:
    """Match an active Scaleform ``[E]`` candidate against ``target`` and category radii."""
    if snapshot is None:
        return None
    prompt = getattr(snapshot, 'interaction_prompt', None)
    if prompt is None:
        return None
    raw_cands = getattr(prompt, 'candidates', ())
    cands = raw_cands if raw_cands else (prompt,)
    active_cands = [c for c in cands if c.in_interact_range and not c.is_empty]
    if not active_cands:
        return None

    pose = getattr(snapshot, 'pose', None)
    pitch = getattr(pose, 'gaze_pitch_deg', None) if pose is not None else None
    pitch_ok = (
        pitch is None
        or not isinstance(pitch, (int, float))
        or not math.isfinite(pitch)
        or abs(float(pitch)) <= CHAR_INTERACT_MAX_PITCH_DEG
    )

    if target is None:
        non_seat = [c for c in active_cands if (c.object_name or '').strip().lower() != 'seat']
        if non_seat:
            return non_seat[0]
        return active_cands[0] if pitch_ok else None

    floor_rel = resolved_floor_relation or getattr(target, 'floor_relation', 'same')
    if floor_rel != 'same':
        return None

    cat = getattr(target, 'category', '')
    dist = float(getattr(target, 'distance_m', 999.0))
    az = _norm_az(float(getattr(target, 'azimuth_deg', 0.0)))

    if cat in ('vendor', 'npc', 'terminal', 'interactable'):
        if dist > CHAR_INTERACT_MAX_DIST_M or abs(az) > CHAR_INTERACT_MAX_AZ_DEG or not pitch_ok:
            return None
    elif cat == 'elevator':
        if dist > ELEVATOR_INTERACT_MAX_DIST_M or abs(az) > ELEVATOR_INTERACT_MAX_AZ_DEG:
            return None
        my_score = abs(az) + dist * 6.0
        for other in getattr(snapshot, 'targets', ()):
            if (
                other is target
                or getattr(other, 'target_id', None) == getattr(target, 'target_id', None)
                or getattr(other, 'category', '') != 'elevator'
                or getattr(other, 'floor_relation', 'same') != 'same'
            ):
                continue
            other_dist = float(getattr(other, 'distance_m', 999.0))
            other_az = _norm_az(float(getattr(other, 'azimuth_deg', 0.0)))
            if other_dist <= 5.5 and abs(other_az) <= ELEVATOR_INTERACT_MAX_AZ_DEG:
                if (abs(other_az) + other_dist * 6.0) + 15.0 < my_score:
                    return None
    elif cat == 'ship':
        if dist > SHIP_BOARDING_RING_MAX_DIST_M and active_root != 'HumanoidBoardingPanelApp':
            return None

    for cand in active_cands:
        obj_low = (cand.object_name or '').strip().lower()
        if cat in ('vendor', 'terminal', 'elevator', 'npc', 'ship') and obj_low == 'seat':
            continue
        if cat in ('elevator', 'terminal', 'ship') and getattr(cand, 'from_character_marker', False):
            continue
        if cat in ('vendor', 'npc') and obj_low:
            t_name = (getattr(target, 'name', '') or '').strip().lower()
            t_role = (getattr(target, 'role', '') or '').strip().lower()
            name_match = bool(t_name and (t_name == obj_low or t_name in obj_low or obj_low in t_name))
            role_match = bool(t_role and (t_role == obj_low or t_role in obj_low or obj_low in t_role))
            if (t_name or t_role) and not (name_match or role_match):
                continue
        return cand
    return None


def is_target_interact_ready(
    snapshot: HumanoidStateSnapshot | None,
    target: OnFootTarget | None,
    *,
    active_root: str | None = None,
    resolved_floor_relation: str | None = None,
) -> bool:
    """Return True if ``target`` is within category arrival radius and ready to interact."""
    if snapshot is None:
        return False
    if target is not None and getattr(target, 'category', '') == 'ship':
        floor_rel = resolved_floor_relation or getattr(target, 'floor_relation', 'same')
        if active_root == 'HumanoidBoardingPanelApp':
            return True
        if (
            getattr(target, 'kind', '') == 'ship_boarding'
            and floor_rel == 'same'
            and float(getattr(target, 'distance_m', 999.0)) <= SHIP_BOARDING_RING_MAX_DIST_M
        ):
            return True
    return (
        match_interaction_prompt(
            snapshot,
            target,
            active_root=active_root,
            resolved_floor_relation=resolved_floor_relation,
        )
        is not None
    )


def classify_motion_regime(snapshot: HumanoidStateSnapshot | None) -> str:
    """Classify player motion regime purely from read-only telemetry."""
    if snapshot is None or not getattr(snapshot, 'on_foot', False):
        return 'idle'
    pose = getattr(snapshot, 'pose', None)
    if pose is None:
        return 'idle'
    speed = float(getattr(pose, 'speed_m_s', 0.0) or 0.0)
    if speed >= 4.2:
        return 'sprinting'
    if speed >= 0.35:
        return 'walking'
    return 'stationary'


class ForwardBlockSchmitt:
    """Schmitt-Trigger for ``forward_blocked`` (1.25 m enter / 1.60 m exit; PropNPC never exempted)."""

    def __init__(self) -> None:
        self.latched: bool = False

    def reset(self) -> None:
        self.latched = False

    def update(
        self,
        static_fwd_m: float | None,
        *,
        dynamic_fwd_m: float | None = None,
        final_los_approach: bool = False,
    ) -> bool:
        """Update latched forward-blocked state; static exemption applies ONLY in final LOS approach."""
        eff_static = None if final_los_approach else static_fwd_m
        candidates = [v for v in (eff_static, dynamic_fwd_m) if v is not None]
        if not candidates:
            self.latched = False
            return False
        eff_fwd = min(candidates)
        if self.latched:
            if eff_fwd >= LEAD_FWD_BLOCK_EXIT_M:
                self.latched = False
        elif eff_fwd < LEAD_FWD_BLOCK_ENTER_M:
            self.latched = True
        return self.latched


def compute_lead_guide_hints_with_clearance(
    snap: Any,
    *,
    navmesh: Any = None,
    physics_grid: Any = None,
    detour_tracker: Any = None,
    steer_target: OnFootTarget | None = None,
    intermediate_waypoint_count: int = 0,
    schmitt: ForwardBlockSchmitt | None = None,
    max_dist_m: float = 3.5,
) -> tuple[bool, int, float | None, float | None]:
    """Compute ``(forward_blocked, preferred_turn_sign, left_clear_m, right_clear_m)``."""
    if snap is None or getattr(snap, 'pose', None) is None or steer_target is None:
        return False, 0, None, None
    from elite_access.onfoot_obstacle_grid import probe_local_clearance

    pose = snap.pose
    obs_grid = getattr(detour_tracker, 'grid', None) if detour_tracker is not None else None
    goal_w = getattr(steer_target, 'world_pos', None)
    s_fwd, s_left, s_right = probe_local_clearance(
        pose, navmesh=navmesh, physics_grid=physics_grid, obstacle_grid=obs_grid,
        dynamic_obstacles=(), goal_world=goal_w, max_dist_m=max_dist_m,
    )
    dyn_obs = getattr(snap, 'dynamic_obstacles', ()) or ()
    d_fwd = d_left = d_right = None
    if dyn_obs:
        d_fwd, d_left, d_right = probe_local_clearance(
            pose, navmesh=None, physics_grid=None, obstacle_grid=None,
            dynamic_obstacles=dyn_obs, goal_world=goal_w, max_dist_m=max_dist_m,
        )
    az = _norm_az(getattr(steer_target, 'azimuth_deg', 0.0))
    dist = float(getattr(steer_target, 'distance_m', 999.0))
    kind = getattr(steer_target, 'kind', '')
    is_staging_entry = (kind == 'elevator_entry' and getattr(steer_target, 'role', '') == 'staging')
    is_wall_mounted_cat = getattr(steer_target, 'category', '') in ('vendor', 'npc', 'elevator', 'terminal')
    final_los = (
        (kind == 'elevator_exit' and abs(az) <= 28.0)
        or (kind == 'elevator_entry' and not is_staging_entry and abs(az) <= 30.0)
        or (
            not is_staging_entry
            and intermediate_waypoint_count == 0
            and (
                (is_wall_mounted_cat and dist <= 3.4 and abs(az) <= 30.0 and (s_fwd is None or s_fwd >= max(0.30, dist - 2.35)))
                or (abs(az) <= 20.0 and dist <= 2.2 and (s_fwd is None or s_fwd >= max(0.45, dist - 0.85)))
            )
        )
    )
    tracker = schmitt if schmitt is not None else ForwardBlockSchmitt()
    fwd_blocked = tracker.update(s_fwd, dynamic_fwd_m=d_fwd, final_los_approach=final_los)
    l_vals = [v for v in (s_left, d_left) if v is not None]
    r_vals = [v for v in (s_right, d_right) if v is not None]
    left_m = min(l_vals) if l_vals else None
    right_m = min(r_vals) if r_vals else None
    turn_sign = 0
    if left_m is not None and right_m is not None and (
        abs(az) >= 145.0 or (fwd_blocked and abs(az) < LEAD_OPEN_TURN_WINDOW_DEG)
    ):
        if right_m >= left_m + LEAD_OPEN_SIDE_DIFF_M:
            turn_sign = 1
        elif left_m >= right_m + LEAD_OPEN_SIDE_DIFF_M:
            turn_sign = -1
    if turn_sign == 0 and abs(az) >= 1.0:
        turn_sign = 1 if az > 0.0 else -1
    return fwd_blocked, turn_sign, left_m, right_m


def compute_lead_guide_hints_schmitt(
    snap: Any,
    *,
    navmesh: Any = None,
    physics_grid: Any = None,
    detour_tracker: Any = None,
    steer_target: OnFootTarget | None = None,
    intermediate_waypoint_count: int = 0,
    schmitt: ForwardBlockSchmitt | None = None,
) -> tuple[bool, int]:
    """Compute ``(forward_blocked, preferred_turn_sign)`` with 1.25/1.60m Schmitt & |az|<35 deg open-side."""
    blk, sign, _l, _r = compute_lead_guide_hints_with_clearance(
        snap, navmesh=navmesh, physics_grid=physics_grid, detour_tracker=detour_tracker,
        steer_target=steer_target, intermediate_waypoint_count=intermediate_waypoint_count,
        schmitt=schmitt,
    )
    return blk, sign


class RearTurnSignLatch:
    """Stable turn-direction latch restricted strictly to the rear hemisphere (>= 150 deg)."""

    def __init__(self) -> None:
        self._target_id: str | None = None
        self._sign: int = 0

    def reset(self) -> None:
        self._target_id = None
        self._sign = 0

    def update(
        self,
        target_id: str | None,
        az_deg: float,
        *,
        preferred_turn_sign: int = 0,
    ) -> int:
        if target_id is None or target_id != self._target_id:
            self._target_id = target_id
            self._sign = 0
        if target_id is None:
            return 0
        az = _norm_az(az_deg)
        a = abs(az)
        if a >= 150.0:
            if self._sign not in (-1, 1):
                self._sign = preferred_turn_sign if preferred_turn_sign in (-1, 1) else (1 if az >= 0.0 else -1)
        elif a <= 120.0:
            self._sign = 0
        return self._sign


def is_route_sign_inverted(route_az_deg: float, direct_az_deg: float, *, min_deg: float = 3.0) -> bool:
    """Return True when active route azimuth and direct target azimuth point to opposite ears."""
    r_az = _norm_az(route_az_deg)
    d_az = _norm_az(direct_az_deg)
    return (r_az * d_az) < 0.0 and abs(r_az) >= min_deg and abs(d_az) >= min_deg


def should_use_route_direction(guidance: Any, target: OnFootTarget | None) -> bool:
    """Return True when voice/HUD cues must follow the routed steer direction instead of direct vector."""
    if guidance is None or target is None:
        return False
    if not getattr(guidance, 'using_structured_route', getattr(guidance, 'using_navmesh', False)):
        return False
    return bool(
        getattr(guidance, 'is_detour', False)
        or is_route_sign_inverted(getattr(guidance, 'next_waypoint_azimuth_deg', 0.0), target.azimuth_deg)
    )


def estimate_onfoot_yaw_dps(yaw_tracker: Any, bindings: dict | None) -> float:
    """Estimate current camera yaw rate (deg/s) for controllable deadband sizing."""
    from elite_access.onfoot_preset_specs import extract_onfoot_rotate_sensitivity

    if yaw_tracker is not None:
        val = getattr(yaw_tracker, 'measured_yaw_dps', None)
        if isinstance(val, (int, float)) and math.isfinite(val) and float(val) >= 15.0:
            return max(20.0, min(180.0, float(val)))
        if callable(getattr(yaw_tracker, 'status', None)):
            try:
                st = yaw_tracker.status()
            except Exception:
                st = {}
            if isinstance(st, dict):
                s_val = st.get('measured_yaw_dps')
                if isinstance(s_val, (int, float)) and math.isfinite(s_val) and float(s_val) >= 15.0:
                    return max(20.0, min(180.0, float(s_val)))
    sens = extract_onfoot_rotate_sensitivity(bindings)
    return max(25.0, min(160.0, round(sens * 195.0, 1)))


@dataclass(frozen=True)
class CanonicalSteerCommand:
    """Single source of truth for beacon pan, wedge bounds, voice direction, and steering."""

    target_id: str
    steer_az_deg: float
    wedge_min_az_deg: float
    wedge_max_az_deg: float
    wedge_half_width_deg: float = 0.0
    next_wp_dist_m: float = 0.0
    total_path_dist_m: float = 0.0
    is_detour: bool = False
    rear_turn_sign: int = 0
    forward_blocked: bool = False
    acquire_deg: float = 2.8


def build_canonical_steer_command(
    tracked_target: OnFootTarget | None,
    guidance: Any = None,
    *,
    forward_blocked: bool = False,
    rear_turn_sign: int = 0,
    acquire_deg: float = 2.8,
) -> CanonicalSteerCommand | None:
    """Build one canonical steering command consumed identically by audio, voice, and steering."""
    steer_tgt = getattr(guidance, 'steer_target', None) if guidance is not None else tracked_target
    base_tgt = steer_tgt if steer_tgt is not None else tracked_target
    if base_tgt is None:
        return None
    steer_az = _norm_az(float(getattr(base_tgt, 'azimuth_deg', 0.0)))
    hw = float(getattr(guidance, 'wedge_half_width_deg', 0.0) or 0.0) if guidance is not None else 0.0
    wmin = getattr(guidance, 'wedge_min_az_deg', None) if guidance is not None else None
    wmax = getattr(guidance, 'wedge_max_az_deg', None) if guidance is not None else None
    if wmin is None or wmax is None:
        wmin_f = steer_az - hw
        wmax_f = steer_az + hw
    else:
        wmin_f = _norm_az(float(wmin))
        wmax_f = _norm_az(float(wmax))
    next_d = (
        float(getattr(guidance, 'next_waypoint_distance_m', getattr(base_tgt, 'distance_m', 0.0)) or 0.0)
        if guidance is not None
        else float(getattr(base_tgt, 'distance_m', 0.0) or 0.0)
    )
    total_d = (
        float(getattr(guidance, 'total_path_distance_m', next_d) or next_d)
        if guidance is not None
        else next_d
    )
    is_det = should_use_route_direction(guidance, tracked_target) if tracked_target is not None else False
    return CanonicalSteerCommand(
        target_id=str(getattr(base_tgt, 'target_id', '')),
        steer_az_deg=steer_az,
        wedge_min_az_deg=wmin_f,
        wedge_max_az_deg=wmax_f,
        wedge_half_width_deg=max(0.0, hw),
        next_wp_dist_m=max(0.0, next_d),
        total_path_dist_m=max(0.0, total_d),
        is_detour=is_det,
        rear_turn_sign=rear_turn_sign if rear_turn_sign in (-1, 1) else 0,
        forward_blocked=bool(forward_blocked),
        acquire_deg=max(2.8, min(6.5, float(acquire_deg))),
    )


@dataclass(frozen=True)
class OnFootNavSolution:
    """Canonical single-tick on-foot navigation & sound-gate state consumed by runtime."""

    tracked_target: OnFootTarget | None = None
    steer_target: OnFootTarget | None = None
    guidance: Any = None
    motion_regime: str = 'idle'
    arrival_state: str = 'none'
    matched_prompt: OnFootInteractionPrompt | None = None
    resolved_floor_relation: str = 'same'
    beacon_enabled: bool = False
    hard_suppressed: bool = False
    directional_muted: bool = False
    arrival_triggered: bool = False
    forward_blocked: bool = False
    preferred_turn_sign: int = 0
    steer_command: CanonicalSteerCommand | None = None


def build_onfoot_nav_solution(
    snapshot: HumanoidStateSnapshot | None,
    *,
    tracked_target: OnFootTarget | None = None,
    guidance: Any = None,
    beacon_enabled: bool = False,
    hard_suppressed: bool = False,
    matched_prompt: OnFootInteractionPrompt | None = None,
    interact_ready: bool = False,
    interacted: bool = False,
    resolved_floor_relation: str = 'same',
    arrival_triggered: bool = False,
    forward_blocked: bool = False,
    preferred_turn_sign: int = 0,
    rear_turn_sign: int = 0,
    acquire_deg: float = 2.8,
) -> OnFootNavSolution:
    """Construct the canonical single-tick ``OnFootNavSolution``."""
    steer_target = (
        getattr(guidance, 'steer_target', None)
        if guidance is not None
        else tracked_target
    )
    if interacted:
        arrival_state = 'interacted'
    elif interact_ready:
        arrival_state = 'interact_ready'
    elif (
        tracked_target is not None
        and resolved_floor_relation == 'same'
        and float(getattr(tracked_target, 'distance_m', 999.0)) <= ELEVATOR_INTERACT_MAX_DIST_M
    ):
        arrival_state = 'approaching'
    else:
        arrival_state = 'none'
    directional_muted = bool(arrival_state == 'interact_ready' and not hard_suppressed)
    steer_cmd = build_canonical_steer_command(
        tracked_target,
        guidance,
        forward_blocked=forward_blocked,
        rear_turn_sign=rear_turn_sign,
        acquire_deg=acquire_deg,
    )
    return OnFootNavSolution(
        tracked_target=tracked_target,
        steer_target=steer_target,
        guidance=guidance,
        motion_regime=classify_motion_regime(snapshot),
        arrival_state=arrival_state,
        matched_prompt=matched_prompt,
        resolved_floor_relation=resolved_floor_relation,
        beacon_enabled=bool(beacon_enabled and steer_target is not None),
        hard_suppressed=bool(hard_suppressed),
        directional_muted=directional_muted,
        arrival_triggered=bool(arrival_triggered and not hard_suppressed),
        forward_blocked=bool(forward_blocked),
        preferred_turn_sign=preferred_turn_sign if preferred_turn_sign in (-1, 1) else 0,
        steer_command=steer_cmd,
    )


def evaluate_path_transition_cues(
    state_obj: Any,
    guidance: Any,
    *,
    beacon: Any = None,
    suppressed: bool = False,
    now: float | None = None,
) -> list[str]:
    """Emit waypoint-cleared chimes and concise stair/clear-line cues without spamming."""
    if suppressed or guidance is None or not guidance.using_structured_route:
        return []
    t_now = time.monotonic() if now is None else float(now)
    tid = guidance.steer_target.target_id
    prev_tid = getattr(state_obj, '_last_path_target_id', None)
    prev_inter = getattr(state_obj, '_last_path_inter_count', None)
    prev_cue = getattr(state_obj, '_last_path_cue', '')
    cur_inter = guidance.intermediate_waypoint_count
    cur_cue = guidance.segment_cue

    state_obj._last_path_target_id = tid
    state_obj._last_path_inter_count = cur_inter
    state_obj._last_path_cue = cur_cue

    if prev_tid != tid or prev_inter is None:
        if cur_cue in ('stairs_up', 'stairs_down'):
            state_obj._last_stair_voice_mono = t_now
            state_obj._last_stair_voice_cue = cur_cue
            state_obj._last_stair_voice_tid = tid
        return []

    out: list[str] = []
    if cur_inter < prev_inter and (t_now - getattr(state_obj, '_last_wp_ding_mono', 0.0)) >= WAYPOINT_CUE_COOLDOWN_S:
        state_obj._last_wp_ding_mono = t_now
        if beacon is not None:
            beacon.play_waypoint_cue()

    voice_ready = (t_now - getattr(state_obj, '_last_path_voice_mono', 0.0)) >= PATH_VOICE_CUE_COOLDOWN_S
    if voice_ready:
        if cur_cue in ('stairs_up', 'stairs_down') and cur_cue != prev_cue:
            stair_repeat = (
                getattr(state_obj, '_last_stair_voice_tid', None) == tid
                and getattr(state_obj, '_last_stair_voice_cue', '') == cur_cue
                and (t_now - getattr(state_obj, '_last_stair_voice_mono', 0.0)) < STAIR_VOICE_COOLDOWN_S
            )
            if not stair_repeat:
                state_obj._last_path_voice_mono = t_now
                state_obj._last_stair_voice_mono = t_now
                state_obj._last_stair_voice_cue = cur_cue
                state_obj._last_stair_voice_tid = tid
                out.append(
                    pick('계단 위로 올라가세요.', 'Go up the stairs.')
                    if cur_cue == 'stairs_up'
                    else pick('계단 아래로 내려가세요.', 'Go down the stairs.')
                )
        elif prev_inter > 0 and cur_inter == 0 and guidance.total_path_distance_m >= 3.0:
            state_obj._last_path_voice_mono = t_now
            out.append(pick('목적지 직선 구간입니다.', 'Clear straight path to target.'))
    return out


CORNER_PREALERT_MIN_DEG = 40.0
CORNER_PREALERT_MIN_SPEED_M_S = 0.85
DEST_PREALERT_MIN_SPEED_M_S = 1.15
PREALERT_COOLDOWN_S = 2.5


def evaluate_approach_slowdown_cue(
    state_obj: Any,
    pose: Any,
    tracked_target: OnFootTarget | None,
    guidance: Any = None,
    *,
    beacon: Any = None,
    suppressed: bool = False,
    interact_ready: bool = False,
    resolved_floor_relation: str = 'same',
    now: float | None = None,
    lang: str | None = None,
) -> str:
    """Emit speed-proportional pre-corner and pre-destination slowdown cues without spamming."""
    if suppressed or pose is None or interact_ready:
        return ''
    t_now = time.monotonic() if now is None else float(now)
    speed = float(getattr(pose, 'speed_m_s', 0.0) or 0.0)

    # A. Pre-Corner Alert (structured route with >= 2 waypoints)
    waypoints_w = getattr(guidance, 'waypoints_world', ()) if guidance is not None else ()
    if speed >= CORNER_PREALERT_MIN_SPEED_M_S and len(waypoints_w) >= 2:
        from elite_access.onfoot_wedge import compute_upcoming_corner_info

        info = compute_upcoming_corner_info(pose, waypoints_w)
        corner_warn_m = max(2.2, min(7.2, 0.65 + speed * 1.65))
        if info is not None:
            d_corner, wp0_az, signed_turn_deg, corner_key = info
            if abs(wp0_az) > 65.0 or d_corner > corner_warn_m + 2.0:
                state_obj._last_corner_warn_key = None
            if (
                0.6 <= d_corner <= corner_warn_m
                and abs(wp0_az) <= 35.0
                and abs(signed_turn_deg) >= CORNER_PREALERT_MIN_DEG
                and getattr(state_obj, '_last_corner_warn_key', None) != corner_key
                and (t_now - float(getattr(state_obj, '_last_corner_warn_mono', 0.0) or 0.0)) >= PREALERT_COOLDOWN_S
            ):
                state_obj._last_corner_warn_key = corner_key
                state_obj._last_corner_warn_mono = t_now
                if beacon is not None and callable(getattr(beacon, 'play_slowdown_cue', None)):
                    beacon.play_slowdown_cue()
                if signed_turn_deg > 0.0:
                    return pick('오른쪽 코너, 천천히.', 'Right corner, slow down.', lang=lang)
                return pick('왼쪽 코너, 천천히.', 'Left corner, slow down.', lang=lang)
        else:
            state_obj._last_corner_warn_key = None

    # B. Pre-Destination Alert (final leg inter_cnt == 0)
    if (
        tracked_target is not None
        and resolved_floor_relation == 'same'
        and getattr(tracked_target, 'kind', '') not in ('elevator_entry', 'elevator_exit')
    ):
        inter_cnt = int(getattr(guidance, 'intermediate_waypoint_count', 0) or 0) if guidance is not None else 0
        dist_m = float(getattr(tracked_target, 'distance_m', 999.0) or 999.0)
        steer_tgt = getattr(guidance, 'steer_target', None) if guidance is not None else tracked_target
        az = _norm_az(getattr(steer_tgt, 'azimuth_deg', 0.0)) if steer_tgt is not None else 0.0
        dest_warn_m = max(2.8, min(7.0, 0.90 + speed * 1.50))
        tid = tracked_target.target_id
        if dist_m > dest_warn_m + 0.5 or (speed >= 2.2 and dist_m > 2.2):
            state_obj._dest_warn_armed_tid = tid
        if getattr(state_obj, '_last_dest_warn_tid', None) == tid and dist_m > dest_warn_m + 2.5:
            state_obj._last_dest_warn_tid = None
        if (
            inter_cnt == 0
            and speed >= DEST_PREALERT_MIN_SPEED_M_S
            and 1.8 <= dist_m <= dest_warn_m
            and abs(az) <= 35.0
            and getattr(state_obj, '_dest_warn_armed_tid', None) == tid
            and getattr(state_obj, '_last_dest_warn_tid', None) != tid
            and (t_now - float(getattr(state_obj, '_last_dest_warn_mono', 0.0) or 0.0)) >= PREALERT_COOLDOWN_S
        ):
            state_obj._last_dest_warn_tid = tid
            state_obj._last_dest_warn_mono = t_now
            if beacon is not None and callable(getattr(beacon, 'play_slowdown_cue', None)):
                beacon.play_slowdown_cue()
            return pick('목적지 접근, 천천히.', 'Approaching target, slow down.', lang=lang)
    return ''


ONFOOT_TRACE_INTERVAL_S = 0.25


def maybe_record_onfoot_trace(
    runtime: Any,
    snap: HumanoidStateSnapshot | None,
    nav_sol: OnFootNavSolution,
    *,
    beacon: Any = None,
    yaw_tracker: Any = None,
    cam_yaw: float | None = None,
    manual_turn: bool = False,
    locomotion: Any = None,
    now: float | None = None,
) -> bool:
    """Record compact 0.25 s on-foot trajectory telemetry into session observations."""
    record_fn = getattr(runtime, 'record', None)
    if not callable(record_fn) or snap is None or not getattr(snap, 'on_foot', False):
        return False
    pose = getattr(snap, 'pose', None)
    if pose is None:
        return False
    speed = float(getattr(pose, 'speed_m_s', 0.0) or 0.0)
    if not (nav_sol.beacon_enabled or speed >= 0.25 or manual_turn):
        return False
    t_now = time.monotonic() if now is None else float(now)
    last_t = float(getattr(runtime, '_last_onfoot_trace_mono', 0.0) or 0.0)
    if last_t > 0.0 and (t_now - last_t) < ONFOOT_TRACE_INTERVAL_S:
        return False
    runtime._last_onfoot_trace_mono = t_now

    cmd = nav_sol.steer_command
    tracked = nav_sol.tracked_target
    meas_dps = None
    if yaw_tracker is not None:
        raw_dps = getattr(yaw_tracker, 'measured_yaw_dps', None)
        if isinstance(raw_dps, (int, float)) and math.isfinite(raw_dps):
            meas_dps = float(raw_dps)
        elif callable(getattr(yaw_tracker, 'status', None)):
            try:
                meas_dps = (yaw_tracker.status() or {}).get('measured_yaw_dps')
            except Exception:
                meas_dps = None
    wp = pose.world_pos
    yaw_val = round(float(cam_yaw), 1) if (cam_yaw is not None and math.isfinite(cam_yaw)) else None
    payload = {
        'zone': str(getattr(snap, 'zone', '') or ''),
        'pos': [round(float(wp[0]), 2), round(float(wp[1]), 2), round(float(wp[2]), 2)],
        'yaw_deg': yaw_val,
        'yaw_src': str(getattr(pose, 'pose_yaw_source', '') or ''),
        'speed_m_s': round(speed, 2),
        'pitch_deg': getattr(pose, 'gaze_pitch_deg', None),
        'target_id': str(getattr(tracked, 'target_id', '') or ''),
        'steer_az': round(float(cmd.steer_az_deg), 1) if cmd is not None else None,
        'direct_az': round(float(getattr(tracked, 'azimuth_deg', 0.0)), 1) if tracked is not None else None,
        'dist_m': round(float(getattr(tracked, 'distance_m', 0.0)), 2) if tracked is not None else None,
        'total_m': round(float(cmd.total_path_dist_m), 2) if cmd is not None else None,
        'wedge_hw': round(float(cmd.wedge_half_width_deg), 1) if cmd is not None else None,
        'acq_deg': round(float(cmd.acquire_deg), 2) if cmd is not None else None,
        'fwd_blk': bool(nav_sol.forward_blocked),
        'arrival': str(nav_sol.arrival_state or ''),
        'beacon_mode': str(getattr(beacon, '_beacon_mode', '') or '') if beacon is not None else '',
        'manual_turn': bool(manual_turn),
        'meas_dps': meas_dps,
    }
    if locomotion is not None:
        eye_h = getattr(locomotion, 'last_eye_height_m', None)
        payload['eye_h'] = round(float(eye_h), 3) if isinstance(eye_h, (int, float)) and math.isfinite(eye_h) else None
        payload['posture'] = str(getattr(locomotion, 'posture', '') or '')
        payload['gait'] = str(getattr(locomotion, 'gait', '') or '')
    try:
        record_fn('system', 'onfoot_nav_trace', payload)
    except Exception:
        return False
    return True
