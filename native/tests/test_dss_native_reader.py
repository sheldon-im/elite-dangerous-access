"""Offline unit tests for native.hubs.universe.dss_reader (SAAModeActivity & ProbeMgr pools)."""
from __future__ import annotations

import struct
import unittest

from native.collector.packet_session import PacketAnchorChanged
from native.hubs.universe.dss_reader import (
    KNOWN_DSS_RECIPES_BY_BUILD,
    decode_xor_float,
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
        if raw is None or (not self._allow_short_reads and len(raw) < size):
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
        self.assertEqual(sess.begin_calls, [((48, 600), {'fast': True})])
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
        self.assertEqual(sess.begin_calls, [((48, 600), {})])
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


if __name__ == '__main__':
    unittest.main()
