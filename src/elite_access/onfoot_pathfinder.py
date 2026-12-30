"""Pure-Python A* + 3D Funnel pathfinder over live Odyssey Detour v7 NavMesh graphs.

Computes unobstructed walkable paths around walls, counters, railings, and up/down
multi-story staircases so the 3D A-note chime beacon steers blind players toward the
next clear corner or stair landing instead of straight through walls.
"""
from __future__ import annotations

from dataclasses import dataclass
import heapq
import math

from native.hubs.humanoid_state.navmesh_reader import NavMeshGraph, NavMeshPoly
from native.hubs.humanoid_state.views import OnFootPlayerPose, OnFootTarget
from native.hubs.humanoid_state.world_reader import project_target_to_player_frame

_MAX_ASTAR_EXPANSIONS = 4096
_PORTAL_WALL_INSET_M = 0.68
_PORTAL_CLEARANCE_INSET_M = 0.68  # legacy alias
_WAYPOINT_REACHED_HORIZ_M = 1.45
_WAYPOINT_REACHED_STRICT_M = 0.65
_WAYPOINT_REACHED_VERT_M = 1.15
_COUNTER_ENTER_M = 1.80
_COUNTER_EXIT_M = 2.40
_COUNTER_TAIL_MIN_M = 0.35
_COUNTER_TAIL_MAX_M = 2.60
_MIN_WAYPOINT_SPACING_M = 1.60
_COLLINEAR_PRUNE_DEG = 15.0
_WALL_EDGE_PENALTY_M = 0.75
_STAIR_DELTA_Y_M = 1.0
_DETOUR_ANGLE_DIFF_DEG = 18.0
_WALK_SAMPLE_STEP_M = 0.30
_WALK_EDGE_EPS_M = 0.06


@dataclass(frozen=True)
class PathGuidance:
    """Computed live steering guidance from player pose to a target."""

    using_navmesh: bool
    steer_target: OnFootTarget
    waypoints_world: tuple[tuple[float, float, float], ...]
    total_path_distance_m: float
    next_waypoint_distance_m: float
    next_waypoint_azimuth_deg: float
    intermediate_waypoint_count: int
    segment_cue: str  # 'straight' | 'stairs_up' | 'stairs_down' | 'turn_left' | 'turn_right' | 'around_corner'
    is_detour: bool
    route_mode: str = 'direct'  # 'direct' | 'navmesh' | 'physics_grid' | 'hangar' | 'detour'

    @property
    def using_structured_route(self) -> bool:
        return bool(self.using_navmesh or self.route_mode in ('physics_grid', 'hangar', 'detour'))


def _dist3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _dist_xz(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.hypot(a[0] - b[0], a[2] - b[2])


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


def _closest_point_on_segment_3d(
    px: float, py: float, pz: float, a: tuple[float, float, float], b: tuple[float, float, float],
) -> tuple[tuple[float, float, float], float]:
    """Return closest point on 3D segment ``a..b`` (parameterized in XZ) and XZ squared distance."""
    abx = b[0] - a[0]
    abz = b[2] - a[2]
    denom = abx * abx + abz * abz
    if denom <= 1e-9:
        dx = px - a[0]
        dz = pz - a[2]
        return a, dx * dx + dz * dz
    t_param = ((px - a[0]) * abx + (pz - a[2]) * abz) / denom
    t_param = max(0.0, min(1.0, t_param))
    cx = a[0] + abx * t_param
    cy = a[1] + (b[1] - a[1]) * t_param
    cz = a[2] + abz * t_param
    dx = px - cx
    dz = pz - cz
    return (cx, cy, cz), dx * dx + dz * dz


def _closest_point_on_poly(
    pos: tuple[float, float, float],
    poly: NavMeshPoly,
) -> tuple[tuple[float, float, float], float, float]:
    """Return ``(closest_pt, horiz_dist, vert_dist)`` for ``pos`` against ``poly``."""
    px, py, pz = pos
    verts = poly.verts
    if _point_in_poly_xz(px, pz, verts):
        # Exact convex-polygon triangle-fan barycentric plane height (critical on sloped stairs!)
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
        pt, h2 = _closest_point_on_segment_3d(px, py, pz, verts[i], verts[(i + 1) % n])
        if h2 < best_h2:
            best_h2, best_pt = h2, pt
    return best_pt, math.sqrt(best_h2), abs(py - best_pt[1])


def _qvert(v: tuple[float, float, float]) -> tuple[int, int, int]:
    return (int(round(v[0] * 100.0)), int(round(v[1] * 100.0)), int(round(v[2] * 100.0)))


def _poly_wall_verts(poly: NavMeshPoly) -> set[tuple[int, int, int]]:
    """Return quantized vertices of ``poly`` that touch at least one solid (non-portal) boundary edge."""
    portal_edges: set[tuple[tuple[int, int, int], tuple[int, int, int]]] = set()
    for _dst, va, vb in poly.neighbors:
        qa, qb = _qvert(va), _qvert(vb)
        portal_edges.add((qa, qb))
        portal_edges.add((qb, qa))
    wall_verts: set[tuple[int, int, int]] = set()
    verts = poly.verts
    n = len(verts)
    for i in range(n):
        qa = _qvert(verts[i])
        qb = _qvert(verts[(i + 1) % n])
        if (qa, qb) not in portal_edges:
            wall_verts.add(qa)
            wall_verts.add(qb)
    return wall_verts


def _point_walkable_in_poly(
    px: float,
    py: float,
    pz: float,
    poly: NavMeshPoly,
    *,
    edge_eps: float = _WALK_EDGE_EPS_M,
    vert_tol: float = 0.60,
) -> bool:
    if (
        px < poly.bmin[0] - edge_eps or px > poly.bmax[0] + edge_eps
        or pz < poly.bmin[2] - edge_eps or pz > poly.bmax[2] + edge_eps
        or py < poly.bmin[1] - vert_tol or py > poly.bmax[1] + vert_tol
    ):
        return False
    _pt, h_dist, v_dist = _closest_point_on_poly((px, py, pz), poly)
    return h_dist <= edge_eps and v_dist <= vert_tol


def is_segment_walkable_in_graph(
    graph: NavMeshGraph,
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    *,
    comp_id: int | None = None,
    priority_polys: tuple[NavMeshPoly, ...] = (),
    step_m: float = _WALK_SAMPLE_STEP_M,
) -> bool:
    """Return True iff every sampled point along 3D segment ``a -> b`` stays inside walkable NavMesh polygons."""
    seg_len = _dist3(a, b)
    if seg_len <= 0.12:
        return True
    steps = max(2, min(96, int(math.ceil(seg_len / max(0.15, step_m)))))
    min_x = min(a[0], b[0]) - _WALK_EDGE_EPS_M
    max_x = max(a[0], b[0]) + _WALK_EDGE_EPS_M
    min_y = min(a[1], b[1]) - 0.65
    max_y = max(a[1], b[1]) + 0.65
    min_z = min(a[2], b[2]) - _WALK_EDGE_EPS_M
    max_z = max(a[2], b[2]) + _WALK_EDGE_EPS_M

    # Build a small candidate cache lazily only if a sample leaves priority_polys
    nearby_polys: list[NavMeshPoly] | None = None
    comp_map = graph.poly_component

    for k in range(1, steps):
        u = k / steps
        sx = a[0] + (b[0] - a[0]) * u
        sy = a[1] + (b[1] - a[1]) * u
        sz = a[2] + (b[2] - a[2]) * u

        hit = False
        for poly in priority_polys:
            if _point_walkable_in_poly(sx, sy, sz, poly):
                hit = True
                break
        if hit:
            continue

        if nearby_polys is None:
            prio_keys = {p.poly_key for p in priority_polys}
            nearby_polys = []
            for pkey, poly in graph.polys.items():
                if pkey in prio_keys:
                    continue
                if comp_id is not None and comp_map.get(pkey) != comp_id:
                    continue
                if (
                    poly.bmax[0] < min_x or poly.bmin[0] > max_x
                    or poly.bmax[2] < min_z or poly.bmin[2] > max_z
                    or poly.bmax[1] < min_y or poly.bmin[1] > max_y
                ):
                    continue
                nearby_polys.append(poly)

        for poly in nearby_polys:
            if _point_walkable_in_poly(sx, sy, sz, poly):
                hit = True
                break
        if not hit:
            return False
    return True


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
            best_score = score
            best_key = key
            best_pt = pt

    if best_key is None or best_pt is None:
        return None
    return best_key, best_pt


def _inset_portal_edge(
    va: tuple[float, float, float], vb: tuple[float, float, float], *,
    inset_m: float = _PORTAL_WALL_INSET_M, inset_a: bool = True, inset_b: bool = True,
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """Shrink wall-adjacent portal endpoints inward so funnel corners keep safe shoulder clearance."""
    dx = vb[0] - va[0]
    dy = vb[1] - va[1]
    dz = vb[2] - va[2]
    edge_len = math.sqrt(dx * dx + dy * dy + dz * dz)
    if edge_len <= 0.30:
        mid = ((va[0] + vb[0]) * 0.5, (va[1] + vb[1]) * 0.5, (va[2] + vb[2]) * 0.5)
        return mid, mid
    if not inset_a and not inset_b:
        return va, vb
    if inset_a and inset_b:
        max_each = max(0.0, (edge_len - max(0.24, edge_len * 0.24)) * 0.5)
        fa = min(inset_m, max_each) / edge_len
        fb = fa
    elif inset_a:
        fa = min(inset_m, edge_len * 0.42) / edge_len
        fb = 0.0
    else:
        fa = 0.0
        fb = min(inset_m, edge_len * 0.42) / edge_len
    pa = (va[0] + dx * fa, va[1] + dy * fa, va[2] + dz * fa)
    pb = (vb[0] - dx * fb, vb[1] - dy * fb, vb[2] - dz * fb)
    return pa, pb


def find_poly_corridor(
    graph: NavMeshGraph,
    start_key: tuple[int, int],
    goal_key: tuple[int, int],
    start_pt: tuple[float, float, float],
    goal_pt: tuple[float, float, float],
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
    heapq.heappush(heap, (_dist3(start_pt, goal_pt), tie, start_key))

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
            tentative_g = cur_g + _dist3(cur_pt, mid) + wall_penalty
            if tentative_g < g_score.get(dst_key, float('inf')):
                g_score[dst_key] = tentative_g
                came_from[dst_key] = (cur, va, vb)
                entry_point[dst_key] = mid
                tie += 1
                h = _dist3(mid, goal_pt)
                heapq.heappush(heap, (tentative_g + h, tie, dst_key))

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
    apex = start_pt
    left = start_pt
    right = start_pt
    apex_idx = 0
    left_idx = 0
    right_idx = 0

    i = 0
    guard = 0
    max_iters = len(all_portals) * 8 + 32
    while i < len(all_portals) and guard < max_iters:
        guard += 1
        p_left, p_right = all_portals[i]

        if _triarea2_xz(apex, right, p_right) <= 0.0:
            if _dist_xz(apex, right) < 1e-4 or _triarea2_xz(apex, left, p_right) > 0.0:
                right = p_right
                right_idx = i
            else:
                pts.append(left)
                apex = left
                apex_idx = left_idx
                left = apex
                right = apex
                left_idx = apex_idx
                right_idx = apex_idx
                i = apex_idx + 1
                continue

        if _triarea2_xz(apex, left, p_left) >= 0.0:
            if _dist_xz(apex, left) < 1e-4 or _triarea2_xz(apex, right, p_left) < 0.0:
                left = p_left
                left_idx = i
            else:
                pts.append(right)
                apex = right
                apex_idx = right_idx
                left = apex
                right = apex
                left_idx = apex_idx
                right_idx = apex_idx
                i = apex_idx + 1
                continue

        i += 1

    if _dist3(pts[-1], end_pt) > 0.05:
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
) -> list[tuple[float, float, float]]:
    """Guaranteed 100%-walkable greedy line-of-sight simplification over convex-corridor portal midpoints."""
    chain = [start_pt] + mids + [end_pt]
    out: list[tuple[float, float, float]] = [chain[0]]
    idx = 0
    n = len(chain)
    while idx < n - 1:
        # Pick the farthest visible point along the guaranteed-walkable midpoint chain
        best = idx + 1
        for cand in range(n - 1, idx + 1, -1):
            if is_segment_walkable_in_graph(
                graph, chain[idx], chain[cand], comp_id=comp_id, priority_polys=corridor_polys,
            ):
                best = cand
                break
        if _dist3(out[-1], chain[best]) > 0.05:
            out.append(chain[best])
        idx = best
    if _dist3(out[-1], end_pt) > 0.05:
        out.append(end_pt)
    return out


def string_pull_corridor(
    graph: NavMeshGraph,
    corridor: list[tuple[tuple[int, int], tuple[float, float, float] | None, tuple[float, float, float] | None]],
    start_pt: tuple[float, float, float],
    goal_pt: tuple[float, float, float],
) -> list[tuple[float, float, float]]:
    """Convert polygon corridor into smooth 3D waypoints guaranteed to stay inside walkable NavMesh."""
    if len(corridor) <= 1:
        return [start_pt, goal_pt]

    corridor_polys = tuple(graph.polys[step[0]] for step in corridor if step[0] in graph.polys)
    comp_id = graph.poly_component.get(corridor[0][0])
    wall_verts_cache: dict[tuple[int, int], set[tuple[int, int, int]]] = {
        p.poly_key: _poly_wall_verts(p) for p in corridor_polys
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
        pa, pb = _inset_portal_edge(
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
    ) -> list[tuple[float, float, float]]:
        f_pts = _run_funnel_segment(s_pt, e_pt, s_portals)
        all_clear = all(
            is_segment_walkable_in_graph(
                graph, f_pts[k], f_pts[k + 1], comp_id=comp_id, priority_polys=corridor_polys,
            )
            for k in range(len(f_pts) - 1)
        )
        if all_clear:
            return f_pts
        return _safe_corridor_midpoint_chain(
            graph, s_pt, e_pt, s_mids, comp_id=comp_id, corridor_polys=corridor_polys,
        )

    raw_pts: list[tuple[float, float, float]] = [start_pt]
    seg_start = start_pt
    seg_portals: list[tuple[tuple[float, float, float], tuple[float, float, float]]] = []
    seg_mids: list[tuple[float, float, float]] = []
    last_y = start_pt[1]

    for left_v, right_v, mid in oriented:
        if abs(mid[1] - last_y) >= 1.25 and seg_portals:
            seg_pts = _build_verified_segment(seg_start, mid, seg_portals, seg_mids)
            raw_pts.extend(seg_pts[1:])
            seg_start = mid
            seg_portals = []
            seg_mids = []
            last_y = mid[1]
        else:
            seg_portals.append((left_v, right_v))
            seg_mids.append(mid)

    final_seg = _build_verified_segment(seg_start, goal_pt, seg_portals, seg_mids)
    raw_pts.extend(final_seg[1:])

    # Clean up closely-clustered points ONLY when skipping them keeps the segment 100% walkable
    cleaned: list[tuple[float, float, float]] = [raw_pts[0]]
    for i in range(1, len(raw_pts) - 1):
        pt = raw_pts[i]
        nxt = raw_pts[i + 1]
        is_vert_step = abs(pt[1] - cleaned[-1][1]) >= 0.55
        if is_vert_step or _dist3(cleaned[-1], pt) >= _MIN_WAYPOINT_SPACING_M:
            cleaned.append(pt)
        elif not is_segment_walkable_in_graph(
            graph, cleaned[-1], nxt, comp_id=comp_id, priority_polys=corridor_polys,
        ):
            cleaned.append(pt)
    if _dist3(cleaned[-1], raw_pts[-1]) > 0.05:
        cleaned.append(raw_pts[-1])
    elif len(cleaned) > 1:
        cleaned[-1] = raw_pts[-1]

    # Prune nearly-collinear flat waypoints ONLY when the shortcut chord stays strictly inside the NavMesh
    if len(cleaned) >= 3:
        pruned: list[tuple[float, float, float]] = [cleaned[0]]
        for i in range(1, len(cleaned) - 1):
            a = pruned[-1]
            b = cleaned[i]
            c = cleaned[i + 1]
            if abs(b[1] - a[1]) >= 0.45 or abs(c[1] - b[1]) >= 0.45:
                pruned.append(b)
                continue
            v1x, v1z = b[0] - a[0], b[2] - a[2]
            v2x, v2z = c[0] - b[0], c[2] - b[2]
            m1 = math.hypot(v1x, v1z)
            m2 = math.hypot(v2x, v2z)
            if m1 < 1e-3 or m2 < 1e-3:
                continue
            cos_ang = max(-1.0, min(1.0, (v1x * v2x + v1z * v2z) / (m1 * m2)))
            bend_deg = math.degrees(math.acos(cos_ang))
            if bend_deg >= _COLLINEAR_PRUNE_DEG or not is_segment_walkable_in_graph(
                graph, a, c, comp_id=comp_id, priority_polys=corridor_polys,
            ):
                pruned.append(b)
        pruned.append(cleaned[-1])
        cleaned = pruned
    return cleaned


def _angle_diff_deg(a: float, b: float) -> float:
    return ((float(a) - float(b) + 180.0) % 360.0) - 180.0


def format_path_cue_text(cue: str, *, lang: str | None = None) -> str:
    from .onfoot_hangar_router import format_path_cue_text as _impl
    return _impl(cue, lang=lang)


def _classify_segment_cue(
    player_local, active_local, following_local, active_az_deg: float, direct_az_deg: float, has_intermediate: bool,
) -> str:
    from .onfoot_hangar_router import _classify_segment_cue as _impl
    return _impl(player_local, active_local, following_local, active_az_deg, direct_az_deg, has_intermediate)


class OnFootPathfinder:
    """Detour NavMesh pathfinder producing live beacon steering guidance."""

    def __init__(self) -> None:
        self._direct_tail_targets: set[str] = set()

    def _compute_path_local_with_tail(
        self,
        graph: NavMeshGraph,
        start_world: tuple[float, float, float],
        goal_world: tuple[float, float, float],
    ) -> tuple[list[tuple[float, float, float]] | None, float]:
        """Compute smooth walkable path in NavMesh local space plus appended off-mesh tail gap."""
        if not graph.polys:
            return None, 0.0
        if not (graph.contains_world_point(start_world, margin_m=12.0) and graph.contains_world_point(goal_world, margin_m=10.0)):
            return None, 0.0
        s_loc = graph.world_to_local(start_world)
        g_loc = graph.world_to_local(goal_world)

        s_near = find_nearest_poly(graph, s_loc, max_horiz_m=10.0, max_vert_m=3.2)
        if s_near is None:
            return None, 0.0
        player_comp = graph.poly_component.get(s_near[0])
        g_near = find_nearest_poly(
            graph, g_loc, max_horiz_m=9.0, max_vert_m=3.2, required_component=player_comp,
        )
        if g_near is None:
            return None, 0.0

        corridor = find_poly_corridor(graph, s_near[0], g_near[0], s_near[1], g_near[1])
        if corridor is None:
            return None, 0.0

        pts = string_pull_corridor(graph, corridor, s_near[1], g_near[1])
        tail_gap = _dist3(pts[-1], g_loc)
        if 0.4 <= tail_gap <= 4.5:
            pts.append(g_loc)
            return pts, tail_gap
        if tail_gap > 4.5 and len(pts) <= 2:
            # Goal snapped >4.5m short onto a single wall edge with no intermediate corners;
            # fall back to direct guidance rather than emitting a truncated stub path distance.
            return None, 0.0
        return pts, 0.0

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
    ) -> PathGuidance | None:
        """Compute live beacon steering guidance for ``target``, falling back to straight-line cleanly."""
        if target is None:
            return None
        if graph is None or pose is None or target.world_pos is None or not target.has_exact_3d:
            return self._direct_guidance(target)
        pts_local, tail_gap = self._compute_path_local_with_tail(graph, pose.world_pos, target.world_pos)
        if not pts_local or len(pts_local) < 2:
            return self._direct_guidance(target)

        player_local = graph.world_to_local(pose.world_pos)
        p_near = find_nearest_poly(graph, player_local, max_horiz_m=10.0, max_vert_m=3.2)
        player_comp = graph.poly_component.get(p_near[0]) if p_near is not None else None
        player_nav = p_near[1] if (p_near is not None and _dist_xz(player_local, p_near[1]) <= 0.55) else player_local

        # Keep off-mesh doorway threshold wp[0] (e.g. inside Concourse elevator cab) before advancing
        start_idx = 0 if _dist_xz(player_local, pts_local[0]) >= 1.2 else 1
        while start_idx < len(pts_local) - 1:
            cand = pts_local[start_idx]
            h_d = _dist_xz(player_local, cand)
            is_stair = (
                (start_idx > 0 and abs(cand[1] - pts_local[start_idx - 1][1]) >= 0.55)
                or abs(pts_local[start_idx + 1][1] - cand[1]) >= 0.55
            )
            v_lim, h_lim = (0.45, 0.85) if is_stair else (_WAYPOINT_REACHED_VERT_M, _WAYPOINT_REACHED_HORIZ_M)
            if abs(player_local[1] - cand[1]) > v_lim:
                break
            if h_d <= _WAYPOINT_REACHED_STRICT_M:
                start_idx += 1
            elif h_d <= h_lim and is_segment_walkable_in_graph(graph, player_nav, pts_local[start_idx + 1], comp_id=player_comp):
                start_idx += 1
            else:
                break

        # Smooth counter/kiosk handoff (1.8m enter / 2.4m exit hysteresis) when only the
        # unobstructed NavMesh front edge of an off-mesh counter/door target (0.35..2.6m) remains.
        tid = target.target_id
        in_tail = _COUNTER_TAIL_MIN_M <= tail_gap <= _COUNTER_TAIL_MAX_M
        if in_tail and start_idx == len(pts_local) - 2:
            cand = pts_local[start_idx]
            reach_m = _COUNTER_EXIT_M if tid in self._direct_tail_targets else _COUNTER_ENTER_M
            if (
                abs(player_local[1] - cand[1]) <= _WAYPOINT_REACHED_VERT_M
                and _dist_xz(player_local, cand) <= reach_m
                and is_segment_walkable_in_graph(graph, player_nav, cand, comp_id=player_comp)
            ):
                start_idx += 1
        if in_tail and start_idx == len(pts_local) - 1:
            self._direct_tail_targets.add(tid)
        else:
            self._direct_tail_targets.discard(tid)

        rem_local = pts_local[start_idx:]
        rem_world = tuple(graph.local_to_world(p) for p in rem_local)
        active_local = rem_local[0]
        following_local = rem_local[1] if len(rem_local) >= 2 else None

        # Pure Pursuit lookahead (3.2m hall / 2.2m stairs) along NavMesh corridor polyline without cutting walls.
        pursuit_local = active_local
        if len(rem_local) >= 2:
            from .onfoot_obstacle_grid import compute_pure_pursuit_target
            on_stairs = (
                abs(active_local[1] - player_local[1]) >= 0.65
                or (following_local is not None and abs(following_local[1] - active_local[1]) >= 0.65)
            )
            corridor_poly = [pts_local[max(0, start_idx - 1)], *rem_local]
            pursuit_local = compute_pure_pursuit_target(
                player_local, corridor_poly, lookahead_m=(2.2 if on_stairs else 3.2), sharp_turn_deg=30.0,
                segment_ok_fn=lambda a, b: is_segment_walkable_in_graph(graph, a, b, comp_id=player_comp),
            )
        active_world = graph.local_to_world(pursuit_local)

        total_dist = _dist3(player_local, active_local) + sum(
            _dist3(rem_local[i], rem_local[i + 1]) for i in range(len(rem_local) - 1)
        )
        goal_local = graph.world_to_local(target.world_pos)
        rem_gap = _dist3(rem_local[-1], goal_local)
        if len(rem_local) == 1 and _dist3(player_local, rem_local[0]) <= 1.8 and rem_gap > 2.0:
            return self._direct_guidance(target)
        if rem_gap > 0.4:
            total_dist += rem_gap
        total_dist = max(total_dist, float(target.distance_m))

        wp_local_xyz, wp_dist, wp_az, wp_el = project_target_to_player_frame(
            active_world, pose.world_pos, pose.right, pose.up, pose.forward,
        )
        inter_cnt = max(0, len(rem_local) - 1)
        cue = _classify_segment_cue(
            player_local, active_local, following_local, wp_az, target.azimuth_deg, inter_cnt > 0,
        )
        is_detour = bool(
            inter_cnt > 0
            or cue in ('stairs_up', 'stairs_down')
            or abs(_angle_diff_deg(wp_az, target.azimuth_deg)) >= _DETOUR_ANGLE_DIFF_DEG
        )
        beacon_dist = (
            min(total_dist, max(1.8, wp_dist * 1.4)) if (inter_cnt > 0 and wp_dist <= 6.0) else total_dist
        )
        steer_target = OnFootTarget(
            target_id=target.target_id, category=target.category, kind=target.kind,
            name=target.name, role=target.role, world_pos=active_world, local_xyz=wp_local_xyz,
            distance_m=max(0.1, beacon_dist), azimuth_deg=wp_az, elevation_deg=wp_el,
            floor_delta_m=wp_local_xyz[1], vendor_type=target.vendor_type,
            entity_addr=target.entity_addr, has_exact_3d=True,
        )
        return PathGuidance(
            using_navmesh=True, steer_target=steer_target, waypoints_world=rem_world,
            total_path_distance_m=total_dist, next_waypoint_distance_m=wp_dist,
            next_waypoint_azimuth_deg=wp_az, intermediate_waypoint_count=inter_cnt,
            segment_cue=cue, is_detour=is_detour, route_mode='navmesh',
        )


def format_path_announcement_suffix(guidance: PathGuidance | None, *, lang: str | None = None) -> str:
    from .onfoot_hangar_router import format_path_announcement_suffix as _impl
    return _impl(guidance, lang=lang)


def compute_stuck_escape_guidance(
    graph: NavMeshGraph | None, pose: OnFootPlayerPose | None, steer_target: OnFootTarget | None = None,
) -> tuple[str, float] | None:
    from .onfoot_hangar_router import compute_stuck_escape_guidance as _impl
    return _impl(graph, pose, steer_target)
