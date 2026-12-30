"""Proactive clearance-weighted A* + Pure Pursuit router over live fPhysics 2.5D heightfields.

Routes blind players down the dead center of Hangar staircases, doorways, crates, ship
bellies, and landing-gear aisles for any ship and any hangar without hardcoded geometry,
and supplies slope-following forward/left/right clearance probes for the 1D Lead-Guide beacon.
"""
from __future__ import annotations

import heapq
import math
from typing import Any

from native.hubs.humanoid_state.physics_grid_reader import MAX_STEP_Y_M, PhysicsNavGrid
from native.hubs.humanoid_state.views import OnFootPlayerPose, OnFootTarget
from native.hubs.humanoid_state.world_reader import project_target_to_player_frame
from .onfoot_guidance import (
    PathGuidance,
    angle_diff_deg as _angle_diff_deg,
    classify_segment_cue as _classify_segment_cue,
    should_advance_waypoint_3d,
)
from .onfoot_obstacle_grid import compute_pure_pursuit_target

_MAX_ASTAR_EXPANSIONS = 48000
_ASTAR_HEURISTIC_WEIGHT = 2.0
_FAILED_CACHE_MOVE_RESET_M = 2.5
_WALL_SCRAPE_ENDPOINT_CELLS_SQ = 4
_CENTERLINE_TARGET_CLR_M = 2.25
_CENTERLINE_WEIGHT = 1.6
_WALL_SCRAPE_CLR_M = 0.74
_WALL_SCRAPE_PENALTY = 4.0
_DYNAMIC_OBS_PENALTY = 28.0
_DYNAMIC_OBS_PAD_M = 0.42
_GOAL_OBS_IGNORE_M = 1.25
_SAFE_SEG_STEP_M = 0.35
_DETOUR_ANGLE_DIFF_DEG = 18.0
_CACHE_MAX_OFF_CORRIDOR_M = 1.85
_DIRS_8: tuple[tuple[int, int, float], ...] = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, 1.41421356),
    (1, -1, 1.41421356),
    (-1, 1, 1.41421356),
    (-1, -1, 1.41421356),
)


def _dist3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _dist_xz(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.hypot(a[0] - b[0], a[2] - b[2])


def _project_dynamic_obstacles_local(
    grid: PhysicsNavGrid,
    dynamic_obstacles: tuple[tuple[float, float, float, float], ...],
    goal_local: tuple[float, float, float],
) -> list[tuple[float, float, float, float]]:
    """Project live dynamic obstacle cylinders into grid-local coordinates, excluding goal target."""
    out: list[tuple[float, float, float, float]] = []
    gx, gy, gz = goal_local
    for ox, oy, oz, rad in dynamic_obstacles:
        if not all(math.isfinite(v) for v in (ox, oy, oz, rad)):
            continue
        lx, ly, lz = grid.world_to_local((ox, oy, oz))
        if math.hypot(lx - gx, lz - gz) < _GOAL_OBS_IGNORE_M and abs(ly - gy) <= 2.5:
            continue
        out.append((lx, ly, lz, max(0.35, float(rad)) + _DYNAMIC_OBS_PAD_M))
    return out


def _hits_extra_obs(
    px: float,
    py: float,
    pz: float,
    extra_obs_local: list[tuple[float, float, float, float]],
) -> bool:
    for ox, oy, oz, r in extra_obs_local:
        if abs(py - oy) <= 2.2 and ((px - ox) ** 2 + (pz - oz) ** 2) < (r * r):
            return True
    return False


def is_physics_segment_safe(
    grid: PhysicsNavGrid,
    a_local: tuple[float, float, float],
    b_local: tuple[float, float, float],
    *,
    min_clearance_m: float = 0.0,
    extra_obs_local: list[tuple[float, float, float, float]] | None = None,
    step_m: float = _SAFE_SEG_STEP_M,
) -> bool:
    """Return True iff chord ``a_local -> b_local`` stays walkable, step-continuous, and clearance-safe."""
    seg_h = _dist_xz(a_local, b_local)
    if seg_h <= 0.12:
        return abs(b_local[1] - a_local[1]) <= MAX_STEP_Y_M
    inv_c = 1.0 / grid.cell_m
    steps = max(2, min(600, int(math.ceil(seg_h / max(0.2, step_m)))))
    cur_y = a_local[1]
    prev_ix = int(math.floor(a_local[0] * inv_c))
    prev_iz = int(math.floor(a_local[2] * inv_c))

    for k in range(1, steps + 1):
        u = k / steps
        sx = a_local[0] + (b_local[0] - a_local[0]) * u
        sz = a_local[2] + (b_local[2] - a_local[2]) * u
        ix = int(math.floor(sx * inv_c))
        iz = int(math.floor(sz * inv_c))
        # Guard against diagonal corner-cuts across missing/elevated cardinal cells
        if ix != prev_ix and iz != prev_iz:
            if (
                grid.find_layer_in_column(ix, prev_iz, cur_y, max_dy=MAX_STEP_Y_M) is None
                or grid.find_layer_in_column(prev_ix, iz, cur_y, max_dy=MAX_STEP_Y_M) is None
            ):
                return False
        hit = grid.find_layer_in_column(ix, iz, cur_y, max_dy=MAX_STEP_Y_M)
        if hit is None:
            return False
        ny = grid.cells[hit]
        if k < steps and min_clearance_m > 0.0 and grid.clearance.get(hit, 0.0) < min_clearance_m:
            return False
        if extra_obs_local and k < steps and _hits_extra_obs(sx, ny, sz, extra_obs_local):
            return False
        cur_y = ny
        prev_ix, prev_iz = ix, iz
    return abs(cur_y - b_local[1]) <= MAX_STEP_Y_M + 0.15


def _resolve_physics_goal_cell(
    grid: PhysicsNavGrid,
    goal_local: tuple[float, float, float],
    target: OnFootTarget | None = None,
) -> tuple[int, int, int] | None:
    """Prefer exact cell or front-of-doorway apron cell for wall-recessed elevator buttons."""
    direct = grid.find_nearest_cell(goal_local, max_horiz_m=0.8, max_vert_m=1.8)
    if direct is not None:
        return direct
    if target is not None and getattr(target, 'category', '') == 'elevator':
        for back_m in (1.5, 2.0, 2.5, 3.0, 3.5, 4.0):
            cand = grid.find_nearest_cell(
                (goal_local[0], goal_local[1], goal_local[2] - back_m),
                max_horiz_m=0.65,
                max_vert_m=1.8,
            )
            if cand is not None:
                return cand
    return grid.find_nearest_cell(goal_local, max_horiz_m=6.0, max_vert_m=3.5)


def find_physics_grid_path(
    grid: PhysicsNavGrid,
    start_local: tuple[float, float, float],
    goal_local: tuple[float, float, float],
    *,
    extra_obs_local: list[tuple[float, float, float, float]] | None = None,
    goal_cell: tuple[int, int, int] | None = None,
) -> list[tuple[int, int, int]] | None:
    """Run clearance-weighted 8-connected A* over ``PhysicsNavGrid``."""
    sc = grid.find_nearest_cell(start_local, max_horiz_m=4.5, max_vert_m=3.0)
    gc = goal_cell if goal_cell is not None else grid.find_nearest_cell(goal_local, max_horiz_m=6.0, max_vert_m=3.5)
    if sc is None or gc is None:
        return None
    if sc == gc:
        return [sc]

    cell_m = grid.cell_m
    cells = grid.cells
    clearance = grid.clearance
    col_layers = grid.col_layers
    gx, gz = gc[0], gc[1]
    sx_c, sz_c = sc[0], sc[1]
    hw_c = cell_m * _ASTAR_HEURISTIC_WEIGHT
    extra = extra_obs_local or []

    g_score: dict[tuple[int, int, int], float] = {sc: 0.0}
    came: dict[tuple[int, int, int], tuple[int, int, int]] = {}
    closed: set[tuple[int, int, int]] = set()
    tie = 0
    h0 = math.hypot(gx - sx_c, gz - sz_c) * hw_c
    heap: list[tuple[float, int, tuple[int, int, int]]] = [(h0, tie, sc)]
    expansions = 0

    while heap and expansions < _MAX_ASTAR_EXPANSIONS:
        _f, _t, cur = heapq.heappop(heap)
        if cur in closed:
            continue
        if cur == gc:
            chain: list[tuple[int, int, int]] = [cur]
            node = cur
            while node in came:
                node = came[node]
                chain.append(node)
            chain.reverse()
            return chain
        closed.add(cur)
        expansions += 1
        ix, iz, _l = cur
        cy = cells[cur]
        cg = g_score[cur]
        card_ok_x: dict[int, bool] = {}
        card_ok_z: dict[int, bool] = {}

        for dx, dz, step in _DIRS_8:
            nx, nz = ix + dx, iz + dz
            col = col_layers.get((nx, nz))
            if not col:
                continue
            if dx != 0 and dz != 0:
                ok_x = card_ok_x.get(dx)
                if ok_x is None:
                    cx_col = col_layers.get((ix + dx, iz))
                    ok_x = bool(cx_col and any(abs(cells[(ix + dx, iz, nl)] - cy) <= MAX_STEP_Y_M for nl in cx_col))
                    card_ok_x[dx] = ok_x
                if not ok_x:
                    continue
                ok_z = card_ok_z.get(dz)
                if ok_z is None:
                    cz_col = col_layers.get((ix, iz + dz))
                    ok_z = bool(cz_col and any(abs(cells[(ix, iz + dz, nl)] - cy) <= MAX_STEP_Y_M for nl in cz_col))
                    card_ok_z[dz] = ok_z
                if not ok_z:
                    continue
            near_endpoint = (
                ((nx - gx) ** 2 + (nz - gz) ** 2) <= _WALL_SCRAPE_ENDPOINT_CELLS_SQ
                or ((nx - sx_c) ** 2 + (nz - sz_c) ** 2) <= _WALL_SCRAPE_ENDPOINT_CELLS_SQ
            )
            for nidx in col:
                nb = (nx, nz, nidx)
                if nb in closed:
                    continue
                ny = cells[nb]
                if abs(ny - cy) > MAX_STEP_Y_M:
                    continue
                clr = clearance.get(nb, 0.0)
                clr_pen = (_CENTERLINE_TARGET_CLR_M - clr) * _CENTERLINE_WEIGHT if clr < _CENTERLINE_TARGET_CLR_M else 0.0
                if clr < _WALL_SCRAPE_CLR_M and not near_endpoint:
                    clr_pen += _WALL_SCRAPE_PENALTY
                if extra and nb != gc and nb != sc:
                    wx = (nx + 0.5) * cell_m
                    wz = (nz + 0.5) * cell_m
                    if _hits_extra_obs(wx, ny, wz, extra):
                        clr_pen += _DYNAMIC_OBS_PENALTY
                tg = cg + step * cell_m + clr_pen
                if tg < g_score.get(nb, float('inf')):
                    g_score[nb] = tg
                    came[nb] = cur
                    tie += 1
                    h = math.hypot(gx - nx, gz - nz) * hw_c
                    heapq.heappush(heap, (tg + h, tie, nb))
    return None


def _stair_chord_ok(
    pts: list[tuple[float, float, float]],
    idx: int,
    cand: int,
) -> bool:
    """Keep staircase entry/exit landings explicit so stair voice cues fire cleanly."""
    dy_span = abs(pts[cand][1] - pts[idx][1])
    if dy_span < 0.35:
        return True
    ys_mid = [pts[j][1] for j in range(idx, cand + 1)]
    if max(ys_mid) - min(ys_mid) > dy_span + 0.30:
        return False
    if abs(pts[idx + 1][1] - pts[idx][1]) < 0.08 or abs(pts[cand][1] - pts[cand - 1][1]) < 0.08:
        return False
    return True


def _segment_req_clearance(clrs: list[float], idx: int, cand: int) -> float:
    """Compute required clearance for string-pulling chord ``idx -> cand``."""
    seg_min_clr = min(clrs[idx:cand + 1])
    if seg_min_clr >= _WALL_SCRAPE_CLR_M:
        req_clr = min(seg_min_clr, max(0.74, min(1.50, seg_min_clr - 0.30)))
    else:
        req_clr = 0.0
    if idx == 0:
        start_clr = clrs[0]
        req_clr = 0.0 if start_clr < 0.70 else min(req_clr, min(start_clr * 0.9, 1.15))
    return req_clr


def compute_adaptive_physics_lookahead_m(on_stairs: bool, corridor_clr_m: float) -> float:
    """Scale Pure Pursuit lookahead from 3.6m (tight) to 6.5m (wide open); keep 2.2m on stairs."""
    if on_stairs:
        return 2.2
    if corridor_clr_m >= 2.2:
        return 6.5
    if corridor_clr_m <= 1.4:
        return 3.6
    return round(3.6 + (corridor_clr_m - 1.4) / 0.8 * (6.5 - 3.6), 2)


def smooth_physics_grid_path(
    grid: PhysicsNavGrid,
    cell_chain: list[tuple[int, int, int]],
    *,
    extra_obs_local: list[tuple[float, float, float, float]] | None = None,
) -> list[tuple[float, float, float]]:
    """Collapse collinear cells via clearance-preserving string pulling (never cuts railings/crates)."""
    if not cell_chain:
        return []
    pts = [grid.cell_center_local(k) for k in cell_chain]
    if len(pts) <= 2:
        return pts
    clrs = [grid.clearance.get(k, 0.0) for k in cell_chain]

    out: list[tuple[float, float, float]] = [pts[0]]
    out_clrs: list[float] = [clrs[0]]
    idx = 0
    n = len(pts)
    stride = 8
    while idx < n - 1:
        def _cand_safe(cand: int) -> bool:
            if not _stair_chord_ok(pts, idx, cand):
                return False
            return is_physics_segment_safe(
                grid, pts[idx], pts[cand],
                min_clearance_m=_segment_req_clearance(clrs, idx, cand),
                extra_obs_local=extra_obs_local,
            )

        best = idx + 1
        max_cand = min(n - 1, idx + 240)
        if max_cand > idx + 1 and _cand_safe(max_cand):
            best = max_cand
        elif max_cand > idx + 1:
            coarse_hit: int | None = None
            for cand in range(max_cand - 1, idx + 1, -stride):
                if _cand_safe(cand):
                    coarse_hit = cand
                    break
            if coarse_hit is not None:
                best = coarse_hit
                hi = min(max_cand - 1, coarse_hit + stride - 1)
                for cand in range(coarse_hit + 1, hi + 1):
                    if _cand_safe(cand):
                        best = cand
                    else:
                        break
            else:
                scan_hi = min(max_cand - 1, idx + stride)
                for cand in range(scan_hi, idx + 1, -1):
                    if _cand_safe(cand):
                        best = cand
                        break
        if _dist3(out[-1], pts[best]) > 0.15:
            out.append(pts[best])
            out_clrs.append(clrs[best])
        idx = best
    if _dist3(out[-1], pts[-1]) > 0.10:
        out.append(pts[-1])
        out_clrs.append(clrs[-1])

    # Pass 2: greedily drop redundant flat-deck dogleg vertices while preserving stair transitions
    if len(out) >= 3:
        reduced: list[tuple[float, float, float]] = [out[0]]
        i = 0
        m = len(out)
        while i < m - 1:
            best_j = i + 1
            for j in range(m - 1, i + 1, -1):
                ys = [out[k][1] for k in range(i, j + 1)]
                if max(ys) - min(ys) >= 0.35:
                    continue
                min_vc = min(out_clrs[i:j + 1])
                if min_vc >= _WALL_SCRAPE_CLR_M:
                    req2 = min(min_vc, max(0.74, min(1.35, min_vc - 0.20)))
                else:
                    req2 = 0.0
                if i == 0:
                    start_vc = out_clrs[0]
                    req2 = 0.0 if start_vc < 0.70 else min(req2, min(start_vc * 0.9, 1.15))
                if is_physics_segment_safe(
                    grid, out[i], out[j], min_clearance_m=req2, extra_obs_local=extra_obs_local,
                ):
                    best_j = j
                    break
            reduced.append(out[best_j])
            i = best_j
        return reduced
    return out


def probe_physics_grid_clearance(
    grid: PhysicsNavGrid | None,
    pose: OnFootPlayerPose | None,
    *,
    max_dist_m: float = 3.5,
    step_m: float = 0.45,
) -> tuple[float | None, float | None, float | None]:
    """Probe slope-following ``(forward_m, left_m, right_m)`` clearance on ``PhysicsNavGrid``."""
    if grid is None or pose is None or not grid.cells:
        return None, None, None
    if not grid.contains_world_point(pose.world_pos, margin_m=4.0):
        return None, None, None
    p_loc = grid.world_to_local(pose.world_pos)
    start_cell = grid.find_nearest_cell(p_loc, max_horiz_m=2.0, max_vert_m=1.6)
    if start_cell is None:
        return None, None, None

    inv_c = 1.0 / grid.cell_m
    start_y = grid.cells[start_cell]
    px, py, pz = pose.world_pos
    rx, ry, rz = pose.right
    fx, fy, fz = pose.forward
    dirs = ((fx, fy, fz), (-rx, -ry, -rz), (rx, ry, rz))
    steps = max(1, int(math.floor(max_dist_m / max(0.2, step_m))))

    out: list[float | None] = []
    for dx, dy, dz in dirs:
        clear_d = max_dist_m
        cur_y = start_y
        prev_d = 0.0
        prev_ix = start_cell[0]
        prev_iz = start_cell[1]
        for k in range(1, steps + 1):
            d = min(max_dist_m, k * step_m)
            cand_w = (px + dx * d, py + dy * d, pz + dz * d)
            c_loc = grid.world_to_local(cand_w)
            ix = int(math.floor(c_loc[0] * inv_c))
            iz = int(math.floor(c_loc[2] * inv_c))
            if ix != prev_ix and iz != prev_iz:
                if (
                    grid.find_layer_in_column(ix, prev_iz, cur_y, max_dy=MAX_STEP_Y_M) is None
                    or grid.find_layer_in_column(prev_ix, iz, cur_y, max_dy=MAX_STEP_Y_M) is None
                ):
                    clear_d = prev_d
                    break
            hit = grid.find_layer_in_column(ix, iz, cur_y, max_dy=MAX_STEP_Y_M)
            if hit is None:
                clear_d = prev_d
                break
            cur_y = grid.cells[hit]
            prev_d = d
            prev_ix, prev_iz = ix, iz
        out.append(round(clear_d, 2))
    return out[0], out[1], out[2]


def _dist_point_to_polyline_xz(
    pt: tuple[float, float, float], poly: list[tuple[float, float, float]],
) -> float:
    best = float('inf')
    px, _, pz = pt
    for i in range(len(poly) - 1):
        ax, _, az = poly[i]
        bx, _, bz = poly[i + 1]
        abx, abz = bx - ax, bz - az
        denom = abx * abx + abz * abz
        if denom <= 1e-8:
            d = math.hypot(px - ax, pz - az)
        else:
            u = max(0.0, min(1.0, ((px - ax) * abx + (pz - az) * abz) / denom))
            d = math.hypot(px - (ax + abx * u), pz - (az + abz * u))
        if d < best:
            best = d
    return best


def _trim_passed_polyline(
    player_local: tuple[float, float, float],
    pts_local: list[tuple[float, float, float]],
) -> list[tuple[float, float, float]]:
    """Drop already-passed leading segments along a cached corridor without snapping across floors."""
    if len(pts_local) <= 2:
        return pts_local
    px, py, pz = player_local
    best_seg = 0
    best_d = float('inf')
    for i in range(len(pts_local) - 1):
        ax, ay, az = pts_local[i]
        bx, by, bz = pts_local[i + 1]
        abx, aby, abz = bx - ax, by - ay, bz - az
        denom = abx * abx + abz * abz
        u = 0.0 if denom <= 1e-8 else max(0.0, min(1.0, ((px - ax) * abx + (pz - az) * abz) / denom))
        cy = ay + aby * u
        if abs(py - cy) > 1.6:
            continue
        d = math.hypot(px - (ax + abx * u), pz - (az + abz * u)) + abs(py - cy) * 0.4
        if d < best_d - 0.10 or (abs(d - best_d) <= 0.10 and i > best_seg):
            best_d = d
            best_seg = i
    return pts_local[best_seg:]


class PhysicsGridRouter:
    """Stateful clearance-weighted A* + Pure Pursuit router with low-overhead corridor caching."""

    def __init__(self) -> None:
        self._cache_key: tuple[Any, ...] | None = None
        self._cached_pts_local: list[tuple[float, float, float]] = []
        self._failed_cache_key: tuple[Any, ...] | None = None
        self._failed_start_local: tuple[float, float, float] | None = None

    def reset(self) -> None:
        self._cache_key = None
        self._cached_pts_local = []
        self._failed_cache_key = None
        self._failed_start_local = None

    def compute_guidance(
        self,
        grid: PhysicsNavGrid | None,
        pose: OnFootPlayerPose | None,
        target: OnFootTarget | None,
        *,
        dynamic_obstacles: tuple[tuple[float, float, float, float], ...] = (),
    ) -> PathGuidance | None:
        """Compute proactive zero-bump ``PathGuidance`` over ``PhysicsNavGrid`` (or ``None`` to fallback)."""
        if grid is None or pose is None or target is None or target.world_pos is None or not target.has_exact_3d:
            return None
        if not grid.cells or not grid.contains_world_point(pose.world_pos, margin_m=5.0):
            return None
        if not grid.contains_world_point(target.world_pos, margin_m=8.0):
            return None

        player_local = grid.world_to_local(pose.world_pos)
        goal_local = grid.world_to_local(target.world_pos)
        extra_obs = _project_dynamic_obstacles_local(grid, dynamic_obstacles, goal_local)
        obs_sig = tuple((round(o[0] * 2.0) * 0.5, round(o[2] * 2.0) * 0.5) for o in extra_obs[:12])
        goal_cell = _resolve_physics_goal_cell(grid, goal_local, target)
        if goal_cell is None:
            return None
        ckey = (id(grid), target.target_id, goal_cell, obs_sig)

        pts_local: list[tuple[float, float, float]] | None = None
        if (
            self._cache_key == ckey
            and len(self._cached_pts_local) >= 2
            and _dist_point_to_polyline_xz(player_local, self._cached_pts_local) <= _CACHE_MAX_OFF_CORRIDOR_M
        ):
            pts_local = list(self._cached_pts_local)

        if pts_local is None:
            if (
                self._failed_cache_key == ckey
                and self._failed_start_local is not None
                and _dist3(player_local, self._failed_start_local) <= _FAILED_CACHE_MOVE_RESET_M
            ):
                return None
            chain = find_physics_grid_path(
                grid, player_local, goal_local, extra_obs_local=extra_obs, goal_cell=goal_cell,
            )
            if not chain:
                self._failed_cache_key = ckey
                self._failed_start_local = player_local
                return None
            pts_local = smooth_physics_grid_path(grid, chain, extra_obs_local=extra_obs)
            if not pts_local:
                self._failed_cache_key = ckey
                self._failed_start_local = player_local
                return None
            if _dist3(pts_local[-1], goal_local) >= 0.35:
                pts_local.append(goal_local)
            else:
                pts_local[-1] = goal_local
            self._failed_cache_key = None
            self._failed_start_local = None
            self._cache_key = ckey
            self._cached_pts_local = list(pts_local)

        # Trim already-passed cached segments, then advance past reached upcoming waypoints
        if len(pts_local) >= 2:
            pts_local = _trim_passed_polyline(player_local, pts_local)
        start_cell = grid.find_nearest_cell(player_local, max_horiz_m=2.5, max_vert_m=1.8)
        player_clr = grid.clearance.get(start_cell, 0.0) if start_cell is not None else 0.0
        escape_clr = 0.0 if player_clr < 0.70 else min(player_clr * 0.9, 1.15)
        start_idx = 0
        if len(pts_local) >= 2:
            start_idx = 1
            while start_idx < len(pts_local) - 1:
                cand = pts_local[start_idx]
                prev_pt = pts_local[start_idx - 1]
                nxt_pt = pts_local[start_idx + 1]
                is_stair_wp = (
                    abs(cand[1] - prev_pt[1]) >= 0.55
                    or abs(nxt_pt[1] - cand[1]) >= 0.55
                )
                if should_advance_waypoint_3d(
                    player_local,
                    prev_pt,
                    cand,
                    nxt_pt,
                    is_stair=is_stair_wp,
                    segment_ok_fn=lambda a, b: is_physics_segment_safe(
                        grid, a, b, min_clearance_m=escape_clr, extra_obs_local=extra_obs,
                    ),
                ):
                    start_idx += 1
                else:
                    break

        rem_local = pts_local[start_idx:]
        if not rem_local:
            rem_local = [goal_local]
        # Persist trimmed corridor so active_local never jumps backward to passed waypoints
        if self._cache_key == ckey:
            self._cached_pts_local = [pts_local[max(0, start_idx - 1)], *rem_local]
        rem_world = tuple(grid.local_to_world(p) for p in rem_local)
        active_local = rem_local[0]
        following_local = rem_local[1] if len(rem_local) >= 2 else None

        # 2D ballistic visibility wedge + Chebyshev Center over PhysicsNavGrid
        from .onfoot_nav_solution import is_route_sign_inverted
        from .onfoot_wedge import compute_visibility_wedge_polyline

        active_cell = grid.find_nearest_cell(active_local, max_horiz_m=2.0, max_vert_m=1.8)
        active_clr = grid.clearance.get(active_cell, player_clr) if active_cell is not None else player_clr
        corridor_clr = min(player_clr, active_clr)

        def _phys_seg_ok_world(a_w: tuple[float, float, float], b_w: tuple[float, float, float]) -> bool:
            return is_physics_segment_safe(
                grid, grid.world_to_local(a_w), grid.world_to_local(b_w),
                min_clearance_m=escape_clr, extra_obs_local=extra_obs,
            )

        wedge = compute_visibility_wedge_polyline(
            pose.world_pos, pose, rem_world, up_vec=pose.up,
            segment_ok_fn=_phys_seg_ok_world, lateral_clear_m=corridor_clr,
        )
        active_world = wedge.aim_world

        total_dist = _dist3(player_local, active_local) + sum(
            _dist3(rem_local[i], rem_local[i + 1]) for i in range(len(rem_local) - 1)
        )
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
            or is_route_sign_inverted(wp_az, target.azimuth_deg)
        )
        beacon_dist = wp_dist if inter_cnt > 0 else total_dist
        steer_target = OnFootTarget(
            target_id=target.target_id,
            category=target.category,
            kind=target.kind,
            name=target.name,
            role=target.role,
            world_pos=active_world,
            local_xyz=wp_local_xyz,
            distance_m=max(0.1, beacon_dist),
            azimuth_deg=wp_az,
            elevation_deg=wp_el,
            floor_delta_m=wp_local_xyz[1],
            vendor_type=target.vendor_type,
            entity_addr=target.entity_addr,
            has_exact_3d=True,
        )
        return PathGuidance(
            using_navmesh=False,
            steer_target=steer_target,
            waypoints_world=rem_world,
            total_path_distance_m=total_dist,
            next_waypoint_distance_m=wp_dist,
            next_waypoint_azimuth_deg=wp_az,
            intermediate_waypoint_count=inter_cnt,
            segment_cue=cue,
            is_detour=is_detour,
            route_mode='physics_grid',
            wedge_min_az_deg=wedge.wedge_min_az_deg,
            wedge_max_az_deg=wedge.wedge_max_az_deg,
            wedge_half_width_deg=wedge.wedge_half_width_deg,
        )


def compute_physics_grid_guidance(
    grid: PhysicsNavGrid | None,
    pose: OnFootPlayerPose | None,
    target: OnFootTarget | None,
    *,
    dynamic_obstacles: tuple[tuple[float, float, float, float], ...] = (),
) -> PathGuidance | None:
    """Stateless convenience wrapper around ``PhysicsGridRouter.compute_guidance``."""
    return PhysicsGridRouter().compute_guidance(grid, pose, target, dynamic_obstacles=dynamic_obstacles)
