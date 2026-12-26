from __future__ import annotations

import math
import struct
import unittest

from native.menu_watch_probe import PacketAnchorChanged
from native.radar_bridge import RadarBlip, RadarBridgeCache, RadarSnapshot
from native.radar_fusion import affiliation_from_standing, enrich_radar_snapshot_with_sensors
from native.sensor_bridge import (
    _MAX_NON_ENTITY_XFORM_CACHE,
    _NON_ENTITY_XFORM_TTL_S,
    SensorContact,
    SensorSnapshot,
    _record_non_entity_ptr,
    _sync_non_entity_cache,
    read_sensor_snapshot,
)
from native.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD

BUILD_ID = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
RECIPE = KNOWN_SENSOR_RECIPES_BY_BUILD[BUILD_ID]
MB = 0x7FF600000000


def _raw_mem_read(
    mem: dict[int, bytes],
    addr: int,
    size: int,
    *,
    module_base: int = 0,
    mod_mem: dict[int, bytes] | None = None,
) -> bytes:
    if mod_mem and module_base > 0 and addr >= module_base:
        rel = addr - module_base
        for rva, blob in mod_mem.items():
            if rva <= rel and rel + size <= rva + len(blob):
                start = rel - rva
                return blob[start:start + size]
    out = bytearray(size)
    for i in range(size):
        out[i] = mem.get(addr + i, b'\x00')[0]
    return bytes(out)


class _StrictSensorSession:
    """Fake ModuleWatchSession enforcing owner-anchor, span, fast-packet, and double-read rules."""

    def __init__(
        self,
        mem: dict[int, bytes],
        mod_mem: dict[int, bytes],
        *,
        transient_xform_aborts: dict[int, list[str]] | None = None,
    ) -> None:
        self.mem = mem
        self.mod_mem = mod_mem
        self.module_base = MB
        self.supports_fast_packet = True
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self.begin_calls = 0
        self.end_retry_calls = 0
        self.discard_calls = 0
        self.object_field_calls = 0
        self.vtable_mismatch_aborts = 0
        self.transient_aborts = 0
        self.gunsight_packets = 0
        self._transient_xform_aborts: dict[int, list[str]] = {
            k: list(v) for k, v in (transient_xform_aborts or {}).items()
        }

    def begin(self, max_commands: int, max_ms: int, *, fast: bool = True) -> None:
        if self.packet_id is not None:
            raise ValueError('packet_already_open')
        self.begin_calls += 1
        self.packet_id = self.begin_calls

    def end_retry(self) -> dict[str, bool]:
        self.end_retry_calls += 1
        self.packet_id = None
        return {'validated': True}

    def discard(self) -> None:
        self.discard_calls += 1
        self.packet_id = None

    def module_read(self, rva: int, size: int) -> bytes:
        if rva == RECIPE['gunsight_pool_rva']:
            self.gunsight_packets += 1
        blob = self.mod_mem.get(rva, b'\x00' * size)
        return blob[:size]

    def read(self, addr: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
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
            raise ValueError('watch_read_invalid')
        actual_owner = struct.unpack(
            '<Q',
            _raw_mem_read(self.mem, owner_slot, 8, module_base=MB, mod_mem=self.mod_mem),
        )[0]
        if actual_owner != expected_owner:
            self.packet_id = None
            self.transient_aborts += 1
            raise PacketAnchorChanged(1, 'owner_anchor_mismatch')

        # Simulate transient live physics double-read abort on a maneuvering ship's full DynamicTransform read
        if size >= 0x418 and addr in self._transient_xform_aborts and self._transient_xform_aborts[addr]:
            reason = self._transient_xform_aborts[addr].pop(0)
            self.packet_id = None
            self.transient_aborts += 1
            raise PacketAnchorChanged(1, reason)

        return _raw_mem_read(self.mem, addr, size, module_base=MB, mod_mem=self.mod_mem)

    def object_fields(self, addr: int, expected_vt: int, fields):
        if self.packet_id is None:
            raise ValueError('watch_object_invalid')
        self.object_field_calls += 1
        vt_actual = struct.unpack('<Q', _raw_mem_read(self.mem, addr, 8))[0] - MB
        if vt_actual != expected_vt:
            self.packet_id = None
            self.vtable_mismatch_aborts += 1
            raise PacketAnchorChanged(1, 'object_vtable_mismatch')
        return {(off, sz): _raw_mem_read(self.mem, addr + off, sz) for off, sz in fields}


class _MemoryBuilder:
    def __init__(self) -> None:
        self.mem: dict[int, bytes] = {}
        self.mod_mem: dict[int, bytes] = {RECIPE['xform_type_id_rva']: struct.pack('<I', 162)}
        self._alloc = 0x20100000

    def write(self, addr: int, data: bytes) -> None:
        for idx, b in enumerate(data):
            self.mem[addr + idx] = bytes((b,))

    def alloc(self, size: int = 0x1000) -> int:
        addr = self._alloc
        self._alloc += max(0x1000, ((size + 0xFFF) // 0x1000) * 0x1000)
        return addr

    def build_sensor_system(
        self,
        *,
        num_buckets: int = 16,
        own_vel: tuple[float, float, float] = (0.0, 0.0, 50.0),
    ) -> tuple[int, int, int, int]:
        ss_base = 0x20000000
        robj_addr = ss_base + RECIPE['radar_obj_to_sensor_offset']
        buckets_addr = 0x20010000
        own_xf = 0x20020000
        targ_if = 0x20030000

        self.write(ss_base, struct.pack('<Q', MB + RECIPE['sensor_vtable_rva']))
        self.write(ss_base + RECIPE['contacts_hash_offset'], struct.pack('<2Q', buckets_addr, num_buckets))
        self.write(ss_base + RECIPE['own_xform_offset'], struct.pack('<Q', own_xf))
        self.write(ss_base + RECIPE['targeting_offset'], struct.pack('<Q', targ_if))

        self.write(own_xf, struct.pack('<Q', MB + RECIPE['xform_dynamic_vtable_rva']))
        self.write(own_xf + 0x410, b'\x01')
        self.write(own_xf + 0x188, struct.pack('<4f4f4f4f', 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1))
        self.write(own_xf + RECIPE['xform_dyn_vel_offset'], struct.pack('<3f', *own_vel))

        for bi in range(num_buckets):
            self.write(buckets_addr + bi * 8, struct.pack('<Q', buckets_addr + bi * 8))

        return robj_addr, buckets_addr, targ_if, num_buckets

    def add_dynamic_ship(
        self,
        buckets_addr: int,
        bucket_idx: int,
        *,
        dist_m: float,
        pos: tuple[float, float, float],
        vel: tuple[float, float, float],
        flags: int = 0x81,
        standing: float = 0.0,
    ) -> tuple[int, int, int]:
        node = self.alloc()
        handle = self.alloc()
        ent_base = self.alloc()
        schema = self.alloc()
        slot_map = self.alloc()
        comp_arr = self.alloc()
        xf = self.alloc()

        baddr = buckets_addr + bucket_idx * 8
        prev_head = struct.unpack('<Q', _raw_mem_read(self.mem, baddr, 8))[0]
        self.write(baddr, struct.pack('<Q', node))
        self.write(node, struct.pack('<QQIffI', prev_head, handle, 0, dist_m, standing, flags))
        self.write(handle + RECIPE['entity_handle_ent_offset'], struct.pack('<Q', ent_base + RECIPE['entity_interface_to_base_offset']))
        self.write(ent_base, struct.pack('<QQQ', MB + RECIPE['entity_vtable_rva'], 0, schema))
        self.write(ent_base + 0x10, struct.pack('<QQ', schema, comp_arr))
        self.write(schema + 0x30, struct.pack('<Q', slot_map))
        self.write(slot_map + 162 * 16, struct.pack('<Q', 2))
        self.write(comp_arr + 2 * 8, struct.pack('<Q', xf))
        self.write(xf, struct.pack('<Q', MB + RECIPE['xform_dynamic_vtable_rva']))
        self.write(xf + 0x410, b'\x01')
        self.write(xf + 0x188, struct.pack('<4f4f4f4f', 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, pos[0], pos[1], pos[2], 1))
        self.write(xf + RECIPE['xform_dyn_vel_offset'], struct.pack('<3f', *vel))
        return handle, ent_base, xf

    def add_non_entity_contact(
        self,
        buckets_addr: int,
        bucket_idx: int,
        *,
        dist_m: float,
        bad_vtable_rva: int = 0xDEADBEEF,
        flags: int = 0x02,
    ) -> tuple[int, int]:
        node = self.alloc()
        handle = self.alloc()
        ent_bad = self.alloc()

        baddr = buckets_addr + bucket_idx * 8
        prev_head = struct.unpack('<Q', _raw_mem_read(self.mem, baddr, 8))[0]
        self.write(baddr, struct.pack('<Q', node))
        self.write(node, struct.pack('<QQIfII', prev_head, handle, 0, dist_m, 0, flags))
        self.write(handle + RECIPE['entity_handle_ent_offset'], struct.pack('<Q', ent_bad + RECIPE['entity_interface_to_base_offset']))
        self.write(ent_bad, struct.pack('<Q', MB + bad_vtable_rva))
        return handle, ent_bad

    def add_gunsight_lead(self, *, target_pos: tuple[float, float, float], lead_pos: tuple[float, float, float]) -> None:
        pool_rva = RECIPE['gunsight_pool_rva']
        slab = self.alloc(0x2000)
        stride = 0x400
        slab_sz = 0x80 + stride * 2
        hdr = bytearray(0x80)
        struct.pack_into('<Q', hdr, 0x30, slab)
        struct.pack_into('<Q', hdr, 0x68, stride)
        struct.pack_into('<Q', hdr, 0x70, slab_sz)
        self.mod_mem[pool_rva] = bytes(hdr)

        gs_addr = slab + 0x80 + stride
        self.write(gs_addr, struct.pack('<Q', MB + RECIPE['gunsight_vtable_rva']))

        root_nd = self.alloc()
        lead_nd = self.alloc()
        tgt_nd = self.alloc()
        sentinel = gs_addr + RECIPE['gunsight_tree_root_offset']
        self.write(gs_addr + RECIPE['gunsight_tree_count_offset'], struct.pack('<2Q', 3, root_nd))

        def write_node(addr: int, lp: int, rp: int, wid: int, act: int, vis: int, s0: float, pos: tuple[float, float, float]) -> None:
            buf = bytearray(0x58)
            struct.pack_into('<2Q', buf, 0x00, lp, rp)
            struct.pack_into('<I', buf, 0x20, wid)
            buf[0x30] = act
            buf[0x31] = vis
            struct.pack_into('<2f', buf, 0x34, s0, 1.0)
            struct.pack_into('<3f', buf, 0x40, *pos)
            buf[0x50], buf[0x51] = (0, 0)
            self.write(addr, bytes(buf))

        write_node(root_nd, lead_nd, tgt_nd, 1, 0, 0, 0.375, (0.0, 0.0, 100.0))
        write_node(lead_nd, sentinel, sentinel, 101, 1, 1, 0.0938, lead_pos)
        write_node(tgt_nd, sentinel, sentinel, 0, 1, 1, 0.375, target_pos)


class SensorBridgeRetryAndNegativeCacheTests(unittest.TestCase):
    def test_locked_target_transient_unstable_double_read_recovers_and_runs_gunsight_lead(self) -> None:
        mb_builder = _MemoryBuilder()
        robj_addr, buckets_addr, targ_if, _ = mb_builder.build_sensor_system()

        # Locked maneuvering ship at +Z 1500m plus 1 unlocked ship
        h_locked, ent_locked, xf_locked = mb_builder.add_dynamic_ship(
            buckets_addr, 0, dist_m=1500.0, pos=(0.0, 0.0, 1500.0), vel=(60.0, 0.0, -120.0),
        )
        h_wing, _, _ = mb_builder.add_dynamic_ship(
            buckets_addr, 1, dist_m=2200.0, pos=(-1000.0, 0.0, 1959.59), vel=(0.0, 0.0, 0.0),
        )
        mb_builder.write(targ_if + RECIPE['targeting_mode_offset'], struct.pack('<I', 1))
        mb_builder.write(targ_if + RECIPE['targeting_handle1_offset'], struct.pack('<Q', h_locked))

        az_l = math.radians(2.8)
        lead_pos = (math.sin(az_l) * 1450.0, 0.0, math.cos(az_l) * 1450.0)
        mb_builder.add_gunsight_lead(target_pos=(0.0, 0.0, 1500.0), lead_pos=lead_pos)

        # Fail once in batch AND once in isolated fallback before succeeding on 2nd isolated attempt
        sess = _StrictSensorSession(
            mb_builder.mem,
            mb_builder.mod_mem,
            transient_xform_aborts={xf_locked: ['unstable_double_read', 'unstable_double_read']},
        )
        cache = RadarBridgeCache(pid=4242, creation='t0', radar_sys_addr=0x100000)
        snap = read_sensor_snapshot(sess, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=cache, now_mono=10.0)

        self.assertIsNotNone(snap)
        assert snap is not None
        lc = snap.locked_contact
        self.assertIsNotNone(lc)
        assert lc is not None
        self.assertTrue(lc.is_dynamic)
        self.assertIsNotNone(lc.unit_xyz)
        self.assertAlmostEqual(lc.distance_m, 1500.0, places=1)
        self.assertAlmostEqual(lc.closing_speed_mps or 0.0, 170.0, places=1)

        unlocked = next(c for c in snap.contacts if c.handle_obj == h_wing)
        self.assertIsNotNone(unlocked.unit_xyz)
        self.assertTrue(unlocked.is_dynamic)

        # Phase 3 gunsight lead must run because locked_c.unit_xyz recovered
        self.assertIsNotNone(snap.lead_unit_xyz)
        self.assertAlmostEqual(snap.lead_offset_deg or 0.0, 2.8, delta=0.2)
        self.assertGreaterEqual(sess.gunsight_packets, 1)

        # Transient abort must NOT poison the permanent non-entity negative cache
        ptrs = getattr(cache, '_non_entity_xform_ptrs', {})
        self.assertNotIn(ent_locked, ptrs)

    def test_unlocked_transient_abort_skips_offending_ship_without_starving_siblings(self) -> None:
        mb_builder = _MemoryBuilder()
        robj_addr, buckets_addr, targ_if, _ = mb_builder.build_sensor_system()

        h_bad_u, ent_bad_u, xf_bad_u = mb_builder.add_dynamic_ship(
            buckets_addr, 0, dist_m=1800.0, pos=(500.0, 0.0, 1729.16), vel=(10.0, 0.0, 0.0),
        )
        h_good_u, _, _ = mb_builder.add_dynamic_ship(
            buckets_addr, 1, dist_m=1600.0, pos=(0.0, 0.0, 1600.0), vel=(0.0, 0.0, -50.0),
        )
        h_locked, _, _ = mb_builder.add_dynamic_ship(
            buckets_addr, 2, dist_m=1200.0, pos=(0.0, 0.0, 1200.0), vel=(0.0, 0.0, -100.0),
        )
        mb_builder.write(targ_if + RECIPE['targeting_mode_offset'], struct.pack('<I', 1))
        mb_builder.write(targ_if + RECIPE['targeting_handle1_offset'], struct.pack('<Q', h_locked))

        # Unlocked ship repeatedly aborts transiently; batch_skip must move past it
        sess = _StrictSensorSession(
            mb_builder.mem,
            mb_builder.mod_mem,
            transient_xform_aborts={
                xf_bad_u: ['unstable_double_read', 'packet_anchor_changed', 'read_failed_or_partial'],
            },
        )
        cache = RadarBridgeCache(pid=4242, creation='t0', radar_sys_addr=0x100000)
        snap = read_sensor_snapshot(sess, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=cache, now_mono=20.0)

        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertIsNotNone(snap.locked_contact)
        assert snap.locked_contact is not None
        self.assertIsNotNone(snap.locked_contact.unit_xyz)
        c_good_u = next(c for c in snap.contacts if c.handle_obj == h_good_u)
        self.assertIsNotNone(c_good_u.unit_xyz)
        c_bad_u = next(c for c in snap.contacts if c.handle_obj == h_bad_u)
        self.assertIsNone(c_bad_u.unit_xyz)
        self.assertNotIn(ent_bad_u, getattr(cache, '_non_entity_xform_ptrs', {}))

    def test_six_non_entity_contacts_with_vtable_mismatch_cache_ttl_and_invalidate(self) -> None:
        mb_builder = _MemoryBuilder()
        robj_addr, buckets_addr, targ_if, _ = mb_builder.build_sensor_system(num_buckets=16)

        non_entity_ptrs: list[int] = []
        for bi in range(6):
            _h_ne, ent_ne = mb_builder.add_non_entity_contact(buckets_addr, bi, dist_m=400.0 + bi * 50.0)
            non_entity_ptrs.append(ent_ne)

        h_locked, _, _ = mb_builder.add_dynamic_ship(
            buckets_addr, 6, dist_m=1400.0, pos=(0.0, 0.0, 1400.0), vel=(0.0, 0.0, -150.0),
        )
        h_u1, _, _ = mb_builder.add_dynamic_ship(
            buckets_addr, 7, dist_m=2100.0, pos=(2100.0, 0.0, 0.0), vel=(-40.0, 0.0, 0.0),
        )
        h_u2, _, _ = mb_builder.add_dynamic_ship(
            buckets_addr, 8, dist_m=2500.0, pos=(-2500.0, 0.0, 0.0), vel=(30.0, 0.0, 0.0),
        )
        mb_builder.write(targ_if + RECIPE['targeting_mode_offset'], struct.pack('<I', 1))
        mb_builder.write(targ_if + RECIPE['targeting_handle1_offset'], struct.pack('<Q', h_locked))

        cache = RadarBridgeCache(pid=777, creation='t0', radar_sys_addr=0x100000)

        # Tick 1: resolves ALL 3 ships (1 locked + 2 unlocked) without exhausting _MAX_TRANSFORM_PACKET_RETRIES=4
        sess1 = _StrictSensorSession(mb_builder.mem, mb_builder.mod_mem)
        snap1 = read_sensor_snapshot(sess1, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=cache, now_mono=100.0)
        self.assertIsNotNone(snap1)
        assert snap1 is not None
        self.assertEqual(len(snap1.contacts), 9)
        self.assertEqual(sess1.vtable_mismatch_aborts, 6)
        self.assertIsNotNone(snap1.locked_contact)
        assert snap1.locked_contact is not None
        self.assertIsNotNone(snap1.locked_contact.unit_xyz)
        self.assertIsNotNone(next(c for c in snap1.contacts if c.handle_obj == h_u1).unit_xyz)
        self.assertIsNotNone(next(c for c in snap1.contacts if c.handle_obj == h_u2).unit_xyz)

        cached_ptrs = getattr(cache, '_non_entity_xform_ptrs', {})
        for ptr in non_entity_ptrs:
            self.assertIn(ptr, cached_ptrs)

        # Tick 2 (+50 ms, 20 Hz combat polling): zero object_vtable_mismatch aborts, single Phase 2 packet!
        sess2 = _StrictSensorSession(mb_builder.mem, mb_builder.mod_mem)
        snap2 = read_sensor_snapshot(sess2, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=cache, now_mono=100.05)
        self.assertIsNotNone(snap2)
        assert snap2 is not None
        self.assertEqual(sess2.vtable_mismatch_aborts, 0)
        self.assertEqual(sess2.begin_calls, 3)  # Phase 1 + single Phase 2 packet + Phase 3 gunsight
        self.assertIsNotNone(snap2.locked_contact and snap2.locked_contact.unit_xyz)
        self.assertIsNotNone(next(c for c in snap2.contacts if c.handle_obj == h_u1).unit_xyz)
        self.assertIsNotNone(next(c for c in snap2.contacts if c.handle_obj == h_u2).unit_xyz)

        # After TTL expiry: cache entries expire cleanly and re-probe
        sess3 = _StrictSensorSession(mb_builder.mem, mb_builder.mod_mem)
        snap3 = read_sensor_snapshot(
            sess3,
            radar_obj_addr=robj_addr,
            build_id=BUILD_ID,
            cache=cache,
            now_mono=100.0 + _NON_ENTITY_XFORM_TTL_S + 0.5,
        )
        self.assertIsNotNone(snap3)
        self.assertEqual(sess3.vtable_mismatch_aborts, 6)

        # cache.invalidate() clears radar_sys_addr -> epoch changes -> negative cache clears automatically
        self.assertEqual(len(getattr(cache, '_non_entity_xform_ptrs', {})), 6)
        cache.invalidate()
        sess4 = _StrictSensorSession(mb_builder.mem, mb_builder.mod_mem)
        snap4 = read_sensor_snapshot(
            sess4,
            radar_obj_addr=robj_addr,
            build_id=BUILD_ID,
            cache=cache,
            now_mono=100.0 + _NON_ENTITY_XFORM_TTL_S + 0.55,
        )
        self.assertIsNotNone(snap4)
        self.assertEqual(sess4.vtable_mismatch_aborts, 6)

    def test_all_cached_non_entities_skips_phase2_packet_and_locked_vtable_mismatch_fails_closed(self) -> None:
        mb_builder = _MemoryBuilder()
        robj_addr, buckets_addr, targ_if, _ = mb_builder.build_sensor_system(num_buckets=8)

        h_locked_bad, ent_locked_bad = mb_builder.add_non_entity_contact(buckets_addr, 0, dist_m=950.0)
        mb_builder.write(targ_if + RECIPE['targeting_mode_offset'], struct.pack('<I', 1))
        mb_builder.write(targ_if + RECIPE['targeting_handle1_offset'], struct.pack('<Q', h_locked_bad))

        cache = RadarBridgeCache(pid=888, creation='t1', radar_sys_addr=0x200000)

        # Tick 1: locked contact itself fails object_vtable_mismatch -> must NOT run isolated fallback retries
        sess1 = _StrictSensorSession(mb_builder.mem, mb_builder.mod_mem)
        snap1 = read_sensor_snapshot(sess1, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=cache, now_mono=50.0)
        self.assertIsNotNone(snap1)
        assert snap1 is not None
        self.assertEqual(sess1.vtable_mismatch_aborts, 1)
        self.assertIsNotNone(snap1.locked_contact)
        assert snap1.locked_contact is not None
        self.assertIsNone(snap1.locked_contact.unit_xyz)
        self.assertIsNone(snap1.lead_unit_xyz)
        self.assertIn(ent_locked_bad, getattr(cache, '_non_entity_xform_ptrs', {}))

        # Tick 2: Phase 2 packet is not even opened when all contacts hit the negative cache
        sess2 = _StrictSensorSession(mb_builder.mem, mb_builder.mod_mem)
        snap2 = read_sensor_snapshot(sess2, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=cache, now_mono=50.05)
        self.assertIsNotNone(snap2)
        self.assertEqual(sess2.begin_calls, 1)  # Phase 1 only
        self.assertEqual(sess2.vtable_mismatch_aborts, 0)

    def test_negative_cache_max_size_bounded_and_process_epoch_clears(self) -> None:
        cache = RadarBridgeCache(pid=100, creation='c1', radar_sys_addr=0x300000)
        ptrs = _sync_non_entity_cache(cache, 10.0)
        self.assertIsNotNone(ptrs)
        assert ptrs is not None

        for i in range(_MAX_NON_ENTITY_XFORM_CACHE + 40):
            _record_non_entity_ptr(ptrs, 0x30000000 + i * 8, 10.0 + i * 0.001)

        self.assertLessEqual(len(ptrs), _MAX_NON_ENTITY_XFORM_CACHE)
        self.assertEqual(len(ptrs), _MAX_NON_ENTITY_XFORM_CACHE)
        # Oldest entry evicted, newest preserved
        self.assertNotIn(0x30000000, ptrs)
        self.assertIn(0x30000000 + (_MAX_NON_ENTITY_XFORM_CACHE + 39) * 8, ptrs)

        # Changing process identity clears cache on next sync
        cache.pid = 101
        ptrs2 = _sync_non_entity_cache(cache, 11.0)
        self.assertIsNotNone(ptrs2)
        assert ptrs2 is not None
        self.assertEqual(len(ptrs2), 0)


class FriendOrFoeTests(unittest.TestCase):
    """Verify game-standing hostile classification with 3s red-blink fallback."""

    UNKNOWN = 3.4028234663852886e38
    BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'

    def setUp(self) -> None:
        self.red_since: dict[int, tuple[float, float]] = {}

    def _read_standing(self, build: str, standing: float, flags: int = 0x81):
        import sys
        from unittest.mock import patch
        from native.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD

        recipe = KNOWN_SENSOR_RECIPES_BY_BUILD[build]
        mb = _MemoryBuilder()
        with patch.object(sys.modules[__name__], 'RECIPE', recipe):
            mb.mod_mem = {recipe['xform_type_id_rva']: struct.pack('<I', 162)}
            robj, buckets, _t, _n = mb.build_sensor_system()
            mb.add_dynamic_ship(
                buckets, 3, dist_m=2400.0, pos=(0.0, 0.0, 2400.0), vel=(0.0, 0.0, 0.0),
                standing=standing, flags=flags,
            )
        return read_sensor_snapshot(_StrictSensorSession(mb.mem, mb.mod_mem), radar_obj_addr=robj, build_id=build)

    def _fused(self, now: float, *ships):
        blips, contacts = [], []
        for idx, (colour, standing, placed) in enumerate(ships, start=1):
            ang = idx * 0.6
            u = (math.sin(ang), 0.0, math.cos(ang))
            if colour is not None:
                blips.append(RadarBlip(
                    shape='triangle', hollow=False, hardpoints=False, targeted=False,
                    affiliation=colour, x=u[0] * 0.5, y=0.0, z=u[2] * 0.5,
                    rgba=(1.0, 0.0, 0.0, 1.0), distance_norm=0.5, clock=12, elevation='level',
                ))
            contacts.append(SensorContact(
                handle_obj=0x1000 + idx, flags=0x81, distance_m=2400.0,
                is_locked=False, is_dynamic=True,
                unit_xyz=u if placed else None,
                standing=standing,
            ))
        snap = RadarSnapshot(visible=True, blips=tuple(blips))
        sensor = SensorSnapshot(
            sensor_addr=0,
            own_pos=(0.0, 0.0, 0.0),
            own_vel=(0.0, 0.0, 0.0),
            contacts=tuple(contacts),
            own_speed_mps=0.0,
        )
        fused = enrich_radar_snapshot_with_sensors(snap, sensor, red_since=self.red_since, now=now)
        return [b.affiliation for b in fused.blips]

    def test_standing_read_for_ships_on_4502_only(self) -> None:
        self.assertEqual(self._read_standing(self.BUILD_4502, -100.0).contacts[0].standing, -100.0)
        self.assertIsNone(self._read_standing(self.BUILD_4502, -100.0, flags=0x10).contacts[0].standing)
        self.assertIsNone(self._read_standing(BUILD_ID, -100.0).contacts[0].standing)

    def test_affiliation_from_standing_thresholds(self) -> None:
        for standing, expected in (
            (-90.0, 'hostile_red'),
            (-89.0, 'neutral_orange'),
            (0.0, 'neutral_orange'),
            (27.1, 'ally_green'),
            (self.UNKNOWN, 'unresolved'),
        ):
            with self.subTest(standing=standing):
                self.assertEqual(affiliation_from_standing(standing), expected)

    def test_brief_red_flash_is_downgraded_and_3s_red_is_promoted(self) -> None:
        self.assertEqual(self._fused(10.0, ('hostile_red', self.UNKNOWN, True)), ['neutral_orange'])
        self.assertEqual(self._fused(14.0, ('hostile_red', 0.0, True)), ['neutral_orange'])
        self.red_since.clear()
        said = [self._fused(10.0 + t, (c, 0.0, True))[0] for t, c in (
            (0.0, 'hostile_red'), (1.0, 'neutral_orange'), (1.5, 'hostile_red'),
            (2.5, 'neutral_orange'), (3.0, 'hostile_red'),
        )]
        self.assertEqual(said, ['neutral_orange'] * 4 + ['hostile_red'])
        self.assertEqual(self._fused(60.0, ('hostile_red', 0.0, True)), ['neutral_orange'])

    def test_hostile_standing_unmatched_hostile_non_hostile_and_older_build(self) -> None:
        self.assertEqual(self._fused(10.0, ('neutral_orange', -100.0, True)), ['hostile_red'])
        self.assertEqual(self._fused(10.0, ('hostile_red', -100.0, False), (None, 0.0, True)), ['hostile_red'])
        for colour in ('armed_orange', 'wing_blue', 'ally_green', 'object_white', 'unresolved'):
            for standing in (0.0, 27.1, self.UNKNOWN):
                with self.subTest(colour=colour, standing=standing):
                    self.assertEqual(self._fused(10.0, (colour, standing, True)), [colour])
        self.assertEqual(self._fused(10.0, ('hostile_red', None, True)), ['hostile_red'])


if __name__ == '__main__':
    unittest.main()
