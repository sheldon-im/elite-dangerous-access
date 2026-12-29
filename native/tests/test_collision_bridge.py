"""Offline unit tests for native.hubs.ship_state.bridges.collision (pure-RPM CollisionWarning reader)."""
from __future__ import annotations

import struct
import unittest

from elite_access.native_client import NativeReadError
from native.hubs.ship_state.bridges import collision as cb
from native.collector.packet_session import PacketAnchorChanged

BUILD_ID = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
CW_VT = 0x5337868
MOD_BASE = 0x7FF6857D0000
GAME = {'pid': 35092, 'creation': 134405940244901833, 'path': 'EliteDangerous64.exe'}


def _pack_cw_fields(
    *,
    impact_state: int = 0,
    prox_state: int = 0,
    impact_pt: tuple[float, float, float] = (0.0, 0.0, 0.0),
    obs_dur: float = 0.0,
    sweep_start: tuple[float, float, float] = (100.0, 200.0, 300.0),
    sweep_end: tuple[float, float, float] = (100.0, 200.0, 350.0),
    hit_count: int = 0,
    hit0_pt: tuple[float, float, float] = (0.0, 0.0, 0.0),
    hit0_nrm: tuple[float, float, float] = (0.0, 0.0, 0.0),
    hit0_dist: float = 0.0,
    p578: int = 0x1D474FB6F70,
) -> dict[tuple[int, int], bytes]:
    return {
        (cb.CW_IMPACT_STATE_OFFSET, 8): struct.pack('<ii', impact_state, prox_state),
        (cb.CW_IMPACT_PT_OFFSET, 20): struct.pack('<4ff', impact_pt[0], impact_pt[1], impact_pt[2], 0.0, obs_dur),
        (cb.CW_SWEEP_START_OFFSET, 32): struct.pack(
            '<8f',
            sweep_start[0], sweep_start[1], sweep_start[2], 0.0,
            sweep_end[0], sweep_end[1], sweep_end[2], 0.0,
        ),
        (cb.CW_SWEEP_HIT_COUNT_OFFSET, 4): struct.pack('<I', hit_count),
        (cb.CW_HIT0_PT_OFFSET, 32): struct.pack(
            '<8f',
            hit0_pt[0], hit0_pt[1], hit0_pt[2], 0.0,
            hit0_nrm[0], hit0_nrm[1], hit0_nrm[2], 0.0,
        ),
        (cb.CW_HIT0_DIST_OFFSET, 4): struct.pack('<f', hit0_dist),
        (cb.CW_OUTER_BODY_PTR_OFFSET, 8): struct.pack('<Q', p578),
    }


def _pack_matrix(
    right=(1.0, 0.0, 0.0),
    up=(0.0, 1.0, 0.0),
    fwd=(0.0, 0.0, 1.0),
    pos=(100.0, 200.0, 300.0),
) -> bytes:
    return struct.pack(
        '<16f',
        right[0], right[1], right[2], 0.0,
        up[0], up[1], up[2], 0.0,
        fwd[0], fwd[1], fwd[2], 0.0,
        pos[0], pos[1], pos[2], 1.0,
    )


class _FakeSession:
    def __init__(
        self,
        *,
        hits: tuple[int, ...] = (0x1D441370080, 0x1D441370620),
        fields_by_addr: dict[int, dict[tuple[int, int], bytes]] | None = None,
        reads_by_addr: dict[int, bytes] | None = None,
        build_id: str = BUILD_ID,
        supports_vtable_scan: bool = True,
        game: dict | None = None,
        raise_on_object_fields: Exception | None = None,
        raise_on_end_retry: Exception | None = None,
        end_retry_result: dict | None = None,
        on_end_retry=None,
    ) -> None:
        self.build_id = build_id
        self.module_base = MOD_BASE
        self.supports_vtable_scan = supports_vtable_scan
        self.game = dict(GAME) if game is None else game
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self._next_packet_id = 1
        self._hits = hits
        self._fields_by_addr = fields_by_addr or {}
        self._reads_by_addr = reads_by_addr or {}
        self._raise = raise_on_object_fields
        self._raise_on_end_retry = raise_on_end_retry
        self._end_retry_result = {'validated': True} if end_retry_result is None else end_retry_result
        self._on_end_retry = on_end_retry
        self.scan_calls = 0
        self.begin_calls = 0
        self.end_calls = 0
        self.end_retry_calls = 0
        self.discard_calls = 0
        self.packet_open = False

    def scan_vtable(self, vtable_rva: int, *, max_hits: int = 8, max_ms: int = 3000) -> tuple[int, ...]:
        if self.packet_id is not None:
            raise ValueError('scan_vtable_forbidden_in_packet')
        self.scan_calls += 1
        return self._hits[:max_hits]

    def begin(self, max_requests: int, max_ms: int, *, fast: bool = False) -> None:
        if self.packet_id is not None:
            raise ValueError('packet_already_open')
        self.begin_calls += 1
        self.packet_id = self._next_packet_id
        self._next_packet_id += 1
        self.packet_open = True

    def end(self) -> dict:
        self.end_calls += 1
        self.packet_id = None
        self.packet_open = False
        return {'validated': True}

    def end_retry(self) -> dict:
        self.end_retry_calls += 1
        if self._on_end_retry is not None:
            self._on_end_retry()
        if self._raise_on_end_retry is not None:
            exc = self._raise_on_end_retry
            if isinstance(exc, PacketAnchorChanged):
                self.packet_id = None
                self.packet_open = False
            raise exc
        self.packet_id = None
        self.packet_open = False
        return dict(self._end_retry_result)

    def discard(self) -> dict:
        self.discard_calls += 1
        self.packet_id = None
        self.packet_open = False
        return {'packet_invalidated': True}

    def object_fields(self, address: int, vtable_rva: int, fields):
        if self._raise is not None:
            exc = self._raise
            if isinstance(exc, PacketAnchorChanged):
                self.packet_id = None
                self.packet_open = False
            raise exc
        return self._fields_by_addr[address]

    def read(self, address: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
        return self._reads_by_addr[address][:size]


class CollisionBridgeTests(unittest.TestCase):
    def test_selects_active_pool_slot_and_suppresses_stale_hit_when_clear(self) -> None:
        inactive_addr = 0x1D441370620
        active_addr = 0x1D441370080
        p578 = 0x1D474FB6F70
        p_xform = 0x1D46A61F730
        sess = _FakeSession(
            hits=(inactive_addr, active_addr),
            fields_by_addr={
                inactive_addr: _pack_cw_fields(p578=0),
                active_addr: _pack_cw_fields(
                    impact_state=0,
                    prox_state=1,
                    impact_pt=(5000.0, 1200.0, -3000.0),
                    hit0_pt=(5000.0, 1200.0, -3000.0),
                    hit0_nrm=(-1.0, 0.0, 0.0),
                    hit0_dist=2.76,
                    p578=p578,
                ),
            },
            reads_by_addr={
                p578 + cb.BODY_XFORM_PTR_OFFSET: struct.pack('<Q', p_xform),
                p_xform + cb.XFORM_MATRIX_OFFSET: _pack_matrix(pos=(100.0, 200.0, 300.0)),
            },
        )
        cache = cb.CollisionBridgeCache()
        snap = cb.read_collision_spatial(sess, game=GAME, cache=cache, now_mono=10.0)
        self.assertIsNotNone(snap)
        self.assertEqual(snap.cw_addr, active_addr)
        self.assertEqual(cache.cw_addr, active_addr)
        self.assertEqual(snap.ship_position, (100.0, 200.0, 300.0))
        self.assertEqual(snap.impact_state, 0)
        self.assertEqual(snap.proximity_state, 1)
        # Critical stale-data guard: hit fields must be None when impact_state == 0.
        self.assertIsNone(snap.impact_point_world)
        self.assertIsNone(snap.impact_normal_world)
        self.assertIsNone(snap.impact_distance_m)
        self.assertIsNone(snap.escape_direction_code)
        self.assertEqual(sess.scan_calls, 1)

        # Second call reuses cached cw_addr without rescanning vtables.
        snap2 = cb.read_collision_spatial(sess, game=GAME, cache=cache, now_mono=10.5)
        self.assertIsNotNone(snap2)
        self.assertEqual(sess.scan_calls, 1)

    def test_active_impact_computes_distance_and_ship_local_escape_direction(self) -> None:
        addr = 0x1D441370080
        p578 = 0x1D474FB6F70
        p_xform = 0x1D46A61F730
        # Ship at (100, 200, 300), identity axes (Right=+X, Up=+Y, Fwd=+Z).
        # Obstacle wall 35m ahead with normal pointing +X (right) and +Y (up).
        inv_s2 = 0.70710678
        sess = _FakeSession(
            hits=(addr,),
            fields_by_addr={
                addr: _pack_cw_fields(
                    impact_state=2,
                    prox_state=2,
                    impact_pt=(100.0, 195.0, 335.0),
                    hit_count=1,
                    hit0_pt=(100.0, 195.0, 335.0),
                    hit0_nrm=(inv_s2, inv_s2, 0.0),
                    hit0_dist=35.2,
                    p578=p578,
                ),
            },
            reads_by_addr={
                p578 + cb.BODY_XFORM_PTR_OFFSET: struct.pack('<Q', p_xform),
                p_xform + cb.XFORM_MATRIX_OFFSET: _pack_matrix(pos=(100.0, 200.0, 300.0)),
            },
        )
        snap = cb.read_collision_spatial(sess, game=GAME, cache=cb.CollisionBridgeCache(), now_mono=1.0)
        self.assertIsNotNone(snap)
        self.assertEqual(snap.impact_state, 2)
        self.assertAlmostEqual(snap.impact_distance_m, 35.2, places=1)
        self.assertEqual(snap.escape_direction_code, 'up_right')
        self.assertIsNotNone(snap.impact_local_ruf)
        self.assertAlmostEqual(snap.impact_local_ruf[2], 35.0, places=1)

    def test_stale_hit0_normal_is_rejected_and_falls_back_to_impact_local(self) -> None:
        addr = 0x1D441370080
        p578 = 0x1D474FB6F70
        p_xform = 0x1D46A61F730
        reads = {
            p578 + cb.BODY_XFORM_PTR_OFFSET: struct.pack('<Q', p_xform),
            p_xform + cb.XFORM_MATRIX_OFFSET: _pack_matrix(pos=(100.0, 200.0, 300.0)),
        }
        # Fresh obstacle is 20m right and 20m ahead -> impact_local=(+20, 0, +20), safe escape is 'left'.
        # Stale hit0 from a previous obstacle has an opposing +X normal ('right', straight into the wall!).
        stale_cases = (
            (
                'stale_hit0_pt_far_from_impact_pt',
                dict(hit_count=1, hit0_pt=(50.0, 200.0, 320.0), hit0_nrm=(1.0, 0.0, 0.0), hit0_dist=28.0),
            ),
            (
                'zero_sweep_hit_count',
                dict(hit_count=0, hit0_pt=(120.0, 200.0, 320.0), hit0_nrm=(1.0, 0.0, 0.0), hit0_dist=28.0),
            ),
            (
                'stale_hit0_distance_mismatch',
                dict(hit_count=1, hit0_pt=(120.0, 200.0, 320.0), hit0_nrm=(1.0, 0.0, 0.0), hit0_dist=250.0),
            ),
        )
        for label, hit0_kwargs in stale_cases:
            with self.subTest(case=label):
                sess = _FakeSession(
                    hits=(addr,),
                    fields_by_addr={
                        addr: _pack_cw_fields(
                            impact_state=2,
                            prox_state=2,
                            impact_pt=(120.0, 200.0, 320.0),
                            p578=p578,
                            **hit0_kwargs,
                        ),
                    },
                    reads_by_addr=reads,
                )
                snap = cb.read_collision_spatial(sess, game=GAME, cache=cb.CollisionBridgeCache(), now_mono=2.0)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertEqual(snap.impact_state, 2)
                self.assertIsNone(snap.impact_normal_world)
                self.assertIsNone(snap.escape_local_ruf)
                self.assertEqual(snap.escape_direction_code, 'left')
                self.assertAlmostEqual(snap.impact_distance_m or 0.0, 28.284, places=2)

    def test_classify_escape_direction_all_axes_and_head_on_reverse(self) -> None:
        self.assertEqual(cb.classify_escape_direction((0.0, 1.0, 0.0)), 'up')
        self.assertEqual(cb.classify_escape_direction((0.0, -1.0, 0.0)), 'down')
        self.assertEqual(cb.classify_escape_direction((-1.0, 0.0, 0.0)), 'left')
        self.assertEqual(cb.classify_escape_direction((1.0, 0.0, 0.0)), 'right')
        self.assertEqual(cb.classify_escape_direction((-0.7, 0.7, 0.0)), 'up_left')
        self.assertEqual(cb.classify_escape_direction((0.7, -0.7, 0.0)), 'down_right')
        self.assertEqual(cb.classify_escape_direction((0.0, 0.0, -1.0)), 'reverse')
        # Fallback from impact_local_ruf when normal is missing: obstacle on right -> evade left.
        self.assertEqual(cb.classify_escape_direction(None, (15.0, 0.0, 20.0)), 'left')

    def test_invalidates_cache_on_vtable_mismatch_and_fails_closed_on_unknown_build(self) -> None:
        addr = 0x1D441370080
        cache = cb.CollisionBridgeCache(
            module_base=MOD_BASE,
            cw_vtable_rva=CW_VT,
            cw_addr=addr,
            pid=GAME['pid'],
            creation=str(GAME['creation']),
            build_id=BUILD_ID,
        )
        sess = _FakeSession(raise_on_object_fields=PacketAnchorChanged(1, 'object_vtable_mismatch'))
        self.assertIsNone(cb.read_collision_spatial(sess, game=GAME, cache=cache, now_mono=20.0))
        self.assertIsNone(cache.cw_addr)

        sess_bad = _FakeSession(build_id='0' * 64)
        self.assertIsNone(cb.read_collision_spatial(sess_bad, game=GAME, cache=cb.CollisionBridgeCache(), now_mono=20.0))

    def test_end_retry_runs_before_caching_and_fails_closed_on_unvalidated_packet(self) -> None:
        addr = 0x1D441370080
        p578 = 0x1D474FB6F70
        p_xform = 0x1D46A61F730
        fields = {addr: _pack_cw_fields(impact_state=0, prox_state=0, p578=p578)}
        reads = {
            p578 + cb.BODY_XFORM_PTR_OFFSET: struct.pack('<Q', p_xform),
            p_xform + cb.XFORM_MATRIX_OFFSET: _pack_matrix(pos=(100.0, 200.0, 300.0)),
        }

        cache = cb.CollisionBridgeCache()
        addr_during_end: list[int | None] = []
        sess = _FakeSession(
            hits=(addr,),
            fields_by_addr=fields,
            reads_by_addr=reads,
            on_end_retry=lambda: addr_during_end.append(cache.cw_addr),
        )
        snap = cb.read_collision_spatial(sess, game=GAME, cache=cache, now_mono=10.0)
        self.assertIsNotNone(snap)
        self.assertEqual(addr_during_end, [None])
        self.assertEqual(cache.cw_addr, addr)
        self.assertEqual(sess.end_retry_calls, 1)
        self.assertEqual(sess.end_calls, 0)
        self.assertEqual(sess.discard_calls, 0)

        # PacketAnchorChanged on end_retry fails closed and does NOT cache cw_addr.
        cache_anchor = cb.CollisionBridgeCache()
        sess_anchor = _FakeSession(
            hits=(addr,),
            fields_by_addr=fields,
            reads_by_addr=reads,
            raise_on_end_retry=PacketAnchorChanged(1, 'packet_anchor_changed_at_end'),
        )
        self.assertIsNone(cb.read_collision_spatial(sess_anchor, game=GAME, cache=cache_anchor, now_mono=20.0))
        self.assertIsNone(cache_anchor.cw_addr)
        self.assertEqual(sess_anchor.end_retry_calls, 1)
        self.assertEqual(sess_anchor.end_calls, 0)
        self.assertEqual(sess_anchor.discard_calls, 0)

        # Unvalidated dict from end_retry fails closed and does NOT cache cw_addr.
        cache_unval = cb.CollisionBridgeCache()
        sess_unval = _FakeSession(
            hits=(addr,),
            fields_by_addr=fields,
            reads_by_addr=reads,
            end_retry_result={'validated': False},
        )
        self.assertIsNone(cb.read_collision_spatial(sess_unval, game=GAME, cache=cache_unval, now_mono=30.0))
        self.assertIsNone(cache_unval.cw_addr)
        self.assertEqual(sess_unval.end_retry_calls, 1)
        self.assertEqual(sess_unval.end_calls, 0)

        # Cached read also fails closed on unvalidated end_retry without calling terminal end().
        sess_cached = _FakeSession(
            hits=(addr,),
            fields_by_addr=fields,
            reads_by_addr=reads,
            end_retry_result={'validated': False},
        )
        self.assertIsNone(cb.read_collision_spatial(sess_cached, game=GAME, cache=cache, now_mono=11.0))
        self.assertEqual(sess_cached.end_retry_calls, 1)
        self.assertEqual(sess_cached.end_calls, 0)
        self.assertEqual(cache.cw_addr, addr)

    def test_mid_packet_error_discards_instead_of_end_and_upfront_guards_fail_closed(self) -> None:
        addr = 0x1D441370080

        # Mid-packet error during scan calls discard(), never end().
        sess_err = _FakeSession(
            hits=(addr,),
            raise_on_object_fields=NativeReadError('transient_read_error'),
        )
        cache = cb.CollisionBridgeCache()
        self.assertIsNone(cb.read_collision_spatial(sess_err, game=GAME, cache=cache, now_mono=10.0))
        self.assertIsNone(cache.cw_addr)
        self.assertEqual(sess_err.discard_calls, 1)
        self.assertEqual(sess_err.end_calls, 0)
        self.assertEqual(sess_err.end_retry_calls, 0)
        self.assertIsNone(sess_err.packet_id)

        # Mid-packet error on cached address calls discard(), never end().
        cache_cached = cb.CollisionBridgeCache(
            module_base=MOD_BASE,
            cw_vtable_rva=CW_VT,
            cw_addr=addr,
            pid=GAME['pid'],
            creation=str(GAME['creation']),
            build_id=BUILD_ID,
        )
        sess_err2 = _FakeSession(
            hits=(addr,),
            raise_on_object_fields=NativeReadError('transient_read_error'),
        )
        self.assertIsNone(cb.read_collision_spatial(sess_err2, game=GAME, cache=cache_cached, now_mono=11.0))
        self.assertEqual(sess_err2.discard_calls, 1)
        self.assertEqual(sess_err2.end_calls, 0)
        self.assertEqual(sess_err2.end_retry_calls, 0)
        self.assertIsNone(sess_err2.packet_id)

        # Upfront session guards: closed, connection_failed, active packet_id, and game identity mismatch.
        for mutate in (
            lambda s: setattr(s, 'closed', True),
            lambda s: setattr(s, 'connection_failed', True),
            lambda s: setattr(s, 'packet_id', 7),
            lambda s: setattr(s, 'game', {'pid': 99999, 'creation': GAME['creation']}),
        ):
            s = _FakeSession(hits=(addr,))
            mutate(s)
            self.assertIsNone(cb.read_collision_spatial(s, game=GAME, cache=cb.CollisionBridgeCache(), now_mono=12.0))
            self.assertEqual(s.scan_calls, 0)
            self.assertEqual(s.begin_calls, 0)

    def test_cached_cw_uses_bundle_with_single_read_matrix_and_invalidates_on_null_body(self) -> None:
        addr = 0x1D441370080
        p578 = 0x1D474FB6F70
        xform = 0x1D488112200
        fields = _pack_cw_fields(
            impact_state=1,
            prox_state=2,
            impact_pt=(110.0, 200.0, 300.0),
            obs_dur=0.25,
            hit_count=1,
            hit0_pt=(110.0, 200.0, 300.0),
            hit0_nrm=(-1.0, 0.0, 0.0),
            hit0_dist=10.0,
            p578=p578,
        )
        mat = _pack_matrix(pos=(100.0, 200.0, 300.0))

        class _BundleCwSession(_FakeSession):
            def __init__(self, *, supports_read_single: bool = True):
                super().__init__(
                    hits=(addr,),
                    fields_by_addr={addr: fields},
                    reads_by_addr={p578 + 0x28: struct.pack('<Q', xform), xform + 0x90: mat},
                )
                self.supports_bundle = True
                self.supports_read_single = supports_read_single
                self.bundle_calls: list[list[dict]] = []

            def bundle(self, max_commands: int, max_elapsed_ms: int, ops, *, fast: bool = False) -> dict:
                self.bundle_calls.append(list(ops))
                captured: list[bytes] = []
                results: list[dict] = []
                for spec in ops:
                    op = spec['op']
                    if op == 'object':
                        f_map = {k: self._fields_by_addr[spec['address']][k] for k in spec['fields']}
                        captured.append(b''.join(f_map[k] for k in spec['fields']))
                        results.append({'op': 'object', 'fields': f_map})
                    elif op in ('read', 'read_single'):
                        a_raw = spec['address']
                        if isinstance(a_raw, dict) and 'ref_op' in a_raw:
                            a = struct.unpack_from('<Q', captured[a_raw['ref_op']], a_raw['byte_off'])[0] + a_raw.get('add', 0)
                        else:
                            a = a_raw
                        if a == 0x28:
                            raise PacketAnchorChanged(1, 'bundle_binding_invalid_pointer')
                        blob = self._reads_by_addr[a]
                        captured.append(blob)
                        results.append({'op': op, 'bytes': blob})
                return {'validated': True, 'commands': len(ops), 'results': results}

        cache = cb.CollisionBridgeCache(
            module_base=MOD_BASE, cw_vtable_rva=CW_VT, cw_addr=addr,
            pid=GAME['pid'], creation=str(GAME['creation']), build_id=BUILD_ID,
        )
        sess_single = _BundleCwSession(supports_read_single=True)
        snap = cb.read_collision_spatial(sess_single, game=GAME, cache=cache, now_mono=20.0)
        self.assertIsNotNone(snap)
        self.assertEqual(snap.impact_state, 1)
        self.assertEqual(snap.escape_direction_code, 'left')
        self.assertEqual(len(sess_single.bundle_calls), 1)
        self.assertEqual([o['op'] for o in sess_single.bundle_calls[0]], ['object', 'read', 'read_single'])
        self.assertEqual(sess_single.begin_calls, 0)

        sess_double = _BundleCwSession(supports_read_single=False)
        snap2 = cb.read_collision_spatial(sess_double, game=GAME, cache=cache, now_mono=21.0)
        self.assertIsNotNone(snap2)
        self.assertEqual([o['op'] for o in sess_double.bundle_calls[0]], ['object', 'read', 'read'])

        # Null outer_proximity_body triggers invalidation without fallback to begin()
        sess_null = _BundleCwSession(supports_read_single=True)
        sess_null._reads_by_addr[p578 + 0x28] = struct.pack('<Q', 0)
        sess_null._fields_by_addr[addr] = _pack_cw_fields(p578=0)
        self.assertIsNone(cb.read_collision_spatial(sess_null, game=GAME, cache=cache, now_mono=22.0))
        self.assertIsNone(cache.cw_addr)
        self.assertEqual(sess_null.begin_calls, 0)


if __name__ == '__main__':
    unittest.main()
