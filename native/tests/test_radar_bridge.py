from __future__ import annotations

import struct
from typing import Any
import unittest

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.ship_state.bridges.radar import (
    RADAR_INST_READ_SIZE,
    RADAR_VISIBLE_OFFSET,
    RADAR_VIEWS_OFFSET,
    VIEW_PAIRS_OFFSET,
    RadarBridgeCache,
    classify_blip_affiliation,
    classify_radar_clock,
    classify_radar_elevation,
    compute_star_escape_vector,
    read_radar_snapshot,
)
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD

BUILD_ID = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
RADAR_VT = KNOWN_SINGLETON_VTABLES_BY_BUILD[BUILD_ID]['RadarRenderSystem']


class _FakeSession:
    def __init__(
        self,
        mem: dict[int, bytes],
        hits: list[int],
        *,
        supports_vtable_scan: bool = True,
        game: dict | None = None,
        end_retry_result: dict | None = None,
        raise_on_end_retry: Exception | None = None,
        raise_on_read: Exception | None = None,
        on_end_retry=None,
    ):
        self.mem = dict(mem)
        self.hits = list(hits)
        self.supports_vtable_scan = supports_vtable_scan
        self.build_id = BUILD_ID
        self.module_base = 0x7FF600000000
        self.game = game
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self._next_packet_id = 1
        self.scan_calls = 0
        self.begin_calls = 0
        self.end_calls = 0
        self.end_retry_calls = 0
        self.discard_calls = 0
        self.packet_open = False
        self.end_retry_result = {'validated': True} if end_retry_result is None else end_retry_result
        self.raise_on_end_retry = raise_on_end_retry
        self.raise_on_read = raise_on_read
        self.on_end_retry = on_end_retry

    def scan_vtable(self, rva: int, *, max_hits: int = 4, max_ms: int = 3000):
        if self.packet_id is not None:
            raise ValueError('scan_vtable_forbidden_in_packet')
        self.scan_calls += 1
        return list(self.hits) if rva == RADAR_VT else []

    def begin(self, max_reads: int, max_ms: int, *, fast: bool = True):
        if self.packet_id is not None:
            raise ValueError('packet_already_open')
        self.begin_calls += 1
        self.packet_id = self._next_packet_id
        self._next_packet_id += 1
        self.packet_open = True

    def end(self):
        self.end_calls += 1
        self.packet_id = None
        self.packet_open = False
        return {'validated': True}

    def end_retry(self):
        self.end_retry_calls += 1
        if self.on_end_retry is not None:
            self.on_end_retry()
        if self.raise_on_end_retry is not None:
            exc = self.raise_on_end_retry
            if isinstance(exc, PacketAnchorChanged):
                self.packet_id = None
                self.packet_open = False
            raise exc
        self.packet_id = None
        self.packet_open = False
        return dict(self.end_retry_result)

    def discard(self):
        self.discard_calls += 1
        self.packet_id = None
        self.packet_open = False
        return {'packet_invalidated': True}

    def object_fields(self, addr: int, expected_vt: int, fields):
        assert expected_vt == RADAR_VT
        out = {}
        for off, size in fields:
            out[(off, size)] = self.read(addr + off, size)
        return out

    def read(self, addr: int, size: int, *_args):
        if self.raise_on_read is not None:
            raise self.raise_on_read
        for base, buf in self.mem.items():
            if base <= addr and addr + size <= base + len(buf):
                rel = addr - base
                return buf[rel:rel + size]
        raise KeyError(f'unmapped {hex(addr)}..{hex(addr + size)}')


def _build_radar_mem(
    *,
    visible: bool = True,
    hazard_spheres: list[tuple[float, ...]] = (),
    body_spheres: list[tuple[float, ...]] = (),
    solid_cubes: list[tuple[float, ...]] = (),
    solid_pyramids: list[tuple[float, ...]] = (),
    selected_pyramids: list[tuple[float, ...]] = (),
    target_brackets: list[tuple[float, ...]] = (),
) -> tuple[dict[int, bytes], int]:
    sys_addr = 0x100000
    views_arr = 0x110000
    view_addr = 0x120000
    pairs_arr = 0x130000
    rinst_addr = 0x140000
    next_buf = 0x200000

    mem: dict[int, bytes] = {}
    sys_buf = bytearray(0x100)
    struct.pack_into('<QQ', sys_buf, RADAR_VIEWS_OFFSET, 1, views_arr)
    mem[sys_addr] = bytes(sys_buf)
    mem[views_arr] = struct.pack('<Q', view_addr)

    view_buf = bytearray(0x80)
    struct.pack_into('<QQ', view_buf, VIEW_PAIRS_OFFSET, 1, pairs_arr)
    mem[view_addr] = bytes(view_buf)
    mem[pairs_arr] = struct.pack('<QQ', 0x135000, rinst_addr)

    rinst = bytearray(RADAR_INST_READ_SIZE)
    rinst[RADAR_VISIBLE_OFFSET] = 1 if visible else 0

    def put_bucket(off: int, items: list[tuple[float, ...]], fmt: str):
        nonlocal next_buf
        if not items:
            return
        buf = b''.join(struct.pack(fmt, *it) for it in items)
        mem[next_buf] = buf
        struct.pack_into('<QQQ', rinst, off, len(items), len(items), next_buf)
        next_buf += 0x10000

    put_bucket(0x1F8, list(hazard_spheres), '<8f')
    put_bucket(0x1E0, list(body_spheres), '<8f')
    put_bucket(0x30, list(solid_cubes), '<7f')
    put_bucket(0x60, list(solid_pyramids), '<7f')
    put_bucket(0xA8, list(selected_pyramids), '<7f')
    put_bucket(0x168, list(target_brackets), '<8f')
    mem[rinst_addr] = bytes(rinst)
    return mem, sys_addr


class RadarBridgeTests(unittest.TestCase):
    def test_clock_and_elevation_axes(self):
        self.assertEqual(classify_radar_clock(0.0, 1.0), 12)
        self.assertEqual(classify_radar_clock(1.0, 0.0), 3)
        self.assertEqual(classify_radar_clock(0.0, -1.0), 6)
        self.assertEqual(classify_radar_clock(-1.0, 0.0), 9)
        self.assertEqual(classify_radar_clock(-0.5, -0.5), 8)
        self.assertEqual(classify_radar_elevation(0.0, 0.6, 0.8), 'above')
        self.assertEqual(classify_radar_elevation(0.0, -0.6, 0.8), 'below')
        self.assertEqual(classify_radar_elevation(0.8, 0.05, 0.6), 'level')

    def test_star_escape_vector_geometry(self):
        # Star dead ahead -> pitch up
        vec, code, safe = compute_star_escape_vector(0.05, -0.04, 0.95)
        self.assertFalse(safe)
        self.assertEqual(code, 'up')
        self.assertGreater(vec[1], 0.9)

        # Star at front-left-down -> evade up_right
        vec, code, safe = compute_star_escape_vector(-0.6, -0.5, 0.6)
        self.assertFalse(safe)
        self.assertEqual(code, 'up_right')
        self.assertGreater(vec[0], 0.4)
        self.assertGreater(vec[1], 0.4)

        # Star directly behind -> safe forward_clear
        vec, code, safe = compute_star_escape_vector(0.1, -0.05, -0.92)
        self.assertTrue(safe)
        self.assertEqual(code, 'forward_clear')

    def test_affiliation_classification(self):
        self.assertEqual(classify_blip_affiliation(1.0, 0.118, 0.0, 1.0), 'neutral_orange')
        self.assertEqual(classify_blip_affiliation(0.95, 0.01, 0.01, 1.0), 'hostile_red')
        self.assertEqual(classify_blip_affiliation(0.196, 0.749, 0.0, 1.0), 'ally_green')
        self.assertEqual(classify_blip_affiliation(0.247, 0.247, 0.247, 1.0), 'object_white')
        self.assertEqual(classify_blip_affiliation(1.0, 0.118, 0.0, 0.5), 'unresolved')

    def test_read_radar_snapshot_spheres_and_blips_and_cache(self):
        mem, sys_addr = _build_radar_mem(
            visible=True,
            hazard_spheres=[(1.0, 0.1, 0.0, 1.0, -0.55, -0.45, 0.50, 0.35)],
            body_spheres=[(1.0, 0.5, 0.0, 1.0, 0.80, 0.0, -0.50, 0.12)],
            solid_cubes=[
                (1.0, 0.118, 0.0, 1.0, 0.2, 0.1, 0.6),
                (0.247, 0.247, 0.247, 1.0, -0.3, 0.0, 0.4),
            ],
            solid_pyramids=[(0.95, 0.01, 0.01, 1.0, 0.4, 0.3, 0.5)],
            selected_pyramids=[(0.95, 0.01, 0.01, 1.0, 0.4, 0.3, 0.5)],
        )
        sess = _FakeSession(mem, [sys_addr])
        cache = RadarBridgeCache()
        game = {'pid': 1234, 'creation': 't0'}

        snap = read_radar_snapshot(sess, game=game, cache=cache, now_mono=10.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertTrue(snap.visible)
        self.assertEqual(len(snap.spheres), 2)
        self.assertIsNotNone(snap.primary_body)
        assert snap.primary_body is not None
        self.assertTrue(snap.primary_body.is_hazard)
        self.assertEqual(snap.primary_body.escape_direction_code, 'up_right')
        self.assertEqual(snap.primary_body.clock, 10)
        self.assertEqual(snap.primary_body.elevation, 'below')
        self.assertFalse(snap.primary_body.behind_safe)
        self.assertEqual(len(snap.blips), 4)
        self.assertIsNotNone(snap.targeted_blip)
        self.assertEqual(sess.scan_calls, 1)

        # Cached read avoids re-scanning
        snap2 = read_radar_snapshot(sess, game=game, cache=cache, now_mono=10.5)
        self.assertIsNotNone(snap2)
        self.assertEqual(sess.scan_calls, 1)

    def test_invisible_radar_returns_clean_snapshot(self):
        mem, sys_addr = _build_radar_mem(visible=False)
        sess = _FakeSession(mem, [sys_addr])
        snap = read_radar_snapshot(sess, game={'pid': 1, 'creation': 't0'}, now_mono=1.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertFalse(snap.visible)
        self.assertEqual(snap.spheres, ())
        self.assertEqual(snap.blips, ())

    def test_distant_star_sphere_beyond_4_units_is_preserved_and_clear_of_nose(self):
        # Live supercruise stars reach |z| > 4.0 (e.g. 5.8 units); must NOT be dropped!
        mem, sys_addr = _build_radar_mem(
            visible=True,
            body_spheres=[
                (1.0, 0.5, 0.0, 1.0, 0.85, -1.30, 5.82, 1.20),  # ahead & below (not clear_of_nose)
            ],
        )
        sess = _FakeSession(mem, [sys_addr])
        snap = read_radar_snapshot(sess, game={'pid': 2, 'creation': 't0'}, now_mono=5.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(len(snap.spheres), 1)
        body = snap.primary_body
        assert body is not None
        self.assertFalse(body.clear_of_nose)
        self.assertFalse(body.behind_safe)
        self.assertEqual(body.escape_direction_code, 'up')  # dead-ahead cone biases cleanly UP

        # Star at 3 o'clock beam (z = -0.2, x = 5.5) -> clear_of_nose=True
        mem2, sys2 = _build_radar_mem(
            visible=True,
            body_spheres=[(1.0, 0.5, 0.0, 1.0, 5.5, 0.0, -0.2, 1.1)],
        )
        snap2 = read_radar_snapshot(_FakeSession(mem2, [sys2]), game={'pid': 3, 'creation': 't0'}, now_mono=6.0)
        assert snap2 is not None and snap2.primary_body is not None
        self.assertTrue(snap2.primary_body.clear_of_nose)
        self.assertFalse(snap2.primary_body.behind_safe)

    def test_target_bracket_0x168_marks_targeted_canister_and_converts_to_compass_vector(self):
        from native.hubs.ship_state.bridges.radar import radar_local_to_compass_vector

        # Live Encrypted Data Storage geometry: 3 dim grey canisters (0.129) + 1 bright targeted canister (0.247)
        mem, sys_addr = _build_radar_mem(
            visible=True,
            solid_cubes=[
                (0.129, 0.129, 0.129, 1.0, 0.527, -0.233, 0.817),
                (0.247, 0.247, 0.247, 1.0, 0.473, -0.179, 0.863),
            ],
            target_brackets=[
                (0.247, 0.247, 0.247, 1.0, 0.473, -0.179, 0.863, 1.0),
            ],
        )
        snap = read_radar_snapshot(_FakeSession(mem, [sys_addr]), game={'pid': 7, 'creation': 't0'}, now_mono=8.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertIsNotNone(snap.targeted_position)
        assert snap.targeted_position is not None
        self.assertAlmostEqual(snap.targeted_position[0], 0.473, places=3)
        self.assertAlmostEqual(snap.targeted_position[1], -0.179, places=3)
        self.assertAlmostEqual(snap.targeted_position[2], 0.863, places=3)
        # All canisters classified as object_white, and matching blip promoted to targeted=True!
        self.assertTrue(all(b.affiliation == 'object_white' for b in snap.blips))
        self.assertIsNotNone(snap.targeted_blip)
        assert snap.targeted_blip is not None
        self.assertAlmostEqual(snap.targeted_blip.x, 0.473, places=3)

        # Convert ship-local radar (x=Right, y=Up, z=Forward) -> compass (vx=Right, vy=Forward, vz=Up)
        vec, az, el, off, in_front, aligned = radar_local_to_compass_vector(0.473, -0.179, 0.863)
        self.assertTrue(in_front)
        self.assertFalse(aligned)
        self.assertGreater(vec[0], 0.4)   # Right
        self.assertGreater(vec[1], 0.8)   # Forward
        self.assertLess(vec[2], -0.1)     # Below
        self.assertGreater(az, 20.0)
        self.assertLess(el, -5.0)

        # Target directly behind ship -> in_front=False, vy=-1.0, off=180
        vec_b, _az_b, _el_b, off_b, in_front_b, aligned_b = radar_local_to_compass_vector(0.0, 0.0, -1.0)
        self.assertFalse(in_front_b)
        self.assertFalse(aligned_b)
        self.assertAlmostEqual(vec_b[1], -1.0, places=3)
        self.assertAlmostEqual(off_b, 180.0, places=1)

    def test_end_retry_runs_before_caching_and_fails_closed_on_unvalidated_packet(self):
        mem, sys_addr = _build_radar_mem(visible=True)
        game = {'pid': 1234, 'creation': 't0'}
        cache = RadarBridgeCache()
        addr_during_end: list[int | None] = []

        sess = _FakeSession(
            mem,
            [sys_addr],
            game=game,
            on_end_retry=lambda: addr_during_end.append(cache.radar_sys_addr),
        )
        snap = read_radar_snapshot(sess, game=game, cache=cache, now_mono=10.0)
        self.assertIsNotNone(snap)
        self.assertEqual(addr_during_end, [None])
        self.assertEqual(cache.radar_sys_addr, sys_addr)
        self.assertEqual(sess.end_retry_calls, 1)
        self.assertEqual(sess.end_calls, 0)
        self.assertEqual(sess.discard_calls, 0)

        # PacketAnchorChanged from end_retry fails closed and does NOT cache the address.
        cache_anchor = RadarBridgeCache()
        sess_anchor = _FakeSession(
            mem,
            [sys_addr],
            game=game,
            raise_on_end_retry=PacketAnchorChanged(1, 'packet_anchor_changed_at_end'),
        )
        self.assertIsNone(read_radar_snapshot(sess_anchor, game=game, cache=cache_anchor, now_mono=20.0))
        self.assertIsNone(cache_anchor.radar_sys_addr)
        self.assertEqual(sess_anchor.end_retry_calls, 1)
        self.assertEqual(sess_anchor.end_calls, 0)
        self.assertEqual(sess_anchor.discard_calls, 0)

        # Unvalidated dict from end_retry fails closed and does NOT cache the address.
        cache_unval = RadarBridgeCache()
        sess_unval = _FakeSession(
            mem,
            [sys_addr],
            game=game,
            end_retry_result={'validated': False},
        )
        self.assertIsNone(read_radar_snapshot(sess_unval, game=game, cache=cache_unval, now_mono=30.0))
        self.assertIsNone(cache_unval.radar_sys_addr)
        self.assertEqual(sess_unval.end_retry_calls, 1)
        self.assertEqual(sess_unval.end_calls, 0)

        # Cached read also fails closed on unvalidated end_retry without calling terminal end().
        sess_cached = _FakeSession(mem, [sys_addr], game=game, end_retry_result={'validated': False})
        self.assertIsNone(read_radar_snapshot(sess_cached, game=game, cache=cache, now_mono=11.0))
        self.assertEqual(sess_cached.end_retry_calls, 1)
        self.assertEqual(sess_cached.end_calls, 0)
        self.assertEqual(cache.radar_sys_addr, sys_addr)

    def test_mid_packet_error_discards_instead_of_end_and_upfront_guards_fail_closed(self):
        mem, sys_addr = _build_radar_mem(visible=True)
        game = {'pid': 1234, 'creation': 't0'}

        # Mid-packet error during scan calls discard(), never end().
        sess_err = _FakeSession(mem, [sys_addr], game=game, raise_on_read=NativeReadError('transient_read_error'))
        cache = RadarBridgeCache()
        self.assertIsNone(read_radar_snapshot(sess_err, game=game, cache=cache, now_mono=10.0))
        self.assertIsNone(cache.radar_sys_addr)
        self.assertEqual(sess_err.discard_calls, 1)
        self.assertEqual(sess_err.end_calls, 0)
        self.assertEqual(sess_err.end_retry_calls, 0)
        self.assertIsNone(sess_err.packet_id)

        # Mid-packet error on cached address also calls discard(), never end().
        cache_cached = RadarBridgeCache(
            module_base=0x7FF600000000,
            radar_vtable_rva=RADAR_VT,
            radar_sys_addr=sys_addr,
            pid=1234,
            creation='t0',
            build_id=BUILD_ID,
        )
        sess_err2 = _FakeSession(mem, [sys_addr], game=game, raise_on_read=NativeReadError('transient_read_error'))
        self.assertIsNone(read_radar_snapshot(sess_err2, game=game, cache=cache_cached, now_mono=11.0))
        self.assertEqual(sess_err2.discard_calls, 1)
        self.assertEqual(sess_err2.end_calls, 0)
        self.assertEqual(sess_err2.end_retry_calls, 0)
        self.assertIsNone(sess_err2.packet_id)

        # Upfront session guards: closed, connection_failed, active packet_id, and game identity mismatch.
        for mutate in (
            lambda s: setattr(s, 'closed', True),
            lambda s: setattr(s, 'connection_failed', True),
            lambda s: setattr(s, 'packet_id', 9),
            lambda s: setattr(s, 'game', {'pid': 9999, 'creation': 't0'}),
        ):
            s = _FakeSession(mem, [sys_addr], game=game)
            mutate(s)
            self.assertIsNone(read_radar_snapshot(s, game=game, cache=RadarBridgeCache(), now_mono=12.0))
            self.assertEqual(s.scan_calls, 0)
            self.assertEqual(s.begin_calls, 0)

    def test_multi_view_and_pair_bounds_above_8_and_invalid_entries_skipped(self):
        mem: dict[int, bytes] = {}
        sys_addr = 0x300000
        views_arr = 0x310000
        view_base = 0x320000
        pairs_base = 0x330000
        rinst_inactive = 0x340000
        rinst_live = 0x341000
        robj_live = 0x342000
        blip_buf = 0x350000
        bracket_buf = 0x351000

        sys_buf = bytearray(0x100)
        struct.pack_into('<QQ', sys_buf, RADAR_VIEWS_OFFSET, 10, views_arr)
        mem[sys_addr] = bytes(sys_buf)

        # 10 views (>8): view 0 invalid ptr (0), view 1 empty pairs, views 2..8 inactive pairs,
        # view 9 has 12 pairs (>8) with null pairs at 0..9 and visible cockpit pair at index 10.
        vptrs = [0, view_base + 0x100]
        for idx in range(2, 10):
            vptrs.append(view_base + idx * 0x100)
        mem[views_arr] = struct.pack('<10Q', *vptrs)

        # Inactive rinst (+0x2D0 == 0)
        rinst_off = bytearray(RADAR_INST_READ_SIZE)
        rinst_off[RADAR_VISIBLE_OFFSET] = 0
        mem[rinst_inactive] = bytes(rinst_off)

        # Live rinst (+0x2D0 == 1) with 1 hostile pyramid blip and target bracket
        rinst_on = bytearray(RADAR_INST_READ_SIZE)
        rinst_on[RADAR_VISIBLE_OFFSET] = 1
        mem[blip_buf] = struct.pack('<7f', 0.95, 0.01, 0.01, 1.0, 0.25, 0.1, 0.7)
        struct.pack_into('<QQQ', rinst_on, 0x60, 1, 1, blip_buf)
        mem[bracket_buf] = struct.pack('<8f', 1.0, 0.1, 0.1, 1.0, 0.25, 0.1, 0.7, 1.0)
        struct.pack_into('<QQQ', rinst_on, 0x168, 1, 1, bracket_buf)
        mem[rinst_live] = bytes(rinst_on)

        # View 1: 0 pairs (skipped cleanly)
        vb1 = bytearray(0x80)
        struct.pack_into('<QQ', vb1, VIEW_PAIRS_OFFSET, 0, pairs_base + 0x100)
        mem[view_base + 0x100] = bytes(vb1)

        # Views 2..8: 1 inactive pair with (0, rinst_inactive)
        for idx in range(2, 9):
            vb = bytearray(0x80)
            parr = pairs_base + idx * 0x200
            struct.pack_into('<QQ', vb, VIEW_PAIRS_OFFSET, 1, parr)
            mem[view_base + idx * 0x100] = bytes(vb)
            mem[parr] = struct.pack('<QQ', 0, rinst_inactive)

        # View 9: 12 pairs (>8), pair 0..9 skipped/inactive, pair 10 active, pair 11 inactive
        vb9 = bytearray(0x80)
        parr9 = pairs_base + 9 * 0x200
        struct.pack_into('<QQ', vb9, VIEW_PAIRS_OFFSET, 12, parr9)
        mem[view_base + 9 * 0x100] = bytes(vb9)
        pair_entries = [(0, 0), (0, rinst_inactive)] + [(0, 0)] * 8 + [(robj_live, rinst_live), (0, rinst_inactive)]
        mem[parr9] = b''.join(struct.pack('<QQ', ro, ri) for ro, ri in pair_entries)

        game = {'pid': 55, 'creation': 't0'}
        sess = _FakeSession(mem, [sys_addr], game=game)
        snap = read_radar_snapshot(sess, game=game, cache=RadarBridgeCache(), now_mono=10.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertTrue(snap.visible)
        self.assertEqual(snap.radar_sys_addr, sys_addr)
        self.assertEqual(snap.radar_inst_addr, rinst_live)
        self.assertEqual(snap.radar_obj_addr, robj_live)
        self.assertEqual(snap.view_count, 10)
        self.assertEqual(snap.pair_count, 12)
        self.assertEqual(len(snap.blips), 1)
        self.assertTrue(snap.blips[0].targeted)

        # Counts exceeding _MAX_VIEWS/_MAX_PAIRS (e.g. 36) are bounded safely rather than dropped
        sys_buf_big = bytearray(0x100)
        struct.pack_into('<QQ', sys_buf_big, RADAR_VIEWS_OFFSET, 36, views_arr)
        mem[sys_addr] = bytes(sys_buf_big)
        vptrs_big = vptrs + [0] * 22  # 32 entries read (10..31 are null and skipped)
        mem[views_arr] = struct.pack('<32Q', *vptrs_big)
        struct.pack_into('<QQ', vb9, VIEW_PAIRS_OFFSET, 36, parr9)
        mem[view_base + 9 * 0x100] = bytes(vb9)
        mem[parr9] = b''.join(struct.pack('<QQ', ro, ri) for ro, ri in (pair_entries + [(0, 0)] * 20))

        snap_big = read_radar_snapshot(_FakeSession(mem, [sys_addr], game=game), game=game, cache=RadarBridgeCache(), now_mono=11.0)
        self.assertIsNotNone(snap_big)
        assert snap_big is not None
        self.assertTrue(snap_big.visible)
        self.assertEqual(snap_big.radar_inst_addr, rinst_live)

    def test_multi_hit_scan_prefers_visible_system_and_throttled_rescan_recovers(self):
        mem_hid, sys_hid = _build_radar_mem(visible=False)
        mem_vis, sys_vis_orig = _build_radar_mem(
            visible=True,
            solid_cubes=[(1.0, 0.118, 0.0, 1.0, 0.1, 0.0, 0.8)],
        )
        # Relocate visible system cleanly to a distinct address block (0x400000+)
        sys_vis = 0x400000
        views_arr_v = 0x410000
        view_v = 0x420000
        pairs_v = 0x430000
        rinst_v = 0x440000
        blip_v = 0x450000

        merged_mem = dict(mem_hid)
        sys_buf_v = bytearray(0x100)
        struct.pack_into('<QQ', sys_buf_v, RADAR_VIEWS_OFFSET, 1, views_arr_v)
        merged_mem[sys_vis] = bytes(sys_buf_v)
        merged_mem[views_arr_v] = struct.pack('<Q', view_v)
        vb_v = bytearray(0x80)
        struct.pack_into('<QQ', vb_v, VIEW_PAIRS_OFFSET, 1, pairs_v)
        merged_mem[view_v] = bytes(vb_v)
        merged_mem[pairs_v] = struct.pack('<QQ', 0x435000, rinst_v)
        rinst_buf_v = bytearray(RADAR_INST_READ_SIZE)
        rinst_buf_v[RADAR_VISIBLE_OFFSET] = 1
        merged_mem[blip_v] = struct.pack('<7f', 1.0, 0.118, 0.0, 1.0, 0.1, 0.0, 0.8)
        struct.pack_into('<QQQ', rinst_buf_v, 0x30, 1, 1, blip_v)
        merged_mem[rinst_v] = bytes(rinst_buf_v)

        game = {'pid': 77, 'creation': 't0'}

        # 1) Multi-hit initial scan: [sys_hid, sys_vis] selects sys_vis instead of locking onto sys_hid
        sess_multi = _FakeSession(merged_mem, [sys_hid, sys_vis], game=game)
        cache_multi = RadarBridgeCache()
        snap_multi = read_radar_snapshot(sess_multi, game=game, cache=cache_multi, now_mono=10.0)
        self.assertIsNotNone(snap_multi)
        assert snap_multi is not None
        self.assertTrue(snap_multi.visible)
        self.assertEqual(snap_multi.radar_sys_addr, sys_vis)
        self.assertEqual(cache_multi.radar_sys_addr, sys_vis)
        self.assertEqual(len(snap_multi.blips), 1)

        # 2) Cached sys_hid stuck visible=False triggers throttled re-scan after cooldown without wiping cache
        sess_rescan = _FakeSession(merged_mem, [sys_hid], game=game)
        cache_rescan = RadarBridgeCache(scan_cooldown_s=2.0)
        snap0 = read_radar_snapshot(sess_rescan, game=game, cache=cache_rescan, now_mono=20.0)
        self.assertIsNotNone(snap0)
        assert snap0 is not None
        self.assertFalse(snap0.visible)
        self.assertEqual(cache_rescan.radar_sys_addr, sys_hid)
        self.assertEqual(sess_rescan.scan_calls, 1)

        # Secondary visible RadarRenderSystem appears, but within cooldown (< 2.0s) no re-scan occurs
        sess_rescan.hits = [sys_hid, sys_vis]
        snap1 = read_radar_snapshot(sess_rescan, game=game, cache=cache_rescan, now_mono=21.0)
        self.assertIsNotNone(snap1)
        assert snap1 is not None
        self.assertFalse(snap1.visible)
        self.assertEqual(sess_rescan.scan_calls, 1)
        self.assertEqual(cache_rescan.radar_sys_addr, sys_hid)

        # Past cooldown (>= 2.0s): throttled re-scan finds sys_vis, updates cache, and returns visible=True
        snap2 = read_radar_snapshot(sess_rescan, game=game, cache=cache_rescan, now_mono=22.5)
        self.assertIsNotNone(snap2)
        assert snap2 is not None
        self.assertTrue(snap2.visible)
        self.assertEqual(snap2.radar_sys_addr, sys_vis)
        self.assertEqual(cache_rescan.radar_sys_addr, sys_vis)
        self.assertEqual(sess_rescan.scan_calls, 2)

        # 3) When re-scan finds no visible candidate, cached radar_sys_addr is preserved (not wiped)
        sess_still_hid = _FakeSession(mem_hid, [sys_hid], game=game)
        cache_keep = RadarBridgeCache(scan_cooldown_s=1.0)
        self.assertFalse(read_radar_snapshot(sess_still_hid, game=game, cache=cache_keep, now_mono=30.0).visible)
        self.assertEqual(cache_keep.radar_sys_addr, sys_hid)
        snap_keep = read_radar_snapshot(sess_still_hid, game=game, cache=cache_keep, now_mono=31.5)
        self.assertIsNotNone(snap_keep)
        assert snap_keep is not None
        self.assertFalse(snap_keep.visible)
        self.assertEqual(cache_keep.radar_sys_addr, sys_hid)
        self.assertEqual(sess_still_hid.scan_calls, 2)

    def test_hidden_radar_with_stale_buckets_stays_fail_closed_and_populates_diagnostics(self):
        import json

        # Simulate Esc Pause Menu: rinst +0x2D0 == 0 while prior-frame bucket counts remain non-zero.
        mem, sys_addr = _build_radar_mem(
            visible=False,
            hazard_spheres=[(1.0, 0.1, 0.0, 1.0, 0.2, 0.0, 0.5, 0.2)],
            body_spheres=[(1.0, 0.5, 0.0, 1.0, -0.4, 0.0, 0.6, 0.1)],
            solid_cubes=[
                (1.0, 0.118, 0.0, 1.0, 0.2, 0.1, 0.6),
                (0.247, 0.247, 0.247, 1.0, -0.3, 0.0, 0.4),
            ],
            solid_pyramids=[(0.95, 0.01, 0.01, 1.0, 0.4, 0.3, 0.5)],
            target_brackets=[(0.95, 0.01, 0.01, 1.0, 0.4, 0.3, 0.5, 1.0)],
        )
        game = {'pid': 88, 'creation': 't0'}
        snap = read_radar_snapshot(_FakeSession(mem, [sys_addr], game=game), game=game, cache=RadarBridgeCache(), now_mono=5.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        # CRITICAL: Must remain visible=False fail-closed!
        self.assertFalse(snap.visible)
        self.assertEqual(snap.spheres, ())
        self.assertEqual(snap.blips, ())
        self.assertIsNone(snap.targeted_position)

        rec = snap.to_record()
        self.assertFalse(rec['visible'])
        self.assertEqual(rec['blip_count'], 0)
        self.assertEqual(rec['sphere_count'], 0)
        self.assertEqual(rec['raw_visible_byte'], 0)
        self.assertEqual(rec['raw_blip_count'], 3)
        self.assertEqual(rec['raw_sphere_count'], 2)
        self.assertEqual(rec['raw_bracket_count'], 1)
        self.assertEqual(rec['view_count'], 1)
        self.assertEqual(rec['pair_count'], 1)
        self.assertEqual(rec['radar_sys_addr'], hex(sys_addr))
        self.assertEqual(rec['radar_inst_addr'], hex(0x140000))
        self.assertEqual(rec['radar_obj_addr'], hex(0x135000))
        json.dumps(rec)

    def test_max_radar_inst_reads_cap_across_multi_view_stays_within_packet_budget(self):
        from native.hubs.ship_state.bridges.radar import (
            BLIP_BUCKETS,
            SPHERE_BUCKETS,
            _MAX_RADAR_INST_READS,
            _MAX_VIEWS,
            _PACKET_MAX_COMMANDS,
        )

        # Invariant: worst-case single-packet commands never exceed _PACKET_MAX_COMMANDS.
        worst_case_cmds = 1 + 1 + (2 * _MAX_VIEWS) + _MAX_RADAR_INST_READS + len(SPHERE_BUCKETS) + len(BLIP_BUCKETS) + 1
        self.assertLessEqual(worst_case_cmds, _PACKET_MAX_COMMANDS)

        # 25 views x 10 inactive pairs = 250 pairs (> _MAX_RADAR_INST_READS = 224)
        mem: dict[int, bytes] = {}
        sys_addr = 0x500000
        views_arr = 0x510000
        view_base = 0x520000
        pairs_base = 0x530000
        rinst_inactive = 0x540000

        rinst_off = bytearray(RADAR_INST_READ_SIZE)
        rinst_off[RADAR_VISIBLE_OFFSET] = 0
        mem[rinst_inactive] = bytes(rinst_off)

        sys_buf = bytearray(0x100)
        struct.pack_into('<QQ', sys_buf, RADAR_VIEWS_OFFSET, 25, views_arr)
        mem[sys_addr] = bytes(sys_buf)

        vptrs = [view_base + idx * 0x100 for idx in range(25)]
        mem[views_arr] = struct.pack('<25Q', *vptrs)
        for idx in range(25):
            vb = bytearray(0x80)
            parr = pairs_base + idx * 0x200
            struct.pack_into('<QQ', vb, VIEW_PAIRS_OFFSET, 10, parr)
            mem[view_base + idx * 0x100] = bytes(vb)
            mem[parr] = b''.join(struct.pack('<QQ', 0, rinst_inactive) for _ in range(10))

        class _BudgetTrackingSession(_FakeSession):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.last_max_commands = 0
                self.packet_commands = 0
                self.rinst_reads = 0

            def begin(self, max_reads: int, max_ms: int, *, fast: bool = True):
                super().begin(max_reads, max_ms, fast=fast)
                self.last_max_commands = max_reads
                self.packet_commands = 0

            def read(self, addr: int, size: int, *_args):
                self.packet_commands += 1
                if self.packet_commands > self.last_max_commands:
                    raise NativeReadError('packet_command_limit_exceeded')
                if addr == rinst_inactive and size == RADAR_INST_READ_SIZE:
                    self.rinst_reads += 1
                return super().read(addr, size, *_args)

        game = {'pid': 91, 'creation': 't0'}
        sess = _BudgetTrackingSession(mem, [sys_addr], game=game)
        snap = read_radar_snapshot(sess, game=game, cache=RadarBridgeCache(), now_mono=10.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertFalse(snap.visible)
        self.assertEqual(sess.last_max_commands, _PACKET_MAX_COMMANDS)
        self.assertEqual(sess.rinst_reads, _MAX_RADAR_INST_READS)
        self.assertLessEqual(sess.packet_commands, sess.last_max_commands)

    def test_custom_invisible_rescan_cooldown_distinct_from_scan_cooldown(self):
        mem_hid, sys_hid = _build_radar_mem(visible=False)
        sys_vis = 0x600000
        views_v = 0x610000
        view_v = 0x620000
        pairs_v = 0x630000
        rinst_v = 0x640000
        blip_v = 0x650000

        merged_mem = dict(mem_hid)
        sys_buf_v = bytearray(0x100)
        struct.pack_into('<QQ', sys_buf_v, RADAR_VIEWS_OFFSET, 1, views_v)
        merged_mem[sys_vis] = bytes(sys_buf_v)
        merged_mem[views_v] = struct.pack('<Q', view_v)
        vb_v = bytearray(0x80)
        struct.pack_into('<QQ', vb_v, VIEW_PAIRS_OFFSET, 1, pairs_v)
        merged_mem[view_v] = bytes(vb_v)
        merged_mem[pairs_v] = struct.pack('<QQ', 0x635000, rinst_v)
        rinst_buf_v = bytearray(RADAR_INST_READ_SIZE)
        rinst_buf_v[RADAR_VISIBLE_OFFSET] = 1
        merged_mem[blip_v] = struct.pack('<7f', 1.0, 0.118, 0.0, 1.0, 0.1, 0.0, 0.8)
        struct.pack_into('<QQQ', rinst_buf_v, 0x30, 1, 1, blip_v)
        merged_mem[rinst_v] = bytes(rinst_buf_v)

        game = {'pid': 92, 'creation': 't0'}

        # 1) invisible_rescan_cooldown_s shorter than scan_cooldown_s (1.2s vs 10.0s)
        sess_fast = _FakeSession(merged_mem, [sys_hid], game=game)
        cache_fast = RadarBridgeCache(scan_cooldown_s=10.0, invisible_rescan_cooldown_s=1.2)
        self.assertFalse(read_radar_snapshot(sess_fast, game=game, cache=cache_fast, now_mono=10.0).visible)
        self.assertEqual(sess_fast.scan_calls, 1)

        sess_fast.hits = [sys_hid, sys_vis]
        self.assertFalse(read_radar_snapshot(sess_fast, game=game, cache=cache_fast, now_mono=10.8).visible)
        self.assertEqual(sess_fast.scan_calls, 1)

        snap_fast = read_radar_snapshot(sess_fast, game=game, cache=cache_fast, now_mono=11.3)
        self.assertIsNotNone(snap_fast)
        assert snap_fast is not None
        self.assertTrue(snap_fast.visible)
        self.assertEqual(cache_fast.radar_sys_addr, sys_vis)
        self.assertEqual(sess_fast.scan_calls, 2)

        # 2) invisible_rescan_cooldown_s longer than scan_cooldown_s (5.0s vs 0.5s)
        sess_slow = _FakeSession(merged_mem, [sys_hid], game=game)
        cache_slow = RadarBridgeCache(scan_cooldown_s=0.5, invisible_rescan_cooldown_s=5.0)
        self.assertFalse(read_radar_snapshot(sess_slow, game=game, cache=cache_slow, now_mono=20.0).visible)
        self.assertEqual(sess_slow.scan_calls, 1)

        sess_slow.hits = [sys_hid, sys_vis]
        # Elapsed 2.0s >= scan_cooldown_s (0.5s), but < invisible_rescan_cooldown_s (5.0s) -> no re-scan yet
        self.assertFalse(read_radar_snapshot(sess_slow, game=game, cache=cache_slow, now_mono=22.0).visible)
        self.assertEqual(sess_slow.scan_calls, 1)

        snap_slow = read_radar_snapshot(sess_slow, game=game, cache=cache_slow, now_mono=25.5)
        self.assertIsNotNone(snap_slow)
        assert snap_slow is not None
        self.assertTrue(snap_slow.visible)
        self.assertEqual(cache_slow.radar_sys_addr, sys_vis)
        self.assertEqual(sess_slow.scan_calls, 2)


def _raw_mem_read(mem: dict[int, bytes], addr: int, size: int, *, module_base: int = 0, mod_mem: dict[int, bytes] | None = None) -> bytes:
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


def _strict_collector_read(
    session: Any,
    mem: dict[int, bytes],
    addr: int,
    size: int,
    owner_slot: int,
    expected_owner: int,
    span: int,
    *,
    module_base: int = 0,
    mod_mem: dict[int, bytes] | None = None,
) -> bytes:
    """Enforce native/collector.cpp:1525-1543 + menu_watch_probe.py:254-261 read invariants."""
    vals = (addr, size, owner_slot, expected_owner, span)
    if (
        getattr(session, 'packet_id', None) is None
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
        _raw_mem_read(mem, owner_slot, 8, module_base=module_base, mod_mem=mod_mem),
    )[0]
    if actual_owner != expected_owner:
        session.packet_id = None
        raise PacketAnchorChanged(1, 'owner_anchor_mismatch')
    return _raw_mem_read(mem, addr, size, module_base=module_base, mod_mem=mod_mem)


class SensorBridgeAndFusionTests(unittest.TestCase):
    """Offline synthetic-memory tests for SensorSystem true distance, velocity, and hybrid fusion."""

    def test_read_sensor_snapshot_dynamic_static_and_fail_closed(self):
        from native.hubs.ship_state.bridges.sensor import read_sensor_snapshot
        from native.hubs.ship_state.bridges.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD

        recipe = KNOWN_SENSOR_RECIPES_BY_BUILD[BUILD_ID]
        mb = 0x7FF600000000
        mem: dict[int, bytes] = {}
        mod_mem: dict[int, bytes] = {recipe['xform_type_id_rva']: struct.pack('<I', 162)}

        def write(addr: int, data: bytes) -> None:
            for idx, b in enumerate(data):
                mem[addr + idx] = bytes((b,))

        class _SensorFakeSession:
            module_base = mb
            supports_fast_packet = True
            closed = False
            connection_failed = False
            packet_id = None

            def begin(self, *_a, **_kw):
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return {'validated': True}

            def discard(self):
                self.packet_id = None

            def module_read(self, rva: int, size: int) -> bytes:
                return mod_mem[rva][:size]

            def read(self, addr: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
                return _strict_collector_read(
                    self, mem, addr, size, owner_slot, expected_owner, span,
                    module_base=mb, mod_mem=mod_mem,
                )

            def object_fields(self, addr: int, expected_vt: int, fields):
                if self.packet_id is None:
                    raise ValueError('watch_object_invalid')
                vt_actual = struct.unpack('<Q', _raw_mem_read(mem, addr, 8))[0] - mb
                if vt_actual != expected_vt:
                    self.packet_id = None
                    raise PacketAnchorChanged(1, 'object_vtable_mismatch')
                return {(off, sz): _raw_mem_read(mem, addr + off, sz) for off, sz in fields}

        ss_base = 0x20000000
        robj_addr = ss_base + recipe['radar_obj_to_sensor_offset']
        buckets_addr = 0x20010000
        own_xf = 0x20020000
        targ_if = 0x20030000

        # SensorSystem header
        write(ss_base, struct.pack('<Q', mb + recipe['sensor_vtable_rva']))
        write(ss_base + recipe['contacts_hash_offset'], struct.pack('<2Q', buckets_addr, 4))
        write(ss_base + recipe['own_xform_offset'], struct.pack('<Q', own_xf))
        write(ss_base + recipe['targeting_offset'], struct.pack('<Q', targ_if))

        # Own DynamicTransform: identity basis at origin, moving +50 m/s along +Z
        write(own_xf, struct.pack('<Q', mb + recipe['xform_dynamic_vtable_rva']))
        write(own_xf + 0x410, b'\x01')
        write(own_xf + 0x188, struct.pack('<4f4f4f4f', 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1))
        write(own_xf + recipe['xform_dyn_vel_offset'], struct.pack('<3f', 0.0, 0.0, 50.0))

        # Dynamic hostile contact at (0, 0, 1800) flying directly toward us at (0, 0, -150) => closing = +200 m/s
        node1, h1, ent1_base, sc1, sm1, ca1, xf1 = (
            0x20040000, 0x20041000, 0x20042000, 0x20043000, 0x20044000, 0x20045000, 0x20046000,
        )
        # Static beacon contact at (6000, 0, 0) stationary => closing = 0 m/s
        node2, h2, ent2_base, sc2, sm2, ca2, xf2 = (
            0x20050000, 0x20051000, 0x20052000, 0x20053000, 0x20054000, 0x20055000, 0x20056000,
        )

        # Buckets: empty buckets point to self; bucket 0 -> node1, bucket 2 -> node2
        for bi in range(4):
            write(buckets_addr + bi * 8, struct.pack('<Q', buckets_addr + bi * 8))
        write(buckets_addr + 0 * 8, struct.pack('<Q', node1))
        write(buckets_addr + 2 * 8, struct.pack('<Q', node2))

        # TargetingSystem locked on h1 (mode 1)
        write(targ_if + recipe['targeting_mode_offset'], struct.pack('<I', 1))
        write(targ_if + recipe['targeting_handle1_offset'], struct.pack('<Q', h1))

        # Populate node1 + ECS + DynamicTransform
        write(node1, struct.pack('<QQIfII', buckets_addr, h1, 0, 1800.0, 0, 0x81))
        write(h1 + recipe['entity_handle_ent_offset'], struct.pack('<Q', ent1_base + recipe['entity_interface_to_base_offset']))
        write(ent1_base, struct.pack('<QQQ', mb + recipe['entity_vtable_rva'], 0, sc1))
        write(ent1_base + 0x10, struct.pack('<QQ', sc1, ca1))
        write(sc1 + 0x30, struct.pack('<Q', sm1))
        write(sm1 + 162 * 16, struct.pack('<Q', 3))
        write(ca1 + 3 * 8, struct.pack('<Q', xf1))
        write(xf1, struct.pack('<Q', mb + recipe['xform_dynamic_vtable_rva']))
        write(xf1 + 0x410, b'\x01')
        write(xf1 + 0x188, struct.pack('<4f4f4f4f', 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 1800.0, 1))
        write(xf1 + recipe['xform_dyn_vel_offset'], struct.pack('<3f', 0.0, 0.0, -150.0))

        # Populate node2 + ECS + StaticTransform
        write(node2, struct.pack('<QQIfII', buckets_addr + 16, h2, 0, 6000.0, 0, 0x02))
        write(h2 + recipe['entity_handle_ent_offset'], struct.pack('<Q', ent2_base + recipe['entity_interface_to_base_offset']))
        write(ent2_base, struct.pack('<Q', mb + recipe['entity_vtable_rva']))
        write(ent2_base + 0x10, struct.pack('<QQ', sc2, ca2))
        write(sc2 + 0x30, struct.pack('<Q', sm2))
        write(sm2 + 162 * 16, struct.pack('<Q', 1))
        write(ca2 + 1 * 8, struct.pack('<Q', xf2))
        write(xf2, struct.pack('<Q', mb + recipe['xform_static_vtable_rva']))
        write(xf2 + recipe['xform_static_pos_offset'], struct.pack('<3f', 6000.0, 0.0, 0.0))

        sess = _SensorFakeSession()
        cache = RadarBridgeCache()
        # Unknown build fails closed
        self.assertIsNone(read_sensor_snapshot(sess, radar_obj_addr=robj_addr, build_id='unknown-build', cache=cache))

        snap = read_sensor_snapshot(sess, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=cache)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(cache.xform_type_id, 162)
        self.assertAlmostEqual(snap.own_speed_mps, 50.0, places=2)
        self.assertEqual(len(snap.contacts), 2)
        lc = snap.locked_contact
        self.assertIsNotNone(lc)
        assert lc is not None
        self.assertTrue(lc.is_dynamic)
        self.assertAlmostEqual(lc.distance_m, 1800.0, places=1)
        self.assertAlmostEqual(lc.speed_mps or 0.0, 150.0, places=1)
        self.assertAlmostEqual(lc.closing_speed_mps or 0.0, 200.0, places=1)
        static_c = [c for c in snap.contacts if not c.is_dynamic][0]
        self.assertAlmostEqual(static_c.distance_m, 6000.0, places=1)
        self.assertEqual(static_c.unit_xyz, (1.0, 0.0, 0.0))

    def test_enrich_radar_snapshot_fixes_rim_saturation_sorting_and_direction_lag(self):
        from native.hubs.ship_state.bridges.radar import RadarBlip, RadarSnapshot, blip_sort_distance, enrich_radar_snapshot_with_sensors
        from native.hubs.ship_state.bridges.sensor import SensorContact, SensorSnapshot

        # Both hostiles are rim-clamped at distance_norm=1.0; far one sits slightly lower norm (0.99)
        # while closer one (1400 m) is at 1.0 with a 4.5-deg hologram lag.
        far_blip = RadarBlip(
            shape='pyramid', hollow=False, hardpoints=True, targeted=False,
            affiliation='hostile_red', x=-0.99, y=0.0, z=0.0,
            rgba=(1.0, 0.0, 0.0, 1.0), distance_norm=0.99, clock=9, elevation='level',
        )
        near_blip_lagged = RadarBlip(
            shape='pyramid', hollow=False, hardpoints=True, targeted=True,
            affiliation='hostile_red', x=0.08, y=0.05, z=0.995,
            rgba=(1.0, 0.0, 0.0, 1.0), distance_norm=1.0, clock=12, elevation='level',
        )
        raw_snap = RadarSnapshot(
            visible=True,
            blips=(far_blip, near_blip_lagged),
            targeted_position=(0.08, 0.05, 0.995),
        )
        sensor = SensorSnapshot(
            sensor_addr=0x20000000,
            own_pos=(0.0, 0.0, 0.0),
            own_vel=(0.0, 0.0, 100.0),
            own_speed_mps=100.0,
            locked_handle=0x11110,
            contacts=(
                SensorContact(
                    handle_obj=0x11110, flags=0x81, distance_m=1400.0, is_locked=True, is_dynamic=True,
                    local_xyz_m=(0.0, 0.0, 1400.0), unit_xyz=(0.0, 0.0, 1.0),
                    speed_mps=150.0, closing_speed_mps=180.0,
                ),
                SensorContact(
                    handle_obj=0x22220, flags=0x81, distance_m=7500.0, is_locked=False, is_dynamic=True,
                    local_xyz_m=(-7500.0, 0.0, 0.0), unit_xyz=(-1.0, 0.0, 0.0),
                    speed_mps=120.0, closing_speed_mps=-60.0,
                ),
            ),
        )
        fused = enrich_radar_snapshot_with_sensors(raw_snap, sensor)
        self.assertTrue(fused.sensor_enriched)
        self.assertAlmostEqual(fused.targeted_distance_m or 0.0, 1400.0, places=1)
        self.assertAlmostEqual(fused.targeted_closing_speed_mps or 0.0, 180.0, places=1)
        # Lagged hologram direction (0.08, 0.05, 0.995) corrected to exact dead-ahead (0.0, 0.0, 1.0)
        self.assertEqual(fused.targeted_position, (0.0, 0.0, 1.0))
        self.assertAlmostEqual(fused.blips[0].distance_m or 0.0, 1400.0, places=1)
        self.assertAlmostEqual(fused.blips[1].distance_m or 0.0, 7500.0, places=1)
        self.assertLess(blip_sort_distance(fused.blips[0]), blip_sort_distance(fused.blips[1]))

    def test_gunsight_classification_lead_and_gimbal(self):
        import math
        from native.hubs.ship_state.bridges.gunsight import GunsightNode, classify_gunsight_nodes

        # Simulate live moving target at az=+24 deg, el=-5 deg (unit vector)
        az_r, el_r = math.radians(24.0), math.radians(-5.0)
        tgt_u = (math.cos(el_r) * math.sin(az_r), math.sin(el_r), math.cos(el_r) * math.cos(az_r))
        # Lead point +2.6 deg ahead of target at 5328 m (vs target 5425 m)
        laz_r, lel_r = math.radians(26.6), math.radians(-5.1)
        lead_u = (math.cos(lel_r) * math.sin(laz_r), math.sin(lel_r), math.cos(lel_r) * math.cos(laz_r))
        # Idle swaying gimbal near boresight
        sway_u = (0.006, 0.002, 0.99998)

        nodes = (
            GunsightNode(0, True, True, (0, 0), (0.375, 1.0), 5425.0, tgt_u, 24.5),
            GunsightNode(19, True, True, (0, 0), (0.1875, 1.0), 5425.0, (0.0, 0.0, 1.0), 0.0),
            GunsightNode(78, True, True, (1, 0), (0.0938, 1.0), 1998.0, (0.0, 0.0, 1.0), 0.0),
            GunsightNode(100, True, True, (0, 0), (0.0938, 1.0), 5425.0, sway_u, 0.4),
            GunsightNode(101, True, True, (0, 0), (0.0938, 1.0), 5328.0, lead_u, 27.0),
        )
        gs = classify_gunsight_nodes(nodes, gunsight_addr=0x30000000, target_unit_xyz=tgt_u, target_distance_m=5425.0)
        self.assertIsNotNone(gs.lead_unit_xyz)
        self.assertAlmostEqual(gs.lead_offset_deg or 0.0, 2.6, delta=0.2)
        self.assertFalse(gs.gimbal_tracking)
        self.assertEqual(gs.weapon_reticle_count, 3)

        # Now target is inside 8-deg forward cone and gimbal snapped onto lead point
        az_in = math.radians(8.0)
        tgt_in = (math.sin(az_in), 0.0, math.cos(az_in))
        laz_in = math.radians(10.0)
        lead_in = (math.sin(laz_in), 0.0, math.cos(laz_in))
        nodes_locked = (
            GunsightNode(100, True, True, (0, 0), (0.0938, 1.0), 1200.0, lead_in, 10.0),
            GunsightNode(101, True, True, (0, 0), (0.0938, 1.0), 1180.0, lead_in, 10.0),
        )
        gs_locked = classify_gunsight_nodes(nodes_locked, target_unit_xyz=tgt_in, target_distance_m=1200.0)
        self.assertIsNotNone(gs_locked.lead_unit_xyz)
        # Second small reticle at lead_in triggers native gimbal tracking when 1 reticle stays on lead_in
        nodes_locked2 = (
            GunsightNode(101, True, True, (0, 0), (0.0938, 1.0), 1180.0, lead_in, 10.0),
            GunsightNode(100, True, True, (0, 0), (0.0938, 1.0), 1200.0, tgt_in, 8.0),
        )
        gs_locked2 = classify_gunsight_nodes(nodes_locked2, target_unit_xyz=tgt_in, target_distance_m=1200.0)
        self.assertTrue(gs_locked2.gimbal_tracking)
        # Gimbal reticle snapped onto lead point ALSO marks gimbal_tracking=True (secondary_lead_reticles)
        self.assertTrue(gs_locked.gimbal_tracking)

        # Non-finite and bool fields fail closed cleanly
        bad_nodes = (
            GunsightNode(1, True, True, (0, 0), (float('nan'), 1.0), 1000.0, lead_in, 5.0),
            GunsightNode(2, True, True, (0, 0), (0.0938, 1.0), float('inf'), (float('nan'), 0.0, 1.0), 5.0),
        )
        gs_bad = classify_gunsight_nodes(bad_nodes, target_unit_xyz=(float('nan'), 0.0, 1.0), target_distance_m=True)  # type: ignore[arg-type]
        self.assertIsNone(gs_bad.lead_unit_xyz)
        self.assertFalse(gs_bad.gimbal_tracking)

    def test_gunsight_bridge_pool_walk_sub_vtable_cache_invalidation_and_packet_hygiene(self):
        import math
        from native.hubs.ship_state.bridges.gunsight import read_gunsight_snapshot
        from native.hubs.ship_state.bridges.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD

        recipe = KNOWN_SENSOR_RECIPES_BY_BUILD[BUILD_ID]
        mb = 0x7FF600000000
        mem: dict[int, bytes] = {}
        mod_mem: dict[int, bytes] = {}

        def write(addr: int, data: bytes) -> None:
            for idx, b in enumerate(data):
                mem[addr + idx] = bytes((b,))

        class _GunsightFakeSession:
            def __init__(self, *, fast=True, raise_on_obj=None, end_retry_res=None):
                self.module_base = mb
                self.supports_fast_packet = fast
                self.closed = False
                self.connection_failed = False
                self.packet_id = None
                self.raise_on_obj = raise_on_obj
                self.end_retry_res = end_retry_res if end_retry_res is not None else {'validated': True}
                self.read_calls = 0
                self.discard_calls = 0
                self.end_calls = 0
                self.last_obj_call = None

            def begin(self, *_a, **_kw):
                self.packet_id = 1

            def end_retry(self):
                self.end_calls += 1
                self.packet_id = None
                return self.end_retry_res

            def discard(self):
                self.discard_calls += 1
                self.packet_id = None

            def module_read(self, rva: int, size: int) -> bytes:
                return mod_mem.get(rva, b'\x00' * size)[:size]

            def read(self, addr: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
                self.read_calls += 1
                return _strict_collector_read(
                    self, mem, addr, size, owner_slot, expected_owner, span,
                    module_base=mb, mod_mem=mod_mem,
                )

            def object_fields(self, addr: int, expected_vt: int, fields):
                self.last_obj_call = (addr, expected_vt, fields)
                if self.raise_on_obj is not None:
                    err = self.raise_on_obj
                    if isinstance(err, PacketAnchorChanged):
                        self.packet_id = None
                    raise err
                if self.packet_id is None:
                    raise ValueError('watch_object_invalid')
                vt_actual = struct.unpack('<Q', _raw_mem_read(mem, addr, 8))[0] - mb
                if vt_actual != expected_vt:
                    self.packet_id = None
                    raise PacketAnchorChanged(1, 'object_vtable_mismatch')
                return {(off, sz): _raw_mem_read(mem, addr + off, sz) for off, sz in fields}

        pool_rva = recipe['gunsight_pool_rva']
        slab = 0x30000000
        stride = 0x400
        slab_sz = 0x80 + stride * 2
        hdr = bytearray(0x80)
        struct.pack_into('<Q', hdr, 0x30, slab)
        struct.pack_into('<Q', hdr, 0x68, stride)
        struct.pack_into('<Q', hdr, 0x70, slab_sz)
        mod_mem[pool_rva] = bytes(hdr)

        # Place active CockpitGunsightComponent in slot 1 via SUB-vtable at +0x158 (BLOCK #2 regression!)
        gs_addr = slab + 0x80 + stride
        write(gs_addr + 0x158, struct.pack('<Q', mb + recipe['gunsight_sub_vtable_rva']))

        # Build 3-node RB-tree: root (inactive) -> left (lead node), right (target reticle)
        root_nd, lead_nd, tgt_nd = 0x30010000, 0x30010100, 0x30010200
        sentinel = gs_addr + recipe['gunsight_tree_root_offset']
        write(gs_addr + recipe['gunsight_tree_count_offset'], struct.pack('<2Q', 3, root_nd))

        az_t = math.radians(10.0)
        tgt_u = (math.sin(az_t), 0.0, math.cos(az_t))
        az_l = math.radians(12.5)
        lead_pos = (math.sin(az_l) * 1450.0, 0.0, math.cos(az_l) * 1450.0)
        tgt_pos = (math.sin(az_t) * 1500.0, 0.0, math.cos(az_t) * 1500.0)

        def write_node(addr: int, lp: int, rp: int, wid: int, act: int, vis: int, s0: float, pos, mode):
            buf = bytearray(0x58)
            struct.pack_into('<2Q', buf, 0x00, lp, rp)
            struct.pack_into('<I', buf, 0x20, wid)
            buf[0x30] = act
            buf[0x31] = vis
            struct.pack_into('<2f', buf, 0x34, s0, 1.0)
            struct.pack_into('<3f', buf, 0x40, *pos)
            buf[0x50], buf[0x51] = mode
            write(addr, bytes(buf))

        write_node(root_nd, lead_nd, tgt_nd, 1, 0, 0, 0.375, (0.0, 0.0, 100.0), (0, 0))
        write_node(lead_nd, sentinel, sentinel, 101, 1, 1, 0.0938, lead_pos, (0, 0))
        write_node(tgt_nd, sentinel, sentinel, 0, 1, 1, 0.375, tgt_pos, (0, 0))

        # 1) supports_fast_packet=False, invalid module_base, and missing module_read fail closed cleanly
        s_nofast = _GunsightFakeSession(fast=False)
        self.assertIsNone(read_gunsight_snapshot(
            s_nofast, module_base=mb, recipe=recipe,
            own_pos=(0.0, 0.0, 0.0), our_right=(1.0, 0.0, 0.0), our_up=(0.0, 1.0, 0.0), our_fwd=(0.0, 0.0, 1.0),
            target_unit_xyz=tgt_u, target_distance_m=1500.0, locked_handle=0xAAA0, target_is_dynamic=True,
        ))
        self.assertEqual(s_nofast.read_calls, 0)
        self.assertIsNone(read_gunsight_snapshot(
            _GunsightFakeSession(), module_base=0, recipe=recipe,
            own_pos=(0.0, 0.0, 0.0), our_right=(1.0, 0.0, 0.0), our_up=(0.0, 1.0, 0.0), our_fwd=(0.0, 0.0, 1.0),
        ))
        no_mod_read = type('NoMod', (), {'supports_fast_packet': True, 'closed': False, 'connection_failed': False, 'packet_id': None})()
        self.assertIsNone(read_gunsight_snapshot(
            no_mod_read, module_base=mb, recipe=recipe,
            own_pos=(0.0, 0.0, 0.0), our_right=(1.0, 0.0, 0.0), our_up=(0.0, 1.0, 0.0), our_fwd=(0.0, 0.0, 1.0),
        ))

        # 2) Sub-vtable (+0x158) resolves cleanly and reads adjusted relative offset (cnt_off - 0x158)
        cache = RadarBridgeCache()
        s1 = _GunsightFakeSession()
        gs1 = read_gunsight_snapshot(
            s1, module_base=mb, recipe=recipe,
            own_pos=(0.0, 0.0, 0.0), our_right=(1.0, 0.0, 0.0), our_up=(0.0, 1.0, 0.0), our_fwd=(0.0, 0.0, 1.0),
            target_unit_xyz=tgt_u, target_distance_m=1500.0, locked_handle=0xAAA0, target_is_dynamic=True,
            cache=cache,
        )
        self.assertIsNotNone(gs1)
        assert gs1 is not None
        self.assertIsNotNone(gs1.lead_unit_xyz)
        self.assertAlmostEqual(gs1.lead_offset_deg or 0.0, 2.5, delta=0.2)
        self.assertEqual(cache.gunsight_addr, gs_addr)
        self.assertEqual(cache.gunsight_vt_off, 0x158)
        self.assertEqual(s1.last_obj_call[0], gs_addr + 0x158)
        self.assertEqual(s1.last_obj_call[2], ((recipe['gunsight_tree_count_offset'] - 0x158, 16),))
        self.assertTrue(len(cache.gunsight_cached_nodes) >= 2)

        # 3) Switching locked_handle invalidates pruned-path cache immediately so newly visible lead node is found
        lead_nd2 = 0x30010300
        write_node(tgt_nd, lead_nd2, sentinel, 0, 1, 1, 0.375, tgt_pos, (0, 0))
        write_node(lead_nd, sentinel, sentinel, 101, 0, 0, 0.0938, lead_pos, (0, 0))  # old lead now hidden
        write_node(lead_nd2, sentinel, sentinel, 102, 1, 1, 0.0938, lead_pos, (0, 0))  # new lead outside old pruned set
        s2 = _GunsightFakeSession()
        gs2 = read_gunsight_snapshot(
            s2, module_base=mb, recipe=recipe,
            own_pos=(0.0, 0.0, 0.0), our_right=(1.0, 0.0, 0.0), our_up=(0.0, 1.0, 0.0), our_fwd=(0.0, 0.0, 1.0),
            target_unit_xyz=tgt_u, target_distance_m=1500.0, locked_handle=0xBBB0, target_is_dynamic=True,
            cache=cache,
        )
        self.assertIsNotNone(gs2)
        assert gs2 is not None
        self.assertIsNotNone(gs2.lead_unit_xyz)
        self.assertEqual(cache.gunsight_last_locked_handle, 0xBBB0)

        # 4) PacketAnchorChanged clears gunsight cache and does NOT double-discard
        s_anc = _GunsightFakeSession(raise_on_obj=PacketAnchorChanged(1, 'vtable_changed'))
        self.assertIsNone(read_gunsight_snapshot(
            s_anc, module_base=mb, recipe=recipe,
            own_pos=(0.0, 0.0, 0.0), our_right=(1.0, 0.0, 0.0), our_up=(0.0, 1.0, 0.0), our_fwd=(0.0, 0.0, 1.0),
            target_unit_xyz=tgt_u, target_distance_m=1500.0, locked_handle=0xBBB0, cache=cache,
        ))
        self.assertIsNone(cache.gunsight_addr)
        self.assertEqual(cache.gunsight_vt_off, 0)
        self.assertEqual(s_anc.discard_calls, 0)

        # 5) Mid-packet NativeReadError discards open packet and clears cache
        cache.gunsight_addr = gs_addr
        cache.gunsight_vt = recipe['gunsight_sub_vtable_rva']
        cache.gunsight_vt_off = 0x158
        s_err = _GunsightFakeSession(raise_on_obj=NativeReadError('boom'))
        self.assertIsNone(read_gunsight_snapshot(
            s_err, module_base=mb, recipe=recipe,
            own_pos=(0.0, 0.0, 0.0), our_right=(1.0, 0.0, 0.0), our_up=(0.0, 1.0, 0.0), our_fwd=(0.0, 0.0, 1.0),
            target_unit_xyz=tgt_u, target_distance_m=1500.0, locked_handle=0xBBB0, cache=cache,
        ))
        self.assertIsNone(cache.gunsight_addr)
        self.assertEqual(s_err.discard_calls, 1)

        # 6) Unvalidated end_retry fails closed
        s_unval = _GunsightFakeSession(end_retry_res={'validated': False})
        self.assertIsNone(read_gunsight_snapshot(
            s_unval, module_base=mb, recipe=recipe,
            own_pos=(0.0, 0.0, 0.0), our_right=(1.0, 0.0, 0.0), our_up=(0.0, 1.0, 0.0), our_fwd=(0.0, 0.0, 1.0),
            target_unit_xyz=tgt_u, target_distance_m=1500.0, locked_handle=0xBBB0, cache=RadarBridgeCache(),
        ))

    def test_sensor_bridge_edge_cases_budgets_packet_hygiene_and_radar_integration(self):
        from native.hubs.ship_state.bridges.radar import RadarSnapshot
        from native.hubs.ship_state.bridges.radar_fusion import blip_sort_distance, maybe_enrich_with_sensors
        from native.hubs.ship_state.bridges.sensor import _MAX_PACKET_COMMANDS, read_sensor_snapshot
        from native.hubs.ship_state.bridges.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD

        recipe = KNOWN_SENSOR_RECIPES_BY_BUILD[BUILD_ID]
        mb = 0x7FF600000000
        mem: dict[int, bytes] = {}
        mod_mem: dict[int, bytes] = {recipe['xform_type_id_rva']: struct.pack('<I', 162)}

        def write(addr: int, data: bytes) -> None:
            for idx, b in enumerate(data):
                mem[addr + idx] = bytes((b,))

        class _EdgeSensorSession:
            def __init__(self, *, fast=True, raise_on_read=None, end_retry_res=None):
                self.module_base = mb
                self.supports_fast_packet = fast
                self.closed = False
                self.connection_failed = False
                self.packet_id = None
                self.raise_on_read = raise_on_read
                self.end_retry_res = end_retry_res if end_retry_res is not None else {'validated': True}
                self.read_calls = 0
                self.discard_calls = 0
                self.obj_calls = 0

            def begin(self, *_a, **_kw):
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return self.end_retry_res

            def discard(self):
                self.discard_calls += 1
                self.packet_id = None

            def module_read(self, rva: int, size: int) -> bytes:
                self.read_calls += 1
                return mod_mem[rva][:size]

            def read(self, addr: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
                self.read_calls += 1
                if self.raise_on_read is not None:
                    raise self.raise_on_read
                return _strict_collector_read(
                    self, mem, addr, size, owner_slot, expected_owner, span,
                    module_base=mb, mod_mem=mod_mem,
                )

            def object_fields(self, addr: int, expected_vt: int, fields):
                self.obj_calls += 1
                self.read_calls += 1 + len(fields)
                if self.packet_id is None:
                    raise ValueError('watch_object_invalid')
                vt_actual = struct.unpack('<Q', _raw_mem_read(mem, addr, 8))[0] - mb
                if vt_actual != expected_vt:
                    self.packet_id = None
                    raise PacketAnchorChanged(1, 'object_vtable_mismatch')
                return {(off, sz): _raw_mem_read(mem, addr + off, sz) for off, sz in fields}

        ss_base = 0x21000000
        robj_addr = ss_base + recipe['radar_obj_to_sensor_offset']
        buckets_addr = 0x21010000
        own_xf = 0x21020000
        targ_if = 0x21030000

        write(ss_base, struct.pack('<Q', mb + recipe['sensor_vtable_rva']))
        write(ss_base + recipe['contacts_hash_offset'], struct.pack('<2Q', buckets_addr, 4))
        write(ss_base + recipe['own_xform_offset'], struct.pack('<Q', own_xf))
        write(ss_base + recipe['targeting_offset'], struct.pack('<Q', targ_if))

        # Own DynamicTransform using fallback matrix +0x278 (flag byte +0x410 == 0)
        write(own_xf, struct.pack('<Q', mb + recipe['xform_dynamic_vtable_rva']))
        write(own_xf + 0x410, b'\x00')
        write(own_xf + 0x278, struct.pack('<4f4f4f4f', 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 10.0, 0.0, 0.0, 1))
        write(own_xf + recipe['xform_dyn_vel_offset'], struct.pack('<3f', 0.0, 0.0, 0.0))

        # TargetingSystem mode == 2 (targeting_handle2_offset)
        h_visible, h_hidden = 0x21041000, 0x21042000
        write(targ_if + recipe['targeting_mode_offset'], struct.pack('<I', 2))
        write(targ_if + recipe['targeting_handle2_offset'], struct.pack('<Q', h_visible))

        # Bucket 0: hidden node (0x800) -> visible locked node whose entity has WRONG vtable
        # Bucket 1: valid dynamic ship contact (must still be enriched after Phase 2 skips the bad vtable!)
        nd_hid, nd_vis, ent_bad = 0x21050000, 0x21050100, 0x21050200
        nd_good, h_good, ent_good, sc_g, sm_g, ca_g, xf_g = (
            0x21060000, 0x21061000, 0x21062000, 0x21063000, 0x21064000, 0x21065000, 0x21066000,
        )
        for bi in range(4):
            write(buckets_addr + bi * 8, struct.pack('<Q', buckets_addr + bi * 8))
        write(buckets_addr, struct.pack('<Q', nd_hid))
        write(buckets_addr + 8, struct.pack('<Q', nd_good))
        write(nd_hid, struct.pack('<QQIfII', nd_vis, h_hidden, 0, 500.0, 0, 0x800))
        write(nd_vis, struct.pack('<QQIfII', buckets_addr, h_visible, 0, 1234.5, 0, 0x01))
        write(h_visible + recipe['entity_handle_ent_offset'], struct.pack('<Q', ent_bad + recipe['entity_interface_to_base_offset']))
        write(ent_bad, struct.pack('<Q', mb + 0xDEADBEEF))  # mismatched entity vtable

        write(nd_good, struct.pack('<QQIfII', buckets_addr + 8, h_good, 0, 900.0, 0, 0x81))
        write(h_good + recipe['entity_handle_ent_offset'], struct.pack('<Q', ent_good + recipe['entity_interface_to_base_offset']))
        write(ent_good, struct.pack('<Q', mb + recipe['entity_vtable_rva']))
        write(ent_good + 0x10, struct.pack('<QQ', sc_g, ca_g))
        write(sc_g + 0x30, struct.pack('<Q', sm_g))
        write(sm_g + 162 * 16, struct.pack('<Q', 2))
        write(ca_g + 2 * 8, struct.pack('<Q', xf_g))
        write(xf_g, struct.pack('<Q', mb + recipe['xform_dynamic_vtable_rva']))
        write(xf_g + 0x410, b'\x01')
        write(xf_g + 0x188, struct.pack('<4f4f4f4f', 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 10.0, 0.0, 900.0, 1))
        write(xf_g + recipe['xform_dyn_vel_offset'], struct.pack('<3f', 0.0, 0.0, -80.0))

        # 0) Verify strict fake session actually catches collector owner-anchor & bounds violations
        s_chk = _EdgeSensorSession()
        s_chk.begin(64, 1000, fast=True)
        ent_iface = ent_good + recipe['entity_interface_to_base_offset']
        with self.assertRaises(PacketAnchorChanged):
            s_chk.read(ent_good, 0x20, h_good + recipe['entity_handle_ent_offset'], ent_good, 0x20)
        s_chk.begin(64, 1000, fast=True)
        with self.assertRaises(ValueError):
            s_chk.read(ent_good, 0x20, h_good + recipe['entity_handle_ent_offset'], ent_iface, 0x20)
        s_chk.discard()

        # 1) supports_fast_packet=False fails closed cleanly
        s_nofast = _EdgeSensorSession(fast=False)
        self.assertIsNone(read_sensor_snapshot(s_nofast, radar_obj_addr=robj_addr, build_id=BUILD_ID))
        self.assertEqual(s_nofast.read_calls, 0)

        # 2) Valid read under strict owner-anchor enforcement: mode=2 lock, +0x278 matrix,
        #    hidden 0x800 filtered, bad-vtable contact keeps Phase 1 distance, AND valid ship still gets 3D velocity!
        s_ok = _EdgeSensorSession()
        snap = read_sensor_snapshot(s_ok, radar_obj_addr=robj_addr, build_id=BUILD_ID, cache=RadarBridgeCache())
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.own_pos, (10.0, 0.0, 0.0))
        self.assertEqual(snap.locked_handle, h_visible)
        self.assertEqual(len(snap.contacts), 2)
        c_bad = next(c for c in snap.contacts if c.handle_obj == h_visible)
        c_good = next(c for c in snap.contacts if c.handle_obj == h_good)
        self.assertTrue(c_bad.is_locked)
        self.assertAlmostEqual(c_bad.distance_m, 1234.5, places=1)
        self.assertIsNone(c_bad.unit_xyz)
        self.assertTrue(c_good.is_dynamic)
        self.assertAlmostEqual(c_good.distance_m, 900.0, places=1)
        self.assertEqual(c_good.unit_xyz, (0.0, 0.0, 1.0))
        self.assertAlmostEqual(c_good.closing_speed_mps or 0.0, 80.0, places=1)
        rec = c_bad.to_record()
        self.assertEqual(rec['handle_obj'], hex(h_visible))
        self.assertEqual(rec['distance_m'], 1234.5)

        # 3) Mid-packet error discards cleanly via finally
        s_err = _EdgeSensorSession(raise_on_read=NativeReadError('mid_packet_fail'))
        self.assertIsNone(read_sensor_snapshot(s_err, radar_obj_addr=robj_addr, build_id=BUILD_ID))
        self.assertEqual(s_err.discard_calls, 1)
        self.assertIsNone(s_err.packet_id)

        # 4) Unvalidated end_retry fails closed
        s_unval = _EdgeSensorSession(end_retry_res={'validated': False})
        self.assertIsNone(read_sensor_snapshot(s_unval, radar_obj_addr=robj_addr, build_id=BUILD_ID))

        # 5) Non-unit own-ship basis vector fails closed
        write(own_xf + 0x278, struct.pack('<4f4f4f4f', 5.0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1))
        self.assertIsNone(read_sensor_snapshot(_EdgeSensorSession(), radar_obj_addr=robj_addr, build_id=BUILD_ID))
        # Restore valid unit basis
        write(own_xf + 0x278, struct.pack('<4f4f4f4f', 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1))

        # 6) Budget cap keeps total packet commands safely under _MAX_PACKET_COMMANDS even with 240 hidden nodes
        write(ss_base + recipe['contacts_hash_offset'], struct.pack('<2Q', buckets_addr, 20))
        for bi in range(20):
            baddr = buckets_addr + bi * 8
            prev = baddr
            for ci in range(12):
                nd = 0x22000000 + (bi * 12 + ci) * 0x40
                nxt = (0x22000000 + (bi * 12 + ci + 1) * 0x40) if ci < 11 else baddr
                write(nd, struct.pack('<QQIfII', nxt, h_hidden, 0, 500.0, 0, 0x800))
                if ci == 0:
                    write(baddr, struct.pack('<Q', nd))
        s_many = _EdgeSensorSession()
        snap_many = read_sensor_snapshot(s_many, radar_obj_addr=robj_addr, build_id=BUILD_ID)
        self.assertIsNotNone(snap_many)
        self.assertLess(s_many.read_calls, _MAX_PACKET_COMMANDS)

        # 7) maybe_enrich_with_sensors fails closed gracefully back to base RadarSnapshot
        base_rad = RadarSnapshot(visible=True, radar_obj_addr=robj_addr, targeted_position=(0.0, 0.0, 1.0))
        kept = maybe_enrich_with_sensors(_EdgeSensorSession(fast=False), base_rad, build_id=BUILD_ID)
        self.assertIs(kept, base_rad)

        # 8) RadarSnapshot.aim_position & RadarBridgeCache.invalidate & non-finite/bool guards
        rad_lead = RadarSnapshot(visible=True, targeted_position=(0.0, 0.0, 1.0), lead_position=(0.1, 0.0, 0.99))
        self.assertEqual(rad_lead.aim_position, (0.1, 0.0, 0.99))
        rad_rear_lead = RadarSnapshot(visible=True, targeted_position=(0.0, 0.0, 1.0), lead_position=(0.1, 0.0, -0.5))
        self.assertEqual(rad_rear_lead.aim_position, (0.0, 0.0, 1.0))
        rad_nan_lead = RadarSnapshot(visible=True, targeted_position=(0.0, 0.0, 1.0), lead_position=(float('nan'), 0.0, 1.0))
        self.assertEqual(rad_nan_lead.aim_position, (0.0, 0.0, 1.0))

        c_inv = RadarBridgeCache(
            radar_sys_addr=0x1000,
            gunsight_addr=0x2000,
            gunsight_vt=0x1234,
            gunsight_vt_off=0x158,
            gunsight_tree_count=5,
            gunsight_cached_nodes=((0x3000, 0),),
            gunsight_last_walk_mono=10.0,
            gunsight_last_locked_handle=0x9999,
        )
        c_inv.invalidate()
        self.assertIsNone(c_inv.radar_sys_addr)
        self.assertIsNone(c_inv.gunsight_addr)
        self.assertIsNone(c_inv.gunsight_vt)
        self.assertEqual(c_inv.gunsight_vt_off, 0)
        self.assertEqual(c_inv.gunsight_tree_count, 0)
        self.assertEqual(c_inv.gunsight_cached_nodes, ())
        self.assertEqual(c_inv.gunsight_last_locked_handle, 0)

        bad_blip = type('B', (), {'distance_m': True, 'distance_norm': float('nan')})()
        self.assertEqual(blip_sort_distance(bad_blip), 1e9 + 99.0)

    def test_radar_contact_supercruise_guard_and_hysteresis_prevent_oscillation(self) -> None:
        import time
        from elite_access.runtime.radar_compass import RadarCompassMixin
        from native.hubs.ship_state.bridges.radar import RadarBlip, RadarSnapshot

        class _Host(RadarCompassMixin):
            def __init__(self, supercruise: bool = False, combat: bool = False) -> None:
                self.engine = object()
                self.provider = None
                self._owner_thread_id = None
                self._cached_supercruise_active = supercruise
                self._cached_combat_context_active = combat
                self._manual_beacon_enabled = True
                self._latest_radar_snap = None
                self._latest_radar_snap_mono = 0.0
                self._latest_radar_target_pos = None
                self._latest_radar_target_mono = 0.0

            def _read_valid_state(self, sid: str):
                if sid == 'flight.supercruise':
                    return self._cached_supercruise_active
                if sid == 'controls.hardpoints':
                    return self._cached_combat_context_active
                return None

        def _mk_blip(aff: str, x: float, y: float, z: float, dist_m: float, hp: bool = False) -> RadarBlip:
            return RadarBlip(
                shape='rect', hollow=False, hardpoints=hp, targeted=False,
                affiliation=aff, x=x, y=y, z=z, rgba=(1.0, 0.5, 0.0, 1.0),
                distance_norm=0.5, clock=12, elevation='level', distance_m=dist_m,
            )

        now = time.monotonic()
        # 1. Supercruise blocks ambient unlocked neutral_orange traffic (prevents 120 <-> 45 flip-flop)
        host_sc = _Host(supercruise=True)
        host_sc._latest_radar_snap = RadarSnapshot(
            visible=True,
            blips=(
                _mk_blip('neutral_orange', -0.8, 0.0, -0.5, 1200.0),
                _mk_blip('neutral_orange', 0.0, 0.7, 0.7, 1250.0),
            ),
        )
        host_sc._latest_radar_snap_mono = now
        self.assertIsNone(host_sc._build_radar_contact_compass_snapshot())

        # Hostile interdictor in supercruise is still tracked
        host_sc._latest_radar_snap = RadarSnapshot(
            visible=True,
            blips=(
                _mk_blip('neutral_orange', 0.0, 0.7, 0.7, 900.0),
                _mk_blip('hostile_red', -0.8, 0.0, -0.5, 1400.0),
            ),
        )
        snap_sc_h = host_sc._build_radar_contact_compass_snapshot()
        self.assertIsNotNone(snap_sc_h)
        assert snap_sc_h is not None
        self.assertFalse(snap_sc_h.in_front)

        # Peaceful normal space also blocks ambient unlocked neutral_orange traffic
        host_peace = _Host(supercruise=False, combat=False)
        host_peace._latest_radar_snap = RadarSnapshot(
            visible=True,
            blips=(
                _mk_blip('neutral_orange', -0.8, 0.0, -0.5, 1000.0),
                _mk_blip('neutral_orange', 0.0, 0.7, 0.7, 1020.0),
            ),
        )
        host_peace._latest_radar_snap_mono = now
        self.assertIsNone(host_peace._build_radar_contact_compass_snapshot())

        # 2. Normal space combat hysteresis holds sticky unlocked ship when a rival is only slightly closer
        host_ns = _Host(supercruise=False, combat=True)
        ship_a = _mk_blip('neutral_orange', -0.8, 0.0, -0.5, 1000.0)   # left-behind
        ship_b = _mk_blip('neutral_orange', 0.0, 0.7, 0.7, 1020.0)     # up-ahead
        host_ns._latest_radar_snap = RadarSnapshot(visible=True, blips=(ship_a, ship_b))
        host_ns._latest_radar_snap_mono = now
        c1 = host_ns._build_radar_contact_compass_snapshot()
        self.assertIsNotNone(c1)
        assert c1 is not None
        self.assertFalse(c1.in_front)

        # Next tick: ship_b nudges 4% closer (960m vs 1000m) -> hysteresis holds ship_a!
        ship_b_closer = _mk_blip('neutral_orange', 0.0, 0.7, 0.7, 960.0)
        host_ns._latest_radar_snap = RadarSnapshot(visible=True, blips=(ship_a, ship_b_closer))
        host_ns._latest_radar_snap_mono = now
        c2 = host_ns._build_radar_contact_compass_snapshot()
        self.assertIsNotNone(c2)
        assert c2 is not None
        self.assertFalse(c2.in_front)

        # When ship_b becomes significantly closer (<= 80%: 750m) OR hostile -> switches cleanly!
        ship_b_much_closer = _mk_blip('neutral_orange', 0.0, 0.7, 0.7, 750.0)
        host_ns._latest_radar_snap = RadarSnapshot(visible=True, blips=(ship_a, ship_b_much_closer))
        host_ns._latest_radar_snap_mono = now
        c3 = host_ns._build_radar_contact_compass_snapshot()
        self.assertIsNotNone(c3)
        assert c3 is not None
        self.assertTrue(c3.in_front)

    def test_is_supercruise_active_tolerates_minimal_mixin_host_without_engine(self) -> None:
        import time
        from elite_access.runtime.radar_compass import RadarCompassMixin
        from native.hubs.ship_state.bridges.radar import RadarBlip, RadarSnapshot

        class _MinimalMixinHost(RadarCompassMixin):
            def __init__(self, cached_flags=None, cached_sc: bool = False) -> None:
                if cached_flags is not None:
                    self._cached_flight_flags = cached_flags
                if cached_sc:
                    self._cached_supercruise_active = True
                self._latest_radar_snap = None
                self._latest_radar_snap_mono = 0.0

        def _mk_blip(aff: str, x: float, y: float, z: float) -> RadarBlip:
            return RadarBlip(
                shape='pyramid', hollow=False, hardpoints=(aff == 'hostile_red'), targeted=False,
                affiliation=aff, x=x, y=y, z=z, rgba=(1.0, 0.1, 0.0, 1.0),
                distance_norm=0.5, clock=12, elevation='level', distance_m=800.0,
            )

        now = time.monotonic()
        # 1. Host with _cached_flight_flags but no engine / no _read_valid_state does not raise
        host_normal = _MinimalMixinHost(cached_flags={'hardpoints': True, 'in_danger': True})
        self.assertFalse(host_normal._is_supercruise_active())
        host_normal._latest_radar_snap = RadarSnapshot(
            visible=True,
            blips=(_mk_blip('hostile_red', 0.4, 0.0, 0.8),),
        )
        host_normal._latest_radar_snap_mono = now
        self.assertIsNotNone(host_normal._build_radar_contact_compass_snapshot())

        # 2. Cached supercruise flag suppresses neutral ambient blips even without engine
        host_sc_flags = _MinimalMixinHost(cached_flags={'supercruise': True})
        self.assertTrue(host_sc_flags._is_supercruise_active())
        host_sc_flags._latest_radar_snap = RadarSnapshot(
            visible=True,
            blips=(_mk_blip('neutral_orange', 0.2, 0.0, 0.9),),
        )
        host_sc_flags._latest_radar_snap_mono = now
        self.assertIsNone(host_sc_flags._build_radar_contact_compass_snapshot())

        # 3. Fallback to _cached_supercruise_active when _cached_flight_flags is absent
        host_sc_attr = _MinimalMixinHost(cached_flags=None, cached_sc=True)
        self.assertTrue(host_sc_attr._is_supercruise_active())


class RadarCelestialBridgeTests(unittest.TestCase):
    """Offline tests for radar_obj + 0x90 celestial icon_type, danger RGBA, and packet budget."""

    def test_classify_danger_rgba_table(self) -> None:
        from native.hubs.ship_state.bridges.radar_models import classify_danger_rgba

        crimson = (76 / 255.0, 3 / 255.0, 7 / 255.0, 1.0)
        amber = (79 / 255.0, 30 / 255.0, 0.0, 1.0)
        cases = [
            (crimson, True),
            (amber, False),
            ((0.20, 0.05, 0.0, 1.0), True),
            ((0.199, 0.01, 0.0, 1.0), False),
            ((0.30, 0.051, 0.0, 1.0), False),
            (None, False),
            ((0.3, 0.01, 0.0), False),
            ((True, 0.01, 0.0, 1.0), False),
            ((float('nan'), 0.01, 0.0, 1.0), False),
            ((0.30, float('inf'), 0.0, 1.0), False),
            ((3.0, 0.0, 0.0, 1.0), False),
        ]
        for rgba, expected in cases:
            with self.subTest(rgba=rgba):
                self.assertIs(classify_danger_rgba(rgba), expected)

    @staticmethod
    def _pack_celestial_entry(
        entry_va: int,
        *,
        entry_kind: int,
        icon_type: int | None,
        scale: float,
        pos: tuple[float, float, float],
        has_sphere_a: bool = False,
        has_sphere_b: bool = False,
        radius: float = 0.0,
        rgba_bytes: tuple[int, int, int, int] = (79, 30, 0, 255),
        style: int = 0,
        icon_ptr_override: int | None = None,
        icon_cnt_override: int | None = None,
    ) -> bytes:
        buf = bytearray(0xD0)
        struct.pack_into('<I', buf, 0x00, entry_kind)
        if icon_type is not None:
            struct.pack_into('<If', buf, 0x30, icon_type, scale)
            cnt = 1 if icon_cnt_override is None else icon_cnt_override
            ptr = (entry_va + 0x30) if icon_ptr_override is None else icon_ptr_override
            struct.pack_into('<QQQ', buf, 0x80, 3, cnt, ptr)
        else:
            struct.pack_into('<QQQ', buf, 0x80, 3, 0, entry_va + 0x30)
        struct.pack_into('<3f', buf, 0xA0, *pos)
        buf[0xBC] = 1 if has_sphere_a else 0
        buf[0xBD] = 1 if has_sphere_b else 0
        struct.pack_into('<f', buf, 0xC0, radius)
        struct.pack_into('<4B', buf, 0xC4, *rgba_bytes)
        struct.pack_into('<I', buf, 0xC8, style)
        return bytes(buf)

    def test_radar_obj_inline_icons_sphere_matching_and_strict_owner_anchors(self) -> None:
        mem: dict[int, bytes] = {}
        sys_addr = 0x100000
        views_arr = 0x110000
        view_addr = 0x120000
        pairs_arr = 0x130000
        robj_addr = 0x135000
        rinst_addr = 0x140000
        entries_arr = 0x150000
        body_buf_addr = 0x200000
        small_buf_addr = 0x210000

        def write(addr: int, data: bytes) -> None:
            for idx, b in enumerate(data):
                mem[addr + idx] = bytes((b,))

        sys_buf = bytearray(0x100)
        struct.pack_into('<QQ', sys_buf, RADAR_VIEWS_OFFSET, 1, views_arr)
        write(sys_addr, bytes(sys_buf))
        write(views_arr, struct.pack('<Q', view_addr))

        view_buf = bytearray(0x80)
        struct.pack_into('<QQ', view_buf, VIEW_PAIRS_OFFSET, 1, pairs_arr)
        write(view_addr, bytes(view_buf))
        write(pairs_arr, struct.pack('<QQ', robj_addr, rinst_addr))

        # radar_obj + 0x90 -> [cap=8, cnt=5, ptr=entries_arr]
        robj_buf = bytearray(0xB0)
        struct.pack_into('<QQQ', robj_buf, 0x90, 8, 5, entries_arr)
        write(robj_addr, bytes(robj_buf))

        entries_blob = b''.join([
            self._pack_celestial_entry(
                entries_arr + 0 * 0xD0,
                entry_kind=7, icon_type=5, scale=1.25, pos=(1.0, 0.0, 2.0),
                has_sphere_a=True, radius=0.80, rgba_bytes=(79, 30, 0, 255), style=0,
            ),
            self._pack_celestial_entry(
                entries_arr + 1 * 0xD0,
                entry_kind=7, icon_type=7, scale=3.0, pos=(-0.50, 0.20, 0.90),
                has_sphere_b=True, radius=0.45, rgba_bytes=(76, 3, 7, 255), style=0,
            ),
            self._pack_celestial_entry(
                entries_arr + 2 * 0xD0,
                entry_kind=7, icon_type=6, scale=0.4444, pos=(0.30, -0.10, -0.40),
                has_sphere_a=True, radius=0.12, rgba_bytes=(79, 30, 0, 255), style=0,
            ),
            self._pack_celestial_entry(
                entries_arr + 3 * 0xD0,
                entry_kind=7, icon_type=8, scale=0.50, pos=(3.0, 0.0, 4.0),
                has_sphere_a=False, radius=0.0, rgba_bytes=(79, 30, 0, 255), style=0,
            ),
            self._pack_celestial_entry(
                entries_arr + 4 * 0xD0,
                entry_kind=0, icon_type=None, scale=0.0, pos=(0.1, 0.0, 0.2),
                has_sphere_a=False,
            ),
        ])
        write(entries_arr, entries_blob)

        # Body spheres: star exact, planet within 0.025 (dist ~ 0.014), unmatched far sphere (> 0.025)
        body_spheres = [
            (79 / 255.0, 30 / 255.0, 0.0, 1.0, 1.0, 0.0, 2.0, 0.80),
            (76 / 255.0, 3 / 255.0, 7 / 255.0, 1.0, -0.49, 0.21, 0.90, 0.45),
            (0.5, 0.4, 0.0, 1.0, 5.0, 0.0, 5.0, 0.30),
        ]
        small_spheres = [
            (79 / 255.0, 30 / 255.0, 0.0, 1.0, 0.30, -0.10, -0.40, 0.12),
        ]
        write(body_buf_addr, b''.join(struct.pack('<8f', *s) for s in body_spheres))
        write(small_buf_addr, b''.join(struct.pack('<8f', *s) for s in small_spheres))

        rinst = bytearray(RADAR_INST_READ_SIZE)
        rinst[RADAR_VISIBLE_OFFSET] = 1
        struct.pack_into('<QQQ', rinst, 0x1E0, len(body_spheres), len(body_spheres), body_buf_addr)
        struct.pack_into('<QQQ', rinst, 0xC0, len(small_spheres), len(small_spheres), small_buf_addr)
        write(rinst_addr, bytes(rinst))

        class _StrictRadarSession:
            module_base = 0x7FF600000000
            build_id = BUILD_ID
            supports_vtable_scan = True
            supports_fast_packet = True
            closed = False
            connection_failed = False
            packet_id: int | None = None

            def scan_vtable(self, rva: int, *, max_hits: int = 4, max_ms: int = 3000):
                return [sys_addr] if rva == RADAR_VT else []

            def begin(self, *_a, **_kw):
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return {'validated': True}

            def discard(self):
                self.packet_id = None

            def object_fields(self, addr: int, expected_vt: int, fields):
                assert expected_vt == RADAR_VT
                return {(off, sz): _raw_mem_read(mem, addr + off, sz) for off, sz in fields}

            def read(self, addr: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
                return _strict_collector_read(self, mem, addr, size, owner_slot, expected_owner, span)

        game = {'pid': 301, 'creation': 't0'}
        snap = read_radar_snapshot(_StrictRadarSession(), game=game, cache=RadarBridgeCache(), now_mono=1.0)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertTrue(snap.visible)
        self.assertEqual(len(snap.celestial_entries), 4)
        self.assertEqual([e.body_class for e in snap.celestial_entries], ['star', 'planet', 'moon', 'other_celestial'])
        self.assertEqual(len(snap.spheres), 3)

        by_class = {s.body_class: s for s in snap.spheres}
        self.assertIn('star', by_class)
        self.assertIn('planet', by_class)
        self.assertIn('unknown', by_class)
        self.assertFalse(by_class['star'].is_danger_rgba)
        self.assertTrue(by_class['planet'].is_danger_rgba)
        self.assertFalse(by_class['unknown'].is_danger_rgba)
        self.assertEqual(by_class['planet'].to_record()['body_class'], 'planet')
        self.assertTrue(by_class['planet'].to_record()['is_danger_rgba'])
        self.assertEqual(len(snap.small_spheres), 1)
        self.assertEqual(snap.small_spheres[0].body_class, 'moon')

    def test_heap_spilled_icon_fallback_cap_and_packet_anchor_propagation(self) -> None:
        from native.hubs.ship_state.bridges.radar_celestial import (
            MAX_HEAP_ICON_FALLBACK_READS,
            read_radar_celestial_entries,
        )

        mem: dict[int, bytes] = {}
        pairs_arr = 0x400000
        robj_addr = 0x410000
        entries_arr = 0x420000
        heap_icon_base = 0x430000

        def write(addr: int, data: bytes) -> None:
            for idx, b in enumerate(data):
                mem[addr + idx] = bytes((b,))

        write(pairs_arr, struct.pack('<QQ', robj_addr, 0x405000))
        robj_buf = bytearray(0xB0)
        struct.pack_into('<QQQ', robj_buf, 0x90, 6, 6, entries_arr)
        write(robj_addr, bytes(robj_buf))

        icons = (5, 6, 7, 8, 5, 7)
        blobs: list[bytes] = []
        for idx, ic in enumerate(icons):
            ip = heap_icon_base + idx * 0x40
            write(ip, struct.pack('<If', ic, 1.0))
            blobs.append(
                self._pack_celestial_entry(
                    entries_arr + idx * 0xD0,
                    entry_kind=7,
                    icon_type=0,
                    scale=0.0,
                    pos=(float(idx), 0.0, 1.0),
                    has_sphere_a=False,
                    icon_ptr_override=ip,
                    icon_cnt_override=1,
                )
            )
        write(entries_arr, b''.join(blobs))

        class _HeapIconSession:
            packet_id = 1
            read_calls = 0

            def read(self, addr: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
                self.read_calls += 1
                return _strict_collector_read(self, mem, addr, size, owner_slot, expected_owner, span)

        sess = _HeapIconSession()
        entries = read_radar_celestial_entries(sess, robj_addr, pairs_arr)
        self.assertEqual(len(entries), 6)
        self.assertEqual(
            [e.body_class for e in entries],
            ['star', 'moon', 'planet', 'other_celestial', 'unknown', 'unknown'],
        )
        # 1 obj header + 1 entries array + MAX_HEAP_ICON_FALLBACK_READS (4)
        self.assertEqual(sess.read_calls, 2 + MAX_HEAP_ICON_FALLBACK_READS)

        # PacketAnchorChanged MUST propagate rather than being swallowed
        class _AnchorSession:
            def read(self, *_args):
                raise PacketAnchorChanged(1, 'anchor_changed_in_celestial')

        with self.assertRaises(PacketAnchorChanged):
            read_radar_celestial_entries(_AnchorSession(), robj_addr, pairs_arr)

        # NativeReadError fails open to () without raising
        class _ReadErrSession:
            def read(self, *_args):
                raise NativeReadError('unmapped_robj')

        self.assertEqual(read_radar_celestial_entries(_ReadErrSession(), robj_addr, pairs_arr), ())

    def test_radar_fusion_preserves_celestial_entries_and_packet_budget(self) -> None:
        from native.hubs.ship_state.bridges.radar import (
            BLIP_BUCKETS,
            SPHERE_BUCKETS,
            _MAX_RADAR_INST_READS,
            _MAX_VIEWS,
            _PACKET_MAX_COMMANDS,
        )
        from native.hubs.ship_state.bridges.radar_celestial import MAX_HEAP_ICON_FALLBACK_READS
        from native.hubs.ship_state.bridges.radar_fusion import enrich_radar_snapshot_with_sensors
        from native.hubs.ship_state.bridges.radar_models import RadarCelestialEntry, RadarSnapshot, RadarSphere
        from native.hubs.ship_state.bridges.sensor import SensorContact, SensorSnapshot

        # Worst-case packet commands including radar_celestial (1 header + 1 blob + 4 heap icon reads)
        worst_case_with_celestials = (
            1 + 1 + (2 * _MAX_VIEWS) + _MAX_RADAR_INST_READS
            + len(SPHERE_BUCKETS) + len(BLIP_BUCKETS) + 1
            + 2 + MAX_HEAP_ICON_FALLBACK_READS
        )
        self.assertLessEqual(worst_case_with_celestials, _PACKET_MAX_COMMANDS)

        cel_entry = RadarCelestialEntry(
            entry_kind=7,
            icon_type=7,
            body_class='planet',
            scale=3.0,
            x=0.0,
            y=0.0,
            z=1.5,
            has_sphere=True,
            radius=0.5,
            rgba=(76 / 255.0, 3 / 255.0, 7 / 255.0, 1.0),
            is_danger_rgba=True,
            style=0,
        )
        sphere = RadarSphere(
            kind='body',
            is_hazard=False,
            x=0.0,
            y=0.0,
            z=1.5,
            radius=0.5,
            rgba=(76 / 255.0, 3 / 255.0, 7 / 255.0, 1.0),
            distance_norm=1.5,
            clock=12,
            elevation='level',
            escape_local_ruf=(0.0, 1.0, 0.0),
            escape_direction_code='up',
            behind_safe=False,
            body_class='planet',
            is_danger_rgba=True,
        )
        snap = RadarSnapshot(
            visible=True,
            spheres=(sphere,),
            celestial_entries=(cel_entry,),
        )
        sensor = SensorSnapshot(
            sensor_addr=0x20000000,
            own_pos=(0.0, 0.0, 0.0),
            own_vel=(0.0, 0.0, 50.0),
            own_speed_mps=50.0,
            locked_handle=0,
            contacts=(
                SensorContact(
                    handle_obj=0x11110,
                    flags=0x01,
                    distance_m=1500.0,
                    is_locked=False,
                    is_dynamic=False,
                    local_xyz_m=(0.0, 0.0, 1500.0),
                    unit_xyz=(0.0, 0.0, 1.0),
                ),
            ),
        )
        fused = enrich_radar_snapshot_with_sensors(snap, sensor)
        self.assertEqual(fused.celestial_entries, (cel_entry,))
        self.assertEqual(fused.spheres[0].body_class, 'planet')
        self.assertTrue(fused.spheres[0].is_danger_rgba)


if __name__ == '__main__':
    unittest.main()
