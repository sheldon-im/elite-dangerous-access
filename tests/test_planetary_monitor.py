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
    landing_feedback: str | None = None,
    rod_shown: bool = False,
    rod_danger: bool = False,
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
        landing_feedback=landing_feedback,
        rate_of_descent_shown=rod_shown,
        rate_of_descent_danger=rod_danger,
    )


def _hud(*, dist: str | None = None, cruise_dist: str | None = None, speed: str | None = None):
    return SimpleNamespace(
        target_distance=dist,
        cruise_distance=cruise_dist,
        speed_text=speed,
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


if __name__ == '__main__':
    unittest.main()
