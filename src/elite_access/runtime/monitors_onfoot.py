"""Odyssey on-foot 3D scanner, pathfinder-guided A-note chime beacon, and event monitor runtime mixin."""
from __future__ import annotations

import time

from ..onfoot_align_assist import (
    OnFootAlignAssist,
    compute_pose_yaw_deg,
    resolve_onfoot_turn_vk_map,
    resolve_onfoot_walk_vks,
)
from ..onfoot_beacon import OnFootChimeBeacon
from ..onfoot_elevator_exit import ElevatorExitGuide, compute_lead_guide_clearance_hints
from ..onfoot_hangar_router import ObstacleDetourTracker, build_hangar_frame, compute_hangar_guidance
from ..onfoot_nav_solution import (
    ONFOOT_TARGET_INTERACTION_ROOTS,
    OnFootNavSolution,
    build_onfoot_nav_solution,
    evaluate_path_transition_cues,
    is_target_interact_ready,
)
from ..onfoot_pathfinder import OnFootPathfinder, PathGuidance
from ..onfoot_physics_router import PhysicsGridRouter
from ..ui import UIProvider
from ..windows import InputGuard, foreground_pid

_ONFOOT_INTERACT_ARRIVAL_MAX_DIST_M = 5.0
_ONFOOT_INTERACT_PROMPT_GRACE_S = 4.0
_ONFOOT_TARGET_INTERACTION_ROOTS = ONFOOT_TARGET_INTERACTION_ROOTS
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
        if getattr(self, 'onfoot_beacon', None) is None:
            self.onfoot_beacon = OnFootChimeBeacon()
        return self.onfoot_beacon

    def _onfoot_steer_input_probe(self) -> tuple[bool, int]:
        obs = getattr(self, 'input_observer', None)
        if obs is None:
            return False, 0
        fn = getattr(obs.gate, 'onfoot_steer_input_state', None)
        return fn() if callable(fn) else obs.gate.human_input_state()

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
        if getattr(self, 'onfoot_pathfinder', None) is None:
            self.onfoot_pathfinder = OnFootPathfinder()
        return self.onfoot_pathfinder

    def _ensure_onfoot_detour_tracker(self) -> ObstacleDetourTracker:
        if getattr(self, '_onfoot_detour_tracker', None) is None:
            self._onfoot_detour_tracker = ObstacleDetourTracker()
        return self._onfoot_detour_tracker

    def _ensure_onfoot_physics_router(self) -> PhysicsGridRouter:
        if getattr(self, '_onfoot_physics_router', None) is None:
            self._onfoot_physics_router = PhysicsGridRouter()
        return self._onfoot_physics_router

    def _ensure_onfoot_elevator_exit(self) -> ElevatorExitGuide:
        if getattr(self, '_onfoot_elevator_exit', None) is None:
            self._onfoot_elevator_exit = ElevatorExitGuide()
        return self._onfoot_elevator_exit

    def _close_onfoot_beacon(self) -> None:
        gate = getattr(self, 'dashboard_gate', None)
        if gate is not None and callable(getattr(gate, 'configure_onfoot_turn_damper', None)):
            gate.configure_onfoot_turn_damper(active=False)
        for attr in ('onfoot_align', 'onfoot_beacon'):
            obj = getattr(self, attr, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
                setattr(self, attr, None)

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
        fn = getattr(self.provider, 'latest_humanoid_navmesh', None) if isinstance(self.provider, UIProvider) else None
        return fn() if callable(fn) else None

    def _latest_humanoid_physics_grid(self):
        fn = getattr(self.provider, 'latest_humanoid_physics_grid', None) if isinstance(self.provider, UIProvider) else None
        return fn() if callable(fn) else None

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
        return is_target_interact_ready(snapshot, tracked_target)

    def _resolve_zone_frame(self, snapshot, *, navmesh=None, physics_grid=None):
        pose = getattr(snapshot, 'pose', None) if snapshot is not None else None
        if (
            navmesh is not None
            and getattr(navmesh, 'polys', None)
            and pose is not None
            and navmesh.contains_world_point(pose.world_pos, margin_m=8.0)
        ):
            return navmesh
        if physics_grid is not None and getattr(physics_grid, 'cells', None):
            return physics_grid
        if snapshot is not None and getattr(snapshot, 'zone', '') == 'hangar':
            return build_hangar_frame(snapshot)
        return None

    def _deliver_onfoot_texts(self, texts: list[str], prefix: str) -> None:
        if texts and self.engine is not None:
            self.deliver([
                self.engine.make_message(txt, 60, f'{prefix}:{idx}:{time.monotonic_ns()}', scope='status')
                for idx, txt in enumerate(texts)
            ])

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

    def _set_provider_tracked_target(self, entity_addr: int) -> None:
        if isinstance(self.provider, UIProvider) and callable(getattr(self.provider, 'set_onfoot_tracked_target', None)):
            self.provider.set_onfoot_tracked_target(entity_addr)

    def _apply_onfoot_nav_solution(
        self,
        nav_sol: OnFootNavSolution,
        beacon,
        align,
        *,
        is_fg: bool,
        menu_open: bool,
        dash_open: bool,
        damper_enabled: bool,
        pose_fresh: bool,
        allow_release_cue: bool,
        forward_blocked: bool | None,
        preferred_turn_sign: int | None,
    ) -> None:
        self._latest_onfoot_nav_solution = nav_sol
        if beacon is not None:
            beacon.set_enabled(nav_sol.beacon_enabled)
            beacon.update_target(
                nav_sol.steer_target,
                hard_suppressed=nav_sol.hard_suppressed,
                directional_muted=nav_sol.directional_muted,
                pose_fresh=pose_fresh,
                allow_release_cue=allow_release_cue,
                forward_blocked=forward_blocked,
                preferred_turn_sign=preferred_turn_sign,
            )
        if align is not None:
            align.update_context(
                foreground=is_fg,
                menu_open=menu_open,
                dashboard_open=dash_open,
                interact_ready=(nav_sol.arrival_state == 'interact_ready'),
            )
            align.set_damper_enabled(damper_enabled)
            align.set_enabled(nav_sol.beacon_enabled)
            align.update_target(nav_sol.steer_target if nav_sol.beacon_enabled else None)
            if isinstance(getattr(self, 'state', None), dict):
                self.state['onfoot_align'] = align.status()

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
        desired_iv = 0.020 if eff_beacon_active else 0.12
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
        self._set_provider_tracked_target(scanner.tracked_entity_addr() if beacon_active else 0)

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
            active_root = self._active_onfoot_ui_root()
            floor_rel = (
                self.onfoot_monitor.resolve_floor_relation(tracked, zone=getattr(latest_snap, 'zone', ''))
                if getattr(self, 'onfoot_monitor', None) is not None
                else getattr(tracked, 'floor_relation', 'same')
            )
            interact_ready = (
                is_target_interact_ready(
                    latest_snap, tracked, active_root=active_root, resolved_floor_relation=floor_rel,
                )
                if tracked is not None
                else False
            )
            if beacon_active and self._maybe_clear_beacon_on_interaction(
                scanner=scanner, tracked=tracked, interact_ready=interact_ready, beacon=beacon, align=align,
            ):
                beacon_active = False
                eff_beacon_active = exit_active
                tracked = None
                interact_ready = False
            hard_suppressed = bool(menu_open or dash_open or not is_fg)
            if tracked is not None:
                guidance = self._compute_path_guidance(tracked, snapshot=latest_snap)
            elif exit_active and exit_guide is not None:
                guidance = None
            else:
                guidance = None
            steer_override = (
                exit_guide.current_target(latest_snap)
                if (tracked is None and exit_active and exit_guide is not None)
                else None
            )
            nav_sol: OnFootNavSolution = build_onfoot_nav_solution(
                latest_snap,
                tracked_target=tracked if tracked is not None else steer_override,
                guidance=guidance,
                beacon_enabled=eff_beacon_active,
                hard_suppressed=hard_suppressed,
                interact_ready=interact_ready,
                resolved_floor_relation=floor_rel,
            )
            self._apply_onfoot_nav_solution(
                nav_sol, beacon, align,
                is_fg=is_fg, menu_open=menu_open, dash_open=dash_open,
                damper_enabled=scanner_active, pose_fresh=False,
                allow_release_cue=False, forward_blocked=None, preferred_turn_sign=None,
            )

    def _evaluate_path_transition_cues(
        self,
        guidance: PathGuidance | None,
        *,
        beacon: OnFootChimeBeacon | None,
        suppressed: bool,
        now: float | None = None,
    ) -> list[str]:
        """Emit soft waypoint-cleared chimes and concise stair/clear-line cues without spamming."""
        return evaluate_path_transition_cues(
            self, guidance, beacon=beacon, suppressed=suppressed, now=now,
        )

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
        navmesh = self._latest_humanoid_navmesh()
        physics_grid = self._latest_humanoid_physics_grid()
        zone_frame = self._resolve_zone_frame(latest, navmesh=navmesh, physics_grid=physics_grid)
        was_beacon_on = bool(self.onfoot_scanner.beacon_enabled)
        self.onfoot_scanner.update_snapshot(latest, zone_frame=zone_frame)
        lost_msg = self.onfoot_scanner.consume_lost_target_message()
        if was_beacon_on and not self.onfoot_scanner.beacon_enabled:
            self._reset_path_tracking()
            self._set_provider_tracked_target(0)

        gui_val = self._read_valid_state('navigation.gui_focus')
        gui_focus = gui_val if type(gui_val) is int else None
        dash_open = bool(self.dashboard_gate is not None and self.dashboard_gate.is_open)
        is_fg = self._is_game_foreground()
        menu_open = self._is_onfoot_menu_open(gui_focus)
        hard_suppressed = bool(menu_open or dash_open or not is_fg or not latest.on_foot)
        active_root = self._active_onfoot_ui_root()

        path_msgs: list[str] = []
        active_beacon = bool(self.onfoot_scanner.beacon_enabled and latest.on_foot)
        tracked = self.onfoot_scanner.tracked_target() if active_beacon else None
        guidance = self._compute_path_guidance(tracked, snapshot=latest) if tracked is not None else None
        beacon = getattr(self, 'onfoot_beacon', None)
        align = self._ensure_onfoot_align() if active_beacon else getattr(self, 'onfoot_align', None)

        detour_tracker = self._ensure_onfoot_detour_tracker()
        prev_detour_sig = (detour_tracker.obstacle_count, detour_tracker.active_waypoint)
        events = self.onfoot_monitor.update(
            latest, menu_open=(menu_open or dash_open), foreground=is_fg,
            tracked_target=tracked, guidance=guidance, navmesh=navmesh,
            detour_tracker=detour_tracker, active_root=active_root,
        )
        interact_ready = bool(events.interact_ready) if tracked is not None else False
        if active_beacon and self._maybe_clear_beacon_on_interaction(
            scanner=self.onfoot_scanner, tracked=tracked, interact_ready=interact_ready, beacon=beacon, align=align,
        ):
            active_beacon = False
            tracked = None
            guidance = None
            interact_ready = False
        exit_upd = self._ensure_onfoot_elevator_exit().update(
            latest, menu_open=(menu_open or dash_open), foreground=is_fg,
            scanner_beacon_enabled=active_beacon, active_root=active_root,
            navmesh=navmesh, physics_grid=physics_grid,
        )
        eff_beacon = bool(active_beacon or (exit_upd.active and exit_upd.target is not None))
        if eff_beacon and not active_beacon:
            beacon = self._ensure_onfoot_beacon()
            align = self._ensure_onfoot_align()
        if (
            active_beacon and tracked is not None
            and (detour_tracker.obstacle_count, detour_tracker.active_waypoint) != prev_detour_sig
        ):
            updated_guidance = self._compute_path_guidance(tracked, snapshot=latest)
            if updated_guidance is not None:
                guidance = updated_guidance
        steer_tgt = (guidance.steer_target if guidance is not None else tracked) if active_beacon else exit_upd.target
        inter_cnt = guidance.intermediate_waypoint_count if (active_beacon and guidance is not None) else 0
        align_pulsing = bool(align is not None and align.recently_pulsed(0.25))
        fwd_blocked, turn_sign = self._lead_guide_clearance_hints(
            latest, navmesh, detour_tracker, steer_tgt, inter_cnt=inter_cnt,
        )
        nav_sol = build_onfoot_nav_solution(
            latest,
            tracked_target=tracked if active_beacon else exit_upd.target,
            guidance=guidance if active_beacon else None,
            beacon_enabled=eff_beacon,
            hard_suppressed=hard_suppressed,
            matched_prompt=events.matched_prompt,
            interact_ready=interact_ready,
            resolved_floor_relation=events.resolved_floor_relation,
            arrival_triggered=events.play_arrival_cue,
            forward_blocked=fwd_blocked,
            preferred_turn_sign=turn_sign,
        )
        if align is not None:
            pose_now = getattr(latest, 'pose', None)
            if pose_now is not None and callable(getattr(align, 'update_heading', None)):
                align.update_heading(compute_pose_yaw_deg(pose_now))
        self._apply_onfoot_nav_solution(
            nav_sol, beacon, align,
            is_fg=is_fg, menu_open=menu_open, dash_open=dash_open,
            damper_enabled=bool(latest.on_foot and not nav_sol.hard_suppressed),
            pose_fresh=True, allow_release_cue=(not align_pulsing),
            forward_blocked=nav_sol.forward_blocked, preferred_turn_sign=nav_sol.preferred_turn_sign,
        )
        if beacon is not None and active_beacon:
            path_msgs = self._evaluate_path_transition_cues(
                guidance, beacon=beacon, suppressed=(nav_sol.hard_suppressed or nav_sol.directional_muted),
            )
        if nav_sol.arrival_triggered and not nav_sol.hard_suppressed:
            self._ensure_onfoot_beacon().play_arrival_cue()
        if exit_upd.play_exit_cue and not nav_sol.hard_suppressed:
            self._ensure_onfoot_beacon().play_waypoint_cue()
        self._deliver_onfoot_texts(
            ([lost_msg] if lost_msg else []) + list(events.messages) + ([exit_upd.message] if exit_upd.message else []) + path_msgs,
            'onfoot:event',
        )

    def _handle_onfoot_fine_turn(self, action: str) -> None:
        """Execute one player-triggered micro camera turn (~6-8 deg yaw / ~5 deg pitch) on foot."""
        spec = _FINE_TURN_ACTION_MAP.get(action)
        if spec is None or self.engine is None:
            return
        if (self.stop.is_set() or not self.state.get('product_running')
                or self.retained_game().get('status') != 'running'):
            return
        game = self.state.get('game')
        gui_val = self._read_valid_state('navigation.gui_focus')
        gui_focus = gui_val if type(gui_val) is int else None
        if not isinstance(game, dict) or foreground_pid() != game.get('pid') or self._is_onfoot_menu_open(gui_focus):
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
                    beacon.update_target(
                        steer_tgt,
                        hard_suppressed=False,
                        directional_muted=interact_ready,
                        forward_blocked=ft_blk,
                        preferred_turn_sign=ft_sign,
                    )
                    if not interact_ready:
                        beacon.trigger_immediate()
                events = self.onfoot_monitor.update(
                    fresh, menu_open=False, foreground=True, tracked_target=tracked, guidance=guidance, navmesh=self._latest_humanoid_navmesh(),
                )
                if events.play_arrival_cue:
                    self._ensure_onfoot_beacon().play_arrival_cue()
                self._deliver_onfoot_texts(list(events.messages), 'onfoot:fine')

    def _retarget_beacon_after_command(
        self,
        *,
        enabled: bool,
        beacon,
        align,
        steer_tgt,
        guidance,
        interact_ready: bool,
    ) -> None:
        if beacon is not None:
            beacon.set_enabled(enabled)
            beacon.update_target(
                steer_tgt,
                hard_suppressed=False,
                directional_muted=bool(enabled and interact_ready),
                pose_fresh=False,
                allow_release_cue=False,
            )
            if enabled and interact_ready:
                beacon.play_arrival_cue()
        if align is not None:
            align.set_enabled(enabled)
            align.update_target(steer_tgt)
        if enabled and guidance is not None and guidance.using_structured_route:
            self._last_path_target_id = guidance.steer_target.target_id
            self._last_path_inter_count = guidance.intermediate_waypoint_count
            self._last_path_cue = guidance.segment_cue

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
                zf = self._resolve_zone_frame(
                    fresh, navmesh=self._latest_humanoid_navmesh(), physics_grid=self._latest_humanoid_physics_grid(),
                )
                self.onfoot_scanner.update_snapshot(fresh, zone_frame=zf)

        text = ''
        active_root = self._active_onfoot_ui_root()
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
            floor_rel = self.onfoot_monitor.resolve_floor_relation(
                cur_tgt, zone=getattr(self._latest_humanoid_snap, 'zone', ''),
            )
            ready = is_target_interact_ready(
                self._latest_humanoid_snap, cur_tgt, active_root=active_root, resolved_floor_relation=floor_rel,
            )
            text = self.onfoot_scanner.announce_current(
                guidance=guidance, interact_ready=ready, resolved_floor_relation=floor_rel,
            )
        elif action == 'announce_orientation':
            text = self.onfoot_scanner.announce_orientation()
        elif action == 'toggle_beacon':
            eg = getattr(self, '_onfoot_elevator_exit', None)
            if eg is not None:
                eg.cancel()
            cur_tgt = self.onfoot_scanner.current_target()
            guidance = self._compute_path_guidance(cur_tgt) if cur_tgt is not None else None
            floor_rel = self.onfoot_monitor.resolve_floor_relation(
                cur_tgt, zone=getattr(self._latest_humanoid_snap, 'zone', ''),
            )
            ready = is_target_interact_ready(
                self._latest_humanoid_snap, cur_tgt, active_root=active_root, resolved_floor_relation=floor_rel,
            )
            enabled, tgt, text = self.onfoot_scanner.toggle_beacon(
                guidance=guidance, interact_ready=ready, resolved_floor_relation=floor_rel,
            )
            self._reset_path_tracking()
            self._set_provider_tracked_target(self.onfoot_scanner.tracked_entity_addr() if enabled else 0)
            beacon = self._ensure_onfoot_beacon() if enabled else getattr(self, 'onfoot_beacon', None)
            align = self._ensure_onfoot_align() if enabled else getattr(self, 'onfoot_align', None)
            steer_tgt = (guidance.steer_target if guidance is not None else tgt) if enabled else None
            self._retarget_beacon_after_command(
                enabled=enabled, beacon=beacon, align=align,
                steer_tgt=steer_tgt, guidance=guidance, interact_ready=ready,
            )
        else:
            return

        # Keep beacon retargeted immediately via pathfinder when cycling while beacon is already active
        if action in ('next_category', 'prev_category', 'next_target', 'prev_target'):
            beacon = getattr(self, 'onfoot_beacon', None)
            align = getattr(self, 'onfoot_align', None)
            self._set_provider_tracked_target(
                self.onfoot_scanner.tracked_entity_addr() if self.onfoot_scanner.beacon_enabled else 0
            )
            if (beacon is not None or align is not None) and self.onfoot_scanner.beacon_enabled:
                self._reset_path_tracking()
                tracked = self.onfoot_scanner.tracked_target()
                guidance = self._compute_path_guidance(tracked) if tracked is not None else None
                steer_tgt = guidance.steer_target if guidance is not None else tracked
                ready = is_target_interact_ready(self._latest_humanoid_snap, tracked, active_root=active_root)
                self._retarget_beacon_after_command(
                    enabled=True, beacon=beacon, align=align,
                    steer_tgt=steer_tgt, guidance=guidance, interact_ready=ready,
                )

        if text:
            msg = self.engine.make_message(
                text, 70, f'onfoot:{action}:{time.monotonic_ns()}', scope='hud_query',
            )
            self.deliver([msg])
            self.record('system', 'onfoot_scanner_command', {'action': action, 'text': text})
