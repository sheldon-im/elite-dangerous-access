"""Pure-Python A* + 3D Funnel pathfinder over live Odyssey Detour v7 NavMesh graphs.

Computes unobstructed walkable paths around walls, counters, railings, and up/down
multi-story staircases so the 3D A-note chime beacon steers players toward the
next clear corner or stair landing instead of straight through walls.
"""
from __future__ import annotations

import heapq
import math

from native.hubs.humanoid_state.navmesh_reader import NavMeshGraph, NavMeshPoly
from native.hubs.humanoid_state.views import OnFootPlayerPose, OnFootTarget
from native.hubs.humanoid_state.world_reader import project_target_to_player_frame
from .onfoot_guidance import (
    NavMeshWallIndex,
    PathGuidance,
    _norm_xz,
    _qvert,
    angle_diff_deg,
    classify_segment_cue,
    dist3,
    dist_point_to_polyline_3d,
    dist_xz,
    get_navmesh_wall_index,
    insert_gate_stair_anchors,
    inset_portal_edge,
    is_segment_walkable_in_graph,
    poly_wall_verts,
    quantize_prop_npc_obstacles,
    relax_funnel_corners,
    safe_segment_clearance_m,
    should_advance_waypoint_3d,
    smooth_centerline_chain,
    trim_passed_polyline_3d,
)
from .onfoot_hangar_router import (
    compute_stuck_escape_guidance,
    format_path_announcement_suffix,
    format_path_cue_text,
)
from .onfoot_obstacle_grid import compute_pure_pursuit_target

_MAX_ASTAR_EXPANSIONS = 4096
_WAYPOINT_REACHED_VERT_M = 1.15
_CACHE_MAX_OFF_CORRIDOR_M = 2.8
_COUNTER_ENTER_M = 1.80
_COUNTER_EXIT_M = 2.40
_COUNTER_TAIL_MIN_M = 0.35
_COUNTER_TAIL_MAX_M = 2.60
_WALL_EDGE_PENALTY_M = 0.75
_DYNAMIC_OBS_PENALTY = 28.0
_DETOUR_ANGLE_DIFF_DEG = 18.0

__all__ = [
    'OnFootPathfinder',
    'PathGuidance',
    '_closest_point_on_poly',
    'compute_stuck_escape_guidance',
    'find_nearest_poly',
    'find_poly_corridor',
    'format_path_announcement_suffix',
    'format_path_cue_text',
    'is_segment_walkable_in_graph',
    'string_pull_corridor',
]


def _triarea2_xz(a: tuple[float, float, float], b: tuple[float, float, float], c: tuple[float, float, float]) -> float:
    return (c[0] - a[0]) * (b[2] - a[2]) - (b[0] - a[0]) * (c[2] - a[2])


def _point_in_poly_xz(px: float, pz: float, verts: tuple[tuple[float, float, float], ...]) -> bool:
    n = len(verts)
    if n < 3:
        return False
    pos_seen = neg_seen = False
    for i in range(n):
        ax, _, az = verts[i]
        bx, _, bz = verts[(i + 1) % n]
        cross = (bx - ax) * (pz - az) - (bz - az) * (px - ax)
        if cross > 1e-5:
            pos_seen = True
        elif cross < -1e-5:
            neg_seen = True
        if pos_seen and neg_seen:
            return False
    return True


def _closest_point_on_segment_3d_xz(
    px: float, py: float, pz: float, a: tuple[float, float, float], b: tuple[float, float, float],
) -> tuple[tuple[float, float, float], float]:
    abx, abz = b[0] - a[0], b[2] - a[2]
    denom = abx * abx + abz * abz
    if denom <= 1e-9:
        dx, dz = px - a[0], pz - a[2]
        return a, dx * dx + dz * dz
    t_p = max(0.0, min(1.0, ((px - a[0]) * abx + (pz - a[2]) * abz) / denom))
    cx, cy, cz = a[0] + abx * t_p, a[1] + (b[1] - a[1]) * t_p, a[2] + abz * t_p
    return (cx, cy, cz), (px - cx) ** 2 + (pz - cz) ** 2


def _closest_point_on_poly(
    pos: tuple[float, float, float],
    poly: NavMeshPoly,
) -> tuple[tuple[float, float, float], float, float]:
    """Return ``(closest_pt, horiz_dist, vert_dist)`` for ``pos`` against ``poly``."""
    px, py, pz = pos
    verts = poly.verts
    if _point_in_poly_xz(px, pz, verts):
        x0, y0, z0 = verts[0]
        for i in range(1, len(verts) - 1):
            x1, y1, z1 = verts[i]
            x2, y2, z2 = verts[i + 1]
            det = (z1 - z2) * (x0 - x2) + (x2 - x1) * (z0 - z2)
            if abs(det) < 1e-8:
                continue
            w0 = ((z1 - z2) * (px - x2) + (x2 - x1) * (pz - z2)) / det
            w1 = ((z2 - z0) * (px - x2) + (x0 - x2) * (pz - z2)) / det
            w2 = 1.0 - w0 - w1
            if w0 >= -1e-4 and w1 >= -1e-4 and w2 >= -1e-4:
                ey = w0 * y0 + w1 * y1 + w2 * y2
                return (px, ey, pz), 0.0, abs(py - ey)
        ey = poly.centroid[1]
        return (px, ey, pz), 0.0, abs(py - ey)
    best_pt, best_h2, n = poly.centroid, float('inf'), len(verts)
    for i in range(n):
        pt, h2 = _closest_point_on_segment_3d_xz(px, py, pz, verts[i], verts[(i + 1) % n])
        if h2 < best_h2:
            best_h2, best_pt = h2, pt
    return best_pt, math.sqrt(best_h2), abs(py - best_pt[1])


def find_nearest_poly(
    graph: NavMeshGraph,
    local_pos: tuple[float, float, float],
    *,
    max_horiz_m: float = 8.0,
    max_vert_m: float = 3.2,
    required_component: int | None = None,
) -> tuple[tuple[int, int], tuple[float, float, float]] | None:
    """Find nearest walkable polygon to ``local_pos``, strongly preferring the matching floor."""
    px, py, pz = local_pos
    best_key: tuple[int, int] | None = None
    best_pt: tuple[float, float, float] | None = None
    best_score = float('inf')
    comp_map = graph.poly_component
    for key, poly in graph.polys.items():
        if required_component is not None and comp_map.get(key) != required_component:
            continue
        if (
            px < poly.bmin[0] - max_horiz_m or px > poly.bmax[0] + max_horiz_m
            or pz < poly.bmin[2] - max_horiz_m or pz > poly.bmax[2] + max_horiz_m
            or py < poly.bmin[1] - max_vert_m or py > poly.bmax[1] + max_vert_m
        ):
            continue
        pt, h_dist, v_dist = _closest_point_on_poly(local_pos, poly)
        if h_dist > max_horiz_m or v_dist > max_vert_m:
            continue
        score = h_dist + v_dist * 3.5
        if score < best_score:
            best_score, best_key, best_pt = score, key, pt
    if best_key is None or best_pt is None:
        return None
    return best_key, best_pt


def _seg_clr_limit(
    wall_index: NavMeshWallIndex,
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    *,
    is_start: bool,
    start_req_clr: float,
) -> float:
    if is_start:
        return start_req_clr
    ca = wall_index.point_wall_clearance_xz(a[0], a[2], py=a[1])
    cb = wall_index.point_wall_clearance_xz(b[0], b[2], py=b[1])
    seg_min = min(ca, cb)
    if seg_min < 0.70:
        return 0.0
    return min(seg_min, 1.20)


def find_poly_corridor(
    graph: NavMeshGraph,
    start_key: tuple[int, int],
    goal_key: tuple[int, int],
    start_pt: tuple[float, float, float],
    goal_pt: tuple[float, float, float],
    *,
    extra_obs_local: tuple[tuple[float, float, float, float], ...] = (),
) -> list[tuple[tuple[int, int], tuple[float, float, float] | None, tuple[float, float, float] | None]] | None:
    """Run A* over ``NavMeshGraph`` polygons returning corridor steps ``(poly_key, entry_va, entry_vb)``."""
    if start_key not in graph.polys or goal_key not in graph.polys:
        return None
    if start_key == goal_key:
        return [(start_key, None, None)]

    g_score: dict[tuple[int, int], float] = {start_key: 0.0}
    came_from: dict[tuple[int, int], tuple[tuple[int, int], tuple[float, float, float], tuple[float, float, float]]] = {}
    entry_point: dict[tuple[int, int], tuple[float, float, float]] = {start_key: start_pt}
    closed: set[tuple[int, int]] = set()
    heap: list[tuple[float, int, tuple[int, int]]] = []
    tie = 0
    heapq.heappush(heap, (dist3(start_pt, goal_pt), tie, start_key))

    expansions = 0
    while heap and expansions < _MAX_ASTAR_EXPANSIONS:
        _f, _t, cur = heapq.heappop(heap)
        if cur in closed:
            continue
        if cur == goal_key:
            chain: list[tuple[tuple[int, int], tuple[float, float, float] | None, tuple[float, float, float] | None]] = []
            node = cur
            while node in came_from:
                prev_node, va, vb = came_from[node]
                chain.append((node, va, vb))
                node = prev_node
            chain.append((start_key, None, None))
            chain.reverse()
            return chain

        closed.add(cur)
        expansions += 1
        cur_poly = graph.polys[cur]
        cur_g = g_score[cur]
        cur_pt = entry_point[cur]

        for dst_key, va, vb in cur_poly.neighbors:
            if dst_key in closed or dst_key not in graph.polys:
                continue
            mid = ((va[0] + vb[0]) * 0.5, (va[1] + vb[1]) * 0.5, (va[2] + vb[2]) * 0.5)
            wall_penalty = 0.0
            if dst_key != goal_key:
                dst_poly = graph.polys[dst_key]
                wall_edges = max(0, len(dst_poly.verts) - len(dst_poly.neighbors))
                wall_penalty = wall_edges * _WALL_EDGE_PENALTY_M
                if extra_obs_local:
                    cx, cy, cz = dst_poly.centroid
                    for ox, oy, oz, rr in extra_obs_local:
                        if abs(cy - oy) <= 0.90 and (
                            ((cx - ox) ** 2 + (cz - oz) ** 2) < (rr * rr)
                            or ((mid[0] - ox) ** 2 + (mid[2] - oz) ** 2) < (rr * rr)
                        ):
                            wall_penalty += _DYNAMIC_OBS_PENALTY
            tentative_g = cur_g + dist3(cur_pt, mid) + wall_penalty
            if tentative_g < g_score.get(dst_key, float('inf')):
                g_score[dst_key] = tentative_g
                came_from[dst_key] = (cur, va, vb)
                entry_point[dst_key] = mid
                tie += 1
                heapq.heappush(heap, (tentative_g + dist3(mid, goal_pt), tie, dst_key))
    return None


def _run_funnel_segment(
    start_pt: tuple[float, float, float],
    end_pt: tuple[float, float, float],
    portals: list[tuple[tuple[float, float, float], tuple[float, float, float]]],
) -> list[tuple[float, float, float]]:
    """Run Simple Stupid Funnel (string-pulling) across oriented ``(left, right)`` portals."""
    pts: list[tuple[float, float, float]] = [start_pt]
    if not portals:
        pts.append(end_pt)
        return pts

    all_portals = list(portals) + [(end_pt, end_pt)]
    apex = left = right = start_pt
    apex_idx = left_idx = right_idx = 0
    i = guard = 0
    max_iters = len(all_portals) * 8 + 32
    while i < len(all_portals) and guard < max_iters:
        guard += 1
        p_left, p_right = all_portals[i]
        if _triarea2_xz(apex, right, p_right) <= 0.0:
            if dist_xz(apex, right) < 1e-4 or _triarea2_xz(apex, left, p_right) > 0.0:
                right, right_idx = p_right, i
            else:
                pts.append(left)
                apex = left = right = left
                apex_idx = left_idx = right_idx = left_idx
                i = apex_idx + 1
                continue
        if _triarea2_xz(apex, left, p_left) >= 0.0:
            if dist_xz(apex, left) < 1e-4 or _triarea2_xz(apex, right, p_left) < 0.0:
                left, left_idx = p_left, i
            else:
                pts.append(right)
                apex = left = right = right
                apex_idx = left_idx = right_idx = right_idx
                i = apex_idx + 1
                continue
        i += 1
    if dist3(pts[-1], end_pt) > 0.05:
        pts.append(end_pt)
    return pts


def _safe_corridor_midpoint_chain(
    graph: NavMeshGraph,
    start_pt: tuple[float, float, float],
    end_pt: tuple[float, float, float],
    mids: list[tuple[float, float, float]],
    *,
    comp_id: int | None,
    corridor_polys: tuple[NavMeshPoly, ...],
    wall_index: NavMeshWallIndex,
    start_req_clr: float,
    extra_obs_local: tuple[tuple[float, float, float, float], ...] = (),
) -> list[tuple[float, float, float]]:
    """Guaranteed-walkable greedy line-of-sight simplification over portal midpoints."""
    chain = [start_pt] + mids + [end_pt]
    out: list[tuple[float, float, float]] = [chain[0]]
    idx = 0
    n = len(chain)
    while idx < n - 1:
        best = idx + 1
        for cand in range(n - 1, idx + 1, -1):
            req_clr = _seg_clr_limit(
                wall_index, chain[idx], chain[cand], is_start=(idx == 0), start_req_clr=start_req_clr,
            )
            if is_segment_walkable_in_graph(
                graph, chain[idx], chain[cand], comp_id=comp_id, priority_polys=corridor_polys,
                min_clearance_m=req_clr, wall_index=wall_index, extra_obs_local=extra_obs_local,
            ):
                best = cand
                break
        if dist3(out[-1], chain[best]) > 0.05:
            out.append(chain[best])
        idx = best
    if dist3(out[-1], end_pt) > 0.05:
        out.append(end_pt)
    return out


def string_pull_corridor(
    graph: NavMeshGraph,
    corridor: list[tuple[tuple[int, int], tuple[float, float, float] | None, tuple[float, float, float] | None]],
    start_pt: tuple[float, float, float],
    goal_pt: tuple[float, float, float],
    *,
    extra_obs_local: tuple[tuple[float, float, float, float], ...] = (),
) -> list[tuple[float, float, float]]:
    """Convert polygon corridor into centerline-biased, corner-relaxed 3D waypoints."""
    if len(corridor) <= 1:
        return [start_pt, goal_pt]

    corridor_polys = tuple(graph.polys[step[0]] for step in corridor if step[0] in graph.polys)
    comp_id = graph.poly_component.get(corridor[0][0])
    wall_index = get_navmesh_wall_index(graph)
    player_clr = wall_index.point_wall_clearance_xz(start_pt[0], start_pt[2], py=start_pt[1])
    start_req_clr = 0.0 if player_clr < 0.70 else min(player_clr * 0.9, 1.15)
    wall_verts_cache: dict[tuple[int, int], set[tuple[int, int, int]]] = {
        p.poly_key: poly_wall_verts(p) for p in corridor_polys
    }

    oriented: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] = []
    for idx in range(1, len(corridor)):
        prev_key = corridor[idx - 1][0]
        cur_key, va, vb = corridor[idx]
        if va is None or vb is None:
            continue
        prev_walls = wall_verts_cache.get(prev_key, set())
        cur_walls = wall_verts_cache.get(cur_key, set())
        qa, qb = _qvert(va), _qvert(vb)
        pa, pb = inset_portal_edge(
            va, vb,
            inset_a=(qa in prev_walls or qa in cur_walls),
            inset_b=(qb in prev_walls or qb in cur_walls),
        )
        mid = ((pa[0] + pb[0]) * 0.5, (pa[1] + pb[1]) * 0.5, (pa[2] + pb[2]) * 0.5)
        ref_pt = graph.polys[prev_key].centroid if prev_key in graph.polys else start_pt
        if _triarea2_xz(ref_pt, pa, pb) < 0.0:
            left_v, right_v = pb, pa
        else:
            left_v, right_v = pa, pb
        oriented.append((left_v, right_v, mid))

    def _build_verified_segment(
        s_pt: tuple[float, float, float],
        e_pt: tuple[float, float, float],
        s_portals: list[tuple[tuple[float, float, float], tuple[float, float, float]]],
        s_mids: list[tuple[float, float, float]],
        *,
        is_first_seg: bool,
    ) -> list[tuple[float, float, float]]:
        f_pts = _run_funnel_segment(s_pt, e_pt, s_portals)
        seg_start_clr = start_req_clr if is_first_seg else _seg_clr_limit(
            wall_index, s_pt, e_pt, is_start=False, start_req_clr=start_req_clr,
        )
        f_pts = relax_funnel_corners(
            graph, f_pts, wall_index, comp_id=comp_id, priority_polys=corridor_polys,
            start_req_clr=seg_start_clr, extra_obs_local=extra_obs_local,
        )
        all_clear = all(
            is_segment_walkable_in_graph(
                graph, f_pts[k], f_pts[k + 1], comp_id=comp_id, priority_polys=corridor_polys,
                min_clearance_m=safe_segment_clearance_m(wall_index, f_pts[k], f_pts[k + 1], cap=0.85),
                wall_index=wall_index, extra_obs_local=extra_obs_local,
            )
            for k in range(len(f_pts) - 1)
        )
        if all_clear:
            return f_pts
        return _safe_corridor_midpoint_chain(
            graph, s_pt, e_pt, s_mids, comp_id=comp_id, corridor_polys=corridor_polys,
            wall_index=wall_index, start_req_clr=seg_start_clr, extra_obs_local=extra_obs_local,
        )

    raw_pts: list[tuple[float, float, float]] = [start_pt]
    seg_start = start_pt
    seg_portals: list[tuple[tuple[float, float, float], tuple[float, float, float]]] = []
    seg_mids: list[tuple[float, float, float]] = []
    last_y = start_pt[1]
    is_first = True

    for left_v, right_v, mid in oriented:
        if abs(mid[1] - last_y) >= 1.25 and seg_portals:
            seg_pts = _build_verified_segment(seg_start, mid, seg_portals, seg_mids, is_first_seg=is_first)
            raw_pts.extend(seg_pts[1:])
            seg_start, seg_portals, seg_mids, last_y, is_first = mid, [], [], mid[1], False
        else:
            seg_portals.append((left_v, right_v))
            seg_mids.append(mid)

    final_seg = _build_verified_segment(seg_start, goal_pt, seg_portals, seg_mids, is_first_seg=is_first)
    raw_pts.extend(final_seg[1:])

    cleaned = smooth_centerline_chain(
        graph, raw_pts, comp_id=comp_id, priority_polys=corridor_polys,
        wall_index=wall_index, extra_obs_local=extra_obs_local,
    )
    return insert_gate_stair_anchors(
        graph, cleaned, corridor, wall_index, comp_id=comp_id,
        priority_polys=corridor_polys, extra_obs_local=extra_obs_local,
    )


def reroute_navmesh_around_propnpc(
    graph: NavMeshGraph,
    pose: OnFootPlayerPose,
    target: OnFootTarget,
    guidance: PathGuidance,
    dynamic_obstacles: tuple[tuple[float, float, float, float], ...],
    *,
    preferred_side: int = 0,
) -> PathGuidance:
    """Reroute an active NavMesh leg laterally inside walkable NavMesh around a blocking PropNPC."""
    if not dynamic_obstacles or not guidance.waypoints_world or target.world_pos is None:
        return guidance
    p_loc = graph.world_to_local(pose.world_pos)
    g_loc = graph.world_to_local(target.world_pos)
    wps_loc = [graph.world_to_local(w) for w in guidance.waypoints_world]
    first_wp = wps_loc[0]
    obs_loc = quantize_prop_npc_obstacles(
        dynamic_obstacles, world_to_local_fn=graph.world_to_local,
        ref_local=p_loc, goal_local=g_loc, forward_seg_end_local=first_wp,
    )
    if not obs_loc:
        return guidance
    p_near = find_nearest_poly(graph, p_loc, max_horiz_m=5.0, max_vert_m=2.0)
    comp_id = graph.poly_component.get(p_near[0]) if p_near is not None else None
    w_idx = get_navmesh_wall_index(graph)
    if is_segment_walkable_in_graph(
        graph, p_loc, first_wp, comp_id=comp_id, wall_index=w_idx, extra_obs_local=obs_loc,
    ):
        return guidance

    seg_dir = _norm_xz(first_wp[0] - p_loc[0], first_wp[2] - p_loc[2])
    if seg_dir is None:
        return guidance
    perp = (-seg_dir[1], seg_dir[0])
    ox, _oy, oz, rr = min(obs_loc, key=lambda o: dist_xz(p_loc, (o[0], o[1], o[2])))
    proj = max(0.8, min(dist_xz(p_loc, first_wp) - 0.5, (ox - p_loc[0]) * seg_dir[0] + (oz - p_loc[2]) * seg_dir[1]))
    base_pt = (p_loc[0] + seg_dir[0] * proj, p_loc[1], p_loc[2] + seg_dir[1] * proj)
    best_bypass: tuple[float, tuple[float, float, float]] | None = None
    for lat in (rr + 0.45, -(rr + 0.45), rr + 0.95, -(rr + 0.95), rr + 1.45, -(rr + 1.45)):
        cand_raw = (base_pt[0] + perp[0] * lat, base_pt[1], base_pt[2] + perp[1] * lat)
        hit = find_nearest_poly(graph, cand_raw, max_horiz_m=0.25, max_vert_m=0.8, required_component=comp_id)
        if hit is None or dist_xz(hit[1], cand_raw) > 0.22:
            continue
        bypass = hit[1]
        clr = w_idx.point_wall_clearance_xz(bypass[0], bypass[2], py=bypass[1])
        if clr < 0.55:
            continue
        if not is_segment_walkable_in_graph(graph, p_loc, bypass, comp_id=comp_id, extra_obs_local=obs_loc):
            continue
        if not is_segment_walkable_in_graph(graph, bypass, first_wp, comp_id=comp_id, extra_obs_local=obs_loc):
            continue
        side_sgn = 1 if lat > 0.0 else -1
        score = abs(lat) - min(0.8, clr * 0.25) - (0.65 if preferred_side == side_sgn else 0.0)
        if best_bypass is None or score < best_bypass[0]:
            best_bypass = (score, bypass)
    if best_bypass is None:
        return guidance

    bypass_w = graph.local_to_world(best_bypass[1])
    new_wps_w = (bypass_w, *guidance.waypoints_world)
    wp_lxyz, wp_dist, wp_az, wp_el = project_target_to_player_frame(
        bypass_w, pose.world_pos, pose.right, pose.up, pose.forward,
    )
    total_dist = max(float(target.distance_m), dist3(pose.world_pos, bypass_w) + sum(
        dist3(new_wps_w[i], new_wps_w[i + 1]) for i in range(len(new_wps_w) - 1)
    ))
    inter_cnt = max(0, len(new_wps_w) - 1)
    cue = classify_segment_cue(
        p_loc, best_bypass[1], wps_loc[0], wp_az, target.azimuth_deg, inter_cnt > 0,
    )
    steer_target = OnFootTarget(
        target_id=target.target_id, category=target.category, kind=target.kind,
        name=target.name, role=target.role, world_pos=bypass_w, local_xyz=wp_lxyz,
        distance_m=max(0.1, wp_dist if inter_cnt > 0 else total_dist), azimuth_deg=wp_az,
        elevation_deg=wp_el, floor_delta_m=wp_lxyz[1], vendor_type=target.vendor_type,
        entity_addr=target.entity_addr, has_exact_3d=True,
    )
    return PathGuidance(
        using_navmesh=True, steer_target=steer_target, waypoints_world=new_wps_w,
        total_path_distance_m=total_dist, next_waypoint_distance_m=wp_dist,
        next_waypoint_azimuth_deg=wp_az, intermediate_waypoint_count=inter_cnt,
        segment_cue=cue, is_detour=True, route_mode='navmesh',
    )


class OnFootPathfinder:
    """Detour NavMesh pathfinder with committed-corridor caching and smooth Pure Pursuit."""

    def __init__(self) -> None:
        self._direct_tail_targets: set[str] = set()
        self._cache_key: tuple | None = None
        self._cached_pts_local: list[tuple[float, float, float]] = []
        self._cached_tail_gap: float = 0.0
        self._propnpc_bypass_side: int = 0

    def reset(self) -> None:
        self._direct_tail_targets.clear()
        self._cache_key = None
        self._cached_pts_local = []
        self._cached_tail_gap = 0.0
        self._propnpc_bypass_side = 0

    def _solve_corridor_pts(
        self,
        graph: NavMeshGraph,
        p_near: tuple[tuple[int, int], tuple[float, float, float]],
        g_near: tuple[tuple[int, int], tuple[float, float, float]],
        goal_local: tuple[float, float, float],
        obs_loc: tuple[tuple[float, float, float, float], ...],
    ) -> tuple[list[tuple[float, float, float]] | None, float]:
        corridor = find_poly_corridor(graph, p_near[0], g_near[0], p_near[1], g_near[1], extra_obs_local=obs_loc)
        if corridor is None:
            return None, 0.0
        pts = string_pull_corridor(graph, corridor, p_near[1], g_near[1], extra_obs_local=obs_loc)
        tail_gap = dist3(pts[-1], goal_local)
        if 0.4 <= tail_gap <= 4.5:
            pts.append(goal_local)
            return pts, tail_gap
        return (None, 0.0) if (tail_gap > 4.5 and len(pts) <= 2) else (pts, 0.0)

    def _compute_path_local_with_tail(
        self, graph: NavMeshGraph, start_world: tuple[float, float, float],
        goal_world: tuple[float, float, float], *,
        dynamic_obstacles: tuple[tuple[float, float, float, float], ...] = (),
    ) -> tuple[list[tuple[float, float, float]] | None, float]:
        if not graph.polys or not (
            graph.contains_world_point(start_world, margin_m=12.0) and graph.contains_world_point(goal_world, margin_m=10.0)
        ):
            return None, 0.0
        s_loc, g_loc = graph.world_to_local(start_world), graph.world_to_local(goal_world)
        s_near = find_nearest_poly(graph, s_loc, max_horiz_m=10.0, max_vert_m=3.2)
        if s_near is None:
            return None, 0.0
        g_near = find_nearest_poly(graph, g_loc, max_horiz_m=9.0, max_vert_m=3.2, required_component=graph.poly_component.get(s_near[0]))
        if g_near is None:
            return None, 0.0
        obs_loc = quantize_prop_npc_obstacles(
            dynamic_obstacles, world_to_local_fn=graph.world_to_local, ref_local=s_near[1], goal_local=g_loc,
        )
        return self._solve_corridor_pts(graph, s_near, g_near, g_loc, obs_loc)

    def compute_path_local(
        self, graph: NavMeshGraph, start_world: tuple[float, float, float], goal_world: tuple[float, float, float],
    ) -> list[tuple[float, float, float]] | None:
        return self._compute_path_local_with_tail(graph, start_world, goal_world)[0]

    @staticmethod
    def _direct_guidance(target: OnFootTarget) -> PathGuidance:
        return PathGuidance(
            using_navmesh=False, steer_target=target,
            waypoints_world=(target.world_pos,) if target.world_pos is not None else (),
            total_path_distance_m=target.distance_m, next_waypoint_distance_m=target.distance_m,
            next_waypoint_azimuth_deg=target.azimuth_deg, intermediate_waypoint_count=0,
            segment_cue='straight', is_detour=False, route_mode='direct',
        )

    def compute_guidance(
        self,
        graph: NavMeshGraph | None,
        pose: OnFootPlayerPose | None,
        target: OnFootTarget | None,
        *,
        dynamic_obstacles: tuple[tuple[float, float, float, float], ...] = (),
    ) -> PathGuidance | None:
        """Compute live beacon steering guidance for ``target``, falling back to straight-line cleanly."""
        if target is None:
            return None
        if graph is None or pose is None or target.world_pos is None or not target.has_exact_3d:
            return self._direct_guidance(target)
        if not graph.polys or not (
            graph.contains_world_point(pose.world_pos, margin_m=12.0)
            and graph.contains_world_point(target.world_pos, margin_m=10.0)
        ):
            self._cache_key = None
            return self._direct_guidance(target)

        player_local = graph.world_to_local(pose.world_pos)
        goal_local = graph.world_to_local(target.world_pos)
        p_near = find_nearest_poly(graph, player_local, max_horiz_m=10.0, max_vert_m=3.2)
        if p_near is None:
            self._cache_key = None
            return self._direct_guidance(target)
        player_comp = graph.poly_component.get(p_near[0])
        g_near = find_nearest_poly(
            graph, goal_local, max_horiz_m=9.0, max_vert_m=3.2, required_component=player_comp,
        )
        if g_near is None:
            self._cache_key = None
            return self._direct_guidance(target)

        player_nav = p_near[1] if dist_xz(player_local, p_near[1]) <= 0.55 else player_local
        wall_index = get_navmesh_wall_index(graph)
        player_clr = wall_index.point_wall_clearance_xz(player_nav[0], player_nav[2], py=player_nav[1])
        obs_loc = quantize_prop_npc_obstacles(
            dynamic_obstacles, world_to_local_fn=graph.world_to_local,
            ref_local=player_nav, goal_local=goal_local,
        )
        gq = (round(goal_local[0] * 2.0) * 0.5, round(goal_local[1] * 2.0) * 0.5, round(goal_local[2] * 2.0) * 0.5)
        ckey = (graph.cache_key, target.target_id, g_near[0], gq)

        pts_local: list[tuple[float, float, float]] | None = None
        tail_gap = 0.0
        from_cache = False
        if (
            self._cache_key == ckey
            and len(self._cached_pts_local) >= 2
            and dist_point_to_polyline_3d(player_local, self._cached_pts_local) <= _CACHE_MAX_OFF_CORRIDOR_M
        ):
            cand_pts = trim_passed_polyline_3d(player_local, list(self._cached_pts_local))
            in_cached_tail = _COUNTER_TAIL_MIN_M <= self._cached_tail_gap <= _COUNTER_TAIL_MAX_M
            is_tail_pair = len(cand_pts) == 2 and in_cached_tail and dist3(cand_pts[1], goal_local) < 0.25
            check_pt = cand_pts[0] if is_tail_pair else (cand_pts[1] if len(cand_pts) >= 2 else cand_pts[0])
            if is_segment_walkable_in_graph(
                graph, player_nav, check_pt, comp_id=player_comp,
                min_clearance_m=0.0, wall_index=wall_index, extra_obs_local=obs_loc,
            ):
                pts_local = cand_pts
                tail_gap = self._cached_tail_gap
                from_cache = True

        if pts_local is None:
            pts_local, tail_gap = self._solve_corridor_pts(graph, p_near, g_near, goal_local, obs_loc)
            if not pts_local:
                self._cache_key = None
                return self._direct_guidance(target)
            self._cache_key = ckey
            self._cached_pts_local = list(pts_local)
            self._cached_tail_gap = tail_gap

        if not pts_local or len(pts_local) < 2:
            self._cache_key = None
            return self._direct_guidance(target)

        tid = target.target_id
        in_tail = _COUNTER_TAIL_MIN_M <= tail_gap <= _COUNTER_TAIL_MAX_M
        is_cached_tail_pair = bool(
            from_cache and in_tail and len(pts_local) == 2 and dist3(pts_local[1], goal_local) < 0.25
        )
        if is_cached_tail_pair:
            start_idx = 0
        elif from_cache:
            start_idx = 1
        else:
            start_idx = 0 if dist_xz(player_local, pts_local[0]) >= 1.2 else 1
        while start_idx < len(pts_local) - 1:
            cand = pts_local[start_idx]
            prev_pt = pts_local[start_idx - 1] if start_idx > 0 else None
            nxt_pt = pts_local[start_idx + 1]
            is_stair = (
                (prev_pt is not None and abs(cand[1] - prev_pt[1]) >= 0.55)
                or abs(nxt_pt[1] - cand[1]) >= 0.55
            )
            if should_advance_waypoint_3d(
                player_local, prev_pt, cand, nxt_pt, is_stair=is_stair,
                segment_ok_fn=lambda a, b: is_segment_walkable_in_graph(
                    graph, player_nav, b, comp_id=player_comp,
                    min_clearance_m=safe_segment_clearance_m(wall_index, player_nav, b, cap=0.50),
                    wall_index=wall_index, extra_obs_local=obs_loc,
                ),
            ):
                start_idx += 1
            else:
                break

        if in_tail and start_idx == len(pts_local) - 2:
            cand = pts_local[start_idx]
            reach_m = _COUNTER_EXIT_M if tid in self._direct_tail_targets else _COUNTER_ENTER_M
            if (
                abs(player_local[1] - cand[1]) <= _WAYPOINT_REACHED_VERT_M
                and dist_xz(player_local, cand) <= reach_m
                and is_segment_walkable_in_graph(
                    graph, player_nav, cand, comp_id=player_comp,
                    min_clearance_m=safe_segment_clearance_m(wall_index, player_nav, cand, cap=0.50),
                    wall_index=wall_index, extra_obs_local=obs_loc,
                )
            ):
                start_idx += 1
        (self._direct_tail_targets.add if (in_tail and start_idx == len(pts_local) - 1) else self._direct_tail_targets.discard)(tid)

        rem_local = pts_local[start_idx:]
        self._cached_pts_local = [pts_local[max(0, start_idx - 1)], *rem_local]
        rem_world = tuple(graph.local_to_world(p) for p in rem_local)
        active_local, following_local = rem_local[0], (rem_local[1] if len(rem_local) >= 2 else None)

        from .onfoot_nav_solution import is_route_sign_inverted
        from .onfoot_wedge import compute_visibility_wedge_navmesh

        wedge = compute_visibility_wedge_navmesh(
            graph, wall_index, player_local, player_nav, pose, rem_local,
            comp_id=player_comp, extra_obs_local=obs_loc,
        )
        active_world = wedge.aim_world

        total_dist = dist3(player_local, active_local) + sum(dist3(rem_local[i], rem_local[i + 1]) for i in range(len(rem_local) - 1))
        rem_gap = dist3(rem_local[-1], goal_local)
        if len(rem_local) == 1 and dist3(player_local, rem_local[0]) <= 1.8 and rem_gap > 2.0:
            return self._direct_guidance(target)
        total_dist = max(total_dist + (rem_gap if rem_gap > 0.4 else 0.0), float(target.distance_m))

        wp_local_xyz, wp_dist, wp_az, wp_el = project_target_to_player_frame(active_world, pose.world_pos, pose.right, pose.up, pose.forward)
        inter_cnt = max(0, len(rem_local) - 1)
        cue = classify_segment_cue(player_local, active_local, following_local, wp_az, target.azimuth_deg, inter_cnt > 0)
        is_detour = bool(
            inter_cnt > 0
            or cue in ('stairs_up', 'stairs_down')
            or abs(angle_diff_deg(wp_az, target.azimuth_deg)) >= _DETOUR_ANGLE_DIFF_DEG
            or is_route_sign_inverted(wp_az, target.azimuth_deg)
        )
        beacon_dist = wp_dist if inter_cnt > 0 else total_dist
        steer_target = OnFootTarget(
            target_id=target.target_id, category=target.category, kind=target.kind,
            name=target.name, role=target.role, world_pos=active_world, local_xyz=wp_local_xyz,
            distance_m=max(0.1, beacon_dist), azimuth_deg=wp_az, elevation_deg=wp_el,
            floor_delta_m=wp_local_xyz[1], vendor_type=target.vendor_type,
            entity_addr=target.entity_addr, has_exact_3d=True,
        )
        guidance = PathGuidance(
            using_navmesh=True, steer_target=steer_target, waypoints_world=rem_world,
            total_path_distance_m=total_dist, next_waypoint_distance_m=wp_dist,
            next_waypoint_azimuth_deg=wp_az, intermediate_waypoint_count=inter_cnt,
            segment_cue=cue, is_detour=is_detour, route_mode='navmesh',
            wedge_min_az_deg=wedge.wedge_min_az_deg,
            wedge_max_az_deg=wedge.wedge_max_az_deg,
            wedge_half_width_deg=wedge.wedge_half_width_deg,
        )
        if dynamic_obstacles:
            rerouted = reroute_navmesh_around_propnpc(
                graph, pose, target, guidance, dynamic_obstacles, preferred_side=self._propnpc_bypass_side,
            )
            if rerouted is not guidance and rerouted.waypoints_world:
                bp_loc = graph.world_to_local(rerouted.waypoints_world[0])
                seg_d = _norm_xz(active_local[0] - player_local[0], active_local[2] - player_local[2])
                if seg_d is not None:
                    lat_v = (bp_loc[0] - player_local[0]) * (-seg_d[1]) + (bp_loc[2] - player_local[2]) * seg_d[0]
                    if abs(lat_v) > 0.1:
                        self._propnpc_bypass_side = 1 if lat_v > 0.0 else -1
            else:
                self._propnpc_bypass_side = 0
            return rerouted
        self._propnpc_bypass_side = 0
        return guidance
