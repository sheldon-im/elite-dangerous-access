"""Structured Hangar routing and dynamic obstacle-detour guidance for non-NavMesh zones.

Frontier's Detour v7 ``AINavMeshComponent`` covers AI-populated Concourses and Settlements,
but Hangars have no AI NavMesh. Walking straight from a ship's boarding ring toward the
hangar elevators leads players into parked landing gear/undercarriage struts and into the
solid under-deck wall beneath the elevated elevator platform.

This module provides two complementary, pure-3D, rotation-invariant mechanisms:
1. ``compute_hangar_guidance``: builds a live orthonormal Hangar frame directly from the
   4 Hangar ``TurboLiftDoorButton`` positions + owned ``BoardableVesselComponent`` hull/ring,
   routing around the ship's lateral clearance corridor and up/down the flanking elevator
   staircase whenever the elevator platform is elevated above the hangar floor.
2. ``ObstacleDetourTracker``: remembers recent physical blockages (detected when WASD is held
   with near-zero displacement) and shifts the live 3D chime beacon around the obstacle rather
   than pulling the player back into the same wall/railing/landing-gear strut.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Callable

from elite_access.i18n import pick, t
from native.hubs.humanoid_state.views import HumanoidStateSnapshot, OnFootPlayerPose, OnFootTarget
from native.hubs.humanoid_state.world_reader import project_target_to_player_frame
from .onfoot_guidance import (
    PathGuidance,
    angle_diff_deg as _angle_diff_deg,
    classify_segment_cue as _classify_segment_cue,
    dist3 as _dist3,
    dist_xz as _dist_xz,
    vcross as _vec_cross,
    vdot as _vec_dot,
    vnorm as _vec_norm,
    vsub as _vec_sub,
)
from .onfoot_obstacle_grid import LocalObstacleGrid, compute_pure_pursuit_target

_ELEVATED_LIFT_MIN_Y_M = 1.15
_STAIR_FOOT_BACK_M = 15.5
_STAIR_TOP_BACK_M = 4.5
_HANGAR_WP_REACHED_M = 2.4
_HANGAR_AISLE_REACHED_M = 4.5
_HANGAR_WP_REACHED_VERT_M = 1.35
_HANGAR_SIDE_FLIP_HYSTERESIS_M = 6.0
_HANGAR_CLOSE_ENTER_M = 20.0
_HANGAR_CLOSE_EXIT_M = 28.0
_SHIP_ENTRY_OFFSET_M = 7.5


def _vec_len(v: tuple[float, float, float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _is_finite_vec3(v: tuple[float, float, float] | None) -> bool:
    return v is not None and len(v) == 3 and all(math.isfinite(c) for c in v)


@dataclass(frozen=True)
class HangarFrame:
    """Rotation-invariant Hangar coordinate frame derived strictly from live 3D entities."""

    origin_world: tuple[float, float, float]  # floor anchor (ring or ship-projected deck center)
    right: tuple[float, float, float]         # along the 4-door lift bank
    up: tuple[float, float, float]            # hangar deck vertical up
    forward: tuple[float, float, float]       # from ship/pad toward elevator bank
    lift_center_local: tuple[float, float, float]
    lift_bank_half_width_m: float
    lift_elev_m: float
    ship_hull_local: tuple[float, float, float] | None
    ring_local: tuple[float, float, float] | None

    def world_to_hangar(self, w: tuple[float, float, float]) -> tuple[float, float, float]:
        d = _vec_sub(w, self.origin_world)
        return (_vec_dot(d, self.right), _vec_dot(d, self.up), _vec_dot(d, self.forward))

    def hangar_to_world(self, h: tuple[float, float, float]) -> tuple[float, float, float]:
        ox, oy, oz = self.origin_world
        r, u, f = self.right, self.up, self.forward
        return (
            ox + h[0] * r[0] + h[1] * u[0] + h[2] * f[0],
            oy + h[0] * r[1] + h[1] * u[1] + h[2] * f[1],
            oz + h[0] * r[2] + h[1] * u[2] + h[2] * f[2],
        )


def build_hangar_frame(snapshot: HumanoidStateSnapshot | None) -> HangarFrame | None:
    """Construct live ``HangarFrame`` from Hangar lifts, player up-axis, and owned ship."""
    if snapshot is None or snapshot.zone != 'hangar' or snapshot.pose is None:
        return None
    lifts = [
        t for t in snapshot.targets
        if t.category == 'elevator' and t.kind == 'hangar_turbolift' and t.world_pos is not None
    ]
    if not lifts:
        return None

    if not _is_finite_vec3(snapshot.pose.world_pos) or not _is_finite_vec3(snapshot.pose.up):
        return None

    up = _vec_norm(snapshot.pose.up)
    if up is None:
        return None

    lift_pts = [t.world_pos for t in lifts if t.world_pos is not None]
    if any(not _is_finite_vec3(p) for p in lift_pts):
        return None
    lc = (
        sum(p[0] for p in lift_pts) / len(lift_pts),
        sum(p[1] for p in lift_pts) / len(lift_pts),
        sum(p[2] for p in lift_pts) / len(lift_pts),
    )

    ship_tgts = [t for t in snapshot.targets if t.category == 'ship' and t.world_pos is not None]
    ring_world = next((t.world_pos for t in ship_tgts if t.kind == 'ship_boarding'), None)
    if ring_world is not None and not _is_finite_vec3(ring_world):
        return None
    hull_world = snapshot.own_ship_hull_pos
    if hull_world is not None and not _is_finite_vec3(hull_world):
        return None
    if hull_world is None and ship_tgts:
        hull_world = ship_tgts[0].world_pos
        if not _is_finite_vec3(hull_world):
            return None

    # Choose horizontal deck floor reference (boarding ring sits right at floor level Y=0)
    floor_ref = ring_world if ring_world is not None else snapshot.pose.world_pos
    # Horizontal anchor X/Z aligns with the centerline connecting ship (or ring) to lift bank
    anchor_xz = ring_world or hull_world or snapshot.pose.world_pos
    # Project anchor_xz vertically onto floor_ref's deck height
    dy_anchor = _vec_dot(_vec_sub(floor_ref, anchor_xz), up)
    origin = (
        anchor_xz[0] + up[0] * dy_anchor,
        anchor_xz[1] + up[1] * dy_anchor,
        anchor_xz[2] + up[2] * dy_anchor,
    )

    # Derive forward axis pointing from origin -> lift_center (projected perpendicular to up)
    to_lift = _vec_sub(lc, origin)
    to_lift_up = _vec_dot(to_lift, up)
    fwd_raw = (
        to_lift[0] - up[0] * to_lift_up,
        to_lift[1] - up[1] * to_lift_up,
        to_lift[2] - up[2] * to_lift_up,
    )
    fwd = _vec_norm(fwd_raw)

    # Refine right axis directly from outermost lift pair when >= 2 lifts exist
    right: tuple[float, float, float] | None = None
    if len(lift_pts) >= 2:
        best_pair: tuple[float, tuple[float, float, float], tuple[float, float, float]] | None = None
        for i in range(len(lift_pts)):
            for j in range(i + 1, len(lift_pts)):
                d = _dist3(lift_pts[i], lift_pts[j])
                if best_pair is None or d > best_pair[0]:
                    best_pair = (d, lift_pts[i], lift_pts[j])
        if best_pair is not None and best_pair[0] >= 2.0:
            span = _vec_sub(best_pair[2], best_pair[1])
            s_up = _vec_dot(span, up)
            span_h = (span[0] - up[0] * s_up, span[1] - up[1] * s_up, span[2] - up[2] * s_up)
            right = _vec_norm(span_h)

    if right is not None and fwd is not None:
        # Enforce Cobra left-handed orthonormal frame (right x up = fwd, up x fwd = right)
        perp_fwd = _vec_norm(_vec_cross(right, up))
        if perp_fwd is not None:
            if _vec_dot(perp_fwd, fwd) < 0.0:
                right = (-right[0], -right[1], -right[2])
                perp_fwd = (-perp_fwd[0], -perp_fwd[1], -perp_fwd[2])
            fwd = perp_fwd
    elif fwd is not None:
        right = _vec_norm(_vec_cross(up, fwd))
    elif right is not None:
        fwd = _vec_norm(_vec_cross(right, up))

    if right is None or fwd is None:
        return None

    # Center origin laterally onto lift bank symmetry line so lift_center_local.x == 0
    lc_dx = _vec_dot(_vec_sub(lc, origin), right)
    origin = (
        origin[0] + right[0] * lc_dx,
        origin[1] + right[1] * lc_dx,
        origin[2] + right[2] * lc_dx,
    )

    def _to_h(w: tuple[float, float, float]) -> tuple[float, float, float]:
        d = _vec_sub(w, origin)
        return (_vec_dot(d, right), _vec_dot(d, up), _vec_dot(d, fwd))

    lc_h = _to_h(lc)
    bank_hw = max((abs(_to_h(p)[0]) for p in lift_pts), default=4.0)
    hull_h = _to_h(hull_world) if hull_world is not None else None
    ring_h = _to_h(ring_world) if ring_world is not None else None
    if (
        not _is_finite_vec3(origin)
        or not _is_finite_vec3(right)
        or not _is_finite_vec3(fwd)
        or not _is_finite_vec3(lc_h)
        or not math.isfinite(bank_hw)
    ):
        return None

    return HangarFrame(
        origin_world=origin,
        right=right,
        up=up,
        forward=fwd,
        lift_center_local=lc_h,
        lift_bank_half_width_m=bank_hw,
        lift_elev_m=lc_h[1],
        ship_hull_local=hull_h,
        ring_local=ring_h,
    )


def _segment_intersects_disk_xz(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    center: tuple[float, float, float],
    radius: float,
) -> bool:
    """Return True if XZ segment ``a..b`` passes within ``radius`` of ``center``."""
    abx = b[0] - a[0]
    abz = b[2] - a[2]
    denom = abx * abx + abz * abz
    if denom <= 1e-6:
        return math.hypot(a[0] - center[0], a[2] - center[2]) < radius
    u = ((center[0] - a[0]) * abx + (center[2] - a[2]) * abz) / denom
    u = max(0.0, min(1.0, u))
    cx = a[0] + abx * u
    cz = a[2] + abz * u
    return math.hypot(cx - center[0], cz - center[2]) < radius


def _estimate_ship_clearance_box(frame: HangarFrame) -> tuple[float, float, float, float] | None:
    """Estimate conservative XZ obstacle box ``(cx, cz, half_w, half_l)`` around the parked ship hull."""
    if frame.ship_hull_local is None:
        return None
    hx, hy, hz = frame.ship_hull_local
    hangar_depth = max(35.0, abs(frame.lift_center_local[2]))
    # Scale clearance across Small (~60m depth), Medium (~120m), and Large (~165m) pads so the
    # perimeter aisle clears wide hulls & rear landing skids while staying inside the hangar bay.
    est_half_w = max(11.5, min(32.0, max(hy * 3.3, hangar_depth * 0.20)))
    est_half_l = max(15.0, min(42.0, max(hy * 5.2, hangar_depth * 0.32)))
    return (hx, hz, est_half_w, est_half_l)


def _build_guidance_from_world_waypoints(
    pose: OnFootPlayerPose,
    target: OnFootTarget,
    waypoints_world: list[tuple[float, float, float]],
    *,
    route_mode: str,
    frame_up: tuple[float, float, float] | None = None,
    corridor_world: list[tuple[float, float, float]] | None = None,
    lookahead_m: float = 6.0,
    segment_ok_fn: Callable[[tuple[float, float, float], tuple[float, float, float]], bool] | None = None,
) -> PathGuidance:
    """Build ``PathGuidance`` with Pure Pursuit corridor lookahead over ``waypoints_world``."""
    up = frame_up or pose.up
    rem_world = tuple(waypoints_world)
    active_world = rem_world[0]
    following_world = rem_world[1] if len(rem_world) >= 2 else None

    # Compute 2D ballistic visibility wedge + Chebyshev Center over remaining waypoints
    from .onfoot_nav_solution import is_route_sign_inverted
    from .onfoot_wedge import compute_visibility_wedge_polyline

    wedge = compute_visibility_wedge_polyline(
        pose.world_pos, pose, rem_world, up_vec=up, segment_ok_fn=segment_ok_fn,
    )
    steer_world = wedge.aim_world
    total_dist = _dist3(pose.world_pos, active_world) + sum(
        _dist3(rem_world[i], rem_world[i + 1]) for i in range(len(rem_world) - 1)
    )
    wp_local_xyz, wp_dist, wp_az, wp_el = project_target_to_player_frame(
        steer_world, pose.world_pos, pose.right, pose.up, pose.forward,
    )
    inter_cnt = max(0, len(rem_world) - 1)
    p_rel = (0.0, 0.0, 0.0)
    a_d = _vec_sub(active_world, pose.world_pos)
    a_y = _vec_dot(a_d, up)
    a_rel = (0.0, a_y, math.sqrt(max(0.0, _vec_dot(a_d, a_d) - a_y * a_y)))
    f_rel: tuple[float, float, float] | None = None
    if following_world is not None:
        f_d = _vec_sub(following_world, pose.world_pos)
        f_y = _vec_dot(f_d, up)
        f_rel = (0.0, f_y, math.sqrt(max(0.0, _vec_dot(f_d, f_d) - f_y * f_y)))
    cue = _classify_segment_cue(p_rel, a_rel, f_rel, wp_az, target.azimuth_deg, inter_cnt > 0)
    is_detour = bool(
        inter_cnt > 0
        or cue in ('stairs_up', 'stairs_down')
        or abs(_angle_diff_deg(wp_az, target.azimuth_deg)) >= 18.0
        or is_route_sign_inverted(wp_az, target.azimuth_deg)
    )
    beacon_dist = wp_dist if inter_cnt > 0 else total_dist
    steer_target = OnFootTarget(
        target_id=target.target_id, category=target.category, kind=target.kind,
        name=target.name, role=target.role, world_pos=steer_world, local_xyz=wp_local_xyz,
        distance_m=max(0.1, beacon_dist), azimuth_deg=wp_az, elevation_deg=wp_el,
        floor_delta_m=wp_local_xyz[1], vendor_type=target.vendor_type,
        entity_addr=target.entity_addr, has_exact_3d=True,
    )
    return PathGuidance(
        using_navmesh=False, steer_target=steer_target, waypoints_world=rem_world,
        total_path_distance_m=total_dist, next_waypoint_distance_m=wp_dist,
        next_waypoint_azimuth_deg=wp_az, intermediate_waypoint_count=inter_cnt,
        segment_cue=cue, is_detour=is_detour, route_mode=route_mode,
        wedge_min_az_deg=wedge.wedge_min_az_deg,
        wedge_max_az_deg=wedge.wedge_max_az_deg,
        wedge_half_width_deg=wedge.wedge_half_width_deg,
    )


def compute_hangar_guidance(
    snapshot: HumanoidStateSnapshot | None,
    target: OnFootTarget | None,
    *,
    preferred_side: float | None = None,
    side_memory: dict[str, float] | None = None,
) -> PathGuidance | None:
    """Compute monotonic, obstacle- and staircase-aware Hangar waypoints when Detour NavMesh is absent."""
    if snapshot is None or snapshot.zone != 'hangar' or snapshot.pose is None:
        return None
    if target is None or target.world_pos is None or not target.has_exact_3d:
        return None

    frame = build_hangar_frame(snapshot)
    if frame is None:
        return None

    pose = snapshot.pose
    p_h = frame.world_to_hangar(pose.world_pos)
    t_h = frame.world_to_hangar(target.world_pos)

    lift_z = frame.lift_center_local[2]
    lift_y = frame.lift_elev_m
    elevated_lifts = lift_y >= _ELEVATED_LIFT_MIN_Y_M
    stair_x_mag = max(4.8, frame.lift_bank_half_width_m)
    stair_foot_z = lift_z - _STAIR_FOOT_BACK_M
    stair_top_z = lift_z - _STAIR_TOP_BACK_M

    def _choose_stable_side(ref_x: float, center_x: float, fallback: float) -> float:
        saved = side_memory.get(target.target_id) if side_memory is not None else preferred_side
        if saved in (-1.0, 1.0):
            # Hold committed side unless the player clearly walked >= 6m past center onto the opposite side
            if (ref_x - center_x) * (-saved) >= _HANGAR_SIDE_FLIP_HYSTERESIS_M:
                chosen = -saved
            else:
                chosen = saved
        elif abs(ref_x - center_x) >= 1.5:
            chosen = 1.0 if ref_x >= center_x else -1.0
        else:
            chosen = 1.0 if fallback >= 0.0 else -1.0
        if side_memory is not None:
            side_memory[target.target_id] = chosen
        return chosen

    side_pref = 1.0
    if abs(t_h[0]) >= 1.0:
        side_pref = 1.0 if t_h[0] >= 0.0 else -1.0
    elif abs(p_h[0]) >= 1.5:
        side_pref = 1.0 if p_h[0] >= 0.0 else -1.0

    # Each entry: (hangar_xyz, reach_radius_m)
    wps_h: list[tuple[tuple[float, float, float], float]] = []

    going_to_lift = (target.category == 'elevator' and target.kind == 'hangar_turbolift')
    going_to_ship = (target.category == 'ship')

    ship_box = _estimate_ship_clearance_box(frame)
    player_on_deck = (p_h[1] >= lift_y - 0.65)
    player_below_deck = not player_on_deck

    if going_to_lift:
        stair_x = side_pref * stair_x_mag
        if ship_box is not None and player_below_deck:
            scx, scz, shw, shl = ship_box
            exit_z = min(stair_foot_z - 4.0, scz + shl + 4.0)
            if p_h[2] < exit_z - 2.5 and _segment_intersects_disk_xz(
                p_h, (stair_x, 0.0, stair_foot_z), (scx, 0.0, scz), min(shw, shl) * 0.85,
            ):
                clear_side = _choose_stable_side(p_h[0], scx, side_pref)
                aisle_x = scx + clear_side * (shw + 3.5)
                in_outer_aisle = abs(p_h[0] - scx) >= abs(aisle_x - scx) - 3.5
                # Monotonic forward-or-lateral step out from under ship (never backward!)
                if not in_outer_aisle and p_h[2] < exit_z - 5.0:
                    entry_z = max(p_h[2], min(p_h[2] + 3.0, exit_z - 5.0))
                    wps_h.append(((aisle_x, 0.0, entry_z), _HANGAR_AISLE_REACHED_M))
                if p_h[2] < exit_z - 3.0:
                    wps_h.append(((aisle_x, 0.0, exit_z), _HANGAR_AISLE_REACHED_M))
                stair_x = clear_side * stair_x_mag

        if elevated_lifts and player_below_deck:
            already_on_stairs = (
                abs(p_h[0] - stair_x) <= 2.3
                and stair_foot_z - 1.5 <= p_h[2] <= stair_top_z + 1.0
            )
            if not already_on_stairs:
                wps_h.append(((stair_x, 0.0, stair_foot_z), _HANGAR_WP_REACHED_M))
            wps_h.append(((stair_x, lift_y, stair_top_z), _HANGAR_WP_REACHED_M))

        wps_h.append((t_h, _HANGAR_WP_REACHED_M))

    elif going_to_ship:
        stair_x = _choose_stable_side(p_h[0], 0.0, 1.0) * stair_x_mag if player_on_deck else (1.0 if p_h[0] >= 0.0 else -1.0) * stair_x_mag
        if elevated_lifts and player_on_deck:
            if p_h[2] > stair_top_z + 1.0 or abs(p_h[0] - stair_x) > 2.3:
                wps_h.append(((stair_x, lift_y, stair_top_z), _HANGAR_WP_REACHED_M))
            wps_h.append(((stair_x, 0.0, stair_foot_z), _HANGAR_WP_REACHED_M))

        # Universal outward boarding-ring entry axis (ship-agnostic: hull -> ring outward vector,
        # falling back to engine ring_ent.forward only when ring sits directly under hull center).
        outward_h: tuple[float, float, float] | None = None
        if ship_box is not None:
            odx, odz = t_h[0] - ship_box[0], t_h[2] - ship_box[1]
            omag = math.hypot(odx, odz)
            if omag >= 2.0:
                outward_h = (odx / omag, 0.0, odz / omag)
        if outward_h is None and snapshot.own_ship_ring_fwd is not None:
            rf = snapshot.own_ship_ring_fwd
            rdx, rdz = _vec_dot(rf, frame.right), _vec_dot(rf, frame.forward)
            rmag = math.hypot(rdx, rdz)
            if rmag >= 0.25:
                outward_h = (rdx / rmag, 0.0, rdz / rmag)
        entry_h = (
            (t_h[0] + outward_h[0] * _SHIP_ENTRY_OFFSET_M, 0.0, t_h[2] + outward_h[2] * _SHIP_ENTRY_OFFSET_M)
            if outward_h is not None
            else None
        )
        aisle_lo_z = min(t_h[2], entry_h[2]) if entry_h is not None else t_h[2]

        if ship_box is not None:
            scx, scz, shw, shl = ship_box
            start_deck_pt = wps_h[-1][0] if wps_h else p_h
            aisle_hi_z = min(stair_foot_z - 4.0, scz + shl + 4.0)
            close_key = f'_close:{target.target_id}'
            was_close = bool(side_memory is not None and side_memory.get(close_key) == 1.0)
            close_lim = _HANGAR_CLOSE_EXIT_M if was_close else _HANGAR_CLOSE_ENTER_M
            close_z_lim = (scz + 10.0) if was_close else (scz + 4.0)
            close_front_approach = (
                not wps_h
                and _dist_xz(start_deck_pt, t_h) <= close_lim
                and start_deck_pt[2] <= close_z_lim
            )
            if side_memory is not None:
                if close_front_approach:
                    side_memory[close_key] = 1.0
                elif was_close:
                    side_memory.pop(close_key, None)
            approach_goal = entry_h if (entry_h is not None and not close_front_approach) else t_h
            if (
                not close_front_approach
                and start_deck_pt[2] > aisle_lo_z + 6.0
                and t_h[2] < scz - 2.0
                and _segment_intersects_disk_xz(start_deck_pt, approach_goal, (scx, 0.0, scz), min(shw, shl) * 0.85)
            ):
                clear_side = _choose_stable_side(start_deck_pt[0], scx, 1.0)
                aisle_x = scx + clear_side * (shw + 3.5)
                in_outer_aisle = abs(start_deck_pt[0] - scx) >= abs(aisle_x - scx) - 3.5
                if start_deck_pt[2] > aisle_hi_z + 3.0:
                    wps_h.append(((aisle_x, 0.0, aisle_hi_z), _HANGAR_AISLE_REACHED_M))
                    wps_h.append(((aisle_x, 0.0, aisle_lo_z), _HANGAR_AISLE_REACHED_M))
                else:
                    if not in_outer_aisle:
                        step_out_z = max(aisle_lo_z, start_deck_pt[2] - 4.0)
                        wps_h.append(((aisle_x, 0.0, step_out_z), _HANGAR_AISLE_REACHED_M))
                        if step_out_z > aisle_lo_z + 5.0:
                            wps_h.append(((aisle_x, 0.0, aisle_lo_z), _HANGAR_AISLE_REACHED_M))
                    else:
                        wps_h.append(((aisle_x, 0.0, aisle_lo_z), _HANGAR_AISLE_REACHED_M))
                if entry_h is not None and _dist_xz((aisle_x, 0.0, aisle_lo_z), entry_h) >= 4.0:
                    wps_h.append((entry_h, _HANGAR_WP_REACHED_M))
            elif (
                not close_front_approach
                and entry_h is not None
                and _dist_xz(start_deck_pt, t_h) > 10.0
                and _dist_xz(start_deck_pt, entry_h) < _dist_xz(start_deck_pt, t_h)
            ):
                wps_h.append((entry_h, _HANGAR_WP_REACHED_M))

        wps_h.append((t_h, _HANGAR_WP_REACHED_M))
    else:
        return None

    # Drop leading waypoints already reached (always keep final destination)
    start_idx = 0
    while start_idx < len(wps_h) - 1:
        cand, reach_r = wps_h[start_idx]
        if _dist_xz(p_h, cand) <= reach_r and abs(p_h[1] - cand[1]) <= _HANGAR_WP_REACHED_VERT_M:
            start_idx += 1
        else:
            break

    rem_h = [p for p, _r in wps_h[start_idx:]]
    if len(rem_h) <= 1 and not elevated_lifts:
        return None
    rem_world = [frame.hangar_to_world(p) for p in rem_h]
    rem_world[-1] = target.world_pos

    # Build a fixed corridor centerline polyline for Pure Pursuit lookahead so slight lateral drift
    # along a long Hangar side aisle or staircase smoothly pulls back to the corridor centerline!
    corridor_h: list[tuple[float, float, float]] | None = None
    lookahead_m = 4.5
    if start_idx > 0:
        corridor_h = [wps_h[start_idx - 1][0], *rem_h]
    elif going_to_lift and elevated_lifts and player_below_deck and len(rem_h) >= 2:
        if abs(rem_h[0][1] - lift_y) <= 0.35 and abs(rem_h[0][2] - stair_top_z) <= 1.0:
            corridor_h = [(rem_h[0][0], 0.0, stair_foot_z), *rem_h]
            lookahead_m = 3.0
    elif going_to_ship and ship_box is not None and len(rem_h) >= 2:
        scx, scz, shw, shl = ship_box
        aisle_hi_z = min(stair_foot_z - 4.0, scz + shl + 4.0)
        if abs(rem_h[0][0] - scx) >= shw and abs(rem_h[0][2] - aisle_lo_z) <= 1.5 and p_h[2] > aisle_lo_z + 3.0:
            corridor_h = [(rem_h[0][0], 0.0, max(aisle_hi_z, p_h[2])), *rem_h]
            lookahead_m = 4.8

    corridor_world = [frame.hangar_to_world(p) for p in corridor_h] if corridor_h else None
    if corridor_world:
        corridor_world[-1] = target.world_pos

    return _build_guidance_from_world_waypoints(
        pose, target, rem_world, route_mode='hangar',
        frame_up=frame.up, corridor_world=corridor_world, lookahead_m=lookahead_m,
    )


class ObstacleDetourTracker:
    """Persistent per-zone 2D obstacle-grid A* router + Hangar side hysteresis manager."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self.grid = LocalObstacleGrid(clock=self._clock)
        self.hangar_side_memory: dict[str, float] = {}
        self._last_detour_wp: tuple[float, float, float] | None = None
        self._last_side: int = 1
        self._propnpc_bypass_side: int = 0

    def reset(self) -> None:
        self.grid.reset()
        self.hangar_side_memory.clear()
        self._last_detour_wp = None
        self._propnpc_bypass_side = 0

    @property
    def active_waypoint(self) -> tuple[float, float, float] | None:
        return self._last_detour_wp

    @property
    def obstacle_count(self) -> int:
        return self.grid.obstacle_count

    def _trim_reached_waypoints(
        self,
        planned: list[tuple[float, float, float]],
        pose: OnFootPlayerPose,
        goal_w: tuple[float, float, float],
    ) -> None:
        while len(planned) > 1:
            d_lead = _dist3(pose.world_pos, planned[0])
            if d_lead <= 0.65 or (
                d_lead <= 1.6
                and self.grid.segment_clear_of_obstacles(pose.world_pos, planned[1], pose=pose, goal_world=goal_w)
            ):
                planned.pop(0)
                continue
            break

    def record_block(
        self,
        pose: OnFootPlayerPose | None,
        target: OnFootTarget | None,
        *,
        zone: str = '',
        steer_target: OnFootTarget | None = None,
        preferred_side: int | None = None,
        move_vec_local: tuple[float, float] = (0.0, 1.0),
    ) -> tuple[str, float] | None:
        """Persistently record a blocked spot in ``LocalObstacleGrid`` and replan around it via A*."""
        if pose is None or target is None or target.world_pos is None:
            return None
        obs = self.grid.record_blockage(pose, zone=zone, move_vec_local=move_vec_local)
        goal_w = (
            steer_target.world_pos
            if (steer_target is not None and steer_target.world_pos is not None)
            else target.world_pos
        )
        planned = self.grid.plan_around_obstacles(pose, goal_w, zone=zone)
        if not planned and goal_w != target.world_pos:
            planned = self.grid.plan_around_obstacles(pose, target.world_pos, zone=zone)

        if planned:
            self._trim_reached_waypoints(planned, pose, goal_w)
            wp0 = planned[0]
            self._last_detour_wp = wp0
            _lxyz, _d, az, _el = project_target_to_player_frame(
                wp0, pose.world_pos, pose.right, pose.up, pose.forward,
            )
            side = 1 if az >= 0.0 else -1
            self._last_side = side
            if abs(az) >= 105.0 or obs.hit_count >= 2:
                return ('detour_back_right' if side > 0 else 'detour_back_left', az)
            return ('detour_right' if side > 0 else 'detour_left', az)

        # No valid A* detour exists: never invent a phantom waypoint or false detour voice cue
        self._last_detour_wp = None
        ref_tgt = steer_target if steer_target is not None else target
        steer_az = _angle_diff_deg(ref_tgt.azimuth_deg, 0.0)
        if abs(steer_az) >= 22.0:
            return ('turn', steer_az)
        return ('sidestep_either', 0.0)

    def apply_to_guidance(
        self,
        guidance: PathGuidance | None,
        pose: OnFootPlayerPose | None,
        target: OnFootTarget | None,
        *,
        zone: str = '',
        navmesh: object = None,
        dynamic_obstacles: tuple[tuple[float, float, float, float], ...] = (),
    ) -> PathGuidance | None:
        """Reroute unstructured routes via scoped 2D A*, and NavMesh routes via structured PropNPC avoidance."""
        is_navmesh = bool(guidance is not None and guidance.using_navmesh)
        self.grid.sync_zone(zone, navmesh_active=is_navmesh)
        if pose is None or target is None or target.world_pos is None:
            return guidance
        if is_navmesh:
            self._last_detour_wp = None
            if navmesh is not None and dynamic_obstacles:
                from .onfoot_pathfinder import reroute_navmesh_around_propnpc

                rerouted = reroute_navmesh_around_propnpc(
                    navmesh, pose, target, guidance, dynamic_obstacles, preferred_side=self._propnpc_bypass_side,
                )
                if rerouted is not guidance and rerouted.waypoints_world and guidance.waypoints_world:
                    p_loc = navmesh.world_to_local(pose.world_pos)
                    a_loc = navmesh.world_to_local(guidance.waypoints_world[0])
                    b_loc = navmesh.world_to_local(rerouted.waypoints_world[0])
                    dx, dz = a_loc[0] - p_loc[0], a_loc[2] - p_loc[2]
                    mag = math.hypot(dx, dz)
                    if mag > 1e-4:
                        lat_v = (b_loc[0] - p_loc[0]) * (-dz / mag) + (b_loc[2] - p_loc[2]) * (dx / mag)
                        if abs(lat_v) > 0.1:
                            self._propnpc_bypass_side = 1 if lat_v > 0.0 else -1
                else:
                    self._propnpc_bypass_side = 0
                return rerouted
            self._propnpc_bypass_side = 0
            return guidance
        extra_obs = tuple(
            ((ox, oy, oz), max(0.35, float(rad)) + 0.42)
            for ox, oy, oz, rad in dynamic_obstacles
            if math.isfinite(ox) and math.isfinite(oy) and math.isfinite(oz) and math.isfinite(rad)
            and _dist3((ox, oy, oz), target.world_pos) >= 1.25
        )
        if self.grid.obstacle_count == 0 and not extra_obs:
            self._last_detour_wp = None
            return guidance

        tail = (
            list(guidance.waypoints_world)
            if (guidance is not None and guidance.waypoints_world)
            else [target.world_pos]
        )
        if not tail:
            tail = [target.world_pos]

        first_goal = tail[0]
        planned = self.grid.plan_around_obstacles(pose, first_goal, zone=zone, extra_obstacles=extra_obs)
        if not planned:
            self._last_detour_wp = None
            return guidance

        self._trim_reached_waypoints(planned, pose, first_goal)
        self._last_detour_wp = planned[0]
        full_wps = list(planned) + tail[1:]
        corridor = [pose.world_pos, *full_wps]
        detour_la = max(2.5, min(4.0, _dist3(pose.world_pos, first_goal) * 0.45))
        return _build_guidance_from_world_waypoints(
            pose, target, full_wps, route_mode='detour', frame_up=pose.up,
            corridor_world=corridor, lookahead_m=detour_la,
            segment_ok_fn=lambda a, b: self.grid.segment_clear_of_obstacles(
                a, b, pose=pose, goal_world=first_goal, extra_obstacles=extra_obs,
            ),
        )


def format_path_cue_text(cue: str, *, lang: str | None = None) -> str:
    """Return concise bilingual player-facing path cue phrase."""
    table: dict[str, tuple[str, str]] = {
        'stairs_up': ('계단 위로', 'up stairs'),
        'stairs_down': ('계단 아래로', 'down stairs'),
        'turn_left': ('왼쪽 코너 경유', 'via left corner'),
        'turn_right': ('오른쪽 코너 경유', 'via right corner'),
        'around_corner': ('우회 경로', 'follow path'),
        'straight': ('', ''),
    }
    ko, en = table.get(cue, ('', ''))
    return pick(ko, en, lang=lang) if ko else ''


def format_path_announcement_suffix(
    guidance: PathGuidance | None,
    *,
    lang: str | None = None,
    force: bool = False,
) -> str:
    """Format concise path-guided direction/distance suffix for ``Home`` / beacon start speech."""
    if guidance is None or not guidance.using_structured_route or (not guidance.is_detour and not force):
        return ''
    from .onfoot_scanner import format_distance_m, format_relative_direction

    parts: list[str] = [
        t('경로 {}', 'path {}', format_distance_m(guidance.total_path_distance_m, lang=lang), lang=lang),
        t(
            '진행 방향 {}',
            'go {}',
            format_relative_direction(guidance.next_waypoint_azimuth_deg, lang=lang),
            lang=lang,
        ),
    ]
    cue_txt = format_path_cue_text(guidance.segment_cue, lang=lang)
    if cue_txt:
        parts.append(cue_txt)
    return ', '.join(parts)


def compute_stuck_escape_guidance(
    graph,
    pose: OnFootPlayerPose | None,
    steer_target: OnFootTarget | None = None,
) -> tuple[str, float] | None:
    """Suggest an actionable escape move when blocked while walking."""
    if pose is None:
        return None
    if steer_target is not None:
        az = _angle_diff_deg(steer_target.azimuth_deg, 0.0)
        if abs(az) >= 22.0:
            return ('turn', az)

    if graph is not None and graph.polys and graph.contains_world_point(pose.world_pos, margin_m=8.0):
        from .onfoot_pathfinder import find_nearest_poly

        p_loc = graph.world_to_local(pose.world_pos)
        s_near = find_nearest_poly(graph, p_loc, max_horiz_m=5.0, max_vert_m=2.5)
        if s_near is not None:
            comp = graph.poly_component.get(s_near[0])
            goal_loc = (
                graph.world_to_local(steer_target.world_pos)
                if (steer_target is not None and steer_target.world_pos is not None)
                else None
            )
            probes: tuple[tuple[str, float, float, float], ...] = (
                ('step_left', -2.0, 0.4, -90.0),
                ('step_right', 2.0, 0.4, 90.0),
                ('step_left', -1.8, 1.2, -55.0),
                ('step_right', 1.8, 1.2, 55.0),
                ('step_back_left', -1.6, -1.4, -135.0),
                ('step_back_right', 1.6, -1.4, 135.0),
                ('step_back', 0.0, -1.8, 180.0),
            )
            best: tuple[float, str, float] | None = None
            px, py, pz = pose.world_pos
            rx, ry, rz = pose.right
            fx, fy, fz = pose.forward
            for action, lx, lz, deg in probes:
                cand_w = (px + lx * rx + lz * fx, py + lx * ry + lz * fy, pz + lx * rz + lz * fz)
                cand_l = graph.world_to_local(cand_w)
                hit = find_nearest_poly(graph, cand_l, max_horiz_m=0.35, max_vert_m=1.2, required_component=comp)
                if hit is None:
                    continue
                hit_key, hit_pt = hit
                poly = graph.polys[hit_key]
                wall_edges = max(0, len(poly.verts) - len(poly.neighbors))
                score = wall_edges * 1.2 + _dist_xz(cand_l, hit_pt) * 4.0
                if action in ('step_back_left', 'step_back_right'):
                    score += 1.5
                elif action == 'step_back':
                    score += 2.5
                if goal_loc is not None:
                    score += _dist_xz(hit_pt, goal_loc) * 0.35
                if best is None or score < best[0]:
                    best = (score, action, deg)
            if best is not None:
                return (best[1], best[2])

    if steer_target is not None:
        az = _angle_diff_deg(steer_target.azimuth_deg, 0.0)
        if abs(az) >= 15.0:
            return ('turn', az)
        return ('sidestep_either', 0.0)
    return None
