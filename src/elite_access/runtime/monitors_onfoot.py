"""Odyssey on-foot 3D scanner, pathfinder-guided A-note chime beacon, and event monitor runtime mixin."""
from __future__ import annotations

import time

from ..i18n import pick
from ..onfoot_beacon import (
    ForwardBlockSchmitt,
    OnFootChimeBeacon,
    compute_lead_guide_hints_with_clearance,
)
from ..onfoot_elevator_exit import ElevatorExitGuide
from ..onfoot_hangar_router import ObstacleDetourTracker, build_hangar_frame, compute_hangar_guidance
from ..onfoot_nav_solution import (
    ONFOOT_TARGET_INTERACTION_ROOTS, OnFootNavSolution, RearTurnSignLatch,
    build_onfoot_nav_solution, estimate_onfoot_yaw_dps,
    evaluate_approach_slowdown_cue, evaluate_path_transition_cues,
    is_target_interact_ready, maybe_record_onfoot_trace,
)
from ..onfoot_vernier_audio import compute_controllable_acquire_deg, compute_effective_acquire_deg
from ..onfoot_pathfinder import OnFootPathfinder, PathGuidance
from ..onfoot_physics_router import PhysicsGridRouter
from ..onfoot_steering import (
    FINE_TURN_ACTION_MAP,
    OnFootYawTracker,
    compute_pose_yaw_deg,
    execute_onfoot_fine_turn,
    resolve_onfoot_walk_vks,
)
from ..ui import UIProvider

_ONFOOT_INTERACT_ARRIVAL_MAX_DIST_M = 5.0
_ONFOOT_INTERACT_PROMPT_GRACE_S = 4.0
_ONFOOT_TARGET_INTERACTION_ROOTS = ONFOOT_TARGET_INTERACTION_ROOTS


class OnFootMonitorsMixin:
    """Mixin coordinating HumanoidStateHub samples, Detour NavMesh pathfinder, OnFootScanner, and OnFootChimeBeacon."""

    def _ensure_onfoot_beacon(self) -> OnFootChimeBeacon:
        if getattr(self, 'onfoot_beacon', None) is None:
            self.onfoot_beacon = OnFootChimeBeacon(tier1_steering=True)
        return self.onfoot_beacon

    def _onfoot_steer_input_probe(self) -> tuple[bool, int]:
        obs = getattr(self, 'input_observer', None)
        if obs is None:
            return False, 0
        fn = getattr(obs.gate, 'onfoot_steer_input_state', None)
        return fn() if callable(fn) else obs.gate.human_input_state()

    def _ensure_onfoot_yaw_tracker(self) -> OnFootYawTracker:
        tracker = getattr(self, 'onfoot_yaw_tracker', None)
        obs = getattr(self, 'input_observer', None)
        bindings = getattr(self, 'bindings', None)
        if obs is not None and callable(getattr(obs.gate, 'set_onfoot_walk_vks', None)):
            obs.gate.set_onfoot_walk_vks(resolve_onfoot_walk_vks(bindings))
        if tracker is None:
            clock_ns = obs.gate.clock_ns if obs is not None else time.perf_counter_ns
            tracker = OnFootYawTracker(clock_ns=clock_ns)
            self.onfoot_yaw_tracker = tracker
        return tracker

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
        obj = getattr(self, 'onfoot_beacon', None)
        if obj is not None:
            try:
                obj.close()
            except Exception:
                pass
            setattr(self, 'onfoot_beacon', None)
        tracker = getattr(self, 'onfoot_yaw_tracker', None)
        if tracker is not None:
            tracker.reset()

    def _reset_path_tracking(self, *, clear_obstacles: bool = False) -> None:
        self._last_path_target_id: str | None = None
        self._last_path_inter_count: int | None = None
        self._last_path_cue: str = ''
        self._last_wp_ding_mono: float = 0.0
        self._last_path_voice_mono: float = 0.0
        self._last_stair_voice_mono: float = 0.0
        self._last_stair_voice_cue: str = ''
        self._last_stair_voice_tid: str | None = None
        self._last_corner_warn_key = None
        self._last_corner_warn_mono: float = 0.0
        self._last_dest_warn_tid: str | None = None
        self._dest_warn_armed_tid: str | None = None
        self._last_dest_warn_mono: float = 0.0
        self._last_interact_ready_tid: str | None = None
        self._last_interact_ready_mono: float = 0.0
        self._last_guidance_cache_key = None
        self._last_guidance_cache_val = None
        dt = getattr(self, '_onfoot_detour_tracker', None)
        if dt is not None:
            dt.reset() if clear_obstacles else dt.hangar_side_memory.clear()
        pf = getattr(self, 'onfoot_pathfinder', None)
        if pf is not None:
            pf.reset()
        pr = getattr(self, '_onfoot_physics_router', None)
        if pr is not None:
            pr.reset()
        fbs = getattr(self, '_onfoot_fwd_block_schmitt', None)
        if fbs is not None:
            fbs.reset()
        rl = getattr(self, '_onfoot_rear_latch', None)
        if rl is not None:
            rl.reset()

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
        tracker = getattr(self, 'onfoot_yaw_tracker', None)
        if tracker is not None:
            tracker.reset()
        self._reset_path_tracking(clear_obstacles=True)
        eg = getattr(self, '_onfoot_elevator_exit', None)
        if eg is not None:
            eg.reset_for_non_onfoot(keep_lift_context=True)
        self._latest_humanoid_snap = None
        self._set_provider_turning_fast(False)
        self._set_provider_elevator_active(False)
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
        physics_grid = self._latest_humanoid_physics_grid()
        dyn_obs = getattr(snap, 'dynamic_obstacles', ()) if snap is not None else ()
        dt = self._ensure_onfoot_detour_tracker()
        cache_key = (
            id(snap), target.target_id, getattr(target, 'world_pos', None),
            id(navmesh), id(physics_grid), dt.obstacle_count, dt.active_waypoint, dyn_obs,
        )
        if getattr(self, '_last_guidance_cache_key', None) == cache_key:
            return getattr(self, '_last_guidance_cache_val', None)
        guidance = self._ensure_onfoot_pathfinder().compute_guidance(navmesh, pose, target, dynamic_obstacles=dyn_obs)
        if guidance is None or not guidance.using_navmesh:
            phys_g = self._ensure_onfoot_physics_router().compute_guidance(
                physics_grid, pose, target, dynamic_obstacles=dyn_obs,
            )
            if phys_g is not None:
                guidance = phys_g
            elif snap is not None and getattr(snap, 'zone', '') == 'hangar':
                hangar_guidance = compute_hangar_guidance(snap, target, side_memory=dt.hangar_side_memory)
                if hangar_guidance is not None:
                    guidance = hangar_guidance
        dt_dyn = () if (guidance is not None and guidance.route_mode in ('physics_grid', 'navmesh')) else dyn_obs
        res = dt.apply_to_guidance(
            guidance, pose, target, zone=getattr(snap, 'zone', ''), navmesh=navmesh, dynamic_obstacles=dt_dyn,
        )
        self._last_guidance_cache_key = cache_key
        self._last_guidance_cache_val = res
        return res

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
            navmesh is not None and getattr(navmesh, 'polys', None)
            and pose is not None and navmesh.contains_world_point(pose.world_pos, margin_m=8.0)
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
        self, *, scanner, tracked, interact_ready: bool, beacon,
        now: float | None = None, snapshot=None,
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
        if getattr(tracked, 'category', '') == 'elevator':
            self._ensure_onfoot_elevator_exit().note_lift_menu_open(
                snapshot if snapshot is not None else self._latest_humanoid_snapshot(),
                active_root=active_root, tracked_target=tracked,
                navmesh=self._latest_humanoid_navmesh(), physics_grid=self._latest_humanoid_physics_grid(),
            )
        clear_fn = getattr(scanner, 'clear_beacon', None)
        if callable(clear_fn):
            clear_fn()
        self._reset_path_tracking()
        if beacon is not None:
            beacon.set_enabled(False)
            beacon.stop()
        return True

    def _set_provider_tracked_target(self, entity_addr: int) -> None:
        if isinstance(self.provider, UIProvider) and getattr(self.provider, '_lock', None) is not None and callable(getattr(self.provider, 'set_onfoot_tracked_target', None)):
            self.provider.set_onfoot_tracked_target(entity_addr)

    def _set_provider_turning_fast(self, active: bool) -> None:
        if isinstance(self.provider, UIProvider) and getattr(self.provider, '_lock', None) is not None and callable(getattr(self.provider, 'set_onfoot_turning_fast', None)):
            self.provider.set_onfoot_turning_fast(bool(active))

    def _set_provider_elevator_active(self, active: bool) -> None:
        if isinstance(self.provider, UIProvider) and getattr(self.provider, '_lock', None) is not None and callable(getattr(self.provider, 'set_onfoot_elevator_active', None)):
            self.provider.set_onfoot_elevator_active(bool(active))

    def _apply_onfoot_nav_solution(
        self, nav_sol: OnFootNavSolution, beacon, *,
        pose_fresh: bool, allow_release_cue: bool, forward_blocked: bool | None,
        preferred_turn_sign: int | None, camera_yaw_deg: float | None = None, manual_turn_active: bool = False,
    ) -> None:
        self._latest_onfoot_nav_solution = nav_sol
        if beacon is not None:
            if callable(getattr(beacon, 'set_tier1_steering', None)):
                beacon.set_tier1_steering(True)
            beacon.set_enabled(nav_sol.beacon_enabled)
            cmd = nav_sol.steer_command
            extra_kw = {
                'wedge_min_az_deg': cmd.wedge_min_az_deg, 'wedge_max_az_deg': cmd.wedge_max_az_deg,
                'wedge_half_width_deg': cmd.wedge_half_width_deg, 'acquire_deg': cmd.acquire_deg,
                'rear_turn_sign': cmd.rear_turn_sign,
            } if cmd is not None else {}
            try:
                beacon.update_target(
                    nav_sol.steer_target, hard_suppressed=nav_sol.hard_suppressed, directional_muted=nav_sol.directional_muted,
                    pose_fresh=pose_fresh, allow_release_cue=allow_release_cue, forward_blocked=forward_blocked,
                    preferred_turn_sign=preferred_turn_sign, camera_yaw_deg=camera_yaw_deg,
                    manual_turn_active=manual_turn_active, **extra_kw,
                )
            except TypeError:
                beacon.update_target(
                    nav_sol.steer_target, hard_suppressed=nav_sol.hard_suppressed, directional_muted=nav_sol.directional_muted,
                    pose_fresh=pose_fresh, allow_release_cue=allow_release_cue, forward_blocked=forward_blocked,
                    preferred_turn_sign=preferred_turn_sign, camera_yaw_deg=camera_yaw_deg,
                    manual_turn_active=manual_turn_active,
                )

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
        self._set_provider_elevator_active(exit_active)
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
            if getattr(self, '_latest_humanoid_snap', None) is not None or (
                getattr(self, 'onfoot_beacon', None) is not None and self.onfoot_beacon.enabled
            ):
                self._reset_onfoot_runtime_state()
            return

        beacon = getattr(self, 'onfoot_beacon', None)
        if beacon is not None or eff_beacon_active:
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
                scanner=scanner, tracked=tracked, interact_ready=interact_ready, beacon=beacon,
                snapshot=latest_snap,
            ):
                beacon_active = False
                eff_beacon_active = exit_active
                tracked = None
                interact_ready = False
            hard_suppressed = bool(menu_open or dash_open or not is_fg)
            guidance = self._compute_path_guidance(tracked, snapshot=latest_snap) if tracked is not None else None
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
                nav_sol, beacon, pose_fresh=False,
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

    def _lead_guide_clearance_detail(
        self, snap, navmesh, detour_tracker, steer_tgt, *, inter_cnt: int = 0,
    ) -> tuple[bool, int, float | None, float | None]:
        fbs = getattr(self, '_onfoot_fwd_block_schmitt', None)
        if fbs is None:
            fbs = ForwardBlockSchmitt()
            self._onfoot_fwd_block_schmitt = fbs
        return compute_lead_guide_hints_with_clearance(
            snap, navmesh=navmesh, physics_grid=self._latest_humanoid_physics_grid(),
            detour_tracker=detour_tracker, steer_target=steer_tgt,
            intermediate_waypoint_count=inter_cnt, schmitt=fbs, max_dist_m=3.5,
        )

    def _lead_guide_clearance_hints(
        self, snap, navmesh, detour_tracker, steer_tgt, *, inter_cnt: int = 0,
    ) -> tuple[bool, int]:
        blk, sign, _l, _r = self._lead_guide_clearance_detail(
            snap, navmesh, detour_tracker, steer_tgt, inter_cnt=inter_cnt,
        )
        return blk, sign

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
        yaw_tracker = self._ensure_onfoot_yaw_tracker()

        detour_tracker = self._ensure_onfoot_detour_tracker()
        prev_detour_sig = (detour_tracker.obstacle_count, detour_tracker.active_waypoint)
        pose_now = getattr(latest, 'pose', None)
        cam_yaw = compute_pose_yaw_deg(pose_now) if pose_now is not None else None
        manual_turn, _manual_ns = self._onfoot_steer_input_probe()
        if cam_yaw is not None:
            yaw_tracker.update_heading(cam_yaw)
        cam_yaw_dps = yaw_tracker.recent_yaw_dps()
        self._set_provider_turning_fast(bool(manual_turn or abs(cam_yaw_dps) >= 12.0))
        events = self.onfoot_monitor.update(
            latest, menu_open=(menu_open or dash_open), foreground=is_fg,
            tracked_target=tracked, guidance=guidance, navmesh=navmesh,
            detour_tracker=detour_tracker, active_root=active_root, cam_yaw_dps=cam_yaw_dps,
        )
        interact_ready = bool(events.interact_ready) if tracked is not None else False
        if active_beacon and self._maybe_clear_beacon_on_interaction(
            scanner=self.onfoot_scanner, tracked=tracked, interact_ready=interact_ready, beacon=beacon,
            snapshot=latest,
        ):
            active_beacon = False
            tracked = None
            guidance = None
            interact_ready = False
        moving_fwd = bool(
            self.onfoot_monitor.is_moving_forward()
            if (getattr(self, 'onfoot_monitor', None) is not None and callable(getattr(self.onfoot_monitor, 'is_moving_forward', None)))
            else False
        )
        exit_upd = self._ensure_onfoot_elevator_exit().update(
            latest, menu_open=(menu_open or dash_open), foreground=is_fg,
            scanner_beacon_enabled=active_beacon, active_root=active_root,
            navmesh=navmesh, physics_grid=physics_grid, moving_forward=moving_fwd,
        )
        self._set_provider_elevator_active(bool(exit_upd.active))
        eff_beacon = bool(active_beacon or (exit_upd.active and exit_upd.target is not None))
        if eff_beacon and not active_beacon:
            beacon = self._ensure_onfoot_beacon()
        if (
            active_beacon and tracked is not None
            and (detour_tracker.obstacle_count, detour_tracker.active_waypoint) != prev_detour_sig
        ):
            updated_guidance = self._compute_path_guidance(tracked, snapshot=latest)
            if updated_guidance is not None:
                guidance = updated_guidance
        steer_tgt = (guidance.steer_target if guidance is not None else tracked) if active_beacon else exit_upd.target
        inter_cnt = guidance.intermediate_waypoint_count if (active_beacon and guidance is not None) else 0
        fwd_blocked, turn_sign, _left_m, _right_m = self._lead_guide_clearance_detail(
            latest, navmesh, detour_tracker, steer_tgt, inter_cnt=inter_cnt,
        )
        tgt_az = float(getattr(steer_tgt, 'azimuth_deg', 0.0) or 0.0) if steer_tgt is not None else 0.0
        rl = getattr(self, '_onfoot_rear_latch', None)
        if rl is None:
            rl = RearTurnSignLatch()
            self._onfoot_rear_latch = rl
        rear_sign = rl.update(getattr(steer_tgt, 'target_id', None), tgt_az, preferred_turn_sign=turn_sign)
        hw_cur = float(getattr(guidance, 'wedge_half_width_deg', 0.0) or 0.0) if (active_beacon and guidance is not None) else 0.0
        wp_dist_cur = (
            float(getattr(guidance, 'next_waypoint_distance_m', 0.0) or 0.0)
            if (active_beacon and guidance is not None)
            else float(getattr(steer_tgt, 'distance_m', 0.0) or 0.0)
        )
        seg_cue = str(getattr(guidance, 'segment_cue', '') or '') if (active_beacon and guidance is not None) else ''
        tgt_kind = getattr(steer_tgt, 'kind', '')
        tgt_role = getattr(steer_tgt, 'role', '')
        tight_tgt = bool(
            (not active_beacon and tgt_kind not in ('elevator_exit', 'elevator_entry'))
            or seg_cue in ('stairs_up', 'stairs_down')
            or (tgt_kind == 'elevator_entry' and tgt_role == 'staging')
        )
        acquire_deg = compute_effective_acquire_deg(
            estimate_onfoot_yaw_dps(yaw_tracker, getattr(self, 'bindings', None)),
            wedge_half_width_deg=hw_cur,
            distance_m=wp_dist_cur,
            tight_target=tight_tgt,
        )
        if tgt_kind == 'elevator_exit':
            acquire_deg = round(min(6.0, max(acquire_deg, 4.8)), 2)
        elif tgt_kind == 'elevator_entry' and tgt_role != 'staging':
            acquire_deg = round(min(6.0, max(acquire_deg, 4.2)), 2)
        nav_sol = build_onfoot_nav_solution(
            latest, tracked_target=tracked if active_beacon else exit_upd.target,
            guidance=guidance if active_beacon else None, beacon_enabled=eff_beacon,
            hard_suppressed=hard_suppressed, matched_prompt=events.matched_prompt,
            interact_ready=interact_ready, resolved_floor_relation=events.resolved_floor_relation,
            arrival_triggered=events.play_arrival_cue, forward_blocked=fwd_blocked,
            preferred_turn_sign=turn_sign, rear_turn_sign=rear_sign, acquire_deg=acquire_deg,
        )
        self._apply_onfoot_nav_solution(
            nav_sol, beacon, pose_fresh=True, allow_release_cue=True,
            forward_blocked=nav_sol.forward_blocked, preferred_turn_sign=nav_sol.preferred_turn_sign,
            camera_yaw_deg=cam_yaw, manual_turn_active=bool(manual_turn),
        )
        maybe_record_onfoot_trace(
            self, latest, nav_sol, beacon=beacon, yaw_tracker=yaw_tracker,
            cam_yaw=cam_yaw, manual_turn=bool(manual_turn),
            locomotion=getattr(self.onfoot_monitor, 'locomotion_tracker', None),
        )
        if beacon is not None and active_beacon:
            path_msgs = self._evaluate_path_transition_cues(
                guidance, beacon=beacon, suppressed=(nav_sol.hard_suppressed or nav_sol.directional_muted),
            )
            slow_msg = evaluate_approach_slowdown_cue(
                self, pose_now, tracked, guidance, beacon=beacon,
                suppressed=(nav_sol.hard_suppressed or nav_sol.directional_muted),
                interact_ready=interact_ready, resolved_floor_relation=events.resolved_floor_relation,
            )
            if slow_msg:
                path_msgs.append(slow_msg)
        if nav_sol.arrival_triggered and not nav_sol.hard_suppressed:
            self._ensure_onfoot_beacon().play_arrival_cue()
        if exit_upd.play_exit_cue and not nav_sol.hard_suppressed:
            self._ensure_onfoot_beacon().play_waypoint_cue()
        if exit_upd.play_slowdown_cue and not nav_sol.hard_suppressed:
            self._ensure_onfoot_beacon().play_slowdown_cue()
        self._deliver_onfoot_texts(
            ([lost_msg] if lost_msg else []) + list(events.messages) + ([exit_upd.message] if exit_upd.message else []) + path_msgs,
            'onfoot:event',
        )

    def _handle_onfoot_fine_turn(self, action: str) -> None:
        """Delegate legacy Shift+Arrow fine camera turn into ``onfoot_steering.py``."""
        execute_onfoot_fine_turn(self, action)

    def _retarget_beacon_after_command(
        self,
        *,
        enabled: bool,
        beacon,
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
        if enabled and guidance is not None and guidance.using_structured_route:
            self._last_path_target_id = guidance.steer_target.target_id
            self._last_path_inter_count = guidance.intermediate_waypoint_count
            self._last_path_cue = guidance.segment_cue

    def _handle_onfoot_command(self, action: str) -> None:
        if self.engine is None:
            return
        if action in FINE_TURN_ACTION_MAP:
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
            loco_sum = self.onfoot_monitor.locomotion_summary() if getattr(self, 'onfoot_monitor', None) is not None else ''
            if text and loco_sum:
                text = f'{text}, {loco_sum}'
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
            steer_tgt = (guidance.steer_target if guidance is not None else tgt) if enabled else None
            self._retarget_beacon_after_command(
                enabled=enabled, beacon=beacon,
                steer_tgt=steer_tgt, guidance=guidance, interact_ready=ready,
            )
        else:
            return

        # Keep beacon retargeted immediately via pathfinder when cycling while beacon is already active
        if action in ('next_category', 'prev_category', 'next_target', 'prev_target'):
            beacon = getattr(self, 'onfoot_beacon', None)
            self._set_provider_tracked_target(
                self.onfoot_scanner.tracked_entity_addr() if self.onfoot_scanner.beacon_enabled else 0
            )
            if beacon is not None and self.onfoot_scanner.beacon_enabled:
                self._reset_path_tracking()
                tracked = self.onfoot_scanner.tracked_target()
                guidance = self._compute_path_guidance(tracked) if tracked is not None else None
                steer_tgt = guidance.steer_target if guidance is not None else tracked
                ready = is_target_interact_ready(self._latest_humanoid_snap, tracked, active_root=active_root)
                self._retarget_beacon_after_command(
                    enabled=True, beacon=beacon,
                    steer_tgt=steer_tgt, guidance=guidance, interact_ready=ready,
                )

        if text:
            msg = self.engine.make_message(
                text, 70, f'onfoot:{action}:{time.monotonic_ns()}', scope='hud_query',
            )
            self.deliver([msg])
            self.record('system', 'onfoot_scanner_command', {'action': action, 'text': text})
