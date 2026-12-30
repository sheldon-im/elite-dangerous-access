"""Shared 3D corridor, wall-clearance, gate/stair alignment, and PropNPC guidance math.

Provides O(1) NavMesh wall-clearance spatial hashing, centerline portal biasing,
1-pass corner relaxation, true gate/stair perpendicular anchors, monotonic 3D
arc-length stair progression, Pure Pursuit lookahead, and structured PropNPC
avoidance without blind 2D A* overrides over active NavMesh routes.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import weakref
from typing import Any, Callable

from native.hubs.humanoid_state.navmesh_reader import NavMeshGraph, NavMeshPoly
from native.hubs.humanoid_state.views import OnFootPlayerPose, OnFootTarget

_WALL_HASH_CELL_M = 4.0
_WALK_SAMPLE_STEP_M = 0.30
_WALK_EDGE_EPS_M = 0.06
_WAYPOINT_REACHED_HORIZ_M = 1.45
_WAYPOINT_REACHED_STRICT_M = 0.65
_WAYPOINT_REACHED_VERT_M = 1.15
_STAIR_FLOOR_FILTER_M = 1.20
_STAIR_SLOPE_MIN = 0.20
_GATE_WIDTH_EXPANSION_M = 0.80
_GATE_OBLIQUE_MIN_DEG = 20.0
_PROP_NPC_QUANT_M = 0.50
_PROP_NPC_VERT_M = 0.90
_PROP_NPC_FORWARD_M = 10.0
_PROP_NPC_GOAL_IGNORE_M = 1.25
_STAIR_DELTA_Y_M = 1.0
_DETOUR_ANGLE_DIFF_DEG = 18.0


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
    wedge_min_az_deg: float | None = None
    wedge_max_az_deg: float | None = None
    wedge_half_width_deg: float = 0.0

    @property
    def using_structured_route(self) -> bool:
        return bool(self.using_navmesh or self.route_mode in ('physics_grid', 'hangar', 'detour'))


def dist3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def dist_xz(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.hypot(a[0] - b[0], a[2] - b[2])


def angle_diff_deg(a: float, b: float) -> float:
    return ((float(a) - float(b) + 180.0) % 360.0) - 180.0


def vsub(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def vdot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def vcross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def vnorm(v: tuple[float, float, float]) -> tuple[float, float, float] | None:
    m = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return (v[0] / m, v[1] / m, v[2] / m) if m >= 1e-5 else None


def _norm_xz(dx: float, dz: float) -> tuple[float, float] | None:
    m = math.hypot(dx, dz)
    return (dx / m, dz / m) if m >= 1e-5 else None


def closest_point_on_seg_3d(
    p: tuple[float, float, float],
    a: tuple[float, float, float],
    b: tuple[float, float, float],
) -> tuple[tuple[float, float, float], float]:
    abx, aby, abz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    denom = abx * abx + aby * aby + abz * abz
    if denom <= 1e-8:
        return a, 0.0
    u = max(0.0, min(1.0, ((p[0] - a[0]) * abx + (p[1] - a[1]) * aby + (p[2] - a[2]) * abz) / denom))
    return (a[0] + abx * u, a[1] + aby * u, a[2] + abz * u), u


def _qvert(v: tuple[float, float, float]) -> tuple[int, int, int]:
    return (int(round(v[0] * 100.0)), int(round(v[1] * 100.0)), int(round(v[2] * 100.0)))


def poly_wall_verts(poly: NavMeshPoly) -> set[tuple[int, int, int]]:
    """Return quantized vertices of ``poly`` touching at least one solid (non-portal) edge."""
    portal_edges: set[tuple[tuple[int, int, int], tuple[int, int, int]]] = set()
    for _dst, va, vb in poly.neighbors:
        qa, qb = _qvert(va), _qvert(vb)
        portal_edges.add((qa, qb))
        portal_edges.add((qb, qa))
    wall_verts: set[tuple[int, int, int]] = set()
    verts = poly.verts
    n = len(verts)
    for i in range(n):
        qa, qb = _qvert(verts[i]), _qvert(verts[(i + 1) % n])
        if (qa, qb) not in portal_edges:
            wall_verts.add(qa)
            wall_verts.add(qb)
    return wall_verts


def _point_walkable_in_poly(
    px: float, py: float, pz: float, poly: NavMeshPoly,
    *, edge_eps: float = _WALK_EDGE_EPS_M, vert_tol: float = 0.60,
) -> bool:
    if (
        px < poly.bmin[0] - edge_eps or px > poly.bmax[0] + edge_eps
        or pz < poly.bmin[2] - edge_eps or pz > poly.bmax[2] + edge_eps
        or py < poly.bmin[1] - vert_tol or py > poly.bmax[1] + vert_tol
    ):
        return False
    from .onfoot_pathfinder import _closest_point_on_poly

    _pt, h_dist, v_dist = _closest_point_on_poly((px, py, pz), poly)
    return h_dist <= edge_eps and v_dist <= vert_tol


def _find_nearest_poly_local(
    graph: NavMeshGraph,
    local_pos: tuple[float, float, float],
    *,
    max_horiz_m: float = 8.0,
    max_vert_m: float = 3.2,
    required_component: int | None = None,
) -> tuple[tuple[int, int], tuple[float, float, float]] | None:
    from .onfoot_pathfinder import find_nearest_poly

    return find_nearest_poly(
        graph, local_pos, max_horiz_m=max_horiz_m, max_vert_m=max_vert_m, required_component=required_component,
    )


def _subtract_collinear_portal_intervals(
    va: tuple[float, float, float],
    vb: tuple[float, float, float],
    portals: tuple[tuple[tuple[int, int], tuple[float, float, float], tuple[float, float, float]], ...],
) -> list[tuple[tuple[float, float, float], tuple[float, float, float]]]:
    """Return solid wall sub-segments of ``va..vb`` after removing overlapping portal intervals."""
    dx, dy, dz = vb[0] - va[0], vb[1] - va[1], vb[2] - va[2]
    den = dx * dx + dz * dz
    if den <= 1e-8:
        return []
    seg_len = math.sqrt(den)
    cuts: list[tuple[float, float]] = []
    for _dst, pva, pvb in portals:
        ok = True
        ts: list[float] = []
        for pv in (pva, pvb):
            t_p = ((pv[0] - va[0]) * dx + (pv[2] - va[2]) * dz) / den
            perp = math.hypot(pv[0] - (va[0] + dx * t_p), pv[2] - (va[2] + dz * t_p))
            if perp > 0.06 or abs(pv[1] - (va[1] + dy * max(0.0, min(1.0, t_p)))) > 0.35:
                ok = False
                break
            ts.append(t_p)
        if not ok:
            continue
        lo, hi = max(0.0, min(ts)), min(1.0, max(ts))
        if hi - lo > 0.02 / max(0.2, seg_len):
            cuts.append((lo, hi))
    if not cuts:
        return [(va, vb)]
    cuts.sort()
    spans: list[tuple[float, float]] = []
    cur = 0.0
    for lo, hi in cuts:
        if lo > cur + 1e-3:
            spans.append((cur, lo))
        cur = max(cur, hi)
    if cur < 1.0 - 1e-3:
        spans.append((cur, 1.0))
    return [
        (
            (va[0] + dx * a, va[1] + dy * a, va[2] + dz * a),
            (va[0] + dx * b, va[1] + dy * b, va[2] + dz * b),
        )
        for a, b in spans
        if (b - a) * seg_len > 0.05
    ]


class NavMeshWallIndex:
    """2D ``4.0m`` spatial hash of NavMesh non-portal boundary wall edges for O(1) clearance."""

    def __init__(self, graph: NavMeshGraph, cell_m: float = _WALL_HASH_CELL_M) -> None:
        self.cell_m = max(1.0, float(cell_m))
        self.edges: list[tuple[float, float, float, float, float, float]] = []
        self.grid: dict[tuple[int, int], list[int]] = {}
        inv_c = 1.0 / self.cell_m
        for poly in graph.polys.values():
            verts = poly.verts
            n = len(verts)
            for i in range(n):
                va, vb = verts[i], verts[(i + 1) % n]
                for sa, sb in _subtract_collinear_portal_intervals(va, vb, poly.neighbors):
                    eidx = len(self.edges)
                    self.edges.append((sa[0], sa[1], sa[2], sb[0], sb[1], sb[2]))
                    ix0, ix1 = int(math.floor(min(sa[0], sb[0]) * inv_c)), int(math.floor(max(sa[0], sb[0]) * inv_c))
                    iz0, iz1 = int(math.floor(min(sa[2], sb[2]) * inv_c)), int(math.floor(max(sa[2], sb[2]) * inv_c))
                    for ix in range(ix0, ix1 + 1):
                        for iz in range(iz0, iz1 + 1):
                            self.grid.setdefault((ix, iz), []).append(eidx)

    def point_wall_clearance_xz(
        self, px: float, pz: float, *, py: float | None = None, max_search_m: float = 6.0, vert_tol: float = 2.2,
    ) -> float:
        """Return O(1) XZ distance to nearest boundary wall within ``max_search_m``."""
        if not self.edges:
            return max_search_m
        inv_c = 1.0 / self.cell_m
        bx, bz = int(math.floor(px * inv_c)), int(math.floor(pz * inv_c))
        r_cells = max(1, int(math.ceil(max_search_m * inv_c)))
        best2 = max_search_m * max_search_m
        seen_e: set[int] = set()
        for r in range(0, r_cells + 1):
            for dx in range(-r, r + 1):
                for dz in range(-r, r + 1):
                    if r > 0 and abs(dx) != r and abs(dz) != r:
                        continue
                    bucket = self.grid.get((bx + dx, bz + dz))
                    if not bucket:
                        continue
                    for eidx in bucket:
                        if eidx in seen_e:
                            continue
                        seen_e.add(eidx)
                        ax, ay, az, bx0, by0, bz0 = self.edges[eidx]
                        if py is not None and (py < min(ay, by0) - vert_tol or py > max(ay, by0) + vert_tol):
                            continue
                        abx, abz = bx0 - ax, bz0 - az
                        den = abx * abx + abz * abz
                        if den <= 1e-9:
                            d2 = (px - ax) ** 2 + (pz - az) ** 2
                        else:
                            u = max(0.0, min(1.0, ((px - ax) * abx + (pz - az) * abz) / den))
                            d2 = (px - (ax + abx * u)) ** 2 + (pz - (az + abz * u)) ** 2
                        if d2 < best2:
                            best2 = d2
            if best2 < (r * self.cell_m) ** 2:
                break
        return math.sqrt(best2)


_WALL_INDEX_CACHE: list[tuple[weakref.ref[NavMeshGraph], tuple[Any, ...], NavMeshWallIndex]] = []


def get_navmesh_wall_index(graph: NavMeshGraph) -> NavMeshWallIndex:
    sig = (graph.cache_key, graph.poly_count, graph.vert_count)
    alive: list[tuple[weakref.ref[NavMeshGraph], tuple[Any, ...], NavMeshWallIndex]] = []
    hit: NavMeshWallIndex | None = None
    for ref, cached_sig, idx in _WALL_INDEX_CACHE:
        obj = ref()
        if obj is None:
            continue
        alive.append((ref, cached_sig, idx))
        if obj is graph and cached_sig == sig:
            hit = idx
    if hit is not None:
        _WALL_INDEX_CACHE[:] = alive
        return hit
    idx = NavMeshWallIndex(graph)
    alive.append((weakref.ref(graph), sig, idx))
    _WALL_INDEX_CACHE[:] = alive[-8:]
    return idx


def is_segment_walkable_in_graph(
    graph: NavMeshGraph,
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    *,
    comp_id: int | None = None,
    priority_polys: tuple[NavMeshPoly, ...] = (),
    step_m: float = _WALK_SAMPLE_STEP_M,
    min_clearance_m: float = 0.0,
    wall_index: NavMeshWallIndex | None = None,
    extra_obs_local: tuple[tuple[float, float, float, float], ...] = (),
) -> bool:
    """Return True iff every sample on ``a -> b`` stays inside NavMesh, wall clearance, & PropNPCs."""
    seg_len = dist3(a, b)
    if seg_len <= 0.12:
        return True
    steps = max(2, min(96, int(math.ceil(seg_len / max(0.15, step_m)))))
    min_x, max_x = min(a[0], b[0]) - _WALK_EDGE_EPS_M, max(a[0], b[0]) + _WALK_EDGE_EPS_M
    min_y, max_y = min(a[1], b[1]) - 0.65, max(a[1], b[1]) + 0.65
    min_z, max_z = min(a[2], b[2]) - _WALK_EDGE_EPS_M, max(a[2], b[2]) + _WALK_EDGE_EPS_M
    w_idx = wall_index if (min_clearance_m > 0.0 and wall_index is not None) else (
        get_navmesh_wall_index(graph) if min_clearance_m > 0.0 else None
    )
    nearby_polys: list[NavMeshPoly] | None = None
    comp_map = graph.poly_component

    for k in range(1, steps):
        u = k / steps
        sx = a[0] + (b[0] - a[0]) * u
        sy = a[1] + (b[1] - a[1]) * u
        sz = a[2] + (b[2] - a[2]) * u
        if w_idx is not None and w_idx.point_wall_clearance_xz(sx, sz, py=sy) < min_clearance_m:
            return False
        for ox, oy, oz, rr in extra_obs_local:
            if abs(sy - oy) <= _PROP_NPC_VERT_M and ((sx - ox) ** 2 + (sz - oz) ** 2) < (rr * rr):
                return False
        hit = any(_point_walkable_in_poly(sx, sy, sz, poly) for poly in priority_polys)
        if hit:
            continue
        if nearby_polys is None:
            prio_keys = {p.poly_key for p in priority_polys}
            nearby_polys = [
                poly for pkey, poly in graph.polys.items()
                if pkey not in prio_keys
                and (comp_id is None or comp_map.get(pkey) == comp_id)
                and not (
                    poly.bmax[0] < min_x or poly.bmin[0] > max_x
                    or poly.bmax[2] < min_z or poly.bmin[2] > max_z
                    or poly.bmax[1] < min_y or poly.bmin[1] > max_y
                )
            ]
        if not any(_point_walkable_in_poly(sx, sy, sz, poly) for poly in nearby_polys):
            return False
    return True


def inset_portal_edge(
    va: tuple[float, float, float], vb: tuple[float, float, float],
    *, inset_a: bool = True, inset_b: bool = True,
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """Apply centerline bias: ``W<=2.6`` -> midpoint ``M``; ``W>2.6`` -> dynamic inset; 1-wall -> ``0.42*W``."""
    dx, dy, dz = vb[0] - va[0], vb[1] - va[1], vb[2] - va[2]
    w = math.sqrt(dx * dx + dy * dy + dz * dz)
    mid = ((va[0] + vb[0]) * 0.5, (va[1] + vb[1]) * 0.5, (va[2] + vb[2]) * 0.5)
    if w <= 0.30:
        return mid, mid
    if not inset_a and not inset_b:
        return va, vb
    if inset_a and inset_b:
        if w <= 2.6:
            return mid, mid
        inset = min(1.85, max(0.95, 0.38 * w))
        max_each = max(0.0, (w - max(0.24, w * 0.24)) * 0.5)
        fa = fb = min(inset, max_each) / w
    elif inset_a:
        fa, fb = min(1.50, 0.42 * w) / w, 0.0
    else:
        fa, fb = 0.0, min(1.50, 0.42 * w) / w
    return (va[0] + dx * fa, va[1] + dy * fa, va[2] + dz * fa), (vb[0] - dx * fb, vb[1] - dy * fb, vb[2] - dz * fb)


def relax_funnel_corners(
    graph: NavMeshGraph,
    pts: list[tuple[float, float, float]],
    wall_index: NavMeshWallIndex,
    *,
    comp_id: int | None,
    priority_polys: tuple[NavMeshPoly, ...],
    start_req_clr: float,
    extra_obs_local: tuple[tuple[float, float, float, float], ...] = (),
) -> list[tuple[float, float, float]]:
    """1-pass corner relaxation shifting turning vertices away from inner wall corners up to ``min(1.5m, half_w)``."""
    if len(pts) < 3:
        return pts
    out = list(pts)
    for i in range(1, len(out) - 1):
        prev_p, cur_p, nxt_p = out[i - 1], out[i], out[i + 1]
        if abs(cur_p[1] - prev_p[1]) >= 0.45 or abs(nxt_p[1] - cur_p[1]) >= 0.45:
            continue
        u_in = _norm_xz(cur_p[0] - prev_p[0], cur_p[2] - prev_p[2])
        u_out = _norm_xz(nxt_p[0] - cur_p[0], nxt_p[2] - cur_p[2])
        if u_in is None or u_out is None:
            continue
        cos_b = max(-1.0, min(1.0, u_in[0] * u_out[0] + u_in[1] * u_out[1]))
        if math.degrees(math.acos(cos_b)) < 15.0:
            continue
        bis = _norm_xz(u_in[0] - u_out[0], u_in[1] - u_out[1])
        if bis is None:
            continue
        cur_clr = wall_index.point_wall_clearance_xz(cur_p[0], cur_p[2], py=cur_p[1])
        opp_clr = wall_index.point_wall_clearance_xz(cur_p[0] + bis[0] * 1.2, cur_p[2] + bis[1] * 1.2, py=cur_p[1])
        local_half_w = max(cur_clr, 0.5 * (cur_clr + opp_clr))
        target_clr = min(1.50, local_half_w)
        if cur_clr >= target_clr - 0.05:
            continue
        seg1_clr = start_req_clr if i == 1 else min(cur_clr, 1.20)
        seg2_clr = min(cur_clr, 1.20)
        best_pt, best_clr = cur_p, cur_clr
        for shift in (0.35, 0.65, 0.95, 1.25, 1.50):
            cand_raw = (cur_p[0] + bis[0] * shift, cur_p[1], cur_p[2] + bis[1] * shift)
            hit = _find_nearest_poly_local(graph, cand_raw, max_horiz_m=0.15, max_vert_m=0.5, required_component=comp_id)
            if hit is None or dist_xz(hit[1], cand_raw) > 0.12:
                continue
            cand = hit[1]
            c_clr = wall_index.point_wall_clearance_xz(cand[0], cand[2], py=cand[1])
            if c_clr <= best_clr + 0.05:
                continue
            if not is_segment_walkable_in_graph(
                graph, prev_p, cand, comp_id=comp_id, priority_polys=priority_polys,
                min_clearance_m=seg1_clr, wall_index=wall_index, extra_obs_local=extra_obs_local,
            ):
                continue
            if not is_segment_walkable_in_graph(
                graph, cand, nxt_p, comp_id=comp_id, priority_polys=priority_polys,
                min_clearance_m=seg2_clr, wall_index=wall_index, extra_obs_local=extra_obs_local,
            ):
                continue
            best_pt, best_clr = cand, c_clr
            if best_clr >= target_clr:
                break
        out[i] = best_pt
    return out


def safe_segment_clearance_m(
    wall_index: NavMeshWallIndex,
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    *,
    cap: float = 0.50,
) -> float:
    """Endpoint-aware wall clearance ceiling so counter edges/narrow doorways never fail checks."""
    ca = wall_index.point_wall_clearance_xz(a[0], a[2], py=a[1])
    cb = wall_index.point_wall_clearance_xz(b[0], b[2], py=b[1])
    seg_min = min(ca, cb)
    return 0.0 if seg_min < 0.55 else min(cap, seg_min * 0.80)


def smooth_centerline_chain(
    graph: NavMeshGraph,
    pts: list[tuple[float, float, float]],
    *,
    comp_id: int | None,
    priority_polys: tuple[NavMeshPoly, ...],
    wall_index: NavMeshWallIndex,
    extra_obs_local: tuple[tuple[float, float, float, float], ...] = (),
) -> list[tuple[float, float, float]]:
    """Greedy LOS chord simplification preserving floor/stair slope breaks and centerline clearance."""
    if len(pts) <= 2:
        return list(pts)
    out: list[tuple[float, float, float]] = [pts[0]]
    idx = 0
    n = len(pts)
    while idx < n - 1:
        a = pts[idx]
        best = idx + 1
        for cand in range(n - 1, idx + 1, -1):
            b = pts[cand]
            d_ab = dist_xz(a, b)
            if d_ab > 0.25:
                abx, abz = b[0] - a[0], b[2] - a[2]
                inv_d2 = 1.0 / (d_ab * d_ab)
                if any(
                    abs(pts[m][1] - (a[1] + (b[1] - a[1]) * max(0.0, min(1.0, ((pts[m][0] - a[0]) * abx + (pts[m][2] - a[2]) * abz) * inv_d2)))) > 0.28
                    for m in range(idx + 1, cand)
                ):
                    continue
            elif abs(b[1] - a[1]) > 0.35:
                continue
            ca = wall_index.point_wall_clearance_xz(a[0], a[2], py=a[1])
            cb = wall_index.point_wall_clearance_xz(b[0], b[2], py=b[1])
            seg_min = min(ca, cb)
            req = 0.0 if seg_min < 0.50 else min(0.95, seg_min * 0.80)
            if is_segment_walkable_in_graph(
                graph, a, b, comp_id=comp_id, priority_polys=priority_polys,
                min_clearance_m=req, wall_index=wall_index, extra_obs_local=extra_obs_local,
            ):
                best = cand
                break
        if dist3(out[-1], pts[best]) > 0.15:
            out.append(pts[best])
        idx = best
    if dist3(out[-1], pts[-1]) > 0.05:
        out.append(pts[-1])
    elif len(out) > 1:
        out[-1] = pts[-1]
    return out


def dist_point_to_polyline_3d(
    point_local: tuple[float, float, float],
    pts_local: list[tuple[float, float, float]] | tuple[tuple[float, float, float], ...],
    *,
    max_vert_m: float = 1.8,
) -> float:
    """Minimum horizontal distance from ``point_local`` to same-floor polyline segments."""
    best = float('inf')
    px, py, pz = point_local
    for i in range(len(pts_local) - 1):
        ax, ay, az = pts_local[i]
        bx, by, bz = pts_local[i + 1]
        abx, aby, abz = bx - ax, by - ay, bz - az
        denom = abx * abx + abz * abz
        u = 0.0 if denom <= 1e-8 else max(0.0, min(1.0, ((px - ax) * abx + (pz - az) * abz) / denom))
        if abs(py - (ay + aby * u)) > max_vert_m:
            continue
        d = math.hypot(px - (ax + abx * u), pz - (az + abz * u))
        if d < best:
            best = d
    return best


def trim_passed_polyline_3d(
    point_local: tuple[float, float, float],
    pts_local: list[tuple[float, float, float]],
    *,
    max_vert_m: float = 1.6,
) -> list[tuple[float, float, float]]:
    """Drop already-passed leading segments along a cached 3D corridor without floor jumps."""
    if len(pts_local) <= 2:
        return pts_local
    px, py, pz = point_local
    best_seg = 0
    best_d = float('inf')
    for i in range(len(pts_local) - 1):
        ax, ay, az = pts_local[i]
        bx, by, bz = pts_local[i + 1]
        abx, aby, abz = bx - ax, by - ay, bz - az
        denom = abx * abx + abz * abz
        u = 0.0 if denom <= 1e-8 else max(0.0, min(1.0, ((px - ax) * abx + (pz - az) * abz) / denom))
        cy = ay + aby * u
        if abs(py - cy) > max_vert_m:
            continue
        d = math.hypot(px - (ax + abx * u), pz - (az + abz * u)) + abs(py - cy) * 0.4
        if d < best_d - 0.10 or (abs(d - best_d) <= 0.10 and i > best_seg):
            best_d = d
            best_seg = i
    return pts_local[best_seg:]


def insert_gate_stair_anchors(
    graph: NavMeshGraph,
    pts: list[tuple[float, float, float]],
    corridor: list[tuple[tuple[int, int], tuple[float, float, float] | None, tuple[float, float, float] | None]],
    wall_index: NavMeshWallIndex,
    *,
    comp_id: int | None,
    priority_polys: tuple[NavMeshPoly, ...],
    extra_obs_local: tuple[tuple[float, float, float, float], ...] = (),
) -> list[tuple[float, float, float]]:
    """Insert perpendicular ``A_in``/``A_out`` anchors ONLY for genuine narrow doorways (<= 2.4m)."""
    if len(pts) < 2 or len(corridor) < 2:
        return pts
    out = list(pts)
    last_gate_m: tuple[float, float, float] | None = None

    def _valid_anchor(
        cand: tuple[float, float, float], a: tuple[float, float, float], b: tuple[float, float, float],
        min_clr: float, clr_m: float,
    ) -> tuple[float, float, float] | None:
        ab = _norm_xz(b[0] - a[0], b[2] - a[2])
        ac = _norm_xz(cand[0] - a[0], cand[2] - a[2])
        cb_u = _norm_xz(b[0] - cand[0], b[2] - cand[2])
        if ab is None or ac is None or cb_u is None:
            return None
        if (ac[0] * ab[0] + ac[1] * ab[1]) < 0.25 or (cb_u[0] * ab[0] + cb_u[1] * ab[1]) < 0.25:
            return None
        if (ac[0] * cb_u[0] + ac[1] * cb_u[1]) < 0.15:
            return None
        if dist_xz(a, cand) < 0.65 or dist_xz(cand, b) < 0.65:
            return None
        hit = _find_nearest_poly_local(graph, cand, max_horiz_m=0.20, max_vert_m=0.6, required_component=comp_id)
        if hit is None or dist_xz(hit[1], cand) > 0.18:
            return None
        pt = hit[1]
        c_pt = wall_index.point_wall_clearance_xz(pt[0], pt[2], py=pt[1])
        if c_pt < min_clr or c_pt < clr_m - 0.05:
            return None
        for seg_a, seg_b in ((a, pt), (pt, b)):
            req = safe_segment_clearance_m(wall_index, seg_a, seg_b, cap=min_clr)
            if not is_segment_walkable_in_graph(
                graph, seg_a, seg_b, comp_id=comp_id, priority_polys=priority_polys,
                min_clearance_m=req, wall_index=wall_index, extra_obs_local=extra_obs_local,
            ):
                return None
        return pt

    for step_idx in range(1, len(corridor)):
        prev_key = corridor[step_idx - 1][0]
        cur_key, va, vb = corridor[step_idx]
        if va is None or vb is None or prev_key not in graph.polys or cur_key not in graph.polys:
            continue
        pp, cp = graph.polys[prev_key], graph.polys[cur_key]
        mid = ((va[0] + vb[0]) * 0.5, (va[1] + vb[1]) * 0.5, (va[2] + vb[2]) * 0.5)
        if last_gate_m is not None and dist3(mid, last_gate_m) < 2.2:
            continue
        fwd_hint = _norm_xz(cp.centroid[0] - pp.centroid[0], cp.centroid[2] - pp.centroid[2])
        if fwd_hint is None:
            continue
        wx_sum = wz_sum = 0.0
        for poly in (pp, cp):
            p_edges = {(_qvert(pva), _qvert(pvb)) for _d, pva, pvb in poly.neighbors} | {
                (_qvert(pvb), _qvert(pva)) for _d, pva, pvb in poly.neighbors
            }
            for vi in range(len(poly.verts)):
                e0, e1 = poly.verts[vi], poly.verts[(vi + 1) % len(poly.verts)]
                if (_qvert(e0), _qvert(e1)) in p_edges:
                    continue
                eu = _norm_xz(e1[0] - e0[0], e1[2] - e0[2])
                if eu is not None:
                    sgn = 1.0 if (eu[0] * fwd_hint[0] + eu[1] * fwd_hint[1]) >= 0.0 else -1.0
                    elen = dist_xz(e0, e1)
                    wx_sum += eu[0] * sgn * elen
                    wz_sum += eu[1] * sgn * elen
        n_gate = _norm_xz(wx_sum, wz_sum) or fwd_hint
        t_gate = (-n_gate[1], n_gate[0])
        w_proj = abs((vb[0] - va[0]) * t_gate[0] + (vb[2] - va[2]) * t_gate[1])
        if not (0.35 <= w_proj <= 2.4):
            continue
        clr_m = wall_index.point_wall_clearance_xz(mid[0], mid[2], py=mid[1])
        clr_before = wall_index.point_wall_clearance_xz(mid[0] - n_gate[0] * 1.5, mid[2] - n_gate[1] * 1.5, py=mid[1])
        clr_after = wall_index.point_wall_clearance_xz(mid[0] + n_gate[0] * 1.5, mid[2] + n_gate[1] * 1.5, py=mid[1])
        width_exp = (2.0 * max(clr_before, clr_after) - min(w_proj, 2.0 * clr_m + 0.25)) >= _GATE_WIDTH_EXPANSION_M
        if not width_exp:
            continue

        d_align = max(0.8, min(1.5, 0.55 * w_proj))
        min_clr = min(0.75, max(0.15, max(0.45, w_proj * 0.5, clr_m) - 0.15))
        match_i = min(range(len(out)), key=lambda idx: dist_xz(out[idx], mid) + abs(out[idx][1] - mid[1]) * 2.0)
        if 0 < match_i < len(out) - 1 and dist_xz(out[match_i], mid) <= max(1.0, w_proj * 0.5 + 0.3):
            prev_p, gate_p, nxt_p = out[match_i - 1], out[match_i], out[match_i + 1]
            trav = _norm_xz(nxt_p[0] - prev_p[0], nxt_p[2] - prev_p[2])
            ng = n_gate if (trav is None or (n_gate[0] * trav[0] + n_gate[1] * trav[1]) >= 0.0) else (-n_gate[0], -n_gate[1])
            in_dir = _norm_xz(gate_p[0] - prev_p[0], gate_p[2] - prev_p[2])
            out_dir = _norm_xz(nxt_p[0] - gate_p[0], nxt_p[2] - gate_p[2])
            ins_in = ins_out = None
            if in_dir is not None and dist_xz(prev_p, gate_p) >= d_align + 0.65:
                if math.degrees(math.acos(max(-1.0, min(1.0, in_dir[0] * ng[0] + in_dir[1] * ng[1])))) >= _GATE_OBLIQUE_MIN_DEG:
                    ins_in = _valid_anchor((gate_p[0] - ng[0] * d_align, gate_p[1], gate_p[2] - ng[1] * d_align), prev_p, gate_p, min_clr, clr_m)
            if out_dir is not None and dist_xz(gate_p, nxt_p) >= d_align + 0.65:
                if math.degrees(math.acos(max(-1.0, min(1.0, out_dir[0] * ng[0] + out_dir[1] * ng[1])))) >= _GATE_OBLIQUE_MIN_DEG:
                    ins_out = _valid_anchor((gate_p[0] + ng[0] * d_align, gate_p[1], gate_p[2] + ng[1] * d_align), gate_p, nxt_p, min_clr, clr_m)
            if ins_out is not None:
                out.insert(match_i + 1, ins_out)
            if ins_in is not None:
                out.insert(match_i, ins_in)
            if ins_in is not None or ins_out is not None:
                last_gate_m = mid
        else:
            # Straight-pulled chord crossed gate obliquely: insert (A_in, M, A_out) on crossing segment
            for si in range(len(out) - 1):
                a, b = out[si], out[si + 1]
                cp_seg, u_seg = closest_point_on_seg_3d(mid, a, b)
                if not (0.12 <= u_seg <= 0.88) or dist_xz(cp_seg, mid) > max(1.0, w_proj * 0.5):
                    continue
                s_dir = _norm_xz(b[0] - a[0], b[2] - a[2])
                if s_dir is None:
                    continue
                ng = n_gate if (n_gate[0] * s_dir[0] + n_gate[1] * s_dir[1]) >= 0.0 else (-n_gate[0], -n_gate[1])
                ang = math.degrees(math.acos(max(-1.0, min(1.0, s_dir[0] * ng[0] + s_dir[1] * ng[1]))))
                if ang < _GATE_OBLIQUE_MIN_DEG:
                    continue
                hit_m = _find_nearest_poly_local(graph, mid, max_horiz_m=0.25, max_vert_m=0.6, required_component=comp_id)
                gate_m = hit_m[1] if hit_m is not None else mid
                ins_in = _valid_anchor((gate_m[0] - ng[0] * d_align, gate_m[1], gate_m[2] - ng[1] * d_align), a, gate_m, min_clr, clr_m) if dist_xz(a, gate_m) >= d_align + 0.5 else None
                ins_out = _valid_anchor((gate_m[0] + ng[0] * d_align, gate_m[1], gate_m[2] + ng[1] * d_align), gate_m, b, min_clr, clr_m) if dist_xz(gate_m, b) >= d_align + 0.5 else None
                if ins_in is not None or ins_out is not None:
                    ins = [p for p in (ins_in, gate_m, ins_out) if p is not None]
                    out[si + 1:si + 1] = ins
                    last_gate_m = mid
                break
    return out


def should_advance_waypoint_3d(
    player_local: tuple[float, float, float],
    prev_pt: tuple[float, float, float] | None,
    cand: tuple[float, float, float],
    nxt: tuple[float, float, float],
    *,
    is_stair: bool,
    segment_ok_fn: Callable[[tuple[float, float, float], tuple[float, float, float]], bool],
) -> bool:
    """Monotonic 3D arc-length stair progression or flat half-space corridor advance."""
    from .onfoot_wedge import should_advance_waypoint_halfspace

    return should_advance_waypoint_halfspace(
        player_local, prev_pt, cand, nxt, is_stair=is_stair, segment_ok_fn=segment_ok_fn,
    )


def quantize_prop_npc_obstacles(
    dynamic_obstacles: tuple[tuple[float, float, float, float], ...],
    *,
    world_to_local_fn: Callable[[tuple[float, float, float]], tuple[float, float, float]],
    ref_local: tuple[float, float, float],
    goal_local: tuple[float, float, float],
    forward_seg_end_local: tuple[float, float, float] | None = None,
) -> tuple[tuple[float, float, float, float], ...]:
    """Quantize PropNPC cylinders to ``0.5m`` and keep only those intersecting the forward ``10m`` path."""
    if not dynamic_obstacles:
        return ()
    end_pt = forward_seg_end_local or goal_local
    sx, sy, sz = ref_local
    ex, ey, ez = end_pt
    dx, dz = ex - sx, ez - sz
    seg_h = math.hypot(dx, dz)
    ux, uz = (dx / seg_h, dz / seg_h) if seg_h > 1e-4 else (0.0, 1.0)
    fwd_lim = min(_PROP_NPC_FORWARD_M, seg_h) if seg_h > 1e-4 else _PROP_NPC_FORWARD_M
    seen_q: set[tuple[int, int, int]] = set()
    out: list[tuple[float, float, float, float]] = []
    for ox, oy, oz, rad in dynamic_obstacles:
        if not all(math.isfinite(v) for v in (ox, oy, oz, rad)):
            continue
        q_w = (round(ox / _PROP_NPC_QUANT_M) * _PROP_NPC_QUANT_M, round(oy / _PROP_NPC_QUANT_M) * _PROP_NPC_QUANT_M, round(oz / _PROP_NPC_QUANT_M) * _PROP_NPC_QUANT_M)
        lx, ly, lz = world_to_local_fn(q_w)
        if abs(ly - sy) > _PROP_NPC_VERT_M:
            continue
        if dist3((lx, ly, lz), goal_local) < _PROP_NPC_GOAL_IGNORE_M:
            continue
        rr = max(0.35, float(rad)) + 0.42
        proj = (lx - sx) * ux + (lz - sz) * uz
        if proj < -rr or proj > fwd_lim + rr:
            continue
        qk = (int(round(lx / _PROP_NPC_QUANT_M)), int(round(ly / _PROP_NPC_QUANT_M)), int(round(lz / _PROP_NPC_QUANT_M)))
        if qk in seen_q:
            continue
        seen_q.add(qk)
        out.append((lx, ly, lz, rr))
    return tuple(out)


def classify_segment_cue(
    player_local: tuple[float, float, float],
    active_local: tuple[float, float, float],
    following_local: tuple[float, float, float] | None,
    active_az_deg: float,
    direct_az_deg: float,
    has_intermediate: bool,
) -> str:
    dy_next = active_local[1] - player_local[1]
    if dy_next >= _STAIR_DELTA_Y_M:
        return 'stairs_up'
    if dy_next <= -_STAIR_DELTA_Y_M:
        return 'stairs_down'
    if following_local is not None:
        dy_after = following_local[1] - active_local[1]
        if dy_after >= _STAIR_DELTA_Y_M and dist_xz(player_local, active_local) <= 6.0:
            return 'stairs_up'
        if dy_after <= -_STAIR_DELTA_Y_M and dist_xz(player_local, active_local) <= 6.0:
            return 'stairs_down'
    if not has_intermediate:
        return 'straight'
    active_az = angle_diff_deg(active_az_deg, 0.0)
    direct_az = angle_diff_deg(direct_az_deg, 0.0)
    diff = angle_diff_deg(active_az, direct_az)
    if abs(direct_az) > 105.0:
        return 'around_corner'
    if diff <= -_DETOUR_ANGLE_DIFF_DEG and active_az < 0.0:
        return 'turn_left'
    if diff >= _DETOUR_ANGLE_DIFF_DEG and active_az > 0.0:
        return 'turn_right'
    return 'around_corner'
