"""Deterministic offline unit tests for the pure in-memory UniverseHub (PR 1, Refs #134)."""
from __future__ import annotations

import ast
import math
from pathlib import Path
import struct
import unittest

from native.collector.packet_session import PacketAnchorChanged
from native.hubs.universe import (
    BUILD_337337,
    BUILD_4502,
    KNOWN_UNIVERSE_RECIPES_BY_BUILD,
    LocalRingAsteroidReader,
    MacroSystemReader,
    ReferenceFrame,
    ResourceStringTableReader,
    UniverseHub,
    classify_asteroid_content,
    classify_space_zone,
    sanitize_native_label,
    split_body_address,
)
from native.hubs.universe.macro_reader import _classify_ring_or_belt
from native.hubs.universe.constants import (
    COMP_ENTITY_OFF,
    LT_BODY_ADDR_OFF,
    LT_ID_OFF,
    LT_NAME_PTR_OFF,
    LT_POS_F64_OFF,
    LT_RADIUS_F64_OFF,
    LT_SUBTYPE_PTR_OFF,
    LT_TYPE_BELT_CLUSTER,
    LT_TYPE_COMET,
    LT_TYPE_CORIOLIS_STARPORT,
    LT_TYPE_FLEET_CARRIER,
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_NAV_BEACON,
    LT_TYPE_NEARBY_SYSTEM,
    LT_TYPE_PLANET,
    LT_TYPE_RES_SITE,
    LT_TYPE_RING_OR_BELT,
    LT_TYPE_STAR,
    LT_TYPE_USS_SIGNAL,
    RES_TABLE_BUF_CAP_OFF,
    RES_TABLE_BUF_START_OFF,
    RES_TABLE_COUNT_U16_OFF,
    RES_TABLE_STRIDE_OFF,
    RES_TABLE_ST_BASE_OFF,
    RING_ASTEROID_CONTENT_F32_OFF,
    RING_ASTEROID_MINERAL_IDS_OFF,
    RING_ASTEROID_MINERAL_PROPS_OFF,
    RING_ASTEROID_MOTHERLODE_ID_OFF,
    RING_ASTEROID_NEXT_OFF,
    RING_ASTEROID_NODE_SIZE,
    RING_ASTEROID_PERSIST_ID_OFF,
    RING_ASTEROID_PHYS_PTR_OFF,
    RING_ASTEROID_PHYS_RADIUS_OFF,
    RING_ASTEROID_POS_F32_OFF,
    RING_ASTEROID_SCALE_F32_OFF,
    RING_ASTEROID_SUB_VT_OFF,
    RING_CELL_ASTEROID_LIST_HEAD_OFF,
    RING_CELL_EXPECTED_ELEM_SIZE,
    RING_CELL_RING_PTR_OFF,
    RING_POOL_ELEM_SIZE_OFF,
    RING_POOL_HDR_SIZE,
    RING_POOL_SLAB_BYTES_OFF,
    RING_POOL_SLAB_COUNT_OFF,
    RING_POOL_SLAB_HEAD_OFF,
    RING_SLAB_DATA_START_OFF,
    RING_SLAB_NEXT_OFF,
    SLAB_SIZE_HDR_OFF,
    SS_META_ALLEGIANCE_PTR_OFF,
    SS_META_ECONOMY_PTR_OFF,
    SS_META_GOVERNMENT_PTR_OFF,
    SS_META_NAME_PTR_OFF,
    SS_META_POPULATION_OFF,
    SS_META_POS_F32_OFF,
    SSDC_SLOT_STRIDE,
    STATUS_FLAG_DOCKED,
    STATUS_FLAG_FSD_JUMP,
    STATUS_FLAG_LANDED,
    STATUS_FLAG_SUPERCRUISE,
)


MOD_BASE = 0x7FF600000000
PLAYER_SHIP_ENTITY = 0x1FB0C606F60
NPC_SHIP_ENTITY = 0x1FA00010000
RECIPE = KNOWN_UNIVERSE_RECIPES_BY_BUILD[BUILD_337337]


def _pack_cobra_ref_string(text: str) -> bytes:
    """Encode CobraRefString matching native.hubs.ship_state.constants._read_cobra_ref_string (+0x14)."""
    raw = text.encode('utf-8')
    # +0x00..+0x0F header, +0x10 refcount u32, +0x14 UTF-8 NUL-terminated bytes
    hdr = struct.pack('<QQI', len(raw), max(len(raw), 16), 1)
    return hdr + raw + b'\x00' + bytes(max(0, 128 - len(raw)))


class _SyntheticUniverseSession:
    """Deterministic in-memory watch session emulating collector module_batch + owned reads."""

    def __init__(
        self,
        *,
        build_id: str = BUILD_337337,
        module_base: int = MOD_BASE,
        pid: int = 51356,
        creation: str = '134417664772123546',
    ) -> None:
        self.build_id = build_id
        self.module_base = module_base
        self.game = {'pid': pid, 'creation': creation, 'build_id': build_id}
        self.supports_fast_packet = True
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self._next_pid = 1
        self._module_mem: dict[int, bytearray] = {}
        self._heap: dict[int, bytearray] = {}
        self.begin_calls = 0
        self.last_begin_max_commands: int | None = None
        self.discard_calls = 0
        self.read_addrs: list[int] = []
        self.validate_next_end = True
        self.effective_max_owner_span: int | None = None
        self.fail_addrs: set[int] = set()
        self.abort_on_addrs: set[int] = set()

    def put_module(self, rva: int, data: bytes | bytearray) -> None:
        self._module_mem[rva] = bytearray(data)

    def put_heap(self, addr: int, data: bytes | bytearray) -> None:
        self._heap[addr] = bytearray(data)

    def _read_module(self, rva: int, size: int) -> bytes:
        for base_rva, buf in self._module_mem.items():
            if base_rva <= rva and rva + size <= base_rva + len(buf):
                off = rva - base_rva
                return bytes(buf[off:off + size])
        raise ValueError(f'unmapped_module_rva:{hex(rva)}+{hex(size)}')

    def _read_heap(self, addr: int, size: int) -> bytes:
        if addr in self.abort_on_addrs:
            self.packet_id = None
            raise PacketAnchorChanged('synthetic_abort')
        if addr in self.fail_addrs:
            raise ValueError(f'synthetic_read_fail:{hex(addr)}')
        for base, buf in self._heap.items():
            if base <= addr and addr + size <= base + len(buf):
                off = addr - base
                return bytes(buf[off:off + size])
        raise ValueError(f'unmapped_heap:{hex(addr)}+{hex(size)}')

    def begin(self, max_commands: int, max_elapsed_ms: int, *, fast: bool = False) -> dict:
        self.begin_calls += 1
        self.last_begin_max_commands = int(max_commands)
        self.packet_id = self._next_pid
        self._next_pid += 1
        return {'packet_id': self.packet_id}

    def end(self) -> dict:
        self.packet_id = None
        ok = self.validate_next_end
        self.validate_next_end = True
        return {'validated': ok}

    def end_retry(self) -> dict:
        return self.end()

    def discard(self) -> None:
        self.discard_calls += 1
        self.packet_id = None

    def module_batch(self, reqs: list[tuple[int, int]]) -> list[bytes]:
        if self.packet_id is None:
            raise ValueError('packet_not_started')
        return [self._read_module(rva, size) for rva, size in reqs]

    def read(
        self,
        address: int,
        size: int,
        owner_slot: int,
        expected_owner: int,
        span: int,
    ) -> bytes:
        if self.packet_id is None:
            raise ValueError('packet_not_started')
        if owner_slot <= 0 or expected_owner <= 0 or span <= 0:
            raise ValueError('watch_read_invalid')
        self.read_addrs.append(address)
        return self._read_heap(address, size)


class _HeapAllocator:
    """Simple aligned heap allocator for deterministic test memory fixtures."""

    def __init__(self, start: int = 0x1FA00000000) -> None:
        self._cur = start

    def alloc(self, size: int, align: int = 0x100) -> int:
        self._cur = (self._cur + align - 1) & ~(align - 1)
        addr = self._cur
        self._cur += max(size, align)
        return addr


def _install_resource_table(
    sess: _SyntheticUniverseSession,
    alloc: _HeapAllocator,
    entries: dict[int, str],
    *,
    odd_pointer_ids: set[int] | None = None,
    count: int = 31000,
    recipe=RECIPE,
) -> int:
    """Populate a valid descending Global Resource StringTable matching 0x54d5b0."""
    stride = 16
    buf_cap = 0x100000
    buf_start = alloc.alloc(buf_cap, align=0x1000)
    st_base = buf_start + buf_cap - 0x20
    table_buf = bytearray(buf_cap)

    for mid, name in entries.items():
        str_addr = alloc.alloc(0x80, align=0x10)
        str_buf = bytearray(0x80)
        encoded = name.encode('utf-8') + b'\x00'
        str_buf[6:6 + len(encoded)] = encoded
        sess.put_heap(str_addr, str_buf)
        ep = st_base - mid * stride
        val = (str_addr | 1) if (odd_pointer_ids and mid in odd_pointer_ids) else str_addr
        struct.pack_into('<Q', table_buf, ep - buf_start, val)

    sess.put_heap(buf_start, table_buf)

    tbl_addr = alloc.alloc(0x100)
    hdr = bytearray(0x100)
    struct.pack_into('<Q', hdr, RES_TABLE_STRIDE_OFF, stride)
    struct.pack_into('<Q', hdr, RES_TABLE_BUF_START_OFF, buf_start)
    struct.pack_into('<Q', hdr, RES_TABLE_BUF_CAP_OFF, buf_cap)
    struct.pack_into('<Q', hdr, RES_TABLE_ST_BASE_OFF, st_base)
    struct.pack_into('<H', hdr, RES_TABLE_COUNT_U16_OFF, count)
    sess.put_heap(tbl_addr, hdr)

    sess.put_module(recipe.resource_string_table_ptr_rva, struct.pack('<Q', tbl_addr))
    return tbl_addr


def _install_empty_ring_pool(sess: _SyntheticUniverseSession, *, recipe=RECIPE) -> None:
    hdr = bytearray(RING_POOL_HDR_SIZE)
    struct.pack_into('<Q', hdr, RING_POOL_ELEM_SIZE_OFF, RING_CELL_EXPECTED_ELEM_SIZE)
    struct.pack_into('<Q', hdr, RING_POOL_SLAB_BYTES_OFF, 0x11810)
    sess.put_module(recipe.ring_cell_pool_rva, hdr)


def _install_ring_pool(
    sess: _SyntheticUniverseSession,
    alloc: _HeapAllocator,
    cells_spec: list[list[dict]],
    *,
    slabs_split: int | None = None,
    inject_slab_cycle: bool = False,
    inject_node_cycle: bool = False,
    recipe=RECIPE,
) -> tuple[int, list[int]]:
    """Build RingCell fixed-block slab(s) and circular doubly-linked RingAsteroid nodes."""
    elem_sz = RING_CELL_EXPECTED_ELEM_SIZE
    ring_obj = alloc.alloc(0x100)
    sess.put_heap(ring_obj, struct.pack('<Q', MOD_BASE + recipe.planetary_ring_vt_rva) + bytes(0xF8))

    if slabs_split is None:
        chunks = [cells_spec]
    else:
        chunks = [cells_spec[:slabs_split], cells_spec[slabs_split:]]
        chunks = [c for c in chunks if c]

    slab_addrs: list[int] = []
    slab_bufs: list[bytearray] = []
    slab_bytes = 0x10 + max(len(c) + 1 for c in chunks) * elem_sz
    slab_bytes = max(slab_bytes, 0x10 + 4 * elem_sz)

    cell_addrs: list[int] = []
    for chunk in chunks:
        s_addr = alloc.alloc(slab_bytes + 0x100, align=0x1000)
        s_buf = bytearray(slab_bytes)
        slab_addrs.append(s_addr)
        slab_bufs.append(s_buf)

        # Slot 0 is intentionally an unused / mismatched vtable slot to test filtering
        struct.pack_into('<Q', s_buf, RING_SLAB_DATA_START_OFF, MOD_BASE + 0x1111111)

        for idx, rock_list in enumerate(chunk, start=1):
            off = RING_SLAB_DATA_START_OFF + idx * elem_sz
            cell_addr = s_addr + off
            cell_addrs.append(cell_addr)
            sentinel = cell_addr + RING_CELL_ASTEROID_LIST_HEAD_OFF
            struct.pack_into('<Q', s_buf, off, MOD_BASE + recipe.ring_cell_vt_rva)
            struct.pack_into('<Q', s_buf, off + RING_CELL_RING_PTR_OFF, ring_obj)

            if not rock_list:
                struct.pack_into('<Q', s_buf, off + RING_CELL_ASTEROID_LIST_HEAD_OFF, sentinel)
                continue

            node_addrs = [alloc.alloc(0x300, align=0x40) for _ in rock_list]
            struct.pack_into('<Q', s_buf, off + RING_CELL_ASTEROID_LIST_HEAD_OFF, node_addrs[0])

            for ni, (rock, n_addr) in enumerate(zip(rock_list, node_addrs)):
                nb = bytearray(0x300)
                if inject_node_cycle and ni == len(node_addrs) - 1:
                    nxt = node_addrs[0]
                elif ni + 1 < len(node_addrs):
                    nxt = node_addrs[ni + 1]
                else:
                    nxt = sentinel
                struct.pack_into('<Q', nb, RING_ASTEROID_NEXT_OFF, nxt)
                struct.pack_into('<Q', nb, RING_ASTEROID_SUB_VT_OFF, MOD_BASE + recipe.ring_asteroid_sub_vt_rva)
                wx, wy, wz = rock['pos']
                struct.pack_into('<3f', nb, RING_ASTEROID_POS_F32_OFF, wx, wy, wz)
                struct.pack_into('<f', nb, RING_ASTEROID_SCALE_F32_OFF, rock.get('scale', 1.5))

                if rock.get('radius_m') is not None:
                    phys_addr = alloc.alloc(0x100)
                    pb = bytearray(0x100)
                    struct.pack_into('<f', pb, RING_ASTEROID_PHYS_RADIUS_OFF, float(rock['radius_m']))
                    sess.put_heap(phys_addr, pb)
                    struct.pack_into('<Q', nb, RING_ASTEROID_PHYS_PTR_OFF, phys_addr)

                mats = rock.get('mats', (0, 0, 0))
                props = rock.get('props', (0.0, 0.0, 0.0))
                struct.pack_into('<3H', nb, RING_ASTEROID_MINERAL_IDS_OFF, mats[0], mats[1], mats[2])
                struct.pack_into('<3f', nb, RING_ASTEROID_MINERAL_PROPS_OFF, props[0], props[1], props[2])
                struct.pack_into('<H', nb, RING_ASTEROID_MOTHERLODE_ID_OFF, int(rock.get('motherlode_id', 0)))
                struct.pack_into('<f', nb, RING_ASTEROID_CONTENT_F32_OFF, float(rock.get('content', 0.0)))
                pid_lo, pid_hi = rock['persist_id']
                struct.pack_into('<QI', nb, RING_ASTEROID_PERSIST_ID_OFF, pid_lo, pid_hi)
                sess.put_heap(n_addr, nb)

    # Chain slabs
    for si, s_buf in enumerate(slab_bufs):
        if si + 1 < len(slab_addrs):
            nxt = slab_addrs[si + 1]
        elif inject_slab_cycle:
            nxt = slab_addrs[0]
        else:
            nxt = 0
        struct.pack_into('<Q', s_buf, RING_SLAB_NEXT_OFF, nxt)
        sess.put_heap(slab_addrs[si], s_buf)

    hdr = bytearray(RING_POOL_HDR_SIZE)
    struct.pack_into('<Q', hdr, RING_POOL_SLAB_HEAD_OFF, slab_addrs[0])
    struct.pack_into('<Q', hdr, RING_POOL_SLAB_COUNT_OFF, len(slab_addrs))
    struct.pack_into('<Q', hdr, RING_POOL_ELEM_SIZE_OFF, elem_sz)
    struct.pack_into('<Q', hdr, RING_POOL_SLAB_BYTES_OFF, slab_bytes)
    sess.put_module(recipe.ring_cell_pool_rva, hdr)
    return slab_addrs[0], cell_addrs


def _install_macro_system(
    sess: _SyntheticUniverseSession,
    alloc: _HeapAllocator,
    *,
    targets: list[dict],
    system_meta: dict | None = None,
    prepend_npc_lts: bool = True,
    lts_cap: int | None = None,
    ssdc_cap: int = 16,
    ssdc_bucket: int = 4,
    out_meta_addrs: dict[str, int] | None = None,
    recipe=RECIPE,
) -> tuple[int, int]:
    """Install LocationTargetingSystem + StarSystemDataCache synthetic slabs."""
    # 1. LocationTargetingSystem slab (NPC empty slot + Player populated slot)
    lts_slab_size = 0x2000
    lts_slab = alloc.alloc(lts_slab_size + 0x200, align=0x1000)
    sbuf = bytearray(lts_slab_size)
    struct.pack_into('<Q', sbuf, SLAB_SIZE_HDR_OFF, lts_slab_size)

    lts_vt = MOD_BASE + recipe.lts_pool.vtable_rva
    player_off = 0x80
    if prepend_npc_lts:
        # NPC slot at +0x80 (empty map)
        struct.pack_into('<Q', sbuf, 0x80, lts_vt)
        struct.pack_into('<Q', sbuf, 0x80 + COMP_ENTITY_OFF, NPC_SHIP_ENTITY)
        player_off = 0x670

    struct.pack_into('<Q', sbuf, player_off, lts_vt)
    struct.pack_into('<Q', sbuf, player_off + COMP_ENTITY_OFF, PLAYER_SHIP_ENTITY)

    if lts_cap is not None:
        cap = int(lts_cap)
    else:
        cap = 1
        while cap < max(len(targets), 1):
            cap <<= 1
        cap = max(cap, 16)
    bsz = ((cap + 63) // 64) * 8
    mbuf_size = bsz + cap * 16
    mbuf_addr = alloc.alloc(mbuf_size + 0x200)
    mbuf = bytearray(mbuf_size + 0x200)

    for idx, t in enumerate(targets):
        # Set bit idx in bitset
        word_off = (idx >> 6) * 8
        word = struct.unpack_from('<Q', mbuf, word_off)[0]
        struct.pack_into('<Q', mbuf, word_off, word | (1 << (idx & 63)))

        lt_addr = alloc.alloc(0x240, align=0x40)
        lt = bytearray(0x240)
        sys_addr = int(t.get('system_address', 5364951042888))
        body_id = int(t.get('body_id', 0))
        body_addr = (body_id << 55) | (sys_addr & 0x7FFFFFFFFFFFFF)
        struct.pack_into('<Q', lt, LT_BODY_ADDR_OFF, body_addr)
        px, py, pz = t.get('pos_m', (0.0, 0.0, 0.0))
        struct.pack_into('<3d', lt, LT_POS_F64_OFF, px, py, pz)
        struct.pack_into('<d', lt, LT_RADIUS_F64_OFF, float(t.get('radius_m', 0.0)))
        name_addr = alloc.alloc(0x100)
        sess.put_heap(name_addr, _pack_cobra_ref_string(t['name']))
        struct.pack_into('<Q', lt, LT_NAME_PTR_OFF, name_addr)
        if t.get('subtype'):
            sub_addr = alloc.alloc(0x100)
            sess.put_heap(sub_addr, _pack_cobra_ref_string(t['subtype']))
            struct.pack_into('<Q', lt, LT_SUBTYPE_PTR_OFF, sub_addr)
        struct.pack_into('<i', lt, LT_ID_OFF, int(t['id']))
        struct.pack_into('<I', lt, recipe.lt_type_off, int(t['type']))
        sess.put_heap(lt_addr, lt)

        eo = bsz + idx * 16
        struct.pack_into('<QQ', mbuf, eo, int(t['id']) & 0xFFFFFFFFFFFFFFFF, lt_addr)

    sess.put_heap(mbuf_addr, mbuf)
    struct.pack_into('<Q', sbuf, player_off + recipe.lts_map_count_off, len(targets))
    struct.pack_into('<Q', sbuf, player_off + recipe.lts_map_cap_off, cap)
    struct.pack_into('<Q', sbuf, player_off + recipe.lts_map_buf_off, mbuf_addr)
    sess.put_heap(lts_slab, sbuf)
    sess.put_module(recipe.lts_pool.pool_rva + recipe.lts_pool.slab_offset, struct.pack('<Q', lts_slab))

    # 2. StarSystemDataCache slab
    ssdc_slab_size = 0x1000
    ssdc_slab = alloc.alloc(ssdc_slab_size + 0x200, align=0x1000)
    ssdc_buf = bytearray(ssdc_slab_size)
    struct.pack_into('<Q', ssdc_buf, SLAB_SIZE_HDR_OFF, ssdc_slab_size)
    struct.pack_into('<Q', ssdc_buf, 0x80, MOD_BASE + recipe.ssdc_pool.vtable_rva)

    if system_meta is not None:
        s_cap = int(ssdc_cap)
        s_bsz = ((s_cap + 63) // 64) * 8
        t_bytes = s_bsz + s_cap * SSDC_SLOT_STRIDE
        t_addr = alloc.alloc(t_bytes + 0x100)
        tbuf = bytearray(t_bytes + 0x100)
        # Put target system at requested bucket index
        struct.pack_into('<Q', tbuf, (ssdc_bucket >> 6) * 8, 1 << (ssdc_bucket & 63))
        ss_obj = alloc.alloc(0x80)
        sess.put_heap(ss_obj, struct.pack('<Q', MOD_BASE + recipe.star_system_vt_rva) + bytes(0x78))
        meta_obj = alloc.alloc(0x100)
        mb = bytearray(0x100)
        name_p = alloc.alloc(0x100)
        sess.put_heap(name_p, _pack_cobra_ref_string(system_meta['name']))
        struct.pack_into('<Q', mb, SS_META_NAME_PTR_OFF, name_p)
        if out_meta_addrs is not None:
            out_meta_addrs['name'] = name_p
        sx, sy, sz = system_meta.get('star_pos', (133.35, 84.0, 23.2))
        struct.pack_into('<3f', mb, SS_META_POS_F32_OFF, sx, sy, sz)
        struct.pack_into('<Q', mb, SS_META_POPULATION_OFF, int(system_meta.get('population', 0)))
        for field_key, off in (
            ('allegiance', SS_META_ALLEGIANCE_PTR_OFF),
            ('government', SS_META_GOVERNMENT_PTR_OFF),
            ('economy', SS_META_ECONOMY_PTR_OFF),
        ):
            val = system_meta.get(field_key, '')
            if val:
                sp = alloc.alloc(0x100)
                sess.put_heap(sp, _pack_cobra_ref_string(val))
                struct.pack_into('<Q', mb, off, sp)
                if out_meta_addrs is not None:
                    out_meta_addrs[field_key] = sp
        sess.put_heap(meta_obj, mb)
        struct.pack_into(
            '<QQQ',
            tbuf,
            s_bsz + ssdc_bucket * SSDC_SLOT_STRIDE,
            int(system_meta['system_address']),
            ss_obj,
            meta_obj,
        )
        sess.put_heap(t_addr, tbuf)
        struct.pack_into('<Q', ssdc_buf, 0x80 + recipe.ssdc_map_count_off, 1)
        struct.pack_into('<Q', ssdc_buf, 0x80 + recipe.ssdc_map_cap_off, s_cap)
        struct.pack_into('<Q', ssdc_buf, 0x80 + recipe.ssdc_map_buf_off, t_addr)

    sess.put_heap(ssdc_slab, ssdc_buf)
    sess.put_module(recipe.ssdc_pool.pool_rva + recipe.ssdc_pool.slab_offset, struct.pack('<Q', ssdc_slab))
    return lts_slab + player_off, ssdc_slab + 0x80


class TestUniverseMathAndHelpers(unittest.TestCase):
    def test_reference_frame_projection_and_validation(self) -> None:
        frame = ReferenceFrame(
            origin=(100.0, 200.0, 300.0),
            right=(1.0, 0.0, 0.0),
            up=(0.0, 1.0, 0.0),
            forward=(0.0, 0.0, -1.0),
        )
        self.assertTrue(frame.is_valid())
        # Point 500m ahead (-Z), 40m right (+X), -20m up (-Y)
        fwd, right, up = frame.project_point(140.0, 180.0, -200.0)
        self.assertAlmostEqual(fwd, 500.0)
        self.assertAlmostEqual(right, 40.0)
        self.assertAlmostEqual(up, -20.0)

        bad_zero = ReferenceFrame((0.0, 0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
        self.assertFalse(bad_zero.is_valid())
        bad_nan = ReferenceFrame((math.nan, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
        self.assertFalse(bad_nan.is_valid())

    def test_content_thresholds_and_helpers(self) -> None:
        self.assertEqual(classify_asteroid_content(0.1684), 'High')
        self.assertEqual(classify_asteroid_content(0.1600), 'Medium')
        self.assertEqual(classify_asteroid_content(0.0801), 'Medium')
        self.assertEqual(classify_asteroid_content(0.0800), 'Low')
        self.assertEqual(classify_asteroid_content(0.0), '')
        self.assertEqual(classify_asteroid_content(math.nan), '')

        sys_addr, body_id = split_body_address((14 << 55) | 5364951042888)
        self.assertEqual(sys_addr, 5364951042888)
        self.assertEqual(body_id, 14)

        self.assertEqual(sanitize_native_label('\x0eDARK PULSAR\x0f N4Z-6HB'), 'DARK PULSAR N4Z-6HB')
        self.assertEqual(sanitize_native_label('  Starbase   1 \x00 '), 'Starbase 1')

    def test_space_zone_classification(self) -> None:
        self.assertEqual(classify_space_zone(status_flags=STATUS_FLAG_FSD_JUMP), 'hyperspace')
        self.assertEqual(classify_space_zone(fsd_state='hyperspace'), 'hyperspace')
        self.assertEqual(classify_space_zone(status_flags=STATUS_FLAG_DOCKED), 'docked')
        self.assertEqual(classify_space_zone(status_flags=STATUS_FLAG_LANDED), 'landed')
        self.assertEqual(classify_space_zone(status_flags=STATUS_FLAG_SUPERCRUISE), 'supercruise')
        self.assertEqual(classify_space_zone(in_planetary_ring=True, status_flags=0), 'planetary_ring')
        self.assertEqual(classify_space_zone(in_planetary_ring=False, status_flags=0), 'normal_space')
        self.assertEqual(classify_space_zone(), 'unknown')

    def test_ring_vs_belt_classification_avoids_substring_false_positives(self) -> None:
        self.assertEqual(_classify_ring_or_belt('Turing A Belt', LT_TYPE_RING_OR_BELT), 'asteroid_belt')
        self.assertEqual(_classify_ring_or_belt('Spring A Belt', LT_TYPE_RING_OR_BELT), 'asteroid_belt')
        self.assertEqual(_classify_ring_or_belt('Bering Asteroid Belt', LT_TYPE_RING_OR_BELT), 'asteroid_belt')
        self.assertEqual(_classify_ring_or_belt('Orion Belt 1 A Ring', LT_TYPE_RING_OR_BELT), 'planetary_ring')
        self.assertEqual(_classify_ring_or_belt('WISE J004945 6 A Ring', LT_TYPE_RING_OR_BELT), 'planetary_ring')
        self.assertEqual(_classify_ring_or_belt('Ringworld A Belt Cluster 1', LT_TYPE_BELT_CLUSTER), 'belt_cluster')


class TestResourceStringTableReader(unittest.TestCase):
    def test_decodes_caches_and_rejects_invalid_entries(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_resource_table(
            sess,
            alloc,
            {11385: 'platinum', 11396: 'osmium', 28157: 'Serendibite', 12345: 'tagged_bad'},
            odd_pointer_ids={12345},
            count=30387,
        )
        reader = ResourceStringTableReader()
        sess.begin(256, 2000)
        first = reader.resolve_ids_in_packet(
            sess,
            mb=MOD_BASE,
            recipe=RECIPE,
            resource_ids={0, 11385, 11396, 12345, 28157, 30387, 65535},
        )
        self.assertEqual(first, {11385: 'platinum', 11396: 'osmium', 28157: 'Serendibite'})
        reads_after_first = len(sess.read_addrs)

        # Cached second lookup must incur zero heap reads
        second = reader.resolve_ids_in_packet(
            sess,
            mb=MOD_BASE,
            recipe=RECIPE,
            resource_ids={11385, 28157},
        )
        self.assertEqual(second, {11385: 'platinum', 28157: 'Serendibite'})
        self.assertEqual(len(sess.read_addrs), reads_after_first)
        sess.end()

    def test_relocation_refreshes_mixed_lookup_and_respects_owner_span_cap(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_resource_table(sess, alloc, {11385: 'old_platinum'}, count=30387)
        reader = ResourceStringTableReader()

        sess.begin(256, 2000)
        self.assertEqual(
            reader.resolve_ids_in_packet(sess, mb=MOD_BASE, recipe=RECIPE, resource_ids={11385}),
            {11385: 'old_platinum'},
        )
        sess.end()

        # Table relocates mid-process with updated string payload; mixed lookup (cached + uncached)
        # must drop stale pre-relocation cache hits and decode every ID coherently from the new table.
        _install_resource_table(sess, alloc, {11385: 'platinum', 11396: 'osmium'}, count=30387)
        sess.begin(256, 2000)
        mixed = reader.resolve_ids_in_packet(sess, mb=MOD_BASE, recipe=RECIPE, resource_ids={11385, 11396})
        sess.end()
        self.assertEqual(mixed, {11385: 'platinum', 11396: 'osmium'})

        # If session reports a smaller max owner span than buf_cap, uncached header validation fails closed.
        reader.invalidate()
        sess.effective_max_owner_span = 0x10000  # smaller than 0x100000 buf_cap
        sess.begin(256, 2000)
        blocked = reader.resolve_ids_in_packet(sess, mb=MOD_BASE, recipe=RECIPE, resource_ids={11385})
        sess.end()
        self.assertEqual(blocked, {})


class TestLocalRingAsteroidReader(unittest.TestCase):
    def test_fair_play_gate_and_3d_projection_across_multiple_slabs(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_resource_table(
            sess,
            alloc,
            {11385: 'platinum', 11396: 'osmium', 28554: 'Alexandrite'},
        )
        pid_unprospected = (0x1111222233334444, 1)
        pid_prospected = (0x5555666677778888, 2)
        pid_depleted = (0x9999AAAABBBBCCCC, 3)

        cells = [
            [
                {
                    'persist_id': pid_unprospected,
                    'pos': (0.0, 0.0, -400.0),  # 400m straight ahead, radius 100 -> 300m surface!
                    'scale': 1.5,
                    'radius_m': 100.0,
                    'mats': (11385, 11396, 0),
                    'props': (0.45, 0.20, 0.0),
                    'motherlode_id': 28554,
                    'content': 0.22,
                },
            ],
            [
                {
                    'persist_id': pid_prospected,
                    'pos': (30.0, 0.0, -600.0),  # ~600.7m ahead-right, radius 120 -> 480.7m surface
                    'scale': 1.8,
                    'radius_m': 120.0,
                    'mats': (11396, 11385, 0),
                    'props': (0.15, 0.382, 0.0),
                    'motherlode_id': 28554,
                    'content': 0.185,
                },
                {
                    'persist_id': pid_depleted,
                    'pos': (0.0, 0.0, 500.0),  # 500m behind ship
                    'scale': 1.2,
                    'radius_m': 80.0,
                    'mats': (11385, 0, 0),
                    'props': (0.25, 0.0, 0.0),
                    'content': 0.12,
                },
            ],
        ]
        _install_ring_pool(sess, alloc, cells, slabs_split=1)

        frame = ReferenceFrame(
            origin=(0.0, 0.0, 0.0),
            right=(1.0, 0.0, 0.0),
            up=(0.0, 1.0, 0.0),
            forward=(0.0, 0.0, -1.0),
        )
        reader = LocalRingAsteroidReader()
        sess.begin(2000, 2000)
        view = reader.read_in_packet(
            sess,
            mb=MOD_BASE,
            recipe=RECIPE,
            ref_frame=frame,
            prospected_ids={pid_prospected},
            depleted_ids={pid_depleted},
        )
        sess.end()

        self.assertIsNotNone(view)
        assert view is not None
        self.assertTrue(view.in_planetary_ring)
        self.assertEqual(view.active_ring_cell_count, 2)
        self.assertEqual(view.total_asteroids_scanned, 3)
        self.assertEqual(len(view.asteroids), 3)
        # Sorted by surface_m: 300.0 (unprospected), 420.0 (depleted behind), 480.7 (prospected)
        self.assertAlmostEqual(view.nearest_surface_m or 0.0, 300.0, places=1)

        by_pid = {a.persist_id: a for a in view.asteroids}

        # CRITICAL FAIR-PLAY INVARIANT: Unprospected asteroid leaks ZERO mineral data!
        r_unp = by_pid[pid_unprospected]
        self.assertFalse(r_unp.is_prospected)
        self.assertFalse(r_unp.is_depleted)
        self.assertEqual(r_unp.materials, ())
        self.assertEqual(r_unp.content_level, '')
        self.assertEqual(r_unp.motherlode, '')
        self.assertTrue(r_unp.in_forward_cone)
        self.assertAlmostEqual(r_unp.fwd_m, 400.0, places=1)
        self.assertAlmostEqual(r_unp.surface_m, 300.0, places=1)

        # Prospected asteroid unlocks sorted minerals, content tier, and motherlode!
        r_pro = by_pid[pid_prospected]
        self.assertTrue(r_pro.is_prospected)
        self.assertTrue(r_pro.in_forward_cone)
        self.assertEqual(r_pro.content_level, 'High')
        self.assertEqual(r_pro.motherlode, 'Alexandrite')
        self.assertEqual([(m.name, m.proportion_pct) for m in r_pro.materials], [('platinum', 38.2), ('osmium', 15.0)])

        # Depleted asteroid behind ship is flagged depleted and outside forward cone
        r_dep = by_pid[pid_depleted]
        self.assertTrue(r_dep.is_depleted)
        self.assertFalse(r_dep.is_prospected)
        self.assertFalse(r_dep.in_forward_cone)
        self.assertEqual(r_dep.materials, ())

    def test_cycle_guards_and_transient_slab_failure_fail_closed(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        slab_addr, _ = _install_ring_pool(
            sess,
            alloc,
            [[{'persist_id': (1, 1), 'pos': (0.0, 0.0, -300.0), 'radius_m': 50.0}]],
            inject_slab_cycle=True,
            inject_node_cycle=True,
        )
        reader = LocalRingAsteroidReader()
        sess.begin(1000, 2000)
        view = reader.read_in_packet(sess, mb=MOD_BASE, recipe=RECIPE)
        sess.end()
        self.assertIsNotNone(view)
        assert view is not None
        self.assertEqual(view.total_asteroids_scanned, 1)

        # Transient slab read failure must fail closed (return None, NOT in_planetary_ring=False)
        sess.fail_addrs.add(slab_addr)
        sess.begin(1000, 2000)
        failed = reader.read_in_packet(sess, mb=MOD_BASE, recipe=RECIPE)
        sess.end()
        self.assertIsNone(failed)

    def test_spatial_cell_culling_in_dense_ring(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        # 20 cells (> threshold 16): 2 near origin, 18 far away (20 km) with 3 rocks each
        cells = []
        for i in range(2):
            cells.append([{'persist_id': (100 + i, 1), 'pos': (0.0, 0.0, -400.0 - i * 100.0), 'radius_m': 50.0}])
        for i in range(18):
            cells.append([
                {'persist_id': (200 + i * 3 + j, 1), 'pos': (20000.0 + i * 100.0 + j * 10.0, 0.0, 0.0), 'radius_m': 50.0}
                for j in range(3)
            ])
        _install_ring_pool(sess, alloc, cells)

        frame = ReferenceFrame((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, -1.0))
        reader = LocalRingAsteroidReader(cell_cull_radius_m=5000.0)

        # Tick 1 samples only 1 anchor rock per far cell (2 + 18 = 20 instead of 2 + 54 = 56)
        sess.begin(2000, 2000)
        v1 = reader.read_in_packet(sess, mb=MOD_BASE, recipe=RECIPE, ref_frame=frame)
        sess.end()
        assert v1 is not None
        self.assertEqual(v1.total_asteroids_scanned, 20)

        # Tick 2 culls all 18 far cells completely and scans only the 2 nearby cells
        sess.begin(2000, 2000)
        v2 = reader.read_in_packet(sess, mb=MOD_BASE, recipe=RECIPE, ref_frame=frame)
        sess.end()
        assert v2 is not None
        self.assertEqual(v2.total_asteroids_scanned, 2)
        self.assertEqual(len(v2.asteroids), 2)

    def test_recycled_ring_cell_slot_and_ring_change_uncull_immediately(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        # 20 cells (> threshold 16): 2 near origin, 18 far away (20 km)
        cells = []
        for i in range(2):
            cells.append([{'persist_id': (100 + i, 1), 'pos': (0.0, 0.0, -400.0 - i * 100.0), 'radius_m': 50.0}])
        for i in range(18):
            cells.append([{'persist_id': (200 + i, 1), 'pos': (20000.0 + i * 100.0, 0.0, 0.0), 'radius_m': 50.0}])
        slab_addr, cell_addrs = _install_ring_pool(sess, alloc, cells)

        frame = ReferenceFrame((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, -1.0))
        reader = LocalRingAsteroidReader(cell_cull_radius_m=5000.0)

        # Tick 1 + Tick 2 populate and verify culling of far cell slot #5
        sess.begin(2000, 2000)
        reader.read_in_packet(sess, mb=MOD_BASE, recipe=RECIPE, ref_frame=frame)
        sess.end()
        sess.begin(2000, 2000)
        v2 = reader.read_in_packet(sess, mb=MOD_BASE, recipe=RECIPE, ref_frame=frame)
        sess.end()
        assert v2 is not None
        self.assertEqual(len(v2.asteroids), 2)

        # Recycle far cell slot #5 IN-PLACE at the exact same cell_addr with a new nearby head node!
        recycled_cell_addr = cell_addrs[5]
        recycled_off = recycled_cell_addr - slab_addr
        recycled_sentinel = recycled_cell_addr + RING_CELL_ASTEROID_LIST_HEAD_OFF
        new_node_addr = alloc.alloc(0x300, align=0x40)
        nb = bytearray(0x300)
        struct.pack_into('<Q', nb, RING_ASTEROID_NEXT_OFF, recycled_sentinel)
        struct.pack_into('<Q', nb, RING_ASTEROID_SUB_VT_OFF, MOD_BASE + RECIPE.ring_asteroid_sub_vt_rva)
        struct.pack_into('<3f', nb, RING_ASTEROID_POS_F32_OFF, 0.0, 0.0, -250.0)
        struct.pack_into('<f', nb, RING_ASTEROID_SCALE_F32_OFF, 1.0)
        phys_addr = alloc.alloc(0x100)
        pb = bytearray(0x100)
        struct.pack_into('<f', pb, RING_ASTEROID_PHYS_RADIUS_OFF, 50.0)
        sess.put_heap(phys_addr, pb)
        struct.pack_into('<Q', nb, RING_ASTEROID_PHYS_PTR_OFF, phys_addr)
        struct.pack_into('<QI', nb, RING_ASTEROID_PERSIST_ID_OFF, 0xCAFEBABE, 99)
        sess.put_heap(new_node_addr, nb)
        struct.pack_into('<Q', sess._heap[slab_addr], recycled_off + RING_CELL_ASTEROID_LIST_HEAD_OFF, new_node_addr)

        # Tick 3 must immediately un-cull the recycled cell and surface the 200 m rock!
        sess.begin(2000, 2000)
        v3 = reader.read_in_packet(sess, mb=MOD_BASE, recipe=RECIPE, ref_frame=frame)
        sess.end()
        assert v3 is not None
        self.assertEqual(len(v3.asteroids), 3)
        self.assertEqual(v3.asteroids[0].persist_id, (0xCAFEBABE, 99))
        self.assertAlmostEqual(v3.asteroids[0].surface_m, 200.0, places=1)

        # Switching PlanetaryRing pointer (ring_addr) must invalidate cached anchors cleanly
        new_ring = alloc.alloc(0x100)
        sess.put_heap(new_ring, struct.pack('<Q', MOD_BASE + RECIPE.planetary_ring_vt_rva) + bytes(0xF8))
        for c_addr in cell_addrs:
            struct.pack_into('<Q', sess._heap[slab_addr], (c_addr - slab_addr) + RING_CELL_RING_PTR_OFF, new_ring)
        sess.begin(2000, 2000)
        v4 = reader.read_in_packet(sess, mb=MOD_BASE, recipe=RECIPE, ref_frame=frame)
        sess.end()
        assert v4 is not None
        self.assertEqual(v4.ring_addr, new_ring)
        self.assertEqual(v4.total_asteroids_scanned, 20)  # all 20 cells re-sampled for the new ring


class TestMacroSystemReaderAndHub(unittest.TestCase):
    def _sample_targets(self) -> list[dict]:
        return [
            {'id': 12000, 'type': LT_TYPE_STAR, 'body_id': 0, 'name': 'WISE J004945', 'radius_m': 153138180.0},
            {'id': 12009, 'type': LT_TYPE_LANDABLE_PLANET, 'body_id': 9, 'name': 'WISE J004945 2', 'radius_m': 3170884.5},
            {'id': 12016, 'type': LT_TYPE_PLANET, 'body_id': 13, 'name': 'WISE J004945 6', 'radius_m': 14216313.0},
            {'id': 12019, 'type': LT_TYPE_COMET, 'body_id': 15, 'name': 'WISE J004945 6 Comet 1', 'radius_m': 6635.1},
            {'id': 12001, 'type': LT_TYPE_RING_OR_BELT, 'body_id': 1, 'name': 'WISE J004945 A Belt'},
            {'id': 12017, 'type': LT_TYPE_RING_OR_BELT, 'body_id': 14, 'name': 'WISE J004945 6 A Ring'},
            {'id': 12002, 'type': LT_TYPE_BELT_CLUSTER, 'body_id': 2, 'name': 'WISE J004945 A Belt Cluster 1', 'radius_m': 6587.2},
            {'id': 12013, 'type': LT_TYPE_CORIOLIS_STARPORT, 'body_id': 34, 'name': 'Sir Patrick Stewart Memorial', 'radius_m': 9000.0},
            {'id': 12031, 'type': LT_TYPE_FLEET_CARRIER, 'body_id': 0, 'name': '\x0eDARK PULSAR\x0f N4Z-6HB', 'radius_m': 10000.0},
            {'id': 12084, 'type': LT_TYPE_NAV_BEACON, 'body_id': 0, 'name': '$MULTIPLAYER_SCENARIO42_TITLE;', 'radius_m': 2000.0},
            {'id': 12082, 'type': LT_TYPE_RES_SITE, 'body_id': 14, 'name': '$MULTIPLAYER_SCENARIO78_TITLE;', 'radius_m': 2000.0},
            {'id': 12080, 'type': LT_TYPE_USS_SIGNAL, 'body_id': 0, 'name': '$USS_HighGradeEmissions;', 'subtype': '$USS_Type_VeryValuableSalvage;', 'radius_m': 1500.0},
            {'id': 12042, 'type': LT_TYPE_NEARBY_SYSTEM, 'body_id': 0, 'system_address': 670685996457, 'name': "van Maanen's Star"},
        ]

    def test_macro_topology_and_ssdc_metadata_decode(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_empty_ring_pool(sess)
        _install_macro_system(
            sess,
            alloc,
            targets=self._sample_targets(),
            system_meta={
                'system_address': 5364951042888,
                'name': 'WISE J004945',
                'star_pos': (133.35, 84.0, 23.2),
                'population': 114270707,
                'allegiance': '$faction_Federation;',
                'government': 'democracy',
                'economy': 'social',
            },
            prepend_npc_lts=True,
        )

        hub = UniverseHub()
        snap = hub.read_snapshot(
            sess,
            sess.game,
            status_flags=STATUS_FLAG_SUPERCRUISE,
            now_mono=100.0,
        )
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.macro.star_system, 'WISE J004945')
        self.assertEqual(snap.macro.system_address, 5364951042888)
        self.assertEqual(snap.macro.population, 114270707)
        self.assertEqual(snap.macro.allegiance, '$faction_Federation;')
        self.assertEqual(snap.macro.government, 'democracy')
        self.assertEqual(snap.macro.economy, 'social')
        self.assertEqual(snap.macro.space_zone, 'supercruise')
        self.assertEqual(len(snap.macro.bodies), 4)
        self.assertEqual(len(snap.macro.rings_and_belts), 3)
        self.assertEqual({r.kind for r in snap.macro.rings_and_belts}, {'planetary_ring', 'asteroid_belt', 'belt_cluster'})
        self.assertEqual(len(snap.macro.stations_and_ports), 2)
        self.assertIn('DARK PULSAR N4Z-6HB', [s.name for s in snap.macro.stations_and_ports])
        self.assertEqual(len(snap.macro.signals_and_sites), 3)
        res_sites = [s for s in snap.macro.signals_and_sites if s.signal_kind == 'res_site']
        self.assertEqual(len(res_sites), 1)
        self.assertEqual(res_sites[0].parent_body_id, 14)
        self.assertEqual([n.name for n in snap.macro.nearby_systems], ["van Maanen's Star"])
        self.assertFalse(snap.local.in_planetary_ring)

        # Query & status helpers
        self.assertEqual(hub.query('zone'), 'supercruise')
        self.assertEqual(len(hub.query('bodies')), 4)
        self.assertEqual(len(hub.query('rings')), 3)
        self.assertEqual(len(hub.query('stations')), 2)
        self.assertEqual(len(hub.query('signals')), 3)
        self.assertEqual(len(hub.query('asteroids')), 0)
        with self.assertRaises(KeyError):
            hub.query('nonexistent')
        st = hub.status()
        self.assertTrue(st['ready'])
        self.assertEqual(st['star_system'], 'WISE J004945')
        self.assertEqual(st['ring_count'], 3)

    def test_two_tier_cadence_and_ring_transition_events(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_empty_ring_pool(sess)
        _install_macro_system(sess, alloc, targets=self._sample_targets())

        hub = UniverseHub()
        # Tick 1 (t=10.0): runs both macro and local (supercruise, outside ring)
        s1 = hub.read_snapshot(sess, sess.game, status_flags=STATUS_FLAG_SUPERCRUISE, macro_interval_s=2.0, now_mono=10.0)
        assert s1 is not None
        self.assertEqual(s1.macro_captured_mono, 10.0)
        self.assertEqual(hub.drain_events(), [])

        # Drop into planetary ring at t=10.5 (< macro_interval_s=2.0): macro skips re-read, local enters ring!
        _install_ring_pool(
            sess,
            alloc,
            [[{'persist_id': (77, 1), 'pos': (0.0, 0.0, -350.0), 'radius_m': 50.0}]],
        )
        frame = ReferenceFrame((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, -1.0))
        s2 = hub.read_snapshot(
            sess,
            sess.game,
            ref_frame=frame,
            status_flags=0,
            macro_interval_s=2.0,
            now_mono=10.5,
        )
        assert s2 is not None
        self.assertEqual(s2.macro_captured_mono, 10.0)  # macro reused within interval
        self.assertEqual(s2.local_captured_mono, 10.5)
        self.assertTrue(s2.local.in_planetary_ring)
        self.assertEqual(s2.macro.space_zone, 'planetary_ring')
        ev_kinds = [e.kind for e in hub.drain_events()]
        self.assertIn('zone_changed', ev_kinds)
        self.assertIn('entered_ring', ev_kinds)

        # Tick 3 (t=12.5 >= macro_interval_s=2.0): macro refreshes
        s3 = hub.read_snapshot(sess, sess.game, ref_frame=frame, status_flags=0, macro_interval_s=2.0, now_mono=12.5)
        assert s3 is not None
        self.assertEqual(s3.macro_captured_mono, 12.5)

    def test_unvalidated_packet_never_commits_torn_snapshot(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_empty_ring_pool(sess)
        _install_macro_system(sess, alloc, targets=self._sample_targets())

        hub = UniverseHub()
        s1 = hub.read_snapshot(sess, sess.game, status_flags=STATUS_FLAG_SUPERCRUISE, now_mono=1.0)
        assert s1 is not None
        self.assertEqual(s1.generation, 1)

        # Simulate entering a ring on a torn/unvalidated packet
        _install_ring_pool(
            sess,
            alloc,
            [[{'persist_id': (99, 1), 'pos': (0.0, 0.0, -300.0), 'radius_m': 40.0}]],
        )
        sess.validate_next_end = False
        torn = hub.read_snapshot(sess, sess.game, status_flags=0, now_mono=2.0)
        self.assertIsNone(torn)
        # Hub state and local cell anchors must remain untouched at generation 1 with zero bogus events
        self.assertEqual(hub.latest_snapshot(), s1)
        self.assertEqual(hub.status()['generation'], 1)
        self.assertEqual(hub.drain_events(), [])
        self.assertEqual(hub.local_reader._cell_anchors, {})

    def test_unvalidated_and_aborted_packets_roll_back_all_subreader_caches(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_resource_table(sess, alloc, {11385: 'platinum'})
        _install_ring_pool(
            sess,
            alloc,
            [[{
                'persist_id': (99, 1),
                'pos': (0.0, 0.0, -300.0),
                'radius_m': 40.0,
                'mats': (11385, 0, 0),
                'props': (0.4, 0.0, 0.0),
                'content': 0.2,
            }]],
        )
        meta_addrs: dict[str, int] = {}
        _install_macro_system(
            sess,
            alloc,
            targets=self._sample_targets(),
            system_meta={
                'system_address': 5364951042888,
                'name': 'WISE J004945',
                'star_pos': (133.35, 84.0, 23.2),
                'population': 114270707,
                'allegiance': '$faction_Federation;',
                'government': 'democracy',
                'economy': 'extraction',
            },
            out_meta_addrs=meta_addrs,
        )

        hub = UniverseHub()
        # Case A: packet finishes reading all sub-readers but fails final validation
        sess.validate_next_end = False
        self.assertIsNone(
            hub.read_snapshot(sess, sess.game, prospected_ids={(99, 1)}, status_flags=0, now_mono=1.0)
        )
        self.assertIsNone(hub.latest_snapshot())
        self.assertEqual(hub.status()['generation'], 0)
        self.assertEqual(hub.drain_events(), [])
        self.assertEqual(hub.local_reader._cell_anchors, {})
        self.assertEqual(hub.resource_table._cache, {})
        self.assertIsNone(hub.resource_table._table_key)
        self.assertEqual(hub.macro_reader._ssdc_meta_cache, {})
        self.assertIsNone(hub.macro_reader._lts_slot_cache)

        # Case B: mid-packet PacketAnchorChanged during macro SSDC read AFTER local decoded mineral string
        sess.abort_on_addrs.add(meta_addrs['name'])
        self.assertIsNone(
            hub.read_snapshot(sess, sess.game, prospected_ids={(99, 1)}, status_flags=0, now_mono=2.0)
        )
        self.assertIsNone(hub.latest_snapshot())
        self.assertEqual(hub.local_reader._cell_anchors, {})
        self.assertEqual(hub.resource_table._cache, {})
        self.assertIsNone(hub.resource_table._table_key)
        self.assertEqual(hub.macro_reader._ssdc_meta_cache, {})
        self.assertIsNone(hub.macro_reader._lts_slot_cache)

        # Case C: subsequent validated packet commits all three sub-reader caches cleanly
        sess.abort_on_addrs.clear()
        snap = hub.read_snapshot(sess, sess.game, prospected_ids={(99, 1)}, status_flags=0, now_mono=3.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(hub.resource_table._cache, {11385: 'platinum'})
        self.assertEqual(len(hub.macro_reader._ssdc_meta_cache), 1)
        self.assertIsNotNone(hub.macro_reader._lts_slot_cache)
        self.assertEqual(len(hub.local_reader._cell_anchors), 1)

    def test_ssdc_transient_string_read_failure_not_cached(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_empty_ring_pool(sess)
        meta_addrs: dict[str, int] = {}
        _install_macro_system(
            sess,
            alloc,
            targets=[
                {'id': 1, 'type': LT_TYPE_STAR, 'body_id': 0, 'system_address': 10477373803, 'name': 'Sol Primary'},
            ],
            system_meta={
                'system_address': 10477373803,
                'name': 'Sol',
                'star_pos': (0.0, 0.0, 0.0),
                'population': 22780871769,
                'allegiance': '$faction_Federation;',
                'government': 'democracy',
                'economy': 'high_tech',
            },
            out_meta_addrs=meta_addrs,
        )

        hub = UniverseHub()
        # Transient failure reading canonical name pointer -> falls back to primary star, must NOT cache empty name
        sess.fail_addrs.add(meta_addrs['name'])
        s1 = hub.read_snapshot(sess, sess.game, status_flags=STATUS_FLAG_SUPERCRUISE, now_mono=10.0)
        assert s1 is not None
        self.assertEqual(s1.macro.star_system, 'Sol Primary')
        self.assertEqual(hub.macro_reader._ssdc_meta_cache, {})

        # Transient failure reading allegiance pointer -> partial metadata must NOT be cached
        sess.fail_addrs.clear()
        sess.fail_addrs.add(meta_addrs['allegiance'])
        s2 = hub.read_snapshot(
            sess, sess.game, status_flags=STATUS_FLAG_SUPERCRUISE, force_macro=True, now_mono=11.0
        )
        assert s2 is not None
        self.assertEqual(s2.macro.star_system, 'Sol')
        self.assertEqual(s2.macro.allegiance, '')
        self.assertEqual(hub.macro_reader._ssdc_meta_cache, {})

        # Once all pointers succeed, complete metadata is decoded and cached
        sess.fail_addrs.clear()
        s3 = hub.read_snapshot(
            sess, sess.game, status_flags=STATUS_FLAG_SUPERCRUISE, force_macro=True, now_mono=12.0
        )
        assert s3 is not None
        self.assertEqual(s3.macro.star_system, 'Sol')
        self.assertEqual(s3.macro.allegiance, '$faction_Federation;')
        self.assertEqual(len(hub.macro_reader._ssdc_meta_cache), 1)

    def test_macro_command_budget_and_inspected_bucket_cap(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_empty_ring_pool(sess)
        # 300 skipped invalid entries (id=-1) followed by 300 valid USS signals (each reads lt + name + subtype)
        dense_targets: list[dict] = [
            {'id': -1, 'type': LT_TYPE_USS_SIGNAL, 'body_id': 0, 'name': f'Skip {i}'}
            for i in range(300)
        ]
        dense_targets.extend(
            {
                'id': 1000 + i,
                'type': LT_TYPE_USS_SIGNAL,
                'body_id': 0,
                'system_address': 5364951042888,
                'name': f'$USS_Signal_{i};',
                'subtype': '$USS_Type_Salvage;',
            }
            for i in range(300)
        )
        _install_macro_system(sess, alloc, targets=dense_targets, lts_cap=1024)

        hub = UniverseHub()
        snap = hub.read_snapshot(
            sess,
            sess.game,
            include_local=False,
            include_macro=True,
            status_flags=STATUS_FLAG_SUPERCRUISE,
            now_mono=1.0,
        )
        self.assertEqual(sess.last_begin_max_commands, 2048)
        self.assertIsNotNone(snap)
        assert snap is not None
        # Total inspected buckets capped at 512: 300 skipped + 212 decoded signals
        self.assertEqual(len(snap.macro.signals_and_sites), 212)
        self.assertLess(len(sess.read_addrs), 2048)

    def test_read_in_packet_staged_commit_and_discard(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_resource_table(sess, alloc, {11385: 'platinum'})
        _install_ring_pool(
            sess,
            alloc,
            [[{
                'persist_id': (55, 1),
                'pos': (0.0, 0.0, -350.0),
                'radius_m': 45.0,
                'mats': (11385, 0, 0),
                'props': (0.35, 0.0, 0.0),
                'content': 0.19,
            }]],
        )
        _install_macro_system(
            sess,
            alloc,
            targets=self._sample_targets(),
            system_meta={
                'system_address': 5364951042888,
                'name': 'WISE J004945',
                'star_pos': (133.35, 84.0, 23.2),
                'population': 114270707,
                'allegiance': '$faction_Federation;',
                'government': 'democracy',
                'economy': 'extraction',
            },
        )

        hub = UniverseHub()
        # Shared packet 1: read_in_packet(..., commit=False) followed by discard_staged() rolls everything back
        sess.begin(6000, 4000)
        staged = hub.read_in_packet(
            sess, sess.game, prospected_ids={(55, 1)}, status_flags=0, now_mono=5.0, commit=False
        )
        self.assertIsNotNone(staged)
        self.assertIsNone(hub.latest_snapshot())
        self.assertEqual(hub.status()['generation'], 0)
        self.assertEqual(hub.drain_events(), [])
        self.assertEqual(hub.local_reader._cell_anchors, {})
        hub.discard_staged()
        sess.discard()
        self.assertEqual(hub.resource_table._cache, {})
        self.assertEqual(hub.macro_reader._ssdc_meta_cache, {})
        self.assertIsNone(hub.macro_reader._lts_slot_cache)

        # Shared packet 2: calling read_in_packet(..., commit=False) again without prior discard auto-rolls back,
        # and commit_staged() promotes snapshot and all caches atomically after validation.
        sess.begin(6000, 4000)
        hub.read_in_packet(
            sess, sess.game, prospected_ids={(55, 1)}, status_flags=0, now_mono=6.0, commit=False
        )
        staged2 = hub.read_in_packet(
            sess, sess.game, prospected_ids={(55, 1)}, status_flags=0, now_mono=7.0, commit=False
        )
        sess.end()
        committed = hub.commit_staged()
        self.assertIsNotNone(committed)
        self.assertEqual(committed, staged2)
        self.assertEqual(hub.latest_snapshot(), committed)
        self.assertEqual(hub.status()['generation'], 1)
        self.assertEqual(hub.resource_table._cache, {11385: 'platinum'})
        self.assertEqual(len(hub.macro_reader._ssdc_meta_cache), 1)
        self.assertEqual(len(hub.local_reader._cell_anchors), 1)

    def test_local_only_ring_exit_clears_stale_planetary_ring_zone(self) -> None:
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_macro_system(sess, alloc, targets=self._sample_targets())
        _install_ring_pool(
            sess,
            alloc,
            [[{'persist_id': (77, 1), 'pos': (0.0, 0.0, -350.0), 'radius_m': 50.0}]],
        )

        hub = UniverseHub()
        s1 = hub.read_snapshot(sess, sess.game, now_mono=1.0)
        assert s1 is not None
        self.assertTrue(s1.local.in_planetary_ring)
        self.assertEqual(s1.macro.space_zone, 'planetary_ring')
        hub.drain_events()

        # Leave ring on a local-only tick with no status_flags or fsd_state hints
        _install_empty_ring_pool(sess)
        s2 = hub.read_snapshot(sess, sess.game, include_macro=False, include_local=True, now_mono=2.0)
        assert s2 is not None
        self.assertFalse(s2.local.in_planetary_ring)
        self.assertEqual(s2.macro.space_zone, 'unknown')
        ev_kinds = [e.kind for e in hub.drain_events()]
        self.assertEqual(ev_kinds, ['left_ring'])

    def test_small_power_of_two_capacities_cap_4_decode_cleanly(self) -> None:
        """Regression: bitset_bytes must stay 8 (not underflow to 0) when cap is 1, 2, or 4."""
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_empty_ring_pool(sess)
        small_targets = [
            {'id': 1, 'type': LT_TYPE_STAR, 'body_id': 0, 'system_address': 9001, 'name': 'Fresh Star'},
            {'id': 2, 'type': LT_TYPE_RING_OR_BELT, 'body_id': 3, 'system_address': 9001, 'name': 'Fresh Star 1 A Ring'},
        ]
        _install_macro_system(
            sess,
            alloc,
            targets=small_targets,
            system_meta={
                'system_address': 9001,
                'name': 'Fresh Star',
                'star_pos': (10.0, 20.0, 30.0),
                'population': 5000,
                'allegiance': '$faction_Independent;',
                'government': 'democracy',
                'economy': 'extraction',
            },
            lts_cap=4,
            ssdc_cap=4,
            ssdc_bucket=2,
        )
        hub = UniverseHub()
        snap = hub.read_snapshot(sess, sess.game, status_flags=STATUS_FLAG_SUPERCRUISE, now_mono=10.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.macro.star_system, 'Fresh Star')
        self.assertEqual(snap.macro.population, 5000)
        self.assertEqual(snap.macro.economy, 'extraction')
        self.assertEqual(len(snap.macro.bodies), 1)
        self.assertEqual([r.name for r in snap.macro.rings_and_belts], ['Fresh Star 1 A Ring'])

    def test_multistar_primary_fallback_selects_lowest_body_id(self) -> None:
        """When SSDC metadata is absent, primary star fallback picks lowest body_id regardless of bucket order."""
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_empty_ring_pool(sess)
        # Put secondary star (body_id=5) in bucket 0 BEFORE primary star (body_id=0) in bucket 1
        targets = [
            {'id': 101, 'type': LT_TYPE_STAR, 'body_id': 5, 'system_address': 77777, 'name': 'Binary Sys B'},
            {'id': 102, 'type': LT_TYPE_STAR, 'body_id': 0, 'system_address': 77777, 'name': 'Binary Sys A'},
            {'id': 103, 'type': LT_TYPE_STAR, 'body_id': 2, 'system_address': 77777, 'name': 'Binary Sys C'},
        ]
        _install_macro_system(sess, alloc, targets=targets, system_meta=None, lts_cap=8)

        hub = UniverseHub()
        snap = hub.read_snapshot(sess, sess.game, status_flags=STATUS_FLAG_SUPERCRUISE, now_mono=20.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.macro.star_system, 'Binary Sys A')
        self.assertEqual(snap.macro.system_address, 77777)

    def test_unknown_build_fails_closed_and_identity_change_invalidates(self) -> None:
        # Unknown build fails closed without opening a watch packet
        unknown_sess = _SyntheticUniverseSession(build_id='0' * 64)
        hub = UniverseHub()
        self.assertIsNone(hub.read_snapshot(unknown_sess, unknown_sess.game, now_mono=1.0))
        self.assertEqual(unknown_sess.begin_calls, 0)
        self.assertIsNone(hub.latest_snapshot())

        # Verified session followed by PID change auto-invalidates caches
        sess1 = _SyntheticUniverseSession(pid=1001)
        alloc = _HeapAllocator()
        _install_empty_ring_pool(sess1)
        _install_macro_system(sess1, alloc, targets=self._sample_targets())
        snap1 = hub.read_snapshot(sess1, sess1.game, now_mono=5.0)
        self.assertIsNotNone(snap1)

        # New process with unknown/empty memory -> invalidates old snapshot first
        sess2 = _SyntheticUniverseSession(pid=2002)
        self.assertIsNone(hub.read_snapshot(sess2, sess2.game, now_mono=6.0))
        self.assertIsNone(hub.latest_snapshot())

    def test_build_4502_recipe_parity_and_end_to_end_snapshot(self) -> None:
        """Verify 4.5.0.2 UniverseBuildRecipe matches bundled BuildProfile and decodes macro + local snapshots."""
        from native.core.build_profiles import load_build_profile, resolve_location_targeting_offsets

        recipe_4502 = KNOWN_UNIVERSE_RECIPES_BY_BUILD.get(BUILD_4502)
        self.assertIsNotNone(recipe_4502)
        assert recipe_4502 is not None

        profile = load_build_profile(BUILD_4502)
        self.assertIsNotNone(profile)
        assert profile is not None
        lts_entries = [e for e in profile.pools['ship_component'] if e.name == 'LocationTargetingSystem']
        self.assertEqual(len(lts_entries), 1)
        self.assertEqual(recipe_4502.lts_pool.pool_rva, lts_entries[0].pool_rva)
        self.assertEqual(recipe_4502.lts_pool.vtable_rva, lts_entries[0].vtable_rva)

        lts_off = resolve_location_targeting_offsets(BUILD_4502)
        self.assertIsNotNone(lts_off)
        assert lts_off is not None
        self.assertEqual(recipe_4502.lts_map_count_off, lts_off.map_count_off)
        self.assertEqual(recipe_4502.lts_map_cap_off, lts_off.map_cap_off)
        self.assertEqual(recipe_4502.lts_map_buf_off, lts_off.map_buf_off)

        # Full end-to-end UniverseHub read using the 4.5.0.2 recipe
        sess = _SyntheticUniverseSession(build_id=BUILD_4502)
        alloc = _HeapAllocator()
        _install_resource_table(sess, alloc, {11385: 'platinum', 28554: 'Alexandrite'}, recipe=recipe_4502)
        pid_pro = (0xCAFEBABE11112222, 1)
        pid_unp = (0xCAFEBABE33334444, 2)
        _install_ring_pool(
            sess,
            alloc,
            [[
                {
                    'persist_id': pid_pro,
                    'pos': (0.0, 0.0, -350.0),
                    'radius_m': 80.0,
                    'mats': (11385, 0, 0),
                    'props': (0.41, 0.0, 0.0),
                    'motherlode_id': 28554,
                    'content': 0.20,
                },
                {
                    'persist_id': pid_unp,
                    'pos': (0.0, 0.0, -500.0),
                    'radius_m': 60.0,
                    'mats': (11385, 0, 0),
                    'props': (0.50, 0.0, 0.0),
                    'content': 0.25,
                },
            ]],
            recipe=recipe_4502,
        )
        _install_macro_system(
            sess,
            alloc,
            targets=[
                {'id': 1, 'type': LT_TYPE_STAR, 'body_id': 0, 'system_address': 45024502, 'name': 'Omicron Capricorni B'},
                {'id': 2, 'type': LT_TYPE_RING_OR_BELT, 'body_id': 3, 'system_address': 45024502, 'name': 'Omicron Capricorni B B 1 A Ring'},
            ],
            system_meta={
                'system_address': 45024502,
                'name': 'Omicron Capricorni B',
                'star_pos': (50.0, -20.0, 80.0),
                'population': 123456,
                'allegiance': '$faction_Independent;',
                'government': 'corporate',
                'economy': 'extraction',
            },
            recipe=recipe_4502,
        )
        frame = ReferenceFrame(
            origin=(0.0, 0.0, 0.0),
            right=(1.0, 0.0, 0.0),
            up=(0.0, 1.0, 0.0),
            forward=(0.0, 0.0, -1.0),
        )
        hub = UniverseHub()
        snap = hub.read_snapshot(
            sess,
            sess.game,
            ship_entity_addr=PLAYER_SHIP_ENTITY,
            ref_frame=frame,
            prospected_ids={pid_pro},
            now_mono=100.0,
        )
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.macro.star_system, 'Omicron Capricorni B')
        self.assertEqual(snap.macro.population, 123456)
        self.assertEqual(snap.macro.space_zone, 'planetary_ring')
        self.assertTrue(snap.local.in_planetary_ring)
        by_pid = {a.persist_id: a for a in snap.local.asteroids}
        self.assertEqual([(m.name, m.proportion_pct) for m in by_pid[pid_pro].materials], [('platinum', 41.0)])
        self.assertEqual(by_pid[pid_pro].motherlode, 'Alexandrite')
        self.assertEqual(by_pid[pid_unp].materials, ())

    def test_zero_cross_hub_imports_in_universe_package(self) -> None:
        """Architectural guard: native/hubs/universe must never import other hubs or native.re."""
        universe_dir = Path(__file__).resolve().parents[1] / 'hubs' / 'universe'
        forbidden_prefixes = (
            'native.hubs.ship_state',
            'native.hubs.data_flow',
            'native.hubs.ui_root',
            'native.re',
        )
        for py_file in sorted(universe_dir.glob('*.py')):
            tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        for bad in forbidden_prefixes:
                            self.assertFalse(
                                alias.name.startswith(bad),
                                f'{py_file.name} must not import {alias.name}',
                            )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ''
                    for bad in forbidden_prefixes:
                        self.assertFalse(
                            mod.startswith(bad),
                            f'{py_file.name} must not import from {mod}',
                        )

    def test_pr1_round3_hardening_resource_table_budget_end_validation_and_ssdc_rollback(self) -> None:
        # 1. local_reader.resource_table is reused when resource_table is omitted
        custom_rt = ResourceStringTableReader()
        custom_local = LocalRingAsteroidReader(resource_table=custom_rt)
        hub_custom = UniverseHub(local_reader=custom_local)
        self.assertIs(hub_custom.resource_table, custom_rt)

        # 2. Dynamic max_commands budget: both=8192, local-only=6000, macro-only=2048
        sess = _SyntheticUniverseSession()
        alloc = _HeapAllocator()
        _install_empty_ring_pool(sess)
        _install_macro_system(sess, alloc, targets=self._sample_targets())
        hub = UniverseHub()
        hub.read_snapshot(sess, sess.game, include_local=True, include_macro=True, now_mono=1.0)
        self.assertEqual(sess.last_begin_max_commands, 8192)
        hub.read_snapshot(sess, sess.game, include_local=True, include_macro=False, now_mono=2.0)
        self.assertEqual(sess.last_begin_max_commands, 6000)
        hub.read_snapshot(sess, sess.game, include_local=False, include_macro=True, force_macro=True, now_mono=3.0)
        self.assertEqual(sess.last_begin_max_commands, 2048)

        # 3. Fail closed when end_retry() omits 'validated' or returns None
        hub_fc = UniverseHub()
        orig_end = sess.end_retry
        sess.end_retry = lambda: (setattr(sess, 'packet_id', None) or {})  # type: ignore[assignment]
        self.assertIsNone(hub_fc.read_snapshot(sess, sess.game, now_mono=10.0))
        self.assertIsNone(hub_fc.latest_snapshot())
        sess.end_retry = lambda: (setattr(sess, 'packet_id', None) or None)  # type: ignore[assignment]
        self.assertIsNone(hub_fc.read_snapshot(sess, sess.game, now_mono=11.0))
        self.assertIsNone(hub_fc.latest_snapshot())
        sess.end_retry = orig_end

        # 4. MacroSystemReader SSDC registry slot cache rolls back on unvalidated packet
        hub_rb = UniverseHub()
        self.assertEqual(hub_rb.macro_reader._ssdc_registries, {})
        sess.validate_next_end = False
        self.assertIsNone(hub_rb.read_snapshot(sess, sess.game, now_mono=20.0))
        self.assertEqual(hub_rb.macro_reader._ssdc_registries, {})
        self.assertIsNone(hub_rb.macro_reader._lts_slot_cache)
        self.assertEqual(hub_rb.macro_reader._ssdc_meta_cache, {})

    def test_universe_hub_delegates_and_invalidates_fss(self) -> None:
        from unittest import mock

        hub = UniverseHub()
        old_signals = hub.fss_signals
        fake_snap = object()
        fake_text = object()
        with mock.patch('native.hubs.universe.hub.read_fss_state', return_value=fake_snap) as rfs, \
                mock.patch.object(hub.fss_screen, 'read_text', return_value=fake_text) as rt, \
                mock.patch.object(hub.fss_screen, 'invalidate') as inv:
            self.assertEqual(hub.read_fss(object(), with_text=False), (fake_snap, None))
            rt.assert_not_called()
            self.assertEqual(hub.read_fss(object(), with_text=True), (fake_snap, fake_text))
            self.assertEqual(rfs.call_count, 2)
            rt.assert_called_once()
            hub.invalidate()
            inv.assert_called_once()
            self.assertIsNot(hub.fss_signals, old_signals)

    def test_local_ring_walk_list_matches_serial_with_and_without_prospected(self) -> None:
        pid_unp = (0x1010101010101010, 1)
        pid_pro = (0x2020202020202020, 2)
        cells = [[
            {
                'persist_id': pid_unp,
                'pos': (0.0, 0.0, -350.0),
                'scale': 1.4,
                'radius_m': 80.0,
                'mats': (11385, 0, 0),
                'props': (0.30, 0.0, 0.0),
                'motherlode_id': 28554,
                'content': 0.25,
            },
            {
                'persist_id': pid_pro,
                'pos': (20.0, 0.0, -500.0),
                'scale': 1.6,
                'radius_m': 90.0,
                'mats': (11385, 11396, 0),
                'props': (0.40, 0.20, 0.0),
                'motherlode_id': 28554,
                'content': 0.19,
            },
        ]]
        frame = ReferenceFrame((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, -1.0))

        def _make_sess(*, with_walk_list: bool):
            sess = _SyntheticUniverseSession()
            alloc = _HeapAllocator()
            _install_resource_table(sess, alloc, {11385: 'platinum', 11396: 'osmium', 28554: 'Alexandrite'})
            _install_ring_pool(sess, alloc, cells)
            sess.supports_walk_list = with_walk_list
            sess.walk_calls = []

            def _walk_list(**kw):
                sess.walk_calls.append(kw)
                cur = kw['head_addr']
                sentinel = kw['sentinel']
                next_off = kw['next_off']
                n_sz = kw['node_read_size']
                ext = kw.get('extract_ranges') or ()
                nodes = []
                while cur != sentinel and len(nodes) < kw['max_nodes']:
                    raw_full = sess._read_heap(cur, n_sz)
                    nxt = struct.unpack_from('<Q', raw_full, next_off)[0]
                    blob = b''.join(raw_full[off:off + sz] for off, sz in ext) if ext else raw_full
                    nodes.append({'addr': cur, 'owner_slot': cur, 'next': nxt, 'bytes': blob})
                    cur = nxt
                return {'visited_count': len(nodes), 'emitted_count': len(nodes),
                        'stop_reason': 'sentinel' if cur == sentinel else 'max_nodes',
                        'truncated': False, 'nodes': tuple(nodes)}

            if with_walk_list:
                sess.walk_list = _walk_list
            return sess

        for prospected in (frozenset(), frozenset({pid_pro})):
            s_ser = _make_sess(with_walk_list=False)
            s_wl = _make_sess(with_walk_list=True)
            r_ser = LocalRingAsteroidReader()
            r_wl = LocalRingAsteroidReader()
            s_ser.begin(2000, 2000)
            v_ser = r_ser.read_in_packet(s_ser, mb=MOD_BASE, recipe=RECIPE, ref_frame=frame, prospected_ids=prospected)
            s_ser.end()
            s_wl.begin(2000, 2000)
            v_wl = r_wl.read_in_packet(s_wl, mb=MOD_BASE, recipe=RECIPE, ref_frame=frame, prospected_ids=prospected)
            s_wl.end()
            self.assertEqual(v_wl, v_ser)
            self.assertEqual(len(s_wl.walk_calls), 1)
            expected_ranges = 10 if prospected else 6
            self.assertEqual(len(s_wl.walk_calls[0]['extract_ranges']), expected_ranges)
            self.assertLess(len(s_wl.read_addrs), len(s_ser.read_addrs))


if __name__ == '__main__':
    unittest.main()
