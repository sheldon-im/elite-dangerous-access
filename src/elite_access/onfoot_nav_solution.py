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
SHIP_BOARDING_RING_MAX_DIST_M = 1.2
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
        if dist > ELEVATOR_INTERACT_MAX_DIST_M:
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
