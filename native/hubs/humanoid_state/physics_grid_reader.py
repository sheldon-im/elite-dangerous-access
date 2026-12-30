"""Pure read-only Cobra fPhysics PhysicsWorld and PropNPC dynamic-obstacle readers.

Reads Frontier's live ``PhysicsWorld`` / ``fPhysics::Scene`` static & dynamic collision
meshes once per non-NavMesh on-foot zone (such as Hangars), builds a cached 2.5D walkable
``PhysicsNavGrid``, and reads live ``AIDynamicObstacle_PropNPC`` cylinders inside normal
world snapshots.
"""
from __future__ import annotations

import math
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from ._transforms import _is_orthonormal_basis
from native.core.memory import _is_plausible_user_ptr, _packet_invalidated, _read_chunked
from native.collector.packet_session import PacketAnchorChanged
from .constants import (
    KNOWN_HUMANOID_RECIPES_BY_BUILD,
    POOL_TAIL_SLAB_OFF,
    SLAB_FIRST_INST_OFF,
    HumanoidBuildRecipe,
)
from .physics_grid_model import (
    DEFAULT_PHYSICS_CELL_M,
    MAX_STEP_Y_M,
    PhysicsNavGrid,
    is_ship_hull_collision_mask,
    keep_humanoid_collision_mask,
    mat4_mul_pt,
    rasterize_triangles_to_physics_grid,
)
from .world_reader import resolve_entity_xform, walk_cobra_pool_slabs

_MAX_BODIES_WALK = 3000
_MAX_BODY_CHUNK = 900
_MAX_BODY_RETRIES = 6
_MAX_COMPOUND_CHILDREN = 256
_MAX_MESH_JOBS = 512
_MAX_MESH_VERTS = 100_000
_MAX_MESH_TRIS = 200_000
_MAX_TOTAL_TRIS = 140_000
_MAX_BODY_SPAN_M = 240.0
_MAX_PROP_NPCS_SCAN = 48
_MAX_PROP_NPCS_OUT = 32
_PROP_NPC_MAX_HORIZ_M = 45.0
_PROP_NPC_MAX_VERT_M = 4.0


def _is_plausible_array_ptr(addr: int) -> bool:
    """Validate 2-byte-aligned user-mode buffer pointers (float32 vertex / uint16 index arrays)."""
    return isinstance(addr, int) and 0x10000 <= addr <= 0x00007FFFFFFF0000 and (addr & 1) == 0

__all__ = [
    'DEFAULT_PHYSICS_CELL_M',
    'MAX_STEP_Y_M',
    'PhysicsNavGrid',
    'PhysicsNavGridReader',
    'is_ship_hull_collision_mask',
    'keep_humanoid_collision_mask',
    'mat4_mul_pt',
    'rasterize_triangles_to_physics_grid',
    'read_prop_npc_obstacles_in_packet',
]


def read_prop_npc_obstacles_in_packet(
    session: Any,
    mb: int,
    recipe: HumanoidBuildRecipe,
    *,
    tid_xform: int,
    player_ent: int,
    player_pos: tuple[float, float, float],
    player_up: tuple[float, float, float],
) -> tuple[tuple[float, float, float, float], ...]:
    """Read nearby ``AIDynamicObstacle_PropNPC`` cylinders ``(wx, wy, wz, radius_m)`` in-packet."""
    if not recipe.prop_npc_obstacle_pool_rva or not recipe.prop_npc_obstacle_vtable_rva:
        return ()
    try:
        items, _ = walk_cobra_pool_slabs(
            session, mb, recipe.prop_npc_obstacle_pool_rva, recipe.prop_npc_obstacle_vtable_rva, max_slabs=2,
        )
    except Exception:
        return ()

    rad_off = recipe.prop_npc_obstacle_radius_offset
    px, py, pz = player_pos
    ux, uy, uz = player_up
    found: list[tuple[float, float, float, float, float]] = []
    for _caddr, ent_iface, off, buf in items[:_MAX_PROP_NPCS_SCAN]:
        if not _is_plausible_user_ptr(ent_iface) or ent_iface == player_ent:
            continue
        rad = 0.45
        if rad_off > 0 and off + rad_off + 4 <= len(buf):
            raw_r = struct.unpack_from('<f', buf, off + rad_off)[0]
            if math.isfinite(raw_r) and 0.2 <= raw_r <= 2.5:
                rad = float(raw_r)
        try:
            xf = resolve_entity_xform(session, mb, ent_iface, tid_xform, recipe)
        except Exception:
            continue
        if xf is None or xf[1] is None:
            continue
        pos = xf[1]
        if not all(math.isfinite(v) for v in pos):
            continue
        dx, dy, dz = pos[0] - px, pos[1] - py, pos[2] - pz
        vert = dx * ux + dy * uy + dz * uz
        if abs(vert) > _PROP_NPC_MAX_VERT_M:
            continue
        d2 = dx * dx + dy * dy + dz * dz
        horiz = math.sqrt(max(0.0, d2 - vert * vert))
        if not (0.35 <= horiz <= _PROP_NPC_MAX_HORIZ_M):
            continue
        if any(
            (pos[0] - fx) ** 2 + (pos[1] - fy) ** 2 + (pos[2] - fz) ** 2 < 0.35 * 0.35
            for _hd, fx, fy, fz, _fr in found
        ):
            continue
        found.append((horiz, pos[0], pos[1], pos[2], rad))

    found.sort(key=lambda item: item[0])
    return tuple((fx, fy, fz, fr) for _hd, fx, fy, fz, fr in found[:_MAX_PROP_NPCS_OUT])


class PhysicsNavGridReader:
    """Cached, pure read-only reader for live Cobra ``PhysicsWorld`` 2.5D walkable grids."""

    def __init__(self) -> None:
        self._identity: tuple[int | None, str | None, str, int] | None = None
        self._cached_grid: PhysicsNavGrid | None = None
        self._cached_zone: str = ''
        self._cached_scene_ptr: int = 0

    def invalidate(self) -> None:
        self._identity = None
        self._cached_grid = None
        self._cached_zone = ''
        self._cached_scene_ptr = 0

    def cached_grid(self) -> PhysicsNavGrid | None:
        return self._cached_grid

    def _ensure_identity(
        self, session: Any, game: dict[str, Any] | None,
    ) -> tuple[bool, str | None, int | None, HumanoidBuildRecipe | None]:
        if session is None or getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
            return False, None, None, None
        s_bid = getattr(session, 'build_id', None)
        g_bid = game.get('build_id') if isinstance(game, dict) else None
        if isinstance(s_bid, str) and s_bid and isinstance(g_bid, str) and g_bid and s_bid != g_bid:
            self.invalidate()
            return False, None, None, None
        bid = s_bid or g_bid
        if not isinstance(bid, str) or bid not in KNOWN_HUMANOID_RECIPES_BY_BUILD:
            self.invalidate()
            return False, None, None, None
        recipe = KNOWN_HUMANOID_RECIPES_BY_BUILD[bid]
        if (
            not recipe.physics_world_pool_rva
            or not recipe.physics_world_vtable_rva
            or not recipe.physics_scene_vtable_rva
            or not recipe.physics_trimesh_shape_vtable_rva
            or not recipe.physics_compound_shape_vtable_rva
        ):
            self.invalidate()
            return False, None, None, None
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            self.invalidate()
            return False, None, None, None
        s_game = getattr(session, 'game', None)
        pid_raw = (game.get('pid') if isinstance(game, dict) else None) or (
            s_game.get('pid') if isinstance(s_game, dict) else None
        )
        pid = int(pid_raw) if isinstance(pid_raw, int) else None
        creation_raw = (game.get('creation') if isinstance(game, dict) else None) or (
            s_game.get('creation') if isinstance(s_game, dict) else None
        )
        creation = str(creation_raw) if creation_raw is not None else None
        cur_id = (pid, creation, bid, mb)
        if self._identity is not None and self._identity != cur_id:
            self.invalidate()
        self._identity = cur_id
        return True, bid, mb, recipe

    @staticmethod
    def _close_packet(session: Any) -> None:
        if getattr(session, 'packet_id', None) is not None:
            try:
                session.end()
            except Exception:
                try:
                    session.discard()
                except Exception:
                    pass

    @staticmethod
    def _read_scene_header(
        session: Any, mb: int, recipe: HumanoidBuildRecipe,
    ) -> tuple[int, int, int] | None:
        """Read ``(scene_ptr, body_head, body_sentinel)`` verifying PhysicsWorld & Scene vtables."""
        pw_hdr = session.module_read(recipe.physics_world_pool_rva, 0x80)
        if len(pw_hdr) < POOL_TAIL_SLAB_OFF + 8:
            return None
        pw_tail = struct.unpack_from('<Q', pw_hdr, POOL_TAIL_SLAB_OFF)[0]
        if not _is_plausible_user_ptr(pw_tail):
            return None
        pw_addr = pw_tail + SLAB_FIRST_INST_OFF
        read_sz = recipe.physics_scene_offset + 8
        pw = session.read(
            pw_addr, read_sz,
            mb + recipe.physics_world_pool_rva + POOL_TAIL_SLAB_OFF,
            pw_tail, SLAB_FIRST_INST_OFF + read_sz,
        )
        if len(pw) < read_sz or struct.unpack_from('<Q', pw, 0)[0] - mb != recipe.physics_world_vtable_rva:
            return None
        scene_ptr = struct.unpack_from('<Q', pw, recipe.physics_scene_offset)[0]
        if not _is_plausible_user_ptr(scene_ptr):
            return None
        scene_sz = max(recipe.physics_scene_body_list_offset, recipe.physics_scene_body_sentinel_offset) + 0x10
        sraw = session.read(scene_ptr, scene_sz, pw_addr + recipe.physics_scene_offset, scene_ptr, scene_sz)
        if len(sraw) < scene_sz or struct.unpack_from('<Q', sraw, 0)[0] - mb != recipe.physics_scene_vtable_rva:
            return None
        head = struct.unpack_from('<Q', sraw, recipe.physics_scene_body_list_offset)[0]
        sentinel = scene_ptr + recipe.physics_scene_body_sentinel_offset
        return scene_ptr, head, sentinel

    def read_physics_grid(
        self,
        session: Any,
        game: dict[str, Any],
        *,
        origin_world: tuple[float, float, float],
        right_world: tuple[float, float, float],
        up_world: tuple[float, float, float],
        forward_world: tuple[float, float, float],
        zone: str = '',
        anchor_points_world: tuple[tuple[float, float, float], ...] = (),
        cell_m: float = DEFAULT_PHYSICS_CELL_M,
    ) -> PhysicsNavGrid | None:
        """Read or reuse the cached 2.5D walkable ``PhysicsNavGrid`` around ``origin_world``."""
        ok, _bid, mb, recipe = self._ensure_identity(session, game)
        if not ok or mb is None or recipe is None:
            return None
        if not _is_orthonormal_basis(right_world, up_world, forward_world):
            return None
        if getattr(session, 'packet_id', None) is not None or not callable(getattr(session, 'module_read', None)):
            return None

        t0 = time.monotonic()
        fast = bool(getattr(session, 'supports_fast_packet', False))

        # Step 1: Lightweight scene header probe -> 0ms cache hit if scene, zone & bounds still match
        scene_info: tuple[int, int, int] | None = None
        try:
            session.begin(1200, 1200, fast=fast)
            scene_info = self._read_scene_header(session, mb, recipe)
        except (PacketAnchorChanged, NativeReadError, struct.error, ValueError):
            scene_info = None
        finally:
            self._close_packet(session)
        if scene_info is None:
            return None
        scene_ptr, head, sentinel = scene_info

        if (
            self._cached_grid is not None
            and self._cached_scene_ptr == scene_ptr
            and self._cached_zone == zone
            and self._cached_grid.contains_world_point(origin_world, margin_m=3.0)
        ):
            return self._cached_grid

        def _world_to_local(w: tuple[float, float, float]) -> tuple[float, float, float]:
            dx, dy, dz = w[0] - origin_world[0], w[1] - origin_world[1], w[2] - origin_world[2]
            return (
                dx * right_world[0] + dy * right_world[1] + dz * right_world[2],
                dx * up_world[0] + dy * up_world[1] + dz * up_world[2],
                dx * forward_world[0] + dy * forward_world[1] + dz * forward_world[2],
            )

        # Compute dynamic local ROI from player origin + nearby same-zone targets (zero hardcoded offsets)
        anchor_locals: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)]
        for pt in anchor_points_world:
            if pt is not None and all(math.isfinite(v) for v in pt):
                lp = _world_to_local(pt)
                if math.hypot(lp[0], lp[2]) <= 185.0 and abs(lp[1]) <= 14.0:
                    anchor_locals.append(lp)

        ax_min, ax_max = min(p[0] for p in anchor_locals), max(p[0] for p in anchor_locals)
        az_min, az_max = min(p[2] for p in anchor_locals), max(p[2] for p in anchor_locals)
        ay_min, ay_max = min(p[1] for p in anchor_locals), max(p[1] for p in anchor_locals)
        mid_x, mid_z = (ax_min + ax_max) * 0.5, (az_min + az_max) * 0.5
        half_x = max(46.0, min(145.0, (ax_max - ax_min) * 0.5 + 32.0))
        half_z = max(46.0, min(145.0, (az_max - az_min) * 0.5 + 32.0))
        x_lim = (mid_x - half_x, mid_x + half_x)
        z_lim = (mid_z - half_z, mid_z + half_z)
        y_lim = (ay_min - 3.0, ay_max + 2.8)
        body_y_lo, body_y_hi = y_lim[0] - 1.5, y_lim[1] + 2.5

        # Step 2: Walk Scene + 0x70 body linked list in bounded chunks with retry on transient motion
        body_vts = set(recipe.physics_body_vtables)
        bodies: list[tuple[int, bytes, int]] = []
        cur = head
        slot_addr = scene_ptr + recipe.physics_scene_body_list_offset
        seen: set[int] = set()
        retries = 0
        while (
            _is_plausible_user_ptr(cur)
            and cur != sentinel
            and cur not in seen
            and len(seen) < _MAX_BODIES_WALK
            and retries < _MAX_BODY_RETRIES
        ):
            try:
                session.begin(3500, 10000, fast=fast)
                for _ in range(_MAX_BODY_CHUNK):
                    if not (_is_plausible_user_ptr(cur) and cur != sentinel and cur not in seen):
                        break
                    braw = session.read(cur, 0xE0, slot_addr, cur, 0xE0)
                    seen.add(cur)
                    nxt = struct.unpack_from('<Q', braw, 0x10)[0]
                    bvt = struct.unpack_from('<Q', braw, 0)[0] - mb
                    q80 = struct.unpack_from('<Q', braw, 0x80)[0]
                    if (not body_vts or bvt in body_vts) and q80 != 0x8:
                        bmin = struct.unpack_from('<3f', braw, 0x40)
                        bmax = struct.unpack_from('<3f', braw, 0x50)
                        if (
                            all(math.isfinite(v) for v in bmin + bmax)
                            and bmin[0] <= bmax[0]
                            and max(bmax[0] - bmin[0], bmax[1] - bmin[1], bmax[2] - bmin[2]) <= _MAX_BODY_SPAN_M
                        ):
                            rufs = [
                                _world_to_local((ix, iy, iz))
                                for ix in (bmin[0], bmax[0])
                                for iy in (bmin[1], bmax[1])
                                for iz in (bmin[2], bmax[2])
                            ]
                            if (
                                max(p[0] for p in rufs) >= x_lim[0] - 4.0
                                and min(p[0] for p in rufs) <= x_lim[1] + 4.0
                                and max(p[2] for p in rufs) >= z_lim[0] - 4.0
                                and min(p[2] for p in rufs) <= z_lim[1] + 4.0
                                and max(p[1] for p in rufs) >= body_y_lo
                                and min(p[1] for p in rufs) <= body_y_hi
                            ):
                                bodies.append((cur, braw, q80))
                    slot_addr = cur + 0x10
                    cur = nxt
            except (PacketAnchorChanged, NativeReadError, struct.error, ValueError):
                retries += 1
            finally:
                self._close_packet(session)

        if not bodies:
            return None

        # Step 3: Collect filtered TriMesh geometry descriptors in resilient chunks so one moving
        # dynamic body invalidating a packet never drops subsequent static Hangar/stair bodies.
        tri_vt = recipe.physics_trimesh_shape_vtable_rva
        cmp_vt = recipe.physics_compound_shape_vtable_rva
        mesh_jobs: list[tuple[int, int, int, int, int, tuple[float, ...], tuple[float, ...] | None, int]] = []
        bi = 0
        s3_retries = 0
        last_err_bi = -1
        while bi < len(bodies) and len(mesh_jobs) < _MAX_MESH_JOBS and s3_retries < 12:
            chunk_end = min(len(bodies), bi + 24)
            try:
                session.begin(3800, 12000, fast=fast)
                while bi < chunk_end and len(mesh_jobs) < _MAX_MESH_JOBS:
                    bp, braw, q80 = bodies[bi]
                    bm = struct.unpack_from('<16f', braw, 0x90)
                    sh = struct.unpack_from('<Q', braw, 0x38)[0]
                    if not _is_plausible_user_ptr(sh):
                        bi += 1
                        continue
                    sraw = session.read(sh, 0x80, bp + 0x38, sh, 0x80)
                    svt = struct.unpack_from('<Q', sraw, 0)[0] - mb
                    if svt == tri_vt:
                        if keep_humanoid_collision_mask(q80):
                            g = struct.unpack_from('<Q', sraw, 0x20)[0]
                            if _is_plausible_user_ptr(g):
                                gr = session.read(g, 0x58, sh + 0x20, g, 0x58)
                                nv, nt = struct.unpack_from('<QQ', gr, 0)
                                vp, ip = struct.unpack_from('<QQ', gr, 0x40)
                                if 0 < nv < _MAX_MESH_VERTS and 0 < nt < _MAX_MESH_TRIS and _is_plausible_array_ptr(vp) and _is_plausible_array_ptr(ip):
                                    mesh_jobs.append((g, vp, ip, nv, nt, bm, None, q80))
                    elif svt == cmp_vt:
                        ch_cnt = struct.unpack_from('<I', sraw, 0x40)[0]
                        ch_arr = struct.unpack_from('<Q', sraw, 0x50)[0]
                        if 0 < ch_cnt <= _MAX_COMPOUND_CHILDREN and _is_plausible_user_ptr(ch_arr):
                            craw = _read_chunked(session, ch_arr, ch_cnt * 0x50, sh + 0x50, ch_arr, ch_cnt * 0x50)
                            for ci in range(ch_cnt):
                                if len(mesh_jobs) >= _MAX_MESH_JOBS:
                                    break
                                cshape = struct.unpack_from('<Q', craw, ci * 0x50)[0]
                                cmask = struct.unpack_from('<Q', craw, ci * 0x50 + 8)[0]
                                if not keep_humanoid_collision_mask(cmask) or not _is_plausible_user_ptr(cshape):
                                    continue
                                cm = struct.unpack_from('<16f', craw, ci * 0x50 + 0x10)
                                cs = session.read(cshape, 0x30, ch_arr + ci * 0x50, cshape, 0x30)
                                if struct.unpack_from('<Q', cs, 0)[0] - mb != tri_vt:
                                    continue
                                cg = struct.unpack_from('<Q', cs, 0x20)[0]
                                if not _is_plausible_user_ptr(cg):
                                    continue
                                gr = session.read(cg, 0x58, cshape + 0x20, cg, 0x58)
                                nv, nt = struct.unpack_from('<QQ', gr, 0)
                                vp, ip = struct.unpack_from('<QQ', gr, 0x40)
                                if 0 < nv < _MAX_MESH_VERTS and 0 < nt < _MAX_MESH_TRIS and _is_plausible_array_ptr(vp) and _is_plausible_array_ptr(ip):
                                    mesh_jobs.append((cg, vp, ip, nv, nt, bm, cm, cmask))
                    bi += 1
            except (PacketAnchorChanged, NativeReadError, struct.error, ValueError):
                s3_retries += 1
                if last_err_bi == bi or not _packet_invalidated(session):
                    bi += 1
                    last_err_bi = -1
                else:
                    last_err_bi = bi
            finally:
                self._close_packet(session)

        if not mesh_jobs:
            return None

        # Step 4: Read TriMesh vertex & index buffers and project into grid-local coordinates
        tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], bool]] = []
        for cg, vp, ip, nv, nt, bm, cm, cmask in mesh_jobs:
            if len(tris) >= _MAX_TOTAL_TRIS:
                break
            vraw = iraw = b''
            try:
                session.begin(3800, 12000, fast=fast)
                vraw = _read_chunked(session, vp, nv * 12, cg + 0x40, vp, nv * 12)
                iraw = _read_chunked(session, ip, nt * 6, cg + 0x48, ip, nt * 6)
            except (PacketAnchorChanged, NativeReadError, struct.error, ValueError):
                continue
            finally:
                self._close_packet(session)
            if len(vraw) < nv * 12 or len(iraw) < nt * 6:
                continue
            allow_walk = not is_ship_hull_collision_mask(cmask)
            verts_loc: list[tuple[float, float, float]] = []
            for vi in range(nv):
                vx, vy, vz = struct.unpack_from('<3f', vraw, vi * 12)
                if cm is not None:
                    vx, vy, vz = mat4_mul_pt(cm, vx, vy, vz)
                verts_loc.append(_world_to_local(mat4_mul_pt(bm, vx, vy, vz)))
            for ti in range(nt):
                i0, i1, i2 = struct.unpack_from('<3H', iraw, ti * 6)
                if i0 >= nv or i1 >= nv or i2 >= nv:
                    continue
                p0, p1, p2 = verts_loc[i0], verts_loc[i1], verts_loc[i2]
                if max(p0[1], p1[1], p2[1]) < body_y_lo or min(p0[1], p1[1], p2[1]) > body_y_hi:
                    continue
                tris.append((p0, p1, p2, allow_walk))
                if len(tris) >= _MAX_TOTAL_TRIS:
                    break

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        grid = rasterize_triangles_to_physics_grid(
            tris,
            origin_world=origin_world,
            right_world=right_world,
            up_world=up_world,
            forward_world=forward_world,
            x_lim=x_lim,
            z_lim=z_lim,
            y_lim=y_lim,
            seed_local=(0.0, 0.0, 0.0),
            cell_m=cell_m,
            cache_key=(scene_ptr, zone, len(tris)),
            read_duration_ms=elapsed_ms,
        )
        if grid is not None:
            self._cached_grid = grid
            self._cached_zone = zone
            self._cached_scene_ptr = scene_ptr
        return grid
