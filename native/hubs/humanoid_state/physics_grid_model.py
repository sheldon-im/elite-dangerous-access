"""Pure-Python 2.5D multi-layer walkable heightfield model and triangle rasterizer for fPhysics."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Any

DEFAULT_PHYSICS_CELL_M = 0.75
MAX_STEP_Y_M = 0.65
_BODY_MIN_CLEAR_Y_M = 0.38
_BODY_MAX_CLEAR_Y_M = 1.80
_OVERHANG_MIN_Y_M = 0.45
_OVERHANG_MAX_Y_M = 1.80
_WALKABLE_NORMAL_MIN_Y = 0.68
_OVERHANG_NORMAL_MIN_Y = 0.45
_LAYER_CLUSTER_Y_M = 0.35
_MIN_REACHABLE_CELLS = 16


def keep_humanoid_collision_mask(mask: int) -> bool:
    """Return True for fPhysics collision masks that physically affect humanoid walking.

    Skips ship shield spheres (``0x8``) and high-detail visual/projectile/AI-LOS duplicate
    meshes (``0x01110009`` / ``0x81110009``) while keeping humanoid capsule collision
    (``0x40400000`` bits), walkable ground/pads (``0x20``), and ship hulls/gear (``0x04000000``).
    """
    m = int(mask)
    if m == 0x8:
        return False
    return (m & 0x40400000) == 0x40400000 or (m & 0x20) != 0 or (m & 0x04000000) != 0


def is_ship_hull_collision_mask(mask: int) -> bool:
    """Return True for vehicle/ship hull collision masks that block headroom but are never walkable floors."""
    m = int(mask)
    return (m & 0x04000000) != 0 and (m & 0x40400000) != 0x40400000 and (m & 0x20) == 0


def mat4_mul_pt(m: tuple[float, ...], x: float, y: float, z: float) -> tuple[float, float, float]:
    """Transform 3D point by a Cobra row-vector 4x4 matrix."""
    return (
        x * m[0] + y * m[4] + z * m[8] + m[12],
        x * m[1] + y * m[5] + z * m[9] + m[13],
        x * m[2] + y * m[6] + z * m[10] + m[14],
    )


@dataclass(frozen=True)
class PhysicsNavGrid:
    """Cached 2.5D multi-layer walkable heightfield and obstacle-clearance field from fPhysics."""

    cache_key: tuple[Any, ...]
    origin_world: tuple[float, float, float]
    right_world: tuple[float, float, float]
    up_world: tuple[float, float, float]
    forward_world: tuple[float, float, float]
    cell_m: float
    # Keyed by (ix, iz, layer_idx) -> walkable surface height in grid-local Y meters
    cells: dict[tuple[int, int, int], float]
    col_layers: dict[tuple[int, int], tuple[int, ...]]
    clearance: dict[tuple[int, int, int], float]
    local_bmin: tuple[float, float, float]
    local_bmax: tuple[float, float, float]
    triangle_count: int = 0
    cell_count: int = 0
    read_duration_ms: float = 0.0

    def world_to_local(self, world_pos: tuple[float, float, float]) -> tuple[float, float, float]:
        dx = float(world_pos[0]) - self.origin_world[0]
        dy = float(world_pos[1]) - self.origin_world[1]
        dz = float(world_pos[2]) - self.origin_world[2]
        r, u, f = self.right_world, self.up_world, self.forward_world
        return (
            dx * r[0] + dy * r[1] + dz * r[2],
            dx * u[0] + dy * u[1] + dz * u[2],
            dx * f[0] + dy * f[1] + dz * f[2],
        )

    def local_to_world(self, local_pos: tuple[float, float, float]) -> tuple[float, float, float]:
        lx, ly, lz = float(local_pos[0]), float(local_pos[1]), float(local_pos[2])
        ox, oy, oz = self.origin_world
        r, u, f = self.right_world, self.up_world, self.forward_world
        return (
            ox + lx * r[0] + ly * u[0] + lz * f[0],
            oy + lx * r[1] + ly * u[1] + lz * f[1],
            oz + lx * r[2] + ly * u[2] + lz * f[2],
        )

    def cell_center_local(self, key: tuple[int, int, int]) -> tuple[float, float, float]:
        ix, iz, _ly = key
        return ((ix + 0.5) * self.cell_m, self.cells[key], (iz + 0.5) * self.cell_m)

    def contains_world_point(self, world_pos: tuple[float, float, float], *, margin_m: float = 6.0) -> bool:
        if not self.cells:
            return False
        lx, ly, lz = self.world_to_local(world_pos)
        return (
            self.local_bmin[0] - margin_m <= lx <= self.local_bmax[0] + margin_m
            and self.local_bmin[1] - margin_m <= ly <= self.local_bmax[1] + margin_m
            and self.local_bmin[2] - margin_m <= lz <= self.local_bmax[2] + margin_m
        )

    def find_layer_in_column(
        self, ix: int, iz: int, ref_y: float, *, max_dy: float = MAX_STEP_Y_M,
    ) -> tuple[int, int, int] | None:
        """Find the cell key in column ``(ix, iz)`` whose height is closest to ``ref_y`` within ``max_dy``."""
        layers = self.col_layers.get((ix, iz))
        if not layers:
            return None
        best_key: tuple[int, int, int] | None = None
        best_dy = max_dy + 1e-6
        for lidx in layers:
            k = (ix, iz, lidx)
            dy = abs(self.cells[k] - ref_y)
            if dy <= max_dy and dy < best_dy:
                best_dy = dy
                best_key = k
        return best_key

    def find_nearest_cell(
        self,
        local_pos: tuple[float, float, float],
        *,
        max_horiz_m: float = 4.5,
        max_vert_m: float = 3.5,
    ) -> tuple[int, int, int] | None:
        """Snap a grid-local 3D position to the nearest walkable cell respecting elevation."""
        if not self.cells:
            return None
        lx, ly, lz = local_pos
        inv_c = 1.0 / self.cell_m
        bx = int(math.floor(lx * inv_c))
        bz = int(math.floor(lz * inv_c))
        direct = self.find_layer_in_column(bx, bz, ly, max_dy=min(1.2, max_vert_m))
        if direct is not None:
            return direct
        max_r = max(1, int(math.ceil(max_horiz_m * inv_c)))
        best_key: tuple[int, int, int] | None = None
        best_score = float('inf')
        for r in range(0, max_r + 1):
            for dx in range(-r, r + 1):
                for dz in range(-r, r + 1):
                    if r > 0 and abs(dx) != r and abs(dz) != r:
                        continue
                    ix, iz = bx + dx, bz + dz
                    layers = self.col_layers.get((ix, iz))
                    if not layers:
                        continue
                    cx = (ix + 0.5) * self.cell_m
                    cz = (iz + 0.5) * self.cell_m
                    hd = math.hypot(cx - lx, cz - lz)
                    if hd > max_horiz_m:
                        continue
                    for lidx in layers:
                        k = (ix, iz, lidx)
                        vd = abs(self.cells[k] - ly)
                        if vd > max_vert_m:
                            continue
                        score = hd + vd * 3.0
                        if score < best_score:
                            best_score = score
                            best_key = k
            if best_key is not None and r * self.cell_m > best_score:
                break
        return best_key


def rasterize_triangles_to_physics_grid(
    triangles: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], bool]],
    *,
    origin_world: tuple[float, float, float],
    right_world: tuple[float, float, float],
    up_world: tuple[float, float, float],
    forward_world: tuple[float, float, float],
    x_lim: tuple[float, float],
    z_lim: tuple[float, float],
    y_lim: tuple[float, float],
    seed_local: tuple[float, float, float] = (0.0, 0.0, 0.0),
    cell_m: float = DEFAULT_PHYSICS_CELL_M,
    cache_key: tuple[Any, ...] = (),
    read_duration_ms: float = 0.0,
) -> PhysicsNavGrid | None:
    """Build a reachable multi-layer 2.5D walkable heightfield + clearance map from local triangles.

    Each triangle entry is ``(p0, p1, p2, allow_walkable)`` in grid-local ``(R, U, F)`` meters.
    Set ``allow_walkable=False`` for ship hulls/vehicles so roofs never become walkable floors
    while low bellies and landing-gear struts still block player headroom cleanly.
    """
    if not triangles or cell_m <= 0.1:
        return None

    inv_c = 1.0 / cell_m
    ix_min = int(math.floor(x_lim[0] * inv_c))
    ix_max = int(math.ceil(x_lim[1] * inv_c))
    iz_min = int(math.floor(z_lim[0] * inv_c))
    iz_max = int(math.ceil(z_lim[1] * inv_c))
    min_y_band, max_y_band = y_lim[0], y_lim[1]

    walk_layers: dict[tuple[int, int], list[float]] = {}
    solid_spans: dict[tuple[int, int], list[tuple[float, float]]] = {}
    all_ys: dict[tuple[int, int], list[float]] = {}

    for p0, p1, p2, allow_walk in triangles:
        x0, y0, z0 = p0
        x1, y1, z1 = p1
        x2, y2, z2 = p2
        tmin_x = min(x0, x1, x2)
        tmax_x = max(x0, x1, x2)
        tmin_z = min(z0, z1, z2)
        tmax_z = max(z0, z1, z2)
        if tmax_x < x_lim[0] or tmin_x > x_lim[1] or tmax_z < z_lim[0] or tmin_z > z_lim[1]:
            continue
        ymin = min(y0, y1, y2)
        ymax = max(y0, y1, y2)
        if ymax < min_y_band - 0.5 or ymin > max_y_band + _BODY_MAX_CLEAR_Y_M + 0.5:
            continue

        e1x, e1y, e1z = x1 - x0, y1 - y0, z1 - z0
        e2x, e2y, e2z = x2 - x0, y2 - y0, z2 - z0
        nx = e1y * e2z - e1z * e2y
        ny = e1z * e2x - e1x * e2z
        nz = e1x * e2y - e1y * e2x
        nl = math.sqrt(nx * nx + ny * ny + nz * nz)
        if nl < 1e-5:
            continue
        ny_ratio = abs(ny) / nl
        is_walk = bool(allow_walk and ny_ratio >= _WALKABLE_NORMAL_MIN_Y)
        is_flat_blocker = bool((not is_walk) and ny_ratio >= _OVERHANG_NORMAL_MIN_Y)

        ix0 = max(ix_min, int(math.floor(tmin_x * inv_c)))
        ix1 = min(ix_max, int(math.floor(tmax_x * inv_c)))
        iz0 = max(iz_min, int(math.floor(tmin_z * inv_c)))
        iz1 = min(iz_max, int(math.floor(tmax_z * inv_c)))

        if is_walk or is_flat_blocker:
            v0x, v0z = x1 - x0, z1 - z0
            v1x, v1z = x2 - x0, z2 - z0
            denom = v0x * v1z - v1x * v0z
            if abs(denom) < 1e-6:
                continue
            inv_d = 1.0 / denom
            eps = 0.08 if ((ix1 - ix0) <= 2 and (iz1 - iz0) <= 2) else 0.02
            for ix in range(ix0, ix1 + 1):
                cx = (ix + 0.5) * cell_m
                for iz in range(iz0, iz1 + 1):
                    cz = (iz + 0.5) * cell_m
                    rx, rz = cx - x0, cz - z0
                    u = (rx * v1z - v1x * rz) * inv_d
                    if u < -eps or u > 1.0 + eps:
                        continue
                    v = (v0x * rz - rx * v0z) * inv_d
                    if v < -eps or (u + v) > 1.0 + eps:
                        continue
                    uc = max(0.0, min(1.0, u))
                    vc = max(0.0, min(1.0 - uc, v))
                    y = y0 + uc * (y1 - y0) + vc * (y2 - y0)
                    kcell = (ix, iz)
                    if is_walk:
                        walk_layers.setdefault(kcell, []).append(y)
                        all_ys.setdefault(kcell, []).append(y)
                    else:
                        solid_spans.setdefault(kcell, []).append((y - 0.05, y + 0.05))
            continue

        # Steep/vertical obstacle (walls, railings, crates, landing-gear struts, ship forks)
        if (ix1 - ix0) <= 2 and (iz1 - iz0) <= 2:
            for ix in range(ix0, ix1 + 1):
                for iz in range(iz0, iz1 + 1):
                    solid_spans.setdefault((ix, iz), []).append((ymin, ymax))
        else:
            for (ax, ay, az), (bx, by, bz) in ((p0, p1), (p1, p2), (p2, p0)):
                seg_d = math.hypot(bx - ax, bz - az)
                n_st = max(1, int(math.ceil(seg_d / (cell_m * 0.5))))
                sy_min = min(ay, by)
                sy_max = max(ay, by)
                for k in range(n_st + 1):
                    u = k / n_st
                    px = ax + (bx - ax) * u
                    pz = az + (bz - az) * u
                    kx = int(math.floor(px * inv_c))
                    kz = int(math.floor(pz * inv_c))
                    if ix_min <= kx <= ix_max and iz_min <= kz <= iz_max:
                        solid_spans.setdefault((kx, kz), []).append((sy_min, sy_max))

    # Build valid passable layers per (ix, iz) column
    cand_cells: dict[tuple[int, int, int], float] = {}
    cand_cols: dict[tuple[int, int], tuple[int, ...]] = {}
    for kcell, ys in walk_layers.items():
        ys.sort()
        clusters: list[float] = []
        for y in ys:
            if not clusters or (y - clusters[-1]) > _LAYER_CLUSTER_Y_M:
                clusters.append(y)
            else:
                clusters[-1] = y
        spans = solid_spans.get(kcell, ())
        other_ys = all_ys.get(kcell, ())
        valid: list[float] = []
        for cy in clusters:
            if cy < min_y_band or cy > max_y_band:
                continue
            blocked = False
            for smin, smax in spans:
                if smax >= cy + _BODY_MIN_CLEAR_Y_M and smin <= cy + _BODY_MAX_CLEAR_Y_M:
                    blocked = True
                    break
            if not blocked:
                for oy in other_ys:
                    if cy + _OVERHANG_MIN_Y_M <= oy <= cy + _OVERHANG_MAX_Y_M:
                        blocked = True
                        break
            if not blocked:
                valid.append(cy)
        if valid:
            ix, iz = kcell
            lids: list[int] = []
            for lidx, vy in enumerate(valid):
                cand_cells[(ix, iz, lidx)] = vy
                lids.append(lidx)
            cand_cols[kcell] = tuple(lids)

    if len(cand_cells) < _MIN_REACHABLE_CELLS:
        return None

    # Flood-fill from player seed so unreachable roofs, catwalks, and crate tops are excluded
    sx, sy, sz = seed_local
    sbx, sbz = int(math.floor(sx * inv_c)), int(math.floor(sz * inv_c))
    seed_key: tuple[int, int, int] | None = None
    best_seed_score = float('inf')
    for r in range(0, 7):
        for dx in range(-r, r + 1):
            for dz in range(-r, r + 1):
                if r > 0 and abs(dx) != r and abs(dz) != r:
                    continue
                col = cand_cols.get((sbx + dx, sbz + dz))
                if not col:
                    continue
                cx = (sbx + dx + 0.5) * cell_m
                cz = (sbz + dz + 0.5) * cell_m
                hd = math.hypot(cx - sx, cz - sz)
                if hd > 5.0:
                    continue
                for lidx in col:
                    k = (sbx + dx, sbz + dz, lidx)
                    vd = abs(cand_cells[k] - sy)
                    if vd > 2.2:
                        continue
                    sc = hd + vd * 3.0
                    if sc < best_seed_score:
                        best_seed_score = sc
                        seed_key = k
        if seed_key is not None and r * cell_m > best_seed_score:
            break

    dirs4 = ((1, 0), (-1, 0), (0, 1), (0, -1))
    if seed_key is not None:
        reachable: dict[tuple[int, int, int], float] = {seed_key: cand_cells[seed_key]}
        fq: deque[tuple[int, int, int]] = deque([seed_key])
        while fq:
            cur = fq.popleft()
            ix, iz, _l = cur
            cy = reachable[cur]
            for dx, dz in dirs4:
                nx, nz = ix + dx, iz + dz
                col = cand_cols.get((nx, nz))
                if not col:
                    continue
                for nidx in col:
                    nk = (nx, nz, nidx)
                    if nk in reachable:
                        continue
                    ny = cand_cells[nk]
                    if abs(ny - cy) <= MAX_STEP_Y_M:
                        reachable[nk] = ny
                        fq.append(nk)
        cells = reachable
    else:
        cells = cand_cells

    if len(cells) < _MIN_REACHABLE_CELLS:
        return None

    col_layers_mut: dict[tuple[int, int], list[int]] = {}
    for ix, iz, lidx in cells:
        col_layers_mut.setdefault((ix, iz), []).append(lidx)
    col_layers: dict[tuple[int, int], tuple[int, ...]] = {
        k: tuple(sorted(v)) for k, v in col_layers_mut.items()
    }

    # Multi-source BFS obstacle/railing/drop-off clearance distance field
    clearance: dict[tuple[int, int, int], float] = {}
    cq: deque[tuple[int, int, int]] = deque()
    for key, cy in cells.items():
        ix, iz, _l = key
        is_edge = False
        for dx, dz in dirs4:
            nx, nz = ix + dx, iz + dz
            col = col_layers.get((nx, nz))
            if not col or not any(abs(cells[(nx, nz, nl)] - cy) <= MAX_STEP_Y_M for nl in col):
                is_edge = True
                break
        if is_edge:
            clearance[key] = 0.0
            cq.append(key)

    while cq:
        cur = cq.popleft()
        cd = clearance[cur]
        cy = cells[cur]
        ix, iz, _l = cur
        nd = cd + cell_m
        for dx, dz in dirs4:
            nx, nz = ix + dx, iz + dz
            col = col_layers.get((nx, nz))
            if not col:
                continue
            for nl in col:
                nk = (nx, nz, nl)
                if abs(cells[nk] - cy) <= MAX_STEP_Y_M and nd < clearance.get(nk, float('inf')):
                    clearance[nk] = nd
                    cq.append(nk)

    min_lx = min((k[0] + 0.5) * cell_m for k in cells)
    max_lx = max((k[0] + 0.5) * cell_m for k in cells)
    min_ly = min(cells.values())
    max_ly = max(cells.values())
    min_lz = min((k[1] + 0.5) * cell_m for k in cells)
    max_lz = max((k[1] + 0.5) * cell_m for k in cells)

    return PhysicsNavGrid(
        cache_key=cache_key,
        origin_world=origin_world,
        right_world=right_world,
        up_world=up_world,
        forward_world=forward_world,
        cell_m=cell_m,
        cells=cells,
        col_layers=col_layers,
        clearance=clearance,
        local_bmin=(min_lx, min_ly, min_lz),
        local_bmax=(max_lx, max_ly, max_lz),
        triangle_count=len(triangles),
        cell_count=len(cells),
        read_duration_ms=round(read_duration_ms, 2),
    )
