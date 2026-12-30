"""Persistent per-zone 2D obstacle grid A* router and Pure Pursuit corridor lookahead.

Designed specifically for nonvisual 3D walking where natural lateral drift (2-5m over
30m walks) and unmapped Hangar/planet obstacles (such as ship landing gear struts,
cargo crates, or stair railings) occur:

1. ``LocalObstacleGrid`` accumulates every physical blockage detected during the current
   zone visit (using the player's actual WASD movement vector) in a 1.5m local 2D grid
   and runs fast 8-connected A* + line-of-sight smoothing around ALL remembered obstacles
   so the beacon never forgets a landing-gear leg or pulls the player back into it.
2. ``compute_pure_pursuit_target`` computes a dynamic 4.5m-6.5m lookahead carrot point
   along the active path polyline so slight lateral drift smoothly pulls the player back
   onto the corridor centerline instead of drifting sideways into walls or struts.
"""
from __future__ import annotations

from dataclasses import dataclass
import heapq
import math
import time
from typing import Callable

from native.hubs.humanoid_state.views import OnFootPlayerPose, OnFootTarget

_GRID_CELL_M = 1.5
_MAX_GRID_EXPANSIONS = 1600
_MAX_RECORDED_OBSTACLES = 160
_OBSTACLE_INFLATE_RADIUS_M = 1.45
_OBSTACLE_REPEAT_RADIUS_M = 2.4
_MIN_GRID_MARGIN_M = 28.0
_MAX_GRID_SPAN_M = 160.0

_SQRT2 = math.sqrt(2.0)
_DIRS_8: tuple[tuple[int, int, float], ...] = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, _SQRT2),
    (1, -1, _SQRT2),
    (-1, 1, _SQRT2),
    (-1, -1, _SQRT2),
)


def _vsub(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vdot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vcross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vnorm(v: tuple[float, float, float]) -> tuple[float, float, float] | None:
    m = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if m < 1e-5:
        return None
    return (v[0] / m, v[1] / m, v[2] / m)


def _dist3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _dist_xz(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.hypot(a[0] - b[0], a[2] - b[2])


def _closest_point_on_seg_3d(
    p: tuple[float, float, float],
    a: tuple[float, float, float],
    b: tuple[float, float, float],
) -> tuple[tuple[float, float, float], float]:
    abx, aby, abz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    denom = abx * abx + aby * aby + abz * abz
    if denom <= 1e-8:
        return a, 0.0
    u = ((p[0] - a[0]) * abx + (p[1] - a[1]) * aby + (p[2] - a[2]) * abz) / denom
    u = max(0.0, min(1.0, u))
    return (a[0] + abx * u, a[1] + aby * u, a[2] + abz * u), u


def compute_pure_pursuit_target(
    player_pos: tuple[float, float, float],
    polyline: list[tuple[float, float, float]] | tuple[tuple[float, float, float], ...],
    *,
    lookahead_m: float = 5.5,
    sharp_turn_deg: float = 32.0,
    segment_ok_fn: Callable[[tuple[float, float, float], tuple[float, float, float]], bool] | None = None,
) -> tuple[float, float, float]:
    """Compute a Pure Pursuit lookahead target along ``polyline`` (starting near ``player_pos``).

    When walking down a long segment (e.g. a 40m Hangar aisle or 15m Concourse hall),
    projecting onto the segment and looking ``lookahead_m`` ahead pulls a slightly drifting
    player smoothly back to the centerline. Before a sharp corner or vertical transition
    (stairs), lookahead clamps strictly to the corner vertex so corners are never cut.
    """
    if not polyline:
        return player_pos
    if len(polyline) == 1:
        return polyline[0]

    # Find closest segment along the polyline (biasing toward leading segments)
    best_seg = 0
    best_pt = polyline[0]
    best_d = float('inf')
    max_search = min(len(polyline) - 1, 4)
    for i in range(max_search):
        cp, _u = _closest_point_on_seg_3d(player_pos, polyline[i], polyline[i + 1])
        d = _dist3(player_pos, cp)
        if d < best_d:
            best_d = d
            best_seg = i
            best_pt = cp

    # Never advance past a sharp turn or vertical step (> 0.65m) ahead on the polyline
    rem = max(1.0, float(lookahead_m))
    cur = best_pt
    seg_idx = best_seg
    candidate = polyline[-1]

    while seg_idx < len(polyline) - 1:
        nxt = polyline[seg_idx + 1]
        seg_d = _dist3(cur, nxt)
        if seg_d >= rem and seg_d > 1e-4:
            frac = rem / seg_d
            candidate = (
                cur[0] + (nxt[0] - cur[0]) * frac,
                cur[1] + (nxt[1] - cur[1]) * frac,
                cur[2] + (nxt[2] - cur[2]) * frac,
            )
            break
        rem -= seg_d
        cur = nxt
        # Clamp right at the corner vertex if the upcoming bend is sharp or involves stairs
        if seg_idx + 2 < len(polyline):
            after = polyline[seg_idx + 2]
            prev = polyline[seg_idx]
            if abs(nxt[1] - prev[1]) >= 0.65 or abs(after[1] - nxt[1]) >= 0.65:
                candidate = nxt
                break
            v1x, v1z = nxt[0] - prev[0], nxt[2] - prev[2]
            v2x, v2z = after[0] - nxt[0], after[2] - nxt[2]
            m1, m2 = math.hypot(v1x, v1z), math.hypot(v2x, v2z)
            if m1 > 1e-3 and m2 > 1e-3:
                cos_a = max(-1.0, min(1.0, (v1x * v2x + v1z * v2z) / (m1 * m2)))
                if math.degrees(math.acos(cos_a)) >= sharp_turn_deg:
                    candidate = nxt
                    break
        seg_idx += 1
        candidate = nxt

    # If a walkability predicate is supplied (e.g. Detour NavMesh), verify line of sight
    # from player_pos -> candidate; otherwise fall back safely to the immediate polyline vertex.
    if segment_ok_fn is not None and not segment_ok_fn(player_pos, candidate):
        fallback = polyline[min(best_seg + 1, len(polyline) - 1)]
        if segment_ok_fn(player_pos, fallback):
            return fallback
        return polyline[1] if len(polyline) >= 2 else polyline[0]
    return candidate


@dataclass(frozen=True)
class RecordedObstacle:
    """One persistent blocked 3D spot recorded during the current zone visit."""

    world_pos: tuple[float, float, float]
    radius_m: float
    hit_count: int
    recorded_mono: float


class LocalObstacleGrid:
    """Session-persistent 2D local obstacle memory + fast 8-connected A* detour planner."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._zone: str = ''
        self._origin: tuple[float, float, float] | None = None
        self._right: tuple[float, float, float] | None = None
        self._up: tuple[float, float, float] | None = None
        self._forward: tuple[float, float, float] | None = None
        self._obstacles: list[RecordedObstacle] = []
        self._last_block_mono: float = 0.0
        self._committed_path: list[tuple[float, float, float]] = []
        self._committed_goal: tuple[float, float, float] | None = None
        self._committed_side_sign: int = 0

    def reset(self) -> None:
        self._zone = ''
        self._origin = None
        self._right = None
        self._up = None
        self._forward = None
        self._obstacles.clear()
        self._last_block_mono = 0.0
        self._committed_path.clear()
        self._committed_goal = None
        self._committed_side_sign = 0

    @property
    def obstacle_count(self) -> int:
        return len(self._obstacles)

    @property
    def obstacles(self) -> tuple[RecordedObstacle, ...]:
        return tuple(self._obstacles)

    def sync_zone(self, zone: str) -> None:
        if zone and self._zone and zone != self._zone:
            self.reset()
        if zone:
            self._zone = zone

    def _ensure_frame(self, pose: OnFootPlayerPose) -> bool:
        if self._origin is not None and self._right is not None and self._up is not None and self._forward is not None:
            # Refresh frame if station rotated significantly (> 5 deg in up axis)
            if _vdot(self._up, pose.up) >= 0.995:
                return True
        up = _vnorm(pose.up)
        fwd = _vnorm(pose.forward)
        if up is None or fwd is None:
            return False
        right = _vnorm(_vcross(up, fwd))
        if right is None:
            return False
        fwd_o = _vnorm(_vcross(right, up))
        if fwd_o is None:
            return False
        self._origin = pose.world_pos
        self._right = right
        self._up = up
        self._forward = fwd_o
        return True

    def _world_to_2d(self, w: tuple[float, float, float]) -> tuple[float, float, float]:
        assert self._origin is not None and self._right is not None and self._up is not None and self._forward is not None
        d = _vsub(w, self._origin)
        return (_vdot(d, self._right), _vdot(d, self._up), _vdot(d, self._forward))

    def _local_to_world(self, lx: float, ly: float, lz: float) -> tuple[float, float, float]:
        assert self._origin is not None and self._right is not None and self._up is not None and self._forward is not None
        ox, oy, oz = self._origin
        r, u, f = self._right, self._up, self._forward
        return (
            ox + lx * r[0] + ly * u[0] + lz * f[0],
            oy + lx * r[1] + ly * u[1] + lz * f[1],
            oz + lx * r[2] + ly * u[2] + lz * f[2],
        )

    def record_blockage(
        self,
        pose: OnFootPlayerPose,
        *,
        zone: str = '',
        move_vec_local: tuple[float, float] = (0.0, 1.0),
    ) -> RecordedObstacle:
        """Mark the physical obstacle right along ``move_vec_local = (right_in, fwd_in)``."""
        self.sync_zone(zone)
        self._ensure_frame(pose)
        now = self._clock()
        self._last_block_mono = now

        # Project attempted WASD movement vector into 3D world space (default straight ahead)
        mr, mf = float(move_vec_local[0]), float(move_vec_local[1])
        mag = math.hypot(mr, mf)
        if mag < 1e-3:
            mr, mf = 0.0, 1.0
        else:
            mr /= mag
            mf /= mag
        px, py, pz = pose.world_pos
        rx, ry, rz = pose.right
        fx, fy, fz = pose.forward
        dx = mr * rx + mf * fx
        dy = mr * ry + mf * fy
        dz = mr * rz + mf * fz
        # Place blocked center ~1.1m ahead in the blocked movement direction
        obs_pos = (px + dx * 1.1, py + dy * 1.1, pz + dz * 1.1)

        # Merge/expand if hitting the same strut/wall repeatedly
        for idx, existing in enumerate(self._obstacles):
            if _dist3(existing.world_pos, obs_pos) <= _OBSTACLE_REPEAT_RADIUS_M:
                new_hits = existing.hit_count + 1
                new_r = min(2.4, existing.radius_m + 0.35)
                # Blend position gently toward new hit along the wall surface
                mx = (existing.world_pos[0] * existing.hit_count + obs_pos[0]) / new_hits
                my = (existing.world_pos[1] * existing.hit_count + obs_pos[1]) / new_hits
                mz = (existing.world_pos[2] * existing.hit_count + obs_pos[2]) / new_hits
                updated = RecordedObstacle((mx, my, mz), new_r, new_hits, now)
                self._obstacles[idx] = updated
                return updated

        obs = RecordedObstacle(obs_pos, _OBSTACLE_INFLATE_RADIUS_M, 1, now)
        self._obstacles.append(obs)
        if len(self._obstacles) > _MAX_RECORDED_OBSTACLES:
            self._obstacles.pop(0)
        return obs

    def _point_blocked(
        self,
        x: float,
        z: float,
        obs_2d: list[tuple[float, float, float]],
        *,
        extra_margin: float = 0.0,
    ) -> bool:
        for ox, oz, rad in obs_2d:
            rr = rad + extra_margin
            dx = x - ox
            dz = z - oz
            if dx * dx + dz * dz < rr * rr:
                return True
        return False

    def _collect_obs_2d(
        self,
        sy: float,
        gy: float,
        gx: float | None = None,
        gz: float | None = None,
        *,
        extra_obstacles: tuple[tuple[tuple[float, float, float], float], ...] = (),
    ) -> list[tuple[float, float, float]]:
        obs_2d: list[tuple[float, float, float]] = []
        for o in self._obstacles:
            o2 = self._world_to_2d(o.world_pos)
            if abs(o2[1] - sy) <= 2.2 or abs(o2[1] - gy) <= 2.2:
                rad = o.radius_m
                if gx is not None and gz is not None:
                    d_to_g = math.hypot(o2[0] - gx, o2[2] - gz)
                    if d_to_g < 1.6:
                        continue
                    if d_to_g - rad < 1.6:
                        rad = max(0.55, d_to_g - 1.6)
                obs_2d.append((o2[0], o2[2], rad))
        for ew, erad in extra_obstacles:
            e2 = self._world_to_2d(ew)
            if abs(e2[1] - sy) <= 2.5 or abs(e2[1] - gy) <= 2.5:
                if gx is not None and gz is not None and math.hypot(e2[0] - gx, e2[2] - gz) < 1.25:
                    continue
                obs_2d.append((e2[0], e2[2], erad))
        return obs_2d

    def segment_clear_of_obstacles(
        self,
        a_world: tuple[float, float, float],
        b_world: tuple[float, float, float],
        *,
        pose: OnFootPlayerPose,
        goal_world: tuple[float, float, float] | None = None,
        allow_start_escape: bool = True,
        extra_obstacles: tuple[tuple[tuple[float, float, float], float], ...] = (),
    ) -> bool:
        """Return True iff the horizontal segment ``a_world -> b_world`` clears all recorded obstacles."""
        if (not self._obstacles and not extra_obstacles) or not self._ensure_frame(pose):
            return True
        a2 = self._world_to_2d(a_world)
        b2 = self._world_to_2d(b_world)
        gx: float | None = None
        gz: float | None = None
        if goal_world is not None:
            g2 = self._world_to_2d(goal_world)
            gx, gz = g2[0], g2[2]
        obs_2d = self._collect_obs_2d(a2[1], b2[1], gx, gz, extra_obstacles=extra_obstacles)
        if not obs_2d:
            return True
        return self._seg_clear_2d(
            a2[0], a2[2], b2[0], b2[2], obs_2d, allow_start_escape=allow_start_escape,
        )

    @staticmethod
    def _seg_clear_2d(
        ax: float,
        az: float,
        bx: float,
        bz: float,
        obs_2d: list[tuple[float, float, float]],
        *,
        allow_start_escape: bool = False,
    ) -> bool:
        abx = bx - ax
        abz = bz - az
        denom = abx * abx + abz * abz
        for ox, oz, rad in obs_2d:
            rr = rad * rad
            if allow_start_escape and ((ax - ox) ** 2 + (az - oz) ** 2) < rr:
                # Start is inside this obstacle disk: clear only if moving monotonically out & exiting disk.
                if (ox - ax) * abx + (oz - az) * abz > 1e-6:
                    return False
                if ((bx - ox) ** 2 + (bz - oz) ** 2) < rr:
                    return False
                continue
            if denom <= 1e-6:
                d2 = (ax - ox) ** 2 + (az - oz) ** 2
            else:
                u = ((ox - ax) * abx + (oz - az) * abz) / denom
                u = max(0.0, min(1.0, u))
                cx = ax + abx * u
                cz = az + abz * u
                d2 = (cx - ox) ** 2 + (cz - oz) ** 2
            if d2 < rr:
                return False
        return True

    def plan_around_obstacles(
        self,
        pose: OnFootPlayerPose,
        goal_world: tuple[float, float, float],
        *,
        zone: str = '',
        extra_obstacles: tuple[tuple[tuple[float, float, float], float], ...] = (),
    ) -> list[tuple[float, float, float]] | None:
        """Compute an obstacle-free 3D polyline ``[wp0, ..., goal_world]`` via 2D A* when blocked.

        Returns ``None`` if the straight line ``pose -> goal_world`` is already completely clear
        of all recorded obstacles (zero overhead on unobstructed legs!).
        """
        self.sync_zone(zone)
        if not self._obstacles and not extra_obstacles:
            return None
        if not self._ensure_frame(pose):
            return None

        s2 = self._world_to_2d(pose.world_pos)
        g2 = self._world_to_2d(goal_world)
        sx, sy, sz = s2
        gx, gy, gz = g2
        if math.hypot(gx - sx, gz - sz) < 1.2:
            return None

        obs_2d = self._collect_obs_2d(sy, gy, gx, gz, extra_obstacles=extra_obstacles)
        if not obs_2d:
            return None

        # Fast path: straight line clears all obstacles
        if self._seg_clear_2d(sx, sz, gx, gz, obs_2d):
            self._committed_path.clear()
            self._committed_goal = None
            self._committed_side_sign = 0
            return None

        # Hysteresis: validate any previously committed detour for this same goal so
        # symmetric obstacles never flip-flop Left <-> Right on tiny player drifts.
        rem_committed: list[tuple[float, float, float]] | None = None
        committed_len = float('inf')
        if (
            self._committed_path
            and self._committed_goal is not None
            and _dist3(goal_world, self._committed_goal) <= 2.5
        ):
            cand_rem = list(self._committed_path)
            while len(cand_rem) > 1:
                d_lead = _dist3(pose.world_pos, cand_rem[0])
                if d_lead <= 0.65:
                    cand_rem.pop(0)
                    continue
                if d_lead <= 1.8:
                    n2 = self._world_to_2d(cand_rem[1])
                    if self._seg_clear_2d(sx, sz, n2[0], n2[2], obs_2d, allow_start_escape=True):
                        cand_rem.pop(0)
                        continue
                break
            cand_rem[-1] = goal_world
            c2d = [self._world_to_2d(p) for p in cand_rem]
            first_leg_ok = self._seg_clear_2d(
                sx, sz, c2d[0][0], c2d[0][2], obs_2d, allow_start_escape=True,
            )
            rest_ok = all(
                self._seg_clear_2d(c2d[i][0], c2d[i][2], c2d[i + 1][0], c2d[i + 1][2], obs_2d)
                for i in range(len(c2d) - 1)
            )
            if first_leg_ok and rest_ok:
                rem_committed = cand_rem
                committed_len = _dist3(pose.world_pos, cand_rem[0]) + sum(
                    _dist3(cand_rem[i], cand_rem[i + 1]) for i in range(len(cand_rem) - 1)
                )

        # World-space vector from start -> goal for consistent side-commitment tie-breaking
        sgx, sgz = gx - sx, gz - sz
        sg_len = max(1e-4, math.hypot(sgx, sgz))
        pref_side_sign = self._committed_side_sign

        # Bounding box for local A* search
        min_x = min(sx, gx) - _MIN_GRID_MARGIN_M
        max_x = max(sx, gx) + _MIN_GRID_MARGIN_M
        min_z = min(sz, gz) - _MIN_GRID_MARGIN_M
        max_z = max(sz, gz) + _MIN_GRID_MARGIN_M
        if (max_x - min_x) > _MAX_GRID_SPAN_M:
            mid_x = (sx + gx) * 0.5
            min_x, max_x = mid_x - _MAX_GRID_SPAN_M * 0.5, mid_x + _MAX_GRID_SPAN_M * 0.5
        if (max_z - min_z) > _MAX_GRID_SPAN_M:
            mid_z = (sz + gz) * 0.5
            min_z, max_z = mid_z - _MAX_GRID_SPAN_M * 0.5, mid_z + _MAX_GRID_SPAN_M * 0.5

        cell = _GRID_CELL_M
        def _to_cell(x: float, z: float) -> tuple[int, int]:
            return (int(round(x / cell)), int(round(z / cell)))

        def _cell_center(ix: int, iz: int) -> tuple[float, float]:
            return (ix * cell, iz * cell)

        cmin_x, cmax_x = int(math.floor(min_x / cell)), int(math.ceil(max_x / cell))
        cmin_z, cmax_z = int(math.floor(min_z / cell)), int(math.ceil(max_z / cell))

        start_c = _to_cell(sx, sz)
        goal_c = _to_cell(gx, gz)

        # If start cell is inside an obstacle inflation disk (player pressed right against wall/strut),
        # find nearest clear neighbor cell to escape cleanly!
        def _nearest_clear_cell(base_c: tuple[int, int]) -> tuple[int, int]:
            bx, bz = _cell_center(*base_c)
            if not self._point_blocked(bx, bz, obs_2d):
                return base_c
            best_c = base_c
            best_d = float('inf')
            for r in range(1, 5):
                for dx_i in range(-r, r + 1):
                    for dz_i in range(-r, r + 1):
                        if abs(dx_i) != r and abs(dz_i) != r:
                            continue
                        cand = (base_c[0] + dx_i, base_c[1] + dz_i)
                        cx, cz = _cell_center(*cand)
                        if not self._point_blocked(cx, cz, obs_2d):
                            d = math.hypot(cx - bx, cz - bz)
                            if d < best_d:
                                best_d = d
                                best_c = cand
                if best_d < float('inf'):
                    return best_c
            return base_c

        eff_start = _nearest_clear_cell(start_c)
        eff_goal = _nearest_clear_cell(goal_c)

        g_score: dict[tuple[int, int], float] = {eff_start: 0.0}
        came_from: dict[tuple[int, int], tuple[int, int]] = {}
        closed: set[tuple[int, int]] = set()
        heap: list[tuple[float, int, tuple[int, int]]] = []
        tie = 0
        heapq.heappush(heap, (math.hypot(eff_goal[0] - eff_start[0], eff_goal[1] - eff_start[1]), tie, eff_start))

        found = False
        expansions = 0
        while heap and expansions < _MAX_GRID_EXPANSIONS:
            _f, _t, cur = heapq.heappop(heap)
            if cur in closed:
                continue
            if cur == eff_goal:
                found = True
                break
            closed.add(cur)
            expansions += 1
            cg = g_score[cur]
            cx0, cz0 = cur
            for dx_i, dz_i, step_cost in _DIRS_8:
                nx, nz = cx0 + dx_i, cz0 + dz_i
                if not (cmin_x <= nx <= cmax_x and cmin_z <= nz <= cmax_z):
                    continue
                nc = (nx, nz)
                if nc in closed:
                    continue
                wx, wz = _cell_center(nx, nz)
                if nc != eff_goal and self._point_blocked(wx, wz, obs_2d):
                    continue
                # Prevent diagonal corner-cutting through an obstacle cell
                if dx_i != 0 and dz_i != 0:
                    ax1, az1 = _cell_center(cx0 + dx_i, cz0)
                    ax2, az2 = _cell_center(cx0, cz0 + dz_i)
                    if self._point_blocked(ax1, az1, obs_2d) or self._point_blocked(ax2, az2, obs_2d):
                        continue
                prox_pen = 0.25 if self._point_blocked(wx, wz, obs_2d, extra_margin=0.75) else 0.0
                side_pen = 0.0
                if pref_side_sign != 0:
                    signed_lat = (sgx * (wz - sz) - sgz * (wx - sx)) / sg_len
                    if signed_lat * pref_side_sign < -0.6:
                        side_pen = 0.35
                tg = cg + step_cost + prox_pen + side_pen
                if tg < g_score.get(nc, float('inf')):
                    g_score[nc] = tg
                    came_from[nc] = cur
                    tie += 1
                    h = math.hypot(eff_goal[0] - nx, eff_goal[1] - nz)
                    heapq.heappush(heap, (tg + h, tie, nc))

        if not found:
            if rem_committed is not None:
                self._committed_path = list(rem_committed)
                return list(rem_committed)
            return None

        # Reconstruct cell path -> 2D coordinates
        raw_2d: list[tuple[float, float]] = []
        node = eff_goal
        while node in came_from:
            raw_2d.append(_cell_center(*node))
            node = came_from[node]
        raw_2d.append(_cell_center(*eff_start))
        raw_2d.reverse()
        if raw_2d:
            raw_2d[-1] = (gx, gz)

        # Greedy line-of-sight string pulling in 2D (always keeps every segment clear of obs_2d!)
        pts_2d: list[tuple[float, float]] = [(sx, sz)]
        # If player started pressed inside an obstacle disk, explicitly keep eff_start as escape step
        if eff_start != start_c:
            esx, esz = _cell_center(*eff_start)
            if math.hypot(esx - sx, esz - sz) >= 0.4:
                pts_2d.append((esx, esz))

        chain = [pts_2d[-1]] + raw_2d
        idx = 0
        while idx < len(chain) - 1:
            best = idx + 1
            ax, az = chain[idx]
            for cand in range(len(chain) - 1, idx + 1, -1):
                bx, bz = chain[cand]
                if self._seg_clear_2d(ax, az, bx, bz, obs_2d):
                    best = cand
                    break
            if math.hypot(chain[best][0] - pts_2d[-1][0], chain[best][1] - pts_2d[-1][1]) >= 0.35:
                pts_2d.append(chain[best])
            idx = best

        # Convert remaining waypoints (excluding start point) back to 3D world space
        rem_2d = pts_2d[1:]
        if not rem_2d:
            return [goal_world]
        total_2d = sum(
            math.hypot(pts_2d[i + 1][0] - pts_2d[i][0], pts_2d[i + 1][1] - pts_2d[i][1])
            for i in range(len(pts_2d) - 1)
        )
        out_world: list[tuple[float, float, float]] = []
        acc = 0.0
        for i, (px2, pz2) in enumerate(rem_2d):
            prev_x, prev_z = pts_2d[i]
            acc += math.hypot(px2 - prev_x, pz2 - prev_z)
            frac = min(1.0, acc / max(0.1, total_2d))
            ly = sy + (gy - sy) * frac
            out_world.append(self._local_to_world(px2, ly, pz2))
        out_world[-1] = goal_world

        # Keep committed detour unless the new A* path is decisively (>= 3.5m) shorter
        cand_len = _dist3(pose.world_pos, out_world[0]) + sum(
            _dist3(out_world[i], out_world[i + 1]) for i in range(len(out_world) - 1)
        )
        if rem_committed is not None and cand_len >= committed_len - 3.5:
            self._committed_path = list(rem_committed)
            return list(rem_committed)

        self._committed_path = list(out_world)
        self._committed_goal = goal_world
        if len(out_world) >= 2:
            wp0_2d = self._world_to_2d(out_world[0])
            lat0 = (sgx * (wp0_2d[2] - sz) - sgz * (wp0_2d[0] - sx)) / sg_len
            if abs(lat0) >= 0.5:
                self._committed_side_sign = 1 if lat0 > 0.0 else -1
        return out_world


def probe_local_clearance(
    pose: OnFootPlayerPose | None,
    *,
    navmesh: object = None,
    physics_grid: object = None,
    obstacle_grid: LocalObstacleGrid | None = None,
    dynamic_obstacles: tuple[tuple[float, float, float, float], ...] = (),
    goal_world: tuple[float, float, float] | None = None,
    max_dist_m: float = 3.5,
    step_m: float = 0.45,
) -> tuple[float | None, float | None, float | None]:
    """Probe ``(forward_m, left_m, right_m)`` walkable clearance from NavMesh, PhysicsNavGrid & obstacles."""
    if pose is None:
        return None, None, None
    has_nav = bool(
        navmesh is not None
        and getattr(navmesh, 'polys', None)
        and navmesh.contains_world_point(pose.world_pos, margin_m=6.0)
    )
    has_obs = bool(obstacle_grid is not None and obstacle_grid.obstacle_count > 0)
    p_loc = None
    comp_id = None
    find_poly = None
    if has_nav:
        from .onfoot_pathfinder import find_nearest_poly as _find_nearest_poly

        find_poly = _find_nearest_poly
        p_loc = navmesh.world_to_local(pose.world_pos)
        hit0 = find_poly(navmesh, p_loc, max_horiz_m=2.5, max_vert_m=2.0)
        if hit0 is None:
            has_nav = False
        else:
            comp_id = navmesh.poly_component.get(hit0[0])
            p_loc = hit0[1]

    phys_res: tuple[float | None, float | None, float | None] = (None, None, None)
    if not has_nav and physics_grid is not None:
        from .onfoot_physics_router import probe_physics_grid_clearance

        phys_res = probe_physics_grid_clearance(physics_grid, pose, max_dist_m=max_dist_m, step_m=step_m)
    has_phys = any(v is not None for v in phys_res)
    dyn_list: list[tuple[float, float, float, float]] = []
    if dynamic_obstacles:
        px0, py0, pz0 = pose.world_pos
        ux0, uy0, uz0 = pose.up
        for ox, oy, oz, rad in dynamic_obstacles:
            if not all(math.isfinite(v) for v in (ox, oy, oz, rad)):
                continue
            if abs((ox - px0) * ux0 + (oy - py0) * uy0 + (oz - pz0) * uz0) > 2.2:
                continue
            if goal_world is not None and _dist3((ox, oy, oz), goal_world) < 1.25:
                continue
            dyn_list.append((ox, oy, oz, max(0.35, float(rad)) + 0.35))
    if not has_nav and not has_phys and not has_obs and not dyn_list:
        return None, None, None

    px, py, pz = pose.world_pos
    rx, ry, rz = pose.right
    fx, fy, fz = pose.forward
    dirs = ((fx, fy, fz), (-rx, -ry, -rz), (rx, ry, rz))
    steps = max(1, int(math.floor(max_dist_m / max(0.2, step_m))))
    out: list[float | None] = []
    for axis_i, (dx, dy, dz) in enumerate(dirs):
        clear_d = phys_res[axis_i] if (has_phys and phys_res[axis_i] is not None) else max_dist_m
        cur_y = p_loc[1] if (has_nav and p_loc is not None) else 0.0
        prev_d = 0.0
        for k in range(1, steps + 1):
            d = min(max_dist_m, k * step_m)
            if d > clear_d + 1e-6:
                break
            cand_w = (px + dx * d, py + dy * d, pz + dz * d)
            blocked = False
            if has_nav and find_poly is not None:
                c_loc = navmesh.world_to_local(cand_w)
                hit = find_poly(navmesh, (c_loc[0], cur_y, c_loc[2]), max_horiz_m=0.35, max_vert_m=0.85, required_component=comp_id)
                if hit is None:
                    blocked = True
                else:
                    cur_y = hit[1][1]
            if not blocked and has_obs and obstacle_grid is not None:
                if not obstacle_grid.segment_clear_of_obstacles(
                    pose.world_pos, cand_w, pose=pose, goal_world=goal_world, allow_start_escape=True,
                ):
                    blocked = True
            if not blocked and dyn_list:
                if any((cand_w[0] - ox) ** 2 + (cand_w[1] - oy) ** 2 + (cand_w[2] - oz) ** 2 < (rr * rr) for ox, oy, oz, rr in dyn_list):
                    blocked = True
            if blocked:
                clear_d = min(clear_d, prev_d)
                break
            prev_d = d
        out.append(round(clear_d, 2))
    return out[0], out[1], out[2]


def choose_open_turn_sign(
    az_deg: float,
    left_clear_m: float | None,
    right_clear_m: float | None,
    *,
    forward_blocked: bool = False,
) -> int:
    """Choose preferred turn sign (``-1`` left, ``+1`` right, ``0`` neutral) avoiding walls."""
    az = ((float(az_deg) + 180.0) % 360.0) - 180.0
    if left_clear_m is not None and right_clear_m is not None:
        if abs(az) >= 145.0 or (forward_blocked and abs(az) < 12.0):
            if right_clear_m >= left_clear_m + 0.6:
                return 1
            if left_clear_m >= right_clear_m + 0.6:
                return -1
    if abs(az) >= 1.0:
        return 1 if az > 0.0 else -1
    return 0
