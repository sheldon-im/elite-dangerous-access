"""Pure read-only native Galaxy Map 3D camera, rendered stars, and naming reader."""
from __future__ import annotations

from dataclasses import replace
import math
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.core.memory import _is_plausible_user_ptr, _read_chunked
from native.collector.packet_session import PacketAnchorChanged
from native.core.pools import CobraComponentPoolSpec, CobraPoolRegistry

from .models import (
    GalaxyMapCameraView,
    GalaxyMapSnapshot,
    GalaxyMapStarView,
)
from .route_reader import (
    _SOL_ORIGIN,
    decode_route_star_pos,
    decode_star_class,
)

GALAXY_MAP_VERIFIED_BUILD_ID = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'

KNOWN_GALAXY_MAP_POOLS_BY_BUILD: dict[str, tuple[CobraComponentPoolSpec, ...]] = {
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': (
        CobraComponentPoolSpec('GalaxyRenderManager', 0x6064BE0, vtable_rva=0x55D6B38),
        CobraComponentPoolSpec('GalaxyMapCamera', 0x60A24B0, vtable_rva=0x55E31A0),
        CobraComponentPoolSpec('GalaxyForgeNaming', 0x5FC90D0, vtable_rva=0x55F7980),
    ),
    GALAXY_MAP_VERIFIED_BUILD_ID: (
        CobraComponentPoolSpec('GalaxyRenderManager', 0x6064BF0, vtable_rva=0x55D6C28),
        CobraComponentPoolSpec('GalaxyMapCamera', 0x60A24C0, vtable_rva=0x55E3288),
        CobraComponentPoolSpec('GalaxyForgeNaming', 0x5FC90D0, vtable_rva=0x55F7A60),
    ),
}
_POOL_SPECS_BY_NAME: dict[str, dict[str, CobraComponentPoolSpec]] = {
    bid: {sp.name: sp for sp in specs}
    for bid, specs in KNOWN_GALAXY_MAP_POOLS_BY_BUILD.items()
}

_MAX_USER_VA = 0x7FFF00000000
_MIN_USER_VA = 0x10000
_VOWELS = frozenset('AEIOUYaeiouy')
_DEFAULT_MAX_STARS = 1500
_REGION_RESCAN_DISTANCE_LY = 250.0
_REGION_CAPTURE_RADIUS_LY = 1000.0
_PIVOT_MOVE_EPS_LY = 0.15
_ANGLE_MOVE_EPS_DEG = 0.6
_ZOOM_MOVE_EPS_LY = 0.5
_INCOMPLETE_STREAM_MAX_REPOLLS = 20


def _cam_sig(cam: GalaxyMapCameraView) -> tuple[float, float, float, float, float, float]:
    return (
        cam.pivot_pos[0], cam.pivot_pos[1], cam.pivot_pos[2],
        cam.yaw_deg, cam.pitch_deg, cam.zoom,
    )


def _cam_moved(
    prev_sig: tuple[float, float, float, float, float, float],
    cur_sig: tuple[float, float, float, float, float, float],
) -> bool:
    return (
        math.dist(prev_sig[:3], cur_sig[:3]) >= _PIVOT_MOVE_EPS_LY
        or abs(prev_sig[3] - cur_sig[3]) >= _ANGLE_MOVE_EPS_DEG
        or abs(prev_sig[4] - cur_sig[4]) >= _ANGLE_MOVE_EPS_DEG
        or abs(prev_sig[5] - cur_sig[5]) >= _ZOOM_MOVE_EPS_LY
    )


def is_galaxy_map_build_supported(build_id: str | None) -> bool:
    """Return True only for builds with verified Galaxy Map pool/struct offsets."""
    return isinstance(build_id, str) and build_id in KNOWN_GALAXY_MAP_POOLS_BY_BUILD


def _is_user_va(ptr: int) -> bool:
    """Validate unaligned user-space pointers (including packed string arenas)."""
    return _MIN_USER_VA <= ptr < _MAX_USER_VA


def wang_hash_u64(key: int) -> int:
    """Thomas Wang 64-bit integer mix used by Frontier hash tables."""
    key &= 0xFFFFFFFFFFFFFFFF
    not_k = (~key) & 0xFFFFFFFFFFFFFFFF
    rcx = (((key << 0x12) & 0xFFFFFFFFFFFFFFFF) + not_k) & 0xFFFFFFFFFFFFFFFF
    rax = rcx ^ (rcx >> 0x1F)
    rcx = (rax * 0x15) & 0xFFFFFFFFFFFFFFFF
    rax = rcx ^ (rcx >> 0xB)
    rcx = (rax * 0x41) & 0xFFFFFFFFFFFFFFFF
    rax = rcx ^ (rcx >> 0x16)
    return rax & 0xFFFFFFFF


def unpack_star_record_pos(packed_key: int, sx: int, sy: int, sz: int) -> tuple[float, float, float]:
    """Unpack StarRecord raw galactic grid coordinates (gx, gy, gz) in Ly."""
    lvl = packed_key & 7
    bx = ((packed_key >> 3) << lvl) & 0x3FFF
    by = ((packed_key >> (17 - lvl)) << lvl) & 0x1FFF
    cl_eff = (0x1E - 2 * lvl) & 0x3F
    bz = ((packed_key >> cl_eff) << lvl) & 0x3FFF
    return (
        (bz * 320 + sx) * 0.03125,
        (by * 320 + sy) * 0.03125,
        (bx * 320 + sz) * 0.03125,
    )


def decode_system_address_coords(sys_addr: int) -> tuple[int, int, int, int, int, int]:
    """Decode Frontier 64-bit SystemAddress into (lvl, n2, bx, by, bz, sector_id)."""
    lvl = sys_addr & 7
    n2_mask = (1 << (11 + 3 * lvl)) - 1
    n2 = (sys_addr >> (44 - 3 * lvl)) & n2_mask
    bx = ((sys_addr >> (30 - 2 * lvl)) << lvl) & 0x3FFF
    by = ((sys_addr >> (17 - lvl)) << lvl) & 0x1FFF
    bz = ((sys_addr >> 3) << lvl) & 0x3FFF
    sector_id = ((bz >> 7) << 14) | ((by >> 7) << 7) | (bx >> 7)
    return lvl, n2, bx, by, bz, sector_id


def format_boxel_suffix(idx_val: int, lvl: int, n2: int) -> str:
    """Format Elite's 26^3 boxel triple + mass code suffix (e.g. ``CF-M b0-2``)."""
    n1, d = divmod(idx_val, 17576)
    c1 = chr(65 + d % 26)
    d //= 26
    c2 = chr(65 + d % 26)
    d //= 26
    c3 = chr(65 + d % 26)
    return f'{c1}{c2}-{c3} {chr(97 + lvl)}{n1}-{n2}'


def generate_word_4d51360(val: int, tables: dict[str, Any]) -> str:
    """Generate one sector word from Frontier's weighted phoneme transition tables."""
    tbl = tables['init']
    r9d = val
    out: list[str] = []
    for _ in range(16):
        if not tbl:
            break
        total = tbl[-1][1]
        if total <= 0:
            break
        q = r9d // total
        rem = r9d % total
        lo_cum, hi_cum, picked = 0, tbl[0][1], tbl[0][0]
        for idx, (word, cum) in enumerate(tbl):
            if cum > rem:
                picked = word
                hi_cum = cum
                lo_cum = tbl[idx - 1][1] if idx > 0 else 0
                break
        if not picked:
            break
        out.append(picked)
        r9d = (hi_cum - lo_cum) * q - lo_cum + rem
        if picked[0] in _VOWELS:
            stop_tbl = tables.get('stop_vowel') or ()
            if r9d < tables.get('thresh_vowel', 0) and r9d < len(stop_tbl):
                end_tok = stop_tbl[r9d][0]
                if end_tok:
                    out.append(end_tok)
                break
            tbl = tables.get('after_vowel') or ()
        else:
            stop_tbl = tables.get('stop_cons') or ()
            if r9d < tables.get('thresh_cons', 0) and r9d < len(stop_tbl):
                end_tok = stop_tbl[r9d][0]
                if end_tok:
                    out.append(end_tok)
                break
            tbl = tables.get('after_cons') or ()
    return ''.join(out)


def generate_sector_name_4d50e40(sector_id: int, tables: dict[str, Any]) -> str:
    """Generate the procedural 1- or 2-word sector name for ``sector_id``."""
    eax = (sector_id * 0x1001) & 0xFFFFFFFF
    r9 = eax ^ (eax >> 0x16)
    eax = (r9 * 0x11) & 0xFFFFFFFF
    r9 = eax ^ (eax >> 9)
    eax = (r9 * 0x401) & 0xFFFFFFFF
    r8 = eax ^ (eax >> 2)
    eax = (r8 * 0x81) & 0xFFFFFFFF
    h = eax ^ (eax >> 0xC)
    div = 1 if sector_id < 0x4000 else 2
    num_words = (h % div) + 1
    words = [0, 0]
    tmp = sector_id
    r8_i = 0
    r9_i = 0
    while tmp:
        words[r8_i] |= (tmp & 1) << r9_i
        if r8_i + 1 < num_words:
            r8_i += 1
        else:
            r8_i = 0
            r9_i += 1
        tmp >>= 1
    w1 = generate_word_4d51360(words[0], tables)
    if num_words >= 2:
        w2 = generate_word_4d51360(words[1], tables)
        return f'{w1} {w2}' if w2 else w1
    return w1


def resolve_procedural_system_name(
    sys_addr: int,
    gx: float,
    gy: float,
    gz: float,
    phoneme_tables: dict[str, Any] | None,
    regions: tuple[tuple[float, float, float, float, str, tuple[int, int, int]], ...],
) -> tuple[str, str]:
    """Resolve Tier-3 region-sphere or procedural sector system name."""
    lvl, n2, bx, by, bz, sector_id = decode_system_address_coords(sys_addr)
    best_reg = None
    for cx, cy, cz, rsq, rname, rxyz in regions:
        if (gx - cx) ** 2 + (gy - cy) ** 2 + (gz - cz) ** 2 < rsq:
            if best_reg is None or rsq < best_reg[0]:
                best_reg = (rsq, rname, rxyz)
    if best_reg is not None:
        _, sec_name, (rx, ry, rz) = best_reg
        step = 10 << lvl
        bx_loc = ((bx * 320 - rx) // 32) // step
        by_loc = ((by * 320 - ry) // 32) // step
        bz_loc = ((bz * 320 - rz) // 32) // step
        idx_reg = ((bx_loc & 0x7F) << 14) | ((by_loc & 0x7F) << 7) | (bz_loc & 0x7F)
        return f'{sec_name} {format_boxel_suffix(idx_reg, lvl, n2)}', 'region'
    if phoneme_tables:
        sec_name = generate_sector_name_4d50e40(sector_id, phoneme_tables)
        box_x = (bx >> lvl) & (0x7F >> lvl)
        box_y = (by >> lvl) & (0x7F >> lvl)
        box_z = (bz >> lvl) & (0x7F >> lvl)
        idx_zyx = box_z + (box_y << (7 - lvl)) + (box_x << (14 - 2 * lvl))
        return f'{sec_name} {format_boxel_suffix(idx_zyx, lvl, n2)}', 'procedural'
    return '', 'unknown'


def resolve_sector_name_at_pos(
    gx: float,
    gy: float,
    gz: float,
    phoneme_tables: dict[str, Any] | None,
    regions: tuple[tuple[float, float, float, float, str, tuple[int, int, int]], ...],
) -> str:
    """Resolve the Galaxy Map sector or named region sphere containing galactic grid coords."""
    best_reg: tuple[float, str] | None = None
    for cx, cy, cz, rsq, rname, _ in regions:
        if (gx - cx) ** 2 + (gy - cy) ** 2 + (gz - cz) ** 2 < rsq:
            if best_reg is None or rsq < best_reg[0]:
                best_reg = (rsq, rname)
    if best_reg is not None:
        return best_reg[1]
    if phoneme_tables and math.isfinite(gx) and math.isfinite(gy) and math.isfinite(gz):
        sx = max(0, min(127, int(math.floor(gx / 1280.0))))
        sy = max(0, min(63, int(math.floor(gy / 1280.0))))
        sz = max(0, min(127, int(math.floor(gz / 1280.0))))
        sector_id = (sz << 14) | (sy << 7) | sx
        return generate_sector_name_4d50e40(sector_id, phoneme_tables)
    return ''


class NativeGalaxyMapReader:
    """Stateful read-only reader for Galaxy Map camera, rendered stars, and naming tables."""

    def __init__(self, *, max_stars: int = _DEFAULT_MAX_STARS) -> None:
        self._max_stars = max(1, int(max_stars))
        self._registry = CobraPoolRegistry(KNOWN_GALAXY_MAP_POOLS_BY_BUILD)
        self._identity: tuple[str, int] | None = None
        self._phoneme_tables: dict[str, Any] | None = None
        self._regions_center: tuple[float, float, float] | None = None
        self._regions: tuple[tuple[float, float, float, float, str, tuple[int, int, int]], ...] = ()
        self._custom_names: dict[int, str] = {}
        self._custom_names_loaded: bool = False
        self._last_snapshot: GalaxyMapSnapshot | None = None
        self._last_camera_sig: tuple[float, float, float, float, float, float] | None = None
        self._last_stars_cam_sig: tuple[float, float, float, float, float, float] | None = None
        self._last_stars_buf_sig: tuple[int, int, int] | None = None
        self._stars_dirty: bool = True
        self._incomplete_repolls: int = 0
        self._last_star_count: int = 0

    def invalidate(self) -> None:
        self._registry.invalidate()
        self._identity = None
        self._phoneme_tables = None
        self._regions_center = None
        self._regions = ()
        self._custom_names = {}
        self._custom_names_loaded = False
        self._last_snapshot = None
        self._last_camera_sig = None
        self._last_stars_cam_sig = None
        self._last_stars_buf_sig = None
        self._stars_dirty = True
        self._incomplete_repolls = 0
        self._last_star_count = 0

    def _pool_anchor(self, mb: int, build_id: str, name: str, inst: int) -> tuple[int, int]:
        spec = _POOL_SPECS_BY_NAME[build_id][name]
        cached = self._registry._slot_cache.get(name)
        slab = cached[0] if cached is not None else (inst - spec.instance_offset)
        return mb + spec.pool_rva + spec.slab_offset, slab

    @staticmethod
    def _read_cstr_safe(session, slot: int, ptr: int, anchor: int) -> str:
        if not _is_user_va(ptr):
            return ''
        try:
            raw = session.read(ptr, 48, slot, anchor, 0x60)
            return raw.split(b'\x00', 1)[0].decode('utf-8', 'replace')
        except PacketAnchorChanged:
            raise
        except (NativeReadError, ValueError):
            return ''

    def _load_phoneme_tables(self, session, p_b0: int, gfn: int) -> dict[str, Any] | None:
        if not _is_plausible_user_ptr(p_b0):
            return None
        sub = session.read(p_b0, 0x200, gfn + 0xB0, p_b0, 0x240)
        sgen_ptr = struct.unpack_from('<Q', sub, 0x180)[0]
        if not _is_plausible_user_ptr(sgen_ptr):
            return None
        sgen = session.read(sgen_ptr, 0xC8, p_b0 + 0x180, sgen_ptr, 0x100)
        specs = (
            ('init', 0x70),
            ('after_vowel', 0x80),
            ('after_cons', 0x90),
            ('stop_vowel', 0xA0),
            ('stop_cons', 0xB0),
        )
        tables: dict[str, Any] = {}
        for key, off in specs:
            ptr, cnt = struct.unpack_from('<QI', sgen, off)
            if not _is_plausible_user_ptr(ptr) or cnt <= 0 or cnt > 5000:
                tables[key] = ()
                continue
            tbuf = _read_chunked(session, ptr, cnt * 16, sgen_ptr + off, ptr, cnt * 16 + 0x20)
            ptrs_cums = [struct.unpack_from('<QI', tbuf, k * 16) for k in range(cnt)]
            valid_ptrs = [(k, sp) for k, (sp, _) in enumerate(ptrs_cums) if _is_user_va(sp)]
            if not valid_ptrs:
                tables[key] = ()
                continue
            idx_min, min_p = min(valid_ptrs, key=lambda kv: kv[1])
            max_p = max(sp for _, sp in valid_ptrs)
            if max_p - min_p < 4096:
                blk = _read_chunked(
                    session, min_p, (max_p - min_p) + 32, ptr + idx_min * 16, min_p, (max_p - min_p) + 0x60,
                )
                tables[key] = tuple(
                    (
                        blk[sp - min_p:].split(b'\x00', 1)[0].decode('utf-8', 'replace')
                        if _is_user_va(sp)
                        else '',
                        cum,
                    )
                    for sp, cum in ptrs_cums
                )
            else:
                tables[key] = tuple(
                    (self._read_cstr_safe(session, ptr + k * 16, sp, sp), cum)
                    for k, (sp, cum) in enumerate(ptrs_cums)
                )
        tables['thresh_vowel'] = struct.unpack_from('<I', sgen, 0xA8)[0]
        tables['thresh_cons'] = struct.unpack_from('<I', sgen, 0xB8)[0]
        return tables

    def _scan_region_octree(
        self,
        session,
        gfn: int,
        gfn_buf: bytes,
        cam_gxyz: tuple[float, float, float],
        *,
        should_abort=None,
    ) -> tuple[tuple[tuple[float, float, float, float, str, tuple[int, int, int]], ...], bool]:
        r_children = struct.unpack_from('<8Q', gfn_buf, 0x1C0 + 0x18)
        visited: set[int] = set()
        stack: list[tuple[int, int]] = [
            (child, gfn + 0x1C0 + 0x18 + idx * 8)
            for idx, child in enumerate(r_children)
            if _is_plausible_user_ptr(child)
        ]
        found: list[tuple[float, float, float, float, str, tuple[int, int, int]]] = []
        complete = True
        nodes_done = 0
        cx0, cy0, cz0 = cam_gxyz
        capture_sq = _REGION_CAPTURE_RADIUS_LY ** 2
        has_batch = callable(getattr(session, 'read_batch', None))
        has_walk_list = (
            getattr(session, 'supports_walk_list', False) is True
            and callable(getattr(session, 'walk_list', None))
        )

        def _process_region_item(cur_it: int, cx: float, cy: float, cz: float, rsq: float, desc_p: int) -> None:
            nonlocal complete
            dist_sq = (cx - cx0) ** 2 + (cy - cy0) ** 2 + (cz - cz0) ** 2
            if dist_sq < max(rsq * 2.0, capture_sq) and _is_plausible_user_ptr(desc_p):
                try:
                    db = session.read(desc_p, 0x28, cur_it + 0x50, desc_p, 0x40)
                    name_p = struct.unpack_from('<Q', db, 0)[0]
                    rx, ry, rz = struct.unpack_from('<iii', db, 0x18)
                    rname = self._read_cstr_safe(session, desc_p, name_p, name_p)
                    if rname:
                        found.append((cx, cy, cz, rsq, rname, (rx, ry, rz)))
                except NativeReadError:
                    complete = False

        while stack and nodes_done < 450:
            if callable(should_abort) and should_abort():
                return tuple(found), False
            wave: list[tuple[int, int]] = []
            while stack and len(wave) < 32 and (nodes_done + len(wave)) < 450:
                np, slot = stack.pop()
                if np in visited or not _is_plausible_user_ptr(np):
                    continue
                visited.add(np)
                wave.append((np, slot))
            if not wave:
                break
            nodes_done += len(wave)
            node_blobs: list[tuple[tuple[int, int], bytes]] = []
            if has_batch and len(wave) > 1:
                try:
                    blobs = session.read_batch([(np, 0x70, slot, np, 0xA0) for np, slot in wave])
                    node_blobs = list(zip(wave, blobs))
                except NativeReadError:
                    complete = False
            if not node_blobs:
                for np, slot in wave:
                    try:
                        node_blobs.append(((np, slot), session.read(np, 0x70, slot, np, 0xA0)))
                    except NativeReadError:
                        complete = False
            for (np, _slot), nb in node_blobs:
                cur_it = struct.unpack_from('<Q', nb, 0x10)[0]
                cur_slot = np + 0x10
                sentinel = np + 0x10
                if has_walk_list:
                    if _is_plausible_user_ptr(cur_it) and cur_it != sentinel and cur_it != np:
                        try:
                            wl = session.walk_list(
                                head_addr=cur_it,
                                owner_slot=cur_slot,
                                expected_owner=cur_it,
                                span=0x80,
                                sentinel=sentinel,
                                next_off=0x18,
                                node_read_size=0x58,
                                node_span=0x80,
                                max_nodes=32,
                                extract_ranges=((0x38, 0x20),),
                            )
                            for entry in wl.get('nodes') or ():
                                addr_it = int(entry['addr'])
                                if addr_it == np:
                                    break
                                raw_sl = entry.get('bytes', b'')
                                if len(raw_sl) < 0x20:
                                    break
                                cx, cy, cz, rsq = struct.unpack_from('<ffff', raw_sl, 0)
                                desc_p = struct.unpack_from('<Q', raw_sl, 0x18)[0]
                                _process_region_item(addr_it, cx, cy, cz, rsq, desc_p)
                        except (NativeReadError, ValueError):
                            complete = False
                else:
                    for _ in range(32):
                        if not _is_plausible_user_ptr(cur_it) or cur_it == sentinel or cur_it == np:
                            break
                        try:
                            itb = session.read(cur_it, 0x58, cur_slot, cur_it, 0x80)
                        except NativeReadError:
                            complete = False
                            break
                        nxt_it = struct.unpack_from('<Q', itb, 0x18)[0]
                        cx, cy, cz, rsq = struct.unpack_from('<ffff', itb, 0x38)
                        desc_p = struct.unpack_from('<Q', itb, 0x50)[0]
                        _process_region_item(cur_it, cx, cy, cz, rsq, desc_p)
                        cur_slot = cur_it + 0x18
                        cur_it = nxt_it
                for idx, child in enumerate(struct.unpack_from('<8Q', nb, 0x18)):
                    if _is_plausible_user_ptr(child):
                        stack.append((child, np + 0x18 + idx * 8))
        return tuple(found), complete

    def _load_customdb_map(
        self,
        session,
        cdb_ptr: int,
        gfn_p140_slot: int,
    ) -> tuple[dict[int, str], bool]:
        """Load custom-renamed procedural system overrides into a ``({SystemAddress: name}, complete)`` pair."""
        out: dict[int, str] = {}
        if not _is_plausible_user_ptr(cdb_ptr):
            return out, True
        try:
            cdb = session.read(cdb_ptr, 0x80, gfn_p140_slot, cdb_ptr, 0xA0)
            buckets_ptr, cap, _, cnt = struct.unpack_from('<QQQQ', cdb, 0x40)
            if not _is_plausible_user_ptr(buckets_ptr) or cap == 0 or cnt == 0 or cap > 8192:
                return out, True
            raw_b = _read_chunked(session, buckets_ptr, cap * 8, cdb_ptr + 0x40, buckets_ptr, cap * 8 + 0x20)
            outer_nodes: list[tuple[int, int]] = []
            for idx in range(cap):
                slot = buckets_ptr + idx * 8
                node = struct.unpack_from('<Q', raw_b, idx * 8)[0]
                if node != slot and _is_plausible_user_ptr(node):
                    outer_nodes.append((slot, node))
            visited_outer: set[int] = set()
            inner_maps: list[tuple[int, int, int]] = []
            while outer_nodes:
                next_outer: list[tuple[int, int]] = []
                for ch in range(0, len(outer_nodes), 64):
                    chunk = outer_nodes[ch:ch + 64]
                    blobs = session.read_batch([(n, 0x40, sl, n, 0x60) for sl, n in chunk])
                    for (sl, n), nb in zip(chunk, blobs):
                        visited_outer.add(n)
                        nxt, _, ib_ptr, ib_cap, _, ib_cnt = struct.unpack_from('<QQ QQQQ', nb, 0)
                        if ib_cnt > 0 and ib_cap > 0 and ib_cap <= 4096 and _is_plausible_user_ptr(ib_ptr):
                            inner_maps.append((n + 0x10, ib_ptr, ib_cap))
                        in_buckets = buckets_ptr <= nxt < buckets_ptr + cap * 8
                        if not in_buckets and _is_plausible_user_ptr(nxt) and nxt not in visited_outer:
                            next_outer.append((n, nxt))
                outer_nodes = next_outer[:512]
            inner_nodes: list[tuple[int, int, int, int]] = []
            for ib_owner, ib_ptr, ib_cap in inner_maps:
                rb2 = _read_chunked(session, ib_ptr, ib_cap * 8, ib_owner, ib_ptr, ib_cap * 8 + 0x20)
                for j in range(ib_cap):
                    s2 = ib_ptr + j * 8
                    n2 = struct.unpack_from('<Q', rb2, j * 8)[0]
                    if n2 != s2 and _is_plausible_user_ptr(n2):
                        inner_nodes.append((s2, n2, ib_ptr, ib_cap))
            rec_items: list[tuple[int, int, int]] = []
            visited_inner: set[int] = set()
            while inner_nodes:
                next_inner: list[tuple[int, int, int, int]] = []
                for ch in range(0, len(inner_nodes), 64):
                    chunk = inner_nodes[ch:ch + 64]
                    blobs = session.read_batch([(n, 0x28, sl, n, 0x60) for sl, n, _, _ in chunk])
                    for (sl, n, ib_ptr, ib_cap), nb2 in zip(chunk, blobs):
                        visited_inner.add(n)
                        nxt2, sys_addr, rec_ptr = struct.unpack_from('<QQQ', nb2, 0)
                        if sys_addr > 0 and _is_plausible_user_ptr(rec_ptr):
                            rec_items.append((sys_addr, n + 0x10, rec_ptr))
                        in_ib = ib_ptr <= nxt2 < ib_ptr + ib_cap * 8
                        if not in_ib and _is_plausible_user_ptr(nxt2) and nxt2 not in visited_inner:
                            next_inner.append((n, nxt2, ib_ptr, ib_cap))
                inner_nodes = next_inner[:512]
            name_reqs: list[tuple[int, int, int, int, int]] = []
            name_addrs: list[int] = []
            for ch in range(0, len(rec_items), 64):
                chunk = rec_items[ch:ch + 64]
                rec_blobs = session.read_batch([(rp, 0x44, sl, rp, 0x60) for _, sl, rp in chunk])
                for (sys_addr, _, rp), rec in zip(chunk, rec_blobs):
                    rn_p = struct.unpack_from('<Q', rec, 8)[0]
                    rf = struct.unpack_from('<I', rec, 0x3C)[0]
                    if ((rf >> 15) & 1) and _is_user_va(rn_p):
                        name_reqs.append((rn_p, 48, rp + 8, rn_p, 0x60))
                        name_addrs.append(sys_addr)
            for ch in range(0, len(name_reqs), 64):
                sblobs = session.read_batch(name_reqs[ch:ch + 64])
                for sys_addr, sblob in zip(name_addrs[ch:ch + 64], sblobs):
                    s = sblob.split(b'\x00', 1)[0].decode('utf-8', 'replace')
                    if s:
                        out[sys_addr] = s
        except (NativeReadError, ValueError):
            return out, False
        return out, True

    def _read_camera(
        self,
        session,
        mb: int,
        build_id: str,
        cam_inst: int,
    ) -> tuple[GalaxyMapCameraView, tuple[float, float, float]]:
        os_c, sl_c = self._pool_anchor(mb, build_id, 'GalaxyMapCamera', cam_inst)
        cbuf = session.read(cam_inst, 0x460, os_c, sl_c, (cam_inst - sl_c) + 0x4C0)
        pitch_rad, yaw_rad, zoom = struct.unpack_from('<f 12x f 12x f', cbuf, 0xE0)
        piv_g = struct.unpack_from('<fff', cbuf, 0x150)
        if not (math.isfinite(pitch_rad) and math.isfinite(yaw_rad) and math.isfinite(zoom)):
            raise ValueError('non_finite_camera_params')
        if not all(math.isfinite(c) for c in piv_g):
            raise ValueError('non_finite_camera_pivot')
        right_v = struct.unpack_from('<fff', cbuf, 0x160)
        up_v = struct.unpack_from('<fff', cbuf, 0x170)
        fwd_v = struct.unpack_from('<fff', cbuf, 0x180)
        eye_g = struct.unpack_from('<fff', cbuf, 0x190)
        fwd_xz = (math.sin(yaw_rad), 0.0, math.cos(yaw_rad))

        piv_sol = decode_route_star_pos(*piv_g) or (0.0, 0.0, 0.0)
        eye_sol = decode_route_star_pos(*eye_g) or (0.0, 0.0, 0.0)

        hovered_addr: int | None = None
        selected_addr: int | None = None
        p440 = struct.unpack_from('<Q', cbuf, 0x440)[0]
        if _is_plausible_user_ptr(p440):
            try:
                p_hov, p_sel = struct.unpack('<QQ', session.read(p440 + 0x260, 16, cam_inst + 0x440, p440, 0x2A0))
                if _is_plausible_user_ptr(p_hov):
                    sw = session.read(p_hov, 0x30, p440 + 0x260, p_hov, 0x50)
                    st_v, addr_v = struct.unpack_from('<I 4x Q', sw, 0x20)
                    if st_v == 2 and addr_v > 0:
                        hovered_addr = addr_v
                if _is_plausible_user_ptr(p_sel):
                    sw = session.read(p_sel, 0x30, p440 + 0x268, p_sel, 0x50)
                    st_v, addr_v = struct.unpack_from('<I 4x Q', sw, 0x20)
                    if st_v == 2 and addr_v > 0:
                        selected_addr = addr_v
            except NativeReadError:
                pass

        cam_view = GalaxyMapCameraView(
            pitch_deg=math.degrees(pitch_rad),
            yaw_deg=math.degrees(yaw_rad),
            zoom=float(zoom),
            pivot_pos=piv_sol,
            eye_pos=eye_sol,
            right_vec=(float(right_v[0]), float(right_v[1]), float(right_v[2])),
            up_vec=(float(up_v[0]), float(up_v[1]), float(up_v[2])),
            forward_vec=(float(fwd_v[0]), float(fwd_v[1]), float(fwd_v[2])),
            forward_xz=fwd_xz,
            hovered_system_address=hovered_addr,
            selected_system_address=selected_addr,
        )
        return cam_view, piv_g

    def _commit_naming_cache(self, staged: dict[str, Any]) -> None:
        for key, attr in (
            ('phoneme_tables', '_phoneme_tables'),
            ('regions', '_regions'),
            ('custom_names', '_custom_names'),
            ('custom_names_loaded', '_custom_names_loaded'),
            ('regions_center', '_regions_center'),
            ('last_snapshot', '_last_snapshot'),
            ('last_camera_sig', '_last_camera_sig'),
            ('last_stars_cam_sig', '_last_stars_cam_sig'),
            ('last_stars_buf_sig', '_last_stars_buf_sig'),
            ('stars_dirty', '_stars_dirty'),
            ('incomplete_repolls', '_incomplete_repolls'),
            ('last_star_count', '_last_star_count'),
        ):
            if key in staged:
                setattr(self, attr, staged[key])

    def _read_in_packet_core(
        self,
        session,
        game: dict[str, Any] | None,
        *,
        build_id: str | None = None,
        max_stars: int | None = None,
        monitor_mode: bool = False,
        should_abort=None,
    ) -> tuple[GalaxyMapSnapshot | None, dict[str, Any]]:
        """Read Galaxy Map camera + emitted stars, staging cache updates until validation."""
        staged: dict[str, Any] = {}
        bid = str(build_id or getattr(session, 'build_id', '') or (game.get('build_id') if isinstance(game, dict) else '') or '')
        if not is_galaxy_map_build_supported(bid):
            return None, staged
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            return None, staged
        cur_id = (bid, mb)
        if self._identity is not None and self._identity != cur_id:
            self.invalidate()
        self._identity = cur_id

        active = self._registry.resolve_active_components(session, {'build_id': bid, **(game or {})})
        cam_inst = active.get('GalaxyMapCamera')
        gr_inst = active.get('GalaxyRenderManager')
        gfn_inst = active.get('GalaxyForgeNaming')
        if not (cam_inst and gr_inst):
            return None, staged

        cam_view, piv_g = self._read_camera(session, mb, bid, cam_inst)
        phoneme_tables = self._phoneme_tables
        regions = self._regions
        custom_names = self._custom_names
        piv_finite = all(math.isfinite(c) for c in piv_g)
        cur_cam_sig = _cam_sig(cam_view)
        staged['last_camera_sig'] = cur_cam_sig

        os_gr, sl_gr = self._pool_anchor(mb, bid, 'GalaxyRenderManager', gr_inst)
        gbuf = session.read(gr_inst + 0xD78, 0x38, os_gr, sl_gr, (gr_inst - sl_gr) + 0x1420)
        b0_cap, b0_cnt, b0_ptr, b1_cap, b1_cnt, b1_ptr, active_idx = struct.unpack_from('<QQQ QQQ I', gbuf, 0)
        cnt, ptr, hdr_off = (b1_cnt, b1_ptr, 0xD90) if active_idx == 1 else (b0_cnt, b0_ptr, 0xD78)
        cur_buf_sig = (int(active_idx), int(cnt), int(ptr))

        limit = max(1, int(max_stars if max_stars is not None else self._max_stars))

        def _reuse_cached_snapshot(stars_tup: tuple[GalaxyMapStarView, ...]) -> GalaxyMapSnapshot:
            sec_cached = resolve_sector_name_at_pos(piv_g[0], piv_g[1], piv_g[2], phoneme_tables, regions)
            cam_eff = replace(cam_view, camera_sector=sec_cached) if sec_cached else cam_view
            by_a = {s.system_address: s for s in stars_tup}
            return GalaxyMapSnapshot(
                captured_mono=time.monotonic(),
                build_id=bid,
                camera=cam_eff,
                stars=stars_tup,
                active_render_count=int(cnt),
                hovered_star=by_a.get(cam_eff.hovered_system_address) if cam_eff.hovered_system_address else None,
                selected_star=by_a.get(cam_eff.selected_system_address) if cam_eff.selected_system_address else None,
                max_stars=limit,
            )

        center = self._regions_center
        need_regions = (
            center is None
            or not all(math.isfinite(c) for c in center)
            or (piv_finite and math.dist(center, piv_g) >= _REGION_RESCAN_DISTANCE_LY)
        )
        if monitor_mode:
            cam_moving_now = self._last_camera_sig is not None and _cam_moved(self._last_camera_sig, cur_cam_sig)
            if cam_moving_now:
                staged['stars_dirty'] = True
                staged['incomplete_repolls'] = 0
                return _reuse_cached_snapshot(self._last_snapshot.stars if self._last_snapshot is not None else ()), staged
            if (
                not self._stars_dirty
                and self._last_snapshot is not None
                and self._last_stars_cam_sig == cur_cam_sig
                and self._last_stars_buf_sig == cur_buf_sig
                and not need_regions
                and phoneme_tables is not None
                and (self._custom_names_loaded or not gfn_inst)
            ):
                return _reuse_cached_snapshot(self._last_snapshot.stars), staged

        if callable(should_abort) and should_abort():
            return None, {}

        p_140 = 0
        if gfn_inst:
            os_gfn, sl_gfn = self._pool_anchor(mb, bid, 'GalaxyForgeNaming', gfn_inst)
            gfn_buf = session.read(gfn_inst, 0x3A0, os_gfn, sl_gfn, (gfn_inst - sl_gfn) + 0x400)
            p_b0 = struct.unpack_from('<Q', gfn_buf, 0xB0)[0]
            p_140 = struct.unpack_from('<Q', gfn_buf, 0x140)[0]
            if phoneme_tables is None:
                loaded_pt = self._load_phoneme_tables(session, p_b0, gfn_inst)
                if loaded_pt is not None:
                    phoneme_tables = loaded_pt
                    staged['phoneme_tables'] = loaded_pt
            if need_regions and piv_finite:
                loaded_regions, regions_ok = self._scan_region_octree(
                    session, gfn_inst, gfn_buf, piv_g, should_abort=should_abort,
                )
                if callable(should_abort) and should_abort():
                    return None, {}
                regions = loaded_regions
                if regions_ok:
                    staged['regions'] = loaded_regions
                    staged['regions_center'] = piv_g
            if not self._custom_names_loaded:
                loaded_custom, custom_ok = self._load_customdb_map(session, p_140, gfn_inst + 0x140)
                custom_names = loaded_custom
                if custom_ok:
                    staged['custom_names'] = loaded_custom
                    staged['custom_names_loaded'] = True

        cam_sector = resolve_sector_name_at_pos(piv_g[0], piv_g[1], piv_g[2], phoneme_tables, regions)
        if cam_sector:
            cam_view = replace(cam_view, camera_sector=cam_sector)

        n = min(int(cnt), limit)
        stars: list[GalaxyMapStarView] = []
        if n > 0 and _is_plausible_user_ptr(ptr):
            if callable(should_abort) and should_abort():
                return None, {}
            arr = _read_chunked(session, ptr, n * 0x40, gr_inst + hdr_off + 0x10, ptr, n * 0x40 + 0x40)
            valid_sw: list[tuple[int, int, bool]] = []
            for i in range(n):
                sw_ptr = struct.unpack_from('<Q', arr, i * 0x40)[0]
                if _is_plausible_user_ptr(sw_ptr):
                    valid_sw.append((i, sw_ptr, bool(arr[i * 0x40 + 9])))
            sw_blobs: list[bytes] = []
            for ch in range(0, len(valid_sw), 64):
                if callable(should_abort) and should_abort():
                    return None, {}
                sw_blobs.extend(
                    session.read_batch([(p, 0x48, ptr + i * 0x40, p, 0x80) for i, p, _ in valid_sw[ch:ch + 64]])
                )
            rec_meta: list[tuple[int, bool, int, int]] = []
            for (_, p, sel), rsw in zip(valid_sw, sw_blobs):
                st_v, addr_v, _, rec_v = struct.unpack_from('<I 4x QQQ', rsw, 0x20)
                if st_v == 2 and addr_v > 0 and _is_plausible_user_ptr(rec_v):
                    rec_meta.append((p, sel, addr_v, rec_v))
            rec_blobs: list[bytes] = []
            for ch in range(0, len(rec_meta), 64):
                if callable(should_abort) and should_abort():
                    return None, {}
                rec_blobs.extend(
                    session.read_batch([(rp, 0x48, p + 0x38, rp, 0x60) for p, _, _, rp in rec_meta[ch:ch + 64]])
                )
            cat_reqs: list[tuple[int, int, int, int, int]] = []
            cat_idxs: list[int] = []
            for idx_r, ((_, _, _, rec_v), rb) in enumerate(zip(rec_meta, rec_blobs)):
                rec_name_p = struct.unpack_from('<Q', rb, 8)[0]
                if _is_user_va(rec_name_p):
                    cat_reqs.append((rec_name_p, 48, rec_v + 8, rec_name_p, 0x60))
                    cat_idxs.append(idx_r)
            cat_names: dict[int, str] = {}
            for ch in range(0, len(cat_reqs), 64):
                if callable(should_abort) and should_abort():
                    return None, {}
                blobs = session.read_batch(cat_reqs[ch:ch + 64])
                for ir, blob in zip(cat_idxs[ch:ch + 64], blobs):
                    cat_names[ir] = blob.split(b'\x00', 1)[0].decode('utf-8', 'replace')

            for idx_r, ((_, sel, addr_v, _), rb) in enumerate(zip(rec_meta, rec_blobs)):
                pk = struct.unpack_from('<Q', rb, 0)[0]
                flg, sx, sy, sz = struct.unpack_from('<HHHH', rb, 0x40)
                cls_str = decode_star_class(flg & 0x3F) or ''
                gx, gy, gz = unpack_star_record_pos(pk, sx, sy, sz)
                star_pos = decode_route_star_pos(gx, gy, gz)
                if star_pos is None:
                    continue
                cat_name = cat_names.get(idx_r, '')
                if cat_name:
                    star_name, src_tag = cat_name, 'catalog'
                else:
                    cdb_name = custom_names.get(addr_v)
                    if cdb_name:
                        star_name, src_tag = cdb_name, 'custom_db'
                    else:
                        star_name, src_tag = resolve_procedural_system_name(
                            addr_v, gx, gy, gz, phoneme_tables, regions,
                        )
                stars.append(GalaxyMapStarView(
                    system_address=addr_v,
                    star_system=star_name or f'0x{addr_v:x}',
                    star_class=cls_str,
                    star_pos=star_pos,
                    is_selected=sel,
                    name_source=src_tag,
                ))

        by_addr = {s.system_address: s for s in stars}
        hovered_star = by_addr.get(cam_view.hovered_system_address) if cam_view.hovered_system_address else None
        selected_star = by_addr.get(cam_view.selected_system_address) if cam_view.selected_system_address else None
        snap = GalaxyMapSnapshot(
            captured_mono=time.monotonic(),
            build_id=bid,
            camera=cam_view,
            stars=tuple(stars),
            active_render_count=int(cnt),
            hovered_star=hovered_star,
            selected_star=selected_star,
            max_stars=limit,
        )
        staged['last_snapshot'] = snap
        staged['last_stars_cam_sig'] = cur_cam_sig
        staged['last_stars_buf_sig'] = cur_buf_sig
        incomplete_stream = n > 0 and len(stars) < n
        grew_or_changed = (
            cur_buf_sig != self._last_stars_buf_sig
            or len(stars) != self._last_star_count
        )
        if incomplete_stream:
            next_repolls = 1 if grew_or_changed else (self._incomplete_repolls + 1)
            staged['stars_dirty'] = next_repolls <= _INCOMPLETE_STREAM_MAX_REPOLLS
            staged['incomplete_repolls'] = next_repolls
        else:
            staged['stars_dirty'] = False
            staged['incomplete_repolls'] = 0
        staged['last_star_count'] = len(stars)
        return snap, staged

    def read_in_packet(
        self,
        session,
        game: dict[str, Any] | None,
        *,
        build_id: str | None = None,
        max_stars: int | None = None,
        monitor_mode: bool = False,
        should_abort=None,
    ) -> GalaxyMapSnapshot | None:
        """Read Galaxy Map camera + emitted stars inside an already-open batch packet."""
        snap, staged = self._read_in_packet_core(
            session, game, build_id=build_id, max_stars=max_stars,
            monitor_mode=monitor_mode, should_abort=should_abort,
        )
        if snap is not None:
            self._commit_naming_cache(staged)
        return snap

    def read_galaxy_map(
        self,
        session,
        game: dict[str, Any] | None,
        *,
        max_attempts: int = 3,
        max_stars: int | None = None,
        monitor_mode: bool = False,
        should_abort=None,
    ) -> GalaxyMapSnapshot | None:
        """Open a bounded batch read packet with buffer-swap retries and return a snapshot."""
        if session is None or getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
            return None
        bid = str(getattr(session, 'build_id', '') or (game.get('build_id') if isinstance(game, dict) else '') or '')
        if not is_galaxy_map_build_supported(bid):
            return None

        for _ in range(max(1, int(max_attempts))):
            if callable(should_abort) and should_abort():
                return None
            packet_open = False
            try:
                session.begin(max_commands=8192, max_elapsed_ms=2500, fast=True)
                packet_open = True
                snap, staged = self._read_in_packet_core(
                    session, game, build_id=bid, max_stars=max_stars,
                    monitor_mode=monitor_mode, should_abort=should_abort,
                )
                if callable(should_abort) and should_abort():
                    return None
                end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
                end_res = end_fn() if callable(end_fn) else None
                packet_open = False
                if isinstance(end_res, dict) and end_res.get('validated', True) is not True:
                    continue
                if snap is not None:
                    self._commit_naming_cache(staged)
                return snap
            except (PacketAnchorChanged, NativeReadError, ValueError, KeyError):
                continue
            finally:
                if packet_open and getattr(session, 'packet_id', None) is not None:
                    discard = getattr(session, 'discard', None)
                    if callable(discard):
                        try:
                            discard()
                        except Exception:
                            pass
        return None

    def read_camera(
        self,
        session,
        game: dict[str, Any] | None,
        *,
        max_attempts: int = 3,
    ) -> GalaxyMapCameraView | None:
        """Read only GalaxyMapCamera + hover/selection state in a tiny fast packet (~1-2 ms)."""
        if session is None or getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
            return None
        bid = str(getattr(session, 'build_id', '') or (game.get('build_id') if isinstance(game, dict) else '') or '')
        if not is_galaxy_map_build_supported(bid):
            return None
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            return None
        cur_id = (bid, mb)
        if self._identity is not None and self._identity != cur_id:
            self.invalidate()
        self._identity = cur_id

        for _ in range(max(1, int(max_attempts))):
            packet_open = False
            try:
                session.begin(max_commands=64, max_elapsed_ms=250, fast=True)
                packet_open = True
                active = self._registry.resolve_active_components(
                    session, {'build_id': bid, **(game or {})}, names=('GalaxyMapCamera',),
                )
                cam_inst = active.get('GalaxyMapCamera')
                cam_view = None
                if cam_inst:
                    cam_view, _ = self._read_camera(session, mb, bid, cam_inst)
                end_fn = getattr(session, 'end_retry', None) or getattr(session, 'end', None)
                end_res = end_fn() if callable(end_fn) else None
                packet_open = False
                if isinstance(end_res, dict) and end_res.get('validated', True) is not True:
                    continue
                return cam_view
            except (PacketAnchorChanged, NativeReadError, ValueError, KeyError):
                continue
            finally:
                if packet_open and getattr(session, 'packet_id', None) is not None:
                    discard = getattr(session, 'discard', None)
                    if callable(discard):
                        try:
                            discard()
                        except Exception:
                            pass
        return None
