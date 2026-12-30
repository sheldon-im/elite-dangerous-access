"""3D guidance around planetary and stellar rings in ship-local RUF coordinates.

Adapted with credit from ``@oasis1701`` (``my-build`` ``ring_guide.py``).
CRITICAL COORDINATE CONVENTION: ``elite-dangerous-access`` (``NearbyRingView``,
``RadarSphere``, ``ShipBodyPhysicsView``, ``CelestialSituation``) uses ship-local
``(right, up, forward)`` (``RUF``), whereas ``my-build`` used ``(right, forward, up)``.
Every vector input, basis cross product, waypoint transform, and ``RingStep.vector_ruf``
output in this module uses ``RUF`` consistently; ``RingStep.compass_vector`` converts
to Synthizer ``(right, forward, up)`` strictly at the compass/beacon output boundary.

Pure geometry only: zero Scaleform imports, zero OCR.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Sequence

from .models import _cross3, _dot3, _is_finite_number

Vec3 = tuple[float, float, float]

SLAB_SHARE, SLAB_LEAST_M, SLAB_MOST_M = 0.01, 50_000.0, 1_000_000.0
OUTSIDE, INSIDE = 1.05, 0.97
GOAL_SLAB_M, INSIDE_M = 25_000.0, 15_000.0
SLANT_DEG, SLANT_LEADING_DEG = 1.0, 2.0
LEADING, LEAVE_DEG, DISTANCE_DOUBT = 1.25, 30.0, 0.01
ARRIVED, OTHER_GOAL = 0.3, 0.15
STILL_S, FORGET_AFTER_S = 2.5, 4.0
SEEN_FROM, KEEP_WAY, PLAN_EVERY_S, CLEAR_FOR_S = 4.0, 0.93, 0.4, 1.0
PLANET_CLOSEST_PASS_RATIO, STAR_CLOSEST_PASS_RATIO = 1.2, 1.7


def _unit_ruf(v: Any) -> Vec3 | None:
    if not isinstance(v, (tuple, list)) or len(v) != 3 or not all(_is_finite_number(c) for c in v):
        return None
    x, y, z = float(v[0]), float(v[1]), float(v[2])
    mag = math.sqrt(x * x + y * y + z * z)
    return (x / mag, y / mag, z / mag) if (math.isfinite(mag) and mag >= 1e-6) else None


@dataclass(frozen=True)
class RingObstacle:
    """Validated planetary/stellar ring obstacle in ship-local ``RUF`` coordinates."""

    ring_id: int
    parent_body_id: int = 0
    name: str = ''
    inner_m: float = 0.0
    outer_m: float = 0.0
    normal_ruf: Vec3 = (0.0, 1.0, 0.0)
    axis_ruf: Vec3 = (1.0, 0.0, 0.0)
    center_distance_m: float = 0.0
    center_dir_ruf: Vec3 = (0.0, 0.0, 1.0)

    @property
    def slab_m(self) -> float:
        return min(SLAB_MOST_M, max(SLAB_LEAST_M, SLAB_SHARE * self.outer_m))

    @classmethod
    def from_nearby_ring(cls, view: Any) -> RingObstacle | None:
        if isinstance(view, RingObstacle) or view is None:
            return view if isinstance(view, RingObstacle) else None
        inner, outer, cdist = getattr(view, 'inner_m', None), getattr(view, 'outer_m', None), getattr(view, 'center_distance_m', 0.0)
        if not (_is_finite_number(inner) and _is_finite_number(outer) and _is_finite_number(cdist)):
            return None
        inner_f, outer_f, cdist_f = float(inner), float(outer), float(cdist)
        if not (0.0 < inner_f < outer_f) or cdist_f < 0.0:
            return None
        n_u = _unit_ruf(getattr(view, 'normal_ruf', None))
        a_raw = _unit_ruf(getattr(view, 'axis_ruf', None))
        c_u = _unit_ruf(getattr(view, 'center_dir_ruf', None))
        if n_u is None or a_raw is None or c_u is None:
            return None
        dn = _dot3(a_raw, n_u)
        a_u = _unit_ruf((a_raw[0] - dn * n_u[0], a_raw[1] - dn * n_u[1], a_raw[2] - dn * n_u[2]))
        if a_u is None:
            return None
        rid, pid, raw_name = getattr(view, 'ring_id', 0), getattr(view, 'parent_body_id', 0), getattr(view, 'name', '')
        return cls(
            ring_id=(int(rid) if isinstance(rid, int) and not isinstance(rid, bool) else 0),
            parent_body_id=(int(pid) if isinstance(pid, int) and not isinstance(pid, bool) else 0),
            name=(raw_name.strip() if isinstance(raw_name, str) and '\0' not in raw_name else ''),
            inner_m=inner_f, outer_m=outer_f, normal_ruf=n_u, axis_ruf=a_u,
            center_distance_m=cdist_f, center_dir_ruf=c_u,
        )


@dataclass(frozen=True)
class RingStep:
    """Output of one ``RingGuide`` evaluation tick in ship-local ``RUF`` coordinates."""

    stage: str
    vector_ruf: Vec3
    ring_name: str | None = None
    ring_id: int | None = None
    detour_entered: bool = False
    path_just_cleared: bool = False
    slant_approach: bool = False

    @property
    def off_compass(self) -> bool:
        return self.stage in ('around', 'away')

    @property
    def compass_vector(self) -> Vec3:
        """Convert ``vector_ruf`` ``(Right, Up, Forward)`` to Synthizer ``(Right, Forward, Up)``."""
        return (self.vector_ruf[0], self.vector_ruf[2], self.vector_ruf[1])


def _ring_basis_ruf(ring: RingObstacle) -> tuple[Vec3, Vec3, Vec3]:
    n, a = ring.normal_ruf, ring.axis_ruf
    return a, n, (_unit_ruf(_cross3(n, a)) or (0.0, 0.0, 1.0))


def _hits_ball(p: Vec3, q: Vec3, radius: float) -> bool:
    d = (q[0] - p[0], q[1] - p[1], q[2] - p[2])
    length2 = _dot3(d, d)
    if length2 <= 0.0:
        return False
    along = -_dot3(p, d) / length2
    if _dot3(p, p) < radius * radius:
        return _dot3(p, d) < math.sin(math.radians(LEAVE_DEG)) * math.sqrt(_dot3(p, p) * length2)
    if along <= 0.0:
        return False
    along = min(1.0, along)
    near = (p[0] + d[0] * along, p[1] + d[1] * along, p[2] + d[2] * along)
    return _dot3(near, near) < radius * radius


def _hits_ring(p: Vec3, q: Vec3, inner: float, outer: float, slab: float, free_end_m: float = 0.0) -> bool:
    d = (q[0] - p[0], q[1] - p[1], q[2] - p[2])
    length = math.sqrt(_dot3(d, d))
    if length <= 0.0:
        return False
    start, end = 0.0, 1.0 - min(1.0, free_end_m / length)
    if abs(p[1]) < slab and inner < math.hypot(p[0], p[2]) < outer:
        return abs(p[1]) > INSIDE_M and p[1] * d[1] < 0.0 and end > 0.0
    if abs(d[1]) < 1e-9:
        if abs(p[1]) >= slab:
            return False
    else:
        a, b = sorted(((-slab - p[1]) / d[1], (slab - p[1]) / d[1]))
        start, end = max(start, a), min(end, b)
    if start >= end:
        return False
    a2, b2, c2 = d[0] ** 2 + d[2] ** 2, p[0] * d[0] + p[2] * d[2], p[0] ** 2 + p[2] ** 2
    at = lambda t: a2 * t * t + 2.0 * b2 * t + c2
    nearest = min(end, max(start, -b2 / a2)) if a2 > 0.0 else start
    return at(nearest) < outer * outer and max(at(start), at(end)) > inner * inner


class RingGuide:
    """Stateful 3D ring-avoidance and slanted-entry planner in ship-local ``RUF`` coordinates."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.leading = False
        self.label: RingObstacle | None = None
        self._group_key: tuple[int, ...] | None = None
        self._aim: Vec3 | None = None
        self._aim_index: int | None = None
        self._clear_since: float | None = None
        self._planned_at = self._goal_at = -math.inf
        self._goal: Vec3 | None = None
        self._goal_weight = 0.0
        self._axes: tuple[Vec3, Vec3] | None = None
        self._shape: tuple[Any, ...] | None = None
        self._points: list[Vec3] = []
        self._joined: list[list[tuple[int, float]]] = []

    @staticmethod
    def blocks(
        rings: tuple[RingObstacle, ...], down_ruf: Vec3, centre_m: float,
        target_ruf: Vec3, distance_m: float, *, wider: float = 1.0,
    ) -> RingObstacle | None:
        """Return the first ring that a straight line to ``target_ruf`` would cross."""
        down_u, target_u = _unit_ruf(down_ruf), _unit_ruf(target_ruf)
        if down_u is None or target_u is None or not (_is_finite_number(centre_m) and _is_finite_number(distance_m)):
            return None
        if centre_m <= 0.0 or distance_m <= 0.0:
            return None
        for ring in rings:
            ship, goal = RingGuide._places(ring, down_u, centre_m, target_u, distance_m)
            if _hits_ring(ship, goal, *RingGuide._limits(ring, wider, goal, distance_m), RingGuide._free_end(ring, goal, distance_m, wider)):
                return ring
        return None

    @staticmethod
    def hidden(ball_m: float, down_ruf: Vec3, centre_m: float, target_ruf: Vec3, distance_m: float) -> bool:
        """Return True if the straight line passes within ``ball_m`` of the body center."""
        down_u, target_u = _unit_ruf(down_ruf), _unit_ruf(target_ruf)
        if down_u is None or target_u is None or ball_m <= 0.0 or centre_m <= 0.0 or distance_m <= 0.0:
            return False
        ship: Vec3 = (-centre_m * down_u[0], -centre_m * down_u[1], -centre_m * down_u[2])
        goal: Vec3 = (ship[0] + distance_m * target_u[0], ship[1] + distance_m * target_u[1], ship[2] + distance_m * target_u[2])
        return _hits_ball(ship, goal, ball_m)

    @staticmethod
    def _limits(ring: RingObstacle, wider: float, goal: Vec3 | None = None, distance_m: float = 0.0) -> tuple[float, float, float]:
        slab = GOAL_SLAB_M if goal is not None and RingGuide._inside(ring, goal, distance_m) else ring.slab_m
        return ring.inner_m * (1.0 - (1.0 - INSIDE) * wider), ring.outer_m * (1.0 + (OUTSIDE - 1.0) * wider), slab * wider

    @staticmethod
    def _inside(ring: RingObstacle, goal: Vec3, distance_m: float) -> bool:
        return abs(goal[1]) <= ring.slab_m + DISTANCE_DOUBT * distance_m and ring.inner_m * INSIDE < math.hypot(goal[0], goal[2]) < ring.outer_m * OUTSIDE

    @staticmethod
    def _free_end(ring: RingObstacle, goal: Vec3, distance_m: float, wider: float) -> float:
        if not RingGuide._inside(ring, goal, distance_m):
            return DISTANCE_DOUBT * distance_m
        slant = math.radians(SLANT_DEG if wider <= 1.0 else SLANT_LEADING_DEG)
        return max((GOAL_SLAB_M * wider + abs(goal[1])) / math.sin(slant), DISTANCE_DOUBT * distance_m)

    @staticmethod
    def _places(ring: RingObstacle, down_ruf: Vec3, centre_m: float, target_ruf: Vec3, distance_m: float) -> tuple[Vec3, Vec3]:
        a, n, third = _ring_basis_ruf(ring)
        ship: Vec3 = (-centre_m * _dot3(down_ruf, a), -centre_m * _dot3(down_ruf, n), -centre_m * _dot3(down_ruf, third))
        goal: Vec3 = (ship[0] + distance_m * _dot3(target_ruf, a), ship[1] + distance_m * _dot3(target_ruf, n), ship[2] + distance_m * _dot3(target_ruf, third))
        return ship, goal

    def _steady(self, goal: Vec3, distance_m: float, axes: tuple[Vec3, Vec3], now: float) -> Vec3:
        passed, self._goal_at = now - self._goal_at, now
        if self._goal is None or passed > FORGET_AFTER_S:
            self._goal, self._goal_weight = None, 0.0
        turned = max((math.degrees(math.dist(a, b)) for a, b in zip(axes, self._axes or axes)), default=0.0) / max(0.05, passed)
        self._axes = axes
        weight = 1.0 / max(1.0, distance_m) ** 2 / (1.0 + turned * turned)
        kept = min(12.0 / max(1.0, distance_m) ** 2, self._goal_weight * math.exp(-max(0.0, passed) / STILL_S)) if self._goal is not None else 0.0
        if self._goal is not None and math.dist(goal, self._goal) > OTHER_GOAL * distance_m:
            kept = 0.0
        old = self._goal or goal
        self._goal_weight = kept + weight
        self._goal = ((old[0] * kept + goal[0] * weight) / (kept + weight), (old[1] * kept + goal[1] * weight) / (kept + weight), (old[2] * kept + goal[2] * weight) / (kept + weight))
        return self._goal

    def _learn_shape(self, radius: float, ball: float, rings: tuple[RingObstacle, ...]) -> None:
        shape = (round(radius), round(ball), tuple((r.ring_id, round(r.inner_m), round(r.outer_m)) for r in rings))
        if shape == self._shape:
            return
        self._shape, self._aim, self._aim_index = shape, None, None
        outer = max(r.outer_m for r in rings) * OUTSIDE
        points: list[Vec3] = [(0.0, side * 1.6 * ball, 0.0) for side in (1.0, -1.0)]
        for count, across, heights in ((12, 1.12 * outer, (0.0, 0.25 * outer, -0.25 * outer)), (6, 1.1 * ball, (1.1 * ball, -1.1 * ball)), (8, 0.6 * outer, (0.35 * outer, -0.35 * outer))):
            for height in heights:
                for k in range(count):
                    turn = math.tau * (k + 0.5) / count
                    place: Vec3 = (across * math.cos(turn), height, across * math.sin(turn))
                    if _dot3(place, place) > (1.15 * ball) ** 2:
                        points.append(place)
        self._points = points
        self._joined = [[(j, math.dist(p, q)) for j, q in enumerate(points) if i != j and self._free(p, q, ball, rings)] for i, p in enumerate(points)]

    @staticmethod
    def _free(p: Vec3, q: Vec3, ball: float, rings: tuple[RingObstacle, ...], end_m: float | None = None, wider: float = LEADING) -> bool:
        if _hits_ball(p, q, ball):
            return False
        for r in rings:
            to_goal = end_m is not None
            limits = RingGuide._limits(r, wider, q, 0.0) if to_goal else RingGuide._limits(r, wider)
            if _hits_ring(p, q, *limits, max(end_m, RingGuide._free_end(r, q, 0.0, wider)) if to_goal else 0.0):
                return False
        return True

    def step(
        self, rings: tuple[RingObstacle, ...], radius_m: float, closest_pass: float,
        down_ruf: Vec3, centre_m: float, target_ruf: Vec3, distance_m: float, now: float,
    ) -> RingStep:
        """Return ``direct`` or a safe ``around``/``away`` steering ``RingStep`` in ``RUF``."""
        down_u, target_u = _unit_ruf(down_ruf), _unit_ruf(target_ruf)
        if not rings or down_u is None or target_u is None or not all(_is_finite_number(v) for v in (radius_m, closest_pass, centre_m, distance_m)) or min(radius_m, closest_pass, centre_m, distance_m) <= 0.0:
            self.reset()
            return RingStep(stage='direct', vector_ruf=(target_u or (0.0, 0.0, 1.0)))

        first = rings[0]
        ship, goal = self._places(first, down_u, centre_m, target_u, distance_m)
        goal = self._steady(goal, distance_m, (first.normal_ruf, first.axis_ruf), now)
        way = (goal[0] - ship[0], goal[1] - ship[1], goal[2] - ship[2])
        eff_dist = math.sqrt(_dot3(way, way)) or 1.0
        wider = LEADING if self.leading else 1.0
        ball = closest_pass * radius_m
        ball_here = min(ball * (1.0 + 0.2 * (wider - 1.0)), max(radius_m, 0.97 * math.sqrt(_dot3(goal, goal))))
        ring = next((r for r in rings if _hits_ring(ship, goal, *self._limits(r, wider, goal, eff_dist), self._free_end(r, goal, eff_dist, wider))), None)
        clear = ring is None and not _hits_ball(ship, goal, ball_here)
        self._clear_since = None if not clear else (now if self._clear_since is None else self._clear_since)
        if clear and (not self.leading or (now - self._clear_since) >= CLEAR_FOR_S):
            just_cleared, lbl = self.leading, (self.label or first)
            self.leading, self._aim, self._aim_index = False, None, None
            return RingStep(stage='direct', vector_ruf=target_u, ring_name=(lbl.name or None), ring_id=lbl.ring_id, path_just_cleared=just_cleared)

        detour_entered = not self.leading
        if detour_entered:
            self.leading, self.label, self._planned_at = True, (ring if not _hits_ball(ship, goal, radius_m) else None), -math.inf
        self._learn_shape(radius_m, ball, rings)
        if (now - self._planned_at) >= PLAN_EVERY_S or self._aim is None:
            self._planned_at = now
            self._plan(ship, goal, ball, rings, DISTANCE_DOUBT * eff_dist)
        aim = self._aim or (ship[0], ship[1] + math.copysign(radius_m, ship[1]), ship[2])
        aw = (aim[0] - ship[0], aim[1] - ship[1], aim[2] - ship[2])
        a, n, third = _ring_basis_ruf(first)
        vec_ruf = _unit_ruf((aw[0] * a[0] + aw[1] * n[0] + aw[2] * third[0], aw[0] * a[1] + aw[1] * n[1] + aw[2] * third[1], aw[0] * a[2] + aw[1] * n[2] + aw[2] * third[2])) or target_u
        lbl_use = self.label or ring or first
        return RingStep(
            stage=('away' if centre_m < 1.05 * ball else 'around'), vector_ruf=vec_ruf,
            ring_name=(lbl_use.name or None), ring_id=lbl_use.ring_id,
            detour_entered=detour_entered, slant_approach=bool(ring is not None and self._inside(ring, goal, eff_dist)),
        )

    def _plan(self, ship: Vec3, goal: Vec3, ball: float, rings: tuple[RingObstacle, ...], doubt_m: float) -> None:
        points = self._points
        ball_goal = min(ball, 0.97 * math.sqrt(_dot3(goal, goal)))
        last = [math.dist(p, goal) if self._free(p, goal, ball_goal, rings, doubt_m) else math.inf for p in points]
        reached = self._aim_index if (self._aim is not None and math.dist(ship, self._aim) < ARRIVED * math.sqrt(_dot3(self._aim, self._aim))) else None
        best, chosen = math.inf, None
        for skip, near_ball, wider in ((reached, ball, 1.0), (reached, 0.93 * ball, 0.8), (None, ball, 1.0)):
            for i, p in enumerate(points):
                if i == skip or math.dist(ship, p) < 1.0 or not self._free(ship, p, near_ball, rings, wider=wider):
                    continue
                rest = min(last[i], min((length + last[j] for j, length in self._joined[i] if j != skip), default=math.inf))
                cost = (math.dist(ship, p) + rest) * (KEEP_WAY if i == self._aim_index else 1.0)
                if cost < best:
                    best, chosen = cost, i
            if chosen is not None or reached is None:
                break
        if chosen is not None:
            self._aim_index, self._aim = chosen, points[chosen]
            return
        self._aim_index = None
        height = math.sqrt(_dot3(ship, ship)) or 1.0
        up = 1.0 if ship[1] >= 0.0 else -1.0
        self._aim = (ship[0] + 3.0 * ball * (ship[0] / height), ship[1] + 3.0 * ball * (ship[1] / height + up), ship[2] + 3.0 * ball * (ship[2] / height))

    def evaluate(
        self, *, nearby_rings: Sequence[Any], target_ruf: Vec3, distance_m: float, now: float,
        body_physics: Any = None, nearby_bodies: Sequence[Any] = (),
    ) -> RingStep | None:
        """Select a nearby blocking ring group from ``NearbyRingView``s and compute ``RingStep``."""
        target_u = _unit_ruf(target_ruf)
        if not nearby_rings or target_u is None or not _is_finite_number(distance_m) or distance_m <= 0.0:
            self.reset()
            return None
        obstacles = [o for o in (RingObstacle.from_nearby_ring(r) for r in nearby_rings) if o is not None and (o.center_distance_m == 0.0 or o.center_distance_m <= SEEN_FROM * o.outer_m)]
        if not obstacles:
            self.reset()
            return None
        groups: dict[tuple[int, ...], list[RingObstacle]] = {}
        for obs in obstacles:
            groups.setdefault((obs.parent_body_id,) if obs.parent_body_id > 0 else (0, obs.ring_id), []).append(obs)
        bp_rad = getattr(body_physics, 'radius_m', None) if body_physics is not None else None
        bp_dist = getattr(body_physics, 'distance_m', None) if body_physics is not None else None
        bp_dir = _unit_ruf(getattr(body_physics, 'direction_ruf', None)) if (body_physics is not None and getattr(body_physics, 'same_place', False)) else None
        bp_bid = getattr(body_physics, 'body_id', None) if body_physics is not None else None
        bp_star = bool(getattr(body_physics, 'is_star', False)) if body_physics is not None else False

        def _resolve_parent(grp: tuple[RingObstacle, ...]) -> tuple[float, float, float, Vec3] | None:
            rep = grp[0]
            if _is_finite_number(bp_rad) and _is_finite_number(bp_dist) and float(bp_rad) > 0.0 and float(bp_dist) > 0.0 and bp_dir is not None and ((rep.parent_body_id > 0 and bp_bid == rep.parent_body_id) or _dot3(bp_dir, rep.center_dir_ruf) > 0.95):
                return float(bp_rad), (STAR_CLOSEST_PASS_RATIO if bp_star else PLANET_CLOSEST_PASS_RATIO), float(bp_dist), bp_dir
            for nb in nearby_bodies:
                nb_dir, nb_rad, nb_dist = _unit_ruf(getattr(nb, 'direction_ruf', None)), getattr(nb, 'radius_m', None), getattr(nb, 'distance_m', None)
                if nb_dir is None or not (_is_finite_number(nb_rad) and float(nb_rad) > 0.0):
                    continue
                if (rep.parent_body_id > 0 and getattr(nb, 'body_id', None) == rep.parent_body_id) or _dot3(nb_dir, rep.center_dir_ruf) > 0.95:
                    c_m = rep.center_distance_m if rep.center_distance_m > 0.0 else (float(nb_dist) if _is_finite_number(nb_dist) else 0.0)
                    if c_m > 0.0:
                        return float(nb_rad), (STAR_CLOSEST_PASS_RATIO if getattr(nb, 'kind', '') == 'star' else PLANET_CLOSEST_PASS_RATIO), c_m, (rep.center_dir_ruf if rep.center_distance_m > 0.0 else nb_dir)
            return (min(r.inner_m for r in grp) * 0.55, PLANET_CLOSEST_PASS_RATIO, rep.center_distance_m, rep.center_dir_ruf) if rep.center_distance_m > 0.0 else None

        for gkey, grp_list in sorted(groups.items(), key=lambda kv: (0 if (self.leading and kv[0] == self._group_key) else 1, kv[1][0].center_distance_m)):
            grp = tuple(grp_list)
            resolved = _resolve_parent(grp)
            if resolved is not None and ((self.leading and gkey == self._group_key) or self.blocks(grp, resolved[3], resolved[2], target_u, distance_m) is not None):
                self._group_key = gkey
                return self.step(grp, resolved[0], resolved[1], resolved[3], resolved[2], target_u, distance_m, now)
        self.reset()
        return None
