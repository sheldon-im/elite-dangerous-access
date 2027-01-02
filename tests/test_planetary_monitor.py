"""Unit tests for PlanetaryFlightMonitor sighted-instrument cues and surface landing guidance."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from elite_access.i18n import use_language
from elite_access.planetary_monitor import (
    CRITICAL,
    WARNING,
    PlanetaryFlightMonitor,
    compute_glide_slope_deg,
    parse_normal_speed_ms,
)


def _orb(
    *,
    active: bool = True,
    pitch: float | None = 0.0,
    roll: float | None = 0.0,
    gravity_g: float | None = 0.41,
    lg_shown: bool = False,
    lg_state: int = 0,
    suitable: bool = False,
    locked: bool = False,
    pitch_lock_ratio: float | None = None,
    roll_lock_ratio: float | None = None,
    landing_feedback: str | None = None,
    rod_shown: bool = False,
    rod_danger: bool = False,
    fast_attitude: bool = False,
):
    return SimpleNamespace(
        active=active,
        pitch_deg=pitch,
        roll_deg=roll,
        gravity_g=gravity_g,
        landing_guide_shown=lg_shown,
        landing_guide_state=lg_state,
        suitable_terrain=suitable,
        landing_locked=locked,
        pitch_lock_ratio=pitch_lock_ratio,
        roll_lock_ratio=roll_lock_ratio,
        landing_feedback=landing_feedback,
        rate_of_descent_shown=rod_shown,
        rate_of_descent_danger=rod_danger,
        fast_attitude=fast_attitude,
    )


def _hud(
    *,
    name: str | None = None,
    cruise_name: str | None = None,
    dist: str | None = None,
    cruise_dist: str | None = None,
    speed: str | None = None,
    throttle_desired: float | None = None,
):
    return SimpleNamespace(
        target_name=name,
        cruise_name=cruise_name,
        target_distance=dist,
        cruise_distance=cruise_dist,
        speed_text=speed,
        throttle_desired=throttle_desired,
    )


def _cmp(*, active: bool = True, in_front: bool = True, el: float = 0.0):
    return SimpleNamespace(active=active, in_front=in_front, elevation_deg=el)


class PlanetaryFlightMonitorTests(unittest.TestCase):
    def setUp(self):
        ctx = use_language('ko')
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def test_parse_normal_speed_ms_handles_plain_commas_and_rejects_supercruise_units(self):
        self.assertEqual(parse_normal_speed_ms('216'), 216.0)
        self.assertEqual(parse_normal_speed_ms('2,342'), 2342.0)
        self.assertEqual(parse_normal_speed_ms('120 m/s'), 120.0)
        self.assertIsNone(parse_normal_speed_ms('0.33c'))
        self.assertIsNone(parse_normal_speed_ms('12.5 km/s'))
        self.assertIsNone(parse_normal_speed_ms(''))
        self.assertIsNone(parse_normal_speed_ms(None))

    def test_gravity_briefing_normal_vs_high_g_once_per_body(self):
        mon = PlanetaryFlightMonitor()
        r1 = mon.update(_orb(gravity_g=0.41), body_name='Dromi 3 a', altitude_m=150.0, now_mono=1.0)
        self.assertEqual([t for t, _, _ in r1.alerts], ['Dromi 3 a 행성 비행, 중력 0.41G'])
        # Same body does not repeat gravity briefing
        r2 = mon.update(_orb(gravity_g=0.41), body_name='Dromi 3 a', altitude_m=160.0, now_mono=2.0)
        self.assertEqual(r2.alerts, ())

        # Transient HUD dropout + transient body_name=None MUST NOT re-announce or say '행성 행성 비행'
        mon.update(None, body_name=None, altitude_m=None, now_mono=3.0)
        r3 = mon.update(_orb(gravity_g=0.38), body_name=None, altitude_m=170.0, now_mono=4.0)
        self.assertEqual(r3.alerts, ())
        r4 = mon.update(_orb(gravity_g=0.38), body_name='Dromi 3 a', altitude_m=180.0, now_mono=5.0)
        self.assertEqual(r4.alerts, ())

        # Missing body_name on fresh monitor never doubles '행성 행성 비행'
        mon_unnamed = PlanetaryFlightMonitor()
        r_un = mon_unnamed.update(_orb(gravity_g=0.27), body_name=None, altitude_m=1500.0, now_mono=1.0)
        self.assertEqual([t for t, _, _ in r_un.alerts], ['행성 비행, 중력 0.27G'])

        # High-G body warns even in quiet verbosity
        mon_hi = PlanetaryFlightMonitor()
        r_hi = mon_hi.update(
            _orb(gravity_g=1.85), body_name='Achenar 3', altitude_m=50000.0,
            supercruise=True, verbosity='quiet', now_mono=1.0,
        )
        self.assertEqual(len(r_hi.alerts), 1)
        self.assertIn('고중력 행성 주의', r_hi.alerts[0][0])
        self.assertIn('1.85G', r_hi.alerts[0][0])
        self.assertEqual(r_hi.alerts[0][1], WARNING)

    def test_normal_space_climb_milestones_and_2km_mass_lock_clear(self):
        mon = PlanetaryFlightMonitor()
        mon.update(_orb(pitch=30.0), body_name='Dromi 3 a', altitude_m=150.0, mass_locked=True, now_mono=0.0)

        r500 = mon.update(_orb(pitch=35.0), body_name='Dromi 3 a', altitude_m=520.0, mass_locked=True, now_mono=1.0)
        self.assertEqual([t for t, _, _ in r500.alerts], ['상승 고도 500미터'])

        r1k = mon.update(_orb(pitch=35.0), body_name='Dromi 3 a', altitude_m=1050.0, mass_locked=True, now_mono=2.0)
        self.assertEqual([t for t, _, _ in r1k.alerts], ['상승 고도 1.0킬로미터'])

        r15k = mon.update(_orb(pitch=35.0), body_name='Dromi 3 a', altitude_m=1550.0, mass_locked=True, now_mono=3.0)
        self.assertEqual([t for t, _, _ in r15k.alerts], ['상승 고도 1.5킬로미터'])

        # Crossing 2km and clearing mass lock -> explicit Orbital Cruise entry cue
        r2k = mon.update(_orb(pitch=35.0), body_name='Dromi 3 a', altitude_m=2050.0, mass_locked=False, now_mono=4.0)
        self.assertEqual(len(r2k.alerts), 1)
        self.assertIn('질량 잠금 해제', r2k.alerts[0][0])
        self.assertIn('Ctrl+H 키', r2k.alerts[0][0])

    def test_orbital_cruise_low_climb_guard_drp_100km_occlusion_and_glide_corridor(self):
        mon = PlanetaryFlightMonitor()
        # Enter Orbital Cruise at 5km heading toward distant surface port (3.85 Mm away)
        mon.update(
            _orb(pitch=25.0), body_name='Dromi 3 a', altitude_m=5_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='3.85Mm'), now_mono=0.0,
        )

        # Leveling off too early at 18km triggers climb-hold warning
        r_low = mon.update(
            _orb(pitch=5.0), body_name='Dromi 3 a', altitude_m=18_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='3.85Mm'), now_mono=2.0,
        )
        self.assertTrue(any('고도 아직 18킬로미터' in t and '100킬로미터' in t for t, _, _ in r_low.alerts))

        # Climbing past 30km DRP line
        r_drp = mon.update(
            _orb(pitch=30.0), body_name='Dromi 3 a', altitude_m=32_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='3.80Mm'), now_mono=5.0,
        )
        self.assertTrue(any('이탈선 30킬로미터 통과' in t for t, _, _ in r_drp.alerts))

        # Climbing past 100km safe band
        r_100 = mon.update(
            _orb(pitch=25.0), body_name='Dromi 3 a', altitude_m=105_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='3.60Mm'), now_mono=8.0,
        )
        self.assertTrue(any('고도 100킬로미터 궤도 진입 완료' in t for t, _, _ in r_100.alerts))

        # Target behind planet curve (> 280km & compass below horizon)
        r_occ = mon.update(
            _orb(pitch=2.0), body_name='Dromi 3 a', altitude_m=110_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='1.20Mm'),
            compass_snap=_cmp(in_front=True, el=-25.0), now_mono=12.0,
        )
        self.assertTrue(any('행성 너머에 있습니다' in t for t, _, _ in r_occ.alerts))

        # Arriving in exact 32..48 deg glide dive corridor (alt=80km, dist=120km -> slope=41.8 deg!) -> unlocks dive!
        r_win = mon.update(
            _orb(pitch=-5.0), body_name='Dromi 3 a', altitude_m=80_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='120km'),
            compass_snap=_cmp(in_front=True, el=-20.0), now_mono=20.0,
        )
        self.assertFalse(r_win.hold_level)
        self.assertTrue(any('지금 하강 시작' in t and '피치 아래' in t for t, _, _ in r_win.alerts))

        # Pitching too steep (-55 deg) triggers warning
        r_steep = mon.update(
            _orb(pitch=-55.0), body_name='Dromi 3 a', altitude_m=50_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='90km'),
            compass_snap=_cmp(in_front=True, el=-40.0), now_mono=22.0,
        )
        self.assertTrue(any('너무 가파름' in t for t, _, _ in r_steep.alerts))

    def test_glide_slope_hold_level_distance_countdown_dive_trigger_and_overhead_warning(self):
        # Exact geometry sanity checks
        self.assertAlmostEqual(compute_glide_slope_deg(60_000.0, 100.0), 36.87, places=1)
        self.assertAlmostEqual(compute_glide_slope_deg(60_000.0, 300.0), 11.54, places=1)
        self.assertIsNone(compute_glide_slope_deg(None, 100.0))

        mon = PlanetaryFlightMonitor()
        # Cruise level at alt=60km, dist=350km -> hold_level=True (too far for Glide!)
        r0 = mon.update(
            _orb(pitch=0.0), body_name='Dromi 3 a', altitude_m=60_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='350km'),
            compass_snap=_cmp(in_front=True, el=-10.0), now_mono=0.0,
        )
        self.assertTrue(r0.hold_level)

        # Crossing 300km -> '수평 유지', still hold_level=True
        r300 = mon.update(
            _orb(pitch=0.0), body_name='Dromi 3 a', altitude_m=60_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='295km'),
            compass_snap=_cmp(in_front=True, el=-12.0), now_mono=2.0,
        )
        self.assertTrue(r300.hold_level)
        self.assertTrue(any('목표 300킬로미터, 수평 유지' in t for t, _, _ in r300.alerts))

        # Crossing 150km at alt=60km (slope=23.6 deg) -> '수평 유지', still hold_level=True
        r150 = mon.update(
            _orb(pitch=0.0), body_name='Dromi 3 a', altitude_m=60_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='145km'),
            compass_snap=_cmp(in_front=True, el=-24.0), now_mono=4.0,
        )
        self.assertTrue(r150.hold_level)
        self.assertTrue(any('목표 150킬로미터' in t and '수평 유지' in t for t, _, _ in r150.alerts))

        # Reaching alt=60km, dist=100km (slope=36.9 deg -> inside 32..48 deg dive cone!) -> dive starts & hold_level=False!
        r_dive = mon.update(
            _orb(pitch=0.0), body_name='Dromi 3 a', altitude_m=60_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='100km'),
            compass_snap=_cmp(in_front=True, el=-37.0), now_mono=6.0,
        )
        self.assertFalse(r_dive.hold_level)
        self.assertTrue(any('지금 하강 시작' in t and '37도' in t for t, _, _ in r_dive.alerts))

        # High-altitude planetary approach (> 250km, e.g. 1.42Mm / 1.54Mm) must NOT fire Orbital Cruise overhead warning
        r_high = mon.update(
            _orb(pitch=0.0), body_name='Dromi 3 a', altitude_m=1_420_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='1.54Mm'),
            compass_snap=_cmp(in_front=True, el=-65.0), now_mono=8.0,
        )
        self.assertFalse(any('목표 바로 위' in t for t, _, _ in r_high.alerts))

        # Overshooting right over the port inside Orbital Cruise (alt=60km, dist=65km -> slope=67.4 deg > 52) -> warns
        r_over = mon.update(
            _orb(pitch=0.0), body_name='Dromi 3 a', altitude_m=60_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='65km'),
            compass_snap=_cmp(in_front=True, el=-65.0), now_mono=10.0,
        )
        self.assertTrue(r_over.hold_level)
        self.assertTrue(any('목표 바로 위' in t for t, _, _ in r_over.alerts))

    def test_glide_shallow_guard_altitude_milestones_and_completion_docking_reminder(self):
        mon = PlanetaryFlightMonitor()
        mon.update(
            _orb(pitch=-35.0), body_name='Dromi 3 a', altitude_m=24_000.0,
            glide_mode=True, hud_snap=_hud(dist='35km'), now_mono=0.0,
        )

        # Too shallow during glide (-5 deg)
        r_sh = mon.update(
            _orb(pitch=-5.0), body_name='Dromi 3 a', altitude_m=22_000.0,
            glide_mode=True, hud_snap=_hud(dist='30km'), now_mono=1.0,
        )
        self.assertTrue(any('너무 완만함' in t for t, _, _ in r_sh.alerts))

        # Glide altitude milestones (20km, 10km, 5km)
        r20 = mon.update(_orb(pitch=-32.0), body_name='Dromi 3 a', altitude_m=19_500.0, glide_mode=True, now_mono=2.0)
        self.assertTrue(any('글라이드 고도 20킬로미터' in t for t, _, _ in r20.alerts))
        r10 = mon.update(_orb(pitch=-32.0), body_name='Dromi 3 a', altitude_m=9_800.0, glide_mode=True, now_mono=4.0)
        self.assertTrue(any('글라이드 고도 10킬로미터' in t for t, _, _ in r10.alerts))
        r5 = mon.update(_orb(pitch=-32.0), body_name='Dromi 3 a', altitude_m=4_900.0, glide_mode=True, now_mono=6.0)
        self.assertTrue(any('글라이드 고도 5킬로미터' in t for t, _, _ in r5.alerts))

        # Normal glide completion near port (8.5km) -> X stop + 7.5km docking + pad safety reminder
        r_done = mon.update(
            _orb(pitch=-10.0), body_name='Dromi 3 a', altitude_m=2_200.0,
            glide_mode=False, supercruise=False, hud_snap=_hud(dist='8.5km'), now_mono=8.0,
        )
        self.assertTrue(any('글라이드 완료' in t and '7.5킬로미터' in t and '허가 전에는 패드 위' in t for t, _, _ in r_done.alerts))

    def test_low_altitude_pull_up_warning_and_descending_gpws_only_on_descent(self):
        mon = PlanetaryFlightMonitor()
        mon.update(
            _orb(pitch=-2.0), body_name='Dromi 3 a', altitude_m=300.0,
            landing_gear=True, hud_snap=_hud(speed='15'), now_mono=0.0,
        )

        # High-speed nose-down dive at 260m -> CRITICAL pull-up warning
        r_pull = mon.update(
            _orb(pitch=-18.0), body_name='Dromi 3 a', altitude_m=260.0,
            landing_gear=True, hud_snap=_hud(speed='120'), now_mono=1.0,
        )
        self.assertTrue(any('저고도 하강 주의' in t and p == CRITICAL for t, p, _ in r_pull.alerts))

        # Controlled slow descent with landing gear down -> GPWS altitude callouts
        r100 = mon.update(
            _orb(pitch=0.0), body_name='Dromi 3 a', altitude_m=95.0,
            landing_gear=True, hud_snap=_hud(speed='12'), now_mono=3.0,
        )
        self.assertEqual([t for t, _, _ in r100.alerts], ['고도 100미터'])

        r50 = mon.update(
            _orb(pitch=0.0), body_name='Dromi 3 a', altitude_m=48.0,
            landing_gear=True, hud_snap=_hud(speed='10'), now_mono=4.5,
        )
        self.assertEqual([t for t, _, _ in r50.alerts], ['고도 50미터'])

        # Climbing back up does NOT fire GPWS descent callout
        r_climb = mon.update(
            _orb(pitch=5.0), body_name='Dromi 3 a', altitude_m=120.0,
            landing_gear=True, hud_snap=_hud(speed='15'), now_mono=6.0,
        )
        self.assertEqual(r_climb.alerts, ())

    def test_landing_guide_state_transitions_fallback_and_verbatim_landing_feedback(self):
        # 1. Fallback descriptions when landing_feedback is empty
        mon = PlanetaryFlightMonitor()
        mon.update(
            _orb(pitch=0.0, lg_shown=False), body_name='Dromi 3 a', altitude_m=80.0,
            landing_gear=True, now_mono=0.0,
        )

        r_bad = mon.update(
            _orb(pitch=0.0, lg_shown=True, lg_state=3, suitable=False),
            body_name='Dromi 3 a', altitude_m=40.0, landing_gear=True, now_mono=1.0,
        )
        self.assertFalse(r_bad.terrain_ready_chime)
        self.assertTrue(any('착륙 불가 지형' in t for t, _, _ in r_bad.alerts))

        r_steep = mon.update(
            _orb(pitch=0.0, roll=15.0, lg_shown=True, lg_state=2, suitable=True),
            body_name='Dromi 3 a', altitude_m=35.0, landing_gear=True, now_mono=3.0,
        )
        self.assertTrue(r_steep.terrain_ready_chime)
        self.assertTrue(any('기울기 과다' in t for t, _, _ in r_steep.alerts))

        r_ok = mon.update(
            _orb(pitch=0.0, roll=0.5, lg_shown=True, lg_state=1, suitable=True, locked=True),
            body_name='Dromi 3 a', altitude_m=28.0, landing_gear=True, now_mono=6.0,
        )
        self.assertTrue(r_ok.terrain_ready_chime)
        self.assertTrue(any('착륙 가능 지형' in t and 'F 키' in t for t, _, _ in r_ok.alerts))

        r_land = mon.update(
            _orb(pitch=0.0, roll=0.0, lg_shown=True, lg_state=5, suitable=True, locked=True),
            body_name='Dromi 3 a', altitude_m=0.0, landing_gear=True, now_mono=8.0,
        )
        self.assertTrue(any('착륙 완료' in t for t, _, _ in r_land.alerts))

        # 2. When game supplies landing_feedback, speaks it verbatim and still triggers terrain chime!
        mon_fb = PlanetaryFlightMonitor()
        mon_fb.update(
            _orb(pitch=0.0, lg_shown=False), body_name='Dromi 3 a', altitude_m=45.0,
            landing_gear=True, now_mono=0.0,
        )
        r_fb1 = mon_fb.update(
            _orb(pitch=0.0, lg_shown=True, lg_state=3, suitable=False, landing_feedback='UNSUITABLE TERRAIN'),
            body_name='Dromi 3 a', altitude_m=40.0, landing_gear=True, now_mono=1.0,
        )
        self.assertEqual([t for t, _, _ in r_fb1.alerts], ['UNSUITABLE TERRAIN'])
        # Repeating same landing_feedback does not spam
        self.assertEqual(
            mon_fb.update(
                _orb(pitch=0.0, lg_shown=True, lg_state=3, suitable=False, landing_feedback='UNSUITABLE TERRAIN'),
                body_name='Dromi 3 a', altitude_m=38.0, landing_gear=True, now_mono=3.0,
            ).alerts,
            (),
        )
        r_fb2 = mon_fb.update(
            _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True, landing_feedback='ALIGN WITH SURFACE'),
            body_name='Dromi 3 a', altitude_m=35.0, landing_gear=True, now_mono=5.0,
        )
        self.assertTrue(r_fb2.terrain_ready_chime)
        self.assertEqual([t for t, _, _ in r_fb2.alerts], ['ALIGN WITH SURFACE'])

    def test_english_parity_planetary_coaching_and_landing_fallbacks(self):
        with use_language('en'):
            mon = PlanetaryFlightMonitor()
            r_g = mon.update(_orb(gravity_g=1.85), body_name='Achenar 3', altitude_m=150.0, mass_locked=True, now_mono=0.0)
            self.assertEqual([t for t, _, _ in r_g.alerts], ['High gravity warning, Achenar 3 gravity 1.85 G'])

            r500 = mon.update(_orb(gravity_g=1.85, pitch=30.0), body_name='Achenar 3', altitude_m=520.0, mass_locked=True, now_mono=1.0)
            self.assertEqual([t for t, _, _ in r500.alerts], ['Climbing, altitude 500 meters'])

            r2k = mon.update(_orb(gravity_g=1.85, pitch=30.0), body_name='Achenar 3', altitude_m=2100.0, mass_locked=False, now_mono=2.0)
            self.assertTrue(any('Passed 2 kilometers altitude' in t and 'press Ctrl+H' in t for t, _, _ in r2k.alerts))

            # Orbital Cruise -> 30km DRP, 100km ready, dive window, steep guard
            mon_oc = PlanetaryFlightMonitor()
            mon_oc.update(
                _orb(gravity_g=0.41, pitch=25.0), body_name='Dromi 3 a', altitude_m=5_000.0,
                supercruise=True, hud_snap=_hud(cruise_dist='3.85Mm'), now_mono=0.0,
            )
            r_drp = mon_oc.update(
                _orb(gravity_g=0.41, pitch=30.0), body_name='Dromi 3 a', altitude_m=32_000.0,
                supercruise=True, hud_snap=_hud(cruise_dist='3.80Mm'), now_mono=3.0,
            )
            self.assertTrue(any('Passed 30 kilometer drop line' in t for t, _, _ in r_drp.alerts))
            r_100 = mon_oc.update(
                _orb(gravity_g=0.41, pitch=25.0), body_name='Dromi 3 a', altitude_m=105_000.0,
                supercruise=True, hud_snap=_hud(cruise_dist='3.60Mm'), now_mono=6.0,
            )
            self.assertTrue(any('Reached 100 kilometer orbital altitude' in t for t, _, _ in r_100.alerts))
            r_dive = mon_oc.update(
                _orb(gravity_g=0.41, pitch=-5.0), body_name='Dromi 3 a', altitude_m=80_000.0,
                supercruise=True, hud_snap=_hud(cruise_dist='120km'),
                compass_snap=_cmp(in_front=True, el=-20.0), now_mono=10.0,
            )
            self.assertTrue(any('Start descent now!' in t and 'pitch down' in t for t, _, _ in r_dive.alerts))
            r_steep = mon_oc.update(
                _orb(gravity_g=0.41, pitch=-55.0), body_name='Dromi 3 a', altitude_m=50_000.0,
                supercruise=True, hud_snap=_hud(cruise_dist='90km'), now_mono=12.0,
            )
            self.assertTrue(any('Descent angle too steep' in t for t, _, _ in r_steep.alerts))

            # Glide completion & GPWS + LandingGuide English fallbacks
            mon_gl = PlanetaryFlightMonitor()
            mon_gl.update(_orb(pitch=-30.0), body_name='Dromi 3 a', altitude_m=12_000.0, glide_mode=True, now_mono=0.0)
            r_gdone = mon_gl.update(
                _orb(pitch=-5.0), body_name='Dromi 3 a', altitude_m=2_200.0,
                glide_mode=False, supercruise=False, hud_snap=_hud(dist='8.5km'), now_mono=5.0,
            )
            self.assertTrue(any('Glide complete' in t and '8.5 kilometers' in t for t, _, _ in r_gdone.alerts))

            r_pull = mon_gl.update(
                _orb(pitch=-18.0), body_name='Dromi 3 a', altitude_m=260.0,
                landing_gear=True, hud_snap=_hud(speed='120'), now_mono=8.0,
            )
            self.assertTrue(any('Low altitude descent warning!' in t and '260 meters' in t for t, _, _ in r_pull.alerts))

            r_lg = mon_gl.update(
                _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True),
                body_name='Dromi 3 a', altitude_m=30.0, landing_gear=True, now_mono=10.0,
            )
            self.assertTrue(any('Suitable terrain, ship aligned' in t for t, _, _ in r_lg.alerts))

    def test_rate_of_descent_danger_warning_and_debounce(self):
        from types import SimpleNamespace
        mon = PlanetaryFlightMonitor()
        seed = _orb(pitch=-5.0, gravity_g=2.1)
        mon.update(seed, body_name='Achenar 3', altitude_m=200.0, landing_gear=True, now_mono=0.0)
        danger_snap = SimpleNamespace(
            active=True, pitch_deg=-5.0, roll_deg=0.0, gravity_g=2.1,
            landing_guide_shown=False, landing_guide_state=0,
            suitable_terrain=False, landing_locked=False, landing_feedback=None,
            rate_of_descent_shown=True, rate_of_descent_danger=True,
        )
        with use_language('ko'):
            r1 = mon.update(danger_snap, body_name='Achenar 3', altitude_m=180.0, landing_gear=True, now_mono=1.0)
            self.assertTrue(any(k == 'planet:rate_of_descent' and '하강 속도' in txt for txt, _, k in r1.alerts))
            # Debounced within 4.5s
            r2 = mon.update(danger_snap, body_name='Achenar 3', altitude_m=150.0, landing_gear=True, now_mono=3.0)
            self.assertFalse(any(k == 'planet:rate_of_descent' for _, _, k in r2.alerts))
        with use_language('en'):
            r3 = mon.update(danger_snap, body_name='Achenar 3', altitude_m=120.0, landing_gear=True, now_mono=6.0)
            self.assertTrue(any(k == 'planet:rate_of_descent' and 'Excessive descent rate' in txt for txt, _, k in r3.alerts))

    def test_rate_of_descent_suppresses_hover_gentle_descent_and_climb_but_fires_on_plummet_ko_en(self):
        from types import SimpleNamespace

        def _rod_snap(*, pitch: float = 0.0, gravity_g: float = 0.41):
            return SimpleNamespace(
                active=True, pitch_deg=pitch, roll_deg=0.0, gravity_g=gravity_g,
                landing_guide_shown=False, landing_guide_state=0,
                suitable_terrain=False, landing_locked=False, landing_feedback=None,
                rate_of_descent_shown=True, rate_of_descent_danger=True,
            )

        for lang, expected_phrase in (
            ('ko', '하강 속도가 너무 빠릅니다'),
            ('en', 'Excessive descent rate'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Level hover (0 m/s at 3189m, including initial < 2.5s window and sustained hover) -> NEVER spam
                mon_hover = PlanetaryFlightMonitor()
                mon_hover.update(_rod_snap(pitch=0.0), body_name='Dromi 3 a', altitude_m=3189.0, now_mono=0.0)
                for t_s in (0.5, 1.0, 2.0, 3.0, 6.0, 12.0):
                    res = mon_hover.update(_rod_snap(pitch=0.0), body_name='Dromi 3 a', altitude_m=3189.0, now_mono=t_s)
                    self.assertFalse(any(k == 'planet:rate_of_descent' for _, _, k in res.alerts))

                # 2. Gentle descent (3344m -> 3189m over 63s = 2.46 m/s) -> NEVER spam excessive descent
                mon_gentle = PlanetaryFlightMonitor()
                mon_gentle.update(_rod_snap(pitch=0.0), body_name='Dromi 3 a', altitude_m=3344.0, now_mono=0.0)
                for step in range(1, 10):
                    t_s = step * 5.0
                    alt = 3344.0 - 2.46 * t_s
                    res = mon_gentle.update(_rod_snap(pitch=0.0), body_name='Dromi 3 a', altitude_m=alt, now_mono=t_s)
                    self.assertFalse(any(k == 'planet:rate_of_descent' for _, _, k in res.alerts))

                # 3. Pitching nose-up (+15 to +75 deg) and climbing -> NEVER spam excessive descent
                mon_climb = PlanetaryFlightMonitor()
                mon_climb.update(_rod_snap(pitch=20.0), body_name='Dromi 3 a', altitude_m=28530.0, now_mono=0.0)
                r_up1 = mon_climb.update(_rod_snap(pitch=45.0), body_name='Dromi 3 a', altitude_m=28530.0, now_mono=1.0)
                r_up2 = mon_climb.update(_rod_snap(pitch=75.0), body_name='Dromi 3 a', altitude_m=28560.0, now_mono=2.0)
                self.assertFalse(any(k == 'planet:rate_of_descent' for _, _, k in r_up1.alerts))
                self.assertFalse(any(k == 'planet:rate_of_descent' for _, _, k in r_up2.alerts))

                # 4. Genuine excessive descent (25 m/s plummet, even pitched +20 deg on high-G planet) -> FIRES!
                mon_plummet = PlanetaryFlightMonitor()
                mon_plummet.update(_rod_snap(pitch=20.0, gravity_g=2.5), body_name='Achenar 3', altitude_m=1000.0, now_mono=0.0)
                r_pl = mon_plummet.update(_rod_snap(pitch=20.0, gravity_g=2.5), body_name='Achenar 3', altitude_m=975.0, now_mono=1.0)
                self.assertTrue(
                    any(k == 'planet:rate_of_descent' and expected_phrase in txt for txt, _, k in r_pl.alerts),
                    f'Expected {expected_phrase} in {r_pl.alerts}',
                )

    def test_dive_corridor_and_glide_coaching_continue_with_status_telemetry_when_orbital_hud_none_ko_en(self):
        for lang, dive_phrase, glide_alt_phrase, glide_done_phrase in (
            ('ko', '지금 하강 시작!', '글라이드 고도 10킬로미터', '글라이드 완료'),
            ('en', 'Start descent now!', 'Glide altitude 10 kilometers', 'Glide complete'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                # Seed in Orbital Cruise at 90km altitude, target 250km ahead (slope ~21 deg -> not in dive corridor yet)
                mon.update(
                    None, body_name='Dromi 3 a', altitude_m=90_000.0, supercruise=True,
                    hud_snap=_hud(dist='250km'), compass_snap=_cmp(in_front=True, el=-10.0), now_mono=0.0,
                )
                # Enter 32..48 deg dive corridor (90km / 140km => ~40 deg) while OrbitalHudApp snapshot is None!
                r_dive = mon.update(
                    None, body_name='Dromi 3 a', altitude_m=90_000.0, supercruise=True,
                    hud_snap=_hud(dist='140km'), compass_snap=_cmp(in_front=True, el=-38.0), now_mono=2.0,
                )
                self.assertTrue(
                    any(k == 'planet:glide_window' and dive_phrase in txt for txt, _, k in r_dive.alerts),
                    f'Expected {dive_phrase} in {r_dive.alerts}',
                )

                # Transition into Glide at 18km, descend through 10km milestone, then complete Glide at 3.3km
                mon.update(
                    None, body_name='Dromi 3 a', altitude_m=18_000.0, supercruise=False, glide_mode=True,
                    hud_snap=_hud(dist='24km'), now_mono=10.0,
                )
                r_g10 = mon.update(
                    None, body_name='Dromi 3 a', altitude_m=9_500.0, supercruise=False, glide_mode=True,
                    hud_snap=_hud(dist='14km'), now_mono=13.0,
                )
                self.assertTrue(
                    any(k == 'planet:glide_alt' and glide_alt_phrase in txt for txt, _, k in r_g10.alerts),
                    f'Expected {glide_alt_phrase} in {r_g10.alerts}',
                )
                r_gdone = mon.update(
                    None, body_name='Dromi 3 a', altitude_m=3_340.0, supercruise=False, glide_mode=False,
                    hud_snap=_hud(dist='6.2km'), now_mono=18.0,
                )
                self.assertTrue(
                    any(k == 'planet:glide_complete' and glide_done_phrase in txt for txt, _, k in r_gdone.alerts),
                    f'Expected {glide_done_phrase} in {r_gdone.alerts}',
                )

    def test_transient_none_orbital_fallback_preserves_landing_guide_state_ko_en(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                # Seed with landing guide active on unsuitable terrain
                mon.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=3, suitable=False, locked=False),
                    body_name='Dromi 3 a', altitude_m=45.0, landing_gear=True, now_mono=0.0,
                )
                # Transition to suitable aligned terrain -> fires chime + alert once
                r_suit = mon.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True),
                    body_name='Dromi 3 a', altitude_m=35.0, landing_gear=True, now_mono=2.0,
                )
                self.assertTrue(r_suit.terrain_ready_chime)
                self.assertTrue(any(k == 'planet:landing_guide' for _, _, k in r_suit.alerts))

                # Transient Scaleform orbital_snap=None fallback tick while Status.json has altitude
                r_none = mon.update(
                    None, body_name='Dromi 3 a', altitude_m=34.0, landing_gear=True, now_mono=5.0,
                )
                self.assertFalse(r_none.terrain_ready_chime)
                self.assertFalse(any(k == 'planet:landing_guide' for _, _, k in r_none.alerts))

                # OrbitalHudApp recovers with identical suitable aligned terrain -> MUST NOT re-trigger chime or alert!
                r_rec = mon.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True),
                    body_name='Dromi 3 a', altitude_m=33.0, landing_gear=True, now_mono=6.0,
                )
                self.assertFalse(r_rec.terrain_ready_chime)
                self.assertFalse(any(k == 'planet:landing_guide' for _, _, k in r_rec.alerts))

    def test_landing_guide_transitions_within_cooldown_are_not_swallowed_ko_en(self):
        for lang, bad_phrase, ok_phrase, steep_phrase, fast_phrase, land_phrase in (
            ('ko', '착륙 불가 지형', '착륙 가능 지형', '기울기 과다', '착륙 속도 과다', '착륙 완료'),
            ('en', 'Unsuitable terrain', 'Suitable terrain', 'Ship angle too steep', 'Landing speed too fast', 'Touchdown'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Fallback state transitions within 1.5s cooldown:
                #    - Non-warning transition (3 -> 1) defers during cooldown and fires once cooldown expires.
                #    - Higher-priority WARNING states (2, 4, 5) announce immediately inside cooldown without spamming.
                mon = PlanetaryFlightMonitor()
                mon.update(
                    _orb(pitch=0.0, lg_shown=False), body_name='Dromi 3 a', altitude_m=60.0,
                    landing_gear=True, now_mono=0.0,
                )
                r_bad = mon.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=3, suitable=False),
                    body_name='Dromi 3 a', altitude_m=45.0, landing_gear=True, now_mono=1.0,
                )
                self.assertTrue(any(bad_phrase in txt for txt, _, _ in r_bad.alerts))

                # Transition 3 -> 1 at t=1.5 (0.5s after previous cue, inside 1.5s cooldown)
                r_deferred = mon.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True),
                    body_name='Dromi 3 a', altitude_m=40.0, landing_gear=True, now_mono=1.5,
                )
                self.assertTrue(r_deferred.terrain_ready_chime)
                self.assertFalse(any(k == 'planet:landing_guide' for _, _, k in r_deferred.alerts))

                # At t=2.6 (1.6s after t=1.0, cooldown expired): deferred state 1 MUST announce!
                r_after = mon.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True),
                    body_name='Dromi 3 a', altitude_m=38.0, landing_gear=True, now_mono=2.6,
                )
                self.assertTrue(any(ok_phrase in txt for txt, _, _ in r_after.alerts))

                # Repeating state 1 does not spam
                r_same = mon.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True),
                    body_name='Dromi 3 a', altitude_m=36.0, landing_gear=True, now_mono=4.5,
                )
                self.assertFalse(any(k == 'planet:landing_guide' for _, _, k in r_same.alerts))

                # WARNING transitions (2 -> 4 -> 5) inside 1.5s cooldown announce promptly
                r_steep = mon.update(
                    _orb(pitch=0.0, roll=18.0, lg_shown=True, lg_state=2, suitable=True),
                    body_name='Dromi 3 a', altitude_m=34.0, landing_gear=True, now_mono=4.8,
                )
                self.assertTrue(any(steep_phrase in txt and prio == WARNING for txt, prio, _ in r_steep.alerts))
                # Same WARNING does not spam
                r_steep_dup = mon.update(
                    _orb(pitch=0.0, roll=18.0, lg_shown=True, lg_state=2, suitable=True),
                    body_name='Dromi 3 a', altitude_m=32.0, landing_gear=True, now_mono=5.0,
                )
                self.assertFalse(any(k == 'planet:landing_guide' for _, _, k in r_steep_dup.alerts))
                r_fast = mon.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=4, suitable=True),
                    body_name='Dromi 3 a', altitude_m=28.0, landing_gear=True, now_mono=5.2,
                )
                self.assertTrue(any(fast_phrase in txt and prio == WARNING for txt, prio, _ in r_fast.alerts))
                r_land = mon.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=5, suitable=True, locked=True),
                    body_name='Dromi 3 a', altitude_m=0.0, landing_gear=True, now_mono=5.5,
                )
                self.assertTrue(any(land_phrase in txt and prio == WARNING for txt, prio, _ in r_land.alerts))

                # 2. Verbatim landing_feedback transitions within 1.5s cooldown
                mon_fb = PlanetaryFlightMonitor()
                mon_fb.update(
                    _orb(pitch=0.0, lg_shown=False), body_name='Dromi 3 a', altitude_m=45.0,
                    landing_gear=True, now_mono=0.0,
                )
                r_fb1 = mon_fb.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=3, suitable=False, landing_feedback='UNSUITABLE TERRAIN'),
                    body_name='Dromi 3 a', altitude_m=44.0, landing_gear=True, now_mono=1.0,
                )
                self.assertEqual([txt for txt, _, _ in r_fb1.alerts], ['UNSUITABLE TERRAIN'])

                # Transition to ALIGN WITH SURFACE within 1.5s cooldown -> deferred, NOT swallowed
                r_fb_def = mon_fb.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True, landing_feedback='ALIGN WITH SURFACE'),
                    body_name='Dromi 3 a', altitude_m=42.0, landing_gear=True, now_mono=1.6,
                )
                self.assertFalse(any(k == 'planet:landing_guide' for _, _, k in r_fb_def.alerts))

                # Once 1.5s cooldown expires (t=2.6), deferred verbatim feedback announces!
                r_fb2 = mon_fb.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True, landing_feedback='ALIGN WITH SURFACE'),
                    body_name='Dromi 3 a', altitude_m=40.0, landing_gear=True, now_mono=2.6,
                )
                self.assertEqual([txt for txt, _, _ in r_fb2.alerts], ['ALIGN WITH SURFACE'])

                # WARNING verbatim feedback within 1.5s announces promptly
                r_fb_warn = mon_fb.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=4, suitable=True, landing_feedback='REDUCE SPEED'),
                    body_name='Dromi 3 a', altitude_m=36.0, landing_gear=True, now_mono=3.0,
                )
                self.assertEqual([(txt, prio) for txt, prio, _ in r_fb_warn.alerts], [('REDUCE SPEED', WARNING)])

                # 3. Flat-terrain chime transition inside 2.5s chime cooldown is deferred, not swallowed
                mon_ch = PlanetaryFlightMonitor()
                mon_ch.update(
                    _orb(pitch=0.0, lg_shown=False),
                    body_name='Dromi 3 a', altitude_m=45.0, landing_gear=True, now_mono=0.0,
                )
                r_ch1 = mon_ch.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True),
                    body_name='Dromi 3 a', altitude_m=40.0, landing_gear=True, now_mono=1.0,
                )
                self.assertTrue(r_ch1.terrain_ready_chime)
                # Leave suitable terrain at t=2.0, re-enter at t=2.5 (1.5s < 2.5s chime cooldown)
                mon_ch.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=3, suitable=False),
                    body_name='Dromi 3 a', altitude_m=40.0, landing_gear=True, now_mono=2.0,
                )
                r_ch_def = mon_ch.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True),
                    body_name='Dromi 3 a', altitude_m=40.0, landing_gear=True, now_mono=2.5,
                )
                self.assertFalse(r_ch_def.terrain_ready_chime)
                # Once 2.5s chime cooldown expires at t=3.6, chime MUST fire!
                r_ch_fire = mon_ch.update(
                    _orb(pitch=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True),
                    body_name='Dromi 3 a', altitude_m=40.0, landing_gear=True, now_mono=3.6,
                )
                self.assertTrue(r_ch_fire.terrain_ready_chime)

    def test_inverted_ship_pitch_advice_rolls_upright_first_ko_en(self):
        cases = (
            ('ko', '기체 뒤집힘', '오른쪽으로 롤해 정자세로 세운 뒤', '왼쪽으로 롤해 정자세로 세운 뒤'),
            ('en', 'ship inverted', 'roll right upright first', 'roll left upright first'),
        )
        for lang, inv_tok, right_tok, left_tok in cases:
            with self.subTest(lang=lang), use_language(lang):
                # 1. Steep descent inverted right-roll-needed (-103 deg)
                mon = PlanetaryFlightMonitor()
                mon.update(
                    _orb(pitch=-30.0, roll=0.0), body_name='Matet 3', altitude_m=80_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='120km'),
                    compass_snap=_cmp(in_front=True, el=-35.0), now_mono=0.0,
                )
                r_steep = mon.update(
                    _orb(pitch=-55.0, roll=-103.0), body_name='Matet 3', altitude_m=50_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='90km'),
                    compass_snap=_cmp(in_front=True, el=-40.0), now_mono=2.0,
                )
                steep_txt = next(t for t, _, k in r_steep.alerts if k == 'planet:too_steep')
                self.assertIn(inv_tok, steep_txt.lower())
                self.assertIn(right_tok, steep_txt.lower())

                # Boundary: |roll| == 90.0 is NOT inverted; |roll| == 90.5 IS inverted
                mon_b = PlanetaryFlightMonitor()
                mon_b.update(_orb(pitch=-30.0, roll=90.0), body_name='Matet 3', altitude_m=60_000.0, supercruise=True, now_mono=0.0)
                r_90 = mon_b.update(_orb(pitch=-55.0, roll=90.0), body_name='Matet 3', altitude_m=50_000.0, supercruise=True, now_mono=1.0)
                txt_90 = next(t for t, _, k in r_90.alerts if k == 'planet:too_steep')
                self.assertNotIn(inv_tok, txt_90.lower())
                r_905 = mon_b.update(_orb(pitch=-55.0, roll=90.5), body_name='Matet 3', altitude_m=49_000.0, supercruise=True, now_mono=8.0)
                txt_905 = next(t for t, _, k in r_905.alerts if k == 'planet:too_steep')
                self.assertIn(inv_tok, txt_905.lower())
                self.assertIn(left_tok, txt_905.lower())

                # 2. Shallow glide inverted (+145 deg -> roll left upright first)
                mon_gl = PlanetaryFlightMonitor()
                mon_gl.update(_orb(pitch=-35.0, roll=145.0), body_name='Matet 3', altitude_m=24_000.0, glide_mode=True, now_mono=0.0)
                r_sh = mon_gl.update(_orb(pitch=-5.0, roll=145.0), body_name='Matet 3', altitude_m=22_000.0, glide_mode=True, now_mono=1.0)
                sh_txt = next(t for t, _, k in r_sh.alerts if k == 'planet:too_shallow')
                self.assertIn(inv_tok, sh_txt.lower())
                self.assertIn(left_tok, sh_txt.lower())

                # 3. Low-altitude pull-up inverted (-120 deg -> roll right upright first)
                mon_pu = PlanetaryFlightMonitor()
                mon_pu.update(_orb(pitch=-2.0, roll=-120.0), body_name='Matet 3', altitude_m=300.0, hud_snap=_hud(speed='15'), now_mono=0.0)
                r_pu = mon_pu.update(_orb(pitch=-18.0, roll=-120.0), body_name='Matet 3', altitude_m=260.0, hud_snap=_hud(speed='120'), now_mono=1.0)
                pu_txt = next(t for t, _, k in r_pu.alerts if k == 'planet:pull_up')
                self.assertIn(inv_tok, pu_txt.lower())
                self.assertIn(right_tok, pu_txt.lower())

                # 4. Climb-hold warning inverted (+130 deg -> roll left upright first)
                mon_cl = PlanetaryFlightMonitor()
                mon_cl.update(_orb(pitch=25.0, roll=130.0), body_name='Matet 3', altitude_m=5_000.0, supercruise=True, hud_snap=_hud(cruise_dist='3.85Mm'), now_mono=0.0)
                r_cl = mon_cl.update(_orb(pitch=5.0, roll=130.0), body_name='Matet 3', altitude_m=18_000.0, supercruise=True, hud_snap=_hud(cruise_dist='3.85Mm'), now_mono=2.0)
                cl_txt = next(t for t, _, k in r_cl.alerts if k == 'planet:climb_hold')
                self.assertIn(inv_tok, cl_txt.lower())
                self.assertIn(left_tok, cl_txt.lower())

                # 5. Glide-window dive cue inverted (-110 deg -> roll right upright first)
                mon_gw = PlanetaryFlightMonitor()
                mon_gw.update(_orb(pitch=0.0, roll=-110.0), body_name='Matet 3', altitude_m=60_000.0, supercruise=True, hud_snap=_hud(cruise_dist='250km'), compass_snap=_cmp(in_front=True, el=-15.0), now_mono=0.0)
                r_gw = mon_gw.update(_orb(pitch=0.0, roll=-110.0), body_name='Matet 3', altitude_m=60_000.0, supercruise=True, hud_snap=_hud(cruise_dist='100km'), compass_snap=_cmp(in_front=True, el=-37.0), now_mono=2.0)
                gw_txt = next(t for t, _, k in r_gw.alerts if k == 'planet:glide_window')
                self.assertIn(inv_tok, gw_txt.lower())
                self.assertIn(right_tok, gw_txt.lower())

                # 6. Excessive descent rate inverted (+125 deg -> roll left upright first before R thrust)
                mon_rod = PlanetaryFlightMonitor()
                mon_rod.update(_orb(pitch=0.0, roll=125.0, rod_shown=True, rod_danger=True), body_name='Matet 3', altitude_m=500.0, now_mono=0.0)
                r_rod = mon_rod.update(_orb(pitch=0.0, roll=125.0, rod_shown=True, rod_danger=True), body_name='Matet 3', altitude_m=470.0, now_mono=1.0)
                rod_txt = next(t for t, _, k in r_rod.alerts if k == 'planet:rate_of_descent')
                self.assertIn(inv_tok, rod_txt.lower())
                self.assertIn(left_tok, rod_txt.lower())

                # Non-inverted excessive descent rate omits inverted warning
                mon_rod_ok = PlanetaryFlightMonitor()
                mon_rod_ok.update(_orb(pitch=0.0, roll=0.0, rod_shown=True, rod_danger=True), body_name='Matet 3', altitude_m=500.0, now_mono=0.0)
                r_rod_ok = mon_rod_ok.update(_orb(pitch=0.0, roll=0.0, rod_shown=True, rod_danger=True), body_name='Matet 3', altitude_m=470.0, now_mono=1.0)
                rod_ok_txt = next(t for t, _, k in r_rod_ok.alerts if k == 'planet:rate_of_descent')
                self.assertNotIn(inv_tok, rod_ok_txt.lower())

    def test_state_catalog_parses_position_gravity_ko_en(self):
        from datetime import datetime, timezone
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.protocol import Observation

        now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
        for lang, expected_label in (('ko', '중력'), ('en', 'Gravity')):
            with self.subTest(lang=lang), use_language(lang):
                engine = AccessibilityEngine(now=lambda: now)
                # Without HasLatLong (bit 21) -> not_applicable
                engine.consume(Observation('b', 's', 1, now.isoformat(), 'status', 'Status', {
                    'event': 'Status', 'timestamp': now.isoformat(),
                    'Flags': 1 << 24, 'Gravity': 0.41,
                }))
                na = engine.read_state('position.gravity')
                self.assertEqual((na.status, na.value, na.label, na.unit), ('not_applicable', None, expected_label, 'G'))

                # With HasLatLong (bit 21) -> current numeric value
                engine.consume(Observation('b', 's', 2, now.isoformat(), 'status', 'Status', {
                    'event': 'Status', 'timestamp': now.isoformat(),
                    'Flags': (1 << 24) | (1 << 21), 'Gravity': 1.65,
                }))
                cur = engine.read_state('position.gravity')
                self.assertEqual((cur.status, cur.value, cur.label, cur.unit), ('current', 1.65, expected_label, 'G'))

                # Zero gravity is accepted; negative gravity is rejected as missing_or_invalid
                engine.consume(Observation('b', 's', 3, now.isoformat(), 'status', 'Status', {
                    'event': 'Status', 'timestamp': now.isoformat(),
                    'Flags': (1 << 24) | (1 << 21), 'Gravity': 0.0,
                }))
                zero = engine.read_state('position.gravity')
                self.assertEqual((zero.status, zero.value), ('current', 0.0))

                engine.consume(Observation('b', 's', 4, now.isoformat(), 'status', 'Status', {
                    'event': 'Status', 'timestamp': now.isoformat(),
                    'Flags': (1 << 24) | (1 << 21), 'Gravity': -0.5,
                }))
                bad = engine.read_state('position.gravity')
                self.assertEqual((bad.status, bad.value, bad.reason), ('unknown', None, 'missing_or_invalid'))

    def test_landing_lock_ratio_proximity_cues_and_20hz_ticks_ko_en(self):
        cases = (
            ('ko', '피치 수평 근접, 롤을 수평으로 맞추세요', '롤 수평 근접, 피치를 수평으로 맞추세요', '수평 정렬 거의 완료, 자세를 유지하세요'),
            ('en', 'Pitch nearly level, level your roll', 'Roll nearly level, level your pitch', 'Level alignment almost locked, hold steady'),
        )
        for lang, pitch_cue, roll_cue, both_cue in cases:
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                mon.update(
                    _orb(pitch=-12.0, roll=25.0, lg_shown=True, lg_state=2, suitable=True,
                         pitch_lock_ratio=0.30, roll_lock_ratio=0.20),
                    body_name='Dromi 3 a', altitude_m=30.0, landing_gear=True, now_mono=0.0,
                )
                # 1. Pitch reaches >= 0.80 while roll is still low (< 0.65) over 20Hz (50ms) steps
                alerts_p: list[str] = []
                for step in range(1, 50):
                    t_s = step * 0.05
                    plr = min(0.84, 0.50 + step * 0.01)
                    res = mon.update(
                        _orb(pitch=-3.0, roll=20.0, lg_shown=True, lg_state=2, suitable=True,
                             pitch_lock_ratio=plr, roll_lock_ratio=0.35),
                        body_name='Dromi 3 a', altitude_m=28.0, landing_gear=True, now_mono=t_s,
                    )
                    alerts_p.extend(txt for txt, _, k in res.alerts if k == 'planet:landing_align_near')
                self.assertEqual(alerts_p, [pitch_cue])

                # 2. Roll rises to >= 0.75 as well -> transitions to 'both' after 2.0s min gap
                r_both = mon.update(
                    _orb(pitch=-1.5, roll=2.0, lg_shown=True, lg_state=0, suitable=True,
                         pitch_lock_ratio=0.82, roll_lock_ratio=0.78),
                    body_name='Dromi 3 a', altitude_m=26.0, landing_gear=True, now_mono=5.0,
                )
                self.assertEqual([txt for txt, _, k in r_both.alerts if k == 'planet:landing_align_near'], [both_cue])

                # 3. Once locked (lg_locked=True or eff_state==1), proximity cue stops and resets
                r_locked = mon.update(
                    _orb(pitch=0.0, roll=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True,
                         pitch_lock_ratio=1.0, roll_lock_ratio=1.0),
                    body_name='Dromi 3 a', altitude_m=25.0, landing_gear=True, now_mono=8.0,
                )
                self.assertFalse(any(k == 'planet:landing_align_near' for _, _, k in r_locked.alerts))

                # 4. Separate run: roll reaches >= 0.80 while pitch is low
                mon_r = PlanetaryFlightMonitor()
                mon_r.update(
                    _orb(pitch=-18.0, roll=0.5, lg_shown=True, lg_state=2, suitable=True,
                         pitch_lock_ratio=0.20, roll_lock_ratio=0.50),
                    body_name='Dromi 3 a', altitude_m=30.0, landing_gear=True, now_mono=0.0,
                )
                r_roll = mon_r.update(
                    _orb(pitch=-15.0, roll=0.5, lg_shown=True, lg_state=2, suitable=True,
                         pitch_lock_ratio=0.30, roll_lock_ratio=0.85),
                    body_name='Dromi 3 a', altitude_m=29.0, landing_gear=True, now_mono=2.5,
                )
                self.assertEqual([txt for txt, _, k in r_roll.alerts if k == 'planet:landing_align_near'], [roll_cue])

                # Quiet verbosity suppresses INFO proximity cue
                mon_q = PlanetaryFlightMonitor()
                mon_q.update(_orb(lg_shown=True, lg_state=0, pitch_lock_ratio=0.3, roll_lock_ratio=0.3),
                             altitude_m=30.0, landing_gear=True, verbosity='quiet', now_mono=0.0)
                r_q = mon_q.update(_orb(lg_shown=True, lg_state=0, pitch_lock_ratio=0.85, roll_lock_ratio=0.85),
                                   altitude_m=29.0, landing_gear=True, verbosity='quiet', now_mono=3.0)
                self.assertFalse(any(k == 'planet:landing_align_near' for _, _, k in r_q.alerts))

    def test_low_altitude_undeployed_landing_gear_warning_and_hysteresis_ko_en(self):
        bindings_ok = {
            'confirmed': True,
            'actions_by_context': {'ship': {'LandingGearToggle': [{'device': 'Keyboard', 'key': 'Key_G'}]}},
        }
        bindings_unbound = {'confirmed': True, 'actions_by_context': {'ship': {}}}
        for lang, key_tok, nokey_tok in (
            ('ko', 'G 키로 착륙 장치를 전개하세요', '착륙 장치를 전개하세요'),
            ('en', 'press G to deploy', 'deploy landing gear'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                mon.update(_orb(pitch=0.0), altitude_m=80.0, landing_gear=False, now_mono=0.0, bindings=bindings_ok)

                # Descending <= 50m with gear retracted triggers dynamic-key warning
                r1 = mon.update(_orb(pitch=0.0), altitude_m=48.0, landing_gear=False, now_mono=1.0, bindings=bindings_ok)
                gear_alerts = [(txt, prio) for txt, prio, k in r1.alerts if k == 'planet:landing_gear']
                self.assertEqual(len(gear_alerts), 1)
                self.assertEqual(gear_alerts[0][1], WARNING)
                self.assertIn(key_tok, gear_alerts[0][0])

                # Debounced within 12s while remaining low
                r2 = mon.update(_orb(pitch=0.0), altitude_m=42.0, landing_gear=False, now_mono=5.0, bindings=bindings_ok)
                self.assertFalse(any(k == 'planet:landing_gear' for _, _, k in r2.alerts))

                # Unbound fallback after 12s cooldown
                r3 = mon.update(_orb(pitch=0.0), altitude_m=38.0, landing_gear=False, now_mono=13.5, bindings=bindings_unbound)
                self.assertTrue(any(k == 'planet:landing_gear' and nokey_tok in txt for txt, _, k in r3.alerts))

                # Climb-out after takeoff (>15 deg nose-up climb) suppresses warning
                mon_climb = PlanetaryFlightMonitor()
                mon_climb.update(_orb(pitch=25.0), altitude_m=15.0, landing_gear=False, now_mono=0.0, bindings=bindings_ok)
                r_cl = mon_climb.update(_orb(pitch=25.0), altitude_m=30.0, landing_gear=False, now_mono=1.0, bindings=bindings_ok)
                self.assertFalse(any(k == 'planet:landing_gear' for _, _, k in r_cl.alerts))

                # Also suppressed in supercruise/glide/mean-radius/docked/landed
                mon_safe = PlanetaryFlightMonitor()
                mon_safe.update(_orb(pitch=0.0), altitude_m=80.0, landing_gear=False, now_mono=0.0)
                self.assertFalse(any(k == 'planet:landing_gear' for _, _, k in mon_safe.update(
                    _orb(pitch=0.0), altitude_m=40.0, landing_gear=False, altitude_from_mean_radius=True, now_mono=2.0,
                ).alerts))
                self.assertFalse(any(k == 'planet:landing_gear' for _, _, k in mon_safe.update(
                    _orb(pitch=0.0), altitude_m=40.0, landing_gear=False, supercruise=True, now_mono=3.0,
                ).alerts))

    def test_residual_forward_throttle_warning_and_down_thrust_binding_ko_en(self):
        bindings_custom = {
            'confirmed': True,
            'actions_by_context': {
                'ship': {
                    'DownThrustButton': [{'device': 'Keyboard', 'key': 'Key_V'}],
                    'SetSpeedZero': [{'device': 'Keyboard', 'key': 'Key_Z'}],
                },
            },
        }
        bindings_unconfirmed = {'confirmed': False, 'actions_by_context': {'ship': {}}}
        for lang, down_tok, down_nokey, thr_tok, thr_nokey in (
            ('ko', 'V 키로 천천히 하강하세요', '하강 스러스터로 천천히 하강하세요', 'Z 키로 정지하세요', '스로틀을 0으로 줄이세요'),
            ('en', 'hold V to descend slowly', 'use downward thrusters to descend slowly', 'press Z to zero throttle', 'zero your throttle'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                mon.update(
                    _orb(lg_shown=True, lg_state=3, suitable=False),
                    altitude_m=45.0, landing_gear=True, hud_snap=_hud(speed='5', throttle_desired=0.0),
                    now_mono=0.0, bindings=bindings_custom,
                )
                # Gentle vertical descent (throttle=0.0, speed=5) MUST NOT fire residual forward throttle warning
                r_vert = mon.update(
                    _orb(lg_shown=True, lg_state=3, suitable=False),
                    altitude_m=35.0, landing_gear=True, hud_snap=_hud(speed='5', throttle_desired=0.0),
                    now_mono=2.0, bindings=bindings_custom,
                )
                self.assertFalse(any(k == 'planet:residual_throttle' for _, _, k in r_vert.alerts))

                # Residual forward throttle before touchdown -> dynamic SetSpeedZero hint
                r_fwd = mon.update(
                    _orb(lg_shown=True, lg_state=3, suitable=False),
                    altitude_m=30.0, landing_gear=True, hud_snap=_hud(speed='8', throttle_desired=0.25),
                    now_mono=3.0, bindings=bindings_custom,
                )
                self.assertTrue(any(k == 'planet:residual_throttle' and p == WARNING and thr_tok in txt for txt, p, k in r_fwd.alerts))

                # Aligned terrain -> dynamic DownThrustButton binding ('V')
                r_align = mon.update(
                    _orb(lg_shown=True, lg_state=1, suitable=True, locked=True),
                    altitude_m=28.0, landing_gear=True, hud_snap=_hud(speed='0', throttle_desired=0.0),
                    now_mono=5.0, bindings=bindings_custom,
                )
                self.assertTrue(any(k == 'planet:landing_guide' and down_tok in txt for txt, _, k in r_align.alerts))

                # Unconfirmed bindings never guess 'F' or 'X'
                mon_un = PlanetaryFlightMonitor()
                mon_un.update(_orb(lg_shown=False), altitude_m=45.0, landing_gear=True, now_mono=0.0, bindings=bindings_unconfirmed)
                r_un = mon_un.update(
                    _orb(lg_shown=True, lg_state=1, suitable=True, locked=True),
                    altitude_m=30.0, landing_gear=True, hud_snap=_hud(speed='8', throttle_desired=0.20),
                    now_mono=2.0, bindings=bindings_unconfirmed,
                )
                self.assertTrue(any(k == 'planet:landing_guide' and down_nokey in txt for txt, _, k in r_un.alerts))
                self.assertTrue(any(k == 'planet:residual_throttle' and thr_nokey in txt for txt, _, k in r_un.alerts))

    def test_runtime_poll_attitude_monitor_forwards_bindings(self):
        import queue
        import threading
        from datetime import datetime, timezone
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.attitude_monitor import AttitudeSpeechMonitor
        from elite_access.runtime import ProductWorker
        from elite_access.trace import Observation

        now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
        engine = AccessibilityEngine(now=lambda: now)
        engine.consume(Observation('b', 's', 1, now.isoformat(), 'status', 'Status', {
            'event': 'Status', 'timestamp': now.isoformat(),
            'Flags': (1 << 24) | (1 << 21), 'BodyName': 'Dromi 3 a', 'Altitude': 40,
        }))
        w = ProductWorker.__new__(ProductWorker)
        w.engine = engine
        w.controller = SimpleNamespace(verbosity='normal')
        w.provider = None
        w.dashboard_gate = None
        w.stop = threading.Event()
        w._orbital_samples = queue.SimpleQueue()
        w.attitude_monitor = AttitudeSpeechMonitor()
        w.horizon_beacon = None
        w.compass_align = None
        w._horizon_error_announced = False
        w._orbital_hud_live = False
        w._orbital_monitor_active = True
        w._orbital_hold_level = False
        w._last_orbital_body_name = None
        w._last_status_planetary_poll_mono = 0.0
        w._is_game_foreground = lambda: True
        w.bindings = {
            'confirmed': True,
            'actions_by_context': {'ship': {'DownThrustButton': [{'device': 'Keyboard', 'key': 'Key_V'}]}},
        }
        seen_bindings: list[object] = []

        def _fake_update(*_args, **kwargs):
            seen_bindings.append(kwargs.get('bindings'))
            return SimpleNamespace(alerts=(), terrain_ready_chime=False, hold_level=False)

        w.planetary_monitor = SimpleNamespace(update=_fake_update)
        w.deliver = lambda _msgs: None
        w.record = lambda *_a: None

        # 1. Orbital sample path forwards w.bindings
        w._orbital_samples.put(_orb(lg_shown=True, lg_state=1, suitable=True, locked=True))
        w._poll_attitude_monitor()
        # 2. Status-only fallback path (no orbital sample) also forwards w.bindings
        w._last_status_planetary_poll_mono = 0.0
        w._poll_attitude_monitor()

        self.assertEqual(len(seen_bindings), 2)
        self.assertIs(seen_bindings[0], w.bindings)
        self.assertIs(seen_bindings[1], w.bindings)

    def test_rejects_bool_altitude_and_invalid_gravity_and_lock_ratio_inputs(self):
        for bad_alt in (True, False, float('nan'), float('inf'), float('-inf')):
            with self.subTest(bad_alt=bad_alt):
                mon = PlanetaryFlightMonitor()
                mon.update(_orb(pitch=0.0), altitude_m=bad_alt, landing_gear=False, now_mono=0.0)
                res = mon.update(_orb(pitch=0.0), altitude_m=bad_alt, landing_gear=False, now_mono=1.0)
                self.assertFalse(any(k == 'planet:landing_gear' for _, _, k in res.alerts))

        for bad_grav in (True, False, float('nan'), float('inf'), float('-inf'), -0.5):
            with self.subTest(bad_grav=bad_grav):
                mon = PlanetaryFlightMonitor()
                res = mon.update(
                    _orb(gravity_g=bad_grav), body_name='Dromi 3 a', altitude_m=150.0, now_mono=1.0,
                )
                self.assertFalse(any(k == 'planet:gravity' for _, _, k in res.alerts))

        for bad_ratio in (True, False, float('nan'), float('inf'), float('-inf'), -0.5):
            with self.subTest(bad_ratio=bad_ratio):
                mon = PlanetaryFlightMonitor()
                mon.update(
                    _orb(lg_shown=True, lg_state=2, pitch_lock_ratio=bad_ratio, roll_lock_ratio=0.2),
                    altitude_m=30.0, landing_gear=True, now_mono=0.0,
                )
                res = mon.update(
                    _orb(lg_shown=True, lg_state=2, pitch_lock_ratio=bad_ratio, roll_lock_ratio=0.2),
                    altitude_m=28.0, landing_gear=True,
                    hud_snap=_hud(speed='5', throttle_desired=bad_ratio), now_mono=3.0,
                )
                self.assertFalse(any(k in ('planet:landing_align_near', 'planet:residual_throttle') for _, _, k in res.alerts))

        for bad_pitch in (True, False, float('nan'), float('inf'), float('-inf')):
            with self.subTest(bad_pitch=bad_pitch):
                mon = PlanetaryFlightMonitor()
                mon.update(_orb(pitch=bad_pitch), altitude_m=300.0, supercruise=True, now_mono=0.0)
                res = mon.update(_orb(pitch=bad_pitch), altitude_m=200.0, supercruise=False, hud_snap=_hud(speed='120'), now_mono=1.0)
                self.assertFalse(any(k in ('planet:pull_up', 'planet:too_steep', 'planet:too_shallow') for _, _, k in res.alerts))

        # Touchdown (eff_state == 5) suppresses planet:landing_gear even on 1-tick Status.json gear lag
        mon_td = PlanetaryFlightMonitor()
        mon_td.update(_orb(lg_shown=True, lg_state=1, suitable=True, locked=True), altitude_m=5.0, landing_gear=True, now_mono=0.0)
        res_td = mon_td.update(_orb(lg_shown=True, lg_state=5, suitable=True, locked=True), altitude_m=0.0, landing_gear=False, now_mono=1.0)
        self.assertTrue(any(k == 'planet:landing_guide' for _, _, k in res_td.alerts))
        self.assertFalse(any(k == 'planet:landing_gear' for _, _, k in res_td.alerts))

    def test_slope_driven_glide_prep_dive_priority_and_drp_overspeed_ko_en(self):
        from elite_access.planetary_monitor import DIVE_WINDOW_PRIORITY

        for lang, prep_phrase, over_phrase in (
            ('ko', '곧 하강 구간, 감속 준비, 수평 유지', '하강 과속, 스로틀을 줄이세요'),
            ('en', 'Approaching descent corridor, prepare to slow down, hold level', 'Descent too fast, reduce throttle'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                # Start far away at alt=54km, dist=180km (slope=17.5 deg)
                mon.update(
                    _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=54_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='180km', speed='3.40km/s'),
                    compass_snap=_cmp(in_front=True, el=-18.0), now_mono=0.0,
                )
                # 150km at alt=54km (slope=21.1 deg < 25 deg): must NOT emit planet:glide_prep yet
                r_150 = mon.update(
                    _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=54_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='150km', speed='3.40km/s'),
                    compass_snap=_cmp(in_front=True, el=-21.0), now_mono=2.0,
                )
                self.assertFalse(any(k == 'planet:glide_prep' for _, _, k in r_150.alerts))

                # 125km at alt=54km (slope=25.6 deg): emits planet:glide_prep ONCE
                r_prep = mon.update(
                    _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=54_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='125km', speed='3.40km/s'),
                    compass_snap=_cmp(in_front=True, el=-26.0), now_mono=4.0,
                )
                prep_alerts = [(t, p, k) for t, p, k in r_prep.alerts if k == 'planet:glide_prep']
                self.assertEqual(len(prep_alerts), 1)
                self.assertEqual(prep_alerts[0][0], prep_phrase)

                # Does not repeat at 118km (slope=27.2 deg)
                r_prep2 = mon.update(
                    _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=54_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='118km', speed='3.30km/s'),
                    compass_snap=_cmp(in_front=True, el=-27.0), now_mono=5.0,
                )
                self.assertFalse(any(k == 'planet:glide_prep' for _, _, k in r_prep2.alerts))

                # Entering dive corridor (alt=54km, dist=100km -> slope=32.7 deg): priority == 100
                r_dive = mon.update(
                    _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=54_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='100km', speed='3.20km/s'),
                    compass_snap=_cmp(in_front=True, el=-33.0), now_mono=7.0,
                )
                dive_alerts = [(t, p, k) for t, p, k in r_dive.alerts if k == 'planet:glide_window']
                self.assertEqual(len(dive_alerts), 1)
                self.assertEqual(dive_alerts[0][1], DIVE_WINDOW_PRIORITY)
                self.assertEqual(DIVE_WINDOW_PRIORITY, 100)

                # Backing out to slope < 18 deg re-arms planet:glide_prep
                mon.update(
                    _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=54_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='200km', speed='3.00km/s'),
                    compass_snap=_cmp(in_front=True, el=-15.0), now_mono=25.0,
                )
                r_rearm = mon.update(
                    _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=54_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='125km', speed='3.00km/s'),
                    compass_snap=_cmp(in_front=True, el=-26.0), now_mono=27.0,
                )
                self.assertTrue(any(k == 'planet:glide_prep' for _, _, k in r_rearm.alerts))

                # DRP overspeed guard: continuous linear envelope across 25..45km nose-down Orbital Cruise
                from elite_access.planetary_monitor import drp_overspeed_limit_kms

                self.assertAlmostEqual(drp_overspeed_limit_kms(20_000.0), 3.2)
                self.assertAlmostEqual(drp_overspeed_limit_kms(25_000.0), 3.2)
                self.assertAlmostEqual(drp_overspeed_limit_kms(31_000.0), 3.89)
                self.assertAlmostEqual(drp_overspeed_limit_kms(36_000.0), 4.465)
                self.assertAlmostEqual(drp_overspeed_limit_kms(45_000.0), 5.5)
                self.assertAlmostEqual(drp_overspeed_limit_kms(55_000.0), 5.5)

                r_hi_alt = mon.update(
                    _orb(pitch=-35.0), body_name='EQ Pegasi B 2', altitude_m=55_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='100km', speed='5.80km/s'),
                    compass_snap=_cmp(in_front=True, el=-35.0), now_mono=30.0,
                )
                self.assertFalse(any(k == 'planet:drp_overspeed' for _, _, k in r_hi_alt.alerts))

                r_lvl = mon.update(
                    _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=38_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='70km', speed='5.20km/s'),
                    compass_snap=_cmp(in_front=True, el=-35.0), now_mono=31.0,
                )
                self.assertFalse(any(k == 'planet:drp_overspeed' for _, _, k in r_lvl.alerts))

                # Real flight-log normal glide entries must NOT trigger false alarms
                for t_off, alt_m, spd_s in (
                    (32.0, 45_000.0, '3.46km/s'),
                    (33.0, 36_000.0, '2.71km/s'),
                    (34.0, 31_000.0, '2.72km/s'),
                ):
                    r_safe = mon.update(
                        _orb(pitch=-35.0), body_name='EQ Pegasi B 2', altitude_m=alt_m,
                        supercruise=True, hud_snap=_hud(cruise_dist='70km', speed=spd_s),
                        compass_snap=_cmp(in_front=True, el=-35.0), now_mono=t_off,
                    )
                    self.assertFalse(
                        any(k == 'planet:drp_overspeed' for _, _, k in r_safe.alerts),
                        msg=f'Unexpected drp_overspeed at alt={alt_m} speed={spd_s}',
                    )

                # Genuine overspeed at 38km @ 5.20km/s (> 4.695km/s) fires CRITICAL alert
                r_fast = mon.update(
                    _orb(pitch=-35.0), body_name='EQ Pegasi B 2', altitude_m=38_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='70km', speed='5.20km/s'),
                    compass_snap=_cmp(in_front=True, el=-35.0), now_mono=35.0,
                )
                ov_alerts = [(t, p, k) for t, p, k in r_fast.alerts if k == 'planet:drp_overspeed']
                self.assertEqual(len(ov_alerts), 1)
                self.assertEqual(ov_alerts[0][0], over_phrase)
                self.assertEqual(ov_alerts[0][1], CRITICAL)

                # Genuine overspeed at 28km @ 3.80km/s (> 3.545km/s) after 8.0s cooldown
                r_low_fast = mon.update(
                    _orb(pitch=-35.0), body_name='EQ Pegasi B 2', altitude_m=28_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='60km', speed='3.80km/s'),
                    compass_snap=_cmp(in_front=True, el=-35.0), now_mono=44.0,
                )
                low_alerts = [(t, p, k) for t, p, k in r_low_fast.alerts if k == 'planet:drp_overspeed']
                self.assertEqual(len(low_alerts), 1)
                self.assertEqual(low_alerts[0][0], over_phrase)
                self.assertEqual(low_alerts[0][1], CRITICAL)

                # Genuine overspeed on small-body low-altitude DRP: 20km @ 3.25km/s (> 3.20km/s)
                r_sub25_fast = mon.update(
                    _orb(pitch=-35.0), body_name='EQ Pegasi B 2', altitude_m=20_000.0,
                    supercruise=True, hud_snap=_hud(cruise_dist='45km', speed='3.25km/s'),
                    compass_snap=_cmp(in_front=True, el=-35.0), now_mono=53.0,
                )
                sub25_alerts = [(t, p, k) for t, p, k in r_sub25_fast.alerts if k == 'planet:drp_overspeed']
                self.assertEqual(len(sub25_alerts), 1)
                self.assertEqual(sub25_alerts[0][0], over_phrase)
                self.assertEqual(sub25_alerts[0][1], CRITICAL)

                # Must NOT fire in Glide mode
                r_glide = mon.update(
                    _orb(pitch=-35.0), body_name='EQ Pegasi B 2', altitude_m=30_000.0,
                    supercruise=False, glide_mode=True, hud_snap=_hud(cruise_dist='50km', speed='5.20km/s'),
                    compass_snap=_cmp(in_front=True, el=-35.0), now_mono=62.0,
                )
                self.assertFalse(any(k == 'planet:drp_overspeed' for _, _, k in r_glide.alerts))

    def test_hold_level_bounded_to_250km_orbital_cruise_band(self):
        mon = PlanetaryFlightMonitor()
        # High-altitude approach (750km): hold_level must be False
        r_hi = mon.update(
            _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=750_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='910km'),
            compass_snap=_cmp(in_front=True, el=60.0), now_mono=0.0,
        )
        self.assertFalse(r_hi.hold_level)
        r_hi2 = mon.update(
            _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=720_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='905km'),
            compass_snap=_cmp(in_front=True, el=65.0), now_mono=1.0,
        )
        self.assertFalse(r_hi2.hold_level)
        # Inside <= 250km Orbital Cruise band: hold_level engages
        r_oc = mon.update(
            _orb(pitch=0.0), body_name='EQ Pegasi B 2', altitude_m=150_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='600km'),
            compass_snap=_cmp(in_front=True, el=-10.0), now_mono=5.0,
        )
        self.assertTrue(r_oc.hold_level)

    def test_universal_spherical_geometry_scale_invariance_across_body_sizes(self):
        from elite_access.planetary_geometry import (
            compute_planetary_approach_geometry,
            is_in_orbital_cruise_band,
        )

        # Three completely different worlds: tiny moon (200 km), EQ Pegasi B 2 (1,314.7 km), super-Earth (15,000 km)
        cases = (
            ('Tiny Moon', 200_000.0, 40_000.0, 80_000.0),
            ('EQ Pegasi B 2', 1_314_723.0, 210_000.0, 450_000.0),
            ('Super Earth', 15_000_000.0, 1_000_000.0, 5_000_000.0),
        )
        for name, r_m, alt_in_m, alt_out_m in cases:
            with self.subTest(body=name):
                self.assertTrue(is_in_orbital_cruise_band(alt_in_m, r_m))
                self.assertFalse(is_in_orbital_cruise_band(alt_out_m, r_m))

                r_km = r_m / 1000.0
                h_km = alt_in_m / 1000.0
                d_hor = (h_km * (2.0 * r_km + h_km)) ** 0.5

                # 1. Exact horizon occlusion beyond d_hor
                g_occ = compute_planetary_approach_geometry(alt_in_m, d_hor * 1.15, r_m)
                assert g_occ is not None
                self.assertTrue(g_occ.target_occluded)
                self.assertLess(g_occ.surface_glide_deg, 0.0)

                # 2. Strict sequence as slant distance decreases from horizon to overhead:
                #    occluded -> glide_prep -> glide_window (prio 100) -> overhead
                mon = PlanetaryFlightMonitor()
                mon.update(
                    _orb(pitch=0.0), body_name=name, altitude_m=alt_in_m, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist=f'{d_hor * 1.25:.1f}km'),
                    compass_snap=_cmp(in_front=True, el=-20.0), now_mono=0.0,
                )
                seen_events: list[str] = []
                seen_dive_prio = None
                for step in range(1, 200):
                    frac = 1.25 - step * 0.006
                    d_km = d_hor * frac
                    if d_km <= max(1.0, h_km):
                        break
                    res = mon.update(
                        _orb(pitch=0.0), body_name=name, altitude_m=alt_in_m, planet_radius_m=r_m,
                        supercruise=True, hud_snap=_hud(cruise_dist=f'{d_km:.1f}km'),
                        compass_snap=_cmp(in_front=True, el=-20.0), now_mono=float(step) * 2.0,
                    )
                    for _txt, prio, key in res.alerts:
                        if key in ('planet:target_occluded', 'planet:glide_prep', 'planet:glide_window', 'planet:overhead'):
                            if not seen_events or seen_events[-1] != key:
                                seen_events.append(key)
                            if key == 'planet:glide_window':
                                seen_dive_prio = prio

                self.assertIn('planet:target_occluded', seen_events)
                self.assertIn('planet:glide_prep', seen_events)
                self.assertIn('planet:glide_window', seen_events)
                self.assertIn('planet:overhead', seen_events)
                self.assertEqual(seen_dive_prio, 100)
                idx_occ = seen_events.index('planet:target_occluded')
                idx_prep = seen_events.index('planet:glide_prep')
                idx_dive = seen_events.index('planet:glide_window')
                idx_over = seen_events.index('planet:overhead')
                self.assertTrue(idx_occ < idx_prep < idx_dive < idx_over, msg=str(seen_events))

                # 3. Above 0.28 * R: hold_level stays False and overhead never fires
                mon_out = PlanetaryFlightMonitor()
                res_out = mon_out.update(
                    _orb(pitch=0.0), body_name=name, altitude_m=alt_out_m, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist=f'{alt_out_m / 1000.0 * 1.1:.1f}km'),
                    compass_snap=_cmp(in_front=True, el=-65.0), now_mono=1.0,
                )
                self.assertFalse(res_out.hold_level)
                self.assertFalse(any(k == 'planet:overhead' for _, _, k in res_out.alerts))

    def test_planetary_cue_result_emits_dive_target_pitch_and_glide_band_and_forwards_to_horizon(self):
        import queue
        import threading
        from datetime import datetime, timezone
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.attitude_monitor import AttitudeSpeechMonitor
        from elite_access.planetary_monitor import GLIDE_SAFE_PITCH_BAND
        from elite_access.runtime import ProductWorker
        from elite_access.trace import Observation

        mon = PlanetaryFlightMonitor()
        # Seed outside dive corridor (150km alt, 400km dist on R=2000km -> shallow angle)
        res_level = mon.update(
            _orb(pitch=0.0), body_name='TestMoon', altitude_m=150_000.0, planet_radius_m=2_000_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='400km'),
            compass_snap=_cmp(in_front=True, el=-20.0), now_mono=0.0,
        )
        self.assertEqual(res_level.target_pitch_deg, 0.0)
        self.assertIsNone(res_level.pitch_band)

        # Enter dive corridor (~240km dist at 150km alt -> ~36 deg dive)
        res_dive = mon.update(
            _orb(pitch=0.0), body_name='TestMoon', altitude_m=150_000.0, planet_radius_m=2_000_000.0,
            supercruise=True, hud_snap=_hud(cruise_dist='240km'),
            compass_snap=_cmp(in_front=True, el=-35.0), now_mono=2.0,
        )
        self.assertTrue(-45.0 <= res_dive.target_pitch_deg <= -30.0)
        self.assertIsNone(res_dive.pitch_band)

        # Enter Glide -> safe pitch band (-46..-12)
        res_glide = mon.update(
            _orb(pitch=-30.0), body_name='TestMoon', altitude_m=20_000.0, planet_radius_m=2_000_000.0,
            supercruise=False, glide_mode=True, hud_snap=_hud(cruise_dist='30km'),
            compass_snap=_cmp(in_front=True, el=-30.0), now_mono=4.0,
        )
        self.assertEqual(res_glide.target_pitch_deg, -30.0)
        self.assertEqual(res_glide.pitch_band, GLIDE_SAFE_PITCH_BAND)

        # Verify ProductWorker._poll_attitude_monitor forwards target_pitch & band to horizon_beacon
        now = datetime(2026, 12, 29, 4, 0, 0, tzinfo=timezone.utc)
        engine = AccessibilityEngine(now=lambda: now)
        engine.consume(Observation('b', 's', 1, now.isoformat(), 'status', 'Status', {
            'event': 'Status', 'timestamp': now.isoformat(),
            'Flags': (1 << 24) | (1 << 21), 'BodyName': 'TestMoon', 'Altitude': 20000,
        }))
        w = ProductWorker.__new__(ProductWorker)
        w.engine = engine
        w.controller = SimpleNamespace(verbosity='normal')
        w.provider = None
        w.dashboard_gate = None
        w.stop = threading.Event()
        w._orbital_samples = queue.SimpleQueue()
        w.attitude_monitor = AttitudeSpeechMonitor()
        forwarded: list[tuple[float, float | None, float | None]] = []
        w.horizon_beacon = SimpleNamespace(
            set_pitch_guidance=lambda target, band_min_deg=None, band_max_deg=None: forwarded.append(
                (target, band_min_deg, band_max_deg)
            ),
        )
        w.compass_align = None
        w._horizon_error_announced = False
        w._orbital_hud_live = True
        w._orbital_monitor_active = True
        w._orbital_hold_level = False
        w._last_orbital_body_name = None
        w._last_status_planetary_poll_mono = 0.0
        w._is_game_foreground = lambda: True
        w.bindings = {}
        w.planetary_monitor = SimpleNamespace(
            update=lambda *_a, **_kw: SimpleNamespace(
                alerts=(), terrain_ready_chime=False, hold_level=False,
                target_pitch_deg=-30.0, pitch_band=GLIDE_SAFE_PITCH_BAND,
            ),
        )
        w.deliver = lambda _msgs: None
        w.record = lambda *_a: None
        w._orbital_samples.put(_orb(pitch=-30.0, roll=0.0))
        w._poll_attitude_monitor()
        self.assertEqual(forwarded, [(-30.0, -46.0, -12.0)])

    def test_committed_orbital_dive_latches_horizon_lock_chime_and_suppresses_mid_dive_overhead(self):
        from elite_access.horizon_beacon import HorizonAudioBeacon
        from elite_access.planetary_monitor import GLIDE_SAFE_PITCH_BAND

        class _FakeBackend:
            def __init__(self, **_kw):
                self.calls = []
                self.chimes = 0

            def set_tone(self, pan, gain, pitch_bend):
                self.calls.append((pan, gain, pitch_bend))

            def play_level_chime(self):
                self.chimes += 1

            def play_terrain_ready_chime(self):
                pass

            def close(self):
                pass

        created = []
        hb = HorizonAudioBeacon(
            backend_factory=lambda **kw: (created.append(_FakeBackend(**kw)) or created[-1]),
            lazy_init=False,
        )
        hb._ensure_thread_locked = lambda: None
        mon = PlanetaryFlightMonitor()
        try:
            hb.set_enabled(True)
            t_ns = 1_000_000_000
            r_m = 2_113_923.0

            def _sync(res, orb, now_ns):
                if res.pitch_band is not None:
                    hb.set_pitch_guidance(
                        res.target_pitch_deg,
                        band_min_deg=res.pitch_band[0],
                        band_max_deg=res.pitch_band[1],
                    )
                else:
                    hb.set_pitch_guidance(res.target_pitch_deg)
                hb.update_orbital(orb, now_ns=now_ns)
                for _ in range(25):
                    hb.step_once(now_ns=now_ns)

            # 1. Level OC cruise before dive corridor -> target 0.0, silent level tone
            o1 = _orb(pitch=0.0, roll=0.0)
            r1 = mon.update(
                o1, body_name='WISE J004945 2', altitude_m=400_000.0, planet_radius_m=r_m,
                supercruise=True, hud_snap=_hud(cruise_dist='950km'),
                compass_snap=_cmp(in_front=True, el=-20.0), now_mono=0.0,
            )
            _sync(r1, o1, t_ns)
            self.assertEqual(r1.target_pitch_deg, 0.0)
            self.assertTrue(hb.status()['is_level'])
            self.assertEqual(created[0].calls[-1][1], 0.0)

            # 2. Enter dive corridor (exact live WISE J004945 2 numbers: 418.7km, 776km -> 40 deg)
            t_ns += 200_000_000
            o2 = _orb(pitch=0.0, roll=0.0)
            r2 = mon.update(
                o2, body_name='WISE J004945 2', altitude_m=418_689.0, planet_radius_m=r_m,
                supercruise=True, hud_snap=_hud(cruise_dist='776km'),
                compass_snap=_cmp(in_front=True, el=-35.0), now_mono=3.0,
            )
            _sync(r2, o2, t_ns)
            self.assertTrue(any(k == 'planet:glide_window' and '40' in txt for txt, _, k in r2.alerts))
            self.assertEqual(r2.target_pitch_deg, -40.0)
            self.assertIsNone(r2.pitch_band)
            self.assertFalse(hb.status()['is_level'])
            self.assertGreater(created[0].calls[-1][1], 0.1)

            # 3. Pilot pitches down to -40.6 deg, roll -2.68 deg -> chime ONCE + fade to silence!
            t_ns += 200_000_000
            o3 = _orb(pitch=-40.61, roll=-2.68)
            r3 = mon.update(
                o3, body_name='WISE J004945 2', altitude_m=136_786.0, planet_radius_m=r_m,
                supercruise=True, hud_snap=_hud(cruise_dist='200km'),
                compass_snap=_cmp(in_front=True, el=-4.5), now_mono=20.0,
            )
            _sync(r3, o3, t_ns)
            self.assertEqual(r3.target_pitch_deg, -40.0)
            self.assertEqual(hb.status()['chime_count'], 1)
            self.assertTrue(hb.status()['is_level'])
            self.assertEqual(created[0].calls[-1][1], 0.0)

            # 4. Mid-dive & near-DRP where ship_dive_deg > 50 deg: stay latched, silent, NO overhead warning!
            for idx, (alt_m, dist_s, pitch_v, roll_v) in enumerate([
                (89_197.0, '122km', -40.7, -3.0),
                (47_950.0, '62km', -40.83, -3.55),
            ]):
                t_ns += 200_000_000
                o_mid = _orb(pitch=pitch_v, roll=roll_v)
                r_mid = mon.update(
                    o_mid, body_name='WISE J004945 2', altitude_m=alt_m, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist=dist_s),
                    compass_snap=_cmp(in_front=True, el=-10.0), now_mono=26.0 + idx * 9.0,
                )
                _sync(r_mid, o_mid, t_ns)
                self.assertFalse(r_mid.hold_level)
                self.assertEqual(r_mid.target_pitch_deg, -40.0)
                self.assertFalse(any(k == 'planet:overhead' for _, _, k in r_mid.alerts))
                self.assertEqual(hb.status()['chime_count'], 1)
                self.assertEqual(created[0].calls[-1][1], 0.0)

            # 5. Seamless transition into silent Glide safe band (-46..-12)
            t_ns += 200_000_000
            o_gl = _orb(pitch=-40.0, roll=-2.0)
            r_gl = mon.update(
                o_gl, body_name='WISE J004945 2', altitude_m=16_913.0, planet_radius_m=r_m,
                supercruise=False, glide_mode=True, hud_snap=_hud(cruise_dist='24km'),
                compass_snap=_cmp(in_front=True, el=-35.0), now_mono=50.0,
            )
            _sync(r_gl, o_gl, t_ns)
            self.assertEqual(r_gl.pitch_band, GLIDE_SAFE_PITCH_BAND)
            self.assertTrue(hb.status()['is_level'])
            self.assertEqual(hb.status()['chime_count'], 1)
            self.assertEqual(created[0].calls[-1][1], 0.0)

            # 6. Pulling nose back to level (pitch=0) while past 50 deg clears latch and warns overhead!
            mon_lvl = PlanetaryFlightMonitor()
            mon_lvl.update(
                _orb(pitch=-40.0, roll=0.0), body_name='WISE J004945 2',
                altitude_m=418_689.0, planet_radius_m=r_m,
                supercruise=True, hud_snap=_hud(cruise_dist='776km'),
                compass_snap=_cmp(in_front=True, el=-35.0), now_mono=0.0,
            )
            r_abort = mon_lvl.update(
                _orb(pitch=0.0, roll=0.0), body_name='WISE J004945 2',
                altitude_m=47_950.0, planet_radius_m=r_m,
                supercruise=True, hud_snap=_hud(cruise_dist='55km'),
                compass_snap=_cmp(in_front=True, el=-65.0), now_mono=20.0,
            )
            self.assertEqual(r_abort.target_pitch_deg, 0.0)
            self.assertTrue(r_abort.hold_level)
            self.assertTrue(any(k == 'planet:overhead' for _, _, k in r_abort.alerts))
        finally:
            hb.close()

    def test_planetary_body_physics_horizon_arrival_angle_and_nav_speed_fallback_ko_en(self):
        import math
        from elite_access.planetary_body_physics import (
            arrival_angle_deg,
            evaluate_planetary_body_physics,
            horizon_distance_m,
            is_target_beyond_horizon,
        )
        from native.hubs.ship_state.views import ShipBodyPhysicsView, ShipNavTargetView

        r_m = 1_314_723.0
        h_m = 60_000.0
        expected_hor = math.sqrt((r_m + h_m) ** 2 - r_m ** 2)
        self.assertAlmostEqual(horizon_distance_m(r_m, h_m), expected_hor, places=1)
        self.assertEqual(horizon_distance_m(0.0, h_m), 0.0)
        self.assertEqual(horizon_distance_m(r_m, -10.0), 0.0)

        # At exact horizon distance, arrival_angle_deg is ~0 deg; beyond horizon it is negative
        self.assertAlmostEqual(arrival_angle_deg(r_m, h_m, expected_hor), 0.0, delta=0.1)
        self.assertGreater(arrival_angle_deg(r_m, h_m, 100_000.0), 30.0)
        self.assertLess(arrival_angle_deg(r_m, h_m, expected_hor * 1.3), 0.0)
        self.assertTrue(is_target_beyond_horizon(r_m, h_m, expected_hor * 1.1))
        self.assertFalse(is_target_beyond_horizon(r_m, h_m, 100_000.0))

        bp = ShipBodyPhysicsView(
            name='EQ Pegasi B 2',
            distance_m=r_m + 38_000.0,
            radius_m=r_m,
            is_planet=True,
            same_place=True,
            direction_ruf=(0.0, 0.0, 1.0),
        )
        nt_fast = ShipNavTargetView(
            locked_target_id=5,
            target_name='Surface Port',
            distance_m=70_000.0,
            cruise_approach_active=True,
            cruise_dist_m=70_000.0,
            cruise_speed_m_s=5_200.0,  # 5.20 km/s (> 4.695 km/s cap at 38 km)
        )
        assess = evaluate_planetary_body_physics(
            body_physics=bp,
            nav_target=nt_fast,
            altitude_m=38_000.0,
            supercruise=True,
        )
        self.assertAlmostEqual(assess.radius_m or 0.0, r_m, places=1)
        self.assertAlmostEqual(assess.cruise_speed_kms or 0.0, 5.20, places=3)
        self.assertGreater(assess.arrival_deg or 0.0, 25.0)
        self.assertFalse(assess.beyond_horizon)

        for lang, expected_hor_tok, expected_over_tok in (
            ('ko', '수평선 거리', '하강 과속'),
            ('en', 'horizon distance', 'Descent too fast'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                # Seed without speed_text or hud distance; relies on body_physics + nav_target
                r_seed = mon.update(
                    _orb(pitch=0.0),
                    body_name='EQ Pegasi B 2',
                    altitude_m=100_000.0,
                    supercruise=True,
                    hud_snap=_hud(cruise_dist=None, speed=None),
                    compass_snap=_cmp(in_front=True, el=-20.0),
                    body_physics=bp,
                    nav_target=ShipNavTargetView(
                        locked_target_id=5,
                        target_name='Surface Port',
                        cruise_approach_active=True,
                        cruise_dist_m=600_000.0,
                        cruise_speed_m_s=3_000.0,
                    ),
                    now_mono=0.0,
                )
                self.assertIsNotNone(r_seed.horizon_distance_m)
                self.assertIsNotNone(r_seed.arrival_angle_deg)
                self.assertIn(expected_hor_tok, (r_seed.horizon_cue or '').lower())

                # Nose down at 38km with missing hud_snap.speed_text -> nav_target 5.20 km/s triggers drp_overspeed!
                r_fast = mon.update(
                    _orb(pitch=-35.0),
                    body_name='EQ Pegasi B 2',
                    altitude_m=38_000.0,
                    supercruise=True,
                    hud_snap=_hud(cruise_dist=None, speed=None),
                    compass_snap=_cmp(in_front=True, el=-35.0),
                    body_physics=bp,
                    nav_target=nt_fast,
                    now_mono=2.0,
                )
                self.assertTrue(
                    any(k == 'planet:drp_overspeed' and expected_over_tok in txt for txt, _, k in r_fast.alerts),
                    msg=f'Expected drp_overspeed in {r_fast.alerts}',
                )

    def test_committed_large_planet_dive_suppresses_oc_dist_and_glide_prep_and_marks_milestones_ko_en(self):
        from elite_access.planetary_geometry import (
            DIVE_PREP_RESET_SHIP_DEG,
            DIVE_PREP_SHIP_MIN_DEG,
            DIVE_SLOPE_ENTER_MIN_DEG,
            DIVE_SLOPE_HOLD_MAX_DEG,
            compute_planetary_approach_geometry,
        )

        r_m = 2_113_923.0
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                # 1. Seed level in OC before dive corridor, enter corridor, and commit to dive
                mon.update(
                    _orb(pitch=0.0), body_name='WISE J004945 2', altitude_m=420_000.0, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist='950km'),
                    compass_snap=_cmp(in_front=True, el=-20.0), now_mono=0.0,
                )
                r_win = mon.update(
                    _orb(pitch=0.0), body_name='WISE J004945 2', altitude_m=418_689.0, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist='776km'),
                    compass_snap=_cmp(in_front=True, el=-35.0), now_mono=2.0,
                )
                self.assertTrue(any(k == 'planet:glide_window' for _, _, k in r_win.alerts))

                mon.update(
                    _orb(pitch=-40.0), body_name='WISE J004945 2', altitude_m=350_000.0, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist='600km'),
                    compass_snap=_cmp(in_front=True, el=-5.0), now_mono=4.0,
                )
                self.assertTrue(mon._descent_committed)

                # 2. Steepening past DIVE_SLOPE_HOLD_MAX_DEG exits _in_dive_corridor while _descent_committed holds
                geom_steep = compute_planetary_approach_geometry(135_000.0, 165.0, r_m)
                assert geom_steep is not None
                self.assertGreater(geom_steep.ship_dive_deg, DIVE_SLOPE_HOLD_MAX_DEG)
                r_steep = mon.update(
                    _orb(pitch=-40.0), body_name='WISE J004945 2', altitude_m=135_000.0, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist='165km'),
                    compass_snap=_cmp(in_front=True, el=-10.0), now_mono=6.0,
                )
                self.assertFalse(mon._in_dive_corridor)
                self.assertTrue(mon._descent_committed)
                self.assertFalse(r_steep.hold_level)

                # 3. Crossing 150 km and 100 km while committed after ship_dive_deg > DIVE_SLOPE_HOLD_MAX_DEG:
                #    neither planet:oc_dist nor planet:glide_prep may fire
                for t_s, alt_m, dist_s in (
                    (8.0, 115_000.0, '140km'),
                    (10.0, 75_000.0, '92km'),
                ):
                    geom_step = compute_planetary_approach_geometry(alt_m, float(dist_s[:-2]), r_m)
                    assert geom_step is not None
                    self.assertGreater(geom_step.ship_dive_deg, DIVE_SLOPE_HOLD_MAX_DEG)
                    res = mon.update(
                        _orb(pitch=-40.0), body_name='WISE J004945 2', altitude_m=alt_m, planet_radius_m=r_m,
                        supercruise=True, hud_snap=_hud(cruise_dist=dist_s),
                        compass_snap=_cmp(in_front=True, el=-10.0), now_mono=t_s,
                    )
                    self.assertFalse(res.hold_level)
                    self.assertFalse(any(k in ('planet:oc_dist', 'planet:glide_prep', 'planet:overhead') for _, _, k in res.alerts))

                # 4. Even if _dive_prep_announced resets while still committed, re-entering prep slope
                #    must not emit planet:glide_prep while active_dive_guidance is True
                geom_reset = compute_planetary_approach_geometry(32_000.0, 130.0, r_m)
                geom_prep = compute_planetary_approach_geometry(45_000.0, 95.0, r_m)
                assert geom_reset is not None and geom_prep is not None
                self.assertLess(geom_reset.ship_dive_deg, DIVE_PREP_RESET_SHIP_DEG)
                self.assertGreaterEqual(geom_prep.ship_dive_deg, DIVE_PREP_SHIP_MIN_DEG)
                self.assertLess(geom_prep.ship_dive_deg, DIVE_SLOPE_ENTER_MIN_DEG)

                r_reset = mon.update(
                    _orb(pitch=-40.0), body_name='WISE J004945 2', altitude_m=32_000.0, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist='130km'),
                    compass_snap=_cmp(in_front=True, el=-10.0), now_mono=12.0,
                )
                self.assertFalse(any(k in ('planet:oc_dist', 'planet:glide_prep') for _, _, k in r_reset.alerts))
                r_prep_suppressed = mon.update(
                    _orb(pitch=-40.0), body_name='WISE J004945 2', altitude_m=45_000.0, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist='95km'),
                    compass_snap=_cmp(in_front=True, el=-10.0), now_mono=14.0,
                )
                self.assertFalse(any(k in ('planet:oc_dist', 'planet:glide_prep') for _, _, k in r_prep_suppressed.alerts))

                # 5. Passed approach milestones stay marked if the dive aborts and distance re-crosses 150/100 km
                self.assertTrue({400.0, 300.0, 200.0, 150.0, 100.0}.issubset(mon._oc_dist_milestones_hit))
                r_abort_155 = mon.update(
                    _orb(pitch=0.0), body_name='WISE J004945 2', altitude_m=75_000.0, planet_radius_m=r_m,
                    supercruise=True, hud_snap=_hud(cruise_dist='155km'),
                    compass_snap=_cmp(in_front=True, el=-20.0), now_mono=16.0,
                )
                self.assertFalse(mon._descent_committed)
                self.assertTrue(r_abort_155.hold_level)

                for t_s, dist_s in ((18.0, '145km'), (20.0, '105km'), (22.0, '95km')):
                    r_recross = mon.update(
                        _orb(pitch=0.0), body_name='WISE J004945 2', altitude_m=75_000.0, planet_radius_m=r_m,
                        supercruise=True, hud_snap=_hud(cruise_dist=dist_s),
                        compass_snap=_cmp(in_front=True, el=-20.0), now_mono=t_s,
                    )
                    self.assertFalse(
                        any(k == 'planet:oc_dist' for _, _, k in r_recross.alerts),
                        msg=f'Unexpected planet:oc_dist replay at {dist_s} after dive abort: {r_recross.alerts}',
                    )

    def test_bare_moon_body_target_free_descent_guidance_and_glide_completion_ko_en(self):
        from elite_access.planetary_monitor import FREE_DESCENT_PITCH_BAND, FREE_DESCENT_TARGET_PITCH_DEG

        r_m = 838_240.0625
        for lang, ready_tok, glide_ahead_tok, done_tok, dock_tok in (
            ('ko', '자유 지표 하강 가능', '곧 글라이드 진입', '착륙 장치를 전개', '도킹'),
            ('en', 'Ready for surface descent', 'glide entry ahead', 'deploy landing gear', 'docking'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                # 1. Seed outside OC band (450 km) targeting moon body itself (center dist 1.29 Mm)
                r0 = mon.update(
                    _orb(pitch=0.0, gravity_g=0.05), body_name='21 Eridani ABCD 4 a',
                    altitude_m=450_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=_hud(name='21 Eridani ABCD 4 a', cruise_name='21 Eridani ABCD 4 a', cruise_dist='1.29Mm'),
                    compass_snap=_cmp(in_front=True, el=-35.0), now_mono=0.0,
                )
                self.assertFalse(r0.hold_level)
                self.assertEqual(r0.target_pitch_deg, 0.0)

                # 2. Enter OC band (220 km <= 0.28 * 838.24 km = 234.7 km) -> free_descent_ready & pitch band!
                r_enter = mon.update(
                    _orb(pitch=-5.0, gravity_g=0.07), body_name='21 Eridani ABCD 4 a',
                    altitude_m=220_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=_hud(name='21 Eridani ABCD 4 a', cruise_name='21 Eridani ABCD 4 a', cruise_dist='1.06Mm'),
                    compass_snap=_cmp(in_front=True, el=-40.0), now_mono=1.0,
                )
                self.assertFalse(r_enter.hold_level)
                self.assertEqual(r_enter.target_pitch_deg, FREE_DESCENT_TARGET_PITCH_DEG)
                self.assertEqual(r_enter.pitch_band, FREE_DESCENT_PITCH_BAND)
                ready_alerts = [txt for txt, _, k in r_enter.alerts if k == 'planet:free_descent_ready']
                self.assertEqual(len(ready_alerts), 1, r_enter.alerts)
                self.assertIn(ready_tok, ready_alerts[0])
                self.assertFalse(any(k in ('planet:target_occluded', 'planet:overhead') for _, _, k in r_enter.alerts))

                # 3. Descend through 200 -> 150 -> 100 -> 60 km (including 50 ms tick at 60 km)
                seen_oc_alt = []
                for ts, alt_m, d_str in (
                    (2.0, 198_000.0, '1.04Mm'),
                    (4.0, 149_000.0, '987km'),
                    (6.0, 99_000.0, '937km'),
                    (8.0, 60_500.0, '899km'),
                    (8.05, 59_500.0, '898km'),
                ):
                    rs = mon.update(
                        _orb(pitch=-35.0, gravity_g=0.08), body_name='21 Eridani ABCD 4 a',
                        altitude_m=alt_m, planet_radius_m=r_m, supercruise=True,
                        hud_snap=_hud(name='21 Eridani ABCD 4 a', cruise_name='21 Eridani ABCD 4 a', cruise_dist=d_str),
                        compass_snap=_cmp(in_front=True, el=-40.0), now_mono=ts,
                    )
                    self.assertFalse(rs.hold_level)
                    self.assertFalse(any(k in ('planet:target_occluded', 'planet:overhead', 'planet:climb_hold') for _, _, k in rs.alerts))
                    seen_oc_alt.extend(txt for txt, _, k in rs.alerts if k == 'planet:oc_alt')
                self.assertEqual(len(seen_oc_alt), 4, seen_oc_alt)
                self.assertIn(glide_ahead_tok, seen_oc_alt[-1])

                # 4. Descending through 33 km at -35 deg must NOT emit climb_hold!
                r_33 = mon.update(
                    _orb(pitch=-35.0, gravity_g=0.09), body_name='21 Eridani ABCD 4 a',
                    altitude_m=33_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=_hud(name='21 Eridani ABCD 4 a', cruise_name='21 Eridani ABCD 4 a', cruise_dist='871km'),
                    compass_snap=_cmp(in_front=True, el=-45.0), now_mono=10.0,
                )
                self.assertFalse(any(k == 'planet:climb_hold' for _, _, k in r_33.alerts))

                # 5. Glide completion at 3 km with center dist 841 km -> free-surface completion (NO 841 / docking / early_end)
                mon.update(
                    _orb(pitch=-35.0, gravity_g=0.10), body_name='21 Eridani ABCD 4 a',
                    altitude_m=15_000.0, planet_radius_m=r_m, supercruise=False, glide_mode=True,
                    hud_snap=_hud(name='21 Eridani ABCD 4 a', dist='853km'), now_mono=15.0,
                )
                r_done = mon.update(
                    _orb(pitch=-15.0, gravity_g=0.10), body_name='21 Eridani ABCD 4 a',
                    altitude_m=3_000.0, planet_radius_m=r_m, supercruise=False, glide_mode=False,
                    hud_snap=_hud(name='21 Eridani ABCD 4 a', dist='841km'), now_mono=20.0,
                )
                self.assertFalse(any(k == 'planet:glide_early_end' for _, _, k in r_done.alerts))
                done_alerts = [txt for txt, _, k in r_done.alerts if k == 'planet:glide_complete']
                self.assertEqual(len(done_alerts), 1, r_done.alerts)
                self.assertIn(done_tok, done_alerts[0])
                self.assertNotIn(dock_tok, done_alerts[0].casefold())
                self.assertNotIn('841', done_alerts[0])

                # 6. Pulling nose up >= +15 deg clears free_surface_descent, and exiting/re-entering OC re-arms it.
                r_up = mon.update(
                    _orb(pitch=20.0, gravity_g=0.07), body_name='21 Eridani ABCD 4 a',
                    altitude_m=180_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=_hud(name='21 Eridani ABCD 4 a', cruise_name='21 Eridani ABCD 4 a', cruise_dist='1.02Mm'),
                    now_mono=25.0,
                )
                self.assertEqual(r_up.target_pitch_deg, 0.0)
                self.assertIsNone(r_up.pitch_band)
                mon.update(
                    _orb(pitch=25.0, gravity_g=0.05), body_name='21 Eridani ABCD 4 a',
                    altitude_m=300_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=_hud(name='21 Eridani ABCD 4 a', cruise_name='21 Eridani ABCD 4 a', cruise_dist='1.14Mm'),
                    now_mono=27.0,
                )
                r_re = mon.update(
                    _orb(pitch=-10.0, gravity_g=0.07), body_name='21 Eridani ABCD 4 a',
                    altitude_m=210_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=_hud(name='21 Eridani ABCD 4 a', cruise_name='21 Eridani ABCD 4 a', cruise_dist='1.05Mm'),
                    now_mono=30.0,
                )
                self.assertTrue(any(k == 'planet:free_descent_ready' for _, _, k in r_re.alerts))

                # 7. Untargeted free descent behaves identically.
                m_un = PlanetaryFlightMonitor()
                m_un.update(
                    _orb(pitch=0.0, gravity_g=0.05), body_name='21 Eridani ABCD 4 a',
                    altitude_m=400_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=None, destination_name=None, now_mono=0.0,
                )
                r_un = m_un.update(
                    _orb(pitch=-5.0, gravity_g=0.07), body_name='21 Eridani ABCD 4 a',
                    altitude_m=200_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=None, destination_name=None, now_mono=2.0,
                )
                self.assertTrue(any(k == 'planet:free_descent_ready' for _, _, k in r_un.alerts))
                self.assertEqual(r_un.pitch_band, FREE_DESCENT_PITCH_BAND)

                # 8. Settlement target keeps POI mode even across a 1-frame hud_snap=None dropout.
                m_poi = PlanetaryFlightMonitor()
                m_poi.update(
                    _orb(pitch=0.0, gravity_g=0.07), body_name='21 Eridani ABCD 4 a',
                    altitude_m=400_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=_hud(cruise_name='Garay Terminal', cruise_dist='1.20Mm'),
                    destination_name='Garay Terminal', now_mono=0.0,
                )
                r_drop = m_poi.update(
                    _orb(pitch=-5.0, gravity_g=0.07), body_name='21 Eridani ABCD 4 a',
                    altitude_m=200_000.0, planet_radius_m=r_m, supercruise=True,
                    hud_snap=None, destination_name='Garay Terminal', now_mono=1.0,
                )
                self.assertFalse(any(k == 'planet:free_descent_ready' for _, _, k in r_drop.alerts))
                self.assertIsNone(r_drop.pitch_band)

    def test_body_physics_suppresses_horizon_occlusion_for_body_self_nav_target_ko_en(self):
        from elite_access.planetary_body_physics import (
            evaluate_planetary_body_physics,
            format_horizon_coaching_cue,
        )
        from native.hubs.ship_state.views import ShipBodyPhysicsView, ShipNavTargetView

        r_m = 838_240.0625
        h_m = 130_000.0
        bp = ShipBodyPhysicsView(
            name='21 Eridani ABCD 4 a',
            distance_m=r_m + h_m,
            radius_m=r_m,
            is_planet=True,
            same_place=True,
            direction_ruf=(0.0, 0.0, 1.0),
        )
        nt_self = ShipNavTargetView(
            locked_target_id=28,
            target_name='21 Eridani ABCD 4 a',
            distance_m=967_000.0,
            cruise_approach_active=True,
            cruise_dist_m=967_000.0,
            cruise_speed_m_s=12_200.0,
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                assess = evaluate_planetary_body_physics(
                    body_physics=bp,
                    nav_target=nt_self,
                    altitude_m=h_m,
                    supercruise=True,
                )
                self.assertIsNone(assess.distance_m)
                self.assertIsNone(assess.arrival_deg)
                self.assertFalse(assess.beyond_horizon)
                self.assertIsNone(format_horizon_coaching_cue(assess, lang=lang))
                self.assertAlmostEqual(assess.radius_m or 0.0, r_m, places=1)
                self.assertAlmostEqual(assess.height_m or 0.0, h_m, places=1)
                self.assertGreater(assess.horizon_m or 0.0, 400_000.0)
                self.assertAlmostEqual(assess.cruise_speed_kms or 0.0, 12.2, places=3)

    def test_fast_attitude_preserves_landing_guide_and_prevents_unsuitable_terrain_spam_ko_en(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                mon.update(
                    _orb(pitch=0.0, roll=0.0, lg_shown=False),
                    body_name='21 Eridani ABCD 4 a', altitude_m=45.0,
                    planet_radius_m=839_523.0, landing_gear=True, now_mono=0.0,
                )
                r_first = mon.update(
                    _orb(pitch=0.0, roll=0.0, lg_shown=True, lg_state=3, suitable=False, landing_feedback='Unsuitable Terrain'),
                    body_name='21 Eridani ABCD 4 a', altitude_m=30.0,
                    planet_radius_m=839_523.0, landing_gear=True, now_mono=1.0,
                )
                self.assertEqual([t for t, _, k in r_first.alerts if k == 'planet:landing_guide'], ['Unsuitable Terrain'])

                # Interleave 0.1s fast_attitude=True frames between 1.5s full snapshots for 6 seconds.
                spam_alerts: list[str] = []
                chimes = 0
                for step in range(1, 61):
                    t_s = 1.0 + step * 0.1
                    is_full = (step % 15 == 0)
                    snap = (
                        _orb(pitch=0.0, roll=0.0, lg_shown=True, lg_state=3, suitable=False, landing_feedback='Unsuitable Terrain')
                        if is_full
                        else _orb(pitch=0.0, roll=0.0, lg_shown=False, lg_state=0, suitable=False, fast_attitude=True)
                    )
                    res = mon.update(
                        snap, body_name='21 Eridani ABCD 4 a', altitude_m=25.0,
                        planet_radius_m=839_523.0, landing_gear=True, now_mono=t_s,
                    )
                    spam_alerts.extend(t for t, _, k in res.alerts if k == 'planet:landing_guide')
                    if res.terrain_ready_chime:
                        chimes += 1
                self.assertEqual(spam_alerts, [])
                self.assertEqual(chimes, 0)

                # Suitable terrain chime must NOT re-trigger across fast_attitude frames either.
                r_suit = mon.update(
                    _orb(pitch=0.0, roll=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True, landing_feedback='ALIGN WITH SURFACE'),
                    body_name='21 Eridani ABCD 4 a', altitude_m=20.0,
                    planet_radius_m=839_523.0, landing_gear=True, now_mono=8.0,
                )
                self.assertTrue(r_suit.terrain_ready_chime)
                for step in range(1, 20):
                    t_s = 8.0 + step * 0.1
                    snap = (
                        _orb(pitch=0.0, roll=0.0, lg_shown=True, lg_state=1, suitable=True, locked=True, landing_feedback='ALIGN WITH SURFACE')
                        if step % 15 == 0
                        else _orb(pitch=0.0, roll=0.0, lg_shown=False, fast_attitude=True)
                    )
                    res = mon.update(
                        snap, body_name='21 Eridani ABCD 4 a', altitude_m=18.0,
                        planet_radius_m=839_523.0, landing_gear=True, now_mono=t_s,
                    )
                    self.assertFalse(res.terrain_ready_chime)
                    self.assertFalse(any(k == 'planet:landing_guide' for _, _, k in res.alerts))

    def test_unsuitable_terrain_tilted_emits_level_hint_once_ko_en(self):
        for lang, hint_txt in (
            ('ko', '착륙 전 기체 수평을 먼저 맞추세요'),
            ('en', 'Level ship pitch and roll before landing'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = PlanetaryFlightMonitor()
                mon.update(_orb(pitch=0.0, roll=0.0, lg_shown=False), body_name='Moon A', altitude_m=40.0, planet_radius_m=500_000.0, landing_gear=True, now_mono=0.0)
                r_tilt = mon.update(
                    _orb(pitch=33.0, roll=0.0, lg_shown=True, lg_state=3, suitable=False, landing_feedback='Unsuitable Terrain'),
                    body_name='Moon A', altitude_m=15.0, planet_radius_m=500_000.0, landing_gear=True, now_mono=1.0,
                )
                self.assertEqual([t for t, _, k in r_tilt.alerts if k == 'planet:landing_guide'], ['Unsuitable Terrain'])
                self.assertEqual([t for t, _, k in r_tilt.alerts if k == 'planet:landing_level_hint'], [hint_txt])

                # Debounced within 12s
                r_tilt2 = mon.update(
                    _orb(pitch=30.0, roll=0.0, lg_shown=True, lg_state=3, suitable=False, landing_feedback='Unsuitable Terrain'),
                    body_name='Moon A', altitude_m=14.0, planet_radius_m=500_000.0, landing_gear=True, now_mono=5.0,
                )
                self.assertFalse(any(k == 'planet:landing_level_hint' for _, _, k in r_tilt2.alerts))

                # Level ship does NOT emit level hint
                mon_lvl = PlanetaryFlightMonitor()
                mon_lvl.update(_orb(pitch=0.0, roll=0.0, lg_shown=False), body_name='Moon A', altitude_m=40.0, planet_radius_m=500_000.0, landing_gear=True, now_mono=0.0)
                r_lvl = mon_lvl.update(
                    _orb(pitch=2.0, roll=-1.0, lg_shown=True, lg_state=3, suitable=False, landing_feedback='Unsuitable Terrain'),
                    body_name='Moon A', altitude_m=15.0, planet_radius_m=500_000.0, landing_gear=True, now_mono=1.0,
                )
                self.assertFalse(any(k == 'planet:landing_level_hint' for _, _, k in r_lvl.alerts))

    def test_physical_sink_rate_and_ttc_pull_up_with_pitch_aware_advice_ko_en(self):
        bindings_custom = {
            'confirmed': True,
            'actions_by_context': {
                'ship': {
                    'SetSpeedZero': [{'device': 'Keyboard', 'key': 'Key_Z'}],
                    'UpThrustButton': [{'device': 'Keyboard', 'key': 'Key_T'}],
                },
            },
        }
        for lang, up_tok, stop_tok, default_up_tok, default_stop_tok in (
            ('ko', 'T 키로 수직 상승 감속하세요', 'Z 키로 감속하고 기수를 올리세요', 'R 키로 수직 상승 감속하세요', 'X 키로 감속하고 기수를 올리세요'),
            ('en', 'hold T for upward vertical thrusters', 'press Z to slow down and pull up', 'hold R for upward vertical thrusters', 'press X to slow down and pull up'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Flat high-speed vertical sink (pitch=+3, ~90 m/s down, rod_danger=False, fast_attitude=True)
                mon_flat = PlanetaryFlightMonitor()
                mon_flat.update(
                    _orb(pitch=3.0, fast_attitude=True), body_name='21 Eridani ABCD 4 a',
                    altitude_m=600.0, planet_radius_m=839_523.0, landing_gear=True,
                    hud_snap=_hud(speed='95'), now_mono=0.0,
                )
                r_flat_1 = mon_flat.update(
                    _orb(pitch=3.0, fast_attitude=True), body_name='21 Eridani ABCD 4 a',
                    altitude_m=510.0, planet_radius_m=839_523.0, landing_gear=True,
                    hud_snap=_hud(speed='95'), now_mono=1.0,
                )
                rod_flat = [(t, p) for t, p, k in r_flat_1.alerts if k == 'planet:rate_of_descent']
                self.assertEqual(len(rod_flat), 1)
                self.assertEqual(rod_flat[0][1], CRITICAL)
                self.assertIn(default_up_tok, rod_flat[0][0])
                # Debounced within 4.5s on next rapid sink tick
                r_flat_2 = mon_flat.update(
                    _orb(pitch=3.0, fast_attitude=True), body_name='21 Eridani ABCD 4 a',
                    altitude_m=420.0, planet_radius_m=839_523.0, landing_gear=True,
                    hud_snap=_hud(speed='95'), now_mono=2.0,
                )
                self.assertFalse(any(k == 'planet:rate_of_descent' for _, _, k in r_flat_2.alerts))

                # Custom UpThrustButton binding honored on flat vertical sink
                mon_flat_b = PlanetaryFlightMonitor()
                mon_flat_b.update(_orb(pitch=3.0, fast_attitude=True), body_name='Moon B', altitude_m=600.0, planet_radius_m=800_000.0, hud_snap=_hud(speed='95'), now_mono=0.0, bindings=bindings_custom)
                r_flat_b = mon_flat_b.update(_orb(pitch=3.0, fast_attitude=True), body_name='Moon B', altitude_m=510.0, planet_radius_m=800_000.0, hud_snap=_hud(speed='95'), now_mono=1.0, bindings=bindings_custom)
                self.assertTrue(any(k == 'planet:rate_of_descent' and up_tok in t for t, _, k in r_flat_b.alerts))

                # Gentle 12 m/s descent does NOT trigger physical rate_of_descent
                mon_gentle = PlanetaryFlightMonitor()
                mon_gentle.update(_orb(pitch=2.0, fast_attitude=True), body_name='Moon B', altitude_m=400.0, planet_radius_m=800_000.0, hud_snap=_hud(speed='15'), now_mono=0.0)
                r_gentle = mon_gentle.update(_orb(pitch=2.0, fast_attitude=True), body_name='Moon B', altitude_m=388.0, planet_radius_m=800_000.0, hud_snap=_hud(speed='15'), now_mono=1.0)
                self.assertFalse(any(k == 'planet:rate_of_descent' for _, _, k in r_gentle.alerts))

                # 2. Steep high-speed nose-down dive (pitch=-60, speed=233 m/s, alt=1180m) -> early TTC pull_up with X + pull up
                mon_dive = PlanetaryFlightMonitor()
                mon_dive.update(_orb(pitch=-55.0), body_name='21 Eridani ABCD 4 a', altitude_m=1500.0, planet_radius_m=839_523.0, hud_snap=_hud(speed='233', throttle_desired=0.79), now_mono=0.0)
                r_dive = mon_dive.update(_orb(pitch=-60.0), body_name='21 Eridani ABCD 4 a', altitude_m=1180.0, planet_radius_m=839_523.0, hud_snap=_hud(speed='233', throttle_desired=0.79), now_mono=1.5)
                pu_dive = [(t, p) for t, p, k in r_dive.alerts if k == 'planet:pull_up']
                self.assertEqual(len(pu_dive), 1)
                self.assertEqual(pu_dive[0][1], CRITICAL)
                self.assertIn(default_stop_tok, pu_dive[0][0])
                # Must NOT emit duplicate rate_of_descent on the same tick as pull_up
                self.assertFalse(any(k == 'planet:rate_of_descent' for _, _, k in r_dive.alerts))

                # 3. rate_of_descent at steep nose-down (pitch=-75) advises X/SetSpeedZero + pull up, NOT R
                mon_rod_steep = PlanetaryFlightMonitor()
                mon_rod_steep.update(
                    _orb(pitch=-75.0, rod_shown=True, rod_danger=True), body_name='Moon B',
                    altitude_m=1800.0, planet_radius_m=800_000.0, hud_snap=_hud(speed='200', throttle_desired=0.7),
                    now_mono=0.0, bindings=bindings_custom,
                )
                r_rod_steep = mon_rod_steep.update(
                    _orb(pitch=-75.0, rod_shown=True, rod_danger=True), body_name='Moon B',
                    altitude_m=1600.0, planet_radius_m=800_000.0, hud_snap=_hud(speed='200', throttle_desired=0.7),
                    now_mono=1.0, bindings=bindings_custom,
                )
                rod_steep = [t for t, _, k in r_rod_steep.alerts if k == 'planet:rate_of_descent']
                self.assertEqual(len(rod_steep), 1)
                self.assertIn(stop_tok, rod_steep[0])
                self.assertNotIn(up_tok, rod_steep[0])

    def test_gas_giant_altitude_zero_suppresses_false_landing_gear_warning_ko_en(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # Gas giant exclusion-zone drop: orbital_snap=None, planet_radius_m=None, altitude_m=0.0
                mon_gg = PlanetaryFlightMonitor()
                mon_gg.update(None, body_name='21 Eridani ABCD 4', altitude_m=0.0, planet_radius_m=None, landing_gear=False, now_mono=0.0)
                r_gg = mon_gg.update(None, body_name='21 Eridani ABCD 4', altitude_m=0.0, planet_radius_m=None, landing_gear=False, now_mono=5.0)
                self.assertFalse(any(k == 'planet:landing_gear' for _, _, k in r_gg.alerts))

                # Real landable moon with valid planet_radius_m descending 80m -> 45m still warns
                mon_moon = PlanetaryFlightMonitor()
                mon_moon.update(None, body_name='21 Eridani ABCD 4 a', altitude_m=80.0, planet_radius_m=839_523.0, landing_gear=False, now_mono=0.0)
                r_moon = mon_moon.update(None, body_name='21 Eridani ABCD 4 a', altitude_m=45.0, planet_radius_m=839_523.0, landing_gear=False, now_mono=5.0)
                self.assertTrue(any(k == 'planet:landing_gear' for _, _, k in r_moon.alerts))

    def test_is_body_self_target_helper(self):
        from elite_access.planetary_monitor import is_body_self_target
        from native.core.location_types import (
            LT_TYPE_LANDABLE_PLANET,
            LT_TYPE_PLANET,
            LT_TYPE_SURFACE_PORT,
            LT_TYPE_SURFACE_SETTLEMENT,
        )

        self.assertTrue(is_body_self_target(body_name='21 Eridani ABCD 4 a', destination_name='21 Eridani ABCD 4 a'))
        self.assertTrue(is_body_self_target(body_name='Dromi 3 a', hud_target_name='  dromi 3 a  '))
        # Live landable moons report LT_TYPE_LANDABLE_PLANET (2) and MUST be treated as body-self.
        self.assertTrue(is_body_self_target(
            body_name='21 Eridani ABCD 2 a',
            destination_name='21 Eridani ABCD 2 a',
            nav_target=SimpleNamespace(target_type_code=LT_TYPE_LANDABLE_PLANET, target_type_name='planet', target_name='21 Eridani ABCD 2 a'),
            approach_body_id=14,
            dest_body_id=14,
        ))
        self.assertTrue(is_body_self_target(
            body_name='21 Eridani ABCD 2 a',
            nav_target=SimpleNamespace(target_type_code=LT_TYPE_LANDABLE_PLANET, target_type_name='planet', target_name=''),
            approach_body_id=14,
            dest_body_id=14,
        ))
        self.assertFalse(is_body_self_target(
            body_name='Dromi 3 a',
            destination_name='Farseer Inc',
            nav_target=SimpleNamespace(target_type_code=LT_TYPE_SURFACE_SETTLEMENT, target_type_name='surface_settlement', target_name='Farseer Inc'),
        ))
        self.assertFalse(is_body_self_target(
            body_name='Dromi 3 a',
            destination_name='Dromi 3 a',
            nav_target=SimpleNamespace(target_type_code=LT_TYPE_SURFACE_SETTLEMENT, target_type_name='surface_settlement', target_name='Dromi 3 a'),
        ))
        self.assertFalse(is_body_self_target(
            body_name='Dromi 3 a',
            destination_name='Surface Port',
            nav_target=SimpleNamespace(target_type_code=LT_TYPE_SURFACE_PORT, target_type_name='surface_port', target_name='Surface Port'),
        ))
        self.assertFalse(is_body_self_target(body_name='Dromi 3 a', destination_name='Mawson Dock'))
        self.assertTrue(is_body_self_target(
            body_name='Dromi 3 a',
            nav_target=SimpleNamespace(target_type_code=LT_TYPE_PLANET, target_type_name='planet', target_name=''),
            approach_body_id=5,
            dest_body_id=5,
        ))


if __name__ == '__main__':
    unittest.main()
