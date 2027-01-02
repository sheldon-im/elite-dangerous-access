"""Offline KO/EN regression tests for star audio continuity, detour hysteresis, and radar scan stalls."""
from __future__ import annotations

import math
import struct
import unittest
from unittest import mock

from elite_access.enhanced_beacon import (
    COLLIDER_MAX_GAIN,
    ColliderSoundscapeEngine,
    EnhancedBeaconRouter,
    format_turn_directive,
)
from elite_access.i18n import use_language
from elite_access.native_client import NativeReadError
from native.hubs.ship_state.bridges.collision import CollisionBridgeCache, read_collision_spatial
from native.hubs.ship_state.bridges.docking import DockingBridgeCache, read_docking_pad_state
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.ship_state.bridges.radar import (
    RADAR_INST_READ_SIZE,
    RADAR_VIEWS_OFFSET,
    RADAR_VISIBLE_OFFSET,
    RADAR_VISIBLE_OFFSET_BY_BUILD,
    RadarBridgeCache,
    RadarSnapshot,
    RadarSphere,
    VIEW_PAIRS_OFFSET,
    compute_star_escape_vector,
    radar_visible_offset,
    read_radar_snapshot,
)
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD
from native.hubs.scaleform.models import CompassSnapshot
from native.hubs.ship_state.hub import ShipStateHub

BUILD_ID = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
RADAR_VT = KNOWN_SINGLETON_VTABLES_BY_BUILD[BUILD_ID]['RadarRenderSystem']
CW_VT = KNOWN_SINGLETON_VTABLES_BY_BUILD[BUILD_ID]['CollisionWarning']
DOCK_CTRL_VT = KNOWN_SINGLETON_VTABLES_BY_BUILD[BUILD_ID]['DockingHudCtrl']


def _sphere(
    x: float,
    y: float,
    z: float,
    radius: float,
    *,
    is_hazard: bool = False,
    body_class: str = 'unknown',
) -> RadarSphere:
    dist = math.sqrt(x * x + y * y + z * z)
    esc_vec, esc_code, behind_safe = compute_star_escape_vector(x, y, z)
    return RadarSphere(
        kind=('hazard_body' if is_hazard else 'body'),
        is_hazard=is_hazard,
        body_class=body_class,
        x=x,
        y=y,
        z=z,
        radius=radius,
        rgba=(1.0, 0.2, 0.0, 1.0),
        distance_norm=dist,
        clock=12,
        elevation='level',
        escape_local_ruf=esc_vec,
        escape_direction_code=esc_code,
        behind_safe=behind_safe,
    )


class _CapturingSoundscapeBackend:
    def __init__(self, *, wav_assets: dict[str, bytes], max_emitters: int) -> None:
        self.emitters: dict[int, tuple[str | None, tuple[float, float, float], float, float]] = {}
        self.closed = False

    def set_emitter(
        self,
        slot_idx: int,
        kind: str | None,
        position: tuple[float, float, float],
        gain: float,
        pitch_bend: float,
    ) -> None:
        self.emitters[slot_idx] = (kind, position, gain, pitch_bend)

    def play_oneshot(self, kind: str, position: tuple[float, float, float], gain: float) -> None:
        pass

    def close(self) -> None:
        self.closed = True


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


class StarAudioContinuityAndRadarStallTests(unittest.TestCase):
    def test_star_sweep_has_no_104deg_cliff_and_no_double_attenuation(self):
        router = EnhancedBeaconRouter()
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        snd = ColliderSoundscapeEngine(
            enabled=True,
            backend_factory=_CapturingSoundscapeBackend,
            lazy_init=False,
            start_thread=False,
        )
        snd.update_context(docked=False, gui_focus=0, dashboard_open=False, foreground=True)
        try:
            dist = 3.2
            rad = 0.36
            gains_by_deg: dict[int, float] = {}
            now_mono = 10.0
            # Sweep at 20 Hz (50 ms tick) from front (0 deg) past 90/104/105 deg to rear (175 deg).
            for deg in list(range(0, 100, 5)) + [100, 104, 105, 110, 120, 130, 140, 155, 170, 175]:
                now_mono += 0.05
                theta = math.radians(deg)
                sp = _sphere(-dist * math.sin(theta), 0.0, dist * math.cos(theta), rad, is_hazard=False)
                sol = router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(sp,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=True,
                    now_mono=now_mono,
                )
                self.assertEqual(len(sol.colliders), 1, msg=f'star dropped at {deg} deg')
                self.assertEqual(sol.colliders[0].kind, 'hazard_star', msg=f'kind flipped at {deg} deg')
                gains_by_deg[deg] = sol.colliders[0].gain
                self.assertLessEqual(sol.colliders[0].gain, 1.0)
                if deg in (90, 104, 105, 140):
                    eff = sol.colliders[0].gain * COLLIDER_MAX_GAIN
                    self.assertGreaterEqual(eff, 0.40, msg=f'effective gain too low at {deg} deg: {eff:.3f}')
                    self.assertLessEqual(eff, COLLIDER_MAX_GAIN)

            # Verify no sharp cliff across 104 -> 105 degrees
            self.assertLessEqual(abs(gains_by_deg[104] - gains_by_deg[105]), 0.08)

            # Sweep the exact live distant arrival star geometry (x=-4.834, y=-1.498, r=0.349)
            # at 20 Hz across 0..175 deg so it never drops silent in 84.7..104.4 deg and never pops back in.
            dist_live_xz = 4.834
            y_live = -1.498
            rad_live = 0.349
            live_gains: dict[int, float] = {}
            live_router = EnhancedBeaconRouter()
            for deg in list(range(0, 85, 5)) + [84, 85, 86, 90, 95, 100, 104, 105, 110, 120, 135, 150, 165, 175]:
                now_mono += 0.05
                theta = math.radians(deg)
                sp_l = _sphere(-dist_live_xz * math.sin(theta), y_live, dist_live_xz * math.cos(theta), rad_live, is_hazard=False)
                sol_l = live_router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(sp_l,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=True,
                    now_mono=now_mono,
                )
                self.assertEqual(len(sol_l.colliders), 1, msg=f'distant live star dropped at {deg} deg')
                self.assertEqual(sol_l.colliders[0].kind, 'hazard_star', msg=f'distant live star kind flipped at {deg} deg')
                live_gains[deg] = sol_l.colliders[0].gain
                self.assertGreaterEqual(sol_l.colliders[0].gain * COLLIDER_MAX_GAIN, 0.44)
                self.assertLessEqual(sol_l.colliders[0].gain * COLLIDER_MAX_GAIN, COLLIDER_MAX_GAIN)
            self.assertLessEqual(abs(live_gains[104] - live_gains[105]), 0.03)
            self.assertLessEqual(live_gains[105], live_gains[104] + 1e-3)

            # Drive SoundscapeEngine directly and verify peak effective Synthizer gain stays <= COLLIDER_MAX_GAIN
            sp_front = _sphere(0.0, 0.0, 1.6, 0.45, is_hazard=True)
            sol_peak = router.evaluate(
                dest_ahead,
                radar_snap=RadarSnapshot(visible=True, spheres=(sp_front,)),
                supercruise=True,
                speed_text='30.0 km/s',
                overheating=True,
                heat_pct=92.0,
                now_mono=now_mono + 0.05,
            )
            snd.update_colliders(sol_peak.colliders)
            for _ in range(40):
                snd.step_once()
            kind0, _pos0, g0, _p0 = snd._backend.emitters[0]
            self.assertEqual(kind0, 'hazard_star')
            self.assertGreaterEqual(g0, 0.62)
            self.assertLessEqual(g0, COLLIDER_MAX_GAIN + 1e-6)

            # Distant star past ang_ratio < 0.045 clears colliders (legacy _star_latched removed)
            sp_far = _sphere(-5.0, 0.0, -2.2, 0.20, is_hazard=False)
            sol_far = router.evaluate(
                dest_ahead,
                radar_snap=RadarSnapshot(visible=True, spheres=(sp_far,)),
                supercruise=True,
                speed_text='30.0 km/s',
                recent_jump_arrival=False,
                now_mono=now_mono + 1.0,
            )
            self.assertEqual(sol_far.colliders, ())
            self.assertFalse(hasattr(router, '_star_latched'))
            # Subsequent close planet is classified as planet_body (not poisoned by old latch)
            sp_planet = _sphere(0.6, 0.0, 1.1, 0.22, is_hazard=False)
            sol_pl = router.evaluate(
                dest_ahead,
                radar_snap=RadarSnapshot(visible=True, spheres=(sp_planet,)),
                supercruise=True,
                speed_text='30.0 km/s',
                recent_jump_arrival=False,
                now_mono=now_mono + 1.1,
            )
            self.assertTrue(sol_pl.colliders and sol_pl.colliders[0].kind == 'planet_body')
        finally:
            snd.close()

    def test_live_star_past_35s_stays_latched_until_symmetric_reset(self):
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        # Exact live snapshot geometry from 2026-12-19 22:05 KST: radar (x=-4.834, y=-1.498, z=0.568), r=0.349
        live_star_unknown = _sphere(-4.834, -1.498, 0.568, 0.349, is_hazard=False)
        live_star = _sphere(-4.834, -1.498, 0.568, 0.349, is_hazard=False, body_class='star')
        for clear_mode in ('planet', 'landing', 'normal_space', 'reset'):
            with self.subTest(clear_mode=clear_mode):
                router = EnhancedBeaconRouter()
                # Non-coercive flanking: unknown-class cool sphere does NOT stay latched past 35s
                sol_flank_35 = router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(live_star_unknown,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=False,
                    now_mono=46.0,
                )
                self.assertEqual(sol_flank_35.colliders, ())
                # Native body_class='star' stays classified without legacy _star_latched until reset
                sol1 = router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=True,
                    now_mono=10.0,
                )
                self.assertTrue(sol1.colliders and sol1.colliders[0].kind == 'hazard_star')
                sol2 = router.evaluate(
                    dest_ahead,
                    radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                    supercruise=True,
                    speed_text='30.0 km/s',
                    recent_jump_arrival=False,
                    now_mono=46.0,
                )
                self.assertTrue(sol2.colliders and sol2.colliders[0].kind == 'hazard_star')
                self.assertGreaterEqual(sol2.colliders[0].gain * COLLIDER_MAX_GAIN, 0.42)

                if clear_mode == 'planet':
                    router.evaluate(
                        dest_ahead,
                        radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                        supercruise=True,
                        body_is_planet=True,
                        recent_jump_arrival=False,
                        now_mono=47.0,
                    )
                elif clear_mode == 'landing':
                    router.evaluate(
                        dest_ahead,
                        radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                        supercruise=True,
                        landing_approach=True,
                        recent_jump_arrival=False,
                        now_mono=47.0,
                    )
                elif clear_mode == 'normal_space':
                    router.evaluate(
                        dest_ahead,
                        radar_snap=RadarSnapshot(visible=True, spheres=(live_star,)),
                        supercruise=False,
                        recent_jump_arrival=False,
                        now_mono=47.0,
                    )
                else:
                    router.reset()
                self.assertFalse(hasattr(router, '_star_latched'))

    def test_no_detour_oscillation_grace_hold_and_thermal_rear_alignment_ko_en(self):
        router = EnhancedBeaconRouter()
        # Star at 8:30 (obs[1] = -0.25 in Synthizer) while destination is at 9:30 (dest_vec[1] = +0.25)
        star_830 = _sphere(-3.0, 0.0, -0.775, 0.55, is_hazard=False)
        dest_930 = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(-0.968, 0.25, 0.0), azimuth_deg=-75.5, elevation_deg=0.0,
            off_axis_deg=75.5, aligned=False, validated=True,
        )
        sol_hold = router.evaluate(
            dest_930,
            radar_snap=RadarSnapshot(visible=True, spheres=(star_830,)),
            supercruise=True,
            speed_text='30.0 km/s',
            recent_jump_arrival=True,
            now_mono=10.0,
        )
        self.assertTrue(sol_hold.detour_active)
        self.assertFalse(sol_hold.path_just_cleared)
        with use_language('ko'):
            self.assertIn('항성 우회', format_turn_directive(
                sol_hold.guided_snapshot, detour_active=sol_hold.detour_active, detour_kind=sol_hold.detour_kind,
            ))
        with use_language('en'):
            self.assertIn('Star detour', format_turn_directive(
                sol_hold.guided_snapshot, detour_active=sol_hold.detour_active, detour_kind=sol_hold.detour_kind,
            ))

        # Verify guided vector holds steady during the < 0.75s clear confirmation window
        star_far_behind = _sphere(0.2, 0.0, -4.0, 0.25, is_hazard=False)
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        detour_vec = sol_hold.guided_vector
        sol_g1 = router.evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(star_far_behind,)),
            supercruise=True,
            speed_text='30.0 km/s',
            recent_jump_arrival=False,
            now_mono=15.0,
        )
        sol_g2 = router.evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(star_far_behind,)),
            supercruise=True,
            speed_text='30.0 km/s',
            recent_jump_arrival=False,
            now_mono=15.4,
        )
        self.assertTrue(sol_g2.detour_active)
        self.assertFalse(sol_g2.path_just_cleared)
        # Must NOT snap back toward dest_ahead (0, 1, 0) while still inside grace period
        self.assertAlmostEqual(sol_g2.guided_vector[0], detour_vec[0], places=4)
        self.assertAlmostEqual(sol_g2.guided_vector[1], detour_vec[1], places=4)
        self.assertAlmostEqual(sol_g2.guided_vector[2], detour_vec[2], places=4)
        self.assertIsNotNone(sol_g1.guided_vector)

        # Past 0.75s -> releases cleanly to base_goal with path_just_cleared=True
        sol_rel = router.evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(star_far_behind,)),
            supercruise=True,
            speed_text='30.0 km/s',
            recent_jump_arrival=False,
            now_mono=15.85,
        )
        self.assertFalse(sol_rel.detour_active)
        self.assertTrue(sol_rel.path_just_cleared)
        self.assertAlmostEqual(sol_rel.guided_vector[1], 1.0, places=4)

        # Live Col 359 Sector MR-V d2-122 geometry: (2.447, -0.216, -1.859) -> obs[1] = -0.603 > -0.65
        mr_star = _sphere(2.447, -0.216, -1.859, 0.249, is_hazard=False)
        self.assertFalse(mr_star.behind_safe)
        sol_hot = EnhancedBeaconRouter().evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(mr_star,)),
            supercruise=True,
            speed_text='30.0 km/s',
            overheating=True,
            heat_pct=85.0,
            now_mono=20.0,
        )
        self.assertTrue(sol_hot.detour_active)
        self.assertEqual(sol_hot.detour_kind, 'hazard_star')
        # Once truly behind_safe (obs[1] <= -0.65), thermal override releases
        rear_star = _sphere(2.0, -0.2, -2.5, 0.249, is_hazard=False)
        self.assertTrue(rear_star.behind_safe)
        sol_safe = EnhancedBeaconRouter().evaluate(
            dest_ahead,
            radar_snap=RadarSnapshot(visible=True, spheres=(rear_star,)),
            supercruise=True,
            speed_text='30.0 km/s',
            overheating=True,
            heat_pct=85.0,
            now_mono=20.0,
        )
        self.assertFalse(sol_safe.detour_active)

    def test_radar_batch_fault_falls_back_sequentially_without_invalidating(self):
        game = {'pid': 55, 'creation': 't0'}
        for exc in (
            PacketAnchorChanged(1, 'read_failed_or_partial'),
            NativeReadError('read_failed_or_partial'),
        ):
            with self.subTest(exc=type(exc).__name__):
                sess = _TwoViewBatchFaultSession(batch_exc=exc, game=game)
                cache = RadarBridgeCache(radar_sys_addr=sess.sys_addr, build_id=BUILD_ID, pid=55, creation='t0', module_base=sess.module_base, radar_vtable_rva=RADAR_VT)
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
            cache = RadarBridgeCache(radar_sys_addr=sess.sys_addr, build_id=BUILD_ID, pid=55, creation='t0', module_base=sess.module_base, radar_vtable_rva=RADAR_VT)
            for now in (10.0, 11.5, 12.9):
                self.assertIsNone(read_radar_snapshot(sess, game=game, cache=cache, now_mono=now))
                self.assertEqual(cache.radar_sys_addr, sess.sys_addr)
            self.assertIsNone(read_radar_snapshot(sess, game=game, cache=cache, now_mono=13.1))
            self.assertIsNone(cache.radar_sys_addr)

    def test_post_scan_cooldown_prevents_back_to_back_3s_stalls_across_bridges(self):
        game = {'pid': 66, 'creation': 't1'}
        # 1) radar_bridge (initial scan + invisible rescan)
        clock = [100.0]
        r_sess = _AdvancingScanSession(clock, build_id=BUILD_ID, game=game)
        r_cache = RadarBridgeCache(scan_cooldown_s=3.0)
        with mock.patch('native.hubs.ship_state.bridges.radar.time.monotonic', side_effect=lambda: clock[0]):
            read_radar_snapshot(r_sess, game=game, cache=r_cache, now_mono=None)
            self.assertEqual(r_sess.scan_calls, 1)
            self.assertAlmostEqual(r_cache.last_scan_mono, 103.05, places=2)
            # 0.12s after scan finished -> MUST NOT rescan
            clock[0] += 0.12
            read_radar_snapshot(r_sess, game=game, cache=r_cache, now_mono=None)
            self.assertEqual(r_sess.scan_calls, 1)
            # Past full 3.0s cooldown from scan completion -> rescans
            clock[0] += 3.0
            read_radar_snapshot(r_sess, game=game, cache=r_cache, now_mono=None)
            self.assertEqual(r_sess.scan_calls, 2)

        # 1b) radar_bridge invisible-rescan path + exception path inside scan_vtable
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
        with mock.patch('native.hubs.ship_state.bridges.radar.time.monotonic', side_effect=lambda: clock_inv[0]):
            snap_inv = read_radar_snapshot(inv_sess, game=game, cache=inv_cache, now_mono=None)
            self.assertIsNotNone(snap_inv)
            self.assertFalse(snap_inv.visible)
            self.assertEqual(inv_sess.scan_calls, 1)
            self.assertAlmostEqual(inv_cache.last_scan_mono, 153.05, places=2)
            # 0.12s after failing invisible rescan -> MUST NOT rescan
            clock_inv[0] += 0.12
            read_radar_snapshot(inv_sess, game=game, cache=inv_cache, now_mono=None)
            self.assertEqual(inv_sess.scan_calls, 1)
            # Past full 8.0s invisible rescan cooldown from completion -> rescans
            clock_inv[0] += 8.0
            read_radar_snapshot(inv_sess, game=game, cache=inv_cache, now_mono=None)
            self.assertEqual(inv_sess.scan_calls, 2)

        # 2) collision_bridge (including scan_vtable exception path)
        clock = [200.0]
        c_sess = _AdvancingScanSession(clock, build_id=BUILD_ID, game=game, raise_exc=NativeReadError('scan_boom'))
        c_cache = CollisionBridgeCache(scan_cooldown_s=3.0)
        with mock.patch('native.hubs.ship_state.bridges.collision.time.monotonic', side_effect=lambda: clock[0]):
            read_collision_spatial(c_sess, game=game, cache=c_cache, now_mono=None)
            self.assertEqual(c_sess.scan_calls, 1)
            self.assertAlmostEqual(c_cache.last_scan_mono, 203.05, places=2)
            clock[0] += 0.12
            read_collision_spatial(c_sess, game=game, cache=c_cache, now_mono=None)
            self.assertEqual(c_sess.scan_calls, 1)
            clock[0] += 3.0
            read_collision_spatial(c_sess, game=game, cache=c_cache, now_mono=None)
            self.assertEqual(c_sess.scan_calls, 2)

        # 3) docking_bridge
        clock = [300.0]
        d_sess = _AdvancingScanSession(clock, build_id=BUILD_ID, game=game)
        d_cache = DockingBridgeCache(scan_cooldown_s=3.0)
        with mock.patch('native.hubs.ship_state.bridges.docking.time.monotonic', side_effect=lambda: clock[0]):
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
                # Live 4.5.0.2 case: +0x2D0 holds a 256B-aligned heap ptr (low byte 0x00), +0x2F0 is 1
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

                # Pause menu 4.5.0.2 case: +0x2D0 holds nonzero heap ptr, +0x2F0 is 0, stale sphere present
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

                # Unverified build fails closed before any vtable scan
                u_sess = _TwoViewBatchFaultSession(batch_exc=NativeReadError('unused'), game=game)
                u_sess.build_id = unverified_build
                u_snap = read_radar_snapshot(u_sess, game=game, cache=RadarBridgeCache(), now_mono=21.0)
                self.assertIsNone(u_snap)
                self.assertEqual(u_sess.scan_calls, 0)


if __name__ == '__main__':
    unittest.main()
