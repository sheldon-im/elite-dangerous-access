"""Offline regression tests for radar batch-fault fallback and post-scan cooldown guards."""
from __future__ import annotations

import struct
import unittest
from unittest import mock

from elite_access.i18n import use_language
from elite_access.native_client import NativeReadError
from native.collision_bridge import CollisionBridgeCache, read_collision_spatial
from native.docking_bridge import DockingBridgeCache, read_docking_pad_state
from native.menu_watch_probe import PacketAnchorChanged
from native.radar_bridge import (
    RADAR_INST_READ_SIZE,
    RADAR_VIEWS_OFFSET,
    RADAR_VISIBLE_OFFSET,
    RADAR_VISIBLE_OFFSET_BY_BUILD,
    RadarBridgeCache,
    VIEW_PAIRS_OFFSET,
    radar_visible_offset,
    read_radar_snapshot,
)
from native.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD
from native.ship_state.hub import ShipStateHub

BUILD_ID = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
RADAR_VT = KNOWN_SINGLETON_VTABLES_BY_BUILD[BUILD_ID]['RadarRenderSystem']


class _TwoViewBatchFaultSession:
    """Fake RadarRenderSystem session where view 0 is visible and view 1 faults in read_batch."""

    def __init__(self, *, batch_exc: Exception, game: dict) -> None:
        self.build_id = BUILD_ID
        self.module_base = 0x7FF600000000
        self.game = dict(game)
        self.supports_vtable_scan = True
        self.supports_read_batch = True
        self.max_read_batch_items = 64
        self.effective_max_batch_bytes = 32768
        self.max_read_batch_line_chars = 3960
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self._next_packet_id = 1
        self.batch_exc = batch_exc
        self.batch_calls = 0
        self.scan_calls = 0
        self.discard_calls = 0

        self.sys_addr = 0x200000
        self.views_arr = 0x210000
        self.view0 = 0x220000
        self.view1 = 0x220100
        self.pairs0 = 0x230000
        self.pairs1 = 0x230100
        self.rinst0 = 0x240000
        self.rinst1 = 0x240400
        self.sphere0 = 0x250000

        self.mem: dict[int, bytes] = {}
        sys_buf = bytearray(0x100)
        struct.pack_into('<QQ', sys_buf, RADAR_VIEWS_OFFSET, 2, self.views_arr)
        self.mem[self.sys_addr] = bytes(sys_buf)
        self.mem[self.views_arr] = struct.pack('<2Q', self.view0, self.view1)

        vb0 = bytearray(0x80)
        struct.pack_into('<QQ', vb0, VIEW_PAIRS_OFFSET, 1, self.pairs0)
        self.mem[self.view0] = bytes(vb0)
        self.mem[self.pairs0] = struct.pack('<QQ', 0x235000, self.rinst0)

        vb1 = bytearray(0x80)
        struct.pack_into('<QQ', vb1, VIEW_PAIRS_OFFSET, 1, self.pairs1)
        self.mem[self.view1] = bytes(vb1)
        self.mem[self.pairs1] = struct.pack('<QQ', 0x235100, self.rinst1)

        rinst0_buf = bytearray(RADAR_INST_READ_SIZE)
        rinst0_buf[RADAR_VISIBLE_OFFSET] = 1
        struct.pack_into('<QQQ', rinst0_buf, 0x1E0, 1, 1, self.sphere0)
        self.mem[self.rinst0] = bytes(rinst0_buf)
        self.mem[self.sphere0] = struct.pack('<8f', 1.0, 0.3, 0.0, 1.0, -1.5, -0.2, 2.5, 0.42)

        rinst1_buf = bytearray(RADAR_INST_READ_SIZE)
        rinst1_buf[RADAR_VISIBLE_OFFSET] = 0
        self.mem[self.rinst1] = bytes(rinst1_buf)

    def _slice(self, addr: int, size: int) -> bytes:
        for base, blob in self.mem.items():
            if base <= addr and addr + size <= base + len(blob):
                start = addr - base
                return blob[start:start + size]
        raise NativeReadError('range_not_readable')

    def scan_vtable(self, rva: int, *, max_hits: int = 4, max_ms: int = 3000):
        self.scan_calls += 1
        return [self.sys_addr] if rva == RADAR_VT else []

    def begin(self, max_reads: int, max_ms: int, *, fast: bool = True):
        if self.packet_id is not None:
            raise ValueError('packet_already_open')
        self.packet_id = self._next_packet_id
        self._next_packet_id += 1

    def end_retry(self):
        self.packet_id = None
        return {'validated': True}

    def discard(self):
        self.discard_calls += 1
        self.packet_id = None

    def object_fields(self, addr: int, vt: int, fields):
        if addr != self.sys_addr or vt != RADAR_VT:
            raise NativeReadError('object_vtable_mismatch')
        return {(off, sz): self._slice(addr + off, sz) for off, sz in fields}

    def read(self, addr: int, size: int, *_args) -> bytes:
        return self._slice(addr, size)

    def read_batch(self, requests):
        self.batch_calls += 1
        if any(addr in (self.view1 + VIEW_PAIRS_OFFSET, self.pairs1, self.rinst1) for addr, *_ in requests):
            if isinstance(self.batch_exc, PacketAnchorChanged):
                self.packet_id = None
            raise self.batch_exc
        return [self._slice(addr, size) for addr, size, *_ in requests]


class _AdvancingScanSession:
    """Fake session whose scan_vtable advances a mock monotonic clock by 3.05s."""

    def __init__(self, clock: list[float], *, build_id: str, game: dict, raise_exc: Exception | None = None) -> None:
        self._clock = clock
        self.build_id = build_id
        self.module_base = 0x7FF600000000
        self.identity = {'module_base': hex(self.module_base)}
        self.game = dict(game)
        self.supports_vtable_scan = True
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self.scan_calls = 0
        self._raise_exc = raise_exc

    def scan_vtable(self, _rva: int, *, max_hits: int = 8, max_ms: int = 3000):
        self.scan_calls += 1
        self._clock[0] += 3.05
        if self._raise_exc is not None:
            raise self._raise_exc
        return ()


class RadarScanStallRegressionTests(unittest.TestCase):
    def test_radar_batch_fault_falls_back_sequentially_without_invalidating(self):
        game = {'pid': 55, 'creation': 't0'}
        for exc in (
            PacketAnchorChanged(1, 'read_failed_or_partial'),
            NativeReadError('read_failed_or_partial'),
        ):
            with self.subTest(exc=type(exc).__name__):
                sess = _TwoViewBatchFaultSession(batch_exc=exc, game=game)
                cache = RadarBridgeCache(
                    radar_sys_addr=sess.sys_addr,
                    build_id=BUILD_ID,
                    pid=55,
                    creation='t0',
                    module_base=sess.module_base,
                    radar_vtable_rva=RADAR_VT,
                )
                snap = read_radar_snapshot(sess, game=game, cache=cache, now_mono=10.0)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertTrue(snap.visible)
                self.assertEqual(len(snap.spheres), 1)
                self.assertEqual(cache.radar_sys_addr, sess.sys_addr)
                self.assertEqual(cache.last_view_idx, 0)
                self.assertEqual(cache.last_pair_idx, 0)
                self.assertEqual(sess.scan_calls, 0)
                self.assertEqual(sess.batch_calls, 1)

        with self.subTest(exc='both_attempts_fail_keeps_the_radar_for_a_while'):
            sess = _TwoViewBatchFaultSession(batch_exc=PacketAnchorChanged(1, 'read_failed_or_partial'), game=game)
            orig_read = sess.read

            def _fail_seq(addr, size, *args):
                if addr == sess.rinst0:
                    sess.packet_id = None  # as the real session does
                    raise PacketAnchorChanged(2, 'read_failed_or_partial')
                return orig_read(addr, size, *args)

            sess.read = _fail_seq
            cache = RadarBridgeCache(
                radar_sys_addr=sess.sys_addr,
                build_id=BUILD_ID,
                pid=55,
                creation='t0',
                module_base=sess.module_base,
                radar_vtable_rva=RADAR_VT,
            )
            for now in (10.0, 11.5, 12.9):
                self.assertIsNone(read_radar_snapshot(sess, game=game, cache=cache, now_mono=now))
                self.assertEqual(cache.radar_sys_addr, sess.sys_addr)
            self.assertIsNone(read_radar_snapshot(sess, game=game, cache=cache, now_mono=13.1))
            self.assertIsNone(cache.radar_sys_addr)

    def test_post_scan_cooldown_prevents_back_to_back_3s_stalls_across_bridges(self):
        game = {'pid': 66, 'creation': 't1'}
        clock = [100.0]
        r_sess = _AdvancingScanSession(clock, build_id=BUILD_ID, game=game)
        r_cache = RadarBridgeCache(scan_cooldown_s=3.0)
        with mock.patch('native.radar_bridge.time.monotonic', side_effect=lambda: clock[0]):
            read_radar_snapshot(r_sess, game=game, cache=r_cache, now_mono=None)
            self.assertEqual(r_sess.scan_calls, 1)
            self.assertAlmostEqual(r_cache.last_scan_mono, 103.05, places=2)
            clock[0] += 0.12
            read_radar_snapshot(r_sess, game=game, cache=r_cache, now_mono=None)
            self.assertEqual(r_sess.scan_calls, 1)
            clock[0] += 3.0
            read_radar_snapshot(r_sess, game=game, cache=r_cache, now_mono=None)
            self.assertEqual(r_sess.scan_calls, 2)

        # Invisible-rescan path with handled scan_vtable error inside _scan_radar_candidates
        clock_inv = [150.0]
        inv_sess = _TwoViewBatchFaultSession(batch_exc=NativeReadError('unused'), game=game)
        hidden_rinst = bytearray(RADAR_INST_READ_SIZE)
        hidden_rinst[RADAR_VISIBLE_OFFSET] = 0
        inv_sess.mem[inv_sess.rinst0] = bytes(hidden_rinst)

        def _adv_scan(_rva, *, max_hits=4, max_ms=3000):
            inv_sess.scan_calls += 1
            clock_inv[0] += 3.05
            raise NativeReadError('transient_scan_failure')

        inv_sess.scan_vtable = _adv_scan
        inv_cache = RadarBridgeCache(
            radar_sys_addr=inv_sess.sys_addr,
            build_id=BUILD_ID,
            pid=66,
            creation='t1',
            module_base=inv_sess.module_base,
            radar_vtable_rva=RADAR_VT,
            scan_cooldown_s=3.0,
            invisible_rescan_cooldown_s=8.0,
        )
        with mock.patch('native.radar_bridge.time.monotonic', side_effect=lambda: clock_inv[0]):
            snap_inv = read_radar_snapshot(inv_sess, game=game, cache=inv_cache, now_mono=None)
            self.assertIsNotNone(snap_inv)
            self.assertFalse(snap_inv.visible)
            self.assertEqual(inv_sess.scan_calls, 1)
            self.assertAlmostEqual(inv_cache.last_scan_mono, 153.05, places=2)
            clock_inv[0] += 0.12
            read_radar_snapshot(inv_sess, game=game, cache=inv_cache, now_mono=None)
            self.assertEqual(inv_sess.scan_calls, 1)
            clock_inv[0] += 8.0
            read_radar_snapshot(inv_sess, game=game, cache=inv_cache, now_mono=None)
            self.assertEqual(inv_sess.scan_calls, 2)

        # collision_bridge with exception raised directly inside scan_vtable try/finally
        clock = [200.0]
        c_sess = _AdvancingScanSession(clock, build_id=BUILD_ID, game=game, raise_exc=NativeReadError('scan_boom'))
        c_cache = CollisionBridgeCache(scan_cooldown_s=3.0)
        with mock.patch('native.collision_bridge.time.monotonic', side_effect=lambda: clock[0]):
            read_collision_spatial(c_sess, game=game, cache=c_cache, now_mono=None)
            self.assertEqual(c_sess.scan_calls, 1)
            self.assertAlmostEqual(c_cache.last_scan_mono, 203.05, places=2)
            clock[0] += 0.12
            read_collision_spatial(c_sess, game=game, cache=c_cache, now_mono=None)
            self.assertEqual(c_sess.scan_calls, 1)
            clock[0] += 3.0
            read_collision_spatial(c_sess, game=game, cache=c_cache, now_mono=None)
            self.assertEqual(c_sess.scan_calls, 2)

        # docking_bridge
        clock = [300.0]
        d_sess = _AdvancingScanSession(clock, build_id=BUILD_ID, game=game)
        d_cache = DockingBridgeCache(scan_cooldown_s=3.0)
        with mock.patch('native.docking_bridge.time.monotonic', side_effect=lambda: clock[0]):
            read_docking_pad_state(d_sess, game=game, cache=d_cache, now_mono=None)
            self.assertEqual(d_sess.scan_calls, 1)
            self.assertAlmostEqual(d_cache.last_scan_mono, 303.05, places=2)
            clock[0] += 0.12
            read_docking_pad_state(d_sess, game=game, cache=d_cache, now_mono=None)
            self.assertEqual(d_sess.scan_calls, 1)
            clock[0] += 3.0
            read_docking_pad_state(d_sess, game=game, cache=d_cache, now_mono=None)
            self.assertEqual(d_sess.scan_calls, 2)

    def test_ship_state_hub_sets_8s_invisible_rescan_cooldown(self):
        hub = ShipStateHub()
        self.assertEqual(hub.radar_cache.invisible_rescan_cooldown_s, 8.0)
        hub.invalidate()
        self.assertEqual(hub.radar_cache.invisible_rescan_cooldown_s, 8.0)

    def test_radar_visible_offset_4502_and_fail_closed_unverified_build(self):
        build_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
        vt_4502 = KNOWN_SINGLETON_VTABLES_BY_BUILD[build_4502]['RadarRenderSystem']
        unverified_build = 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'
        self.assertEqual(RADAR_VISIBLE_OFFSET_BY_BUILD[BUILD_ID], 0x2D0)
        self.assertEqual(RADAR_VISIBLE_OFFSET_BY_BUILD[build_4502], 0x2F0)
        self.assertEqual(radar_visible_offset(build_4502), 0x2F0)
        self.assertIsNone(radar_visible_offset(unverified_build))
        self.assertGreater(RADAR_INST_READ_SIZE, 0x2F0)

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                game = {'pid': 77, 'creation': 't4502'}
                sess = _TwoViewBatchFaultSession(batch_exc=NativeReadError('unused'), game=game)
                sess.build_id = build_4502
                sess.object_fields = lambda addr, vt, fields: (
                    {(off, sz): sess._slice(addr + off, sz) for off, sz in fields}
                    if (addr == sess.sys_addr and vt == vt_4502)
                    else (_ for _ in ()).throw(NativeReadError('object_vtable_mismatch'))
                )
                sess.scan_vtable = lambda rva, max_hits=4, max_ms=3000: (
                    setattr(sess, 'scan_calls', sess.scan_calls + 1) or ([sess.sys_addr] if rva == vt_4502 else [])
                )
                live_rinst = bytearray(RADAR_INST_READ_SIZE)
                struct.pack_into('<Q', live_rinst, 0x2D0, 0x00000293C772EE00)
                live_rinst[0x2F0] = 1
                struct.pack_into('<QQQ', live_rinst, 0x1E0, 1, 1, sess.sphere0)
                sess.mem[sess.rinst0] = bytes(live_rinst)
                sess.mem[sess.rinst1] = bytes(RADAR_INST_READ_SIZE)
                cache = RadarBridgeCache(
                    radar_sys_addr=sess.sys_addr,
                    build_id=build_4502,
                    pid=77,
                    creation='t4502',
                    module_base=sess.module_base,
                    radar_vtable_rva=vt_4502,
                )
                snap = read_radar_snapshot(sess, game=game, cache=cache, now_mono=20.0)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertTrue(snap.visible)
                self.assertEqual(snap.raw_visible_byte, 1)
                self.assertEqual(len(snap.spheres), 1)
                self.assertIsNotNone(snap.primary_body)

                paused_rinst = bytearray(RADAR_INST_READ_SIZE)
                struct.pack_into('<Q', paused_rinst, 0x2D0, 0x00000293C772EE60)
                paused_rinst[0x2F0] = 0
                struct.pack_into('<QQQ', paused_rinst, 0x1E0, 1, 1, sess.sphere0)
                sess.mem[sess.rinst0] = bytes(paused_rinst)
                snap_hidden = read_radar_snapshot(sess, game=game, cache=cache, now_mono=20.5)
                self.assertIsNotNone(snap_hidden)
                assert snap_hidden is not None
                self.assertFalse(snap_hidden.visible)
                self.assertEqual(snap_hidden.raw_visible_byte, 0)
                self.assertEqual(snap_hidden.spheres, ())

                u_sess = _TwoViewBatchFaultSession(batch_exc=NativeReadError('unused'), game=game)
                u_sess.build_id = unverified_build
                u_snap = read_radar_snapshot(u_sess, game=game, cache=RadarBridgeCache(), now_mono=21.0)
                self.assertIsNone(u_snap)
                self.assertEqual(u_sess.scan_calls, 0)


if __name__ == '__main__':
    unittest.main()
