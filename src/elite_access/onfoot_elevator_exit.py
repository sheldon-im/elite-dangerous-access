"""Automatic forward-facing elevator exit guide and lead-guide clearance helper.

After riding an Express Lift / Turbolift (Hangar <-> Concourse, Fleet Carrier, or
same-zone multi-deck lift), blind players often arrive facing the elevator side
or back wall. ``ElevatorExitGuide`` detects the arrival, locates the open doorway
using live 3D geometry (Detour NavMesh -> HangarFrame -> PhysicsNavGrid -> interior
targets), temporarily guides the 1D Lead-Guide beacon ~3.8m straight outside the
doors so the player turns to face forward and walks cleanly out without backing
out or hitting walls, and auto-clears once outside.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any, Callable

from elite_access.i18n import pick, t
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget
from native.hubs.humanoid_state.world_reader import project_target_to_player_frame
from .onfoot_elevator_entry import ElevatorEntryGuide

_INDOOR_ZONES = frozenset({'hangar', 'concourse', 'station_interior', 'planet_interior'})
_ELEVATOR_UI_ROOTS = frozenset({
    'HumanoidAccessApp',
    'HumanoidElevatorApp',
    'TurboLiftApp',
    'LiftDestinationApp',
})
_ELEVATOR_PROMPT_KEYWORDS = ('lift', 'elevator', 'turbolift', '승강기', '엘리베이터')

_EXIT_STEP_DIST_M = 3.8
_EXIT_REACHED_DIST_M = 1.35
_EXIT_MIN_PROGRESS_M = 2.8
_EXIT_TIMEOUT_S = 45.0
_PENDING_ARRIVAL_MAX_S = 8.0
_TELEPORT_ZONE_SETTLE_S = 1.5
_LIFT_ACTIVITY_WINDOW_S = 35.0
_RETRIGGER_COOLDOWN_S = 6.0
_SAME_ZONE_TELEPORT_MIN_M = 8.0
_NEAR_ELEVATOR_MAX_M = 10.5
_RADIAL_RAYS = 16


def _vdot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vnorm(v: tuple[float, float, float]) -> tuple[float, float, float] | None:
    m = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if m < 1e-5:
        return None
    return (v[0] / m, v[1] / m, v[2] / m)


def _dist_horiz_world(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    up: tuple[float, float, float],
) -> float:
    dx, dy, dz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    du = dx * up[0] + dy * up[1] + dz * up[2]
    hx, hy, hz = dx - up[0] * du, dy - up[1] * du, dz - up[2] * du
    return math.sqrt(hx * hx + hy * hy + hz * hz)


def _pick_widest_open_ray(
    ray_clearances: list[float],
    *,
    preferred_dir_xz: tuple[float, float] | None = None,
) -> tuple[float, float, float] | None:
    """Return ``(ux, uz, clear_m)`` centered in the widest open angular corridor."""
    n = len(ray_clearances)
    if n == 0:
        return None
    max_clr = max(ray_clearances)
    if max_clr < 1.5:
        return None
    thresh = max(1.5, max_clr - 0.65)
    is_open = [c >= thresh for c in ray_clearances]

    # Collect circular contiguous open arcs
    arcs: list[list[int]] = []
    if all(is_open):
        arcs.append(list(range(n)))
    else:
        start = next(i for i in range(n) if not is_open[i])
        cur: list[int] = []
        for off in range(1, n + 1):
            idx = (start + off) % n
            if is_open[idx]:
                cur.append(idx)
            elif cur:
                arcs.append(cur)
                cur = []
        if cur:
            arcs.append(cur)

    best: tuple[float, float, float, float] | None = None
    for arc in arcs:
        sx = sum(math.sin(2.0 * math.pi * i / n) for i in arc)
        sz = sum(math.cos(2.0 * math.pi * i / n) for i in arc)
        mag = math.hypot(sx, sz)
        if mag < 1e-4:
            continue
        ux, uz = sx / mag, sz / mag
        avg_clr = sum(ray_clearances[i] for i in arc) / len(arc)
        align_bonus = 0.0
        if preferred_dir_xz is not None:
            align_bonus = (ux * preferred_dir_xz[0] + uz * preferred_dir_xz[1]) * 1.2
        score = len(arc) * 1.5 + avg_clr + align_bonus
        if best is None or score > best[0]:
            best = (score, ux, uz, avg_clr)
    if best is None:
        return None
    return best[1], best[2], best[3]


def _target_preferred_dir_world(snapshot: HumanoidStateSnapshot) -> tuple[float, float, float] | None:
    """Average horizontal unit direction from player toward same-floor interior non-elevator targets."""
    pose = snapshot.pose
    if pose is None:
        return None
    px, py, pz = pose.world_pos
    ux, uy, uz = pose.up
    sx = sy = sz = 0.0
    cnt = 0
    for tgt in snapshot.targets:
        if tgt.category == 'elevator' or tgt.world_pos is None or not tgt.has_exact_3d:
            continue
        if tgt.distance_m < 2.2 or abs(tgt.floor_delta_m) > 3.5:
            continue
        dx, dy, dz = tgt.world_pos[0] - px, tgt.world_pos[1] - py, tgt.world_pos[2] - pz
        du = dx * ux + dy * uy + dz * uz
        v = _vnorm((dx - ux * du, dy - uy * du, dz - uz * du))
        if v is None:
            continue
        sx += v[0]
        sy += v[1]
        sz += v[2]
        cnt += 1
    if cnt == 0:
        return None
    return _vnorm((sx, sy, sz))


def compute_elevator_exit_point(
    snapshot: HumanoidStateSnapshot | None,
    *,
    navmesh: Any = None,
    physics_grid: Any = None,
) -> tuple[float, float, float] | None:
    """Compute a 3D world point ~3.8m straight outside the open elevator doorway."""
    if snapshot is None or snapshot.pose is None:
        return None
    pose = snapshot.pose
    pref_w = _target_preferred_dir_world(snapshot)

    # 1. Detour AINavMesh (Concourse / Settlements): off-mesh cab -> lobby doorway, or on-mesh radial open ray
    if navmesh is not None and getattr(navmesh, 'polys', None) and navmesh.contains_world_point(pose.world_pos, margin_m=14.0):
        from .onfoot_pathfinder import find_nearest_poly

        p_loc = navmesh.world_to_local(pose.world_pos)
        near = find_nearest_poly(navmesh, p_loc, max_horiz_m=12.0, max_vert_m=3.5)
        if near is not None:
            comp_id = navmesh.poly_component.get(near[0])
            snap_pt = near[1]
            dx, dz = snap_pt[0] - p_loc[0], snap_pt[2] - p_loc[2]
            h_dist = math.hypot(dx, dz)
            if h_dist >= 0.45:
                ux, uz = dx / h_dist, dz / h_dist
                for extra_m in (2.2, 1.5, 0.8):
                    cand = (snap_pt[0] + ux * extra_m, snap_pt[1], snap_pt[2] + uz * extra_m)
                    hit = find_nearest_poly(navmesh, cand, max_horiz_m=0.45, max_vert_m=1.2, required_component=comp_id)
                    if hit is not None:
                        return navmesh.local_to_world(hit[1])
                return navmesh.local_to_world(snap_pt)

            # Player already inside a NavMesh alcove polygon -> find widest open ray into lobby
            pref_xz: tuple[float, float] | None = None
            if pref_w is not None:
                p_end = navmesh.world_to_local((pose.world_pos[0] + pref_w[0], pose.world_pos[1] + pref_w[1], pose.world_pos[2] + pref_w[2]))
                pm = math.hypot(p_end[0] - p_loc[0], p_end[2] - p_loc[2])
                if pm > 1e-4:
                    pref_xz = ((p_end[0] - p_loc[0]) / pm, (p_end[2] - p_loc[2]) / pm)
            ray_clrs: list[float] = []
            for i in range(_RADIAL_RAYS):
                ang = 2.0 * math.pi * i / _RADIAL_RAYS
                rx, rz = math.sin(ang), math.cos(ang)
                cur_y = snap_pt[1]
                clear_d = 0.0
                for k in range(1, 14):
                    d = k * 0.45
                    h = find_nearest_poly(
                        navmesh, (snap_pt[0] + rx * d, cur_y, snap_pt[2] + rz * d),
                        max_horiz_m=0.35, max_vert_m=0.85, required_component=comp_id,
                    )
                    if h is None:
                        break
                    cur_y = h[1][1]
                    clear_d = d
                ray_clrs.append(clear_d)
            best_ray = _pick_widest_open_ray(ray_clrs, preferred_dir_xz=pref_xz)
            if best_ray is not None:
                ux, uz, clr = best_ray
                step = min(_EXIT_STEP_DIST_M, max(2.2, clr - 0.5))
                cand = (snap_pt[0] + ux * step, snap_pt[1], snap_pt[2] + uz * step)
                hit = find_nearest_poly(navmesh, cand, max_horiz_m=0.8, max_vert_m=1.2, required_component=comp_id)
                return navmesh.local_to_world(hit[1] if hit is not None else cand)

    # 2. HangarFrame (instant frame-1 exact normal straight out of Hangar Express Lift bank)
    if snapshot.zone == 'hangar':
        from .onfoot_hangar_router import build_hangar_frame

        frame = build_hangar_frame(snapshot)
        if frame is not None:
            p_h = frame.world_to_hangar(pose.world_pos)
            near_lift = any(
                tgt.category == 'elevator' and tgt.distance_m <= _NEAR_ELEVATOR_MAX_M
                for tgt in snapshot.targets
            )
            if near_lift or p_h[2] >= frame.lift_center_local[2] - 12.0:
                fx, fy, fz = frame.forward
                return (
                    pose.world_pos[0] - fx * _EXIT_STEP_DIST_M,
                    pose.world_pos[1] - fy * _EXIT_STEP_DIST_M,
                    pose.world_pos[2] - fz * _EXIT_STEP_DIST_M,
                )

    # 3. PhysicsNavGrid radial open-doorway ray scan (general non-NavMesh interior)
    if physics_grid is not None and getattr(physics_grid, 'cells', None) and physics_grid.contains_world_point(pose.world_pos, margin_m=5.0):
        from native.hubs.humanoid_state.physics_grid_reader import MAX_STEP_Y_M

        p_loc = physics_grid.world_to_local(pose.world_pos)
        sc = physics_grid.find_nearest_cell(p_loc, max_horiz_m=2.5, max_vert_m=1.6)
        if sc is not None:
            inv_c = 1.0 / physics_grid.cell_m
            start_y = physics_grid.cells[sc]
            pref_xz = None
            if pref_w is not None:
                p_end = physics_grid.world_to_local((pose.world_pos[0] + pref_w[0], pose.world_pos[1] + pref_w[1], pose.world_pos[2] + pref_w[2]))
                pm = math.hypot(p_end[0] - p_loc[0], p_end[2] - p_loc[2])
                if pm > 1e-4:
                    pref_xz = ((p_end[0] - p_loc[0]) / pm, (p_end[2] - p_loc[2]) / pm)
            ray_clrs = []
            for i in range(_RADIAL_RAYS):
                ang = 2.0 * math.pi * i / _RADIAL_RAYS
                rx, rz = math.sin(ang), math.cos(ang)
                cur_y = start_y
                clear_d = 0.0
                for k in range(1, 13):
                    d = k * 0.45
                    ix = int(math.floor((p_loc[0] + rx * d) * inv_c))
                    iz = int(math.floor((p_loc[2] + rz * d) * inv_c))
                    hit = physics_grid.find_layer_in_column(ix, iz, cur_y, max_dy=MAX_STEP_Y_M)
                    if hit is None:
                        break
                    cur_y = physics_grid.cells[hit]
                    clear_d = d
                ray_clrs.append(clear_d)
            best_ray = _pick_widest_open_ray(ray_clrs, preferred_dir_xz=pref_xz)
            if best_ray is not None:
                ux, uz, clr = best_ray
                step = min(_EXIT_STEP_DIST_M, max(2.2, clr - 0.5))
                return physics_grid.local_to_world((p_loc[0] + ux * step, start_y, p_loc[2] + uz * step))

    # 4. Fallback toward same-floor interior non-elevator targets
    if pref_w is not None:
        return (
            pose.world_pos[0] + pref_w[0] * _EXIT_STEP_DIST_M,
            pose.world_pos[1] + pref_w[1] * _EXIT_STEP_DIST_M,
            pose.world_pos[2] + pref_w[2] * _EXIT_STEP_DIST_M,
        )
    return None


def compute_lead_guide_clearance_hints(
    snapshot: HumanoidStateSnapshot | None,
    *,
    navmesh: Any = None,
    physics_grid: Any = None,
    detour_tracker: Any = None,
    steer_target: OnFootTarget | None = None,
    intermediate_waypoint_count: int = 0,
) -> tuple[bool, int]:
    """Compute ``(forward_blocked, preferred_turn_sign)`` without false wall alerts at final goal."""
    if snapshot is None or getattr(snapshot, 'pose', None) is None or steer_target is None:
        return False, 0
    from .onfoot_obstacle_grid import choose_open_turn_sign, probe_local_clearance

    obs_grid = getattr(detour_tracker, 'grid', None) if detour_tracker is not None else None
    fwd_m, left_m, right_m = probe_local_clearance(
        snapshot.pose,
        navmesh=navmesh,
        physics_grid=physics_grid,
        obstacle_grid=obs_grid,
        dynamic_obstacles=getattr(snapshot, 'dynamic_obstacles', ()),
        goal_world=getattr(steer_target, 'world_pos', None),
    )
    az = ((float(getattr(steer_target, 'azimuth_deg', 0.0)) + 180.0) % 360.0) - 180.0
    dist = float(getattr(steer_target, 'distance_m', 999.0))
    # Never trigger false forward-wall pivot double-pings while walking straight up to a wall-mounted
    # final target (elevator button, terminal, vendor counter, or elevator exit threshold).
    final_goal_ahead = (
        (getattr(steer_target, 'kind', '') == 'elevator_exit' and abs(az) <= 28.0)
        or (getattr(steer_target, 'kind', '') == 'elevator_entry' and abs(az) <= 30.0)
        or (
            intermediate_waypoint_count == 0
            and abs(az) <= 20.0
            and dist <= 2.2
            and (fwd_m is None or fwd_m >= max(0.45, dist - 0.85))
        )
    )
    fwd_blocked = bool(fwd_m is not None and fwd_m < 1.35 and not final_goal_ahead)
    turn_sign = choose_open_turn_sign(az, left_m, right_m, forward_blocked=fwd_blocked)
    return fwd_blocked, turn_sign


@dataclass(frozen=True)
class ElevatorExitUpdate:
    """One tick output from ``ElevatorExitGuide``."""

    active: bool = False
    target: OnFootTarget | None = None
    message: str = ''
    play_exit_cue: bool = False
    play_slowdown_cue: bool = False


class ElevatorExitGuide:
    """Temporary auto-clearing beacon that guides the player forward out of an elevator cab."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._last_indoor_zone: str | None = None
        self._last_indoor_mono: float = 0.0
        self._last_pos: tuple[float, float, float] | None = None
        self._last_lift_activity_mono: float = -999.0
        self._pending_arrival_mono: float | None = None
        self._pending_wait_zone_settle: bool = False
        self._active: bool = False
        self._start_world: tuple[float, float, float] | None = None
        self._exit_world: tuple[float, float, float] | None = None
        self._exit_total_m: float = _EXIT_STEP_DIST_M
        self._activated_mono: float = -999.0
        self._last_announce_mono: float = -999.0
        self._entry = ElevatorEntryGuide(clock=self._clock)

    @property
    def active(self) -> bool:
        return bool(self._active or self._entry.active)

    def cancel(self) -> None:
        """Stop temporary exit/entry guidance immediately (e.g. when player activates a real target beacon)."""
        self._active = False
        self._pending_arrival_mono = None
        self._pending_wait_zone_settle = False
        self._start_world = None
        self._exit_world = None
        self._entry.cancel()

    def note_lift_menu_open(
        self,
        snapshot: HumanoidStateSnapshot | None,
        *,
        active_root: str | None,
        tracked_target: OnFootTarget | None = None,
        navmesh: Any = None,
        physics_grid: Any = None,
    ) -> bool:
        """Arm entry beacon handover at the moment an elevator destination menu opens."""
        armed = self._entry.note_lift_menu_open(
            snapshot, active_root=active_root, tracked_target=tracked_target,
            navmesh=navmesh, physics_grid=physics_grid,
        )
        if armed:
            self._last_lift_activity_mono = self._clock()
        return armed

    def reset_for_non_onfoot(self, *, keep_lift_context: bool = True) -> None:
        """Clear active exit state when leaving on-foot; optionally keep brief lift-fade memory."""
        self.cancel()
        self._last_pos = None
        if not keep_lift_context:
            self._last_indoor_zone = None
            self._last_indoor_mono = 0.0
            self._last_lift_activity_mono = -999.0

    def _note_lift_activity(self, snapshot: HumanoidStateSnapshot, active_root: str | None, now: float) -> None:
        if active_root in _ELEVATOR_UI_ROOTS:
            self._last_lift_activity_mono = now
            return
        prompt = snapshot.interaction_prompt
        if prompt is not None and not prompt.is_empty:
            blob = f'{prompt.object_name} {prompt.action_text}'.lower()
            if any(k in blob for k in _ELEVATOR_PROMPT_KEYWORDS):
                self._last_lift_activity_mono = now

    def _build_exit_target(self, pose: OnFootPlayerPose) -> OnFootTarget | None:
        if self._exit_world is None:
            return None
        lxyz, dist, az, el = project_target_to_player_frame(
            self._exit_world, pose.world_pos, pose.right, pose.up, pose.forward,
        )
        h_dist = math.hypot(lxyz[0], lxyz[2])
        return OnFootTarget(
            target_id='elevator:exit',
            category='elevator',
            kind='elevator_exit',
            name='Elevator Exit',
            world_pos=self._exit_world,
            local_xyz=(lxyz[0], 0.0, lxyz[2]),
            distance_m=max(0.1, h_dist),
            azimuth_deg=az,
            elevation_deg=0.0,
            floor_delta_m=0.0,
            has_exact_3d=True,
        )

    def current_target(self, snapshot: HumanoidStateSnapshot | None) -> OnFootTarget | None:
        if self._entry.active:
            return self._entry.current_target(snapshot)
        if not self._active or snapshot is None or snapshot.pose is None:
            return None
        return self._build_exit_target(snapshot.pose)

    def update(
        self,
        snapshot: HumanoidStateSnapshot | None,
        *,
        menu_open: bool,
        foreground: bool,
        scanner_beacon_enabled: bool,
        active_root: str | None = None,
        navmesh: Any = None,
        physics_grid: Any = None,
        moving_forward: bool = False,
        lang: str | None = None,
    ) -> ElevatorExitUpdate:
        now = self._clock()
        if snapshot is None or not snapshot.on_foot or snapshot.pose is None:
            return ElevatorExitUpdate()

        self._note_lift_activity(snapshot, active_root, now)
        pose = snapshot.pose
        zone = snapshot.zone
        recent_lift = (now - self._last_lift_activity_mono) <= _LIFT_ACTIVITY_WINDOW_S

        # Detect cross-zone indoor elevator arrival (surviving brief loading fades),
        # deduplicating the ~1s lag where position teleports before Status.json updates Flags2.
        if zone in _INDOOR_ZONES:
            prev_z = self._last_indoor_zone
            recently_activated = (now - self._activated_mono) <= _RETRIGGER_COOLDOWN_S
            if (
                prev_z is not None
                and prev_z != zone
                and (now - self._last_indoor_mono) <= _LIFT_ACTIVITY_WINDOW_S
            ):
                if self._pending_arrival_mono is not None and self._pending_wait_zone_settle:
                    # Zone flag caught up after position teleport -> release exit guidance now!
                    self._pending_wait_zone_settle = False
                elif self._active and recently_activated:
                    # Silently refine exit point for the updated zone without repeating speech
                    ref_w = compute_elevator_exit_point(snapshot, navmesh=navmesh, physics_grid=physics_grid)
                    if ref_w is not None:
                        self._exit_world = ref_w
                elif not recently_activated:
                    self._pending_arrival_mono = now
                    self._pending_wait_zone_settle = False
                    self._active = False
                    self._entry.cancel()
            elif (
                self._last_pos is not None
                and not recently_activated
                and all(math.isfinite(c) for c in self._last_pos)
                and all(math.isfinite(c) for c in pose.world_pos)
            ):
                jump_m = math.dist(self._last_pos, pose.world_pos)
                near_lift = any(
                    tgt.category == 'elevator' and tgt.distance_m <= _NEAR_ELEVATOR_MAX_M
                    for tgt in snapshot.targets
                )
                if jump_m >= _SAME_ZONE_TELEPORT_MIN_M and (recent_lift or near_lift):
                    self._pending_arrival_mono = now
                    self._pending_wait_zone_settle = True
                    self._active = False
                    self._entry.cancel()
            self._last_indoor_zone = zone
            self._last_indoor_mono = now
        self._last_pos = pose.world_pos

        # Yield immediately if player started tracking a real target beacon
        if scanner_beacon_enabled:
            self.cancel()
            return ElevatorExitUpdate()

        # Seamless elevator entry handover (active only when no exit arrival is pending/running)
        if not self._active and self._pending_arrival_mono is None:
            entry_upd = self._entry.update(
                snapshot, menu_open=menu_open, foreground=foreground,
                scanner_beacon_enabled=scanner_beacon_enabled, active_root=active_root,
                navmesh=navmesh, physics_grid=physics_grid, moving_forward=moving_forward, lang=lang,
            )
            if entry_upd.active or entry_upd.message or entry_upd.play_cue or entry_upd.play_slowdown_cue:
                self._last_lift_activity_mono = now
                return ElevatorExitUpdate(
                    active=entry_upd.active, target=entry_upd.target,
                    message=entry_upd.message, play_exit_cue=entry_upd.play_cue,
                    play_slowdown_cue=entry_upd.play_slowdown_cue,
                )

        # Activate once fade/menu settles after elevator arrival (briefly wait for Flags2 zone catch-up)
        if self._pending_arrival_mono is not None:
            if (now - self._pending_arrival_mono) > _PENDING_ARRIVAL_MAX_S:
                self._pending_arrival_mono = None
                self._pending_wait_zone_settle = False
            elif self._pending_wait_zone_settle and (now - self._pending_arrival_mono) < _TELEPORT_ZONE_SETTLE_S:
                return ElevatorExitUpdate()
            elif not menu_open and foreground:
                exit_w = compute_elevator_exit_point(snapshot, navmesh=navmesh, physics_grid=physics_grid)
                if exit_w is not None:
                    self._pending_arrival_mono = None
                    self._pending_wait_zone_settle = False
                    self._active = True
                    self._start_world = pose.world_pos
                    self._exit_world = exit_w
                    self._exit_total_m = max(1.5, _dist_horiz_world(pose.world_pos, exit_w, pose.up))
                    self._activated_mono = now
                    tgt = self._build_exit_target(pose)
                    if tgt is not None:
                        msg = ''
                        if (now - self._last_announce_mono) >= _RETRIGGER_COOLDOWN_S:
                            from .onfoot_scanner import format_relative_direction

                            self._last_announce_mono = now
                            abs_az = abs(((tgt.azimuth_deg + 180.0) % 360.0) - 180.0)
                            if abs_az <= 20.0:
                                msg = pick(
                                    '출구 정면입니다. 비콘을 따라 앞으로 나오세요.',
                                    'Exit straight ahead. Follow the beacon straight out.',
                                    lang=lang,
                                )
                            else:
                                dir_txt = format_relative_direction(tgt.azimuth_deg, lang=lang)
                                msg = t(
                                    '출구 {} 방향입니다. 돌아서서 비콘을 따라 앞으로 나오세요.',
                                    'Exit {}. Turn to face it and follow the beacon straight out.',
                                    dir_txt, lang=lang,
                                )
                        return ElevatorExitUpdate(active=True, target=tgt, message=msg)

        if not self._active or self._exit_world is None or self._start_world is None:
            return ElevatorExitUpdate()

        if (now - self._activated_mono) > _EXIT_TIMEOUT_S:
            self.cancel()
            return ElevatorExitUpdate()

        tgt = self._build_exit_target(pose)
        if tgt is None:
            self.cancel()
            return ElevatorExitUpdate()

        # Check exit completion: arrived at threshold or stepped cleanly out along exit vector
        sx, sy, sz = self._start_world
        ex, ey, ez = self._exit_world
        px, py, pz = pose.world_pos
        ax, ay, az_v = ex - sx, ey - sy, ez - sz
        ux, uy, uz = pose.up
        au = ax * ux + ay * uy + az_v * uz
        ax, ay, az_v = ax - ux * au, ay - uy * au, az_v - uz * au
        alen = math.sqrt(ax * ax + ay * ay + az_v * az_v)
        prog_m = 0.0
        if alen > 1e-4:
            prog_m = ((px - sx) * ax + (py - sy) * ay + (pz - sz) * az_v) / alen
        req_prog = max(_EXIT_MIN_PROGRESS_M, min(3.4, self._exit_total_m - 0.9))
        if tgt.distance_m <= _EXIT_REACHED_DIST_M or prog_m >= req_prog:
            self.cancel()
            return ElevatorExitUpdate(
                active=False,
                target=None,
                message=pick('엘리베이터에서 나왔습니다.', 'Exited the elevator.', lang=lang),
                play_exit_cue=True,
            )

        return ElevatorExitUpdate(active=True, target=tgt)
