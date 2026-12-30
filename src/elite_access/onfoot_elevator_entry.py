"""Seamless forward-facing elevator/doorway entry beacon handover for Odyssey on-foot.

When the player opens an Express Lift / Turbolift destination panel
(``HumanoidBoardingPanelApp`` etc.) and chooses a destination, the main scanner
beacon clears on UI arrival. ``ElevatorEntryGuide`` seamlessly takes over the
1D Lead-Guide beacon once the panel closes:
- Stage A (if off-axis behind a wall pillar): guides dead-center in front of the doors.
- Stage B (facing doorway): guides straight into the cabin center while exempting the
  closed/opening doorway static wall from false forward-block alerts (never exempting
  dynamic PropNPC obstacles).
Auto-completes once inside the cabin and hands lift-activity context to
``ElevatorExitGuide`` so exit guidance triggers after the ride.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any, Callable

from elite_access.i18n import pick, t
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget
from native.hubs.humanoid_state.world_reader import project_target_to_player_frame

ELEVATOR_ENTRY_UI_ROOTS = frozenset({
    'HumanoidBoardingPanelApp',
    'HumanoidAccessApp',
    'HumanoidElevatorApp',
    'TurboLiftApp',
    'LiftDestinationApp',
})
_ENTRY_TIMEOUT_S = 32.0
_PENDING_MENU_MAX_S = 20.0
_CANCEL_WALK_AWAY_M = 6.5
_SAME_ZONE_TELEPORT_MIN_M = 8.0
_STAGE_A_MAX_DEPTH_M = -1.10
_STAGE_A_MAX_LAT_M = 0.85
_STAGE_A_REVERT_LAT_M = 1.45
_STAGE_B_REVERT_GRACE_S = 1.0
_STAGE_B_GRACE_REVERT_LAT_M = 1.95
_RESTAGE_SPEECH_COOLDOWN_S = 2.0
_SLOWDOWN_POST_RESTAGE_COOLDOWN_S = 1.2
_CABIN_ENTERED_DEPTH_M = -0.25
_CABIN_ENTERED_LAT_M = 1.25
_CABIN_REACHED_DIST_M = 1.20
_CONCOURSE_TWIN_DOOR_OFFSET_M = 2.10
_CONCOURSE_TWIN_DOOR_MIN_DEPTH_M = 0.90
_BANK_CABIN_ENTERED_DEPTH_M = 0.15
_BANK_CABIN_ENTERED_LAT_M = 3.20
_PILLAR_STALL_TIME_S = 0.90
_PILLAR_STALL_MAX_PROGRESS_M = 0.18
_RADIAL_RAYS = 16


def _wrap_deg(deg: float) -> float:
    return ((float(deg) + 180.0) % 360.0) - 180.0


def _vdot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vnorm(v: tuple[float, float, float]) -> tuple[float, float, float] | None:
    m = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if m < 1e-5:
        return None
    return (v[0] / m, v[1] / m, v[2] / m)


def _vcross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _horiz_unit(
    v: tuple[float, float, float],
    up: tuple[float, float, float],
) -> tuple[float, float, float] | None:
    du = v[0] * up[0] + v[1] * up[1] + v[2] * up[2]
    return _vnorm((v[0] - up[0] * du, v[1] - up[1] * du, v[2] - up[2] * du))


def _dist_horiz_world(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    up: tuple[float, float, float],
) -> float:
    dx, dy, dz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    du = dx * up[0] + dy * up[1] + dz * up[2]
    hx, hy, hz = dx - up[0] * du, dy - up[1] * du, dz - up[2] * du
    return math.sqrt(hx * hx + hy * hy + hz * hz)


def _shift(
    pt: tuple[float, float, float],
    direction: tuple[float, float, float],
    dist_m: float,
) -> tuple[float, float, float]:
    return (pt[0] + direction[0] * dist_m, pt[1] + direction[1] * dist_m, pt[2] + direction[2] * dist_m)


@dataclass(frozen=True)
class ElevatorEntryGeometry:
    """Resolved 3D world staging/cabin anchors for one interacted elevator booth."""

    lift_world: tuple[float, float, float]
    inward_dir: tuple[float, float, float]
    staging_world: tuple[float, float, float]
    cabin_world: tuple[float, float, float]
    booth_name: str = ''
    bank_center_world: tuple[float, float, float] | None = None
    door_offset_m: float = 0.0
    fallback_door_offsets_m: tuple[float, ...] = ()


@dataclass(frozen=True)
class ElevatorEntryUpdate:
    """One tick output from ``ElevatorEntryGuide``."""

    active: bool = False
    target: OnFootTarget | None = None
    message: str = ''
    play_cue: bool = False
    play_slowdown_cue: bool = False


def select_interacted_elevator_target(
    snapshot: HumanoidStateSnapshot | None,
    *,
    tracked_target: OnFootTarget | None = None,
) -> OnFootTarget | None:
    """Select the elevator booth the player interacted with (gaze-first, ship-boarding guarded)."""
    if snapshot is None or snapshot.pose is None:
        return None
    if tracked_target is not None and tracked_target.category == 'ship' and float(tracked_target.distance_m) <= 4.0:
        return None

    ship_dists = [
        float(t.distance_m)
        for t in snapshot.targets
        if t.category == 'ship' and abs(float(t.floor_delta_m)) <= 2.5
    ]
    cands: list[OnFootTarget] = []
    seen: set[str] = set()
    for tgt in snapshot.targets:
        if (
            tgt.category == 'elevator'
            and tgt.world_pos is not None
            and tgt.has_exact_3d
            and abs(float(tgt.floor_delta_m)) <= 2.5
            and float(tgt.distance_m) <= 5.5
        ):
            cands.append(tgt)
            seen.add(tgt.target_id)
    if (
        tracked_target is not None
        and tracked_target.category == 'elevator'
        and tracked_target.world_pos is not None
        and tracked_target.has_exact_3d
        and abs(float(tracked_target.floor_delta_m)) <= 2.5
        and float(tracked_target.distance_m) <= 6.5
        and tracked_target.target_id not in seen
    ):
        cands.append(tracked_target)

    if not cands:
        return None
    min_lift_dist = min(float(t.distance_m) for t in cands)
    if ship_dists and min(ship_dists) <= 3.5 and min(ship_dists) < min_lift_dist:
        return None

    in_gaze = [t for t in cands if abs(_wrap_deg(t.azimuth_deg)) <= 65.0]
    if in_gaze:
        return min(in_gaze, key=lambda t: abs(_wrap_deg(t.azimuth_deg)) + float(t.distance_m) * 8.0)
    return min(cands, key=lambda t: float(t.distance_m))


def compute_elevator_entry_geometry(
    snapshot: HumanoidStateSnapshot | None,
    lift_target: OnFootTarget | None,
    *,
    navmesh: Any = None,
    physics_grid: Any = None,
) -> ElevatorEntryGeometry | None:
    """Compute front-of-door staging and cabin-interior 3D points across Hangar/Concourse/general zones."""
    if snapshot is None or snapshot.pose is None or lift_target is None or lift_target.world_pos is None:
        return None
    pose = snapshot.pose
    up = _vnorm(pose.up)
    if up is None:
        return None
    lw = lift_target.world_pos

    # Tier 1: HangarFrame forward points straight into the 4-lift bank
    if snapshot.zone == 'hangar':
        from .onfoot_hangar_router import build_hangar_frame

        frame = build_hangar_frame(snapshot)
        if frame is not None:
            inward = _horiz_unit(frame.forward, up)
            if inward is not None:
                return ElevatorEntryGeometry(
                    lift_world=lw,
                    inward_dir=inward,
                    staging_world=_shift(lw, inward, -2.2),
                    cabin_world=_shift(lw, inward, 1.1),
                    booth_name=lift_target.name,
                )

    # Tier 2: Concourse / Settlement Detour NavMesh
    if navmesh is not None and getattr(navmesh, 'polys', None) and navmesh.contains_world_point(lw, margin_m=14.0):
        from .onfoot_elevator_exit import _pick_widest_open_ray
        from .onfoot_pathfinder import find_nearest_poly

        lift_loc = navmesh.world_to_local(lw)
        near = find_nearest_poly(navmesh, lift_loc, max_horiz_m=10.0, max_vert_m=3.5)
        if near is not None:
            comp_id = navmesh.poly_component.get(near[0])
            near_w = navmesh.local_to_world(near[1])
            h_dist = math.hypot(lift_loc[0] - near[1][0], lift_loc[2] - near[1][2])
            if h_dist >= 0.40:
                inward = _horiz_unit((lw[0] - near_w[0], lw[1] - near_w[1], lw[2] - near_w[2]), up)
                if inward is not None:
                    side_vec = _vnorm(_vcross(up, inward))
                    is_twin = False
                    if lift_target.kind == 'concourse_turbolift' and h_dist >= _CONCOURSE_TWIN_DOOR_MIN_DEPTH_M and side_vec is not None:
                        p_ok = find_nearest_poly(navmesh, navmesh.world_to_local(_shift(near_w, side_vec, _CONCOURSE_TWIN_DOOR_OFFSET_M)), max_horiz_m=0.65, max_vert_m=1.5, required_component=comp_id)
                        n_ok = find_nearest_poly(navmesh, navmesh.world_to_local(_shift(near_w, side_vec, -_CONCOURSE_TWIN_DOOR_OFFSET_M)), max_horiz_m=0.65, max_vert_m=1.5, required_component=comp_id)
                        is_twin = (p_ok is not None and n_ok is not None)
                    dl = (pose.world_pos[0] - lw[0], pose.world_pos[1] - lw[1], pose.world_pos[2] - lw[2])
                    p_lat = _vdot(dl, side_vec) if side_vec is not None else 0.0
                    if is_twin and side_vec is not None:
                        near_d = _vdot((near_w[0] - lw[0], near_w[1] - lw[1], near_w[2] - lw[2]), inward)
                        gaze_lat, gaze_dir = p_lat, _horiz_unit(pose.forward, up)
                        if gaze_dir is not None and _vdot(gaze_dir, inward) > 0.25:
                            dd = max(0.15, min(3.0, near_d - _vdot(dl, inward)))
                            gaze_lat = p_lat + dd * (_vdot(gaze_dir, side_vec) / _vdot(gaze_dir, inward))
                        door_side = 1.0 if (gaze_lat if abs(gaze_lat) >= 0.05 else p_lat) >= 0.0 else -1.0
                        door_off = door_side * _CONCOURSE_TWIN_DOOR_OFFSET_M
                        door_w, door_near = _shift(lw, side_vec, door_off), _shift(near_w, side_vec, door_off)
                        snapped = find_nearest_poly(navmesh, navmesh.world_to_local(_shift(door_near, inward, -0.7)), max_horiz_m=0.8, max_vert_m=1.5, required_component=comp_id)
                        return ElevatorEntryGeometry(
                            lift_world=door_w, inward_dir=inward,
                            staging_world=(navmesh.local_to_world(snapped[1]) if snapped is not None else door_near),
                            cabin_world=_shift(door_w, inward, 1.1), booth_name=lift_target.name,
                            bank_center_world=lw, door_offset_m=door_off, fallback_door_offsets_m=(0.0, -door_off),
                        )
                    snapped = find_nearest_poly(navmesh, navmesh.world_to_local(_shift(near_w, inward, -0.7)), max_horiz_m=0.8, max_vert_m=1.5, required_component=comp_id)
                    pref_s = 1.0 if p_lat >= 0.0 else -1.0
                    fb_offs = (pref_s * _CONCOURSE_TWIN_DOOR_OFFSET_M, -pref_s * _CONCOURSE_TWIN_DOOR_OFFSET_M) if (lift_target.kind == 'concourse_turbolift' and side_vec is not None) else ()
                    return ElevatorEntryGeometry(
                        lift_world=lw, inward_dir=inward,
                        staging_world=(navmesh.local_to_world(snapped[1]) if snapped is not None else near_w),
                        cabin_world=_shift(lw, inward, 1.1), booth_name=lift_target.name,
                        bank_center_world=lw, door_offset_m=0.0, fallback_door_offsets_m=fb_offs,
                    )
            ray_clrs: list[float] = []
            for i in range(_RADIAL_RAYS):
                ang = 2.0 * math.pi * i / _RADIAL_RAYS
                rx, rz = math.sin(ang), math.cos(ang)
                cur_y = near[1][1]
                clear_d = 0.0
                for k in range(1, 14):
                    d = k * 0.45
                    h = find_nearest_poly(
                        navmesh, (near[1][0] + rx * d, cur_y, near[1][2] + rz * d),
                        max_horiz_m=0.35, max_vert_m=0.85, required_component=comp_id,
                    )
                    if h is None:
                        break
                    cur_y = h[1][1]
                    clear_d = d
                ray_clrs.append(clear_d)
            best_ray = _pick_widest_open_ray(ray_clrs)
            if best_ray is not None:
                ux, uz, _clr = best_ray
                out_w = navmesh.local_to_world((near[1][0] + ux * 2.0, near[1][1], near[1][2] + uz * 2.0))
                out_dir = _horiz_unit((out_w[0] - near_w[0], out_w[1] - near_w[1], out_w[2] - near_w[2]), up)
                if out_dir is not None:
                    inward = (-out_dir[0], -out_dir[1], -out_dir[2])
                    return ElevatorEntryGeometry(
                        lift_world=lw,
                        inward_dir=inward,
                        staging_world=_shift(lw, inward, -2.0),
                        cabin_world=_shift(lw, inward, 1.2),
                        booth_name=lift_target.name,
                    )

    # Tier 3: General PhysicsNavGrid walkable centroid outside doorway
    if physics_grid is not None and getattr(physics_grid, 'cells', None) and physics_grid.contains_world_point(lw, margin_m=6.0):
        lift_loc = physics_grid.world_to_local(lw)
        cell_m = float(physics_grid.cell_m)
        cx_i = int(math.floor(lift_loc[0] / cell_m))
        cz_i = int(math.floor(lift_loc[2] / cell_m))
        rad_c = max(1, int(math.ceil(4.5 / cell_m)))
        sx = sy = sz = 0.0
        cnt = 0
        for ix in range(cx_i - rad_c, cx_i + rad_c + 1):
            for iz in range(cz_i - rad_c, cz_i + rad_c + 1):
                layers = physics_grid.col_layers.get((ix, iz))
                if not layers:
                    continue
                px_l = (ix + 0.5) * cell_m
                pz_l = (iz + 0.5) * cell_m
                if math.hypot(px_l - lift_loc[0], pz_l - lift_loc[2]) > 4.5:
                    continue
                for lidx in layers:
                    py_l = physics_grid.cells[(ix, iz, lidx)]
                    if abs(py_l - lift_loc[1]) <= 1.2:
                        sx += px_l
                        sy += py_l
                        sz += pz_l
                        cnt += 1
                        break
                if cnt >= 200:
                    break
            if cnt >= 200:
                break
        if cnt > 0:
            cw = physics_grid.local_to_world((sx / cnt, sy / cnt, sz / cnt))
            inward = _horiz_unit((lw[0] - cw[0], lw[1] - cw[1], lw[2] - cw[2]), up)
            if inward is not None:
                return ElevatorEntryGeometry(
                    lift_world=lw,
                    inward_dir=inward,
                    staging_world=_shift(lw, inward, -2.4),
                    cabin_world=_shift(lw, inward, 1.1),
                    booth_name=lift_target.name,
                )

    # Tier 4: Universal fallback straight along player -> lift horizontal line
    inward = _horiz_unit(
        (lw[0] - pose.world_pos[0], lw[1] - pose.world_pos[1], lw[2] - pose.world_pos[2]),
        up,
    ) or _horiz_unit(pose.forward, up)
    if inward is None:
        return None
    return ElevatorEntryGeometry(
        lift_world=lw,
        inward_dir=inward,
        staging_world=_shift(lw, inward, -1.8),
        cabin_world=_shift(lw, inward, 1.1),
        booth_name=lift_target.name,
    )


def _signed_depth_and_lat_from(
    pos: tuple[float, float, float],
    origin: tuple[float, float, float],
    inward_dir: tuple[float, float, float],
    up: tuple[float, float, float],
) -> tuple[float, float]:
    dx, dy, dz = pos[0] - origin[0], pos[1] - origin[1], pos[2] - origin[2]
    side = _vnorm(_vcross(up, inward_dir)) or (0.0, 0.0, 0.0)
    depth = dx * inward_dir[0] + dy * inward_dir[1] + dz * inward_dir[2]
    lat = abs(dx * side[0] + dy * side[1] + dz * side[2])
    return depth, lat


def _signed_depth_and_lat(
    pos: tuple[float, float, float],
    geom: ElevatorEntryGeometry,
    up: tuple[float, float, float],
) -> tuple[float, float]:
    return _signed_depth_and_lat_from(pos, geom.lift_world, geom.inward_dir, up)


class ElevatorEntryGuide:
    """Two-stage temporary beacon guiding players cleanly around pillars and into elevator cabins."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._pending_geom: ElevatorEntryGeometry | None = None
        self._armed_zone: str | None = None
        self._armed_mono: float = -999.0
        self._active: bool = False
        self._geom: ElevatorEntryGeometry | None = None
        self._stage: str = 'cabin'
        self._activated_mono: float = -999.0
        self._last_pos: tuple[float, float, float] | None = None
        self._staging_slowdown_announced: bool = False
        self._last_restage_mono: float = -999.0
        self._stage_b_entered_mono: float = -999.0
        self._last_staging_dist_m: float | None = None
        self._stall_anchor_pos: tuple[float, float, float] | None = None
        self._stall_since_mono: float = -999.0
        self._tried_fallback_offsets: set[float] = set()

    @property
    def active(self) -> bool:
        return self._active

    def _reset_entry_tracking(self) -> None:
        self._staging_slowdown_announced = False
        self._stage_b_entered_mono = -999.0
        self._last_staging_dist_m = None
        self._stall_anchor_pos = None
        self._stall_since_mono = -999.0
        self._tried_fallback_offsets.clear()

    def cancel(self) -> None:
        self._pending_geom = None
        self._armed_zone = None
        self._active = False
        self._geom = None
        self._stage = 'cabin'
        self._reset_entry_tracking()

    def note_lift_menu_open(
        self,
        snapshot: HumanoidStateSnapshot | None,
        *,
        active_root: str | None,
        tracked_target: OnFootTarget | None = None,
        navmesh: Any = None,
        physics_grid: Any = None,
    ) -> bool:
        """Arm entry handover deterministically when a lift destination UI opens."""
        if (
            active_root not in ELEVATOR_ENTRY_UI_ROOTS
            or snapshot is None
            or not snapshot.on_foot
            or snapshot.pose is None
        ):
            return False
        now = self._clock()
        if (
            self._pending_geom is not None
            and self._armed_zone == snapshot.zone
            and (now - self._armed_mono) <= _PENDING_MENU_MAX_S
        ):
            self._armed_mono = now
            return True
        lift_tgt = select_interacted_elevator_target(snapshot, tracked_target=tracked_target)
        if lift_tgt is None:
            return False
        geom = compute_elevator_entry_geometry(snapshot, lift_tgt, navmesh=navmesh, physics_grid=physics_grid)
        if geom is None:
            return False
        self._pending_geom = geom
        self._armed_zone = snapshot.zone
        self._armed_mono = now
        self._active = False
        self._geom = None
        return True

    def current_target(self, snapshot: HumanoidStateSnapshot | None) -> OnFootTarget | None:
        if not self._active or self._geom is None or snapshot is None or snapshot.pose is None:
            return None
        pose = snapshot.pose
        goal_w = self._geom.staging_world if self._stage == 'staging' else self._geom.cabin_world
        lxyz, _dist, az, _el = project_target_to_player_frame(
            goal_w, pose.world_pos, pose.right, pose.up, pose.forward,
        )
        h_dist = math.hypot(lxyz[0], lxyz[2])
        return OnFootTarget(
            target_id='elevator:entry',
            category='elevator',
            kind='elevator_entry',
            name='Elevator Entry',
            role=('staging' if self._stage == 'staging' else 'cabin'),
            world_pos=goal_w,
            local_xyz=(lxyz[0], 0.0, lxyz[2]),
            distance_m=max(0.1, h_dist),
            azimuth_deg=az,
            elevation_deg=0.0,
            floor_delta_m=0.0,
            has_exact_3d=True,
        )

    def _shift_geometry_to_offset(
        self,
        geom: ElevatorEntryGeometry,
        next_off: float,
        up: tuple[float, float, float],
        *,
        navmesh: Any = None,
    ) -> ElevatorEntryGeometry | None:
        if geom.bank_center_world is None:
            return None
        side_vec = _vnorm(_vcross(up, geom.inward_dir))
        if side_vec is None:
            return None
        new_door = _shift(geom.bank_center_world, side_vec, next_off)
        delta_off = next_off - geom.door_offset_m
        new_staging = _shift(geom.staging_world, side_vec, delta_off)
        if navmesh is not None and getattr(navmesh, 'polys', None) and navmesh.contains_world_point(new_staging, margin_m=6.0):
            from .onfoot_pathfinder import find_nearest_poly

            snapped = find_nearest_poly(navmesh, navmesh.world_to_local(new_staging), max_horiz_m=0.8, max_vert_m=1.5)
            if snapped is not None:
                new_staging = navmesh.local_to_world(snapped[1])
        return ElevatorEntryGeometry(
            lift_world=new_door,
            inward_dir=geom.inward_dir,
            staging_world=new_staging,
            cabin_world=_shift(new_door, geom.inward_dir, 1.1),
            booth_name=geom.booth_name,
            bank_center_world=geom.bank_center_world,
            door_offset_m=next_off,
            fallback_door_offsets_m=geom.fallback_door_offsets_m,
        )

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
    ) -> ElevatorEntryUpdate:
        now = self._clock()
        if snapshot is None or not snapshot.on_foot or snapshot.pose is None:
            return ElevatorEntryUpdate()
        if scanner_beacon_enabled:
            self.cancel()
            return ElevatorEntryUpdate()

        pose = snapshot.pose
        up = _vnorm(pose.up)
        if up is None:
            return ElevatorEntryUpdate()
        if self._armed_zone is not None and snapshot.zone != self._armed_zone:
            self.cancel()
            self._last_pos = pose.world_pos
            return ElevatorEntryUpdate()
        if self._last_pos is not None and _dist_horiz_world(self._last_pos, pose.world_pos, up) >= _SAME_ZONE_TELEPORT_MIN_M:
            self.cancel()
        self._last_pos = pose.world_pos

        if menu_open:
            if active_root in ELEVATOR_ENTRY_UI_ROOTS:
                self.note_lift_menu_open(snapshot, active_root=active_root, navmesh=navmesh, physics_grid=physics_grid)
            return ElevatorEntryUpdate()

        if self._pending_geom is not None:
            if (
                (now - self._armed_mono) > _PENDING_MENU_MAX_S
                or _dist_horiz_world(pose.world_pos, self._pending_geom.lift_world, up) > _CANCEL_WALK_AWAY_M
            ):
                self.cancel()
                return ElevatorEntryUpdate()
            if not foreground:
                return ElevatorEntryUpdate()
            self._geom = self._pending_geom
            self._pending_geom = None
            self._active = True
            self._activated_mono = now
            self._reset_entry_tracking()
            depth, lat = _signed_depth_and_lat(pose.world_pos, self._geom, up)
            self._stage = 'staging' if (depth < _STAGE_A_MAX_DEPTH_M and lat > _STAGE_A_MAX_LAT_M) else 'cabin'
            if self._stage == 'cabin':
                self._stage_b_entered_mono = now
            else:
                self._last_staging_dist_m = _dist_horiz_world(pose.world_pos, self._geom.staging_world, up)
            tgt = self.current_target(snapshot)
            if tgt is None:
                self.cancel()
                return ElevatorEntryUpdate()
            if abs(_wrap_deg(tgt.azimuth_deg)) <= 20.0:
                msg = pick(
                    '엘리베이터 문이 열립니다. 정면입니다. 비콘을 따라 안으로 들어가세요.',
                    'Elevator doors opening. Straight ahead. Follow the beacon inside.',
                    lang=lang,
                )
            else:
                from .onfoot_scanner import format_relative_direction

                dir_txt = format_relative_direction(tgt.azimuth_deg, lang=lang)
                msg = t(
                    '엘리베이터 문이 열립니다. {} 방향입니다. 비콘을 따라 안으로 들어가세요.',
                    'Elevator doors opening. {}. Follow the beacon inside.',
                    dir_txt, lang=lang,
                )
            return ElevatorEntryUpdate(active=True, target=tgt, message=msg)

        if not self._active or self._geom is None:
            return ElevatorEntryUpdate()
        if (
            (now - self._activated_mono) > _ENTRY_TIMEOUT_S
            or _dist_horiz_world(pose.world_pos, self._geom.lift_world, up) > _CANCEL_WALK_AWAY_M
        ):
            self.cancel()
            return ElevatorEntryUpdate()

        depth, lat = _signed_depth_and_lat(pose.world_pos, self._geom, up)
        cabin_dist = _dist_horiz_world(pose.world_pos, self._geom.cabin_world, up)
        entered_bank = False
        if self._geom.bank_center_world is not None:
            b_depth, b_lat = _signed_depth_and_lat_from(
                pose.world_pos, self._geom.bank_center_world, self._geom.inward_dir, up,
            )
            entered_bank = (b_depth >= _BANK_CABIN_ENTERED_DEPTH_M and b_lat <= _BANK_CABIN_ENTERED_LAT_M)
        if (
            (depth >= _CABIN_ENTERED_DEPTH_M and lat <= _CABIN_ENTERED_LAT_M)
            or cabin_dist <= _CABIN_REACHED_DIST_M
            or entered_bank
        ):
            self.cancel()
            return ElevatorEntryUpdate(
                active=False,
                target=None,
                message=pick('엘리베이터 안으로 들어왔습니다.', 'Inside the elevator.', lang=lang),
                play_cue=True,
            )

        # Layer B: automatic pillar-stall shift to alternate doorway in wide Concourse banks
        if self._stage == 'cabin' and self._geom.bank_center_world is not None and self._geom.fallback_door_offsets_m:
            cabin_tgt = self.current_target(snapshot)
            if moving_forward and cabin_tgt is not None and abs(_wrap_deg(cabin_tgt.azimuth_deg)) <= 28.0 and depth < -0.45:
                if self._stall_anchor_pos is None or _dist_horiz_world(pose.world_pos, self._stall_anchor_pos, up) >= _PILLAR_STALL_MAX_PROGRESS_M:
                    self._stall_anchor_pos, self._stall_since_mono = pose.world_pos, now
                elif (now - self._stall_since_mono) >= _PILLAR_STALL_TIME_S:
                    next_off = next((off for off in self._geom.fallback_door_offsets_m if off not in self._tried_fallback_offsets), None)
                    if next_off is not None:
                        old_off = self._geom.door_offset_m
                        self._tried_fallback_offsets.update((old_off, next_off))
                        shifted = self._shift_geometry_to_offset(self._geom, next_off, up, navmesh=navmesh)
                        if shifted is not None:
                            self._geom = shifted
                            self._stall_anchor_pos, self._stall_since_mono = None, -999.0
                            self._staging_slowdown_announced = False
                            n_depth, n_lat = _signed_depth_and_lat(pose.world_pos, self._geom, up)
                            if n_depth < _STAGE_A_MAX_DEPTH_M and n_lat > _STAGE_A_MAX_LAT_M:
                                self._stage, self._last_restage_mono = 'staging', now
                                self._last_staging_dist_m = _dist_horiz_world(pose.world_pos, self._geom.staging_world, up)
                            else:
                                self._stage, self._stage_b_entered_mono = 'cabin', now
                            if next_off == 0.0:
                                msg = pick('기둥에 막혔습니다. 중앙 문으로 안내합니다.', 'Pillar ahead. Shifting to the center doorway.', lang=lang)
                            elif next_off > old_off:
                                msg = pick('기둥에 막혔습니다. 오른쪽 문으로 안내합니다.', 'Pillar ahead. Shifting to the right doorway.', lang=lang)
                            else:
                                msg = pick('기둥에 막혔습니다. 왼쪽 문으로 안내합니다.', 'Pillar ahead. Shifting to the left doorway.', lang=lang)
                            return ElevatorEntryUpdate(active=True, target=self.current_target(snapshot), message=msg, play_slowdown_cue=True)
            else:
                self._stall_anchor_pos, self._stall_since_mono = None, -999.0

        in_grace = (now - self._stage_b_entered_mono) < _STAGE_B_REVERT_GRACE_S
        revert_lat = _STAGE_B_GRACE_REVERT_LAT_M if in_grace else _STAGE_A_REVERT_LAT_M
        if self._stage == 'cabin' and depth < _STAGE_A_MAX_DEPTH_M and lat > revert_lat:
            self._stage = 'staging'
            self._staging_slowdown_announced = False
            self._stall_anchor_pos = None
            self._stall_since_mono = -999.0
            self._last_restage_mono = now
            self._last_staging_dist_m = _dist_horiz_world(pose.world_pos, self._geom.staging_world, up)
            stage_tgt = self.current_target(snapshot)
            if stage_tgt is None:
                self.cancel()
                return ElevatorEntryUpdate()
            from .onfoot_scanner import format_relative_direction

            dir_txt = format_relative_direction(stage_tgt.azimuth_deg, lang=lang)
            return ElevatorEntryUpdate(
                active=True,
                target=stage_tgt,
                message=t(
                    '문 중심에서 벗어났습니다. {} 방향 문 앞으로 다시 맞추세요.',
                    'Off doorway center. Realign {} toward the front of the doors.',
                    dir_txt, lang=lang,
                ),
                play_slowdown_cue=True,
            )

        if self._stage == 'staging' and (lat <= _STAGE_A_MAX_LAT_M or depth >= _STAGE_A_MAX_DEPTH_M):
            self._stage = 'cabin'
            self._stage_b_entered_mono = now
            self._staging_slowdown_announced = False
            self._last_staging_dist_m = None
            self._stall_anchor_pos = None
            self._stall_since_mono = -999.0
            cabin_tgt = self.current_target(snapshot)
            if cabin_tgt is None:
                self.cancel()
                return ElevatorEntryUpdate()
            if abs(_wrap_deg(cabin_tgt.azimuth_deg)) <= 18.0:
                msg = pick(
                    '문 정면입니다. 그대로 안으로 들어가세요.',
                    'In front of the doors. Walk straight inside.',
                    lang=lang,
                )
            else:
                from .onfoot_scanner import format_relative_direction

                dir_txt = format_relative_direction(cabin_tgt.azimuth_deg, lang=lang)
                msg = t(
                    '문 앞입니다. {} 방향으로 돌아서서 들어가세요.',
                    'At the doors. Turn {} and walk inside.',
                    dir_txt, lang=lang,
                )
            return ElevatorEntryUpdate(
                active=True,
                target=cabin_tgt,
                message=msg,
                play_cue=True,
            )

        if self._stage == 'staging':
            stage_tgt = self.current_target(snapshot)
            d_stage = _dist_horiz_world(pose.world_pos, self._geom.staging_world, up)
            prev_d_stage = self._last_staging_dist_m
            self._last_staging_dist_m = d_stage
            if (
                not self._staging_slowdown_announced
                and (now - self._last_restage_mono) >= _SLOWDOWN_POST_RESTAGE_COOLDOWN_S
                and stage_tgt is not None
                and abs(_wrap_deg(stage_tgt.azimuth_deg)) <= 55.0
                and (prev_d_stage is None or d_stage <= prev_d_stage + 0.05)
            ):
                speed = max(0.0, float(getattr(pose, 'speed_m_s', 0.0) or 0.0))
                warn_lat = max(1.80, min(3.60, 1.20 + speed * 0.75))
                if speed >= 0.45 and _STAGE_A_MAX_LAT_M < lat <= warn_lat and d_stage <= warn_lat + 0.9:
                    self._staging_slowdown_announced = True
                    inw = self._geom.inward_dir
                    inw_r = inw[0] * pose.right[0] + inw[1] * pose.right[1] + inw[2] * pose.right[2]
                    inw_f = inw[0] * pose.forward[0] + inw[1] * pose.forward[1] + inw[2] * pose.forward[2]
                    inw_az = math.degrees(math.atan2(inw_r, inw_f))
                    if abs(inw_az) <= 35.0:
                        msg = pick('곧 문 앞, 천천히 진입하세요.', 'Doors ahead, slow down to enter.', lang=lang)
                    elif inw_az > 0.0:
                        msg = pick(
                            '곧 문 앞, 멈추고 오른쪽 돌 준비.',
                            'Doors ahead, slow and turn right.',
                            lang=lang,
                        )
                    else:
                        msg = pick(
                            '곧 문 앞, 멈추고 왼쪽 돌 준비.',
                            'Doors ahead, slow and turn left.',
                            lang=lang,
                        )
                    return ElevatorEntryUpdate(
                        active=True,
                        target=stage_tgt,
                        message=msg,
                        play_slowdown_cue=True,
                    )
            return ElevatorEntryUpdate(active=True, target=stage_tgt)

        return ElevatorEntryUpdate(active=True, target=self.current_target(snapshot))
