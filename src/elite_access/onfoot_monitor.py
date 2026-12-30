"""Live Odyssey on-foot event monitor: proximity [E] prompts, zones, gaze guard, and stuck detection."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import math
import os
import time
from typing import Callable

from elite_access.i18n import pick, t
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootInteractionPrompt, OnFootTarget
from .onfoot_locomotion import OnFootLocomotionTracker
from .onfoot_nav_solution import is_target_interact_ready, match_interaction_prompt

GAZE_PITCH_ALERT_DEG = 20.0
GAZE_PITCH_RESET_DEG = 12.0
GAZE_PITCH_HOLD_S = 0.8
GAZE_PITCH_COOLDOWN_S = 6.0

CLOSE_RANGE_ENTER_M = 4.5
CLOSE_RANGE_EXIT_M = 5.6
CLOSE_AIM_CONE_DEG = 12.0
CLOSE_GAZE_PITCH_DEG = 12.0
CLOSE_GUIDE_COOLDOWN_S = 2.4
CLOSE_GUIDE_REPEAT_S = 5.2
CLOSE_GUIDE_TURN_UPDATE_S = 1.6
CLOSE_GUIDE_ANGLE_CHANGE_DEG = 35.0

STUCK_HOLD_S = 0.9
STUCK_MAX_DISPLACEMENT_M = 0.12
STUCK_MOVE_RESET_M = 0.35
STUCK_COOLDOWN_S = 3.5

PROMPT_COOLDOWN_S = 1.4
PROMPT_DROP_HOLD_S = 0.45
PROMPT_HOLD_MAX_MOVE_M = 0.25
PROMPT_HOLD_MAX_YAW_DEG = 10.0
PROMPT_HOLD_MAX_PITCH_DEG = 8.0
PROMPT_EXPLICIT_CLEAR_TICKS = 2

FLOOR_ENTER_DELTA_M = 2.40
FLOOR_EXIT_DELTA_M = 1.65
FLOOR_DWELL_S = 0.20
FLOOR_STATELESS_THRESHOLD_M = 2.2

_VK_W = 0x57
_VK_A = 0x41
_VK_S = 0x53
_VK_D = 0x44


def default_movement_vector() -> tuple[float, float]:
    """Return ``(right_in, fwd_in)`` from currently held WASD keys (Windows read-only query)."""
    if os.name != 'nt':
        return (0.0, 0.0)
    try:
        user32 = ctypes.windll.user32
        fwd = (1.0 if (user32.GetAsyncKeyState(_VK_W) & 0x8000) else 0.0) - (
            1.0 if (user32.GetAsyncKeyState(_VK_S) & 0x8000) else 0.0
        )
        right = (1.0 if (user32.GetAsyncKeyState(_VK_D) & 0x8000) else 0.0) - (
            1.0 if (user32.GetAsyncKeyState(_VK_A) & 0x8000) else 0.0
        )
        return (right, fwd)
    except Exception:
        return (0.0, 0.0)


def default_movement_key_held() -> bool:
    """Return True if any WASD movement key is currently pressed (Windows read-only query)."""
    r, f = default_movement_vector()
    return r != 0.0 or f != 0.0


@dataclass
class _FloorEntryState:
    latched: str = 'same'
    pending_state: str | None = None
    pending_since: float | None = None


class OnFootFloorStateTracker:
    """Pure-position Schmitt-Trigger floor tracker (enter >= 2.40m, exit <= 1.65m, 0.20s dwell)."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._states: dict[str, _FloorEntryState] = {}
        self._zone: str = ''

    def reset(self) -> None:
        self._states.clear()
        self._zone = ''

    @staticmethod
    def stateless_relation(floor_delta_m: float) -> str:
        """Stateless +-2.2m fallback for callers without temporal tracking."""
        dy = float(floor_delta_m)
        if dy >= FLOOR_STATELESS_THRESHOLD_M:
            return 'upper'
        if dy <= -FLOOR_STATELESS_THRESHOLD_M:
            return 'lower'
        return 'same'

    def resolve(
        self,
        target: OnFootTarget | None,
        *,
        now: float | None = None,
        zone: str = '',
    ) -> str:
        if target is None:
            return 'same'
        if zone and self._zone and zone != self._zone:
            self._states.clear()
        if zone:
            self._zone = zone
        dy = float(getattr(target, 'floor_delta_m', 0.0))
        if not getattr(target, 'has_exact_3d', True):
            return self.stateless_relation(dy)
        t_now = self._clock() if now is None else float(now)
        tid = target.target_id
        st = self._states.get(tid)
        if st is None:
            init_rel = 'upper' if dy >= FLOOR_ENTER_DELTA_M else ('lower' if dy <= -FLOOR_ENTER_DELTA_M else 'same')
            self._states[tid] = _FloorEntryState(latched=init_rel)
            if len(self._states) > 64:
                oldest = next(iter(self._states))
                if oldest != tid:
                    self._states.pop(oldest, None)
            return init_rel

        cur = st.latched
        if cur == 'same':
            desired = 'upper' if dy >= FLOOR_ENTER_DELTA_M else ('lower' if dy <= -FLOOR_ENTER_DELTA_M else 'same')
        elif cur == 'upper':
            desired = 'lower' if dy <= -FLOOR_ENTER_DELTA_M else ('same' if dy <= FLOOR_EXIT_DELTA_M else 'upper')
        else:
            desired = 'upper' if dy >= FLOOR_ENTER_DELTA_M else ('same' if dy >= -FLOOR_EXIT_DELTA_M else 'lower')

        if desired == cur:
            st.pending_state = None
            st.pending_since = None
            return cur
        if st.pending_state != desired:
            st.pending_state = desired
            st.pending_since = t_now
            return cur
        if st.pending_since is not None and (t_now - st.pending_since) >= FLOOR_DWELL_S:
            st.latched = desired
            st.pending_state = None
            st.pending_since = None
        return st.latched


@dataclass(frozen=True)
class OnFootMonitorEvents:
    """Structured announcements and cue requests emitted from one monitor tick."""

    messages: tuple[str, ...] = ()
    play_arrival_cue: bool = False
    interact_ready: bool = False
    matched_prompt: OnFootInteractionPrompt | None = None
    resolved_floor_relation: str = 'same'


class OnFootMonitor:
    """Tracks live on-foot state transitions without spamming speech."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        movement_key_held_fn: Callable[[], bool] | None = None,
        movement_vector_fn: Callable[[], tuple[float, float]] | None = None,
    ) -> None:
        self._clock = clock or time.monotonic
        self._movement_key_held_fn = movement_key_held_fn
        self._movement_vector_fn = movement_vector_fn or default_movement_vector
        self._floor_tracker = OnFootFloorStateTracker(clock=self._clock)
        self._locomotion = OnFootLocomotionTracker(clock=self._clock)
        self._last_zone: str | None = None
        self._last_prompt_sig: tuple[str, str, str, bool] | None = None
        self._last_prompt_mono: float = -1000.0
        self._held_prompt: OnFootInteractionPrompt | None = None
        self._held_prompt_mono: float = 0.0
        self._held_prompt_pos: tuple[float, float, float] | None = None
        self._held_prompt_fwd: tuple[float, float, float] | None = None
        self._held_prompt_pitch: float | None = None
        self._explicit_clear_streak: int = 0
        self._last_ship_ring_ready: bool = False
        self._last_subtitle: str = ''
        self._pitch_off_since: float | None = None
        self._pitch_alerted: bool = False
        self._last_pitch_alert_mono: float = -1000.0
        self._move_anchor_pos: tuple[float, float, float] | None = None
        self._move_anchor_mono: float | None = None
        self._stuck_alerted: bool = False
        self._last_stuck_alert_mono: float = -1000.0
        self._close_target_id: str | None = None
        self._close_last_kind: str = ''
        self._close_last_az: float | None = None
        self._close_last_mono: float = -1000.0
        self._close_prompt_seen: bool = False

    def is_moving_forward(self) -> bool:
        """Return True when the player is holding forward movement input (W)."""
        try:
            _r, fwd = self._movement_vector_fn()
            return float(fwd) > 0.15
        except Exception:
            return False

    def reset(self) -> None:
        self._floor_tracker.reset()
        self._locomotion.reset()
        self._last_zone = None
        self._last_prompt_sig = None
        self._last_prompt_mono = -1000.0
        self._held_prompt = None
        self._held_prompt_mono = 0.0
        self._held_prompt_pos = None
        self._held_prompt_fwd = None
        self._held_prompt_pitch = None
        self._explicit_clear_streak = 0
        self._last_ship_ring_ready = False
        self._last_subtitle = ''
        self._pitch_off_since = None
        self._pitch_alerted = False
        self._last_pitch_alert_mono = -1000.0
        self._move_anchor_pos = None
        self._move_anchor_mono = None
        self._stuck_alerted = False
        self._last_stuck_alert_mono = -1000.0
        self._close_target_id = None
        self._close_last_kind = ''
        self._close_last_az = None
        self._close_last_mono = -1000.0
        self._close_prompt_seen = False

    def resolve_floor_relation(self, target: OnFootTarget | None, *, zone: str = '') -> str:
        return self._floor_tracker.resolve(target, now=self._clock(), zone=zone)

    @property
    def locomotion_tracker(self) -> OnFootLocomotionTracker:
        return self._locomotion

    def locomotion_summary(self, *, lang: str | None = None) -> str:
        return self._locomotion.format_state_summary(lang=lang)

    def _clear_prompt_hold(self) -> None:
        self._held_prompt = None
        self._held_prompt_mono = 0.0
        self._held_prompt_pos = None
        self._held_prompt_fwd = None
        self._held_prompt_pitch = None
        self._explicit_clear_streak = 0

    def _within_prompt_hold_bounds(self, snapshot: HumanoidStateSnapshot, now: float) -> bool:
        if self._held_prompt is None or (now - self._held_prompt_mono) > PROMPT_DROP_HOLD_S:
            return False
        pose = getattr(snapshot, 'pose', None)
        if pose is None:
            return True
        if self._held_prompt_pos is not None:
            dx = pose.world_pos[0] - self._held_prompt_pos[0]
            dy = pose.world_pos[1] - self._held_prompt_pos[1]
            dz = pose.world_pos[2] - self._held_prompt_pos[2]
            if math.sqrt(dx * dx + dy * dy + dz * dz) >= PROMPT_HOLD_MAX_MOVE_M:
                return False
        if self._held_prompt_fwd is not None:
            dot = max(-1.0, min(1.0, (
                pose.forward[0] * self._held_prompt_fwd[0]
                + pose.forward[1] * self._held_prompt_fwd[1]
                + pose.forward[2] * self._held_prompt_fwd[2]
            )))
            if math.degrees(math.acos(dot)) >= PROMPT_HOLD_MAX_YAW_DEG:
                return False
        if self._held_prompt_pitch is not None and pose.gaze_pitch_deg is not None and math.isfinite(pose.gaze_pitch_deg):
            if abs(pose.gaze_pitch_deg - self._held_prompt_pitch) >= PROMPT_HOLD_MAX_PITCH_DEG:
                return False
        return True

    @staticmethod
    def _format_zone_transition(zone: str, *, lang: str | None = None) -> str:
        mapping: dict[str, tuple[str, str]] = {
            'hangar': ('격납고에 진입했습니다.', 'Entered hangar.'),
            'concourse': ('콩코스에 도착했습니다.', 'Arrived at concourse.'),
            'station_interior': ('정거장 내부에 진입했습니다.', 'Entered station interior.'),
            'planet_exterior': ('행성 표면에 진입했습니다.', 'On planet surface.'),
            'planet_interior': ('행성 시설 내부에 진입했습니다.', 'Entered settlement interior.'),
        }
        pair = mapping.get(zone)
        return pick(pair[0], pair[1], lang=lang) if pair else ''

    @staticmethod
    def _format_interaction_prompt(prompt: OnFootInteractionPrompt) -> str:
        parts: list[str] = []
        obj_low = prompt.object_name.strip().lower()
        vnm_low = prompt.vendor_name.strip().lower()
        vendor_matches_obj = (
            not obj_low
            or (bool(vnm_low) and (vnm_low == obj_low or vnm_low in obj_low or obj_low in vnm_low))
        )
        if vendor_matches_obj:
            if prompt.vendor_name:
                parts.append(prompt.vendor_name)
            if (
                prompt.vendor_class
                and prompt.vendor_class.lower() != prompt.vendor_name.lower()
                and prompt.vendor_class.lower() != prompt.action_text.strip().lower()
            ):
                parts.append(prompt.vendor_class)
        if prompt.object_name and all(prompt.object_name.lower() != p.lower() for p in parts):
            parts.append(prompt.object_name)
        act_bits = [b for b in (prompt.action_text, prompt.binding_text) if b]
        if act_bits:
            parts.append(' '.join(act_bits))
        return ', '.join(parts)

    @staticmethod
    def _format_stuck_message(
        escape: tuple[str, float] | None,
        *,
        lang: str | None = None,
    ) -> str:
        base = pick('앞이 막혔습니다.', 'Blocked ahead.', lang=lang)
        if escape is None:
            return base
        action, deg = escape
        if action == 'turn':
            adeg = int(round(abs(deg)))
            if deg > 0.0:
                return f"{base} {t('오른쪽 {}도 방향으로 도세요.', 'Turn right {} degrees.', adeg, lang=lang)}"
            return f"{base} {t('왼쪽 {}도 방향으로 도세요.', 'Turn left {} degrees.', adeg, lang=lang)}"
        if action == 'step_left':
            return f"{base} {pick('왼쪽으로 두 걸음 피하세요.', 'Sidestep left two steps.', lang=lang)}"
        if action == 'step_right':
            return f"{base} {pick('오른쪽으로 두 걸음 피하세요.', 'Sidestep right two steps.', lang=lang)}"
        if action == 'step_back_left':
            return f"{base} {pick('뒤로 한 걸음 물러난 뒤 왼쪽으로 피하세요.', 'Step back and go left.', lang=lang)}"
        if action == 'step_back_right':
            return f"{base} {pick('뒤로 한 걸음 물러난 뒤 오른쪽으로 피하세요.', 'Step back and go right.', lang=lang)}"
        if action == 'step_back':
            return f"{base} {pick('뒤로 두 걸음 물러나세요.', 'Step back two steps.', lang=lang)}"
        if action == 'detour_right':
            return f"{base} {pick('비콘을 오른쪽 우회 지점으로 옮겼습니다.', 'Beacon shifted to a right detour.', lang=lang)}"
        if action == 'detour_left':
            return f"{base} {pick('비콘을 왼쪽 우회 지점으로 옮겼습니다.', 'Beacon shifted to a left detour.', lang=lang)}"
        if action == 'detour_back_right':
            return f"{base} {pick('뒤로 물러난 뒤 오른쪽 우회 비콘을 따라가세요.', 'Step back and follow the right detour beacon.', lang=lang)}"
        if action == 'detour_back_left':
            return f"{base} {pick('뒤로 물러난 뒤 왼쪽 우회 비콘을 따라가세요.', 'Step back and follow the left detour beacon.', lang=lang)}"
        if action == 'sidestep_either':
            return f"{base} {pick('좌우로 두 걸음 피해 돌아가세요.', 'Sidestep left or right around the obstacle.', lang=lang)}"
        return base

    def _evaluate_close_range_assist(
        self,
        snapshot: HumanoidStateSnapshot,
        tracked_target: OnFootTarget | None,
        guidance,
        *,
        now: float,
        prompt_in_range: bool,
        resolved_floor_relation: str = 'same',
        cam_yaw_dps: float = 0.0,
        lang: str | None = None,
    ) -> str:
        """Guide final 4.5m horizontal/vertical alignment so blind players lock onto [E] quickly."""
        if abs(float(cam_yaw_dps)) > 15.0:
            return ''
        if tracked_target is None or snapshot.pose is None:
            self._close_target_id = None
            self._close_last_kind = ''
            self._close_last_az = None
            self._close_prompt_seen = False
            return ''

        if tracked_target.target_id != self._close_target_id:
            self._close_target_id = tracked_target.target_id
            self._close_last_kind = ''
            self._close_last_az = None
            self._close_last_mono = -1000.0
            self._close_prompt_seen = False

        if prompt_in_range:
            self._close_prompt_seen = True
            return ''

        dist = float(tracked_target.distance_m)
        if resolved_floor_relation != 'same' or dist > CLOSE_RANGE_EXIT_M:
            self._close_last_kind = ''
            self._close_prompt_seen = False
            return ''

        inter_cnt = int(getattr(guidance, 'intermediate_waypoint_count', 0) or 0) if guidance is not None else 0
        # Wait until on the final unobstructed approach leg: never coach straight-line [E] aiming
        # while an intermediate NavMesh/detour corner waypoint remains active (e.g., behind a booth side wall).
        if dist > CLOSE_RANGE_ENTER_M or inter_cnt > 0:
            if inter_cnt > 0:
                self._close_last_kind = ''
            return ''

        from .onfoot_scanner import format_distance_m

        steer_tgt = getattr(guidance, 'steer_target', None) if guidance is not None else tracked_target
        aim_tgt = steer_tgt if steer_tgt is not None else tracked_target
        az = ((float(aim_tgt.azimuth_deg) + 180.0) % 360.0) - 180.0
        abs_az = abs(az)
        pitch = snapshot.pose.gaze_pitch_deg
        prompt = snapshot.interaction_prompt
        too_far_aimed = bool(
            prompt is not None
            and not prompt.in_interact_range
            and 'too far' in (prompt.action_text or '').strip().lower()
            and (prompt.object_name or '').strip().lower() != 'seat'
        )
        dist_txt = format_distance_m(dist, lang=lang)

        kind = ''
        msg = ''
        if tracked_target.kind == 'ship_boarding':
            if dist <= 0.8:
                return ''
            if abs_az > 10.0:
                deg = int(round(abs_az))
                kind = 'board_turn_r' if az > 0.0 else 'board_turn_l'
                msg = (
                    t('탑승구 {}, 오른쪽 {}도 방향입니다.', 'Boarding ring {}, right {} degrees.', dist_txt, deg, lang=lang)
                    if az > 0.0
                    else t('탑승구 {}, 왼쪽 {}도 방향입니다.', 'Boarding ring {}, left {} degrees.', dist_txt, deg, lang=lang)
                )
            else:
                kind = 'board_step'
                msg = t(
                    '탑승구 정면 {}, 조금 더 들어가면 탑승 패널이 열립니다.',
                    'Boarding ring {} ahead, step inside to board.',
                    dist_txt, lang=lang,
                )
        elif too_far_aimed:
            kind = 'too_far_step'
            msg = pick('대상이 조준되었습니다. 반 걸음 더 가까이 가세요.', 'Target aimed. Move half a step closer.', lang=lang)
        elif abs_az > CLOSE_AIM_CONE_DEG:
            deg = int(round(abs_az))
            kind = f"aim_turn_{'r' if az > 0.0 else 'l'}_{'big' if abs_az > 25.0 else 'small'}"
            if abs_az <= 22.0:
                msg = (
                    t('조금만 오른쪽 {}도 돌리세요, {}.', 'Turn slightly right {} degrees, {}.', deg, dist_txt, lang=lang)
                    if az > 0.0
                    else t('조금만 왼쪽 {}도 돌리세요, {}.', 'Turn slightly left {} degrees, {}.', deg, dist_txt, lang=lang)
                )
            else:
                msg = (
                    t('목적지 {}, 오른쪽으로 {}도 돌아 마주 보세요.', 'Target {}, turn right {} degrees to face it.', dist_txt, deg, lang=lang)
                    if az > 0.0
                    else t('목적지 {}, 왼쪽으로 {}도 돌아 마주 보세요.', 'Target {}, turn left {} degrees to face it.', dist_txt, deg, lang=lang)
                )
        elif pitch is not None and math.isfinite(pitch) and abs(pitch) >= CLOSE_GAZE_PITCH_DEG:
            kind = 'aim_pitch_down' if pitch > 0.0 else 'aim_pitch_up'
            msg = (
                pick('시선을 조금 내려 정면을 맞추세요.', 'Tilt gaze slightly down to aim.', lang=lang)
                if pitch > 0.0
                else pick('시선을 조금 올려 정면을 맞추세요.', 'Tilt gaze slightly up to aim.', lang=lang)
            )
        else:
            if tracked_target.category == 'elevator':
                reach_m = 3.2
            elif tracked_target.category in ('vendor', 'npc'):
                reach_m = 2.2
            else:
                reach_m = 1.8
            if tracked_target.category == 'elevator' and dist <= 2.4:
                kind = 'aim_elevator_panel'
                msg = pick(
                    '엘리베이터 문 바로 앞입니다. 반 걸음 물러나거나 좌우로 조금 둘러보며 E 키를 맞추세요.',
                    'Right at the elevator doors. Step half a pace back or sweep slightly left or right to catch the E prompt.',
                    lang=lang,
                )
            elif dist > reach_m:
                kind = 'aim_step_closer'
                msg = t('정면 {}, 조금 더 가까이 가세요.', 'Straight ahead {}, step closer.', dist_txt, lang=lang)
            else:
                kind = 'aim_sweep_e'
                msg = t(
                    '바로 앞 {}입니다. 좌우로 조금씩 둘러보며 E 키 지점을 맞추세요.',
                    'Right ahead {}. Sweep slightly left or right to catch the E prompt.',
                    dist_txt, lang=lang,
                )

        if not kind or not msg:
            return ''
        elapsed = now - self._close_last_mono
        is_turn_kind = kind.startswith('board_turn_') or kind.startswith('aim_turn_')
        big_turn_progress = bool(
            is_turn_kind
            and self._close_last_az is not None
            and abs(((az - self._close_last_az + 180.0) % 360.0) - 180.0) >= CLOSE_GUIDE_ANGLE_CHANGE_DEG
        )
        if self._close_last_mono > -999.0:
            min_cd = CLOSE_GUIDE_TURN_UPDATE_S if big_turn_progress else CLOSE_GUIDE_COOLDOWN_S
            if elapsed < min_cd:
                return ''
            if kind == self._close_last_kind and not big_turn_progress and elapsed < CLOSE_GUIDE_REPEAT_S:
                return ''
        self._close_last_kind = kind
        self._close_last_az = az
        self._close_last_mono = now
        return msg

    def update(
        self,
        snapshot: HumanoidStateSnapshot | None,
        *,
        menu_open: bool = False,
        foreground: bool = True,
        tracked_target: OnFootTarget | None = None,
        guidance=None,
        navmesh=None,
        detour_tracker=None,
        active_root: str | None = None,
        cam_yaw_dps: float = 0.0,
        lang: str | None = None,
    ) -> OnFootMonitorEvents:
        """Process a fresh ``HumanoidStateSnapshot`` and return any new speech/cue events."""
        now = self._clock()
        if snapshot is None or not snapshot.on_foot:
            self.reset()
            return OnFootMonitorEvents()

        messages: list[str] = []
        play_arrival = False

        # 1. Zone transition (Hangar <-> Concourse <-> Planet)
        cur_zone = snapshot.zone
        if self._last_zone is None:
            self._last_zone = cur_zone
        elif cur_zone != self._last_zone and cur_zone != 'not_on_foot':
            self._last_zone = cur_zone
            self._floor_tracker.reset()
            self._locomotion.reset()
            self._clear_prompt_hold()
            self._last_ship_ring_ready = False
            self._close_target_id = None
            self._close_last_kind = ''
            self._close_last_mono = -1000.0
            self._close_prompt_seen = False
            zmsg = self._format_zone_transition(cur_zone, lang=lang)
            if zmsg:
                messages.append(zmsg)

        resolved_floor = self._floor_tracker.resolve(tracked_target, now=now, zone=cur_zone)

        # 2. NPC dialogue subtitle (even while HumanoidDialogueApp is open)
        sub = (snapshot.dialogue_subtitle or '').strip()
        if sub and sub != self._last_subtitle:
            self._last_subtitle = sub
            messages.append(sub)
        elif not sub:
            self._last_subtitle = ''

        # Skip spatial navigation prompts/guards while menu is open or window unfocused
        if menu_open or not foreground:
            self._locomotion.pause()
            self._move_anchor_pos = None
            self._move_anchor_mono = None
            self._pitch_off_since = None
            return OnFootMonitorEvents(
                messages=tuple(messages),
                play_arrival_cue=False,
                interact_ready=False,
                matched_prompt=None,
                resolved_floor_relation=resolved_floor,
            )

        messages.extend(self._locomotion.update(snapshot, now=now, lang=lang))

        # 3. Proximity [E] interaction prompt from HumanoidMarkersApp (multi-candidate + 0.45s drop hold + 2-tick clear)
        prompt = snapshot.interaction_prompt
        matched_prompt = match_interaction_prompt(
            snapshot,
            tracked_target,
            active_root=active_root,
            resolved_floor_relation=resolved_floor,
        )
        ship_ring_ready = bool(
            tracked_target is not None
            and tracked_target.category == 'ship'
            and is_target_interact_ready(
                snapshot,
                tracked_target,
                active_root=active_root,
                resolved_floor_relation=resolved_floor,
            )
        )
        prompt_active_ready = False
        effective_prompt: OnFootInteractionPrompt | None = None
        if matched_prompt is not None:
            prompt_active_ready = True
            effective_prompt = matched_prompt
            self._held_prompt = matched_prompt
            self._held_prompt_mono = now
            self._held_prompt_pos = snapshot.pose.world_pos if snapshot.pose is not None else None
            self._held_prompt_fwd = snapshot.pose.forward if snapshot.pose is not None else None
            self._held_prompt_pitch = snapshot.pose.gaze_pitch_deg if snapshot.pose is not None else None
            self._explicit_clear_streak = 0
            sig = matched_prompt.signature
            if sig != self._last_prompt_sig and (now - self._last_prompt_mono) >= PROMPT_COOLDOWN_S:
                self._last_prompt_sig = sig
                self._last_prompt_mono = now
                text = self._format_interaction_prompt(matched_prompt)
                if text:
                    messages.append(text)
                    play_arrival = True
        elif prompt is None:
            # Packet drop / skipped markers poll: preserve dedupe signature and hold interact_ready for 0.45s
            if self._within_prompt_hold_bounds(snapshot, now):
                prompt_active_ready = True
                effective_prompt = self._held_prompt
            else:
                self._clear_prompt_hold()
        else:
            suppress_ambient_seat = bool(
                tracked_target is not None
                and tracked_target.category in ('vendor', 'terminal', 'elevator', 'npc', 'ship')
                and (prompt.object_name or '').strip().lower() == 'seat'
            )
            if not suppress_ambient_seat:
                self._last_prompt_sig = None
            self._explicit_clear_streak += 1
            if self._explicit_clear_streak < PROMPT_EXPLICIT_CLEAR_TICKS and self._within_prompt_hold_bounds(snapshot, now):
                prompt_active_ready = True
                effective_prompt = self._held_prompt
            else:
                self._clear_prompt_hold()

        if ship_ring_ready and not self._last_ship_ring_ready:
            play_arrival = True
        self._last_ship_ring_ready = ship_ring_ready
        eff_interact_ready = bool(prompt_active_ready or ship_ring_ready)

        # 3b. Close-range [E] interaction-spot alignment assist (<= 4.5m of tracked target)
        close_msg = self._evaluate_close_range_assist(
            snapshot,
            tracked_target,
            guidance,
            now=now,
            prompt_in_range=eff_interact_ready,
            resolved_floor_relation=resolved_floor,
            cam_yaw_dps=cam_yaw_dps,
            lang=lang,
        )
        if close_msg and not messages:
            messages.append(close_msg)

        # 4. Gaze pitch guard (only when tilted >= +-20 deg from eye level)
        pitch = snapshot.pose.gaze_pitch_deg if snapshot.pose is not None else None
        if pitch is not None and math.isfinite(pitch):
            if abs(pitch) >= GAZE_PITCH_ALERT_DEG:
                if self._pitch_off_since is None:
                    self._pitch_off_since = now
                elif (
                    not self._pitch_alerted
                    and (now - self._pitch_off_since) >= GAZE_PITCH_HOLD_S
                    and (now - self._last_pitch_alert_mono) >= GAZE_PITCH_COOLDOWN_S
                ):
                    self._pitch_alerted = True
                    self._last_pitch_alert_mono = now
                    deg = int(round(abs(pitch)))
                    if pitch > 0.0:
                        messages.append(t(
                            '시선이 위 {}도입니다. 아래로 내려 수평을 맞추세요.',
                            'Looking up {} degrees. Tilt down to level gaze.',
                            deg, lang=lang,
                        ))
                    else:
                        messages.append(t(
                            '시선이 아래 {}도입니다. 위로 올려 수평을 맞추세요.',
                            'Looking down {} degrees. Tilt up to level gaze.',
                            deg, lang=lang,
                        ))
            elif abs(pitch) <= GAZE_PITCH_RESET_DEG:
                self._pitch_off_since = None
                self._pitch_alerted = False
        else:
            self._pitch_off_since = None

        # 5. Obstacle-stuck detector (WASD held >= 0.9s with near-zero 3D displacement)
        if snapshot.pose is not None:
            pos = snapshot.pose.world_pos
            if self._movement_key_held_fn is not None:
                is_moving_input = bool(self._movement_key_held_fn())
                move_vec = (0.0, 1.0) if is_moving_input else (0.0, 0.0)
            else:
                move_vec = self._movement_vector_fn()
                is_moving_input = (move_vec[0] != 0.0 or move_vec[1] != 0.0)
            if is_moving_input:
                if self._move_anchor_pos is None or self._move_anchor_mono is None:
                    self._move_anchor_pos = pos
                    self._move_anchor_mono = now
                else:
                    disp = math.sqrt(
                        (pos[0] - self._move_anchor_pos[0]) ** 2
                        + (pos[1] - self._move_anchor_pos[1]) ** 2
                        + (pos[2] - self._move_anchor_pos[2]) ** 2
                    )
                    if disp >= STUCK_MOVE_RESET_M:
                        self._move_anchor_pos = pos
                        self._move_anchor_mono = now
                        self._stuck_alerted = False
                    elif (
                        disp < STUCK_MAX_DISPLACEMENT_M
                        and (now - self._move_anchor_mono) >= STUCK_HOLD_S
                        and not self._stuck_alerted
                        and (now - self._last_stuck_alert_mono) >= STUCK_COOLDOWN_S
                    ):
                        self._stuck_alerted = True
                        self._last_stuck_alert_mono = now
                        escape = None
                        steer_tgt = (
                            getattr(guidance, 'steer_target', None)
                            if guidance is not None
                            else tracked_target
                        )
                        nav_covers_player = bool(
                            navmesh is not None
                            and getattr(navmesh, 'polys', None)
                            and navmesh.contains_world_point(snapshot.pose.world_pos, margin_m=8.0)
                        )
                        steer_az = (
                            ((float(steer_tgt.azimuth_deg) + 180.0) % 360.0) - 180.0
                            if steer_tgt is not None
                            else 0.0
                        )
                        if (
                            not nav_covers_player
                            and detour_tracker is not None
                            and tracked_target is not None
                        ):
                            # Always persist the physical obstacle along the attempted WASD vector;
                            # only ask the player to turn first when already facing >= 55 deg away from beacon.
                            det_escape = detour_tracker.record_block(
                                snapshot.pose,
                                tracked_target,
                                zone=snapshot.zone,
                                steer_target=steer_tgt,
                                move_vec_local=move_vec,
                            )
                            if abs(steer_az) >= 55.0:
                                escape = ('turn', steer_az)
                            else:
                                escape = det_escape
                        elif navmesh is not None or steer_tgt is not None:
                            from .onfoot_pathfinder import compute_stuck_escape_guidance
                            escape = compute_stuck_escape_guidance(navmesh, snapshot.pose, steer_tgt)
                        messages.append(self._format_stuck_message(escape, lang=lang))
            else:
                self._move_anchor_pos = None
                self._move_anchor_mono = None
                self._stuck_alerted = False

        return OnFootMonitorEvents(
            messages=tuple(messages),
            play_arrival_cue=play_arrival,
            interact_ready=eff_interact_ready,
            matched_prompt=effective_prompt,
            resolved_floor_relation=resolved_floor,
        )
