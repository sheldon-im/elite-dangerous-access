"""Pure read-only Cobra fPhysics PhysicsWorld and PropNPC dynamic-obstacle readers.

Reads Frontier's live ``PhysicsWorld`` / ``fPhysics::Scene`` static & dynamic collision
meshes once per non-NavMesh on-foot zone (such as Hangars), builds a cached 2.5D walkable
``PhysicsNavGrid``, and reads live ``AIDynamicObstacle_PropNPC`` cylinders inside normal
world snapshots.
"""
from __future__ import annotations

import math
import struct
import threading
import time
from typing import Any

from elite_access.native_client import NativeReadError
from ._transforms import _is_orthonormal_basis
from native.core.memory import _is_plausible_user_ptr, _packet_invalidated, _read_chunked
from native.collector.packet_session import PacketAnchorChanged
from .constants import (
    MAX_SLABS_PER_POOL,
    POOL_TAIL_SLAB_OFF,
    SLAB_FIRST_INST_OFF,
    HumanoidBuildRecipe,
    resolve_humanoid_recipe,
)
from .physics_grid_model import (
    BOARDING_SANCTUARY_RADIUS_M,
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
    'BOARDING_SANCTUARY_RADIUS_M',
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
    ph = recipe.physics_layout
    if ph is None or not ph.prop_npc_obstacle_pool_rva or not ph.prop_npc_obstacle_vtable_rva:
        return ()
    try:
        items, _ = walk_cobra_pool_slabs(
            session, mb, ph.prop_npc_obstacle_pool_rva, ph.prop_npc_obstacle_vtable_rva,
            max_slabs=MAX_SLABS_PER_POOL,
        )
    except Exception:
        return ()

    rad_off = ph.prop_npc_obstacle_radius_offset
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
        self._lock = threading.Lock()
        self._job_key: tuple[Any, ...] | None = None
        self._job_cancel: threading.Event | None = None
        self._job_in_flight: bool = False
        self._job_thread: threading.Thread | None = None
        self._job_result: tuple[tuple[Any, ...], PhysicsNavGrid | None] | None = None

    def _cancel_pending_job_locked(self) -> None:
        if self._job_cancel is not None:
            self._job_cancel.set()
        self._job_cancel = None
        self._job_key = None
        self._job_in_flight = False
        self._job_result = None

    def invalidate(self) -> None:
        with self._lock:
            self._cancel_pending_job_locked()
        self._identity = None
        self._cached_grid = None
        self._cached_zone = ''
        self._cached_scene_ptr = 0

    def cached_grid(self) -> PhysicsNavGrid | None:
        return self._cached_grid

    def is_raster_in_flight(self) -> bool:
        with self._lock:
            return self._job_in_flight

    def has_pending_job(self) -> bool:
        with self._lock:
            return bool(self._job_in_flight or self._job_result is not None)

    def wait_pending_job(self, timeout_s: float = 2.0) -> PhysicsNavGrid | None:
        """Wait for an in-flight background rasterization job (for deterministic tests)."""
        with self._lock:
            thread = self._job_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_s)
        with self._lock:
            if self._job_result is not None:
                job_key, grid = self._job_result
                self._job_result = None
                self._job_key = None
                if grid is not None and len(job_key) >= 3:
                    self._cached_grid = grid
                    self._cached_scene_ptr = job_key[1]
                    self._cached_zone = job_key[2]
                return grid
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
        recipe = resolve_humanoid_recipe(bid)
        if recipe is None or recipe.physics_layout is None:
            self.invalidate()
            return False, None, None, None
        ph = recipe.physics_layout
        if (
            not ph.physics_world_pool_rva
            or not ph.physics_world_vtable_rva
            or not ph.physics_scene_vtable_rva
            or not ph.physics_trimesh_shape_vtable_rva
            or not ph.physics_compound_shape_vtable_rva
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
        assert isinstance(bid, str)
        cur_id = (pid, creation, bid, mb)
        if self._identity is not None and self._identity != cur_id:
            self.invalidate()
        self._identity = cur_id
        return True, bid, mb, recipe

    @staticmethod
    def _discard_packet(session: Any) -> None:
        if getattr(session, 'packet_id', None) is not None:
            try:
                session.discard()
            except Exception:
                pass

    @staticmethod
    def _end_and_validate_packet(session: Any) -> None:
        end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
        if callable(end_fn):
            end_res = end_fn()
            if isinstance(end_res, dict) and end_res.get('validated') is not True:
                raise PacketAnchorChanged('packet_validation_failed')

    @staticmethod
    def _read_scene_header(
        session: Any, mb: int, recipe: HumanoidBuildRecipe,
    ) -> tuple[int, int, int] | None:
        """Read ``(scene_ptr, body_head, body_sentinel)`` verifying PhysicsWorld & Scene vtables."""
        ph = recipe.physics_layout
        if ph is None:
            return None
        pw_hdr = session.module_read(ph.physics_world_pool_rva, 0x80)
        if len(pw_hdr) < POOL_TAIL_SLAB_OFF + 8:
            return None
        pw_tail = struct.unpack_from('<Q', pw_hdr, POOL_TAIL_SLAB_OFF)[0]
        if not _is_plausible_user_ptr(pw_tail):
            return None
        pw_addr = pw_tail + SLAB_FIRST_INST_OFF
        read_sz = ph.physics_scene_offset + 8
        pw = session.read(
            pw_addr, read_sz,
            mb + ph.physics_world_pool_rva + POOL_TAIL_SLAB_OFF,
            pw_tail, SLAB_FIRST_INST_OFF + read_sz,
        )
        if len(pw) < read_sz or struct.unpack_from('<Q', pw, 0)[0] - mb != ph.physics_world_vtable_rva:
            return None
        scene_ptr = struct.unpack_from('<Q', pw, ph.physics_scene_offset)[0]
        if not _is_plausible_user_ptr(scene_ptr):
            return None
        scene_sz = max(ph.physics_scene_body_list_offset, ph.physics_scene_body_sentinel_offset) + 0x10
        sraw = session.read(scene_ptr, scene_sz, pw_addr + ph.physics_scene_offset, scene_ptr, scene_sz)
        if len(sraw) < scene_sz or struct.unpack_from('<Q', sraw, 0)[0] - mb != ph.physics_scene_vtable_rva:
            return None
        head = struct.unpack_from('<Q', sraw, ph.physics_scene_body_list_offset)[0]
        sentinel = scene_ptr + ph.physics_scene_body_sentinel_offset
        return scene_ptr, head, sentinel

    @staticmethod
    def _read_boarding_sanctuaries_in_packet(
        session: Any, mb: int, recipe: HumanoidBuildRecipe,
    ) -> tuple[tuple[float, float, float], ...]:
        """Best-effort read of ``BoardableVesselComponent`` boarding rings in current Hangar."""
        if not (
            recipe.boardable_vessel_pool_rva
            and recipe.boardable_vessel_vtable_rva
            and recipe.xform_type_id_rva
            and recipe.boardable_vessel_trigger_holder_offset > 0
            and recipe.boardable_vessel_trigger_entity_offset > 0
        ):
            return ()
        try:
            tid_raw = session.module_read(recipe.xform_type_id_rva, 4)
            if len(tid_raw) < 4:
                return ()
            tid_xform = struct.unpack('<I', tid_raw)[0]
            if not (1 <= tid_xform <= 65535):
                return ()
            vessels, _ = walk_cobra_pool_slabs(
                session, mb, recipe.boardable_vessel_pool_rva, recipe.boardable_vessel_vtable_rva, max_slabs=4,
            )
            h_off = recipe.boardable_vessel_trigger_holder_offset
            v_off = recipe.boardable_vessel_trigger_volume_offset
            e_off = recipe.boardable_vessel_trigger_entity_offset
            out: list[tuple[float, float, float]] = []
            for caddr, ent_iface, off, buf in vessels[:8]:
                if not _is_plausible_user_ptr(ent_iface) or off + h_off + 8 > len(buf):
                    continue
                holder_ptr = struct.unpack_from('<Q', buf, off + h_off)[0]
                if not _is_plausible_user_ptr(holder_ptr):
                    continue
                hraw = session.read(holder_ptr + v_off, 8, caddr + h_off, holder_ptr, v_off + 0x20)
                if len(hraw) < 8:
                    continue
                vol_ptr = struct.unpack('<Q', hraw[:8])[0]
                if not _is_plausible_user_ptr(vol_ptr):
                    continue
                vraw = session.read(vol_ptr + e_off, 8, holder_ptr + v_off, vol_ptr, e_off + 0x20)
                if len(vraw) < 8:
                    continue
                ring_ent = struct.unpack('<Q', vraw[:8])[0]
                if not _is_plausible_user_ptr(ring_ent):
                    continue
                rxf = resolve_entity_xform(session, mb, ring_ent, tid_xform, recipe)
                if rxf is not None and rxf[1] is not None and all(math.isfinite(v) for v in rxf[1]):
                    out.append(rxf[1])
            return tuple(out)
        except (PacketAnchorChanged, NativeReadError, struct.error, ValueError):
            return ()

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
        sanctuary_points_world: tuple[tuple[float, float, float], ...] = (),
        sanctuary_radius_m: float = BOARDING_SANCTUARY_RADIUS_M,
        cell_m: float = DEFAULT_PHYSICS_CELL_M,
        sync: bool = False,
    ) -> PhysicsNavGrid | None:
        """Read or reuse the cached 2.5D walkable ``PhysicsNavGrid`` around ``origin_world``.

        When ``sync=False`` (default), heavy triangle rasterization + 8-connected Chamfer
        runs on a single-flight background worker thread so caller polling never blocks.
        Returns ``None`` while rasterization is in-flight and returns the cached grid once ready.
        """
        ok, _bid, mb, recipe = self._ensure_identity(session, game)
        if not ok or mb is None or recipe is None or recipe.physics_layout is None:
            return None
        ph = recipe.physics_layout
        if not _is_orthonormal_basis(right_world, up_world, forward_world):
            return None
        if getattr(session, 'packet_id', None) is not None or not callable(getattr(session, 'module_read', None)):
            return None

        t0 = time.monotonic()
        fast = bool(getattr(session, 'supports_fast_packet', False))

        # Step 1: Lightweight scene header probe -> 0ms cache hit if scene, zone & bounds still match
        scene_info: tuple[int, int, int] | None = None
        detected_sanctuaries: tuple[tuple[float, float, float], ...] = sanctuary_points_world
        try:
            session.begin(1200, 1200, fast=fast)
            raw_scene = self._read_scene_header(session, mb, recipe)
            raw_sanctuaries = detected_sanctuaries
            if raw_scene is not None and zone == 'hangar' and not raw_sanctuaries:
                raw_sanctuaries = self._read_boarding_sanctuaries_in_packet(session, mb, recipe)
            self._end_and_validate_packet(session)
            scene_info = raw_scene
            detected_sanctuaries = raw_sanctuaries
        except (PacketAnchorChanged, NativeReadError, struct.error, ValueError):
            scene_info = None
        finally:
            self._discard_packet(session)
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

        job_key = (self._identity, scene_ptr, zone)
        if not sync:
            with self._lock:
                if self._job_result is not None:
                    res_key, res_grid = self._job_result
                    self._job_result = None
                    if res_key == job_key:
                        self._job_key = None
                        if res_grid is not None:
                            self._cached_grid = res_grid
                            self._cached_zone = zone
                            self._cached_scene_ptr = scene_ptr
                            return res_grid
                        return None
                if self._job_in_flight and self._job_key == job_key:
                    return None
                if self._job_key is not None and self._job_key != job_key:
                    self._cancel_pending_job_locked()

        def _world_to_local(w: tuple[float, float, float]) -> tuple[float, float, float]:
            dx, dy, dz = w[0] - origin_world[0], w[1] - origin_world[1], w[2] - origin_world[2]
            return (
                dx * right_world[0] + dy * right_world[1] + dz * right_world[2],
                dx * up_world[0] + dy * up_world[1] + dz * up_world[2],
                dx * forward_world[0] + dy * forward_world[1] + dz * forward_world[2],
            )

        # Compute dynamic local ROI from player origin + nearby same-zone targets (zero hardcoded offsets)
        anchor_locals: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)]
        for pt in anchor_points_world + detected_sanctuaries:
            if pt is not None and all(math.isfinite(v) for v in pt):
                lp = _world_to_local(pt)
                if math.hypot(lp[0], lp[2]) <= 185.0 and abs(lp[1]) <= 14.0:
                    anchor_locals.append(lp)

        sanc_locals = tuple(
            _world_to_local(pt)
            for pt in detected_sanctuaries
            if pt is not None and all(math.isfinite(v) for v in pt)
        )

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

        # Step 2: Walk Scene body linked list in bounded chunks with retry on transient motion
        body_vts = set(ph.physics_body_vtables)
        bodies: list[tuple[int, bytes, int]] = []
        cur = head
        slot_addr = scene_ptr + ph.physics_scene_body_list_offset
        seen: set[int] = set()
        retries = 0
        while (
            _is_plausible_user_ptr(cur)
            and cur != sentinel
            and cur not in seen
            and len(seen) < _MAX_BODIES_WALK
            and retries < _MAX_BODY_RETRIES
        ):
            chunk_bodies: list[tuple[int, bytes, int]] = []
            chunk_seen: set[int] = set()
            next_cur = cur
            next_slot = slot_addr
            try:
                session.begin(3500, 10000, fast=fast)
                for _ in range(_MAX_BODY_CHUNK):
                    if not (
                        _is_plausible_user_ptr(next_cur)
                        and next_cur != sentinel
                        and next_cur not in seen
                        and next_cur not in chunk_seen
                    ):
                        break
                    braw = session.read(next_cur, 0xE0, next_slot, next_cur, 0xE0)
                    chunk_seen.add(next_cur)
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
                                chunk_bodies.append((next_cur, braw, q80))
                    next_slot = next_cur + 0x10
                    next_cur = nxt
                self._end_and_validate_packet(session)
                bodies.extend(chunk_bodies)
                seen.update(chunk_seen)
                cur = next_cur
                slot_addr = next_slot
            except (PacketAnchorChanged, NativeReadError, struct.error, ValueError):
                retries += 1
            finally:
                self._discard_packet(session)

        if not bodies:
            return None

        # Step 3: Collect filtered TriMesh geometry descriptors in resilient chunks so one moving
        # dynamic body invalidating a packet never drops subsequent static Hangar/stair bodies.
        tri_vt = ph.physics_trimesh_shape_vtable_rva
        cmp_vt = ph.physics_compound_shape_vtable_rva
        mesh_jobs: list[tuple[int, int, int, int, int, tuple[float, ...], tuple[float, ...] | None, int]] = []
        bi = 0
        s3_retries = 0
        last_err_bi = -1
        while bi < len(bodies) and len(mesh_jobs) < _MAX_MESH_JOBS and s3_retries < 12:
            chunk_end = min(len(bodies), bi + 24)
            chunk_jobs: list[tuple[int, int, int, int, int, tuple[float, ...], tuple[float, ...] | None, int]] = []
            next_bi = bi
            try:
                session.begin(3800, 12000, fast=fast)
                while next_bi < chunk_end and (len(mesh_jobs) + len(chunk_jobs)) < _MAX_MESH_JOBS:
                    bp, braw, q80 = bodies[next_bi]
                    bm = struct.unpack_from('<16f', braw, 0x90)
                    sh = struct.unpack_from('<Q', braw, 0x38)[0]
                    if not _is_plausible_user_ptr(sh):
                        next_bi += 1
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
                                    chunk_jobs.append((g, vp, ip, nv, nt, bm, None, q80))
                    elif svt == cmp_vt:
                        ch_cnt = struct.unpack_from('<I', sraw, 0x40)[0]
                        ch_arr = struct.unpack_from('<Q', sraw, 0x50)[0]
                        if 0 < ch_cnt <= _MAX_COMPOUND_CHILDREN and _is_plausible_user_ptr(ch_arr):
                            craw = _read_chunked(session, ch_arr, ch_cnt * 0x50, sh + 0x50, ch_arr, ch_cnt * 0x50)
                            for ci in range(ch_cnt):
                                if len(mesh_jobs) + len(chunk_jobs) >= _MAX_MESH_JOBS:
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
                                    chunk_jobs.append((cg, vp, ip, nv, nt, bm, cm, cmask))
                    next_bi += 1
                self._end_and_validate_packet(session)
                mesh_jobs.extend(chunk_jobs)
                bi = next_bi
            except (PacketAnchorChanged, NativeReadError, struct.error, ValueError):
                s3_retries += 1
                if last_err_bi == bi or not _packet_invalidated(session):
                    bi += 1
                    last_err_bi = -1
                else:
                    last_err_bi = bi
            finally:
                self._discard_packet(session)

        if not mesh_jobs:
            return None

        # Step 4: Read TriMesh vertex & index buffers and project into grid-local coordinates
        tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], bool]] = []
        for cg, vp, ip, nv, nt, bm, cm, cmask in mesh_jobs:
            if len(tris) >= _MAX_TOTAL_TRIS:
                break
            if not all(math.isfinite(v) and abs(v) <= 1e6 for v in bm):
                continue
            if cm is not None and not all(math.isfinite(v) and abs(v) <= 1e6 for v in cm):
                continue
            vraw = iraw = b''
            try:
                session.begin(3800, 12000, fast=fast)
                raw_v = _read_chunked(session, vp, nv * 12, cg + 0x40, vp, nv * 12)
                raw_i = _read_chunked(session, ip, nt * 6, cg + 0x48, ip, nt * 6)
                self._end_and_validate_packet(session)
                vraw = raw_v
                iraw = raw_i
            except (PacketAnchorChanged, NativeReadError, struct.error, ValueError):
                continue
            finally:
                self._discard_packet(session)
            if len(vraw) < nv * 12 or len(iraw) < nt * 6:
                continue
            allow_walk = not is_ship_hull_collision_mask(cmask)
            verts_loc: list[tuple[float, float, float] | None] = []
            for vi in range(nv):
                vx, vy, vz = struct.unpack_from('<3f', vraw, vi * 12)
                if not all(math.isfinite(v) and abs(v) <= 1e6 for v in (vx, vy, vz)):
                    verts_loc.append(None)
                    continue
                if cm is not None:
                    vx, vy, vz = mat4_mul_pt(cm, vx, vy, vz)
                wpt = mat4_mul_pt(bm, vx, vy, vz)
                if not all(math.isfinite(v) and abs(v) <= 1e6 for v in wpt):
                    verts_loc.append(None)
                    continue
                lpt = _world_to_local(wpt)
                if not all(math.isfinite(v) and abs(v) <= 1e6 for v in lpt):
                    verts_loc.append(None)
                    continue
                verts_loc.append(lpt)
            for ti in range(nt):
                i0, i1, i2 = struct.unpack_from('<3H', iraw, ti * 6)
                if i0 >= nv or i1 >= nv or i2 >= nv:
                    continue
                p0, p1, p2 = verts_loc[i0], verts_loc[i1], verts_loc[i2]
                if p0 is None or p1 is None or p2 is None:
                    continue
                if max(p0[1], p1[1], p2[1]) < body_y_lo or min(p0[1], p1[1], p2[1]) > body_y_hi:
                    continue
                tris.append((p0, p1, p2, allow_walk))
                if len(tris) >= _MAX_TOTAL_TRIS:
                    break

        elapsed_read_ms = (time.monotonic() - t0) * 1000.0
        cache_key = (scene_ptr, zone, len(tris))

        if sync:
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
                cache_key=cache_key,
                read_duration_ms=elapsed_read_ms,
                sanctuary_points_local=sanc_locals,
                sanctuary_radius_m=sanctuary_radius_m,
            )
            if grid is not None:
                self._cached_grid = grid
                self._cached_zone = zone
                self._cached_scene_ptr = scene_ptr
            return grid

        cancel_ev = threading.Event()
        with self._lock:
            self._cancel_pending_job_locked()
            self._job_key = job_key
            self._job_cancel = cancel_ev
            self._job_in_flight = True
            self._job_result = None

        def _raster_worker() -> None:
            t_work0 = time.monotonic()
            grid: PhysicsNavGrid | None = None
            try:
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
                    cache_key=cache_key,
                    read_duration_ms=elapsed_read_ms + (time.monotonic() - t_work0) * 1000.0,
                    sanctuary_points_local=sanc_locals,
                    sanctuary_radius_m=sanctuary_radius_m,
                    cancel_check=cancel_ev.is_set,
                )
            except Exception:
                grid = None
            with self._lock:
                if self._job_key == job_key and not cancel_ev.is_set():
                    self._job_in_flight = False
                    self._job_result = (job_key, grid)
                elif self._job_cancel is cancel_ev:
                    self._job_in_flight = False

        worker = threading.Thread(target=_raster_worker, name='physics-nav-raster', daemon=True)
        with self._lock:
            if self._job_key == job_key and not cancel_ev.is_set():
                self._job_thread = worker
                worker.start()
        return None
