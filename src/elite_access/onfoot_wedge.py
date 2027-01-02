"""2D ballistic visibility wedge, Chebyshev Center, walk-hold hysteresis, and half-space advance.

Replaces single-point Pure Pursuit carrot chasing with a safe angular cone computed from
read-only NavMesh / PhysicsGrid / Hangar geometry so players align once inside the Chebyshev
Center of a corridor and hold W straight down the centerline with minimal corrective steering.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable

from native.hubs.humanoid_state.navmesh_reader import NavMeshGraph
from native.hubs.humanoid_state.views import OnFootPlayerPose
from native.hubs.humanoid_state.world_reader import project_target_to_player_frame

_WAYPOINT_REACHED_HORIZ_M = 1.45
_WAYPOINT_REACHED_STRICT_M = 0.65
_WAYPOINT_REACHED_VERT_M = 1.15
_STAIR_FLOOR_FILTER_M = 1.20
_HALFSPACE_PASS_MARGIN_M = 0.55
_HALFSPACE_MAX_PERP_M = 2.80
_MIN_LEG_DIST_M = 1.20
_MAX_LEG_DIST_M = 32.0
_DEFAULT_MAX_HALF_DEG = 35.0
_DEFAULT_STEP_DEG = 1.5
_MAX_RAYS_PER_SIDE = 24
_DEFAULT_SAFETY_RADIUS_M = 0.52


def _wrap_deg(deg: float) -> float:
    val = float(deg)
    if -180.0 < val <= 180.0:
        return val
    return ((val + 180.0) % 360.0) - 180.0


def _dist_xz(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.hypot(b[0] - a[0], b[2] - a[2])


def _dist3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2 + (b[2] - a[2]) ** 2)


def _vnorm(v: tuple[float, float, float]) -> tuple[float, float, float] | None:
    m = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return (v[0] / m, v[1] / m, v[2] / m) if m >= 1e-5 else None


def _vcross(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vdot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _rotate_xz(dx: float, dz: float, angle_deg: float) -> tuple[float, float]:
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    # Right-handed rotation in XZ matching azimuth sign convention (sin(+deg) turns toward +right).
    return (dx * ca + dz * sa, -dx * sa + dz * ca)


@dataclass(frozen=True)
class WedgeGuidanceResult:
    """Computed 2D ballistic visibility wedge and Chebyshev Center aim point."""

    aim_world: tuple[float, float, float]
    aim_az_deg: float
    wedge_min_az_deg: float
    wedge_max_az_deg: float
    wedge_half_width_deg: float
    corridor_dist_m: float
    target_wp_idx: int


def should_advance_waypoint_halfspace(
    player_local: tuple[float, float, float],
    prev_pt: tuple[float, float, float] | None,
    cand: tuple[float, float, float],
    nxt: tuple[float, float, float],
    *,
    is_stair: bool,
    segment_ok_fn: Callable[[tuple[float, float, float], tuple[float, float, float]], bool],
) -> bool:
    """Advance waypoints via radial proximity, monotonic stair arc-length, or flat half-space pass."""
    vert_lim = _STAIR_FLOOR_FILTER_M if is_stair else _WAYPOINT_REACHED_VERT_M
    if abs(player_local[1] - cand[1]) > vert_lim:
        return False
    if is_stair and prev_pt is not None:
        abx, aby, abz = cand[0] - prev_pt[0], cand[1] - prev_pt[1], cand[2] - prev_pt[2]
        seg_len = math.sqrt(abx * abx + aby * aby + abz * abz)
        if seg_len > 0.2:
            apx, apy, apz = player_local[0] - prev_pt[0], player_local[1] - prev_pt[1], player_local[2] - prev_pt[2]
            s_proj = (apx * abx + apy * aby + apz * abz) / seg_len
            t_c = max(0.0, min(1.0, s_proj / seg_len))
            perp = _dist3(
                player_local,
                (prev_pt[0] + abx * t_c, prev_pt[1] + aby * t_c, prev_pt[2] + abz * t_c),
            )
            if s_proj >= seg_len - 0.65 and perp <= 1.85:
                return s_proj >= seg_len - 0.15 or segment_ok_fn(player_local, nxt)
        return False
    h_d = _dist_xz(player_local, cand)
    if h_d <= _WAYPOINT_REACHED_STRICT_M:
        return True
    if h_d <= _WAYPOINT_REACHED_HORIZ_M and segment_ok_fn(player_local, nxt):
        return True
    if prev_pt is not None:
        abx, abz = cand[0] - prev_pt[0], cand[2] - prev_pt[2]
        seg_len_xz = math.hypot(abx, abz)
        if seg_len_xz > 0.35:
            apx, apz = player_local[0] - prev_pt[0], player_local[2] - prev_pt[2]
            s_proj_xz = (apx * abx + apz * abz) / seg_len_xz
            perp_xz = abs(apx * abz - apz * abx) / seg_len_xz
            if (
                s_proj_xz >= seg_len_xz - _HALFSPACE_PASS_MARGIN_M
                and perp_xz <= _HALFSPACE_MAX_PERP_M
                and segment_ok_fn(player_local, nxt)
            ):
                return True
    return False


def _subtract_obstacle_shadows(
    lo_deg: float,
    hi_deg: float,
    origin_xz: tuple[float, float],
    base_dir_xz: tuple[float, float],
    leg_dist_m: float,
    extra_obs_xz: tuple[tuple[float, float, float], ...],
) -> tuple[float, float]:
    """Clamp ``[lo_deg, hi_deg]`` to avoid angular shadows of dynamic obstacle disks."""
    if not extra_obs_xz or lo_deg >= hi_deg:
        return lo_deg, hi_deg
    # Right perpendicular to base_dir matching positive angle rotation _rotate_xz(dx, dz, +ang).
    bx, bz = base_dir_xz
    rx, rz = bz, -bx
    ox0, oz0 = origin_xz
    intervals: list[tuple[float, float]] = [(lo_deg, hi_deg)]
    for cx, cz, rad in extra_obs_xz:
        vx, vz = cx - ox0, cz - oz0
        fwd_p = vx * bx + vz * bz
        if fwd_p < 0.4 or fwd_p > leg_dist_m + rad:
            continue
        dist = math.hypot(vx, vz)
        if dist <= 1e-4:
            continue
        lat_p = vx * rx + vz * rz
        ang_c = math.degrees(math.atan2(lat_p, max(1e-4, fwd_p)))
        half_obs = math.degrees(math.asin(min(1.0, max(0.05, float(rad)) / max(dist, float(rad) + 0.05))))
        b_lo, b_hi = ang_c - half_obs, ang_c + half_obs
        next_iv: list[tuple[float, float]] = []
        for a, b in intervals:
            if b_hi <= a or b_lo >= b:
                next_iv.append((a, b))
            else:
                if b_lo > a + 0.5:
                    next_iv.append((a, b_lo))
                if b_hi < b - 0.5:
                    next_iv.append((b_hi, b))
        intervals = next_iv
        if not intervals:
            return 0.0, 0.0
    for a, b in intervals:
        if a <= 0.0 <= b:
            return a, b
    return max(intervals, key=lambda iv: iv[1] - iv[0])


def _sweep_safe_wedge_2d(
    origin_xz: tuple[float, float],
    base_dir_xz: tuple[float, float],
    leg_dist_m: float,
    ray_clear_fn: Callable[[float, float], bool],
    *,
    max_half_deg: float = _DEFAULT_MAX_HALF_DEG,
    step_deg: float = _DEFAULT_STEP_DEG,
    extra_obs_xz: tuple[tuple[float, float, float], ...] = (),
) -> tuple[float, float]:
    """Sweep outward from 0 deg to find maximal contiguous clear angular wedge ``(lo_deg, hi_deg)``."""
    step = max(0.5, float(step_deg))
    n_steps = min(_MAX_RAYS_PER_SIDE, max(1, int(math.floor(float(max_half_deg) / step))))
    bx, bz = base_dir_xz
    ox, oz = origin_xz
    d = max(_MIN_LEG_DIST_M, min(_MAX_LEG_DIST_M, float(leg_dist_m)))

    hi_deg = 0.0
    for i in range(1, n_steps + 1):
        ang = min(max_half_deg, i * step)
        ux, uz = _rotate_xz(bx, bz, ang)
        if ray_clear_fn(ox + ux * d, oz + uz * d):
            hi_deg = ang
        else:
            break

    lo_deg = 0.0
    for i in range(1, n_steps + 1):
        ang = -min(max_half_deg, i * step)
        ux, uz = _rotate_xz(bx, bz, ang)
        if ray_clear_fn(ox + ux * d, oz + uz * d):
            lo_deg = ang
        else:
            break

    return _subtract_obstacle_shadows(lo_deg, hi_deg, origin_xz, base_dir_xz, d, extra_obs_xz)


def compute_upcoming_corner_info(
    pose: OnFootPlayerPose | None,
    waypoints_world: list[tuple[float, float, float]] | tuple[tuple[float, float, float], ...],
) -> tuple[float, float, float, tuple[int, int, int]] | None:
    """Return ``(dist_m, wp0_az_deg, signed_turn_deg, corner_key)`` for the next turn vertex."""
    if pose is None or len(waypoints_world) < 2:
        return None
    wp0, wp1 = waypoints_world[0], waypoints_world[1]
    l0, _d0, _az0, _el0 = project_target_to_player_frame(
        wp0, pose.world_pos, pose.right, pose.up, pose.forward,
    )
    l1, _d1, _az1, _el1 = project_target_to_player_frame(
        wp1, pose.world_pos, pose.right, pose.up, pose.forward,
    )
    x0, z0 = float(l0[0]), float(l0[2])
    x1, z1 = float(l1[0]), float(l1[2])
    d_corner = math.hypot(x0, z0)
    if d_corner < 0.4 or z0 <= 0.0:
        return None
    wp0_az = math.degrees(math.atan2(x0, z0))
    seg2_x, seg2_z = x1 - x0, z1 - z0
    m2 = math.hypot(seg2_x, seg2_z)
    if m2 < 0.4:
        return None
    u1x, u1z = x0 / d_corner, z0 / d_corner
    u2x, u2z = seg2_x / m2, seg2_z / m2
    dot = max(-1.0, min(1.0, u1x * u2x + u1z * u2z))
    lat = u2x * u1z - u2z * u1x  # +lat = right turn, -lat = left turn
    signed_turn_deg = math.degrees(math.atan2(lat, dot))
    corner_key = (int(round(wp0[0])), int(round(wp0[1])), int(round(wp0[2])))
    return d_corner, wp0_az, signed_turn_deg, corner_key


def _compute_bounded_centerline_bias(lo_deg: float, hi_deg: float, raw_dist: float) -> float:
    """Center narrow hallways and clear PropNPCs without drifting sideways into open rooms."""
    if lo_deg >= hi_deg:
        return 0.0
    max_bias = min(5.0, max(2.5, math.degrees(math.atan2(1.10, max(3.0, float(raw_dist))))))
    if lo_deg > 0.0:
        return min(0.5 * (lo_deg + hi_deg), lo_deg + max_bias)
    if hi_deg < 0.0:
        return max(0.5 * (lo_deg + hi_deg), hi_deg - max_bias)
    safe_margin = min(5.0, max(3.0, math.degrees(math.atan2(0.85, max(3.0, float(raw_dist))))))
    if -lo_deg >= safe_margin and hi_deg >= safe_margin:
        return 0.0
    eff_lo = max(-safe_margin, lo_deg)
    eff_hi = min(safe_margin, hi_deg)
    raw_bias = 0.5 * (eff_lo + eff_hi)
    return max(-max_bias, min(max_bias, raw_bias))


def _resweep_near_horizon(
    origin_xz: tuple[float, float],
    base_dir_xz: tuple[float, float],
    raw_dist: float,
    delta_aim: float,
    cur_rel_lo: float,
    cur_rel_hi: float,
    ray_clear_fn: Callable[[float, float], bool],
    *,
    extra_obs_xz: tuple[tuple[float, float, float], ...] = (),
) -> tuple[float, float]:
    """Recover corridor angular buffer when full-leg rays clip walls beside a corner or counter."""
    cur_half = max(0.0, 0.5 * (cur_rel_hi - cur_rel_lo))
    if cur_half >= 3.0 or raw_dist <= 2.2:
        return cur_rel_lo, cur_rel_hi
    best_lo, best_hi, best_half = cur_rel_lo, cur_rel_hi, cur_half
    seen_d: list[float] = []
    for d_s in (min(7.0, raw_dist * 0.60), min(3.5, raw_dist * 0.35)):
        d_clamped = max(_MIN_LEG_DIST_M, d_s)
        if any(abs(d_clamped - prev) < 0.25 for prev in seen_d):
            continue
        seen_d.append(d_clamped)
        lo_s, hi_s = _sweep_safe_wedge_2d(
            origin_xz, base_dir_xz, d_clamped, ray_clear_fn, extra_obs_xz=extra_obs_xz,
        )
        c_lo, c_hi = lo_s - delta_aim, hi_s - delta_aim
        hw_s = max(0.0, 0.5 * (c_hi - c_lo))
        if hw_s > best_half + 1e-3:
            capped_hw = min(18.0, hw_s)
            if c_lo <= 0.0 <= c_hi:
                best_lo = max(-18.0, c_lo)
                best_hi = min(18.0, c_hi)
            else:
                best_lo, best_hi = -capped_hw, capped_hw
            best_half = 0.5 * (best_hi - best_lo)
        if hw_s >= 3.0:
            break
    return best_lo, best_hi


def compute_visibility_wedge_navmesh(
    graph: NavMeshGraph,
    wall_index: Any,
    player_local: tuple[float, float, float],
    player_nav: tuple[float, float, float],
    pose: OnFootPlayerPose,
    rem_local: list[tuple[float, float, float]] | tuple[tuple[float, float, float], ...],
    *,
    comp_id: int | None = None,
    extra_obs_local: tuple[tuple[float, float, float, float], ...] = (),
    safety_radius_m: float = _DEFAULT_SAFETY_RADIUS_M,
) -> WedgeGuidanceResult | None:
    """Compute furthest visible same-floor NavMesh target and Chebyshev Center safe wedge."""
    if not rem_local:
        return None
    from .onfoot_guidance import is_segment_walkable_in_graph

    first_wp = rem_local[0]
    following_wp = rem_local[1] if len(rem_local) >= 2 else None
    on_stairs = (
        abs(first_wp[1] - player_local[1]) >= 0.55
        or (
            following_wp is not None
            and abs(following_wp[1] - first_wp[1]) >= 0.55
            and _dist_xz(player_local, first_wp) <= 3.5
        )
    )
    if on_stairs:
        aim_w = graph.local_to_world(first_wp)
        _lxyz, dist_m, az_deg, _el = project_target_to_player_frame(
            aim_w, pose.world_pos, pose.right, pose.up, pose.forward,
        )
        return WedgeGuidanceResult(
            aim_world=aim_w,
            aim_az_deg=az_deg,
            wedge_min_az_deg=_wrap_deg(az_deg - 2.0),
            wedge_max_az_deg=_wrap_deg(az_deg + 2.0),
            wedge_half_width_deg=2.0,
            corridor_dist_m=max(0.1, dist_m),
            target_wp_idx=0,
        )

    player_clr = wall_index.point_wall_clearance_xz(player_nav[0], player_nav[2], py=player_nav[1])
    req_clr = 0.0 if player_clr < 0.45 else min(safety_radius_m, player_clr * 0.85)
    k_far = 0
    for idx in range(1, len(rem_local)):
        cand = rem_local[idx]
        if abs(cand[1] - player_local[1]) >= 0.55:
            break
        if any(abs(rem_local[m][1] - player_local[1]) >= 0.55 for m in range(idx)):
            break
        if is_segment_walkable_in_graph(
            graph,
            player_nav,
            cand,
            comp_id=comp_id,
            min_clearance_m=req_clr,
            wall_index=wall_index,
            extra_obs_local=extra_obs_local,
        ):
            k_far = idx
        else:
            break

    target_wp = rem_local[k_far]
    dx, dz = target_wp[0] - player_nav[0], target_wp[2] - player_nav[2]
    raw_dist = math.hypot(dx, dz)
    if raw_dist < 0.25:
        aim_w = graph.local_to_world(target_wp)
        _lxyz, dist_m, az_deg, _el = project_target_to_player_frame(
            aim_w, pose.world_pos, pose.right, pose.up, pose.forward,
        )
        return WedgeGuidanceResult(
            aim_world=aim_w,
            aim_az_deg=az_deg,
            wedge_min_az_deg=_wrap_deg(az_deg - 2.0),
            wedge_max_az_deg=_wrap_deg(az_deg + 2.0),
            wedge_half_width_deg=2.0,
            corridor_dist_m=max(0.1, dist_m),
            target_wp_idx=k_far,
        )

    base_dir = (dx / raw_dist, dz / raw_dist)
    leg_dist = max(_MIN_LEG_DIST_M, min(_MAX_LEG_DIST_M, raw_dist))
    obs_xz = tuple(
        (ox, oz, rad)
        for ox, oy, oz, rad in extra_obs_local
        if abs(oy - player_local[1]) <= 1.2
    )

    def _ray_ok(ex: float, ez: float) -> bool:
        return is_segment_walkable_in_graph(
            graph,
            player_nav,
            (ex, target_wp[1], ez),
            comp_id=comp_id,
            min_clearance_m=req_clr,
            wall_index=wall_index,
            extra_obs_local=extra_obs_local,
        )

    lo_deg, hi_deg = _sweep_safe_wedge_2d(
        (player_nav[0], player_nav[2]),
        base_dir,
        leg_dist,
        _ray_ok,
        extra_obs_xz=obs_xz,
    )
    if len(rem_local) == 1:
        aim_local = target_wp
        delta_aim = 0.0
    else:
        delta_aim = _compute_bounded_centerline_bias(lo_deg, hi_deg, raw_dist)
        ux, uz = _rotate_xz(base_dir[0], base_dir[1], delta_aim)
        aim_local = (player_nav[0] + ux * raw_dist, target_wp[1], player_nav[2] + uz * raw_dist)
        if not _ray_ok(aim_local[0], aim_local[2]):
            aim_local = target_wp
            delta_aim = 0.0
    rel_lo, rel_hi = _resweep_near_horizon(
        (player_nav[0], player_nav[2]), base_dir, raw_dist, delta_aim,
        lo_deg - delta_aim, hi_deg - delta_aim, _ray_ok, extra_obs_xz=obs_xz,
    )
    half_w = max(0.0, 0.5 * (rel_hi - rel_lo))
    aim_world = graph.local_to_world(aim_local)
    _lxyz, dist_m, az_deg, _el = project_target_to_player_frame(
        aim_world, pose.world_pos, pose.right, pose.up, pose.forward,
    )
    return WedgeGuidanceResult(
        aim_world=aim_world,
        aim_az_deg=az_deg,
        wedge_min_az_deg=_wrap_deg(az_deg + rel_lo),
        wedge_max_az_deg=_wrap_deg(az_deg + rel_hi),
        wedge_half_width_deg=round(half_w, 2),
        corridor_dist_m=max(0.1, dist_m),
        target_wp_idx=k_far,
    )


def compute_visibility_wedge_polyline(
    player_pos: tuple[float, float, float],
    pose: OnFootPlayerPose,
    waypoints_world: list[tuple[float, float, float]] | tuple[tuple[float, float, float], ...],
    *,
    up_vec: tuple[float, float, float] | None = None,
    segment_ok_fn: Callable[[tuple[float, float, float], tuple[float, float, float]], bool] | None = None,
    lateral_clear_m: float = 1.2,
    safety_radius_m: float = _DEFAULT_SAFETY_RADIUS_M,
) -> WedgeGuidanceResult | None:
    """Compute furthest visible waypoint and Chebyshev Center wedge in arbitrary tilted world space."""
    if not waypoints_world:
        return None
    up = _vnorm(up_vec or pose.up) or (0.0, 1.0, 0.0)
    first_wp = waypoints_world[0]

    def _to_horiz(v: tuple[float, float, float]) -> tuple[float, float, float]:
        du = _vdot(v, up)
        return (v[0] - up[0] * du, v[1] - up[1] * du, v[2] - up[2] * du)

    k_far = 0
    if segment_ok_fn is not None and len(waypoints_world) >= 2:
        first_dy = abs(_vdot((first_wp[0] - player_pos[0], first_wp[1] - player_pos[1], first_wp[2] - player_pos[2]), up))
        if first_dy < 0.55:
            for idx in range(1, len(waypoints_world)):
                cand = waypoints_world[idx]
                cdy = abs(_vdot((cand[0] - player_pos[0], cand[1] - player_pos[1], cand[2] - player_pos[2]), up))
                if cdy >= 0.55:
                    break
                if segment_ok_fn(player_pos, cand):
                    k_far = idx
                else:
                    break

    target_wp = waypoints_world[k_far]
    diff = (target_wp[0] - player_pos[0], target_wp[1] - player_pos[1], target_wp[2] - player_pos[2])
    dy = _vdot(diff, up)
    h_vec = (diff[0] - up[0] * dy, diff[1] - up[1] * dy, diff[2] - up[2] * dy)
    raw_dist = math.sqrt(_vdot(h_vec, h_vec))

    if raw_dist < 0.25 or abs(dy) >= 0.55:
        _lxyz, dist_m, az_deg, _el = project_target_to_player_frame(
            target_wp, pose.world_pos, pose.right, pose.up, pose.forward,
        )
        return WedgeGuidanceResult(
            aim_world=target_wp,
            aim_az_deg=az_deg,
            wedge_min_az_deg=_wrap_deg(az_deg - 2.0),
            wedge_max_az_deg=_wrap_deg(az_deg + 2.0),
            wedge_half_width_deg=2.0,
            corridor_dist_m=max(0.1, dist_m),
            target_wp_idx=k_far,
        )

    f_axis = (h_vec[0] / raw_dist, h_vec[1] / raw_dist, h_vec[2] / raw_dist)
    r_axis = _vnorm(_vcross(up, f_axis)) or (1.0, 0.0, 0.0)
    leg_dist = max(_MIN_LEG_DIST_M, min(_MAX_LEG_DIST_M, raw_dist))

    if segment_ok_fn is None:
        safe_lat = max(0.15, float(lateral_clear_m) - float(safety_radius_m))
        half_w = max(2.0, min(16.0, math.degrees(math.atan2(safe_lat, leg_dist))))
        rel_lo, rel_hi = -half_w, half_w
        aim_world = target_wp
    else:
        def _ray_ok_2d(ex: float, ez: float) -> bool:
            cand_w = (
                player_pos[0] + r_axis[0] * ex + f_axis[0] * ez + up[0] * dy,
                player_pos[1] + r_axis[1] * ex + f_axis[1] * ez + up[1] * dy,
                player_pos[2] + r_axis[2] * ex + f_axis[2] * ez + up[2] * dy,
            )
            return bool(segment_ok_fn(player_pos, cand_w))

        lo_deg, hi_deg = _sweep_safe_wedge_2d((0.0, 0.0), (0.0, 1.0), leg_dist, _ray_ok_2d)
        if len(waypoints_world) == 1:
            aim_world = target_wp
            delta_aim = 0.0
        else:
            delta_aim = _compute_bounded_centerline_bias(lo_deg, hi_deg, raw_dist)
            ux, uz = _rotate_xz(0.0, 1.0, delta_aim)
            aim_world = (
                player_pos[0] + r_axis[0] * (ux * raw_dist) + f_axis[0] * (uz * raw_dist) + up[0] * dy,
                player_pos[1] + r_axis[1] * (ux * raw_dist) + f_axis[1] * (uz * raw_dist) + up[1] * dy,
                player_pos[2] + r_axis[2] * (ux * raw_dist) + f_axis[2] * (uz * raw_dist) + up[2] * dy,
            )
            if not segment_ok_fn(player_pos, aim_world):
                aim_world = target_wp
                delta_aim = 0.0
        rel_lo, rel_hi = _resweep_near_horizon(
            (0.0, 0.0), (0.0, 1.0), raw_dist, delta_aim,
            lo_deg - delta_aim, hi_deg - delta_aim, _ray_ok_2d,
        )
        half_w = max(0.0, 0.5 * (rel_hi - rel_lo))

    _lxyz, dist_m, az_deg, _el = project_target_to_player_frame(
        aim_world, pose.world_pos, pose.right, pose.up, pose.forward,
    )
    return WedgeGuidanceResult(
        aim_world=aim_world,
        aim_az_deg=az_deg,
        wedge_min_az_deg=_wrap_deg(az_deg + rel_lo),
        wedge_max_az_deg=_wrap_deg(az_deg + rel_hi),
        wedge_half_width_deg=round(half_w, 2),
        corridor_dist_m=max(0.1, dist_m),
        target_wp_idx=k_far,
    )


class WalkHoldWedgeState:
    """Asymmetric Acquire / Walk-Hold hysteresis so minor walking sway never re-triggers steering."""

    def __init__(self) -> None:
        self._target_id: str | None = None
        self._locked: bool = False

    @property
    def locked(self) -> bool:
        return self._locked

    def reset(self) -> None:
        self._target_id = None
        self._locked = False

    def update(
        self,
        *,
        target_id: str | None,
        az_deg: float,
        acquire_deg: float,
        wedge_min_az_deg: float | None = None,
        wedge_max_az_deg: float | None = None,
        wedge_half_width_deg: float = 0.0,
        forward_blocked: bool = False,
    ) -> tuple[bool, bool]:
        """Return ``(locked, just_acquired)`` for the current frame."""
        if target_id is None or target_id != self._target_id:
            self._target_id = target_id
            self._locked = False
        if target_id is None or forward_blocked:
            self._locked = False
            return False, False

        abs_az = abs(_wrap_deg(az_deg))
        acq = max(1.0, float(acquire_deg))
        if not self._locked:
            if abs_az <= acq + 1e-9:
                self._locked = True
                return True, True
            return False, False

        hold_limit = max(acq + 2.0, min(14.0, max(5.5, float(wedge_half_width_deg) - 2.0)))
        if abs_az > hold_limit + 1e-9:
            self._locked = False
            return False, False

        if wedge_min_az_deg is not None and wedge_max_az_deg is not None and float(wedge_half_width_deg) * 2.0 >= 4.5:
            wlo = _wrap_deg(wedge_min_az_deg)
            whi = _wrap_deg(wedge_max_az_deg)
            inside_buffered_wedge = (wlo + 2.0 <= 0.0 <= whi - 2.0) if wlo <= whi else False
            if not (inside_buffered_wedge or abs_az <= acq + 2.0):
                self._locked = False
                return False, False

        return True, False
