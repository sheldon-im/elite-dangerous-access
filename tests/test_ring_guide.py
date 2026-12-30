"""Offline KO/EN unit tests for RingGuide 3D guidance, RUF safety, speech throttling, and router precedence."""
from __future__ import annotations

import math
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.celestial_safety import (
    CelestialSafetyArbiter,
    CelestialSituationBuilder,
    GuardConfig,
    SafetySituationInput,
    SafetyTier,
)
from elite_access.enhanced_beacon.ring_guide import (
    CLEAR_FOR_S,
    INSIDE_M,
    PLANET_CLOSEST_PASS_RATIO,
    RingGuide,
    RingObstacle,
)
from elite_access.enhanced_beacon.ring_speech import (
    RingSpeechMonitor,
    format_ring_guidance_text,
)
from elite_access.enhanced_beacon.router import EnhancedBeaconRouter
from elite_access.i18n import use_language
from native.core.location_types import LT_TYPE_CORIOLIS_STARPORT, LT_TYPE_RES_SITE
from native.hubs.ship_state.bridges.radar_models import RadarSnapshot, RadarSphere
from native.hubs.ship_state.views import NearbyBodyView, NearbyRingView, ShipBodyPhysicsView, ShipNavTargetView

_SYS_A = 0x14E25FFE4B78


def _norm3(v: tuple[float, float, float]) -> tuple[float, float, float]:
    m = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return (v[0] / m, v[1] / m, v[2] / m)


def _mk_compass(rx: float, uy: float, fz: float, *, active: bool = True):
    u = _norm3((rx, uy, fz))
    # CompassSnapshot.vector is Synthizer (Right, Forward, Up)
    return type('FakeCompass', (), {
        'active': active,
        'source': 'compass',
        'target_name': 'Ring Dest',
        'vector': (u[0], u[2], u[1]),
    })()


def _mk_ring_view(
    *,
    ring_id: int = 4,
    parent_body_id: int = 3,
    name: str = 'Dromi 1 A Ring',
    inner_m: float = 8_000_000.0,
    outer_m: float = 20_000_000.0,
    normal_ruf: tuple[float, float, float] = (0.0, 1.0, 0.0),
    axis_ruf: tuple[float, float, float] = (1.0, 0.0, 0.0),
    center_distance_m: float = 25_000_000.0,
    center_dir_ruf: tuple[float, float, float] = (0.0, 0.0, 1.0),
) -> NearbyRingView:
    return NearbyRingView(
        ring_id=ring_id,
        parent_body_id=parent_body_id,
        name=name,
        inner_m=inner_m,
        outer_m=outer_m,
        normal_ruf=_norm3(normal_ruf),
        axis_ruf=_norm3(axis_ruf),
        center_distance_m=center_distance_m,
        center_dir_ruf=_norm3(center_dir_ruf),
    )


class RingGuideGeometryTests(unittest.TestCase):
    def test_ring_obstacle_validates_and_orthonormalizes_ruf(self) -> None:
        rv = _mk_ring_view(normal_ruf=(0.0, 1.0, 0.0), axis_ruf=(1.0, 0.02, 0.0))
        obs = RingObstacle.from_nearby_ring(rv)
        self.assertIsNotNone(obs)
        assert obs is not None
        dot_na = sum(a * b for a, b in zip(obs.normal_ruf, obs.axis_ruf))
        self.assertAlmostEqual(dot_na, 0.0, places=6)

        bad = _mk_ring_view(inner_m=20_000_000.0, outer_m=8_000_000.0)
        self.assertIsNone(RingObstacle.from_nearby_ring(bad))
        bad_nan = _mk_ring_view(normal_ruf=(float('nan'), 1.0, 0.0))
        self.assertIsNone(RingObstacle.from_nearby_ring(bad_nan))

    def test_blocks_around_away_clear_and_parent_ball_clearance_in_ruf(self) -> None:
        # Planet at +Forward (0, 0, 1), distance 18 Mm, radius 5 Mm -> ball = 6 Mm.
        # Ring lies tilted so ship is slightly above ring plane (normal=(0, 0.707, 0.707) -> ship height > 0)
        # and target on the other side of the ring at 35 Mm.
        ring_v = _mk_ring_view(
            inner_m=8_000_000.0,
            outer_m=20_000_000.0,
            normal_ruf=(0.0, 0.70710678, 0.70710678),
            axis_ruf=(1.0, 0.0, 0.0),
            center_distance_m=18_000_000.0,
            center_dir_ruf=(0.0, 0.0, 1.0),
        )
        obs = RingObstacle.from_nearby_ring(ring_v)
        assert obs is not None

        down_ruf = (0.0, 0.0, 1.0)
        target_ruf = _norm3((0.0, -0.35, 0.94))  # crosses ring plane on far side
        self.assertIsNotNone(RingGuide.blocks((obs,), down_ruf, 18_000_000.0, target_ruf, 35_000_000.0))

        # Target through inner hole (centre 18 Mm, planet radius 3 Mm, inner 8 Mm, target just beside planet at 4 Mm offset)
        ring_wide_hole = RingObstacle.from_nearby_ring(_mk_ring_view(
            inner_m=12_000_000.0,
            outer_m=22_000_000.0,
            normal_ruf=(0.0, 0.0, 1.0),  # face-on ring
            axis_ruf=(1.0, 0.0, 0.0),
            center_distance_m=18_000_000.0,
            center_dir_ruf=(0.0, 0.0, 1.0),
        ))
        assert ring_wide_hole is not None
        hole_target = _norm3((0.25, 0.0, 0.968))  # 18*tan(14.5 deg) ~ 4.65 Mm < 12 Mm inner
        self.assertIsNone(RingGuide.blocks((ring_wide_hole,), down_ruf, 18_000_000.0, hole_target, 30_000_000.0))

        # Around detour in RUF: deflects vertically/around while staying clear of parent ball
        guide = RingGuide()
        step1 = guide.step((obs,), 5_000_000.0, PLANET_CLOSEST_PASS_RATIO, down_ruf, 18_000_000.0, target_ruf, 35_000_000.0, 1.0)
        self.assertEqual(step1.stage, 'around')
        self.assertTrue(step1.off_compass)
        self.assertTrue(step1.detour_entered)
        # Guided vector must NOT pass inside parent planet closest_pass ball (6 Mm)
        self.assertFalse(RingGuide.hidden(PLANET_CLOSEST_PASS_RATIO * 5_000_000.0, down_ruf, 18_000_000.0, step1.vector_ruf, 20_000_000.0))
        # Check RUF -> compass_vector mapping preserves Right=0, Up=vector_ruf[1], Forward=vector_ruf[2]
        self.assertEqual(step1.compass_vector, (step1.vector_ruf[0], step1.vector_ruf[2], step1.vector_ruf[1]))

        # Too close to parent planet (centre_m < 1.05 * ball = 6.3 Mm) -> 'away'
        guide_away = RingGuide()
        step_away = guide_away.step((obs,), 5_000_000.0, PLANET_CLOSEST_PASS_RATIO, down_ruf, 6_000_000.0, target_ruf, 35_000_000.0, 1.0)
        self.assertEqual(step_away.stage, 'away')
        self.assertTrue(step_away.off_compass)

        # Once clear for >= CLEAR_FOR_S (1.0s), returns 'direct' with path_just_cleared=True
        clear_target = _norm3((0.0, 0.70710678, -0.70710678))  # parallel to ring plane, away from ball & ring
        step_hold = guide.step((obs,), 5_000_000.0, PLANET_CLOSEST_PASS_RATIO, down_ruf, 18_000_000.0, clear_target, 35_000_000.0, 2.0)
        self.assertTrue(step_hold.off_compass)
        step_clear = guide.step((obs,), 5_000_000.0, PLANET_CLOSEST_PASS_RATIO, down_ruf, 18_000_000.0, clear_target, 35_000_000.0, 2.0 + CLEAR_FOR_S + 0.1)
        self.assertEqual(step_clear.stage, 'direct')
        self.assertFalse(step_clear.off_compass)
        self.assertTrue(step_clear.path_just_cleared)

    def test_slanted_in_ring_res_approach_and_inside_slab_freedom(self) -> None:
        # Equatorial ring in RUF: normal=(0, 1, 0), axis=(1, 0, 0). Planet center at (0, -y, z).
        obs = RingObstacle.from_nearby_ring(_mk_ring_view(
            inner_m=6_000_000.0,
            outer_m=18_000_000.0,
            normal_ruf=(0.0, 1.0, 0.0),
            axis_ruf=(1.0, 0.0, 0.0),
            center_distance_m=14_000_000.0,
        ))
        assert obs is not None

        # 1. Ship 94 km above ring, RES site 1.2 Mm away in ring (4.5 deg slant >= 1 deg) -> 'direct'!
        # Planet center is at (0, -94km, +12Mm); target in ring is at (0, -94km, +1.2Mm) from ship
        centre_1 = math.hypot(94_000.0, 12_000_000.0)
        down_1 = _norm3((0.0, -94_000.0, 12_000_000.0))
        target_1 = _norm3((0.0, -94_000.0, 1_200_000.0))
        guide_slant_ok = RingGuide()
        s_ok = guide_slant_ok.step((obs,), 4_000_000.0, PLANET_CLOSEST_PASS_RATIO, down_1, centre_1, target_1, 1_200_000.0, 1.0)
        self.assertEqual(s_ok.stage, 'direct')

        # 2. Ship far away at shallow angle (20 km above ring, RES 5 Mm ahead -> 0.23 deg < 1.0 deg slant) -> 'around' climb!
        centre_2 = math.hypot(20_000.0, 15_000_000.0)
        down_2 = _norm3((0.0, -20_000.0, 15_000_000.0))
        target_2 = _norm3((0.0, -20_000.0, 5_000_000.0))
        guide_shallow = RingGuide()
        s_climb = guide_shallow.step((obs,), 4_000_000.0, PLANET_CLOSEST_PASS_RATIO, down_2, centre_2, target_2, 5_000_000.0, 1.0)
        self.assertEqual(s_climb.stage, 'around')
        self.assertTrue(s_climb.slant_approach)
        self.assertGreater(abs(s_climb.vector_ruf[1]), 0.05)  # pitches above/below ring plane in RUF +Y!

        # 3. Ship inside ring midplane (5 km <= INSIDE_M=15 km) -> free to leave in any direction!
        centre_3 = 10_000_000.0
        down_3 = _norm3((0.0, -5_000.0, 10_000_000.0))
        target_3 = _norm3((0.0, 500_000.0, 4_000_000.0))
        self.assertLess(5_000.0, INSIDE_M)
        guide_in = RingGuide()
        s_in = guide_in.step((obs,), 4_000_000.0, PLANET_CLOSEST_PASS_RATIO, down_3, centre_3, target_3, 4_000_000.0, 1.0)
        self.assertEqual(s_in.stage, 'direct')


class RingSpeechAndRouterPrecedenceTests(unittest.TestCase):
    def test_ring_speech_monitor_throttling_and_bilingual_ko_en(self) -> None:
        from elite_access.enhanced_beacon.ring_guide import RingStep

        for lang, around_tok, away_tok, clear_tok in (
            ('ko', '길을 막음', '행성 근접', '경로 개방'),
            ('en', 'in the way', 'too close to planet', 'Path clear'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = RingSpeechMonitor(cooldown_s=4.0, transition_gap_s=1.0)
                s_enter = RingStep(
                    stage='around',
                    vector_ruf=_norm3((0.4, 0.5, 0.76)),
                    ring_name='Dromi 1 A Ring',
                    ring_id=4,
                    detour_entered=True,
                )
                txt = format_ring_guidance_text(s_enter) or ''
                self.assertIn('Dromi 1 A Ring', txt)
                self.assertIn(around_tok, txt)

                c1 = mon.update(s_enter, now_mono=1.0)
                self.assertIsNotNone(c1)
                assert c1 is not None
                self.assertIn(around_tok, c1[0])

                # Repeated frame with same stage/ring is throttled (no NVDA spam)
                s_repeat = RingStep(stage='around', vector_ruf=_norm3((0.4, 0.5, 0.76)), ring_name='Dromi 1 A Ring', ring_id=4)
                self.assertIsNone(mon.update(s_repeat, now_mono=1.2))
                self.assertIsNone(mon.update(s_repeat, now_mono=10.0))

                # Escalation to 'away' after transition_gap_s speaks promptly
                s_away = RingStep(stage='away', vector_ruf=(0.0, 0.0, -1.0), ring_name='Dromi 1 A Ring', ring_id=4)
                c_away = mon.update(s_away, now_mono=2.5)
                self.assertIsNotNone(c_away)
                assert c_away is not None
                self.assertIn(away_tok, c_away[0])

                # Clearing path speaks path_clear once
                s_clear = RingStep(stage='direct', vector_ruf=(0.0, 0.0, 1.0), ring_name='Dromi 1 A Ring', ring_id=4, path_just_cleared=True)
                c_clr = mon.update(s_clear, now_mono=4.0)
                self.assertIsNotNone(c_clr)
                assert c_clr is not None
                self.assertIn(clear_tok, c_clr[0])
                self.assertIsNone(mon.update(s_clear, now_mono=4.5))

    def test_router_integrates_ring_guide_and_respects_safety_precedence_and_bypass_ko_en(self) -> None:
        ring_v = _mk_ring_view(
            ring_id=9,
            parent_body_id=3,
            name='Borann A 2 A Ring',
            inner_m=8_000_000.0,
            outer_m=22_000_000.0,
            normal_ruf=(0.0, 0.70710678, 0.70710678),
            axis_ruf=(1.0, 0.0, 0.0),
            center_distance_m=18_000_000.0,
            center_dir_ruf=(0.0, 0.0, 1.0),
        )
        body_nb = NearbyBodyView(
            body_id=3,
            name='Borann A 2',
            kind='planet',
            radius_m=5_000_000.0,
            distance_m=18_000_000.0,
            direction_ruf=(0.0, 0.0, 1.0),
        )
        nav_res = ShipNavTargetView(
            locked_target_id=30,
            target_name='Resource Extraction Site',
            target_type_code=LT_TYPE_RES_SITE,
            distance_m=35_000_000.0,
            compass_mode=8,
        )
        cmp_target = _mk_compass(0.0, -0.35, 0.94)

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. CLEAR safety decision + nearby_rings -> RingGuide deflects around ring
                builder = CelestialSituationBuilder()
                arbiter = CelestialSafetyArbiter()
                router = EnhancedBeaconRouter()
                sit_clear = builder.build(SafetySituationInput(
                    now_mono=1.0,
                    supercruise=True,
                    beacon_active=True,
                    heat_pct=42.0,
                    system_address=_SYS_A,
                    nav_target=nav_res,
                    compass_snap=cmp_target,
                ))
                dec_clear = arbiter.evaluate(sit_clear, GuardConfig())
                self.assertEqual(dec_clear.tier, SafetyTier.CLEAR)

                sol_ring = router.evaluate(
                    cmp_target,
                    supercruise=True,
                    speed_text='1.0 Mm/s',
                    nav_target=nav_res,
                    safety_decision=dec_clear,
                    safety_situation=sit_clear,
                    nearby_rings=(ring_v,),
                    nearby_bodies=(body_nb,),
                    now_mono=1.0,
                )
                self.assertTrue(sol_ring.detour_active)
                self.assertEqual(sol_ring.detour_kind, 'ring_approach')
                self.assertEqual(sol_ring.ring_stage, 'around')
                self.assertEqual(sol_ring.ring_name, 'Borann A 2 A Ring')
                self.assertEqual(sol_ring.colliders, ())

                # 2. CelestialSafetyArbiter EMERGENCY (overheat) ALWAYS beats RingGuide
                sit_emg = builder.build(SafetySituationInput(
                    now_mono=2.0,
                    supercruise=True,
                    beacon_active=True,
                    heat_pct=88.0,
                    overheating=True,
                    system_address=_SYS_A,
                    nav_target=nav_res,
                    radar_snap=RadarSnapshot(visible=True, spheres=(
                        RadarSphere(kind='hazard_body', is_hazard=True, x=0.0, y=0.0, z=1.0, radius=0.4,
                                    rgba=(1.0, 0.1, 0.0, 1.0), distance_norm=1.0, clock=12, elevation='level',
                                    escape_local_ruf=(0.0, 1.0, 0.0), escape_direction_code='up',
                                    behind_safe=False, body_class='star', is_danger_rgba=True),
                    )),
                    compass_snap=cmp_target,
                ))
                dec_emg = arbiter.evaluate(sit_emg, GuardConfig())
                self.assertEqual(dec_emg.tier, SafetyTier.EMERGENCY)
                sol_emg = router.evaluate(
                    cmp_target,
                    supercruise=True,
                    speed_text='1.0 Mm/s',
                    nav_target=nav_res,
                    safety_decision=dec_emg,
                    safety_situation=sit_emg,
                    nearby_rings=(ring_v,),
                    nearby_bodies=(body_nb,),
                    now_mono=2.0,
                )
                self.assertNotEqual(sol_emg.detour_kind, 'ring_approach')
                self.assertEqual(sol_emg.safety_tier, int(SafetyTier.EMERGENCY))

                # 3. CelestialSafetyArbiter ADVISORY_DETOUR (planet_body occlusion) ALWAYS beats RingGuide
                nav_coriolis = ShipNavTargetView(
                    locked_target_id=31,
                    target_name='Station Behind Planet',
                    target_type_code=LT_TYPE_CORIOLIS_STARPORT,
                    distance_m=35_000_000.0,
                    compass_mode=8,
                )
                phys_planet = ShipBodyPhysicsView(
                    name='Borann A 2',
                    distance_m=18_000_000.0,
                    radius_m=5_000_000.0,
                    is_planet=True,
                    same_place=True,
                    direction_ruf=(0.0, 0.0, 1.0),
                    body_id=3,
                )
                planet_sp = RadarSphere(
                    kind='body', is_hazard=False, x=0.0, y=0.0, z=1.0, radius=0.28,
                    rgba=(0.3, 0.1, 0.0, 1.0), distance_norm=1.0, clock=12, elevation='level',
                    escape_local_ruf=(0.0, 1.0, 0.0), escape_direction_code='up',
                    behind_safe=False, body_class='planet', is_danger_rgba=False,
                )
                b_adv = CelestialSituationBuilder()
                a_adv = CelestialSafetyArbiter()
                r_adv = EnhancedBeaconRouter()
                sit_adv = b_adv.build(SafetySituationInput(
                    now_mono=1.0,
                    supercruise=True,
                    beacon_active=True,
                    target_obscured=True,
                    system_address=_SYS_A,
                    nav_target=nav_coriolis,
                    radar_snap=RadarSnapshot(visible=True, spheres=(planet_sp,)),
                    compass_snap=_mk_compass(0.0, 0.0, 1.0),
                    body_physics=phys_planet,
                ))
                dec_adv = a_adv.evaluate(sit_adv, GuardConfig())
                self.assertEqual(dec_adv.tier, SafetyTier.ADVISORY_DETOUR)
                sol_adv = r_adv.evaluate(
                    _mk_compass(0.0, 0.0, 1.0),
                    supercruise=True,
                    speed_text='1.0 Mm/s',
                    nav_target=nav_coriolis,
                    safety_decision=dec_adv,
                    safety_situation=sit_adv,
                    nearby_rings=(ring_v,),
                    body_physics=phys_planet,
                    now_mono=1.0,
                )
                self.assertTrue(sol_adv.detour_active)
                self.assertEqual(sol_adv.detour_kind, 'planet_body')

                # 4. Left Alt + X bypass (arbiter.toggle_bypass) and ring_bypass=True silence RingGuide
                b_bp = CelestialSituationBuilder()
                a_bp = CelestialSafetyArbiter()
                r_bp = EnhancedBeaconRouter()
                sit_bp_src = b_bp.build(SafetySituationInput(
                    now_mono=1.0, supercruise=True, beacon_active=True, heat_pct=42.0,
                    system_address=_SYS_A, nav_target=nav_res, compass_snap=cmp_target,
                ))
                self.assertTrue(a_bp.toggle_bypass(sit_bp_src))
                dec_bp = a_bp.evaluate(sit_bp_src, GuardConfig())
                self.assertTrue(dec_bp.bypass_active)
                sol_bp = r_bp.evaluate(
                    cmp_target,
                    supercruise=True,
                    speed_text='1.0 Mm/s',
                    nav_target=nav_res,
                    safety_decision=dec_bp,
                    safety_situation=sit_bp_src,
                    nearby_rings=(ring_v,),
                    nearby_bodies=(body_nb,),
                    now_mono=1.0,
                )
                self.assertFalse(sol_bp.detour_active)
                self.assertIsNone(sol_bp.detour_kind)

                sol_rb = EnhancedBeaconRouter().evaluate(
                    cmp_target,
                    supercruise=True,
                    speed_text='1.0 Mm/s',
                    nav_target=nav_res,
                    safety_decision=dec_clear,
                    safety_situation=sit_clear,
                    nearby_rings=(ring_v,),
                    nearby_bodies=(body_nb,),
                    ring_bypass=True,
                    now_mono=1.0,
                )
                self.assertFalse(sol_rb.detour_active)
                self.assertIsNone(sol_rb.detour_kind)

    def test_router_without_safety_decision_sustains_ring_approach_across_ticks(self) -> None:
        ring_v = _mk_ring_view(
            ring_id=9,
            parent_body_id=3,
            name='Borann A 2 A Ring',
            inner_m=8_000_000.0,
            outer_m=22_000_000.0,
            normal_ruf=(0.0, 0.70710678, 0.70710678),
            axis_ruf=(1.0, 0.0, 0.0),
            center_distance_m=18_000_000.0,
            center_dir_ruf=(0.0, 0.0, 1.0),
        )
        body_nb = NearbyBodyView(
            body_id=3,
            name='Borann A 2',
            kind='planet',
            radius_m=5_000_000.0,
            distance_m=18_000_000.0,
            direction_ruf=(0.0, 0.0, 1.0),
        )
        nav_res = ShipNavTargetView(
            locked_target_id=30,
            target_name='Resource Extraction Site',
            target_type_code=LT_TYPE_RES_SITE,
            distance_m=35_000_000.0,
            compass_mode=8,
        )
        cmp_target = _mk_compass(0.0, -0.35, 0.94)
        router = EnhancedBeaconRouter()

        sol1 = router.evaluate(
            cmp_target,
            supercruise=True,
            speed_text='1.0 Mm/s',
            nav_target=nav_res,
            nearby_rings=(ring_v,),
            nearby_bodies=(body_nb,),
            now_mono=1.0,
        )
        self.assertTrue(sol1.detour_active)
        self.assertEqual(sol1.detour_kind, 'ring_approach')
        self.assertEqual(sol1.ring_stage, 'around')

        # Tick 2+ without safety_decision must keep ring_approach active instead of resetting RingGuide
        sol2 = router.evaluate(
            cmp_target,
            supercruise=True,
            speed_text='1.0 Mm/s',
            nav_target=nav_res,
            nearby_rings=(ring_v,),
            nearby_bodies=(body_nb,),
            now_mono=1.1,
        )
        self.assertTrue(sol2.detour_active)
        self.assertEqual(sol2.detour_kind, 'ring_approach')
        self.assertEqual(sol2.ring_stage, 'around')

        sol3 = router.evaluate(
            cmp_target,
            supercruise=True,
            speed_text='1.0 Mm/s',
            nav_target=nav_res,
            nearby_rings=(ring_v,),
            nearby_bodies=(body_nb,),
            now_mono=2.0,
        )
        self.assertTrue(sol3.detour_active)
        self.assertEqual(sol3.detour_kind, 'ring_approach')
        self.assertEqual(sol3.ring_stage, 'around')
        self.assertFalse(sol3.path_just_cleared)

        # Clearing path for >= CLEAR_FOR_S clears ring_approach and resets router state cleanly
        cmp_clear = _mk_compass(0.0, 0.70710678, -0.70710678)
        router.evaluate(
            cmp_clear, supercruise=True, speed_text='1.0 Mm/s', nav_target=nav_res,
            nearby_rings=(ring_v,), nearby_bodies=(body_nb,), now_mono=3.0,
        )
        sol_clr = router.evaluate(
            cmp_clear, supercruise=True, speed_text='1.0 Mm/s', nav_target=nav_res,
            nearby_rings=(ring_v,), nearby_bodies=(body_nb,), now_mono=4.2,
        )
        self.assertFalse(sol_clr.detour_active)
        self.assertIsNone(sol_clr.detour_kind)
        self.assertTrue(sol_clr.path_just_cleared)
        self.assertFalse(router.leading_around)

    def test_geometry_ring_policy_consistency_never_and_alert_only_vs_emergency_only(self) -> None:
        from dataclasses import replace
        from elite_access.enhanced_beacon.geometry import build_solution_from_safety_decision

        ring_v = _mk_ring_view(
            ring_id=9, parent_body_id=3, name='Borann A 2 A Ring',
            inner_m=8_000_000.0, outer_m=22_000_000.0,
            normal_ruf=(0.0, 0.70710678, 0.70710678), axis_ruf=(1.0, 0.0, 0.0),
            center_distance_m=18_000_000.0, center_dir_ruf=(0.0, 0.0, 1.0),
        )
        body_nb = NearbyBodyView(
            body_id=3, name='Borann A 2', kind='planet',
            radius_m=5_000_000.0, distance_m=18_000_000.0, direction_ruf=(0.0, 0.0, 1.0),
        )
        nav_res = ShipNavTargetView(
            locked_target_id=30, target_name='Resource Extraction Site',
            target_type_code=LT_TYPE_RES_SITE, distance_m=35_000_000.0, compass_mode=8,
        )
        cmp_target = _mk_compass(0.0, -0.35, 0.94)
        sit_clear = CelestialSituationBuilder().build(SafetySituationInput(
            now_mono=1.0, supercruise=True, beacon_active=True, heat_pct=42.0,
            system_address=_SYS_A, nav_target=nav_res, compass_snap=cmp_target,
        ))
        dec_clear = CelestialSafetyArbiter().evaluate(sit_clear, GuardConfig())

        for gm, dp, expected_detour in (
            ('balanced', 'never', False),
            ('alert_only', 'auto', False),
            ('off', 'auto', False),
            ('balanced', 'emergency_only', True),
        ):
            with self.subTest(guard_mode=gm, detour_policy=dp):
                sol = build_solution_from_safety_decision(
                    EnhancedBeaconRouter(),
                    compass_snap=cmp_target, base_goal=(0.0, 0.94, -0.35), has_dest=True, colliders=[],
                    safety_decision=dec_clear, safety_situation=sit_clear, lookahead_scale=1.0,
                    has_native_tele=True, safe_disengage_now=False, speed_too_fast_now=False,
                    nav_dist_now=35_000_000.0, nav_eta_now=35.0, heat_pct=42.0,
                    recent_jump_arrival=False, now=1.0,
                    nearby_rings=(ring_v,), nearby_bodies=(body_nb,),
                    guard_mode=gm, detour_policy=dp,
                )
                self.assertEqual(sol.detour_active, expected_detour)

        # Also respects attributes if attached directly to safety_decision
        dec_never = replace(dec_clear)
        object.__setattr__(dec_never, 'beacon_detour_policy', 'never')
        sol_attr = build_solution_from_safety_decision(
            EnhancedBeaconRouter(),
            compass_snap=cmp_target, base_goal=(0.0, 0.94, -0.35), has_dest=True, colliders=[],
            safety_decision=dec_never, safety_situation=sit_clear, lookahead_scale=1.0,
            has_native_tele=True, safe_disengage_now=False, speed_too_fast_now=False,
            nav_dist_now=35_000_000.0, nav_eta_now=35.0, heat_pct=42.0,
            recent_jump_arrival=False, now=1.0,
            nearby_rings=(ring_v,), nearby_bodies=(body_nb,),
        )
        self.assertFalse(sol_attr.detour_active)

    def test_slant_approach_propagates_through_router_to_ring_speech_ko_en(self) -> None:
        ring_v = _mk_ring_view(
            ring_id=12,
            parent_body_id=5,
            name='Borann A 2 A Ring',
            inner_m=6_000_000.0,
            outer_m=18_000_000.0,
            normal_ruf=(0.0, 1.0, 0.0),
            axis_ruf=(1.0, 0.0, 0.0),
            center_distance_m=math.hypot(20_000.0, 15_000_000.0),
            center_dir_ruf=_norm3((0.0, -20_000.0, 15_000_000.0)),
        )
        body_nb = NearbyBodyView(
            body_id=5,
            name='Borann A 2',
            kind='planet',
            radius_m=4_000_000.0,
            distance_m=math.hypot(20_000.0, 15_000_000.0),
            direction_ruf=_norm3((0.0, -20_000.0, 15_000_000.0)),
        )
        nav_res = ShipNavTargetView(
            locked_target_id=40,
            target_name='Resource Extraction Site',
            target_type_code=LT_TYPE_RES_SITE,
            distance_m=5_000_000.0,
            compass_mode=8,
        )
        cmp_shallow = _mk_compass(0.0, -20_000.0, 5_000_000.0)
        cmp_clear = _mk_compass(0.0, 1.0, 0.0)

        for lang, slant_tok, generic_tok in (
            ('ko', '경사 경로로 우회 안내', '길을 막음'),
            ('en', 'for slanted entry', 'in the way'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                router = EnhancedBeaconRouter()
                sol = router.evaluate(
                    cmp_shallow,
                    supercruise=True,
                    speed_text='1.0 Mm/s',
                    nav_target=nav_res,
                    nearby_rings=(ring_v,),
                    nearby_bodies=(body_nb,),
                    now_mono=1.0,
                )
                self.assertTrue(sol.detour_active)
                self.assertEqual(sol.detour_kind, 'ring_approach')
                self.assertEqual(sol.ring_stage, 'around')
                self.assertTrue(sol.slant_approach)
                self.assertTrue(sol.to_record()['slant_approach'])

                txt = format_ring_guidance_text(sol) or ''
                self.assertIn('Borann A 2 A Ring', txt)
                self.assertIn(slant_tok, txt)
                self.assertNotIn(generic_tok, txt)

                cue = RingSpeechMonitor().update(sol, now_mono=1.0)
                self.assertIsNotNone(cue)
                assert cue is not None
                self.assertIn(slant_tok, cue[0])
                self.assertNotIn(generic_tok, cue[0])

                router.evaluate(
                    cmp_clear,
                    supercruise=True,
                    speed_text='1.0 Mm/s',
                    nav_target=nav_res,
                    nearby_rings=(ring_v,),
                    nearby_bodies=(body_nb,),
                    now_mono=2.0,
                )
                sol_clear = router.evaluate(
                    cmp_clear,
                    supercruise=True,
                    speed_text='1.0 Mm/s',
                    nav_target=nav_res,
                    nearby_rings=(ring_v,),
                    nearby_bodies=(body_nb,),
                    now_mono=2.0 + CLEAR_FOR_S + 0.2,
                )
                self.assertFalse(sol_clear.detour_active)
                self.assertEqual(sol_clear.ring_stage, 'direct')
                self.assertFalse(sol_clear.slant_approach)

    def test_cold_import_defers_scaleform_ko_en(self) -> None:
        probe = (
            'import sys, '
            'elite_access.planetary_body_physics, '
            'elite_access.planetary_monitor, '
            'elite_access.celestial_safety, '
            'elite_access.enhanced_beacon, '
            'elite_access.enhanced_beacon.ring_guide, '
            'elite_access.enhanced_beacon.ring_speech; '
            'loaded = [m for m in sys.modules if m == "native.hubs.scaleform" or m.startswith("native.hubs.scaleform.")]; '
            'print("LOADED=" + ",".join(sorted(loaded)))'
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                env = dict(os.environ)
                env['ELITE_ACCESS_LANG'] = lang
                env['PYTHONPATH'] = os.pathsep.join([str(ROOT / 'src'), str(ROOT)])
                proc = subprocess.run(
                    [sys.executable, '-c', probe],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                    timeout=20,
                )
                self.assertEqual(proc.stdout.strip(), 'LOADED=', proc.stdout + proc.stderr)

    def test_ring_speech_monitor_latches_detour_entered_and_path_clear_across_quiet_ticks_ko_en(self) -> None:
        from elite_access.enhanced_beacon.ring_guide import RingStep

        for lang, around_tok, clear_tok in (
            ('ko', '길을 막음', '경로 개방'),
            ('en', 'in the way', 'Path clear'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                mon = RingSpeechMonitor(cooldown_s=4.0, transition_gap_s=1.0)
                s_enter = RingStep(
                    stage='around',
                    vector_ruf=_norm3((0.4, 0.5, 0.76)),
                    ring_name='Dromi 1 A Ring',
                    ring_id=4,
                    detour_entered=True,
                )
                s_hold = RingStep(
                    stage='around',
                    vector_ruf=_norm3((0.4, 0.5, 0.76)),
                    ring_name='Dromi 1 A Ring',
                    ring_id=4,
                    detour_entered=False,
                )
                s_clear = RingStep(
                    stage='direct',
                    vector_ruf=(0.0, 0.0, 1.0),
                    ring_name='Dromi 1 A Ring',
                    ring_id=4,
                    path_just_cleared=True,
                )
                s_direct = RingStep(
                    stage='direct',
                    vector_ruf=(0.0, 0.0, 1.0),
                    ring_name='Dromi 1 A Ring',
                    ring_id=4,
                    path_just_cleared=False,
                )

                # 1. detour_entered=True on quiet tick latches through multiple quiet ticks and
                #    delivers in quiet verbosity once can_speak becomes True.
                self.assertIsNone(mon.update(s_enter, verbosity='quiet', now_mono=1.0, can_speak=False))
                self.assertTrue(mon.has_pending_transition)
                self.assertIsNone(mon.update(s_hold, verbosity='quiet', now_mono=1.2, can_speak=False))
                self.assertTrue(mon.has_pending_transition)
                c_enter = mon.update(s_hold, verbosity='quiet', now_mono=1.4, can_speak=True)
                self.assertIsNotNone(c_enter)
                assert c_enter is not None
                self.assertEqual(c_enter[2], 'ring:around')
                self.assertIn(around_tok, c_enter[0])
                self.assertFalse(mon.has_pending_transition)

                # 2. path_just_cleared=True on quiet tick latches across subsequent quiet direct ticks
                #    and delivers ring:path_clear once can_speak becomes True.
                self.assertIsNone(mon.update(s_clear, verbosity='quiet', now_mono=2.0, can_speak=False))
                self.assertTrue(mon.has_pending_transition)
                self.assertIsNone(mon.update(s_direct, verbosity='quiet', now_mono=2.2, can_speak=False))
                self.assertTrue(mon.has_pending_transition)
                c_clear = mon.update(s_direct, verbosity='quiet', now_mono=2.4, can_speak=True)
                self.assertIsNotNone(c_clear)
                assert c_clear is not None
                self.assertEqual(c_clear[2], 'ring:path_clear')
                self.assertIn(clear_tok, c_clear[0])
                self.assertFalse(mon.has_pending_transition)
                self.assertFalse(mon._was_leading)


if __name__ == '__main__':
    unittest.main()
