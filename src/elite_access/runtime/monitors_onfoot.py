"""Odyssey on-foot 3D scanner, pathfinder-guided A-note chime beacon, and event monitor runtime mixin."""
from __future__ import annotations

import time

from ..i18n import pick
from ..onfoot_align_assist import (
    OnFootAlignAssist,
    compute_pose_yaw_deg,
    resolve_onfoot_turn_vk_map,
    resolve_onfoot_walk_vks,
)
from ..onfoot_beacon import OnFootChimeBeacon
from ..onfoot_elevator_exit import ElevatorExitGuide, compute_lead_guide_clearance_hints
from ..onfoot_hangar_router import ObstacleDetourTracker, compute_hangar_guidance
from ..onfoot_pathfinder import OnFootPathfinder, PathGuidance
from ..onfoot_physics_router import PhysicsGridRouter
from ..ui import UIProvider
from ..windows import InputGuard, foreground_pid

_WAYPOINT_CUE_COOLDOWN_S = 1.6
_PATH_VOICE_CUE_COOLDOWN_S = 4.0
_STAIR_VOICE_COOLDOWN_S = 18.0
_ONFOOT_INTERACT_ARRIVAL_MAX_DIST_M = 5.0
_ONFOOT_INTERACT_PROMPT_GRACE_S = 4.0
_ONFOOT_TARGET_INTERACTION_ROOTS = frozenset({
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
_FINE_TURN_MOUSE_BASE_YAW = 56.0
_FINE_TURN_MOUSE_BASE_PITCH = 42.0
_FINE_TURN_KEY_YAW_S = 0.032
_FINE_TURN_KEY_PITCH_S = 0.025
_FINE_TURN_ACTION_MAP: dict[str, tuple[str, str, int]] = {
    'fine_turn_left': ('HumanoidRotateLeftButton', 'yaw', -1),
    'fine_turn_right': ('HumanoidRotateRightButton', 'yaw', +1),
    'fine_pitch_up': ('HumanoidPitchUpButton', 'pitch', -1),
    'fine_pitch_down': ('HumanoidPitchDownButton', 'pitch', +1),
}


class OnFootMonitorsMixin:
    """Mixin coordinating HumanoidStateHub samples, Detour NavMesh pathfinder, OnFootScanner, and OnFootChimeBeacon."""

    def _ensure_onfoot_beacon(self) -> OnFootChimeBeacon:
        beacon = getattr(self, 'onfoot_beacon', None)
        if beacon is None:
            beacon = OnFootChimeBeacon()
            self.onfoot_beacon = beacon
        return beacon

    def _onfoot_steer_input_probe(self) -> tuple[bool, int]:
        obs = getattr(self, 'input_observer', None)
        if obs is None:
            return False, 0
        fn = getattr(obs.gate, 'onfoot_steer_input_state', None)
        if callable(fn):
            return fn()
        return obs.gate.human_input_state()

    def _ensure_onfoot_align(self) -> OnFootAlignAssist:
        align = getattr(self, 'onfoot_align', None)
        obs = getattr(self, 'input_observer', None)
        bindings = getattr(self, 'bindings', None)
        if obs is not None and callable(getattr(obs.gate, 'set_onfoot_walk_vks', None)):
            obs.gate.set_onfoot_walk_vks(resolve_onfoot_walk_vks(bindings))
        gate = getattr(self, 'dashboard_gate', None)
        if align is None:
            align_clock = obs.gate.clock_ns if obs is not None else time.perf_counter_ns
            damper_probe = (
                gate.consume_onfoot_damper_state
                if (gate is not None and callable(getattr(gate, 'consume_onfoot_damper_state', None)))
                else None
            )
            align = OnFootAlignAssist(
                key_sender=self._send_align_key,
                human_input_probe=self._onfoot_steer_input_probe,
                damper_probe=damper_probe,
                bindings=bindings,
                clock_ns=align_clock,
            )
            self.onfoot_align = align
        else:
            align.set_bindings(bindings)
        if gate is not None and callable(getattr(gate, 'configure_onfoot_turn_damper', None)):
            gate.configure_onfoot_turn_damper(
                vk_to_axis=resolve_onfoot_turn_vk_map(bindings),
                wake_event=align.damper_wake,
            )
        return align

    def _on_onfoot_sample(self, snapshot) -> None:
        samples = getattr(self, '_onfoot_samples', None)
        if samples is not None:
            samples.put(snapshot)
        wake = getattr(getattr(self, 'provider', None), 'publication_ready', None)
        if wake is not None:
            wake.set()

    def _ensure_onfoot_pathfinder(self) -> OnFootPathfinder:
        pf = getattr(self, 'onfoot_pathfinder', None)
        if pf is None:
            pf = OnFootPathfinder()
            self.onfoot_pathfinder = pf
        return pf

    def _ensure_onfoot_detour_tracker(self) -> ObstacleDetourTracker:
        dt = getattr(self, '_onfoot_detour_tracker', None)
        if dt is None:
            dt = ObstacleDetourTracker()
            self._onfoot_detour_tracker = dt
        return dt

    def _ensure_onfoot_physics_router(self) -> PhysicsGridRouter:
        pr = getattr(self, '_onfoot_physics_router', None)
        if pr is None:
            pr = PhysicsGridRouter()
            self._onfoot_physics_router = pr
        return pr

    def _ensure_onfoot_elevator_exit(self) -> ElevatorExitGuide:
        eg = getattr(self, '_onfoot_elevator_exit', None)
        if eg is None:
            eg = ElevatorExitGuide()
            self._onfoot_elevator_exit = eg
        return eg

    def _close_onfoot_beacon(self) -> None:
        gate = getattr(self, 'dashboard_gate', None)
        if gate is not None and callable(getattr(gate, 'configure_onfoot_turn_damper', None)):
            gate.configure_onfoot_turn_damper(active=False)
        align = getattr(self, 'onfoot_align', None)
        if align is not None:
            try:
                align.close()
            except Exception:
                pass
            self.onfoot_align = None
        beacon = getattr(self, 'onfoot_beacon', None)
        if beacon is not None:
            try:
                beacon.close()
            except Exception:
                pass
            self.onfoot_beacon = None

    def _reset_path_tracking(self, *, clear_obstacles: bool = False) -> None:
        self._last_path_target_id: str | None = None
        self._last_path_inter_count: int | None = None
        self._last_path_cue: str = ''
        self._last_wp_ding_mono: float = 0.0
        self._last_path_voice_mono: float = 0.0
        self._last_stair_voice_mono: float = 0.0
        self._last_stair_voice_cue: str = ''
        self._last_stair_voice_tid: str | None = None
        self._last_interact_ready_tid: str | None = None
        self._last_interact_ready_mono: float = 0.0
        dt = getattr(self, '_onfoot_detour_tracker', None)
        if dt is not None:
            dt.reset() if clear_obstacles else dt.hangar_side_memory.clear()
        pr = getattr(self, '_onfoot_physics_router', None)
        if pr is not None:
            pr.reset()

    def _reset_onfoot_runtime_state(self) -> None:
        scanner = getattr(self, 'onfoot_scanner', None)
        if scanner is not None:
            scanner.reset()
        monitor = getattr(self, 'onfoot_monitor', None)
        if monitor is not None:
            monitor.reset()
        beacon = getattr(self, 'onfoot_beacon', None)
        if beacon is not None:
            beacon.stop()
        gate = getattr(self, 'dashboard_gate', None)
        if gate is not None and callable(getattr(gate, 'configure_onfoot_turn_damper', None)):
            gate.configure_onfoot_turn_damper(active=False)
        align = getattr(self, 'onfoot_align', None)
        if align is not None:
            align.set_damper_enabled(False)
            align.set_enabled(False)
            align.update_target(None)
        self._reset_path_tracking(clear_obstacles=True)
        eg = getattr(self, '_onfoot_elevator_exit', None)
        if eg is not None:
            eg.reset_for_non_onfoot(keep_lift_context=True)
        self._latest_humanoid_snap = None
        samples = getattr(self, '_onfoot_samples', None)
        if samples is not None:
            self._drain_queue(samples)

    def _latest_humanoid_snapshot(self):
        snap = getattr(self, '_latest_humanoid_snap', None)
        if snap is not None:
            return snap
        if isinstance(self.provider, UIProvider):
            return self.provider.latest_humanoid_snapshot(max_age_s=3.0)
        return None

    def _latest_humanoid_navmesh(self):
        if isinstance(self.provider, UIProvider):
            fn = getattr(self.provider, 'latest_humanoid_navmesh', None)
            if callable(fn):
                return fn()
        return None

    def _latest_humanoid_physics_grid(self):
        if isinstance(self.provider, UIProvider):
            fn = getattr(self.provider, 'latest_humanoid_physics_grid', None)
            if callable(fn):
                return fn()
        return None

    def _compute_path_guidance(self, target, snapshot=None) -> PathGuidance | None:
        if target is None:
            return None
        snap = snapshot if snapshot is not None else self._latest_humanoid_snapshot()
        pose = getattr(snap, 'pose', None) if snap is not None else None
        navmesh = self._latest_humanoid_navmesh()
        dyn_obs = getattr(snap, 'dynamic_obstacles', ()) if snap is not None else ()
        guidance = self._ensure_onfoot_pathfinder().compute_guidance(navmesh, pose, target)
        dt = self._ensure_onfoot_detour_tracker()
        if guidance is None or not guidance.using_navmesh:
            phys_g = self._ensure_onfoot_physics_router().compute_guidance(
                self._latest_humanoid_physics_grid(), pose, target, dynamic_obstacles=dyn_obs,
            )
            if phys_g is not None:
                guidance = phys_g
            elif snap is not None and getattr(snap, 'zone', '') == 'hangar':
                hangar_guidance = compute_hangar_guidance(snap, target, side_memory=dt.hangar_side_memory)
                if hangar_guidance is not None:
                    guidance = hangar_guidance
        dt_dyn = () if (guidance is not None and guidance.route_mode == 'physics_grid') else dyn_obs
        return dt.apply_to_guidance(
            guidance, pose, target, zone=getattr(snap, 'zone', ''), navmesh=navmesh, dynamic_obstacles=dt_dyn,
        )

    def _is_onfoot_menu_open(self, gui_focus: int | None) -> bool:
        if gui_focus not in (None, 0):
            return True
        if isinstance(self.provider, UIProvider):
            live_fn = getattr(self.provider, 'has_live_ui_focus_for_cancel', None)
            if callable(live_fn):
                return bool(live_fn())
        return False

    @staticmethod
    def _is_interact_prompt_ready(snapshot, tracked_target) -> bool:
        prompt = getattr(snapshot, 'interaction_prompt', None) if snapshot is not None else None
        if prompt is None or not prompt.in_interact_range or prompt.is_empty:
            return False
        if tracked_target is None:
            return True
        obj_low = (prompt.object_name or '').strip().lower()
        if (
            tracked_target.category in ('vendor', 'terminal', 'elevator', 'npc', 'ship')
            and obj_low == 'seat'
        ):
            return False
        # Never silence the 3D beacon or magnetic align for a tracked target that is still far away
        # or on a different floor (e.g., tracking an elevator 19m away while standing near a vendor).
        if (
            getattr(tracked_target, 'floor_relation', 'same') != 'same'
            or float(getattr(tracked_target, 'distance_m', 0.0)) > _ONFOOT_INTERACT_ARRIVAL_MAX_DIST_M
        ):
            return False
        if tracked_target.category in ('elevator', 'terminal', 'ship') and getattr(
            prompt, 'from_character_marker', False
        ):
            return False
        if tracked_target.category in ('vendor', 'npc') and obj_low:
            t_name = (getattr(tracked_target, 'name', '') or '').strip().lower()
            t_role = (getattr(tracked_target, 'role', '') or '').strip().lower()
            name_match = bool(t_name and (t_name == obj_low or t_name in obj_low or obj_low in t_name))
            role_match = bool(t_role and (t_role == obj_low or t_role in obj_low or obj_low in t_role))
            if (t_name or t_role) and not (name_match or role_match):
                return False
        return True

    def _active_onfoot_ui_root(self) -> str | None:
        prov = getattr(self, 'provider', None)
        fn = getattr(prov, 'active_ui_root_class', None) if prov is not None else None
        if callable(fn):
            val = fn()
            if isinstance(val, str) and val:
                return val
        return None

    def _maybe_clear_beacon_on_interaction(
        self,
        *,
        scanner,
        tracked,
        interact_ready: bool,
        beacon,
        align,
        now: float | None = None,
    ) -> bool:
        """Auto-complete active beacon tracking once player opens a target interaction UI on arrival."""
        if scanner is None or not getattr(scanner, 'beacon_enabled', False) or tracked is None:
            return False
        t_now = time.monotonic() if now is None else float(now)
        if interact_ready:
            self._last_interact_ready_tid = tracked.target_id
            self._last_interact_ready_mono = t_now
        active_root = self._active_onfoot_ui_root()
        if active_root not in _ONFOOT_TARGET_INTERACTION_ROOTS:
            return False
        near_tracked = (
            getattr(tracked, 'floor_relation', 'same') == 'same'
            and float(getattr(tracked, 'distance_m', 999.0)) <= _ONFOOT_INTERACT_ARRIVAL_MAX_DIST_M
        )
        recent_prompt = (
            getattr(self, '_last_interact_ready_tid', None) == tracked.target_id
            and (t_now - getattr(self, '_last_interact_ready_mono', 0.0)) <= _ONFOOT_INTERACT_PROMPT_GRACE_S
        )
        if not (near_tracked or recent_prompt):
            return False
        clear_fn = getattr(scanner, 'clear_beacon', None)
        if callable(clear_fn):
            clear_fn()
        self._reset_path_tracking()
        if beacon is not None:
            beacon.set_enabled(False)
            beacon.stop()
        if align is not None:
            align.set_enabled(False)
            align.update_target(None)
        return True

    def _sync_onfoot_runtime(
        self,
        *,
        vehicle_ctx: str,
        gui_focus: int | None,
        dash_open: bool,
        is_fg: bool,
        ui_text_input: bool,
    ) -> None:
        on_foot = (vehicle_ctx == 'on_foot')
        menu_open = self._is_onfoot_menu_open(gui_focus)
        scanner_active = bool(on_foot and not menu_open and not dash_open and not ui_text_input and is_fg)

        gate_cfg = getattr(self.dashboard_gate, 'configure', None)
        if callable(gate_cfg) and bool(getattr(self.dashboard_gate, '_on_foot_scanner_active', False)) != scanner_active:
            gate_cfg(on_foot_scanner_active=scanner_active)

        want_monitor = bool(isinstance(self.provider, UIProvider) and on_foot and not dash_open)
        scanner = getattr(self, 'onfoot_scanner', None)
        beacon_active = bool(on_foot and scanner is not None and scanner.beacon_enabled)
        exit_guide = getattr(self, '_onfoot_elevator_exit', None)
        exit_active = bool(on_foot and not beacon_active and exit_guide is not None and exit_guide.active)
        eff_beacon_active = bool(beacon_active or exit_active)
        desired_iv = 0.04 if eff_beacon_active else 0.12
        cur_iv = getattr(self, '_onfoot_monitor_interval_s', 0.12)
        cur_active = getattr(self, '_onfoot_monitor_active', False)
        if isinstance(self.provider, UIProvider) and (
            want_monitor != cur_active
            or (want_monitor and abs(desired_iv - cur_iv) > 1e-6)
        ):
            self._onfoot_monitor_active = want_monitor
            self._onfoot_monitor_interval_s = desired_iv
            self.provider.set_onfoot_monitoring(
                want_monitor,
                callback=(self._on_onfoot_sample if want_monitor else None),
                interval_s=desired_iv,
            )

        if not on_foot:
            if self.dashboard_gate is not None and callable(getattr(self.dashboard_gate, 'configure_onfoot_turn_damper', None)):
                self.dashboard_gate.configure_onfoot_turn_damper(active=False)
            align = getattr(self, 'onfoot_align', None)
            if align is not None:
                align.set_damper_enabled(False)
                align.set_enabled(False)
            if getattr(self, '_latest_humanoid_snap', None) is not None or (
                getattr(self, 'onfoot_beacon', None) is not None and self.onfoot_beacon.enabled
            ):
                self._reset_onfoot_runtime_state()
            return

        beacon = getattr(self, 'onfoot_beacon', None)
        align = getattr(self, 'onfoot_align', None)
        if align is None and self.dashboard_gate is not None and callable(getattr(self, '_send_align_key', None)):
            align = self._ensure_onfoot_align()
        if self.dashboard_gate is not None and callable(getattr(self.dashboard_gate, 'configure_onfoot_turn_damper', None)):
            self.dashboard_gate.configure_onfoot_turn_damper(
                active=bool(scanner_active and align is not None),
                wake_event=(align.damper_wake if align is not None else None),
            )
        if beacon is not None or align is not None or eff_beacon_active:
            latest_snap = self._latest_humanoid_snapshot()
            tracked = scanner.tracked_target() if (scanner is not None and beacon_active) else None
            interact_ready = self._is_interact_prompt_ready(latest_snap, tracked) if tracked is not None else False
            if beacon_active and self._maybe_clear_beacon_on_interaction(
                scanner=scanner, tracked=tracked, interact_ready=interact_ready, beacon=beacon, align=align,
            ):
                beacon_active = False
                eff_beacon_active = exit_active
                tracked = None
                interact_ready = False
            suppressed = bool(menu_open or dash_open or not is_fg or interact_ready)
            if tracked is not None:
                guidance = self._compute_path_guidance(tracked, snapshot=latest_snap)
                steer_tgt = guidance.steer_target if guidance is not None else tracked
            elif exit_active and exit_guide is not None:
                steer_tgt = exit_guide.current_target(latest_snap)
            else:
                steer_tgt = None
            if beacon is not None:
                beacon.set_enabled(eff_beacon_active and steer_tgt is not None)
                beacon.update_target(
                    steer_tgt,
                    suppressed=suppressed,
                    pose_fresh=False,
                    allow_release_cue=False,
                    forward_blocked=None,
                    preferred_turn_sign=None,
                )
            if align is not None:
                align.update_context(
                    foreground=is_fg, menu_open=menu_open, dashboard_open=dash_open, interact_ready=interact_ready,
                )
                align.set_damper_enabled(scanner_active)
                align.set_enabled(eff_beacon_active and steer_tgt is not None)
                align.update_target(steer_tgt if eff_beacon_active else None)
                if isinstance(getattr(self, 'state', None), dict):
                    self.state['onfoot_align'] = align.status()

    def _evaluate_path_transition_cues(
        self,
        guidance: PathGuidance | None,
        *,
        beacon: OnFootChimeBeacon | None,
        suppressed: bool,
        now: float | None = None,
    ) -> list[str]:
        """Emit soft waypoint-cleared chimes and concise stair/clear-line cues without spamming."""
        if suppressed or guidance is None or not guidance.using_structured_route:
            return []
        now = time.monotonic() if now is None else float(now)
        tid = guidance.steer_target.target_id
        prev_tid = getattr(self, '_last_path_target_id', None)
        prev_inter = getattr(self, '_last_path_inter_count', None)
        prev_cue = getattr(self, '_last_path_cue', '')
        cur_inter = guidance.intermediate_waypoint_count
        cur_cue = guidance.segment_cue

        self._last_path_target_id = tid
        self._last_path_inter_count = cur_inter
        self._last_path_cue = cur_cue

        # Initial lock onto a target already spoke via End/PageDown; only announce transitions while walking
        if prev_tid != tid or prev_inter is None:
            if cur_cue in ('stairs_up', 'stairs_down'):
                self._last_stair_voice_mono = now
                self._last_stair_voice_cue = cur_cue
                self._last_stair_voice_tid = tid
            return []

        out: list[str] = []
        # Rounded an intermediate corner or stair waypoint -> play soft airy ding
        if cur_inter < prev_inter and (now - getattr(self, '_last_wp_ding_mono', 0.0)) >= _WAYPOINT_CUE_COOLDOWN_S:
            self._last_wp_ding_mono = now
            if beacon is not None:
                beacon.play_waypoint_cue()

        voice_ready = (now - getattr(self, '_last_path_voice_mono', 0.0)) >= _PATH_VOICE_CUE_COOLDOWN_S
        if voice_ready:
            if cur_cue in ('stairs_up', 'stairs_down') and cur_cue != prev_cue:
                stair_repeat = (
                    getattr(self, '_last_stair_voice_tid', None) == tid
                    and getattr(self, '_last_stair_voice_cue', '') == cur_cue
                    and (now - getattr(self, '_last_stair_voice_mono', 0.0)) < _STAIR_VOICE_COOLDOWN_S
                )
                if not stair_repeat:
                    self._last_path_voice_mono = now
                    self._last_stair_voice_mono = now
                    self._last_stair_voice_cue = cur_cue
                    self._last_stair_voice_tid = tid
                    out.append(
                        pick('계단 위로 올라가세요.', 'Go up the stairs.')
                        if cur_cue == 'stairs_up'
                        else pick('계단 아래로 내려가세요.', 'Go down the stairs.')
                    )
            elif prev_inter > 0 and cur_inter == 0 and guidance.total_path_distance_m >= 3.0:
                self._last_path_voice_mono = now
                out.append(pick('목적지 직선 구간입니다.', 'Clear straight path to target.'))
        return out

    def _lead_guide_clearance_hints(
        self, snap, navmesh, detour_tracker, steer_tgt, *, inter_cnt: int = 0,
    ) -> tuple[bool, int]:
        return compute_lead_guide_clearance_hints(
            snap, navmesh=navmesh, physics_grid=self._latest_humanoid_physics_grid(),
            detour_tracker=detour_tracker, steer_target=steer_tgt, intermediate_waypoint_count=inter_cnt,
        )

    def _poll_onfoot_monitor(self) -> None:
        samples = getattr(self, '_onfoot_samples', None)
        if samples is None or self.engine is None:
            return
        latest = None
        while not samples.empty():
            latest = samples.get()
        if latest is None:
            return
        self._latest_humanoid_snap = latest
        was_beacon_on = bool(self.onfoot_scanner.beacon_enabled)
        self.onfoot_scanner.update_snapshot(latest)
        if was_beacon_on and not self.onfoot_scanner.beacon_enabled:
            self._reset_path_tracking()

        gui_val = self._read_valid_state('navigation.gui_focus')
        gui_focus = gui_val if type(gui_val) is int else None
        dash_open = bool(self.dashboard_gate is not None and self.dashboard_gate.is_open)
        is_fg = self._is_game_foreground()
        menu_open = self._is_onfoot_menu_open(gui_focus)
        suppressed = bool(menu_open or dash_open or not is_fg or not latest.on_foot)

        path_msgs: list[str] = []
        active_beacon = bool(self.onfoot_scanner.beacon_enabled and latest.on_foot)
        tracked = self.onfoot_scanner.tracked_target() if active_beacon else None
        navmesh = self._latest_humanoid_navmesh()
        guidance = self._compute_path_guidance(tracked, snapshot=latest) if tracked is not None else None
        interact_ready = self._is_interact_prompt_ready(latest, tracked) if tracked is not None else False
        beacon = getattr(self, 'onfoot_beacon', None)
        align = self._ensure_onfoot_align() if active_beacon else getattr(self, 'onfoot_align', None)
        if active_beacon and self._maybe_clear_beacon_on_interaction(
            scanner=self.onfoot_scanner, tracked=tracked, interact_ready=interact_ready, beacon=beacon, align=align,
        ):
            active_beacon = False
            tracked = None
            guidance = None
            interact_ready = False
        exit_upd = self._ensure_onfoot_elevator_exit().update(
            latest, menu_open=(menu_open or dash_open), foreground=is_fg,
            scanner_beacon_enabled=active_beacon, active_root=self._active_onfoot_ui_root(),
            navmesh=navmesh, physics_grid=self._latest_humanoid_physics_grid(),
        )
        eff_beacon = bool(active_beacon or (exit_upd.active and exit_upd.target is not None))
        if eff_beacon and not active_beacon:
            beacon = self._ensure_onfoot_beacon()
            align = self._ensure_onfoot_align()
        steer_tgt = (guidance.steer_target if guidance is not None else tracked) if active_beacon else exit_upd.target
        inter_cnt = guidance.intermediate_waypoint_count if (active_beacon and guidance is not None) else 0
        align_pulsing = bool(align is not None and align.recently_pulsed(0.25))
        detour_tracker = self._ensure_onfoot_detour_tracker()
        fwd_blocked, turn_sign = self._lead_guide_clearance_hints(
            latest, navmesh, detour_tracker, steer_tgt, inter_cnt=inter_cnt,
        )
        if beacon is not None:
            beacon.set_enabled(eff_beacon)
            beacon.update_target(
                steer_tgt, suppressed=(suppressed or interact_ready), pose_fresh=True,
                allow_release_cue=(not align_pulsing), forward_blocked=fwd_blocked, preferred_turn_sign=turn_sign,
            )
            if active_beacon:
                path_msgs = self._evaluate_path_transition_cues(guidance, beacon=beacon, suppressed=suppressed)
        if align is not None:
            pose_now = getattr(latest, 'pose', None)
            if pose_now is not None and callable(getattr(align, 'update_heading', None)):
                align.update_heading(compute_pose_yaw_deg(pose_now))
            align.update_context(
                foreground=is_fg, menu_open=menu_open, dashboard_open=dash_open, interact_ready=interact_ready,
            )
            align.set_damper_enabled(bool(latest.on_foot and not suppressed))
            align.set_enabled(eff_beacon)
            align.update_target(steer_tgt if eff_beacon else None)
            if isinstance(getattr(self, 'state', None), dict):
                self.state['onfoot_align'] = align.status()

        prev_detour_sig = (detour_tracker.obstacle_count, detour_tracker.active_waypoint)
        events = self.onfoot_monitor.update(
            latest, menu_open=(menu_open or dash_open), foreground=is_fg,
            tracked_target=tracked, guidance=guidance, navmesh=navmesh, detour_tracker=detour_tracker,
        )
        # If a new physical obstacle was persisted or detour shifted, update the 3D chime immediately
        if (
            active_beacon and beacon is not None and tracked is not None
            and (detour_tracker.obstacle_count, detour_tracker.active_waypoint) != prev_detour_sig
        ):
            updated_guidance = self._compute_path_guidance(tracked, snapshot=latest)
            if updated_guidance is not None:
                upd_blk, upd_sign = self._lead_guide_clearance_hints(
                    latest, navmesh, detour_tracker, updated_guidance.steer_target,
                    inter_cnt=updated_guidance.intermediate_waypoint_count,
                )
                beacon.update_target(
                    updated_guidance.steer_target, suppressed=(suppressed or interact_ready),
                    pose_fresh=False, allow_release_cue=False, forward_blocked=upd_blk, preferred_turn_sign=upd_sign,
                )
                if align is not None:
                    align.update_target(updated_guidance.steer_target)
                if not (suppressed or interact_ready):
                    beacon.trigger_immediate()
        if events.play_arrival_cue and not (menu_open or dash_open or not is_fg):
            self._ensure_onfoot_beacon().play_arrival_cue()
        if exit_upd.play_exit_cue and not (menu_open or dash_open or not is_fg):
            self._ensure_onfoot_beacon().play_waypoint_cue()
        all_texts = list(events.messages) + ([exit_upd.message] if exit_upd.message else []) + path_msgs
        if all_texts:
            self.deliver([
                self.engine.make_message(txt, 60, f'onfoot:event:{idx}:{time.monotonic_ns()}', scope='status')
                for idx, txt in enumerate(all_texts)
            ])

    def _handle_onfoot_fine_turn(self, action: str) -> None:
        """Execute one player-triggered micro camera turn (~6-8 deg yaw / ~5 deg pitch) on foot."""
        spec = _FINE_TURN_ACTION_MAP.get(action)
        if spec is None or self.engine is None:
            return
        if (self.stop.is_set() or not self.state.get('product_running')
                or self.retained_game().get('status') != 'running'):
            return
        game = self.state.get('game')
        if not isinstance(game, dict) or foreground_pid() != game.get('pid'):
            return
        gui_val = self._read_valid_state('navigation.gui_focus')
        gui_focus = gui_val if type(gui_val) is int else None
        if self._is_onfoot_menu_open(gui_focus):
            return

        bind_action, axis, direction = spec
        bindings = self.bindings if isinstance(self.bindings, dict) else {}
        mouse_cfg = bindings.get('on_foot_mouse_look') if isinstance(bindings.get('on_foot_mouse_look'), dict) else {}
        x_mode = str(mouse_cfg.get('x_mode') or '')
        y_mode = str(mouse_cfg.get('y_mode') or '')
        try:
            sens = float(mouse_cfg.get('sensitivity', 3.0))
        except (TypeError, ValueError):
            sens = 3.0
        sens = max(0.5, min(20.0, sens))

        guard = InputGuard(game, self.stop)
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

        self.record('system', 'onfoot_fine_turn', {'action': action, 'method': sent_method})
        # Refresh pose + [E] marker promptly so the updated 3D chime / [E] prompt responds immediately
        if not self.stop.wait(0.04) and isinstance(self.provider, UIProvider):
            fresh = self.provider.request_humanoid_snapshot(timeout=0.18)
            if not self._refresh_owner_after_blocking_call():
                return
            if fresh is not None:
                self._latest_humanoid_snap = fresh
                self.onfoot_scanner.update_snapshot(fresh)
                active_beacon = bool(self.onfoot_scanner.beacon_enabled and fresh.on_foot)
                tracked = self.onfoot_scanner.tracked_target() if active_beacon else None
                guidance = self._compute_path_guidance(tracked, snapshot=fresh) if tracked is not None else None
                interact_ready = self._is_interact_prompt_ready(fresh, tracked) if tracked is not None else False
                eg = getattr(self, '_onfoot_elevator_exit', None)
                exit_tgt = eg.current_target(fresh) if (not active_beacon and eg is not None and eg.active) else None
                beacon = getattr(self, 'onfoot_beacon', None)
                if beacon is not None and (active_beacon or exit_tgt is not None):
                    steer_tgt = (guidance.steer_target if guidance is not None else tracked) if active_beacon else exit_tgt
                    ft_inter = guidance.intermediate_waypoint_count if (active_beacon and guidance is not None) else 0
                    ft_blk, ft_sign = self._lead_guide_clearance_hints(
                        fresh, self._latest_humanoid_navmesh(), self._ensure_onfoot_detour_tracker(), steer_tgt, inter_cnt=ft_inter,
                    )
                    beacon.update_target(steer_tgt, suppressed=interact_ready, forward_blocked=ft_blk, preferred_turn_sign=ft_sign)
                    if not interact_ready:
                        beacon.trigger_immediate()
                events = self.onfoot_monitor.update(
                    fresh, menu_open=False, foreground=True, tracked_target=tracked, guidance=guidance, navmesh=self._latest_humanoid_navmesh(),
                )
                if events.play_arrival_cue:
                    self._ensure_onfoot_beacon().play_arrival_cue()
                if events.messages:
                    self.deliver([
                        self.engine.make_message(txt, 60, f'onfoot:fine:{idx}:{time.monotonic_ns()}', scope='status')
                        for idx, txt in enumerate(events.messages)
                    ])

    def _handle_onfoot_command(self, action: str) -> None:
        if self.engine is None:
            return
        if action in _FINE_TURN_ACTION_MAP:
            self._handle_onfoot_fine_turn(action)
            return
        if isinstance(self.provider, UIProvider) and (
            self._latest_humanoid_snap is None or action in ('announce_current', 'announce_orientation', 'toggle_beacon')
        ):
            fresh = self.provider.request_humanoid_snapshot(timeout=0.35)
            if not self._refresh_owner_after_blocking_call():
                return
            if fresh is not None:
                self._latest_humanoid_snap = fresh
                self.onfoot_scanner.update_snapshot(fresh)

        text = ''
        if action == 'next_category':
            text = self.onfoot_scanner.next_category()
        elif action == 'prev_category':
            text = self.onfoot_scanner.prev_category()
        elif action == 'next_target':
            text = self.onfoot_scanner.next_target()
        elif action == 'prev_target':
            text = self.onfoot_scanner.prev_target()
        elif action == 'announce_current':
            cur_tgt = self.onfoot_scanner.current_target()
            guidance = self._compute_path_guidance(cur_tgt) if cur_tgt is not None else None
            text = self.onfoot_scanner.announce_current(guidance=guidance)
        elif action == 'announce_orientation':
            text = self.onfoot_scanner.announce_orientation()
        elif action == 'toggle_beacon':
            eg = getattr(self, '_onfoot_elevator_exit', None)
            if eg is not None:
                eg.cancel()
            cur_tgt = self.onfoot_scanner.current_target()
            guidance = self._compute_path_guidance(cur_tgt) if cur_tgt is not None else None
            enabled, tgt, text = self.onfoot_scanner.toggle_beacon(guidance=guidance)
            self._reset_path_tracking()
            beacon = self._ensure_onfoot_beacon() if enabled else getattr(self, 'onfoot_beacon', None)
            align = self._ensure_onfoot_align() if enabled else getattr(self, 'onfoot_align', None)
            steer_tgt = (guidance.steer_target if guidance is not None else tgt) if enabled else None
            if beacon is not None:
                beacon.set_enabled(enabled)
                beacon.update_target(steer_tgt, suppressed=False, pose_fresh=False, allow_release_cue=False)
                if enabled and guidance is not None and guidance.using_structured_route:
                    self._last_path_target_id = guidance.steer_target.target_id
                    self._last_path_inter_count = guidance.intermediate_waypoint_count
                    self._last_path_cue = guidance.segment_cue
            if align is not None:
                align.set_enabled(enabled)
                align.update_target(steer_tgt)
        else:
            return

        # Keep beacon retargeted immediately via pathfinder when cycling while beacon is already active
        if action in ('next_category', 'prev_category', 'next_target', 'prev_target'):
            beacon = getattr(self, 'onfoot_beacon', None)
            align = getattr(self, 'onfoot_align', None)
            if (beacon is not None or align is not None) and self.onfoot_scanner.beacon_enabled:
                self._reset_path_tracking()
                tracked = self.onfoot_scanner.tracked_target()
                guidance = self._compute_path_guidance(tracked) if tracked is not None else None
                steer_tgt = guidance.steer_target if guidance is not None else tracked
                if beacon is not None:
                    beacon.update_target(steer_tgt, suppressed=False, pose_fresh=False, allow_release_cue=False)
                if align is not None:
                    align.update_target(steer_tgt)
                if guidance is not None and guidance.using_structured_route:
                    self._last_path_target_id = guidance.steer_target.target_id
                    self._last_path_inter_count = guidance.intermediate_waypoint_count
                    self._last_path_cue = guidance.segment_cue

        if text:
            msg = self.engine.make_message(
                text, 70, f'onfoot:{action}:{time.monotonic_ns()}', scope='hud_query',
            )
            self.deliver([msg])
            self.record('system', 'onfoot_scanner_command', {'action': action, 'text': text})
