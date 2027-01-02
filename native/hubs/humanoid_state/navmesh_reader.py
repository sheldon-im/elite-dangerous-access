"""Pure read-only Recast/Detour v7 NavMesh reader for Odyssey on-foot pathfinding.

Reads Frontier's live Detour ``dtNavMesh`` (``DNAV`` v7) tiles and ``NavMeshLocatorComponent``
world basis via 1-hop Cobra pools, caches the parsed polygon graph per zone/tile-salt,
and fails closed on unknown builds or missing/invalid tile magic.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from ._transforms import _is_orthonormal_basis
from native.core.memory import _is_plausible_user_ptr, _packet_invalidated, _read_chunked
from native.collector.packet_session import PacketAnchorChanged
from .constants import HumanoidBuildRecipe, resolve_humanoid_recipe
from .world_reader import resolve_entity_xform, walk_cobra_pool_slabs

# Standard Recast/Detour v7 binary constants verified live on EliteDangerous64.exe
DT_NAVMESH_MAGIC = 0x444E4156  # 'DNAV'
DT_NAVMESH_VERSION = 7
DT_MESH_TILE_SIZE = 0x68
DT_MESH_HEADER_SIZE = 0x64
DT_POLY_SIZE = 0x30       # Frontier 48-byte dtPoly (standard 30B prefix + custom trailing flags)
DT_LINK_SIZE = 0x10       # 64-bit dtPolyRef(8) + next(4) + edge/side/bmin/bmax(4)
DT_NULL_LINK = 0xFFFFFFFF
DT_POLYTYPE_GROUND = 0
DT_POLY_BITS = 20
DT_TILE_BITS = 28
DT_POLY_MASK = (1 << DT_POLY_BITS) - 1
DT_TILE_MASK = (1 << DT_TILE_BITS) - 1

_MAX_TILES = 256
_MAX_TILE_DATA_BYTES = 512 * 1024
_MAX_TOTAL_POLYS = 32768
_MAX_HASH_TABLE_SCAN_BYTES = 0x400


@dataclass(frozen=True)
class NavMeshPoly:
    """One walkable convex polygon in Detour NavMesh local coordinates."""

    poly_key: tuple[int, int]  # (tile_idx, poly_idx)
    verts: tuple[tuple[float, float, float], ...]
    centroid: tuple[float, float, float]
    bmin: tuple[float, float, float]
    bmax: tuple[float, float, float]
    # Each neighbor: (dst_poly_key, edge_v0_local, edge_v1_local)
    neighbors: tuple[tuple[tuple[int, int], tuple[float, float, float], tuple[float, float, float]], ...]


@dataclass(frozen=True)
class NavMeshGraph:
    """Cached read-only Detour NavMesh polygon graph plus locator world basis."""

    cache_key: tuple[int, tuple[tuple[int, int, int], ...]]
    origin_world: tuple[float, float, float]
    right_world: tuple[float, float, float]
    up_world: tuple[float, float, float]
    forward_world: tuple[float, float, float]
    polys: dict[tuple[int, int], NavMeshPoly]
    poly_component: dict[tuple[int, int], int]
    local_bmin: tuple[float, float, float]
    local_bmax: tuple[float, float, float]
    tile_count: int
    poly_count: int
    vert_count: int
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

    def contains_world_point(self, world_pos: tuple[float, float, float], *, margin_m: float = 10.0) -> bool:
        lx, ly, lz = self.world_to_local(world_pos)
        return (
            self.local_bmin[0] - margin_m <= lx <= self.local_bmax[0] + margin_m
            and self.local_bmin[1] - margin_m <= ly <= self.local_bmax[1] + margin_m
            and self.local_bmin[2] - margin_m <= lz <= self.local_bmax[2] + margin_m
        )


def compute_poly_components(polys: dict[tuple[int, int], NavMeshPoly]) -> dict[tuple[int, int], int]:
    """Label connected components of walkable NavMesh polygons via fast iterative BFS."""
    comp: dict[tuple[int, int], int] = {}
    cid = 0
    for start in polys:
        if start in comp:
            continue
        cid += 1
        stack = [start]
        comp[start] = cid
        while stack:
            cur = stack.pop()
            for dst, _va, _vb in polys[cur].neighbors:
                if dst in polys and dst not in comp:
                    comp[dst] = cid
                    stack.append(dst)
    return comp


def parse_detour_tile_blob(
    tile_idx: int,
    tile_data: bytes,
    *,
    p_data_addr: int,
    p_verts_addr: int,
    p_polys_addr: int,
    p_links_addr: int,
    dt_mesh_header_size: int = DT_MESH_HEADER_SIZE,
    dt_poly_size: int = DT_POLY_SIZE,
    dt_link_size: int = DT_LINK_SIZE,
    dt_poly_vc_off: int = 0x1C,
    dt_poly_type_off: int = 0x1D,
) -> tuple[list[NavMeshPoly], int, tuple[float, float, float], tuple[float, float, float]] | None:
    """Parse one contiguous Detour v7 ``dtMeshTile`` data blob into ``NavMeshPoly`` entries."""
    if len(tile_data) < dt_mesh_header_size:
        return None
    (
        magic, ver, _tx, _ty, _tlayer, _uid,
        pcnt, vcnt, max_links, _dmc, _dvc, _dtc, _bvc, _omc, _omb,
        _wh, _wr, _wc, bmin0, bmin1, bmin2, bmax0, bmax1, bmax2, _bvqf,
    ) = struct.unpack_from('<I14i10f', tile_data, 0)
    if magic != DT_NAVMESH_MAGIC or ver != DT_NAVMESH_VERSION:
        return None
    if not (0 < pcnt <= _MAX_TOTAL_POLYS and 0 < vcnt <= _MAX_TOTAL_POLYS * 4):
        return None
    if not all(math.isfinite(v) for v in (bmin0, bmin1, bmin2, bmax0, bmax1, bmax2)):
        return None

    v_off = p_verts_addr - p_data_addr
    p_off = p_polys_addr - p_data_addr
    l_off = p_links_addr - p_data_addr
    if v_off < dt_mesh_header_size or v_off + vcnt * 12 > len(tile_data):
        return None
    if p_off < dt_mesh_header_size or p_off + pcnt * dt_poly_size > len(tile_data):
        return None
    if max_links < 0 or l_off < dt_mesh_header_size or l_off + max_links * dt_link_size > len(tile_data):
        return None

    verts: list[tuple[float, float, float]] = [
        struct.unpack_from('<3f', tile_data, v_off + i * 12)
        for i in range(vcnt)
    ]

    out_polys: list[NavMeshPoly] = []
    for pi in range(pcnt):
        po = p_off + pi * dt_poly_size
        first_link = struct.unpack_from('<I', tile_data, po)[0]
        v_indices = struct.unpack_from('<6H', tile_data, po + 4)
        vc = tile_data[po + dt_poly_vc_off]
        area_and_type = tile_data[po + dt_poly_type_off]
        ptype = area_and_type >> 6
        if ptype != DT_POLYTYPE_GROUND or not (3 <= vc <= 6):
            continue

        pverts_list: list[tuple[float, float, float]] = []
        valid_poly = True
        for vi in v_indices[:vc]:
            if vi >= vcnt:
                valid_poly = False
                break
            v = verts[vi]
            if not (math.isfinite(v[0]) and math.isfinite(v[1]) and math.isfinite(v[2])):
                valid_poly = False
                break
            pverts_list.append(v)
        if not valid_poly:
            continue

        pverts = tuple(pverts_list)
        inv_vc = 1.0 / len(pverts)
        cx = sum(v[0] for v in pverts) * inv_vc
        cy = sum(v[1] for v in pverts) * inv_vc
        cz = sum(v[2] for v in pverts) * inv_vc
        pbmin = (min(v[0] for v in pverts), min(v[1] for v in pverts), min(v[2] for v in pverts))
        pbmax = (max(v[0] for v in pverts), max(v[1] for v in pverts), max(v[2] for v in pverts))

        neighbors: list[tuple[tuple[int, int], tuple[float, float, float], tuple[float, float, float]]] = []
        seen_links = 0
        link_idx = first_link
        while link_idx != DT_NULL_LINK and link_idx < max_links and seen_links < 32:
            seen_links += 1
            lo = l_off + link_idx * dt_link_size
            ref, nxt, edge, _side, _bmin_e, _bmax_e = struct.unpack_from('<QIBBBB', tile_data, lo)
            link_idx = nxt
            if ref == 0 or edge >= vc:
                continue
            dst_poly = int(ref & DT_POLY_MASK)
            dst_tile = int((ref >> DT_POLY_BITS) & DT_TILE_MASK)
            va = pverts[edge]
            vb = pverts[(edge + 1) % vc]
            neighbors.append(((dst_tile, dst_poly), va, vb))

        out_polys.append(NavMeshPoly(
            poly_key=(tile_idx, pi),
            verts=pverts,
            centroid=(cx, cy, cz),
            bmin=pbmin,
            bmax=pbmax,
            neighbors=tuple(neighbors),
        ))

    return out_polys, vcnt, (bmin0, bmin1, bmin2), (bmax0, bmax1, bmax2)


def _find_navmesh_locator_basis(
    session: Any,
    mb: int,
    recipe: HumanoidBuildRecipe,
    tid_xform: int,
    player_pos: tuple[float, float, float] | None = None,
) -> tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]] | None:
    """Resolve ``NavMeshLocatorComponent`` world position and orthonormal basis."""
    if not (recipe.navmesh_locator_pool_rva and recipe.navmesh_locator_vtable_rva):
        return None
    locs, _ = walk_cobra_pool_slabs(
        session, mb, recipe.navmesh_locator_pool_rva, recipe.navmesh_locator_vtable_rva, max_slabs=2,
    )
    best: tuple[float, tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]] | None = None
    for _caddr, ent_iface, _off, _buf in locs[:16]:
        if not _is_plausible_user_ptr(ent_iface):
            continue
        xf = resolve_entity_xform(session, mb, ent_iface, tid_xform, recipe)
        if xf is None or xf[1] is None or xf[3] is None or xf[4] is None or xf[5] is None:
            continue
        pos, right, up, fwd = xf[1], xf[3], xf[4], xf[5]
        if not _is_orthonormal_basis(right, up, fwd):
            continue
        dist = (
            math.sqrt((pos[0] - player_pos[0]) ** 2 + (pos[1] - player_pos[1]) ** 2 + (pos[2] - player_pos[2]) ** 2)
            if player_pos is not None else 0.0
        )
        if best is None or dist < best[0]:
            best = (dist, pos, right, up, fwd)
    if best is None:
        return None
    return best[1], best[2], best[3], best[4]


def _resolve_active_dt_navmesh_ptr(
    session: Any,
    mb: int,
    recipe: HumanoidBuildRecipe,
) -> tuple[int, int] | None:
    """Walk ``AINavMeshComponent -> NavMeshController -> owner -> wrap[0] -> dtNavMesh*``.

    Returns ``(owner_slot, dt_navmesh_ptr)`` or ``None`` if no active Detour navmesh exists.
    """
    nm = recipe.navmesh_layout
    if nm is None:
        return None
    if not (recipe.ai_navmesh_pool_rva and recipe.ai_navmesh_vtable_rva and recipe.navmesh_owner_vtable_rva):
        return None
    ai_navs, _ = walk_cobra_pool_slabs(
        session, mb, recipe.ai_navmesh_pool_rva, recipe.ai_navmesh_vtable_rva, max_slabs=2,
    )
    if not ai_navs:
        return None
    caddr, _ent, off, buf = ai_navs[0]
    need_hdr = max(nm.hash_entry_count_off, nm.hash_table_ptr_off) + 8
    if off + need_hdr > len(buf):
        return None
    entry_count = struct.unpack_from('<Q', buf, off + nm.hash_entry_count_off)[0]
    table_ptr = struct.unpack_from('<Q', buf, off + nm.hash_table_ptr_off)[0]
    if entry_count == 0 or not _is_plausible_user_ptr(table_ptr):
        return None

    tbuf = _read_chunked(
        session, table_ptr, _MAX_HASH_TABLE_SCAN_BYTES,
        caddr + nm.hash_table_ptr_off, table_ptr, _MAX_HASH_TABLE_SCAN_BYTES,
    )
    owner_vt_va = mb + recipe.navmesh_owner_vtable_rva

    # Pass 1 (zero speculative reads): make_shared<NavMeshController> always stores (ctrl_block, ctrl_block + 0x10).
    # Pass 2 (fallback): any other plausible heap pointer in the hash table.
    preferred_offsets: list[int] = []
    fallback_offsets: list[int] = []
    for toff in range(0, len(tbuf) - 8, 8):
        cand_ctrl = struct.unpack_from('<Q', tbuf, toff)[0]
        if not _is_plausible_user_ptr(cand_ctrl) or (mb <= cand_ctrl < mb + 0x10000000):
            continue
        prev_q = struct.unpack_from('<Q', tbuf, toff - 8)[0] if toff >= 8 else 0
        if prev_q and cand_ctrl == prev_q + 0x10:
            preferred_offsets.append(toff)
        else:
            fallback_offsets.append(toff)

    ctrl_sz = nm.locator_owner_off + 8
    r14_span = max(0x200, nm.wrap_array_off + 16)
    wrap_span = max(0x140, nm.dt_navmesh_ptr_off + 8)
    for toff in preferred_offsets + fallback_offsets:
        cand_ctrl = struct.unpack_from('<Q', tbuf, toff)[0]
        # Only inspect slots where a controller pair or plausible heap pointer lives
        try:
            cb = session.read(cand_ctrl, ctrl_sz, table_ptr + toff, cand_ctrl, max(0x80, ctrl_sz))
        except (NativeReadError, PacketAnchorChanged, ValueError):
            if _packet_invalidated(session):
                raise
            continue
        if len(cb) < ctrl_sz:
            continue
        r14 = struct.unpack_from('<Q', cb, nm.locator_owner_off)[0]
        if not _is_plausible_user_ptr(r14) or (mb <= r14 < mb + 0x10000000):
            continue
        try:
            r14_vt_raw = session.read(r14, 8, cand_ctrl + nm.locator_owner_off, r14, r14_span)
        except (NativeReadError, PacketAnchorChanged, ValueError):
            if _packet_invalidated(session):
                raise
            continue
        if len(r14_vt_raw) < 8 or struct.unpack('<Q', r14_vt_raw)[0] != owner_vt_va:
            continue
        r14_arr = _read_chunked(
            session, r14 + nm.wrap_array_off, 16, cand_ctrl + nm.locator_owner_off, r14, r14_span,
        )
        if len(r14_arr) < 16:
            continue
        wrap_cnt, arr_ptr = struct.unpack('<2Q', r14_arr)
        if not (1 <= wrap_cnt <= 8 and _is_plausible_user_ptr(arr_ptr)):
            continue
        ab = session.read(arr_ptr, wrap_cnt * 8, r14 + nm.wrap_array_off + 8, arr_ptr, wrap_cnt * 8)
        for idx in range(wrap_cnt):
            wrap_ptr = struct.unpack_from('<Q', ab, idx * 8)[0]
            if not _is_plausible_user_ptr(wrap_ptr):
                continue
            dt_raw = session.read(wrap_ptr + nm.dt_navmesh_ptr_off, 8, arr_ptr + idx * 8, wrap_ptr, wrap_span)
            if len(dt_raw) < 8:
                continue
            dt_ptr = struct.unpack('<Q', dt_raw)[0]
            if _is_plausible_user_ptr(dt_ptr):
                return (wrap_ptr + nm.dt_navmesh_ptr_off, dt_ptr)
    return None


class DetourNavMeshReader:
    """Read-only cached reader for live Odyssey Detour v7 NavMesh graphs."""

    def __init__(self) -> None:
        self._identity: tuple[int | None, str | None, str, int] | None = None
        self._tid_xform: int | None = None
        self._cached: NavMeshGraph | None = None

    def invalidate(self) -> None:
        self._identity = None
        self._tid_xform = None
        self._cached = None

    def cached_graph(self) -> NavMeshGraph | None:
        return self._cached

    def read_navmesh(
        self,
        session: Any,
        game: dict[str, Any],
        *,
        player_pos: tuple[float, float, float] | None = None,
    ) -> NavMeshGraph | None:
        """Read (or reuse cached) live Detour v7 NavMesh in one bounded fast packet."""
        if session is None or getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
            return None
        s_bid = getattr(session, 'build_id', None)
        g_bid = game.get('build_id') if isinstance(game, dict) else None
        if isinstance(s_bid, str) and s_bid and isinstance(g_bid, str) and g_bid and s_bid != g_bid:
            self.invalidate()
            return None
        bid = s_bid or g_bid
        recipe = resolve_humanoid_recipe(bid)
        if recipe is None or recipe.navmesh_layout is None:
            self.invalidate()
            return None
        nm = recipe.navmesh_layout
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            self.invalidate()
            return None
        if getattr(session, 'packet_id', None) is not None:
            return self._cached

        assert isinstance(bid, str)
        cur_id = (
            int(game['pid']) if isinstance(game, dict) and isinstance(game.get('pid'), int) else None,
            str(game['creation']) if isinstance(game, dict) and game.get('creation') is not None else None,
            bid,
            mb,
        )
        if self._identity is not None and self._identity != cur_id:
            self.invalidate()
        self._identity = cur_id

        t0 = time.monotonic()
        packet_open = False
        try:
            session.begin(6000, 2500, fast=True)
            packet_open = True
            tid = self._tid_xform
            if tid is None or not (1 <= tid <= 65535):
                tid_raw = session.module_read(recipe.xform_type_id_rva, 4)
                if len(tid_raw) < 4:
                    return None
                tid = struct.unpack('<I', tid_raw)[0]
                if not (1 <= tid <= 65535):
                    return None
                self._tid_xform = tid

            locator = _find_navmesh_locator_basis(session, mb, recipe, tid, player_pos=player_pos)
            if locator is None:
                self._cached = None
                return None
            loc_pos, loc_right, loc_up, loc_fwd = locator

            dt_res = _resolve_active_dt_navmesh_ptr(session, mb, recipe)
            if dt_res is None:
                self._cached = None
                return None
            dt_slot, dt_ptr = dt_res

            db = _read_chunked(session, dt_ptr, 0x60, dt_slot, dt_ptr, 0x70)
            if len(db) < 0x58:
                return None
            _ox, _oy, _oz, _tw, _th, max_tiles, _max_polys = struct.unpack_from('<5f2i', db, 0)
            m_tiles = struct.unpack_from('<Q', db, 0x50)[0]
            if not (1 <= max_tiles <= _MAX_TILES and _is_plausible_user_ptr(m_tiles)):
                return None

            tile_sz = nm.dt_mesh_tile_size
            hdr_sz = nm.dt_mesh_header_size
            tiles_raw = _read_chunked(
                session, m_tiles, max_tiles * tile_sz,
                dt_ptr + 0x50, m_tiles, max_tiles * tile_sz,
            )
            if len(tiles_raw) < max_tiles * tile_sz:
                return None

            # Inspect lightweight tile metadata first to build cache signature
            tile_metas: list[tuple[int, int, int, int, int, int, int, int]] = []
            sig_parts: list[tuple[int, int, int]] = []
            for ti in range(max_tiles):
                to = ti * tile_sz
                salt = struct.unpack_from('<I', tiles_raw, to)[0]
                hptr, p_polys, p_verts, p_links = struct.unpack_from('<4Q', tiles_raw, to + 8)
                p_data = struct.unpack_from('<Q', tiles_raw, to + 0x50)[0]
                data_sz = struct.unpack_from('<i', tiles_raw, to + 0x58)[0]
                if not (_is_plausible_user_ptr(hptr) and _is_plausible_user_ptr(p_data)):
                    continue
                if not (hdr_sz <= data_sz <= _MAX_TILE_DATA_BYTES):
                    continue
                tile_metas.append((ti, salt, hptr, p_polys, p_verts, p_links, p_data, data_sz))
                sig_parts.append((ti, salt, data_sz))

            if not tile_metas:
                self._cached = None
                return None

            cache_key = (dt_ptr, tuple(sig_parts))
            if self._cached is not None and self._cached.cache_key == cache_key:
                # Refresh locator basis in case station rotated slightly, reuse parsed polygons!
                end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
                end_res = end_fn() if callable(end_fn) else None
                packet_open = False
                if isinstance(end_res, dict) and end_res.get('validated', True) is not True:
                    return self._cached
                if (
                    math.dist(self._cached.origin_world, loc_pos) < 0.05
                    and math.dist(self._cached.up_world, loc_up) < 1e-3
                    and math.dist(self._cached.forward_world, loc_fwd) < 1e-3
                ):
                    return self._cached
                refreshed = NavMeshGraph(
                    cache_key=cache_key,
                    origin_world=loc_pos,
                    right_world=loc_right,
                    up_world=loc_up,
                    forward_world=loc_fwd,
                    polys=self._cached.polys,
                    poly_component=self._cached.poly_component,
                    local_bmin=self._cached.local_bmin,
                    local_bmax=self._cached.local_bmax,
                    tile_count=self._cached.tile_count,
                    poly_count=self._cached.poly_count,
                    vert_count=self._cached.vert_count,
                    read_duration_ms=self._cached.read_duration_ms,
                )
                self._cached = refreshed
                return refreshed

            # Cache miss: read all tile blobs contiguously inside this single packet
            all_polys: dict[tuple[int, int], NavMeshPoly] = {}
            total_verts = 0
            g_bmin = [float('inf'), float('inf'), float('inf')]
            g_bmax = [float('-inf'), float('-inf'), float('-inf')]
            live_tiles = 0

            for ti, _salt, hptr, p_polys, p_verts, p_links, p_data, data_sz in tile_metas:
                to = ti * tile_sz
                blob = _read_chunked(session, p_data, data_sz, m_tiles + to + 0x50, p_data, data_sz)
                parsed = parse_detour_tile_blob(
                    ti,
                    blob,
                    p_data_addr=p_data,
                    p_verts_addr=p_verts,
                    p_polys_addr=p_polys,
                    p_links_addr=p_links,
                    dt_mesh_header_size=nm.dt_mesh_header_size,
                    dt_poly_size=nm.dt_poly_size,
                    dt_link_size=nm.dt_link_size,
                    dt_poly_vc_off=nm.dt_poly_vc_off,
                    dt_poly_type_off=nm.dt_poly_type_off,
                )
                if parsed is None:
                    continue
                t_polys, t_vcnt, tbmin, tbmax = parsed
                live_tiles += 1
                total_verts += t_vcnt
                for p in t_polys:
                    all_polys[p.poly_key] = p
                for ax in range(3):
                    g_bmin[ax] = min(g_bmin[ax], tbmin[ax])
                    g_bmax[ax] = max(g_bmax[ax], tbmax[ax])

            end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
            end_res = end_fn() if callable(end_fn) else None
            packet_open = False
            if isinstance(end_res, dict) and end_res.get('validated', True) is not True:
                return self._cached
            if not all_polys:
                self._cached = None
                return None

            elapsed_ms = (time.monotonic() - t0) * 1000.0
            poly_comp = compute_poly_components(all_polys)
            graph = NavMeshGraph(
                cache_key=cache_key,
                origin_world=loc_pos,
                right_world=loc_right,
                up_world=loc_up,
                forward_world=loc_fwd,
                polys=all_polys,
                poly_component=poly_comp,
                local_bmin=(g_bmin[0], g_bmin[1], g_bmin[2]),
                local_bmax=(g_bmax[0], g_bmax[1], g_bmax[2]),
                tile_count=live_tiles,
                poly_count=len(all_polys),
                vert_count=total_verts,
                read_duration_ms=round(elapsed_ms, 2),
            )
            self._cached = graph
            return graph
        except (PacketAnchorChanged, NativeReadError, ValueError, KeyError, struct.error):
            return self._cached
        finally:
            if packet_open and getattr(session, 'packet_id', None) is not None:
                discard = getattr(session, 'discard', None)
                if callable(discard):
                    try:
                        discard()
                    except Exception:
                        pass
