"""Offline unit tests for native.hubs.universe.dss_reader (SAAModeActivity & ProbeMgr pools)."""
from __future__ import annotations

import struct
import unittest

from native.collector.packet_session import PacketAnchorChanged
from native.hubs.universe.dss_reader import (
    DssSystemCache,
    KNOWN_DSS_RECIPES_BY_BUILD,
    decode_xor_float,
    hash_star_system_address,
    read_dss_native_state,
)

BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
RECIPE = KNOWN_DSS_RECIPES_BY_BUILD[BUILD_4502]


def _encode_xor_float(val: float, key: int = 0x12345678) -> int:
    bits = struct.unpack('<I', struct.pack('<f', float(val)))[0]
    lo = bits ^ key
    return (key << 32) | lo


class _FakeMemorySession:
    def __init__(
        self,
        *,
        build_id: str = BUILD_4502,
        packet_id=None,
        module_base: int = 0x7FF670EA0000,
        supports_fast_packet: bool = True,
        validated: bool = True,
        identity_verified_at_end: bool = True,
        end_raises: Exception | None = None,
        allow_short_reads: bool = False,
    ):
        self.build_id = build_id
        self.module_base = module_base
        self.packet_id = packet_id
        self.connection_failed = False
        self.supports_fast_packet = supports_fast_packet
        self._validated = validated
        self._identity_verified_at_end = identity_verified_at_end
        self._end_raises = end_raises
        self._allow_short_reads = allow_short_reads
        self.begin_calls: list[tuple[tuple, dict]] = []
        self.end_retry_calls = 0
        self.end_calls = 0
        self.discard_calls = 0
        self.mem: dict[int, bytes] = {}
        self.mod: dict[int, bytes] = {}

    def begin(self, *args, **kwargs):
        self.begin_calls.append((args, kwargs))
        self.packet_id = 1

    def discard(self):
        self.discard_calls += 1
        self.packet_id = None

    def end_retry(self):
        self.end_retry_calls += 1
        self.packet_id = None
        if self._end_raises is not None:
            raise self._end_raises
        return {
            'validated': self._validated,
            'identity_and_file_verified_at_end': self._identity_verified_at_end,
        }

    def end(self):
        self.end_calls += 1
        self.packet_id = None
        if self._end_raises is not None:
            raise self._end_raises
        return {
            'validated': self._validated,
            'identity_and_file_verified_at_end': self._identity_verified_at_end,
        }

    def module_batch(self, items):
        out = []
        for rva, size in items:
            raw = self.mod.get(rva, b'\x00' * size)
            out.append(raw[:size])
        return out

    def read(self, addr, size, *_args):
        raw = self.mem.get(addr)
        if raw is None:
            for base_addr, buf in self.mem.items():
                if base_addr <= addr and addr + size <= base_addr + len(buf):
                    off = addr - base_addr
                    return buf[off:off + size]
            raise ValueError(f'unmapped {hex(addr)} len={size}')
        if not self._allow_short_reads and len(raw) < size:
            raise ValueError(f'unmapped {hex(addr)} len={size}')
        return raw[:size]

    def read_batch(self, items):
        return [self.read(addr, size) for addr, size, *_rest in items]


class DssNativeReaderTests(unittest.TestCase):
    def test_decode_xor_float(self) -> None:
        encoded = _encode_xor_float(3000000.0, key=0xABCDEF01)
        self.assertEqual(decode_xor_float(encoded), 3000000.0)
        self.assertIsNone(decode_xor_float(-1))

    def test_fail_closed_unknown_build_and_open_packet(self) -> None:
        self.assertIsNone(read_dss_native_state(_FakeMemorySession(build_id='f' * 64)))
        self.assertIsNone(read_dss_native_state(_FakeMemorySession(packet_id=3)))

    def test_bad_saa_activity_vtable_returns_none(self) -> None:
        sess = _FakeMemorySession()
        saa_slab = 0x20000000
        probe_slab = 0x21000000
        sess.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', probe_slab)
        sess.mem[saa_slab + 0x80] = bytearray(0x130)
        self.assertIsNone(read_dss_native_state(sess))
        self.assertEqual(sess.discard_calls, 1)
        self.assertEqual(sess.end_retry_calls, 0)
        self.assertIsNone(sess.packet_id)

    def test_scans_all_20_probe_slots_and_reads_slot_1(self) -> None:
        sess = _FakeMemorySession()
        base = sess.module_base
        saa_slab = 0x20000000
        probe_slab = 0x21000000
        cam_ptr = 0x22000000

        sess.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', probe_slab)

        saa_buf = bytearray(0x130)
        struct.pack_into('<Q', saa_buf, 0x00, base + RECIPE.saa_activity_vtable_rva)
        struct.pack_into('<Q', saa_buf, 0xF0, 0x58004E120004B48)
        saa_buf[0xF8] = 1
        saa_buf[0xF9] = 1
        struct.pack_into('<i', saa_buf, 0x110, 2)
        saa_buf[0x118] = 1
        sess.mem[saa_slab + 0x80] = bytes(saa_buf)

        # Slot 0 is a freelist pointer; slot 1 is the active ProbeMgr.
        for i in range(RECIPE.probe_mgr_slot_count):
            addr = probe_slab + 0x80 + i * RECIPE.probe_mgr_slot_stride
            if i == 1:
                pm = bytearray(RECIPE.probe_mgr_slot_stride)
                struct.pack_into('<Q', pm, 0x00, base + RECIPE.probe_mgr_vtable_rva)
                struct.pack_into('<Q', pm, 0x70, base + RECIPE.probe_mgr_ammo_vtable_rva)
                struct.pack_into('<Q', pm, 0xA8, base + RECIPE.probe_mgr_saacomp_vtable_rva)
                struct.pack_into('<I', pm, 0x4A0, 2)
                struct.pack_into('<Q', pm, 0x570, _encode_xor_float(3000000.0))
                struct.pack_into('<Q', pm, 0x608, cam_ptr)
                struct.pack_into('<Q', pm, 0x638, 1)
                struct.pack_into('<I', pm, 0x774, 3)
                pm[0x77D] = 0
                sess.mem[addr] = bytes(pm)
            else:
                sess.mem[addr] = struct.pack('<Q', addr + RECIPE.probe_mgr_slot_stride)

        cam = bytearray(0x30)
        cam[0x24] = 1  # back view
        sess.mem[cam_ptr] = bytes(cam)

        snap = read_dss_native_state(sess)
        self.assertIsNotNone(snap)
        self.assertEqual(sess.begin_calls, [((256, 1200), {'fast': True})])
        self.assertEqual(sess.end_retry_calls, 1)
        self.assertEqual(sess.end_calls, 0)
        self.assertEqual(sess.discard_calls, 0)
        self.assertIsNone(sess.packet_id)
        self.assertTrue(snap.active)
        self.assertEqual(snap.target_body_id, 0x58004E120004B48)
        self.assertTrue(snap.has_target)
        self.assertTrue(snap.ui_visible)
        self.assertEqual(snap.active_filter_idx, 2)
        self.assertTrue(snap.filter_initialized)
        self.assertEqual(snap.probe_mgr_slot, 1)
        self.assertEqual(snap.remaining_probes, 2)
        self.assertEqual(snap.total_probes, 3)
        self.assertFalse(snap.is_ring)
        self.assertEqual(snap.max_launch_speed_m_s, 3000000.0)
        self.assertEqual(snap.planet_side, 1)
        self.assertEqual(snap.active_probes_count, 1)

    def test_mismatched_sub_vtable_fails_closed_for_probe_mgr(self) -> None:
        sess = _FakeMemorySession()
        base = sess.module_base
        saa_slab = 0x20000000
        probe_slab = 0x21000000
        sess.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', probe_slab)

        saa_buf = bytearray(0x130)
        struct.pack_into('<Q', saa_buf, 0x00, base + RECIPE.saa_activity_vtable_rva)
        sess.mem[saa_slab + 0x80] = bytes(saa_buf)

        for i in range(RECIPE.probe_mgr_slot_count):
            addr = probe_slab + 0x80 + i * RECIPE.probe_mgr_slot_stride
            pm = bytearray(RECIPE.probe_mgr_slot_stride)
            if i == 0:
                struct.pack_into('<Q', pm, 0x00, base + RECIPE.probe_mgr_vtable_rva)
                struct.pack_into('<Q', pm, 0x70, base + 0xDEAD)  # bad ammo vtable
                struct.pack_into('<Q', pm, 0xA8, base + RECIPE.probe_mgr_saacomp_vtable_rva)
                struct.pack_into('<I', pm, 0x4A0, 3)
                struct.pack_into('<I', pm, 0x774, 3)
            sess.mem[addr] = bytes(pm)

        snap = read_dss_native_state(sess)
        self.assertIsNotNone(snap)
        self.assertIsNone(snap.probe_mgr_slot)
        self.assertIsNone(snap.remaining_probes)

    def _build_valid_saa_session(self, **kwargs) -> _FakeMemorySession:
        sess = _FakeMemorySession(**kwargs)
        saa_slab = 0x20000000
        sess.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', 0)
        saa_buf = bytearray(0x130)
        struct.pack_into('<Q', saa_buf, 0x00, sess.module_base + RECIPE.saa_activity_vtable_rva)
        sess.mem[saa_slab + 0x80] = bytes(saa_buf)
        return sess

    def test_unvalidated_or_anchor_changed_end_fails_closed(self) -> None:
        sess_unval = self._build_valid_saa_session(validated=False)
        self.assertIsNone(read_dss_native_state(sess_unval))
        self.assertEqual(sess_unval.end_retry_calls, 1)

        sess_bad_id = self._build_valid_saa_session(validated=True, identity_verified_at_end=False)
        self.assertIsNone(read_dss_native_state(sess_bad_id))
        self.assertEqual(sess_bad_id.end_retry_calls, 1)

        sess_anchor = self._build_valid_saa_session(end_raises=PacketAnchorChanged(1, 'anchor_changed'))
        self.assertIsNone(read_dss_native_state(sess_anchor))
        self.assertEqual(sess_anchor.end_retry_calls, 1)

    def test_non_fast_session_opens_without_fast_flag(self) -> None:
        sess = self._build_valid_saa_session(supports_fast_packet=False)
        snap = read_dss_native_state(sess)
        self.assertIsNotNone(snap)
        self.assertEqual(sess.begin_calls, [((256, 1200), {})])
        self.assertEqual(sess.end_retry_calls, 1)
        self.assertEqual(sess.discard_calls, 0)

    def test_truncated_reads_fail_closed_and_discard_packet(self) -> None:
        base = 0x7FF670EA0000
        saa_slab = 0x20000000
        probe_slab = 0x21000000
        cam_ptr = 0x22000000

        # 1. Truncated SAAModeActivity buffer
        sess_saa = _FakeMemorySession(module_base=base, allow_short_reads=True)
        sess_saa.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess_saa.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', 0)
        sess_saa.mem[saa_slab + 0x80] = struct.pack('<Q', base + RECIPE.saa_activity_vtable_rva)
        self.assertIsNone(read_dss_native_state(sess_saa))
        self.assertEqual(sess_saa.discard_calls, 1)
        self.assertEqual(sess_saa.end_retry_calls, 0)

        # 2. Truncated ProbeMgr buffer
        sess_pm = _FakeMemorySession(module_base=base, allow_short_reads=True)
        sess_pm.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess_pm.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', probe_slab)
        saa_buf = bytearray(0x130)
        struct.pack_into('<Q', saa_buf, 0x00, base + RECIPE.saa_activity_vtable_rva)
        sess_pm.mem[saa_slab + 0x80] = bytes(saa_buf)
        for i in range(RECIPE.probe_mgr_slot_count):
            addr = probe_slab + 0x80 + i * RECIPE.probe_mgr_slot_stride
            if i == 0:
                sess_pm.mem[addr] = struct.pack('<Q', base + RECIPE.probe_mgr_vtable_rva)
            else:
                sess_pm.mem[addr] = struct.pack('<Q', addr + RECIPE.probe_mgr_slot_stride)
        self.assertIsNone(read_dss_native_state(sess_pm))
        self.assertEqual(sess_pm.discard_calls, 1)
        self.assertEqual(sess_pm.end_retry_calls, 0)

        # 3. Truncated camera buffer (len <= _PM_CAMERA_SIDE)
        sess_cam = _FakeMemorySession(module_base=base, allow_short_reads=True)
        sess_cam.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess_cam.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', probe_slab)
        sess_cam.mem[saa_slab + 0x80] = bytes(saa_buf)
        for i in range(RECIPE.probe_mgr_slot_count):
            addr = probe_slab + 0x80 + i * RECIPE.probe_mgr_slot_stride
            if i == 0:
                pm = bytearray(RECIPE.probe_mgr_slot_stride)
                struct.pack_into('<Q', pm, 0x00, base + RECIPE.probe_mgr_vtable_rva)
                struct.pack_into('<Q', pm, 0x70, base + RECIPE.probe_mgr_ammo_vtable_rva)
                struct.pack_into('<Q', pm, 0xA8, base + RECIPE.probe_mgr_saacomp_vtable_rva)
                struct.pack_into('<Q', pm, 0x608, cam_ptr)
                sess_cam.mem[addr] = bytes(pm)
            else:
                sess_cam.mem[addr] = struct.pack('<Q', addr + RECIPE.probe_mgr_slot_stride)
        sess_cam.mem[cam_ptr] = b'\x00' * 0x10
        self.assertIsNone(read_dss_native_state(sess_cam))
        self.assertEqual(sess_cam.discard_calls, 1)
        self.assertEqual(sess_cam.end_retry_calls, 0)

    def test_reads_body_map_impacts_camera_xform_and_planet_frame_with_cache(self) -> None:
        sess = _FakeMemorySession()
        base = sess.module_base
        saa_slab = 0x20000000
        probe_slab = 0x21000000
        cam_side_ptr = 0x22000000
        cam_xf_ptr = 0x23000000
        own_xf_ptr = 0x24000000
        map_buf_ptr = 0x25000000
        imp_buf_ptr = 0x26000000
        ssm_ptr = 0x27000000
        buckets_ptr = 0x28000000
        node_ptr = 0x29000000
        model_ptr = 0x2A000000
        places_ptr = 0x2B000000
        descs_ptr = 0x2C000000
        planet_desc_ptr = 0x2D000000
        ring_desc_ptr = 0x2E000000

        sys_addr = 83919573698
        target_bid = (11 << 55) | sys_addr
        ring_bid = (12 << 55) | sys_addr
        n_buckets = 17
        bucket_idx = hash_star_system_address(sys_addr) % n_buckets

        sess.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', probe_slab)

        saa_buf = bytearray(0x130)
        struct.pack_into('<Q', saa_buf, 0x00, base + RECIPE.saa_activity_vtable_rva)
        struct.pack_into('<Q', saa_buf, 0xF0, target_bid)
        saa_buf[0xF8] = 1
        saa_buf[0xF9] = 1
        sess.mem[saa_slab + 0x80] = bytes(saa_buf)

        # Build ProbeMgr with all extended pointers.
        pm = bytearray(RECIPE.probe_mgr_slot_stride)
        struct.pack_into('<Q', pm, 0x00, base + RECIPE.probe_mgr_vtable_rva)
        struct.pack_into('<Q', pm, 0x70, base + RECIPE.probe_mgr_ammo_vtable_rva)
        struct.pack_into('<Q', pm, 0xA8, base + RECIPE.probe_mgr_saacomp_vtable_rva)
        struct.pack_into('<Q', pm, 0x148, ssm_ptr)
        struct.pack_into('<Q', pm, 0x1B8, cam_xf_ptr)
        struct.pack_into('<Q', pm, 0x248, own_xf_ptr)
        struct.pack_into('<I', pm, 0x4A0, 3)
        struct.pack_into('<Q', pm, 0x570, _encode_xor_float(3000000.0))
        struct.pack_into('<Q', pm, 0x608, cam_side_ptr)
        struct.pack_into('<Q', pm, 0x638, 0)
        struct.pack_into('<QQQ', pm, 0x698, 2, 16, map_buf_ptr)
        struct.pack_into('<I', pm, 0x774, 3)
        sess.mem[probe_slab + 0x80] = bytes(pm)
        for i in range(1, RECIPE.probe_mgr_slot_count):
            addr = probe_slab + 0x80 + i * RECIPE.probe_mgr_slot_stride
            sess.mem[addr] = struct.pack('<Q', addr + RECIPE.probe_mgr_slot_stride)

        sess.mem[cam_side_ptr] = bytes(0x30)

        # Camera right-handed basis at +0x78..+0xA4 (identity: R=X, U=Y, F=Z)
        cam_xf = bytearray(0xB0)
        struct.pack_into('<Q', cam_xf, 0x00, base + RECIPE.camera_vtable_rva)
        struct.pack_into('<3f', cam_xf, 0x78, 1.0, 0.0, 0.0)
        struct.pack_into('<3f', cam_xf, 0x88, 0.0, 1.0, 0.0)
        struct.pack_into('<3f', cam_xf, 0x98, 0.0, 0.0, 1.0)
        sess.mem[cam_xf_ptr] = bytes(cam_xf)

        # Own xform (primary mat at +0x188, flag +0x410 = 1)
        own_xf = bytearray(0x418)
        struct.pack_into('<Q', own_xf, 0x00, base + RECIPE.xform_dynamic_vtable_rva)
        struct.pack_into('<3f', own_xf, 0x188, 1.0, 0.0, 0.0)
        struct.pack_into('<3f', own_xf, 0x198, 0.0, 1.0, 0.0)
        struct.pack_into('<3f', own_xf, 0x1A8, 0.0, 0.0, 1.0)
        struct.pack_into('<3f', own_xf, 0x1B8, 0.0, 0.0, 0.0)
        own_xf[0x410] = 1
        sess.mem[own_xf_ptr] = bytes(own_xf)

        # Body map with 16-byte aligned bitset (cap=16 -> bs16=0x10)
        # bucket[5] = mapped ring, bucket[12] = active planet with 2 impacts
        map_buf = bytearray(0x10 + 16 * 0x1A0)
        struct.pack_into('<Q', map_buf, 0x00, (1 << 5) | (1 << 12))
        r_eo = 0x10 + 5 * 0x1A0
        struct.pack_into('<Q', map_buf, r_eo, ring_bid)
        struct.pack_into('<f', map_buf, r_eo + 0x30, 1.0)
        map_buf[r_eo + 0x41] = 1
        p_eo = 0x10 + 12 * 0x1A0
        struct.pack_into('<Q', map_buf, p_eo, target_bid)
        struct.pack_into('<QQ', map_buf, p_eo + 0x20, 2, imp_buf_ptr)
        struct.pack_into('<f', map_buf, p_eo + 0x30, 0.68273)
        map_buf[p_eo + 0x41] = 0
        sess.mem[map_buf_ptr] = bytes(map_buf)

        imp_buf = bytearray(2 * 0xC0)
        struct.pack_into('<3d', imp_buf, 0x70, 0.0, 0.0, -77058528.0)
        struct.pack_into('<f', imp_buf, 0xA0, 0.057507)
        struct.pack_into('<f', imp_buf, 0xB0, 12.5)
        struct.pack_into('<3d', imp_buf, 0xC0 + 0x70, 77058528.0, 0.0, 0.0)
        struct.pack_into('<f', imp_buf, 0xC0 + 0xA0, 0.057507)
        struct.pack_into('<f', imp_buf, 0xC0 + 0xB0, 3.0)
        sess.mem[imp_buf_ptr] = bytes(imp_buf)

        # StarSystemManager -> hash node -> StarSystemModel (2 entries: row0=planet, row1=ring)
        sess.mem[ssm_ptr] = struct.pack('<Q', base + RECIPE.star_system_mgr_vtable_rva)
        sess.mem[ssm_ptr + 0x220] = struct.pack('<QQ', buckets_ptr, n_buckets)
        slot_addr = buckets_ptr + bucket_idx * 8
        sess.mem[slot_addr] = struct.pack('<Q', node_ptr)
        sess.mem[node_ptr] = struct.pack('<QQQQ', slot_addr, sys_addr, 0, model_ptr)

        hdr = bytearray(0x3B0)
        struct.pack_into('<Q', hdr, 0x380, 2)
        struct.pack_into('<Q', hdr, 0x388, places_ptr)
        struct.pack_into('<Q', hdr, 0x3A0, 2)
        struct.pack_into('<Q', hdr, 0x3A8, descs_ptr)
        sess.mem[model_ptr] = bytes(hdr)

        descs = bytearray(2 * 0x10)
        struct.pack_into('<IIQ', descs, 0x00, 1, 1, planet_desc_ptr)
        struct.pack_into('<IIQ', descs, 0x10, 0, 0, ring_desc_ptr)
        sess.mem[descs_ptr] = bytes(descs)

        p_desc_hdr = bytearray(0x30)
        struct.pack_into('<Q', p_desc_hdr, 0x00, base + 0x55F77B8)
        struct.pack_into('<Q', p_desc_hdr, 0x18, target_bid)
        struct.pack_into('<I', p_desc_hdr, 0x20, 2)
        sess.mem[planet_desc_ptr] = bytes(p_desc_hdr)
        sess.mem[planet_desc_ptr + 0x710] = struct.pack('<d', 77058530.4)

        r_desc_hdr = bytearray(0x30)
        struct.pack_into('<Q', r_desc_hdr, 0x18, ring_bid)
        struct.pack_into('<I', r_desc_hdr, 0x20, 3)
        sess.mem[ring_desc_ptr] = bytes(r_desc_hdr)
        sess.mem[ring_desc_ptr + 0x450] = struct.pack('<d', 147298800.0)
        sess.mem[ring_desc_ptr + 0x470] = struct.pack('<d', 321134800.0)

        p_place = bytearray(0x180)
        struct.pack_into('<3d', p_place, 0x100, 1.0, 0.0, 0.0)
        struct.pack_into('<3d', p_place, 0x120, 0.0, 1.0, 0.0)
        struct.pack_into('<3d', p_place, 0x140, 0.0, 0.0, 1.0)
        struct.pack_into('<3d', p_place, 0x160, 0.0, 0.0, 620000000.0)
        sess.mem[places_ptr] = bytes(p_place)

        r_place = bytearray(0x180)
        struct.pack_into('<3d', r_place, 0x120, 0.0, 1.0, 0.0)
        sess.mem[places_ptr + 0x180] = bytes(r_place)

        cache = DssSystemCache()
        snap = read_dss_native_state(sess, cache=cache)
        self.assertIsNotNone(snap)
        self.assertAlmostEqual(snap.native_coverage, 0.68273, places=4)
        self.assertFalse(snap.native_mapped)
        self.assertEqual(len(snap.probe_impacts), 2)
        self.assertEqual(snap.probe_impacts[0].unit_local, (0.0, 0.0, -1.0))
        self.assertAlmostEqual(snap.probe_impacts[0].frac_area, 0.057507, places=5)
        self.assertAlmostEqual(snap.probe_impacts[1].elapsed_s, 3.0, places=2)
        self.assertEqual(snap.camera_axes, ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))
        self.assertEqual(snap.ship_axes, ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))
        self.assertIsNotNone(snap.planet_frame)
        self.assertAlmostEqual(snap.planet_frame.radius_m, 77058530.4, places=1)
        self.assertEqual(snap.planet_frame.planet_dir_world, (0.0, 0.0, 1.0))
        self.assertEqual(len(snap.planet_frame.rings), 1)
        self.assertTrue(snap.planet_frame.rings[0].is_mapped)
        self.assertEqual(snap.to_record()['mapped_rings_count'], 1)
        # Descriptor cache populated
        self.assertIsNotNone(cache.key)
        self.assertIn(target_bid, cache.body_rows)

        # Second call reuses cache cleanly
        snap2 = read_dss_native_state(sess, cache=cache)
        self.assertIsNotNone(snap2)
        self.assertEqual(snap2.planet_frame, snap.planet_frame)

    def test_planet_frame_composes_body_spin_mat1_with_orbital_mat2(self) -> None:
        import math

        sess = _FakeMemorySession()
        base = sess.module_base
        saa_slab = 0x20000000
        probe_slab = 0x21000000
        cam_side_ptr = 0x22000000
        own_xf_ptr = 0x24000000
        ssm_ptr = 0x27000000
        buckets_ptr = 0x28000000
        node_ptr = 0x29000000
        model_ptr = 0x2A000000
        places_ptr = 0x2B000000
        descs_ptr = 0x2C000000
        planet_desc_ptr = 0x2D000000

        sys_addr = 83919573698
        target_bid = (25 << 55) | sys_addr
        n_buckets = 17
        bucket_idx = hash_star_system_address(sys_addr) % n_buckets

        sess.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', probe_slab)

        saa_buf = bytearray(0x130)
        struct.pack_into('<Q', saa_buf, 0x00, base + RECIPE.saa_activity_vtable_rva)
        struct.pack_into('<Q', saa_buf, 0xF0, target_bid)
        saa_buf[0xF8] = 1
        saa_buf[0xF9] = 1
        sess.mem[saa_slab + 0x80] = bytes(saa_buf)

        pm = bytearray(RECIPE.probe_mgr_slot_stride)
        struct.pack_into('<Q', pm, 0x00, base + RECIPE.probe_mgr_vtable_rva)
        struct.pack_into('<Q', pm, 0x70, base + RECIPE.probe_mgr_ammo_vtable_rva)
        struct.pack_into('<Q', pm, 0xA8, base + RECIPE.probe_mgr_saacomp_vtable_rva)
        struct.pack_into('<Q', pm, 0x148, ssm_ptr)
        struct.pack_into('<Q', pm, 0x248, own_xf_ptr)
        struct.pack_into('<Q', pm, 0x608, cam_side_ptr)
        sess.mem[probe_slab + 0x80] = bytes(pm)
        for i in range(1, RECIPE.probe_mgr_slot_count):
            addr = probe_slab + 0x80 + i * RECIPE.probe_mgr_slot_stride
            sess.mem[addr] = struct.pack('<Q', addr + RECIPE.probe_mgr_slot_stride)

        sess.mem[cam_side_ptr] = bytes(0x30)
        own_xf = bytearray(0x418)
        struct.pack_into('<Q', own_xf, 0x00, base + RECIPE.xform_dynamic_vtable_rva)
        struct.pack_into('<3f', own_xf, 0x188, 1.0, 0.0, 0.0)
        struct.pack_into('<3f', own_xf, 0x198, 0.0, 1.0, 0.0)
        struct.pack_into('<3f', own_xf, 0x1A8, 0.0, 0.0, 1.0)
        struct.pack_into('<3f', own_xf, 0x1B8, 0.0, 0.0, 0.0)
        own_xf[0x410] = 1
        sess.mem[own_xf_ptr] = bytes(own_xf)

        sess.mem[ssm_ptr] = struct.pack('<Q', base + RECIPE.star_system_mgr_vtable_rva)
        sess.mem[ssm_ptr + 0x220] = struct.pack('<QQ', buckets_ptr, n_buckets)
        slot_addr = buckets_ptr + bucket_idx * 8
        sess.mem[slot_addr] = struct.pack('<Q', node_ptr)
        sess.mem[node_ptr] = struct.pack('<QQQQ', slot_addr, sys_addr, 0, model_ptr)

        hdr = bytearray(0x3B0)
        struct.pack_into('<Q', hdr, 0x380, 1)
        struct.pack_into('<Q', hdr, 0x388, places_ptr)
        struct.pack_into('<Q', hdr, 0x3A0, 1)
        struct.pack_into('<Q', hdr, 0x3A8, descs_ptr)
        sess.mem[model_ptr] = bytes(hdr)
        sess.mem[descs_ptr] = struct.pack('<IIQ', 0, 0, planet_desc_ptr)

        p_desc_hdr = bytearray(0x30)
        struct.pack_into('<Q', p_desc_hdr, 0x00, base + 0x55F77B8)
        struct.pack_into('<Q', p_desc_hdr, 0x18, target_bid)
        struct.pack_into('<I', p_desc_hdr, 0x20, 2)
        sess.mem[planet_desc_ptr] = bytes(p_desc_hdr)
        sess.mem[planet_desc_ptr + 0x710] = struct.pack('<d', 72380802.6)

        # Case 1: Live 21 Eridani ABCD 4 Mat1 (+0x80) with identity Mat2 (+0x100).
        p_place = bytearray(0x180)
        struct.pack_into('<3d', p_place, 0x80, 0.13137, -0.47605, 0.86955)
        struct.pack_into('<3d', p_place, 0xA0, 0.0, 0.87715, 0.48022)
        struct.pack_into('<3d', p_place, 0xC0, -0.99133, -0.06309, 0.11523)
        struct.pack_into('<3d', p_place, 0x100, 1.0, 0.0, 0.0)
        struct.pack_into('<3d', p_place, 0x120, 0.0, 1.0, 0.0)
        struct.pack_into('<3d', p_place, 0x140, 0.0, 0.0, 1.0)
        struct.pack_into('<3d', p_place, 0x160, -377160000.0, -291848000.0, -200790000.0)
        sess.mem[places_ptr] = bytes(p_place)

        snap = read_dss_native_state(sess)
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.planet_frame)
        py = snap.planet_frame.planet_axes_world[1]
        for got, exp in zip(py, (0.0, 0.87715, 0.48022)):
            self.assertAlmostEqual(got, exp, delta=0.005)
        # Live ABCD 4 front-center impact aligns within 5 deg of -planet_dir_world after composition.
        front = tuple(-c for c in snap.planet_frame.planet_dir_world)
        ax0, ax1, ax2 = snap.planet_frame.planet_axes_world
        u = (0.240, 0.692, -0.681)
        raw_q = tuple(u[0] * ax0[i] + u[1] * ax1[i] + u[2] * ax2[i] for i in range(3))
        qm = math.sqrt(sum(c * c for c in raw_q))
        qw = tuple(c / qm for c in raw_q)
        inc_deg = math.degrees(math.acos(max(-1.0, min(1.0, sum(a * b for a, b in zip(qw, front))))))
        self.assertLess(inc_deg, 5.5)

        # Case 2: Non-identity Mat1 (+0x80) composed with non-identity Mat2 (+0x100).
        a1, a2 = math.radians(28.7), math.radians(40.0)
        c1, s1 = math.cos(a1), math.sin(a1)
        c2, s2 = math.cos(a2), math.sin(a2)
        p_place2 = bytearray(0x180)
        # Mat1 = rotation around X by a1
        struct.pack_into('<3d', p_place2, 0x80, 1.0, 0.0, 0.0)
        struct.pack_into('<3d', p_place2, 0xA0, 0.0, c1, s1)
        struct.pack_into('<3d', p_place2, 0xC0, 0.0, -s1, c1)
        # Mat2 = rotation around Z by a2
        struct.pack_into('<3d', p_place2, 0x100, c2, s2, 0.0)
        struct.pack_into('<3d', p_place2, 0x120, -s2, c2, 0.0)
        struct.pack_into('<3d', p_place2, 0x140, 0.0, 0.0, 1.0)
        struct.pack_into('<3d', p_place2, 0x160, 0.0, 0.0, 500000000.0)
        sess.mem[places_ptr] = bytes(p_place2)

        snap2 = read_dss_native_state(sess)
        self.assertIsNotNone(snap2)
        self.assertIsNotNone(snap2.planet_frame)
        py2 = snap2.planet_frame.planet_axes_world[1]
        for got, exp in zip(py2, (-c1 * s2, c1 * c2, s1)):
            self.assertAlmostEqual(got, exp, places=5)

    def test_unvalidated_packet_does_not_mutate_dss_system_cache_and_small_cap_bitset(self):
        from native.hubs.universe.dss_reader import _read_probe_body_map

        sess = _FakeMemorySession()
        base = sess.module_base
        saa_slab = 0x200000000
        probe_slab = 0x200100000
        cam_side_ptr = 0x200200000
        own_xf_ptr = 0x200300000
        ssm_ptr = 0x200400000
        buckets_ptr = 0x200500000
        node_ptr = 0x200600000
        model_ptr = 0x200700000
        places_ptr = 0x200800000
        descs_ptr = 0x200900000
        planet_desc_ptr = 0x200A00000
        bmap_ptr = 0x200B00000

        sys_addr = 83919573698
        target_bid = (28 << 55) | sys_addr
        n_buckets = 64
        bucket_idx = hash_star_system_address(sys_addr) % n_buckets

        sess.mod[RECIPE.saa_activity_pool_rva + 0x30] = struct.pack('<Q', saa_slab)
        sess.mod[RECIPE.probe_mgr_pool_rva + 0x30] = struct.pack('<Q', probe_slab)

        saa_buf = bytearray(0x130)
        struct.pack_into('<Q', saa_buf, 0x00, base + RECIPE.saa_activity_vtable_rva)
        struct.pack_into('<Q', saa_buf, 0xF0, target_bid)
        saa_buf[0xF8] = 1
        saa_buf[0xF9] = 1
        sess.mem[saa_slab + 0x80] = bytes(saa_buf)

        # Small power-of-two capacity (cap=4): bs16 must be 16 (not 0), bucket 0 starts at offset 16.
        pm = bytearray(RECIPE.probe_mgr_slot_stride)
        struct.pack_into('<Q', pm, 0x00, base + RECIPE.probe_mgr_vtable_rva)
        struct.pack_into('<Q', pm, 0x70, base + RECIPE.probe_mgr_ammo_vtable_rva)
        struct.pack_into('<Q', pm, 0xA8, base + RECIPE.probe_mgr_saacomp_vtable_rva)
        struct.pack_into('<Q', pm, 0x148, ssm_ptr)
        struct.pack_into('<Q', pm, 0x248, own_xf_ptr)
        struct.pack_into('<Q', pm, 0x608, cam_side_ptr)
        struct.pack_into('<QQQ', pm, 0x698, 1, 4, bmap_ptr)
        sess.mem[probe_slab + 0x80] = bytes(pm)
        for i in range(1, RECIPE.probe_mgr_slot_count):
            addr = probe_slab + 0x80 + i * RECIPE.probe_mgr_slot_stride
            sess.mem[addr] = struct.pack('<Q', addr + RECIPE.probe_mgr_slot_stride)

        tbuf = bytearray(16 + 4 * 0x1A0)
        struct.pack_into('<Q', tbuf, 0, 1)  # bit 0 occupied
        struct.pack_into('<Q', tbuf, 16 + 0x00, target_bid)
        struct.pack_into('<f', tbuf, 16 + 0x30, 0.75)
        tbuf[16 + 0x41] = 1
        sess.mem[bmap_ptr] = bytes(tbuf)

        sess.mem[cam_side_ptr] = bytes(0x30)
        own_xf = bytearray(0x418)
        struct.pack_into('<Q', own_xf, 0x00, base + RECIPE.xform_dynamic_vtable_rva)
        struct.pack_into('<3f', own_xf, 0x188, 1.0, 0.0, 0.0)
        struct.pack_into('<3f', own_xf, 0x198, 0.0, 1.0, 0.0)
        struct.pack_into('<3f', own_xf, 0x1A8, 0.0, 0.0, 1.0)
        own_xf[0x410] = 1
        sess.mem[own_xf_ptr] = bytes(own_xf)

        sess.mem[ssm_ptr] = struct.pack('<Q', base + RECIPE.star_system_mgr_vtable_rva)
        sess.mem[ssm_ptr + 0x220] = struct.pack('<QQ', buckets_ptr, n_buckets)
        slot_addr = buckets_ptr + bucket_idx * 8
        sess.mem[slot_addr] = struct.pack('<Q', node_ptr)
        sess.mem[node_ptr] = struct.pack('<QQQQ', slot_addr, sys_addr, 0, model_ptr)

        hdr = bytearray(0x3B0)
        struct.pack_into('<Q', hdr, 0x380, 1)
        struct.pack_into('<Q', hdr, 0x388, places_ptr)
        struct.pack_into('<Q', hdr, 0x3A0, 1)
        struct.pack_into('<Q', hdr, 0x3A8, descs_ptr)
        sess.mem[model_ptr] = bytes(hdr)
        sess.mem[descs_ptr] = struct.pack('<IIQ', 0, 0, planet_desc_ptr)

        p_desc_hdr = bytearray(0x30)
        struct.pack_into('<Q', p_desc_hdr, 0x00, base + 0x55F77B8)
        struct.pack_into('<Q', p_desc_hdr, 0x18, target_bid)
        struct.pack_into('<I', p_desc_hdr, 0x20, 2)
        sess.mem[planet_desc_ptr] = bytes(p_desc_hdr)
        sess.mem[planet_desc_ptr + 0x710] = struct.pack('<d', 1_000_000.0)

        p_place = bytearray(0x180)
        struct.pack_into('<3d', p_place, 0x100, 1.0, 0.0, 0.0)
        struct.pack_into('<3d', p_place, 0x120, 0.0, 1.0, 0.0)
        struct.pack_into('<3d', p_place, 0x140, 0.0, 0.0, 1.0)
        struct.pack_into('<3d', p_place, 0x160, 0.0, 0.0, 5_000_000.0)
        sess.mem[places_ptr] = bytes(p_place)

        # 1. Verify cap=4 bitset offset reads bucket 0 cleanly without overlap.
        cov, mapped, _imps, mapped_ids = _read_probe_body_map(sess, probe_slab + 0x80, bytes(pm), target_bid)
        self.assertAlmostEqual(cov or 0.0, 0.75, places=4)
        self.assertTrue(mapped)
        self.assertIn(target_bid, mapped_ids)

        # 2. Unvalidated packet reaches _finish_packet and MUST leave DssSystemCache empty.
        cache = DssSystemCache()
        sess._validated = False
        sess._identity_verified_at_end = False
        self.assertIsNone(read_dss_native_state(sess, cache=cache))
        self.assertEqual(sess.discard_calls, 0)
        self.assertEqual(sess.end_calls + sess.end_retry_calls, 1)
        self.assertIsNone(cache.key)
        self.assertEqual(cache.body_rows, {})
        self.assertEqual(cache.ring_rows_by_parent, {})

        # 3. Subsequent validated packet succeeds and commits DssSystemCache.
        sess._validated = True
        sess._identity_verified_at_end = True
        snap = read_dss_native_state(sess, cache=cache)
        self.assertIsNotNone(snap)
        self.assertIsNotNone(snap.planet_frame)
        self.assertIsNotNone(cache.key)
        self.assertIn(target_bid, cache.body_rows)


if __name__ == '__main__':
    unittest.main()
