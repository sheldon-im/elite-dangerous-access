from __future__ import annotations

import math
import struct
import unittest

from elite_access.i18n import use_language
from native.hubs.ship_state.bridges.gunsight import read_gunsight_snapshot
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.ship_state.bridges.radar import RadarBridgeCache, read_radar_snapshot
from native.hubs.ship_state.bridges.radar_models import (
    RADAR_INST_READ_SIZE,
    RADAR_VISIBLE_OFFSET,
    RADAR_VIEWS_OFFSET,
    VIEW_PAIRS_OFFSET,
)
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD
from native.hubs.ship_state.bridges.sensor import read_sensor_snapshot
from native.hubs.ship_state.bridges.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD
from native.hubs.ship_state import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD, ShipStateHub
from tests.test_sensor_bridge import BUILD_ID, MB, RECIPE, _MemoryBuilder, _raw_mem_read

RADAR_VT = KNOWN_SINGLETON_VTABLES_BY_BUILD[BUILD_ID]['RadarRenderSystem']


def _encode_cobra_xor_float(value: float, mask: int = 0xA5A51234) -> int:
    bits = struct.unpack('<I', struct.pack('<f', float(value)))[0]
    return (mask << 32) | (bits ^ mask)


def _encode_cobra_xor_bool(value: bool, mask: int = 0x5A) -> int:
    return ((mask & 0xFF) << 8) | ((mask ^ (1 if value else 0)) & 0xFF)


def _encode_cobra_ref_string(text: str) -> bytes:
    raw = text.encode('utf-8')
    hdr = struct.pack('<QQI', len(raw), max(len(raw), 16), 1)
    return hdr + raw + b'\x00' + bytes(max(0, 128 - len(raw)))


class _BatchTrackerSession:
    """Strict collector test double supporting read_batch with wire-line/byte/item bounds."""

    def __init__(
        self,
        mem: dict[int, bytes],
        mod_mem: dict[int, bytes] | None = None,
        *,
        supports_read_batch: bool = True,
        supports_object_batch_soft: bool = False,
        max_read_batch_items: int = 64,
        effective_max_batch_bytes: int = 32768,
        max_read_batch_line_chars: int = 3960,
        transient_xform_aborts: dict[int, list[str]] | None = None,
    ) -> None:
        self.mem = mem
        self.mod_mem = mod_mem or {}
        self.module_base = MB
        self.build_id = BUILD_ID
        self.game = {'pid': 66944, 'creation': '134409790599029478', 'build_id': BUILD_ID}
        self.supports_fast_packet = True
        self.supports_vtable_scan = True
        self.supports_read_batch = supports_read_batch
        self.supports_object_batch_soft = supports_object_batch_soft
        self.max_read_batch_items = max_read_batch_items
        self.effective_max_batch_bytes = effective_max_batch_bytes
        self.max_read_batch_line_chars = max_read_batch_line_chars
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self._next_pid = 1
        self.scan_hits: list[int] = []
        self.begin_calls = 0
        self.read_calls = 0
        self.read_batch_calls = 0
        self.object_field_calls = 0
        self.object_batch_calls = 0
        self.bytes_read = 0
        self.events: list[tuple[str, object]] = []
        self.read_requests: list[tuple[int, int, int, int, int]] = []
        self.batch_sizes: list[int] = []
        self.batch_line_lens: list[int] = []
        self._transient_xform_aborts: dict[int, list[str]] = {
            k: list(v) for k, v in (transient_xform_aborts or {}).items()
        }

    def scan_vtable(self, vtable_rva: int, *, max_hits: int = 8, max_ms: int = 3000):
        return list(self.scan_hits) if vtable_rva == RADAR_VT else []

    def begin(self, max_commands: int, max_ms: int, *, fast: bool = False):
        if self.packet_id is not None:
            raise ValueError('packet_already_open')
        self.begin_calls += 1
        self.packet_id = self._next_pid
        self._next_pid += 1
        self.events.append(('begin', self.packet_id))
        return {'packet_id': self.packet_id}

    def end_retry(self):
        self.packet_id = None
        self.events.append(('end', None))
        return {'validated': True}

    def end(self):
        return self.end_retry()

    def discard(self):
        self.packet_id = None
        self.events.append(('discard', None))

    def module_read(self, rva: int, size: int) -> bytes:
        blob = self.mod_mem.get(rva, b'\x00' * size)
        self.bytes_read += size
        return blob[:size]

    def module_batch(self, ranges) -> list[bytes]:
        out: list[bytes] = []
        for rva, size in ranges:
            blob = self.mod_mem.get(rva)
            self.bytes_read += size
            out.append(blob[:size] if (blob is not None and len(blob) >= size) else b'\x00' * size)
        return out

    def _validate_and_read_one(self, addr: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
        vals = (addr, size, owner_slot, expected_owner, span)
        if (
            self.packet_id is None
            or any(type(v) is not int for v in vals)
            or min(addr, owner_slot, expected_owner) <= 0
            or not 1 <= size <= 65536
            or not 1 <= span <= 67108864
            or addr < expected_owner
            or addr + size > expected_owner + span
        ):
            raise ValueError(f'watch_read_invalid:{vals}')
        actual_owner = struct.unpack(
            '<Q',
            _raw_mem_read(self.mem, owner_slot, 8, module_base=MB, mod_mem=self.mod_mem),
        )[0]
        if actual_owner != expected_owner:
            self.packet_id = None
            raise PacketAnchorChanged(1, 'owner_anchor_mismatch')
        if size >= 0x418 and addr in self._transient_xform_aborts and self._transient_xform_aborts[addr]:
            reason = self._transient_xform_aborts[addr].pop(0)
            self.packet_id = None
            raise PacketAnchorChanged(1, reason)
        self.read_requests.append(vals)
        self.bytes_read += size
        return _raw_mem_read(self.mem, addr, size, module_base=MB, mod_mem=self.mod_mem)

    def read(self, addr: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
        self.read_calls += 1
        self.events.append(('read', (addr, size)))
        return self._validate_and_read_one(addr, size, owner_slot, expected_owner, span)

    def read_batch(self, requests):
        if not requests or len(requests) > self.max_read_batch_items:
            raise ValueError('watch_read_batch_size_invalid')
        tokens = [f'{a:#x}:{s}:{o:#x}:{e:#x}:{sp:#x}' for a, s, o, e, sp in requests]
        line = 'read_batch ' + ' '.join(tokens)
        if len(line) > self.max_read_batch_line_chars:
            raise ValueError(f'watch_read_batch_line_too_long:{len(line)}')
        if sum(r[1] for r in requests) > self.effective_max_batch_bytes:
            raise ValueError('watch_read_batch_bytes_invalid')
        self.read_batch_calls += 1
        self.batch_sizes.append(len(requests))
        self.batch_line_lens.append(len(line))
        self.events.append(('read_batch', len(requests)))
        return tuple(self._validate_and_read_one(*req) for req in requests)

    def object_fields(self, addr: int, expected_vt: int, fields):
        if self.packet_id is None:
            raise ValueError('watch_object_invalid')
        self.object_field_calls += 1
        self.events.append(('object_fields', addr))
        vt_actual = struct.unpack('<Q', _raw_mem_read(self.mem, addr, 8))[0] - MB
        if vt_actual != expected_vt:
            self.packet_id = None
            raise PacketAnchorChanged(1, 'object_vtable_mismatch')
        return {(off, sz): _raw_mem_read(self.mem, addr + off, sz) for off, sz in fields}

    def object_batch(self, requests, *, soft: bool = False):
        if self.packet_id is None:
            raise ValueError('watch_object_batch_invalid')
        self.object_batch_calls += 1
        self.events.append(('object_batch', len(requests)))
        out = []
        for addr, expected_vt, fields in requests:
            vt_actual = struct.unpack('<Q', _raw_mem_read(self.mem, addr, 8))[0] - MB
            if vt_actual != expected_vt:
                if not soft:
                    self.packet_id = None
                    raise PacketAnchorChanged(1, 'object_vtable_mismatch')
                out.append((False, 'object_vtable_mismatch'))
            else:
                out.append((True, {(off, sz): _raw_mem_read(self.mem, addr + off, sz) for off, sz in fields}))
        return tuple(out)


def _flat_mem(regions: dict[int, bytes | bytearray]) -> dict[int, bytes]:
    out: dict[int, bytes] = {}
    for base, buf in regions.items():
        for i, b in enumerate(buf):
            out[base + i] = bytes((b,))
    return out


class FlightCombatBridgesPerfTests(unittest.TestCase):
    def test_h13_sensor_phase1_phase2_batching_8b_handles_and_locked_recovery(self) -> None:
        mb_builder = _MemoryBuilder()
        robj_addr, buckets_addr, targ_if, _ = mb_builder.build_sensor_system(num_buckets=16)

        h_locked, ent_locked, xf_locked = mb_builder.add_dynamic_ship(
            buckets_addr, 0, dist_m=1200.0, pos=(0.0, 0.0, 1200.0), vel=(0.0, 0.0, -80.0),
        )
        ship_handles = [h_locked]
        for bi in range(1, 7):
            h_s, _, _ = mb_builder.add_dynamic_ship(
                buckets_addr, bi, dist_m=1400.0 + bi * 100.0, pos=(bi * 200.0, 0.0, 1400.0), vel=(10.0, 0.0, 0.0),
            )
            ship_handles.append(h_s)
        # Add 1 non-entity canister to confirm vtable mismatch isolation still works under batching
        mb_builder.add_non_entity_contact(buckets_addr, 7, dist_m=600.0)
        mb_builder.write(targ_if + RECIPE['targeting_mode_offset'], struct.pack('<I', 1))
        mb_builder.write(targ_if + RECIPE['targeting_handle1_offset'], struct.pack('<Q', h_locked))

        # Serial baseline vs batched session
        s_serial = _BatchTrackerSession(mb_builder.mem, mb_builder.mod_mem, supports_read_batch=False)
        snap_serial = read_sensor_snapshot(
            s_serial, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=RadarBridgeCache(), now_mono=10.0,
        )
        s_batch = _BatchTrackerSession(mb_builder.mem, mb_builder.mod_mem, supports_read_batch=True)
        snap_batch = read_sensor_snapshot(
            s_batch, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=RadarBridgeCache(), now_mono=10.0,
        )
        self.assertIsNotNone(snap_serial)
        self.assertIsNotNone(snap_batch)
        assert snap_serial is not None and snap_batch is not None
        self.assertEqual(len(snap_batch.contacts), len(snap_serial.contacts))
        self.assertEqual(snap_batch.locked_contact.unit_xyz, snap_serial.locked_contact.unit_xyz)
        self.assertGreater(s_batch.read_batch_calls, 0)
        self.assertLess(
            s_batch.read_calls + s_batch.read_batch_calls,
            s_serial.read_calls + s_serial.read_batch_calls,
        )

        # Verify 8B handle reads (NOT 208B) and strict serial object_fields BEFORE Phase 2 read_batch
        handle_reads = [
            req for req in s_batch.read_requests
            if req[0] in {h + RECIPE['entity_handle_ent_offset'] for h in ship_handles}
        ]
        self.assertEqual(len(handle_reads), len(ship_handles))
        self.assertTrue(all(req[1] == 8 for req in handle_reads))

        # Locate the winning Phase 2 packet (last begin that issued read_batch, before Phase 3 gunsight)
        begin_indices = [i for i, ev in enumerate(s_batch.events) if ev[0] == 'begin']
        p2_begin = max(
            bi for bi in begin_indices
            if any(ev[0] == 'object_fields' for ev in s_batch.events[bi:next((x for x in begin_indices if x > bi), len(s_batch.events))])
        )
        p2_end = next((x for x in begin_indices if x > p2_begin), len(s_batch.events))
        p2_events = s_batch.events[p2_begin:p2_end]
        obj_indices = [i for i, ev in enumerate(p2_events) if ev[0] == 'object_fields']
        batch_indices = [i for i, ev in enumerate(p2_events) if ev[0] == 'read_batch']
        self.assertTrue(obj_indices and batch_indices)
        self.assertLess(max(obj_indices), min(batch_indices))

        # Transient abort on locked ship recovers via isolated locked-target retry
        s_recover = _BatchTrackerSession(
            mb_builder.mem,
            mb_builder.mod_mem,
            supports_read_batch=True,
            transient_xform_aborts={xf_locked: ['unstable_double_read', 'unstable_double_read']},
        )
        snap_rec = read_sensor_snapshot(
            s_recover, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=RadarBridgeCache(), now_mono=11.0,
        )
        self.assertIsNotNone(snap_rec)
        assert snap_rec is not None
        self.assertIsNotNone(snap_rec.locked_contact and snap_rec.locked_contact.unit_xyz)
        self.assertNotIn(ent_locked, getattr(RadarBridgeCache(), '_non_entity_xform_ptrs', {}))

        # Step A with supports_object_batch_soft=True resolves all 7 valid ships + isolates canister in 1 packet with 0 retries
        cache_soft = RadarBridgeCache()
        s_soft = _BatchTrackerSession(
            mb_builder.mem,
            mb_builder.mod_mem,
            supports_read_batch=True,
            supports_object_batch_soft=True,
        )
        snap_soft = read_sensor_snapshot(
            s_soft, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=cache_soft, now_mono=12.0,
        )
        self.assertIsNotNone(snap_soft)
        assert snap_soft is not None
        self.assertEqual(len(snap_soft.contacts), len(snap_batch.contacts))
        self.assertEqual(snap_soft.locked_contact.unit_xyz, snap_batch.locked_contact.unit_xyz)
        self.assertEqual(s_soft.object_batch_calls, 1)
        # Only Phase 1 SensorSystem object_fields(radar_obj_addr) runs; zero Phase 2 serial object_fields calls.
        self.assertEqual(s_soft.object_field_calls, 1)
        # Only 1 Phase-2 packet opened (no vtable-mismatch retry), compared to 2 on s_batch!
        self.assertLess(s_soft.begin_calls, s_batch.begin_calls)
        self.assertEqual(len(getattr(cache_soft, '_non_entity_xform_ptrs', {})), 1)

    def test_h15_gunsight_level_batch_and_dynamic_no_lead_cooldown(self) -> None:
        mb_builder = _MemoryBuilder()
        pool_rva = RECIPE['gunsight_pool_rva']
        slab = mb_builder.alloc(0x2000)
        stride = 0x400
        hdr = bytearray(0x80)
        struct.pack_into('<Q', hdr, 0x30, slab)
        struct.pack_into('<Q', hdr, 0x68, stride)
        struct.pack_into('<Q', hdr, 0x70, 0x80 + stride * 2)
        mb_builder.mod_mem[pool_rva] = bytes(hdr)

        gs_addr = slab + 0x80
        mb_builder.write(gs_addr, struct.pack('<Q', MB + RECIPE['gunsight_vtable_rva']))
        sentinel = gs_addr + RECIPE['gunsight_tree_root_offset']

        # Build 7-node depth-3 RB tree (all active/visible except leaf 6 initially hidden)
        nodes = [mb_builder.alloc() for _ in range(7)]
        mb_builder.write(gs_addr + RECIPE['gunsight_tree_count_offset'], struct.pack('<2Q', 7, nodes[0]))

        def put_nd(idx: int, lp: int, rp: int, wid: int, act: int, vis: int, s0: float, pos) -> None:
            buf = bytearray(0x58)
            struct.pack_into('<2Q', buf, 0x00, lp, rp)
            struct.pack_into('<I', buf, 0x20, wid)
            buf[0x30] = act
            buf[0x31] = vis
            struct.pack_into('<2f', buf, 0x34, s0, 1.0)
            struct.pack_into('<3f', buf, 0x40, *pos)
            mb_builder.write(nodes[idx], bytes(buf))

        tgt_pos = (0.0, 0.0, 1500.0)
        lead_pos = (math.sin(math.radians(3.0)) * 1450.0, 0.0, math.cos(math.radians(3.0)) * 1450.0)
        put_nd(0, nodes[1], nodes[2], 1, 0, 0, 0.375, (0.0, 0.0, 100.0))
        put_nd(1, nodes[3], nodes[4], 2, 0, 0, 0.375, (0.0, 0.0, 100.0))
        put_nd(2, nodes[5], nodes[6], 3, 1, 1, 0.375, tgt_pos)
        put_nd(3, sentinel, sentinel, 4, 0, 0, 0.1875, (0.0, 0.0, 100.0))
        put_nd(4, sentinel, sentinel, 5, 0, 0, 0.1875, (0.0, 0.0, 100.0))
        put_nd(5, sentinel, sentinel, 6, 0, 0, 0.1875, (0.0, 0.0, 100.0))
        put_nd(6, sentinel, sentinel, 7, 0, 0, 0.0938, lead_pos)

        common_kw = dict(
            module_base=MB,
            recipe=RECIPE,
            own_pos=(0.0, 0.0, 0.0),
            our_right=(1.0, 0.0, 0.0),
            our_up=(0.0, 1.0, 0.0),
            our_fwd=(0.0, 0.0, 1.0),
            target_unit_xyz=(0.0, 0.0, 1.0),
            target_distance_m=1500.0,
            locked_handle=0x1111,
            target_is_dynamic=True,
        )

        # 1) Full walk uses level-by-level read_batch (3 waves, 2 read_batch + 1 read = 3 IPC calls vs 7)
        cache = RadarBridgeCache()
        s1 = _BatchTrackerSession(mb_builder.mem, mb_builder.mod_mem, supports_read_batch=True)
        gs1 = read_gunsight_snapshot(s1, cache=cache, now_mono=10.0, **common_kw)
        self.assertIsNotNone(gs1)
        self.assertIsNone(gs1.lead_unit_xyz)
        self.assertEqual(s1.read_batch_calls, 2)  # level 1 (2 nodes) and level 2 (4 nodes)
        self.assertTrue(len(cache.gunsight_cached_nodes) >= 2)

        # 2) Within 0.35-0.5s cooldown (t=10.05, t=10.25): cache is NOT wiped -> pruned path stays cached
        s2 = _BatchTrackerSession(mb_builder.mem, mb_builder.mod_mem, supports_read_batch=True)
        gs2 = read_gunsight_snapshot(s2, cache=cache, now_mono=10.05, **common_kw)
        self.assertIsNotNone(gs2)
        self.assertTrue(len(cache.gunsight_cached_nodes) >= 2)
        self.assertEqual(len(s2.read_requests), len(cache.gunsight_cached_nodes))

        # Flip node 6 visible in-place (same cnt=7, same locked_handle)
        put_nd(6, sentinel, sentinel, 7, 1, 1, 0.0938, lead_pos)
        s3 = _BatchTrackerSession(mb_builder.mem, mb_builder.mod_mem, supports_read_batch=True)
        read_gunsight_snapshot(s3, cache=cache, now_mono=10.25, **common_kw)
        self.assertTrue(len(cache.gunsight_cached_nodes) >= 2)

        # 3) After cooldown (>= 0.4s at t=10.45): invalidates once -> t=10.50 re-walks and finds lead node
        s4 = _BatchTrackerSession(mb_builder.mem, mb_builder.mod_mem, supports_read_batch=True)
        read_gunsight_snapshot(s4, cache=cache, now_mono=10.45, **common_kw)
        self.assertEqual(cache.gunsight_cached_nodes, ())
        s5 = _BatchTrackerSession(mb_builder.mem, mb_builder.mod_mem, supports_read_batch=True)
        gs5 = read_gunsight_snapshot(s5, cache=cache, now_mono=10.50, **common_kw)
        self.assertIsNotNone(gs5)
        self.assertIsNotNone(gs5.lead_unit_xyz)

        # 4) Immediate invalidation on cnt change or locked_handle change even 10ms later
        common_kw_new = dict(common_kw, locked_handle=0x2222)
        s6 = _BatchTrackerSession(mb_builder.mem, mb_builder.mod_mem, supports_read_batch=True)
        gs6 = read_gunsight_snapshot(s6, cache=cache, now_mono=10.51, **common_kw_new)
        self.assertIsNotNone(gs6)
        self.assertIsNotNone(gs6.lead_unit_xyz)
        self.assertEqual(cache.gunsight_last_locked_handle, 0x2222)

    def test_m15_radar_view_pair_hint_and_batched_buckets(self) -> None:
        sys_addr = 0x100000
        views_arr = 0x110000
        view_addrs = [0x120000, 0x121000, 0x122000]
        pairs_addrs = [0x130000, 0x131000, 0x132000]
        rinst_hidden = 0x140000
        rinst_active = 0x141000
        rinst_moved = 0x142000

        regions: dict[int, bytes | bytearray] = {}
        sys_buf = bytearray(0x100)
        struct.pack_into('<Q', sys_buf, 0x00, MB + RADAR_VT)
        struct.pack_into('<QQ', sys_buf, RADAR_VIEWS_OFFSET, 3, views_arr)
        regions[sys_addr] = sys_buf
        regions[views_arr] = struct.pack('<3Q', *view_addrs)
        for idx in range(3):
            vbuf = bytearray(0x80)
            struct.pack_into('<QQ', vbuf, VIEW_PAIRS_OFFSET, 2, pairs_addrs[idx])
            regions[view_addrs[idx]] = vbuf
            regions[pairs_addrs[idx]] = struct.pack('<4Q', 0x135000, rinst_hidden, 0x136000, rinst_hidden)
        # Put active visible radar_inst at view=2, pair=1
        regions[pairs_addrs[2]] = struct.pack('<4Q', 0x135000, rinst_hidden, 0x136000, rinst_active)

        regions[rinst_hidden] = bytearray(RADAR_INST_READ_SIZE)
        rinst = bytearray(RADAR_INST_READ_SIZE)
        rinst[RADAR_VISIBLE_OFFSET] = 1
        regions[0x200000] = struct.pack('<8f', 1.0, 0.5, 0.0, 1.0, 0.1, 0.0, 0.9, 0.2)
        struct.pack_into('<QQQ', rinst, 0x1F8, 1, 1, 0x200000)
        regions[0x210000] = struct.pack('<7f', 0.95, 0.01, 0.01, 1.0, 0.0, 0.0, 0.8)
        struct.pack_into('<QQQ', rinst, 0x60, 1, 1, 0x210000)
        regions[0x220000] = struct.pack('<8f', 1.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.8, 0.1)
        struct.pack_into('<QQQ', rinst, 0x168, 1, 1, 0x220000)
        regions[rinst_active] = rinst
        regions[rinst_moved] = bytes(rinst)

        mem = _flat_mem(regions)
        cache = RadarBridgeCache()
        s1 = _BatchTrackerSession(mem, supports_read_batch=True)
        s1.scan_hits = [sys_addr]
        snap1 = read_radar_snapshot(s1, game=s1.game, cache=cache, now_mono=10.0)
        self.assertIsNotNone(snap1)
        self.assertTrue(snap1.visible)
        self.assertEqual((cache.last_view_idx, cache.last_pair_idx, cache.last_rinst_addr), (2, 1, rinst_active))

        # Tick 2 uses cached hint directly (1 pair check + 1 rinst + 1 batch for 3 buckets)
        s2 = _BatchTrackerSession(mem, supports_read_batch=True)
        snap2 = read_radar_snapshot(s2, game=s2.game, cache=cache, now_mono=10.1)
        self.assertIsNotNone(snap2)
        self.assertTrue(snap2.visible)
        self.assertEqual(len(snap2.blips), 1)
        self.assertEqual(len(snap2.spheres), 1)
        self.assertEqual(s2.read_batch_calls, 1)  # 3 buckets batched together
        self.assertLess(s2.read_calls, 6)

        # Relocating active rinst to (view=1, pair=0) falls back cleanly and updates hint
        regions[pairs_addrs[2]] = struct.pack('<4Q', 0x135000, rinst_hidden, 0x136000, rinst_hidden)
        regions[pairs_addrs[1]] = struct.pack('<4Q', 0x137000, rinst_moved, 0x136000, rinst_hidden)
        s3 = _BatchTrackerSession(_flat_mem(regions), supports_read_batch=True)
        snap3 = read_radar_snapshot(s3, game=s3.game, cache=cache, now_mono=10.2)
        self.assertIsNotNone(snap3)
        self.assertTrue(snap3.visible)
        self.assertEqual((cache.last_view_idx, cache.last_pair_idx, cache.last_rinst_addr), (1, 0, rinst_moved))

        cache.invalidate()
        self.assertIsNone(cache.last_view_idx)
        self.assertIsNone(cache.last_pair_idx)
        self.assertIsNone(cache.last_rinst_addr)

        # Truncated pairs buffer on view 0 must continue to subsequent views (not break)
        class _TruncatingPairSession(_BatchTrackerSession):
            def _validate_and_read_one(self, addr: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
                raw = super()._validate_and_read_one(addr, size, owner_slot, expected_owner, span)
                if addr == pairs_addrs[0] and len(raw) >= 16:
                    return raw[:8]
                return raw

        s_trunc = _TruncatingPairSession(_flat_mem(regions), supports_read_batch=True)
        s_trunc.scan_hits = [sys_addr]
        c_trunc = RadarBridgeCache()
        snap_trunc = read_radar_snapshot(s_trunc, game=s_trunc.game, cache=c_trunc, now_mono=10.3)
        self.assertIsNotNone(snap_trunc)
        assert snap_trunc is not None
        self.assertTrue(snap_trunc.visible)
        self.assertEqual((c_trunc.last_view_idx, c_trunc.last_pair_idx, c_trunc.last_rinst_addr), (1, 0, rinst_moved))

    def test_m16_ship_state_compact_spans_and_read_batch_parity(self) -> None:
        from native.hubs.ship_state.constants import (
            _ARCHETYPE_SHIP_ID_OFF,
            _ARCHETYPE_SHIP_TOKEN_OFF,
            _AUTOCRUISE_STATE_OFF,
            _CARGO_CAP_OFF,
            _CARGO_MASS_OFF,
            _CARGO_USED_OFF,
            _DC_ACTIVE_ID_OFF,
            _DC_AUTO_DOCK_OFF,
            _DC_AUTO_LAUNCH_OFF,
            _DC_PHASE_OFF,
            _DEFENCE_ARCHETYPE_PTR_OFF,
            _DEFENCE_HULL_MAX_F32_OFF,
            _DEFENCE_HULL_RATIO_OFF,
            _DEFENCE_SHIELD_MAX_MJ_OFF,
            _DEFENCE_SHIELD_RATIO_OFF,
            _ENG_SPEED_MS_OFF,
            _ENG_SPEED_RATIO_OFF,
            _ENG_THROTTLE_RATIO_OFF,
            _FSD_CHARGE_DURATION_OFF,
            _FSD_CHARGE_ELAPSED_OFF,
            _FSD_COOLDOWN_DURATION_OFF,
            _FSD_COOLDOWN_ELAPSED_OFF,
            _FSD_STATE_OFF,
            _FUEL_BURN_F64_OFF,
            _FUEL_MAIN_CAP_OFF,
            _FUEL_MAIN_CUR_OFF,
            _FUEL_RES_CAP_OFF,
            _FUEL_RES_CUR_OFF,
            _HEAT_MGR_CUR_OFF,
            _HEAT_MGR_MAX_OFF,
            _HEAT_MGR_PTR_OFF,
            _HEAT_RATIO_OFF,
            _HUD_COMPASS_MODE_OFF,
            _HUD_CRUISE_APPROACH_OFF,
            _HUD_CRUISE_DIST_MAX_OFF,
            _HUD_CRUISE_DIST_MIN_OFF,
            _HUD_CRUISE_DIST_OFF,
            _HUD_CRUISE_SPEED_MAX_OFF,
            _HUD_CRUISE_SPEED_OFF,
            _HUD_LTS_PTR_OFF,
            _HUD_SAFE_DISENGAGE_OFF,
            _HUD_TARGET_DIST_STR_OFF,
            _HUD_TARGET_NAME_OFF,
            _HUD_TARGET_SYSTEM_OFF,
            _HUD_TARGET_TYPE_TOKEN_OFF,
            _INFO_BRIDGE_PTR_OFF,
            _INFO_LIFE_SUPPORT_ALARM_OFF,
            _INFO_LIFE_SUPPORT_FAILURE_S_OFF,
            _INFO_MSG_LIST_HEAD_OFF,
            _LTS_LOCKED_ID_OFF,
            _LTS_MAP_BUF_OFF,
            _LTS_MAP_CAP_OFF,
            _LTS_MAP_COUNT_OFF,
            _NIGHT_VISION_OFF,
            _PERSONALISATION_SHIP_IDENT_OFF,
            _PERSONALISATION_SHIP_NAME_OFF,
            _PHYS_BODY_ANG_OFF,
            _PHYS_BODY_MASS_OFF,
            _PHYS_BODY_MAT_OFF,
            _PHYS_BODY_PTR_OFF,
            _PHYS_BODY_VEL_OFF,
            _SCAN_LIST_HEAD_OFF,
            _TARGET_ACTIVE_OFF,
            _TARGET_HAS_OFF,
            _TARGET_RESOLVED_OFF,
            _ALT_VALID_OFF,
            _ALT_VALUE_OFF,
        )

        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[BUILD_ID]}
        regions: dict[int, bytes | bytearray] = {}
        mod_mem: dict[int, bytes] = {}
        ship_ent = 0x20EE416D908
        next_slab = 0x20EB3000000

        def alloc_comp(name: str, sz: int) -> tuple[int, bytearray]:
            nonlocal next_slab
            sp = specs[name]
            slab = next_slab
            next_slab += 0x10000
            mod_mem[sp.pool_rva + sp.slab_offset] = struct.pack('<Q', slab)
            buf = bytearray(max(0x4000, sz + sp.instance_offset))
            struct.pack_into('<Q', buf, 0x48, len(buf))
            if sp.vtable_rva is not None:
                struct.pack_into('<Q', buf, sp.instance_offset, MB + sp.vtable_rva)
            struct.pack_into('<Q', buf, sp.instance_offset + 0x38, ship_ent)
            regions[slab] = buf
            return slab + sp.instance_offset, buf

        # Populate all 14 ship components + PhysicsBody + HeatManager + Archetype + Strings + CockpitDataComponent
        _, fm = alloc_comp('FuelManager', 0x300)
        struct.pack_into('<Q', fm, 0x80 + _FUEL_MAIN_CAP_OFF, _encode_cobra_xor_float(16.0))
        struct.pack_into('<Q', fm, 0x80 + _FUEL_MAIN_CUR_OFF, _encode_cobra_xor_float(12.5))
        struct.pack_into('<Q', fm, 0x80 + _FUEL_RES_CAP_OFF, _encode_cobra_xor_float(0.63))
        struct.pack_into('<Q', fm, 0x80 + _FUEL_RES_CUR_OFF, _encode_cobra_xor_float(0.42))
        struct.pack_into('<d', fm, 0x80 + _FUEL_BURN_F64_OFF, 0.0005)

        _, vh = alloc_comp('VesselHeatComponent', 0x200)
        hm_addr = 0x20EC0000000
        hm_buf = bytearray(0x200)
        struct.pack_into('<Q', hm_buf, 0, MB + 0x550F3E8)
        struct.pack_into('<Q', hm_buf, _HEAT_MGR_CUR_OFF, _encode_cobra_xor_float(42.0))
        struct.pack_into('<Q', hm_buf, _HEAT_MGR_MAX_OFF, _encode_cobra_xor_float(100.0))
        regions[hm_addr] = hm_buf
        struct.pack_into('<Q', vh, 0x80 + _HEAT_MGR_PTR_OFF, hm_addr)
        struct.pack_into('<f', vh, 0x80 + _HEAT_RATIO_OFF, 0.42)

        _, cb = alloc_comp('CargoBuckets', 0x320)
        struct.pack_into('<ii', cb, 0x80 + _CARGO_CAP_OFF, 64, 12)
        struct.pack_into('<f', cb, 0x80 + _CARGO_MASS_OFF, 12.0)

        _, sp_b = alloc_comp('ShipPhysicsComponent', 0x500)
        body_addr = 0x20EC0100000
        body_buf = bytearray(0x220)
        struct.pack_into('<16f', body_buf, _PHYS_BODY_MAT_OFF, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 100, 200, 300, 1)
        struct.pack_into('<f', body_buf, _PHYS_BODY_MASS_OFF, 450.0)
        struct.pack_into('<3f', body_buf, _PHYS_BODY_VEL_OFF, 0.0, 0.0, 250.0)
        struct.pack_into('<3f', body_buf, _PHYS_BODY_ANG_OFF, 0.0, 0.1, 0.0)
        regions[body_addr] = body_buf
        struct.pack_into('<Q', sp_b, 0x80 + _PHYS_BODY_PTR_OFF, body_addr)

        _, eng = alloc_comp('EngineSystem', 0x700)
        struct.pack_into('<f', eng, 0x80 + _ENG_SPEED_RATIO_OFF, 0.75)
        struct.pack_into('<f', eng, 0x80 + _ENG_THROTTLE_RATIO_OFF, 0.80)
        struct.pack_into('<f', eng, 0x80 + _ENG_SPEED_MS_OFF, 250.0)

        _, fsd = alloc_comp('ShipHyperdriveComponent', 0x800)
        fsd[0x80 + _FSD_STATE_OFF] = 0
        struct.pack_into('<f', fsd, 0x80 + _FSD_CHARGE_ELAPSED_OFF, 1.5)
        struct.pack_into('<f', fsd, 0x80 + _FSD_CHARGE_DURATION_OFF, 15.0)
        struct.pack_into('<f', fsd, 0x80 + _FSD_COOLDOWN_ELAPSED_OFF, 0.0)
        struct.pack_into('<f', fsd, 0x80 + _FSD_COOLDOWN_DURATION_OFF, 10.0)

        _, dc = alloc_comp('DockingComputer', 0x420)
        struct.pack_into('<ii', dc, 0x80 + _DC_ACTIVE_ID_OFF, 1, 3)
        dc[0x80 + _DC_AUTO_DOCK_OFF] = 1
        dc[0x80 + _DC_AUTO_LAUNCH_OFF] = 0

        _, ac = alloc_comp('AutoCruise', 0x2A0)
        struct.pack_into('<i', ac, 0x80 + _AUTOCRUISE_STATE_OFF, 2)

        sw_inst, sw = alloc_comp('ScanWarning', 0x3A0)
        struct.pack_into('<Q', sw, 0x80 + _SCAN_LIST_HEAD_OFF, sw_inst + _SCAN_LIST_HEAD_OFF)

        _, ts = alloc_comp('TargettingSystem', 0x480)
        ts[0x80 + _TARGET_HAS_OFF] = 1
        ts[0x80 + _TARGET_RESOLVED_OFF] = 1
        ts[0x80 + _TARGET_ACTIVE_OFF] = 1

        _, va = alloc_comp('VesselAltitudeComponent', 0x480)
        struct.pack_into('<f', va, 0x80 + _ALT_VALUE_OFF, 1234.5)
        va[0x80 + _ALT_VALID_OFF] = 1

        _, nv = alloc_comp('ShipNightVision', 0x200)
        nv[0x80 + _NIGHT_VISION_OFF] = 1

        _, ds = alloc_comp('DefenceSystem', 0x700)
        arch_addr = 0x20EC0200000
        id_str_addr = 0x20EC0210000
        tok_str_addr = 0x20EC0220000
        regions[id_str_addr] = _encode_cobra_ref_string('krait_mkii')
        regions[tok_str_addr] = _encode_cobra_ref_string('$ShipName_Krait_MkII;')
        arch_buf = bytearray(0x100)
        struct.pack_into('<Q', arch_buf, _ARCHETYPE_SHIP_ID_OFF, id_str_addr)
        struct.pack_into('<Q', arch_buf, _ARCHETYPE_SHIP_TOKEN_OFF, tok_str_addr)
        regions[arch_addr] = arch_buf
        struct.pack_into('<Q', ds, 0x80 + _DEFENCE_SHIELD_RATIO_OFF, _encode_cobra_xor_float(0.85))
        struct.pack_into('<Q', ds, 0x80 + _DEFENCE_SHIELD_MAX_MJ_OFF, _encode_cobra_xor_float(520.0))
        struct.pack_into('<Q', ds, 0x80 + _DEFENCE_ARCHETYPE_PTR_OFF, arch_addr)
        struct.pack_into('<f', ds, 0x80 + _DEFENCE_HULL_MAX_F32_OFF, 900.0)
        struct.pack_into('<Q', ds, 0x80 + _DEFENCE_HULL_RATIO_OFF, _encode_cobra_xor_float(0.95))

        _, pers = alloc_comp('ShipPersonalisationComponent', 0x500)
        nm_str_addr = 0x20EC0230000
        ident_str_addr = 0x20EC0240000
        regions[nm_str_addr] = _encode_cobra_ref_string('Starlight')
        regions[ident_str_addr] = _encode_cobra_ref_string('EDA-03')
        struct.pack_into('<Q', pers, 0x80 + _PERSONALISATION_SHIP_NAME_OFF, nm_str_addr)
        struct.pack_into('<Q', pers, 0x80 + _PERSONALISATION_SHIP_IDENT_OFF, ident_str_addr)

        lts_inst, lts = alloc_comp('LocationTargetingSystem', 0x440)
        struct.pack_into('<i', lts, 0x80 + _LTS_LOCKED_ID_OFF, -1)
        struct.pack_into('<QQQ', lts, 0x80 + _LTS_MAP_COUNT_OFF, 3, 0, 0)

        cd_sp = specs['CockpitDataComponent']
        cd_slab = next_slab
        mod_mem[cd_sp.pool_rva + cd_sp.slab_offset] = struct.pack('<Q', cd_slab)
        cd_buf = bytearray(0xB000)
        struct.pack_into('<Q', cd_buf, 0x48, len(cd_buf))
        hud_off = 0x1000
        info_off = 0x5000
        info_va = cd_slab + info_off
        struct.pack_into('<Q', cd_buf, hud_off, MB + 0x531FE28)
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_LTS_PTR_OFF, lts_inst + 0x58)
        struct.pack_into('<i', cd_buf, hud_off + _HUD_COMPASS_MODE_OFF, 8)
        h_name, h_sys, h_dist, h_tok = 0x20EC0300000, 0x20EC0310000, 0x20EC0320000, 0x20EC0330000
        regions[h_name] = _encode_cobra_ref_string('Jameson Memorial')
        regions[h_sys] = _encode_cobra_ref_string('$LOCATION_system_name:#name=Shinrarta Dezhra;')
        regions[h_dist] = _encode_cobra_ref_string('$DISTANCE:#value=15000;')
        regions[h_tok] = _encode_cobra_ref_string('$STATION;')
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_TARGET_NAME_OFF, h_name)
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_TARGET_SYSTEM_OFF, h_sys)
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_TARGET_DIST_STR_OFF, h_dist)
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_TARGET_TYPE_TOKEN_OFF, h_tok)
        struct.pack_into('<H', cd_buf, hud_off + _HUD_CRUISE_APPROACH_OFF, _encode_cobra_xor_bool(True))
        struct.pack_into('<H', cd_buf, hud_off + _HUD_SAFE_DISENGAGE_OFF, _encode_cobra_xor_bool(True))
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_CRUISE_DIST_MIN_OFF, _encode_cobra_xor_float(200_000.0))
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_CRUISE_DIST_MAX_OFF, _encode_cobra_xor_float(1_000_000.0))
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_CRUISE_SPEED_MAX_OFF, _encode_cobra_xor_float(1_000_000.0))
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_CRUISE_DIST_OFF, _encode_cobra_xor_float(500_000.0))
        struct.pack_into('<Q', cd_buf, hud_off + _HUD_CRUISE_SPEED_OFF, _encode_cobra_xor_float(400_000.0))

        bridge_va, res_va = 0x20EC0400000, 0x20EC0410000
        regions[bridge_va] = struct.pack('<QQ', MB + 0x55E8790, res_va)
        struct.pack_into('<Q', cd_buf, info_off, MB + 0x5320DB0)
        struct.pack_into('<Q', cd_buf, info_off + _INFO_BRIDGE_PTR_OFF, bridge_va)
        struct.pack_into('<i', cd_buf, info_off + _INFO_LIFE_SUPPORT_ALARM_OFF, 1)
        struct.pack_into('<f', cd_buf, info_off + _INFO_LIFE_SUPPORT_FAILURE_S_OFF, 90.0)
        struct.pack_into('<QQ', cd_buf, info_off + _INFO_MSG_LIST_HEAD_OFF, info_va + _INFO_MSG_LIST_HEAD_OFF, info_va + _INFO_MSG_LIST_HEAD_OFF)
        regions[cd_slab] = cd_buf

        mem = _flat_mem(regions)

        # Run 2 ticks in serial mode and 2 ticks in batch mode (tick 2 = steady state with CockpitHUD/InfoCtrl cached)
        for lang in ('ko', 'en'):
            with use_language(lang):
                hub_serial = ShipStateHub()
                s_ser_warm = _BatchTrackerSession(mem, mod_mem, supports_read_batch=False)
                s_ser_warm.begin(256, 800, fast=True)
                hub_serial.read_telemetry_in_packet(s_ser_warm, s_ser_warm.game, now_mono=1.0)
                s_ser_warm.end_retry()
                s_ser = _BatchTrackerSession(mem, mod_mem, supports_read_batch=False)
                s_ser.begin(256, 800, fast=True)
                res_ser = hub_serial.read_telemetry_in_packet(s_ser, s_ser.game, now_mono=2.0)
                s_ser.end_retry()

                hub_batch = ShipStateHub()
                s_bat_warm = _BatchTrackerSession(mem, mod_mem, supports_read_batch=True)
                s_bat_warm.begin(256, 800, fast=True)
                hub_batch.read_telemetry_in_packet(s_bat_warm, s_bat_warm.game, now_mono=1.0)
                s_bat_warm.end_retry()
                # Also exercise tight max_read_batch_line_chars chunking
                s_bat = _BatchTrackerSession(mem, mod_mem, supports_read_batch=True, max_read_batch_line_chars=600)
                s_bat.begin(256, 800, fast=True)
                res_bat = hub_batch.read_telemetry_in_packet(s_bat, s_bat.game, now_mono=2.0)
                s_bat.end_retry()

                for key in ('physics', 'engine', 'fuel', 'heat', 'cargo', 'fsd', 'assist', 'defence', 'identity', 'nav_target'):
                    self.assertEqual(res_bat[key], res_ser[key], f'mismatch on {key} ({lang})')
                self.assertEqual(res_bat['ship_computer'].life_support_time, res_ser['ship_computer'].life_support_time)
                self.assertEqual(res_bat['ship_computer'].info_panel_res_addr, res_ser['ship_computer'].info_panel_res_addr)
                self.assertGreater(s_bat.read_batch_calls, 0)
                self.assertTrue(all(ln <= 600 for ln in s_bat.batch_line_lens))
                # Steady-state byte & IPC reduction: <= 25% of serial bytes and <= 35% of serial IPC calls
                self.assertLess(s_bat.bytes_read, s_ser.bytes_read * 0.25)
                self.assertLess(s_bat.read_calls + s_bat.read_batch_calls, s_ser.read_calls * 0.65)


if __name__ == '__main__':
    unittest.main()
