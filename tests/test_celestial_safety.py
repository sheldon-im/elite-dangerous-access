"""Offline black-box acceptance & regression tests for CelestialSafetyGuard (Layer 1 & Layer 2)."""
from __future__ import annotations

from dataclasses import replace
import math
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.celestial_safety import (
    BypassScope,
    CelestialSafetyArbiter,
    CelestialSituationBuilder,
    FlightPhase,
    GuardConfig,
    SafetySituationInput,
    SafetyTier,
    TargetIntent,
)
from elite_access.enhanced_beacon.geometry import build_solution_from_safety_decision
from elite_access.enhanced_beacon.router import EnhancedBeaconRouter
from elite_access.i18n import use_language
from native.core.location_types import (
    LT_TYPE_CORIOLIS_STARPORT,
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_NEARBY_SYSTEM,
    LT_TYPE_ORBIS_OCELLUS_STARPORT,
    LT_TYPE_OUTPOST,
    LT_TYPE_PLANET,
    LT_TYPE_RING_OR_BELT,
    LT_TYPE_STAR,
    LT_TYPE_SURFACE_PORT,
    LT_TYPE_SURFACE_SETTLEMENT,
)
from native.hubs.ship_state.bridges.radar_models import RadarSnapshot, RadarSphere
from native.hubs.ship_state.views import ShipNavTargetView

_SYS_A = 0x14E25FFE4B78
_SYS_B = 0x24E25FFE4B79


def _mk_sphere(
    x: float,
    y: float,
    z: float,
    *,
    radius: float = 0.25,
    body_class: str = 'star',
    is_danger_rgba: bool = False,
    is_hazard: bool = False,
) -> RadarSphere:
    dist = math.sqrt(x * x + y * y + z * z)
    return RadarSphere(
        kind='hazard_body' if is_hazard else 'body',
        is_hazard=is_hazard,
        x=x,
        y=y,
        z=z,
        radius=radius,
        rgba=(0.30, 0.01, 0.03, 1.0) if is_danger_rgba else (0.31, 0.12, 0.0, 1.0),
        distance_norm=dist,
        clock=12,
        elevation='level',
        escape_local_ruf=(0.0, 1.0, 0.0),
        escape_direction_code='up',
        behind_safe=(z / dist <= -0.65) if dist > 1e-5 else False,
        body_class=body_class,
        is_danger_rgba=is_danger_rgba,
    )


def _mk_radar(*spheres: RadarSphere, visible: bool = True) -> RadarSnapshot:
    return RadarSnapshot(visible=visible, spheres=tuple(spheres))


def _mk_nav(
    *,
    locked_id: int = 10,
    name: str = 'Target',
    type_code: int = LT_TYPE_STAR,
    type_name: str = '',
    type_token: str = '',
    body_id: int = 1,
    system_address: int = _SYS_A,
    compass_mode: int = 8,
) -> ShipNavTargetView:
    body_addr = ((body_id & 0x1FF) << 55) | (system_address & ((1 << 55) - 1)) if body_id >= 0 else 0
    return ShipNavTargetView(
        locked_target_id=locked_id,
        target_name=name,
        target_type_code=type_code,
        target_type_name=type_name,
        target_type_token=type_token,
        body_address=body_addr,
        compass_mode=compass_mode,
    )


def _mk_compass(rx: float, uy: float, fz: float, *, active: bool = True):
    """Build a CompassSnapshot-like object with vector in Synthizer (Right, Forward, Up)."""
    return type('FakeCompass', (), {'active': active, 'vector': (rx, fz, uy)})()


class CelestialSafetyTests(unittest.TestCase):
    def _eval_one(
        self,
        inp: SafetySituationInput,
        *,
        cfg: GuardConfig | None = None,
        builder: CelestialSituationBuilder | None = None,
        arbiter: CelestialSafetyArbiter | None = None,
    ):
        b = builder if builder is not None else CelestialSituationBuilder()
        a = arbiter if arbiter is not None else CelestialSafetyArbiter()
        sit = b.build(inp)
        dec = a.evaluate(sit, cfg)
        return sit, dec

    def test_1_surface_landing_intent_never_hijacked_by_detour(self) -> None:
        cases = [
            ('Toro Extraction Exchange', LT_TYPE_SURFACE_PORT, 'WISE J004945 2', 9),
            ('Zindell Vista', LT_TYPE_SURFACE_SETTLEMENT, 'LFT 65 1 a', 4),
            ('WISE J004945 2', LT_TYPE_LANDABLE_PLANET, '', 9),
        ]
        for dt in (0.05, 0.5):
            for name, code, tok, bid in cases:
                with self.subTest(dt=dt, name=name, code=code):
                    builder = CelestialSituationBuilder()
                    arbiter = CelestialSafetyArbiter()
                    nav = _mk_nav(
                        name=name,
                        type_code=code,
                        type_token=tok,
                        body_id=bid,
                        compass_mode=8,
                    )
                    planet_sp = _mk_sphere(0.02, -0.01, 1.0, radius=0.45, body_class='planet', is_danger_rgba=True)
                    t = 10.0
                    for _ in range(int(round(2.0 / dt))):
                        sit, dec = self._eval_one(
                            SafetySituationInput(
                                now_mono=t,
                                supercruise=True,
                                beacon_active=True,
                                system_address=_SYS_A,
                                location_body=tok or name,
                                location_body_id=bid,
                                nav_target=nav,
                                radar_snap=_mk_radar(planet_sp),
                                compass_snap=_mk_compass(0.01, -0.01, 1.0),
                                compass_mode=8,
                            ),
                            builder=builder,
                            arbiter=arbiter,
                        )
                        self.assertEqual(sit.target_intent, TargetIntent.SURFACE_LANDING)
                        self.assertTrue(sit.is_intended_body)
                        self.assertFalse(dec.detour_active)
                        self.assertFalse(dec.override_beacon_target)
                        t += dt

    def test_2_close_star_orbital_station_flanking_stays_tier1_awareness(self) -> None:
        for dt in (0.05, 0.5):
            for name, code in (
                ('Starbase 1', LT_TYPE_ORBIS_OCELLUS_STARPORT),
                ('Merbold Ring', LT_TYPE_CORIOLIS_STARPORT),
                ('Small Outpost', LT_TYPE_OUTPOST),
            ):
                with self.subTest(dt=dt, station=name):
                    builder = CelestialSituationBuilder()
                    arbiter = CelestialSafetyArbiter()
                    # Flanking star ~25 deg off-axis, angular radius ~10 deg -> clearance ~15 deg (> 10 deg)
                    flank_star = _mk_sphere(0.42, 0.0, 0.90, radius=0.17, body_class='star', is_hazard=True)
                    nav = _mk_nav(name=name, type_code=code, body_id=34)
                    t = 1.0
                    for step in range(int(round(1.5 / dt))):
                        sit, dec = self._eval_one(
                            SafetySituationInput(
                                now_mono=t,
                                supercruise=True,
                                beacon_active=True,
                                heat_pct=52.0,
                                system_address=_SYS_A,
                                nav_target=nav,
                                radar_snap=_mk_radar(flank_star),
                                compass_snap=_mk_compass(0.0, 0.0, 1.0),
                            ),
                            builder=builder,
                            arbiter=arbiter,
                        )
                        self.assertEqual(sit.target_intent, TargetIntent.ORBITAL_STATION_APPROACH)
                        self.assertGreater(sit.threat_clearance_deg, 10.0)
                        self.assertLessEqual(dec.tier, SafetyTier.AWARENESS)
                        self.assertFalse(dec.detour_active)
                        self.assertFalse(dec.override_beacon_target)
                        if step == 0:
                            self.assertEqual(dec.reason, 'close_star_flanking')
                        t += dt

    def test_3_fsd_charging_ignores_65_to_69_heat_and_never_promotes_planet_to_star(self) -> None:
        for dt in (0.05, 0.5):
            with self.subTest(dt=dt):
                builder = CelestialSituationBuilder()
                arbiter = CelestialSafetyArbiter()
                planet_sp = _mk_sphere(0.0, 0.0, 1.0, radius=0.40, body_class='planet', is_danger_rgba=True)
                nav = _mk_nav(name='Next System', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
                t = 10.0
                for step in range(int(round(2.0 / dt))):
                    heat = 65.0 + min(4.0, step * dt * 2.0)
                    sit, dec = self._eval_one(
                        SafetySituationInput(
                            now_mono=t,
                            supercruise=True,
                            fsd_charging=True,
                            heat_pct=heat,
                            beacon_active=True,
                            system_address=_SYS_A,
                            nav_target=nav,
                            radar_snap=_mk_radar(planet_sp),
                            compass_snap=_mk_compass(0.0, 0.0, 1.0),
                        ),
                        builder=builder,
                        arbiter=arbiter,
                    )
                    self.assertEqual(sit.phase, FlightPhase.SUPERCRUISE_FSD_CHARGING)
                    self.assertEqual(sit.threat_body_class, 'planet')
                    self.assertEqual(dec.tier, SafetyTier.CLEAR)
                    self.assertIsNone(dec.speech_event)
                    self.assertFalse(dec.detour_active)
                    t += dt

                # Only >= 85% or overheating escalates to Tier 3 during FSD charging.
                _, dec_hot = self._eval_one(
                    SafetySituationInput(
                        now_mono=t,
                        supercruise=True,
                        fsd_charging=True,
                        heat_pct=86.0,
                        beacon_active=True,
                        system_address=_SYS_A,
                        nav_target=nav,
                        radar_snap=_mk_radar(planet_sp),
                    ),
                    builder=builder,
                    arbiter=arbiter,
                )
                self.assertEqual(dec_hot.tier, SafetyTier.EMERGENCY)
                self.assertEqual(dec_hot.reason, 'fsd_charge_overheat')

    def test_4_sca_active_stays_tier0_with_zero_interference(self) -> None:
        for dt in (0.05, 0.5):
            with self.subTest(dt=dt):
                builder = CelestialSituationBuilder()
                arbiter = CelestialSafetyArbiter()
                star_sp = _mk_sphere(0.0, 0.0, 1.0, radius=0.45, body_class='star', is_hazard=True)
                nav = _mk_nav(name='LFT 65 1 a', type_code=LT_TYPE_LANDABLE_PLANET, body_id=5)
                sit, dec = self._eval_one(
                    SafetySituationInput(
                        now_mono=5.0,
                        supercruise=True,
                        sca_active=True,
                        heat_pct=76.0,
                        beacon_active=True,
                        target_obscured=True,
                        system_address=_SYS_A,
                        nav_target=nav,
                        radar_snap=_mk_radar(star_sp),
                        compass_snap=_mk_compass(0.0, 0.0, 1.0),
                    ),
                    builder=builder,
                    arbiter=arbiter,
                )
                self.assertEqual(sit.phase, FlightPhase.SUPERCRUISE_SCA)
                self.assertEqual(dec.tier, SafetyTier.CLEAR)
                self.assertFalse(dec.detour_active)
                self.assertFalse(dec.audio_cue_active)
                self.assertIsNone(dec.speech_event)

    def test_5_fuel_scooping_full_tank_grace_20hz_and_2hz_parity_and_clear_triggers(self) -> None:
        rates_by_dt: dict[float, float] = {}
        for dt in (0.05, 0.5):
            with self.subTest(dt=dt):
                builder = CelestialSituationBuilder()
                arbiter = CelestialSafetyArbiter()
                # Star safely outside exclusion zone below ship (off_axis ~36.9 deg, ang_rad ~20.5 deg, clearance ~16.4 deg)
                star_sp = _mk_sphere(0.0, -0.6, 0.8, radius=0.35, body_class='star', is_hazard=True)

                # Active scooping at 68% heat -> silent Tier 0
                sit0, dec0 = self._eval_one(
                    SafetySituationInput(
                        now_mono=0.0,
                        supercruise=True,
                        fuel_scooping=True,
                        fuel_pct=100.0,
                        heat_pct=68.0,
                        radar_snap=_mk_radar(star_sp),
                    ),
                    builder=builder,
                    arbiter=arbiter,
                )
                self.assertEqual(sit0.phase, FlightPhase.SUPERCRUISE_SCOOPING)
                self.assertEqual(dec0.tier, SafetyTier.CLEAR)

                # Scooping drops at full tank (>= 99.5%) -> 8s grace prevents chatter < 72%
                # Simulate +2.0%/s heat rise for 1.5s across both 20 Hz and 2 Hz to verify EMA rate parity.
                t = dt
                steps = int(round(1.5 / dt))
                last_sit = sit0
                for _ in range(steps):
                    heat = 68.0 + 2.0 * t
                    last_sit, dec = self._eval_one(
                        SafetySituationInput(
                            now_mono=t,
                            supercruise=True,
                            fuel_scooping=False,
                            fuel_pct=99.6,
                            heat_pct=heat,
                            radar_snap=_mk_radar(star_sp),
                        ),
                        builder=builder,
                        arbiter=arbiter,
                    )
                    self.assertEqual(last_sit.phase, FlightPhase.SUPERCRUISE_SCOOPING)
                    self.assertTrue(last_sit.scoop_grace_active)
                    self.assertEqual(dec.tier, SafetyTier.CLEAR)
                    t += dt
                rates_by_dt[dt] = last_sit.heat_rate_pct_per_s

                # 75% during grace -> Tier 1 awareness (audio suppressed while scooping < Tier 3)
                sit_w, dec_w = self._eval_one(
                    SafetySituationInput(
                        now_mono=4.0,
                        supercruise=True,
                        fuel_scooping=False,
                        fuel_pct=99.6,
                        heat_pct=75.0,
                        radar_snap=_mk_radar(star_sp),
                    ),
                    builder=builder,
                    arbiter=arbiter,
                )
                self.assertTrue(sit_w.scoop_grace_active)
                self.assertEqual(dec_w.tier, SafetyTier.AWARENESS)
                self.assertFalse(dec_w.audio_cue_active)

                # >= 82% -> Tier 3 emergency even during grace
                _, dec_e = self._eval_one(
                    SafetySituationInput(
                        now_mono=5.0,
                        supercruise=True,
                        fuel_scooping=False,
                        fuel_pct=99.6,
                        heat_pct=82.5,
                        radar_snap=_mk_radar(star_sp),
                    ),
                    builder=builder,
                    arbiter=arbiter,
                )
                self.assertEqual(dec_e.tier, SafetyTier.EMERGENCY)
                self.assertEqual(dec_e.reason, 'scooping_overheat')

                # After 8.0s grace expires -> back to normal SUPERCRUISE_CRUISE
                sit_after, _ = self._eval_one(
                    SafetySituationInput(
                        now_mono=9.0,
                        supercruise=True,
                        fuel_scooping=False,
                        fuel_pct=99.6,
                        heat_pct=65.0,
                        radar_snap=_mk_radar(star_sp),
                    ),
                    builder=builder,
                    arbiter=arbiter,
                )
                self.assertFalse(sit_after.scoop_grace_active)
                self.assertEqual(sit_after.phase, FlightPhase.SUPERCRUISE_CRUISE)

        # Tick-rate invariance across 20 Hz and 2 Hz EMA rates
        self.assertAlmostEqual(rates_by_dt[0.05], rates_by_dt[0.5], delta=0.25)

        # Grace cleared immediately on dock, hyperspace, FSD charge, or SCA
        for blocker in (
            {'docked': True, 'supercruise': False},
            {'hyperspace': True, 'supercruise': False},
            {'fsd_charging': True, 'supercruise': True},
            {'sca_active': True, 'supercruise': True},
        ):
            with self.subTest(blocker=blocker):
                b = CelestialSituationBuilder()
                b.build(SafetySituationInput(now_mono=1.0, supercruise=True, fuel_scooping=True, fuel_pct=100.0))
                s_grace = b.build(SafetySituationInput(now_mono=2.0, supercruise=True, fuel_scooping=False, fuel_pct=100.0))
                self.assertTrue(s_grace.scoop_grace_active)
                s_blk = b.build(SafetySituationInput(now_mono=2.5, fuel_pct=100.0, **blocker))
                self.assertFalse(s_blk.scoop_grace_active)
                s_ret = b.build(SafetySituationInput(now_mono=3.0, supercruise=True, fuel_pct=100.0))
                self.assertFalse(s_ret.scoop_grace_active)

    def test_6_post_star_emergency_drop_normal_space_corona_tier3(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                star_sp = _mk_sphere(0.2, -0.1, 0.9, radius=0.5, body_class='star', is_danger_rgba=True)
                sit, dec = self._eval_one(
                    SafetySituationInput(
                        now_mono=20.0,
                        supercruise=False,
                        heat_pct=84.0,
                        overheating=True,
                        radar_snap=_mk_radar(star_sp),
                    )
                )
                self.assertEqual(sit.phase, FlightPhase.NORMAL_SPACE_FLIGHT)
                self.assertEqual(dec.tier, SafetyTier.EMERGENCY)
                self.assertEqual(dec.speech_event, 'emergency_corona_escape')
                self.assertTrue(dec.audio_cue_active)
                self.assertIsNotNone(dec.speech_text(lang))

    def test_7_orbital_cruise_and_glide_planetary_monitor_sole_owner(self) -> None:
        planet_sp = _mk_sphere(0.0, -0.4, 0.9, radius=0.5, body_class='planet', is_danger_rgba=True)
        nav = _mk_nav(name='Toro Extraction Exchange', type_code=LT_TYPE_SURFACE_PORT, type_token='WISE J004945 2', body_id=9)
        for phase_kwargs, expected_phase in (
            ({'supercruise': True, 'has_lat_long': True, 'orbital_cruise_active': True}, FlightPhase.ORBITAL_CRUISE),
            ({'supercruise': False, 'glide_mode': True, 'has_lat_long': True}, FlightPhase.GLIDE_AND_SURFACE),
        ):
            with self.subTest(phase=expected_phase):
                sit, dec = self._eval_one(
                    SafetySituationInput(
                        now_mono=10.0,
                        beacon_active=True,
                        heat_pct=78.0,
                        location_body='WISE J004945 2',
                        location_body_id=9,
                        nav_target=nav,
                        radar_snap=_mk_radar(planet_sp),
                        compass_snap=_mk_compass(0.0, -0.2, 0.98),
                        **phase_kwargs,
                    )
                )
                self.assertEqual(sit.phase, expected_phase)
                self.assertTrue(dec.planetary_monitor_owns_presentation)
                self.assertFalse(dec.detour_active)
                self.assertFalse(dec.audio_cue_active)
                self.assertIsNone(dec.speech_event)

    def test_8_native_body_class_never_promotes_planet_to_star(self) -> None:
        planet_danger = _mk_sphere(0.0, 0.0, 1.0, radius=0.35, body_class='planet', is_danger_rgba=True)
        nav = _mk_nav(name='Station', type_code=LT_TYPE_ORBIS_OCELLUS_STARPORT, body_id=34)

        # Warm planet (75% heat, rising) -> never promotes planet to star, no star detour
        builder = CelestialSituationBuilder()
        arbiter = CelestialSafetyArbiter()
        self._eval_one(
            SafetySituationInput(now_mono=1.0, supercruise=True, heat_pct=74.0, beacon_active=True, nav_target=nav, radar_snap=_mk_radar(planet_danger)),
            builder=builder,
            arbiter=arbiter,
        )
        sit, dec = self._eval_one(
            SafetySituationInput(now_mono=1.5, supercruise=True, heat_pct=76.0, beacon_active=True, nav_target=nav, radar_snap=_mk_radar(planet_danger)),
            builder=builder,
            arbiter=arbiter,
        )
        self.assertEqual(sit.threat_body_class, 'planet')
        self.assertNotIn('항성', dec.speech_ko or '')
        self.assertNotIn('Star', dec.speech_en or '')

        # Extreme 86% heat near planet -> thermal emergency preserves body_class='planet'
        sit_hot, dec_hot = self._eval_one(
            SafetySituationInput(now_mono=2.0, supercruise=True, heat_pct=86.0, beacon_active=True, nav_target=nav, radar_snap=_mk_radar(planet_danger)),
            builder=builder,
            arbiter=arbiter,
        )
        self.assertEqual(sit_hot.threat_body_class, 'planet')
        self.assertEqual(dec_hot.tier, SafetyTier.EMERGENCY)
        self.assertEqual(dec_hot.speech_event, 'emergency_thermal')

    def test_9_zero_tick1_slew_lie_and_hold_gating_ko_en(self) -> None:
        for lang in ('ko', 'en'):
            for dt in (0.05, 0.5):
                with self.subTest(lang=lang, dt=dt), use_language(lang):
                    builder = CelestialSituationBuilder()
                    arbiter = CelestialSafetyArbiter()
                    nav = _mk_nav(name='Far Star', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)

                    # Tick 1: star dead ahead (0, 0, 1) -> tangent is ~35+ deg off nose -> NO hold speech!
                    star_ahead = _mk_sphere(0.0, 0.0, 1.0, radius=0.40, body_class='star', is_hazard=True)
                    _, d1 = self._eval_one(
                        SafetySituationInput(
                            now_mono=0.0,
                            supercruise=True,
                            beacon_active=True,
                            target_obscured=True,
                            nav_target=nav,
                            radar_snap=_mk_radar(star_ahead),
                            compass_snap=_mk_compass(0.0, 0.0, 1.0),
                        ),
                        builder=builder,
                        arbiter=arbiter,
                    )
                    self.assertTrue(d1.detour_entered)
                    self.assertTrue(d1.detour_active)
                    self.assertIsNotNone(d1.detour_local_ruf)
                    self.assertIsNotNone(d1.detour_compass_vector)
                    self.assertFalse(d1.detour_slew_converged)
                    self.assertEqual(d1.speech_event, 'detour_enter')

                    # Before 0.8s dwell even if star moved downward (small slew error) -> hold does NOT fire!
                    star_sloped = _mk_sphere(0.0, -0.58, 0.81, radius=0.40, body_class='star', is_hazard=True)
                    _, d_early = self._eval_one(
                        SafetySituationInput(
                            now_mono=0.4,
                            supercruise=True,
                            beacon_active=True,
                            target_obscured=True,
                            nav_target=nav,
                            radar_snap=_mk_radar(star_sloped),
                            compass_snap=_mk_compass(0.0, -0.55, 0.83),
                        ),
                        builder=builder,
                        arbiter=arbiter,
                    )
                    self.assertFalse(d_early.detour_slew_converged)
                    self.assertNotEqual(d_early.speech_event, 'detour_hold')

                    # At >= 0.8s dwell with converged tangent (<= 15 deg from nose) -> detour_hold fires once!
                    t = 0.85
                    _, d_hold = self._eval_one(
                        SafetySituationInput(
                            now_mono=t,
                            supercruise=True,
                            beacon_active=True,
                            target_obscured=True,
                            nav_target=nav,
                            radar_snap=_mk_radar(star_sloped),
                            compass_snap=_mk_compass(0.0, -0.55, 0.83),
                        ),
                        builder=builder,
                        arbiter=arbiter,
                    )
                    self.assertTrue(d_hold.detour_slew_converged)
                    self.assertLessEqual(d_hold.slew_error_deg or 99.0, 15.0)
                    self.assertEqual(d_hold.speech_event, 'detour_hold')
                    self.assertEqual(d_hold.speech_text(lang), '우회 방향 유지' if lang == 'ko' else 'Hold detour direction')

                    # Subsequent ticks do not spam detour_hold repeatedly
                    _, d_next = self._eval_one(
                        SafetySituationInput(
                            now_mono=t + dt,
                            supercruise=True,
                            beacon_active=True,
                            target_obscured=True,
                            nav_target=nav,
                            radar_snap=_mk_radar(star_sloped),
                            compass_snap=_mk_compass(0.0, -0.55, 0.83),
                        ),
                        builder=builder,
                        arbiter=arbiter,
                    )
                    self.assertIsNone(d_next.speech_event)

    def test_10_geometry_driven_1_5s_occlusion_exit_no_12s_yoyo(self) -> None:
        for dt in (0.05, 0.5):
            with self.subTest(dt=dt):
                builder = CelestialSituationBuilder()
                arbiter = CelestialSafetyArbiter()
                nav = _mk_nav(name='Dest', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
                star_ahead = _mk_sphere(0.0, 0.0, 1.0, radius=0.35, body_class='star', is_hazard=True)
                star_clear = _mk_sphere(0.65, 0.0, 0.76, radius=0.15, body_class='star', is_hazard=True)

                # Enter detour at t=0
                _, d0 = self._eval_one(
                    SafetySituationInput(
                        now_mono=0.0, supercruise=True, beacon_active=True, target_obscured=True,
                        nav_target=nav, radar_snap=_mk_radar(star_ahead), compass_snap=_mk_compass(0.0, 0.0, 1.0),
                    ),
                    builder=builder, arbiter=arbiter,
                )
                self.assertTrue(d0.detour_active)

                # Still obscured well past 12s (e.g. 14s) -> MUST remain active (no fixed 12s yo-yo!)
                _, d14 = self._eval_one(
                    SafetySituationInput(
                        now_mono=14.0, supercruise=True, beacon_active=True, target_obscured=True,
                        nav_target=nav, radar_snap=_mk_radar(star_ahead), compass_snap=_mk_compass(0.0, 0.0, 1.0),
                    ),
                    builder=builder, arbiter=arbiter,
                )
                self.assertTrue(d14.detour_active)

                # Brief 1.0s clearance (< 1.5s) interrupted by re-occlusion -> resets exit timer
                for t_clear in (14.5, 15.0, 15.4):
                    _, dc = self._eval_one(
                        SafetySituationInput(
                            now_mono=t_clear, supercruise=True, beacon_active=True, target_obscured=False,
                            nav_target=nav, radar_snap=_mk_radar(star_clear), compass_snap=_mk_compass(0.0, 0.0, 1.0),
                        ),
                        builder=builder, arbiter=arbiter,
                    )
                    self.assertTrue(dc.detour_active)

                _, d_re = self._eval_one(
                    SafetySituationInput(
                        now_mono=15.6, supercruise=True, beacon_active=True, target_obscured=True,
                        nav_target=nav, radar_snap=_mk_radar(star_ahead), compass_snap=_mk_compass(0.0, 0.0, 1.0),
                    ),
                    builder=builder, arbiter=arbiter,
                )
                self.assertTrue(d_re.detour_active)

                # Continuous clearance for >= 1.5s exits cleanly with path_clear
                t = 16.0
                exited = False
                while t <= 18.0:
                    _, d_fin = self._eval_one(
                        SafetySituationInput(
                            now_mono=t, supercruise=True, beacon_active=True, target_obscured=False,
                            nav_target=nav, radar_snap=_mk_radar(star_clear), compass_snap=_mk_compass(0.0, 0.0, 1.0),
                        ),
                        builder=builder, arbiter=arbiter,
                    )
                    if d_fin.detour_exited:
                        exited = True
                        self.assertFalse(d_fin.detour_active)
                        self.assertEqual(d_fin.speech_event, 'path_clear')
                        self.assertGreaterEqual(t - 16.0, 1.5 - 1e-6)
                        break
                    self.assertTrue(d_fin.detour_active)
                    t += dt
                self.assertTrue(exited)

    def test_11_beacon_off_never_fires_detour_enter(self) -> None:
        star_ahead = _mk_sphere(0.0, 0.0, 1.0, radius=0.45, body_class='star', is_hazard=True)
        nav = _mk_nav(name='Next', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
        sit, dec = self._eval_one(
            SafetySituationInput(
                now_mono=5.0,
                supercruise=True,
                beacon_active=False,
                target_obscured=True,
                nav_target=nav,
                radar_snap=_mk_radar(star_ahead),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            )
        )
        self.assertFalse(sit.beacon_active)
        self.assertFalse(dec.detour_active)
        self.assertFalse(dec.detour_entered)
        self.assertFalse(dec.override_beacon_target)

    def test_12_rear_star_docking_sco_bypass_manual_yield_and_audio_silence_gates(self) -> None:
        # 12a. Type-9 rear-star (112..133 deg behind -> uz <= -0.37 < 0.10) is never front detour
        rear_star = _mk_sphere(0.65, -0.1, -0.75, radius=0.4, body_class='star', is_hazard=True)
        sit_rear, dec_rear = self._eval_one(
            SafetySituationInput(
                now_mono=1.0,
                supercruise=True,
                beacon_active=True,
                radar_snap=_mk_radar(rear_star),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            )
        )
        self.assertFalse(sit_rear.threat_in_front)
        self.assertFalse(dec_rear.detour_active)
        self.assertFalse(dec_rear.audio_cue_active)

        # 12b. DockingGranted releases detour pressure and resets on target change
        b_dock = CelestialSituationBuilder()
        a_dock = CelestialSafetyArbiter()
        star_front = _mk_sphere(0.0, 0.0, 1.0, radius=0.4, body_class='star', is_hazard=True)
        nav_st1 = _mk_nav(locked_id=20, name='Station A', type_code=LT_TYPE_CORIOLIS_STARPORT, body_id=34)
        nav_st2 = _mk_nav(locked_id=21, name='Station B', type_code=LT_TYPE_CORIOLIS_STARPORT, body_id=35)
        sit_dg, dec_dg = self._eval_one(
            SafetySituationInput(
                now_mono=1.0, supercruise=False, docking_granted=True, beacon_active=True,
                nav_target=nav_st1, radar_snap=_mk_radar(star_front),
            ),
            builder=b_dock, arbiter=a_dock,
        )
        self.assertTrue(sit_dg.docking_released)
        self.assertFalse(dec_dg.detour_active)
        sit_st2 = b_dock.build(SafetySituationInput(
            now_mono=2.0, supercruise=True, docking_granted=False, beacon_active=True,
            nav_target=nav_st2, radar_snap=_mk_radar(star_front),
        ))
        self.assertFalse(sit_st2.docking_released)

        # 12c. SCO overdrive caps lookahead_scale at <= 2.0
        sit_sco, dec_sco = self._eval_one(
            SafetySituationInput(
                now_mono=1.0, supercruise=True, sco_active=True, lookahead_scale=3.8,
                radar_snap=_mk_radar(star_front),
            )
        )
        self.assertEqual(sit_sco.lookahead_scale, 2.0)
        self.assertEqual(dec_sco.lookahead_scale, 2.0)

        # 12d. Left Alt + X BypassScope: arm, target/system/phase-reset clear, locked_id < 0, body_id == 0, Tier 3 override
        b_bp = CelestialSituationBuilder()
        a_bp = CelestialSafetyArbiter()
        nav_star0 = _mk_nav(locked_id=5, name='WISE J004945 A', type_code=LT_TYPE_STAR, body_id=0, system_address=_SYS_A)
        self.assertEqual(nav_star0.body_id, 0)
        sit_bp = b_bp.build(SafetySituationInput(
            now_mono=1.0, supercruise=True, beacon_active=True, target_obscured=True,
            system_address=_SYS_A, location_body='WISE J004945 A', location_body_id=0,
            nav_target=nav_star0, radar_snap=_mk_radar(star_front),
        ))
        self.assertTrue(sit_bp.is_intended_body)  # body_id == 0 preserved!
        self.assertTrue(a_bp.toggle_bypass(sit_bp))
        dec_bp = a_bp.evaluate(sit_bp)
        self.assertTrue(dec_bp.bypass_active)
        self.assertEqual(dec_bp.tier, SafetyTier.CLEAR)
        self.assertFalse(dec_bp.audio_cue_active)

        # Tier 3 emergency (>= 85% / overheating / impact_warning) still speaks brief alert when bypassed
        sit_bp_hot = b_bp.build(SafetySituationInput(
            now_mono=2.0, supercruise=True, beacon_active=True, heat_pct=86.0,
            system_address=_SYS_A, nav_target=nav_star0, radar_snap=_mk_radar(star_front),
        ))
        dec_bp_hot = a_bp.evaluate(sit_bp_hot)
        self.assertTrue(dec_bp_hot.bypass_active)
        self.assertEqual(dec_bp_hot.tier, SafetyTier.EMERGENCY)
        self.assertEqual(dec_bp_hot.speech_event, 'emergency_bypass_alert')
        self.assertFalse(dec_bp_hot.override_beacon_target)

        # Target change clears bypass automatically
        nav_other = _mk_nav(locked_id=99, name='Other Target', type_code=LT_TYPE_STAR, body_id=1, system_address=_SYS_A)
        sit_other = b_bp.build(SafetySituationInput(
            now_mono=3.0, supercruise=True, beacon_active=True, target_obscured=True,
            system_address=_SYS_A, nav_target=nav_other, radar_snap=_mk_radar(star_front),
        ))
        self.assertFalse(a_bp.is_bypassed(sit_other))

        # locked_target_id < 0 normalizes to None & matches by body_name without colliding across distinct bodies
        scope_none = BypassScope(system_address=_SYS_A, locked_target_id=-1, body_name='Planet X', phase_group='supercruise')
        self.assertIsNone(scope_none.locked_target_id)
        self.assertTrue(scope_none.matches(BypassScope(system_address=_SYS_A, locked_target_id=-1, body_name='planet x', phase_group='supercruise')))
        self.assertFalse(scope_none.matches(BypassScope(system_address=_SYS_A, locked_target_id=-1, body_name='Planet Y', phase_group='supercruise')))
        self.assertFalse(scope_none.matches(BypassScope(system_address=_SYS_B, locked_target_id=-1, body_name='Planet X', phase_group='supercruise')))
        self.assertFalse(scope_none.matches(BypassScope(system_address=_SYS_A, locked_target_id=-1, body_name='Planet X', phase_group='reset')))

        # 12e. Balanced 1.5s manual steering yield vs Assisted non-yield (20 Hz & 2 Hz, ko & en)
        for lang in ('ko', 'en'):
            for dt in (0.05, 0.5):
                with self.subTest(lang=lang, dt=dt), use_language(lang):
                    b_my = CelestialSituationBuilder()
                    a_my = CelestialSafetyArbiter()
                    nav_sys = _mk_nav(locked_id=50, name='Jump', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
                    t = 0.0
                    _, d_enter = self._eval_one(
                        SafetySituationInput(
                            now_mono=t, supercruise=True, beacon_active=True, target_obscured=True,
                            nav_target=nav_sys, radar_snap=_mk_radar(star_front), compass_snap=_mk_compass(0.0, 0.0, 1.0),
                        ),
                        cfg=GuardConfig(celestial_guard_mode='balanced'), builder=b_my, arbiter=a_my,
                    )
                    self.assertTrue(d_enter.detour_active)
                    yielded_dec = None
                    t += dt
                    while t <= 2.5:
                        _, dm = self._eval_one(
                            SafetySituationInput(
                                now_mono=t, supercruise=True, beacon_active=True, target_obscured=True,
                                manual_steering_toward_threat=True,
                                nav_target=nav_sys, radar_snap=_mk_radar(star_front), compass_snap=_mk_compass(0.0, 0.0, 1.0),
                            ),
                            cfg=GuardConfig(celestial_guard_mode='balanced'), builder=b_my, arbiter=a_my,
                        )
                        if dm.manual_steering_yielded:
                            yielded_dec = dm
                            break
                        t += dt
                    self.assertIsNotNone(yielded_dec)
                    assert yielded_dec is not None
                    self.assertEqual(yielded_dec.tier, SafetyTier.AWARENESS)
                    self.assertFalse(yielded_dec.detour_active)
                    self.assertEqual(yielded_dec.speech_text(lang), '직접 조종 유지' if lang == 'ko' else 'Keeping manual steering')

                    # Assisted mode never auto-yields on manual steering
                    b_as = CelestialSituationBuilder()
                    a_as = CelestialSafetyArbiter()
                    for step in range(int(round(2.5 / dt)) + 1):
                        _, da = self._eval_one(
                            SafetySituationInput(
                                now_mono=step * dt, supercruise=True, beacon_active=True, target_obscured=True,
                                manual_steering_toward_threat=True,
                                nav_target=nav_sys, radar_snap=_mk_radar(star_front), compass_snap=_mk_compass(0.0, 0.0, 1.0),
                            ),
                            cfg=GuardConfig(celestial_guard_mode='assisted'), builder=b_as, arbiter=a_as,
                        )
                        self.assertFalse(da.manual_steering_yielded)
                        self.assertTrue(da.detour_active)

        # 12f. Zero false audio gates & mode/policy axes
        silence_cases = [
            ('docked', {'docked': True}, GuardConfig()),
            ('landed', {'landed': True}, GuardConfig()),
            ('hyperspace', {'hyperspace': True}, GuardConfig()),
            ('menu_gui_focus', {'supercruise': True, 'gui_focus': 2}, GuardConfig()),
            ('unfocused', {'supercruise': True, 'window_focused': False}, GuardConfig()),
            ('dashboard_open', {'supercruise': True, 'dashboard_open': True}, GuardConfig()),
            ('sca', {'supercruise': True, 'sca_active': True}, GuardConfig()),
            ('docking_computer_normal', {'supercruise': False, 'docking_computer_active': True}, GuardConfig()),
            ('audio_off', {'supercruise': True}, GuardConfig(celestial_audio_mode='off')),
            ('audio_emergency_only_on_tier2', {'supercruise': True}, GuardConfig(celestial_audio_mode='emergency_only')),
            ('guard_off', {'supercruise': True}, GuardConfig(celestial_guard_mode='off')),
        ]
        nav_sys = _mk_nav(locked_id=60, name='Jump', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
        for label, kw, cfg in silence_cases:
            with self.subTest(silence=label):
                _, dec_s = self._eval_one(
                    SafetySituationInput(
                        now_mono=1.0,
                        beacon_active=True,
                        target_obscured=True,
                        nav_target=nav_sys,
                        radar_snap=_mk_radar(star_front),
                        compass_snap=_mk_compass(0.0, 0.0, 1.0),
                        **kw,
                    ),
                    cfg=cfg,
                )
                self.assertFalse(dec_s.audio_cue_active, msg=label)

        # alert_only and beacon_detour_policy='never' never enter Tier 2 detour
        for cfg in (
            GuardConfig(celestial_guard_mode='alert_only'),
            GuardConfig(beacon_detour_policy='never'),
            GuardConfig(beacon_detour_policy='emergency_only'),
        ):
            _, dec_nd = self._eval_one(
                SafetySituationInput(
                    now_mono=1.0, supercruise=True, beacon_active=True, target_obscured=True,
                    nav_target=nav_sys, radar_snap=_mk_radar(star_front), compass_snap=_mk_compass(0.0, 0.0, 1.0),
                ),
                cfg=cfg,
            )
            self.assertFalse(dec_nd.detour_active)

    def test_13_gate2_regressions(self) -> None:
        # 1. Flanking star on ORBITAL_STATION_APPROACH must NOT emit close_star_flanking in
        #    SCA, FSD_CHARGING, SCOOPING, docking_released, or when star is behind (uz <= 0.10).
        nav_station = _mk_nav(name='Station', type_code=LT_TYPE_ORBIS_OCELLUS_STARPORT, body_id=34)
        flank_star = _mk_sphere(0.42, 0.0, 0.90, radius=0.17, body_class='star', is_hazard=True)
        rear_flank_star = _mk_sphere(0.95, 0.0, 0.05, radius=0.17, body_class='star', is_hazard=True)
        no_flank_cases = [
            ('sca', {'sca_active': True}, flank_star),
            ('fsd_charging', {'fsd_charging': True}, flank_star),
            ('scooping', {'fuel_scooping': True, 'fuel_pct': 80.0}, flank_star),
            ('docking_released', {'docking_granted': True}, flank_star),
            ('rear_star', {}, rear_flank_star),
        ]
        for label, kw, sphere in no_flank_cases:
            with self.subTest(case=label):
                _, dec = self._eval_one(
                    SafetySituationInput(
                        now_mono=1.0,
                        supercruise=True,
                        beacon_active=True,
                        heat_pct=55.0,
                        system_address=_SYS_A,
                        nav_target=nav_station,
                        radar_snap=_mk_radar(sphere),
                        compass_snap=_mk_compass(0.0, 0.0, 1.0),
                        **kw,
                    )
                )
                self.assertEqual(dec.tier, SafetyTier.CLEAR)
                self.assertNotEqual(dec.reason, 'close_star_flanking')
                self.assertIsNone(dec.speech_event)

        # 2. _extract_sphere_metrics: zero (0,0,0) vector with distance_norm=1.0 -> threat_present=False;
        #    mismatching distance_norm=0.5 with (0,0,1.0) -> unit threat_local_ruf=(0.0, 0.0, 1.0)
        zero_sp = replace(_mk_sphere(0.0, 0.0, 1.0, body_class='star'), x=0.0, y=0.0, z=0.0, distance_norm=1.0)
        sit_zero = CelestialSituationBuilder().build(
            SafetySituationInput(now_mono=1.0, supercruise=True, radar_snap=_mk_radar(zero_sp))
        )
        self.assertFalse(sit_zero.threat_present)

        mismatch_sp = replace(_mk_sphere(0.0, 0.0, 1.0, body_class='star'), distance_norm=0.5)
        sit_mm = CelestialSituationBuilder().build(
            SafetySituationInput(now_mono=1.0, supercruise=True, radar_snap=_mk_radar(mismatch_sp))
        )
        self.assertTrue(sit_mm.threat_present)
        self.assertEqual(sit_mm.threat_local_ruf, (0.0, 0.0, 1.0))
        self.assertAlmostEqual(sit_mm.threat_uz, 1.0, places=6)

        # 3. _manual_yielded resets on target name change (Target A -> Target B) even when
        #    locked_target_id == -1 (None) and location_body stays constant ('Sol').
        star_front = _mk_sphere(0.0, 0.0, 1.0, radius=0.40, body_class='star', is_hazard=True)
        nav_a = _mk_nav(locked_id=-1, name='Target A', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
        nav_b = _mk_nav(locked_id=-1, name='Target B', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
        b_my = CelestialSituationBuilder()
        a_my = CelestialSafetyArbiter()
        self._eval_one(
            SafetySituationInput(
                now_mono=0.0, supercruise=True, beacon_active=True, target_obscured=True,
                system_address=_SYS_A, location_body='Sol',
                nav_target=nav_a, radar_snap=_mk_radar(star_front), compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b_my, arbiter=a_my,
        )
        self._eval_one(
            SafetySituationInput(
                now_mono=0.1, supercruise=True, beacon_active=True, target_obscured=True,
                manual_steering_toward_threat=True, system_address=_SYS_A, location_body='Sol',
                nav_target=nav_a, radar_snap=_mk_radar(star_front), compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b_my, arbiter=a_my,
        )
        _, d_yield = self._eval_one(
            SafetySituationInput(
                now_mono=1.7, supercruise=True, beacon_active=True, target_obscured=True,
                manual_steering_toward_threat=True, system_address=_SYS_A, location_body='Sol',
                nav_target=nav_a, radar_snap=_mk_radar(star_front), compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b_my, arbiter=a_my,
        )
        self.assertTrue(d_yield.manual_steering_yielded)
        self.assertFalse(d_yield.detour_active)

        # Switching to Target B (locked_target_id still -1, location_body still 'Sol') clears yield & enters detour
        _, d_b = self._eval_one(
            SafetySituationInput(
                now_mono=1.8, supercruise=True, beacon_active=True, target_obscured=True,
                system_address=_SYS_A, location_body='Sol',
                nav_target=nav_b, radar_snap=_mk_radar(star_front), compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b_my, arbiter=a_my,
        )
        self.assertTrue(d_b.detour_active)
        self.assertTrue(d_b.detour_entered)

        # 4. ORBITAL_CRUISE with is_intended_body=False and planet/unknown body during Tier 3 overheat
        #    keeps emergency_thermal alert + audio active; is_intended_body=True keeps PlanetaryFlightMonitor sole owner.
        nav_jump = _mk_nav(name='Next System', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
        for bcls in ('planet', 'unknown'):
            with self.subTest(body_class=bcls):
                sp = _mk_sphere(0.0, -0.3, 0.95, radius=0.45, body_class=bcls, is_danger_rgba=True)
                sit_orb, dec_orb = self._eval_one(
                    SafetySituationInput(
                        now_mono=10.0,
                        supercruise=True,
                        has_lat_long=True,
                        orbital_cruise_active=True,
                        heat_pct=86.0,
                        overheating=True,
                        beacon_active=True,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(sp),
                    )
                )
                self.assertEqual(sit_orb.phase, FlightPhase.ORBITAL_CRUISE)
                self.assertFalse(sit_orb.is_intended_body)
                self.assertEqual(dec_orb.tier, SafetyTier.EMERGENCY)
                self.assertFalse(dec_orb.planetary_monitor_owns_presentation)
                self.assertEqual(dec_orb.speech_event, 'emergency_thermal')
                self.assertTrue(dec_orb.audio_cue_active)

        nav_land = _mk_nav(name='Surface Port', type_code=LT_TYPE_SURFACE_PORT, type_token='Planet A', body_id=9)
        sp_land = _mk_sphere(0.0, -0.3, 0.95, radius=0.45, body_class='planet', is_danger_rgba=True)
        sit_land, dec_land = self._eval_one(
            SafetySituationInput(
                now_mono=10.0,
                supercruise=True,
                has_lat_long=True,
                orbital_cruise_active=True,
                heat_pct=86.0,
                overheating=True,
                beacon_active=True,
                location_body='Planet A',
                location_body_id=9,
                nav_target=nav_land,
                radar_snap=_mk_radar(sp_land),
            )
        )
        self.assertTrue(sit_land.is_intended_body)
        self.assertTrue(dec_land.planetary_monitor_owns_presentation)
        self.assertFalse(dec_land.audio_cue_active)
        self.assertIsNone(dec_land.speech_event)

    def test_14_pr320_review_regressions(self) -> None:
        # 1. Rear (uz <= -0.65) Tier 3 thermal/corona emergencies (normal and bypassed) -> forward_clear
        for lang in ('ko', 'en'):
            for xyz in ((0.2, 0.0, -0.98), (0.0, 0.0, -1.0)):
                for sc in (False, True):
                    for bypassed in (False, True):
                        with self.subTest(lang=lang, xyz=xyz, supercruise=sc, bypassed=bypassed), use_language(lang):
                            b = CelestialSituationBuilder()
                            a = CelestialSafetyArbiter()
                            rear_star = _mk_sphere(*xyz, radius=0.45, body_class='star', is_danger_rgba=True)
                            nav = _mk_nav(locked_id=70, name='Target', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
                            if bypassed:
                                sit_arm = b.build(SafetySituationInput(
                                    now_mono=1.0, supercruise=sc, beacon_active=True,
                                    system_address=_SYS_A, nav_target=nav, radar_snap=_mk_radar(rear_star),
                                ))
                                self.assertTrue(a.toggle_bypass(sit_arm))
                            _, dec = self._eval_one(
                                SafetySituationInput(
                                    now_mono=2.0,
                                    supercruise=sc,
                                    heat_pct=86.0,
                                    overheating=True,
                                    beacon_active=True,
                                    system_address=_SYS_A,
                                    nav_target=nav,
                                    radar_snap=_mk_radar(rear_star),
                                ),
                                builder=b,
                                arbiter=a,
                            )
                            self.assertEqual(dec.bypass_active, bypassed)
                            self.assertEqual(dec.tier, SafetyTier.EMERGENCY)
                            self.assertEqual(dec.detour_local_ruf, (0.0, 0.0, 1.0))
                            self.assertEqual(dec.detour_direction_code, 'forward_clear')
                            self.assertIsNotNone(dec.speech_text(lang))

        # 2. Abeam star on the right (0.985, 0.0, -0.174) Tier 3 emergency -> steer left & forward, negative audio_pan
        abeam_star = _mk_sphere(0.985, 0.0, -0.174, radius=0.45, body_class='star', is_danger_rgba=True)
        _, dec_ab = self._eval_one(
            SafetySituationInput(
                now_mono=5.0,
                supercruise=False,
                heat_pct=86.0,
                overheating=True,
                radar_snap=_mk_radar(abeam_star),
            )
        )
        self.assertEqual(dec_ab.tier, SafetyTier.EMERGENCY)
        assert dec_ab.detour_local_ruf is not None
        self.assertLess(dec_ab.detour_local_ruf[0], 0.0)
        self.assertGreater(dec_ab.detour_local_ruf[2], 0.35)
        self.assertEqual(dec_ab.detour_direction_code, 'left')
        self.assertTrue(dec_ab.audio_cue_active)
        self.assertLess(dec_ab.audio_pan, 0.0)

        # 3. hot_now (heat_pct >= 70.0 / overheating) with harmless front planet + rear star -> selects rear star
        front_planet = _mk_sphere(0.0, 0.0, 1.0, radius=0.45, body_class='planet', is_danger_rgba=False)
        rear_star_hot = _mk_sphere(0.1, 0.0, -0.95, radius=0.35, body_class='star', is_danger_rgba=False)
        for heat, ovh in ((72.0, False), (60.0, True)):
            with self.subTest(heat=heat, overheating=ovh):
                sit_hot = CelestialSituationBuilder().build(
                    SafetySituationInput(
                        now_mono=3.0,
                        supercruise=True,
                        heat_pct=heat,
                        overheating=ovh,
                        radar_snap=_mk_radar(front_planet, rear_star_hot),
                    )
                )
                self.assertEqual(sit_hot.threat_body_class, 'star')

        # 4. Planetary-owned ORBITAL_CRUISE overheat tick followed within 1s by aborted landing/target change
        #    does NOT consume emergency speech cooldown.
        b_cd = CelestialSituationBuilder()
        a_cd = CelestialSafetyArbiter()
        nav_land = _mk_nav(locked_id=80, name='Surface Port', type_code=LT_TYPE_SURFACE_PORT, type_token='Planet A', body_id=9)
        nav_jump = _mk_nav(locked_id=81, name='Escape System', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
        sp_planet = _mk_sphere(0.0, -0.3, 0.95, radius=0.45, body_class='planet', is_danger_rgba=True)

        _, d_orb = self._eval_one(
            SafetySituationInput(
                now_mono=10.0,
                supercruise=True,
                has_lat_long=True,
                orbital_cruise_active=True,
                heat_pct=86.0,
                overheating=True,
                beacon_active=True,
                location_body='Planet A',
                location_body_id=9,
                nav_target=nav_land,
                radar_snap=_mk_radar(sp_planet),
            ),
            builder=b_cd,
            arbiter=a_cd,
        )
        self.assertTrue(d_orb.planetary_monitor_owns_presentation)
        self.assertIsNone(d_orb.speech_event)

        _, d_abort = self._eval_one(
            SafetySituationInput(
                now_mono=10.5,
                supercruise=True,
                has_lat_long=True,
                orbital_cruise_active=True,
                heat_pct=86.0,
                overheating=True,
                beacon_active=True,
                location_body='Planet A',
                location_body_id=9,
                nav_target=nav_jump,
                radar_snap=_mk_radar(sp_planet),
            ),
            builder=b_cd,
            arbiter=a_cd,
        )
        self.assertFalse(d_abort.planetary_monitor_owns_presentation)
        self.assertEqual(d_abort.tier, SafetyTier.EMERGENCY)
        self.assertEqual(d_abort.speech_event, 'emergency_thermal')
        self.assertTrue(d_abort.audio_cue_active)

    def test_15_eq_pegasi_star_exclusion_and_stale_full_tank_scoop(self) -> None:
        # 1. EQ Pegasi Mandalay replay: low heat (53%), full tank (100%), latched ScoopingFuel=True,
        #    star danger_rgba with angular radius ~19.9 deg.
        rad = math.sin(math.radians(19.9))
        star_safe = _mk_sphere(
            -math.sin(math.radians(40.2)), 0.0, math.cos(math.radians(40.2)),
            radius=rad, body_class='star', is_danger_rgba=True, is_hazard=True,
        )
        star_close = _mk_sphere(
            -math.sin(math.radians(24.0)), 0.0, math.cos(math.radians(24.0)),
            radius=rad, body_class='star', is_danger_rgba=True, is_hazard=True,
        )
        nav_jump = _mk_nav(locked_id=91, name='Next System', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                sit_ok, dec_ok = self._eval_one(
                    SafetySituationInput(
                        now_mono=1.0,
                        supercruise=True,
                        fuel_scooping=True,
                        fuel_pct=100.0,
                        heat_pct=53.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_safe),
                    )
                )
                self.assertAlmostEqual(sit_ok.threat_clearance_deg, 20.3, delta=0.5)
                self.assertEqual(dec_ok.tier, SafetyTier.CLEAR)

                sit_bad, dec_bad = self._eval_one(
                    SafetySituationInput(
                        now_mono=2.0,
                        supercruise=True,
                        fuel_scooping=True,
                        fuel_pct=100.0,
                        heat_pct=53.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_close),
                    )
                )
                self.assertAlmostEqual(sit_bad.threat_clearance_deg, 4.1, delta=0.5)
                self.assertEqual(dec_bad.tier, SafetyTier.EMERGENCY)
                self.assertEqual(dec_bad.reason, 'star_exclusion_imminent')
                self.assertEqual(dec_bad.speech_event, 'emergency_star_exclusion')
                spoken = dec_bad.speech_text(lang) or ''
                if lang == 'ko':
                    self.assertIn('항성 근접 위험', spoken)
                    self.assertNotIn('열 위험', spoken)
                else:
                    self.assertIn('Star exclusion danger', spoken)
                    self.assertNotIn('Heat danger', spoken)

                # Bypassed ship still gets non-coercive star exclusion emergency alert without beacon hijack.
                b_bp = CelestialSituationBuilder()
                a_bp = CelestialSafetyArbiter()
                sit_arm = b_bp.build(SafetySituationInput(
                    now_mono=1.0, supercruise=True, beacon_active=True,
                    fuel_scooping=True, fuel_pct=100.0, heat_pct=53.0,
                    system_address=_SYS_A, nav_target=nav_jump, radar_snap=_mk_radar(star_safe),
                ))
                self.assertTrue(a_bp.toggle_bypass(sit_arm))
                _, dec_bp = self._eval_one(
                    SafetySituationInput(
                        now_mono=2.0, supercruise=True, beacon_active=True,
                        fuel_scooping=True, fuel_pct=100.0, heat_pct=53.0,
                        system_address=_SYS_A, nav_target=nav_jump, radar_snap=_mk_radar(star_close),
                    ),
                    builder=b_bp, arbiter=a_bp,
                )
                self.assertTrue(dec_bp.bypass_active)
                self.assertEqual(dec_bp.tier, SafetyTier.EMERGENCY)
                self.assertFalse(dec_bp.detour_active)
                self.assertFalse(dec_bp.override_beacon_target)
                bp_spoken = dec_bp.speech_text(lang) or ''
                if lang == 'ko':
                    self.assertIn('항성 근접 경보', bp_spoken)
                    self.assertNotIn('과열 경보', bp_spoken)
                else:
                    self.assertIn('star exclusion alert', bp_spoken)
                    self.assertNotIn('overheat alert', bp_spoken)

        # 2. Planet with is_danger_rgba=True at clearance ~4.1 deg must NOT trigger star_exclusion_imminent.
        planet_close = _mk_sphere(
            -math.sin(math.radians(24.0)), 0.0, math.cos(math.radians(24.0)),
            radius=rad, body_class='planet', is_danger_rgba=True, is_hazard=False,
        )
        _, dec_pl = self._eval_one(
            SafetySituationInput(
                now_mono=2.0,
                supercruise=True,
                fuel_pct=100.0,
                heat_pct=53.0,
                system_address=_SYS_A,
                nav_target=nav_jump,
                radar_snap=_mk_radar(planet_close),
            )
        )
        self.assertNotEqual(dec_pl.reason, 'star_exclusion_imminent')
        self.assertNotEqual(dec_pl.tier, SafetyTier.EMERGENCY)

        # 2b. Non-crimson star (is_hazard=True, is_danger_rgba=False) stays Tier 2 detour, not Tier 3 exclusion.
        star_non_danger = _mk_sphere(
            0.0, 0.0, 1.0,
            radius=0.40, body_class='star', is_danger_rgba=False, is_hazard=True,
        )
        _, dec_nd = self._eval_one(
            SafetySituationInput(
                now_mono=2.0,
                supercruise=True,
                beacon_active=True,
                heat_pct=53.0,
                system_address=_SYS_A,
                nav_target=nav_jump,
                radar_snap=_mk_radar(star_non_danger),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            )
        )
        self.assertEqual(dec_nd.tier, SafetyTier.ADVISORY_DETOUR)
        self.assertNotEqual(dec_nd.reason, 'star_exclusion_imminent')

        # 3. Full tank with latched ScoopingFuel=True and fuel_scoop_rate_active=False exits SUPERCRUISE_SCOOPING after 8s grace.
        b_sc = CelestialSituationBuilder()
        s_active = b_sc.build(SafetySituationInput(
            now_mono=10.0, supercruise=True, fuel_scooping=True, fuel_scoop_rate_active=True, fuel_pct=98.0,
        ))
        self.assertEqual(s_active.phase, FlightPhase.SUPERCRUISE_SCOOPING)
        s_grace = b_sc.build(SafetySituationInput(
            now_mono=11.0, supercruise=True, fuel_scooping=True, fuel_scoop_rate_active=False, fuel_pct=100.0,
        ))
        self.assertEqual(s_grace.phase, FlightPhase.SUPERCRUISE_SCOOPING)
        self.assertTrue(s_grace.scoop_grace_active)
        s_after = b_sc.build(SafetySituationInput(
            now_mono=19.5, supercruise=True, fuel_scooping=True, fuel_scoop_rate_active=False, fuel_pct=100.0,
        ))
        self.assertFalse(s_after.scoop_grace_active)
        self.assertEqual(s_after.phase, FlightPhase.SUPERCRUISE_CRUISE)

        # Backward compat: fuel_scoop_rate_active=None keeps fuel_scooping=True in SUPERCRUISE_SCOOPING.
        s_none = b_sc.build(SafetySituationInput(
            now_mono=20.0, supercruise=True, fuel_scooping=True, fuel_scoop_rate_active=None, fuel_pct=100.0,
        ))
        self.assertEqual(s_none.phase, FlightPhase.SUPERCRUISE_SCOOPING)

        # 4. Impact warning during SUPERCRUISE_SCOOPING escalates to EMERGENCY.
        _, dec_imp = self._eval_one(
            SafetySituationInput(
                now_mono=3.0, supercruise=True, fuel_scooping=True, fuel_pct=80.0, heat_pct=55.0,
                impact_warning=True, radar_snap=_mk_radar(star_safe),
            )
        )
        self.assertEqual(dec_imp.tier, SafetyTier.EMERGENCY)
        self.assertEqual(dec_imp.reason, 'impact_warning')

        # 5. ORBITAL_CRUISE / GLIDE_AND_SURFACE must NOT trigger star_exclusion_imminent.
        for kw in (
            {'supercruise': True, 'has_lat_long': True, 'orbital_cruise_active': True},
            {'supercruise': False, 'glide_mode': True, 'has_lat_long': True},
        ):
            with self.subTest(phase_kw=kw):
                _, dec_orb = self._eval_one(
                    SafetySituationInput(
                        now_mono=4.0, heat_pct=53.0, system_address=_SYS_A,
                        nav_target=nav_jump, radar_snap=_mk_radar(star_close), **kw,
                    )
                )
                self.assertNotEqual(dec_orb.reason, 'star_exclusion_imminent')
                self.assertEqual(dec_orb.tier, SafetyTier.CLEAR)

    def test_16_star_exclusion_uses_nose_clearance_not_target_occlusion(self) -> None:
        rad = math.sin(math.radians(19.9))
        star_40 = _mk_sphere(
            -math.sin(math.radians(40.2)), 0.0, math.cos(math.radians(40.2)),
            radius=rad, body_class='star', is_danger_rgba=True, is_hazard=True,
        )
        star_60 = _mk_sphere(
            -math.sin(math.radians(60.0)), 0.0, math.cos(math.radians(60.0)),
            radius=rad, body_class='star', is_danger_rgba=True, is_hazard=True,
        )
        star_24 = _mk_sphere(
            -math.sin(math.radians(24.0)), 0.0, math.cos(math.radians(24.0)),
            radius=rad, body_class='star', is_danger_rgba=True, is_hazard=True,
        )
        nav_jump = _mk_nav(locked_id=95, name='Jump Behind Star', type_code=LT_TYPE_NEARBY_SYSTEM, body_id=0, system_address=_SYS_B)
        cmp_behind_40 = _mk_compass(-math.sin(math.radians(40.2)), 0.0, math.cos(math.radians(40.2)))
        cmp_behind_60 = _mk_compass(-math.sin(math.radians(60.0)), 0.0, math.cos(math.radians(60.0)))
        cmp_behind_24 = _mk_compass(-math.sin(math.radians(24.0)), 0.0, math.cos(math.radians(24.0)))

        # 1. Safe scooping at 40.2 deg off-axis (nose_clear=+20.3 deg) with target occluded directly behind star.
        sit_sc, dec_sc = self._eval_one(
            SafetySituationInput(
                now_mono=1.0,
                supercruise=True,
                fuel_scooping=True,
                fuel_pct=100.0,
                heat_pct=53.0,
                beacon_active=True,
                system_address=_SYS_A,
                nav_target=nav_jump,
                radar_snap=_mk_radar(star_40),
                compass_snap=cmp_behind_40,
            )
        )
        self.assertLess(sit_sc.threat_clearance_deg, 0.0)
        self.assertGreater(sit_sc.threat_off_axis_deg - sit_sc.threat_angular_radius_deg, 19.0)
        self.assertEqual(dec_sc.tier, SafetyTier.CLEAR)
        self.assertNotEqual(dec_sc.reason, 'star_exclusion_imminent')

        # 2. SUPERCRUISE_CRUISE turned 60 deg away (nose_clear=+40.1 deg) with occluded target stays ADVISORY_DETOUR
        #    and allows balanced 1.5s manual_steering_yield.
        b_my = CelestialSituationBuilder()
        a_my = CelestialSafetyArbiter()
        _, dec_detour = self._eval_one(
            SafetySituationInput(
                now_mono=0.0,
                supercruise=True,
                beacon_active=True,
                heat_pct=53.0,
                system_address=_SYS_A,
                nav_target=nav_jump,
                radar_snap=_mk_radar(star_60),
                compass_snap=cmp_behind_60,
            ),
            builder=b_my,
            arbiter=a_my,
        )
        self.assertEqual(dec_detour.tier, SafetyTier.ADVISORY_DETOUR)
        self.assertTrue(dec_detour.detour_active)
        self.assertNotEqual(dec_detour.reason, 'star_exclusion_imminent')

        self._eval_one(
            SafetySituationInput(
                now_mono=0.1,
                supercruise=True,
                beacon_active=True,
                heat_pct=53.0,
                manual_steering_toward_threat=True,
                system_address=_SYS_A,
                nav_target=nav_jump,
                radar_snap=_mk_radar(star_60),
                compass_snap=cmp_behind_60,
            ),
            builder=b_my,
            arbiter=a_my,
        )
        _, dec_yield = self._eval_one(
            SafetySituationInput(
                now_mono=1.7,
                supercruise=True,
                beacon_active=True,
                heat_pct=53.0,
                manual_steering_toward_threat=True,
                system_address=_SYS_A,
                nav_target=nav_jump,
                radar_snap=_mk_radar(star_60),
                compass_snap=cmp_behind_60,
            ),
            builder=b_my,
            arbiter=a_my,
        )
        self.assertTrue(dec_yield.manual_steering_yielded)
        self.assertEqual(dec_yield.tier, SafetyTier.AWARENESS)

        # 3. Bypassed at 60 deg off-axis (nose_clear=+40.1 deg) stays CLEAR; turning nose to 24 deg (nose_clear=+4.1 deg) alerts.
        b_bp = CelestialSituationBuilder()
        a_bp = CelestialSafetyArbiter()
        sit_arm = b_bp.build(SafetySituationInput(
            now_mono=1.0, supercruise=True, beacon_active=True, heat_pct=53.0,
            system_address=_SYS_A, nav_target=nav_jump, radar_snap=_mk_radar(star_60), compass_snap=cmp_behind_60,
        ))
        self.assertTrue(a_bp.toggle_bypass(sit_arm))
        dec_bp_safe = a_bp.evaluate(sit_arm)
        self.assertTrue(dec_bp_safe.bypass_active)
        self.assertEqual(dec_bp_safe.tier, SafetyTier.CLEAR)
        self.assertEqual(dec_bp_safe.reason, 'bypassed')

        _, dec_bp_close = self._eval_one(
            SafetySituationInput(
                now_mono=2.0, supercruise=True, beacon_active=True, heat_pct=53.0,
                system_address=_SYS_A, nav_target=nav_jump, radar_snap=_mk_radar(star_24), compass_snap=cmp_behind_24,
            ),
            builder=b_bp,
            arbiter=a_bp,
        )
        self.assertTrue(dec_bp_close.bypass_active)
        self.assertEqual(dec_bp_close.tier, SafetyTier.EMERGENCY)
        self.assertEqual(dec_bp_close.reason, 'bypassed_emergency_alert')

    def test_17_behind_planet_orbital_station_and_ring_drop_detours(self) -> None:
        nav_coriolis = _mk_nav(
            locked_id=101,
            name='Obscured Coriolis',
            type_code=LT_TYPE_CORIOLIS_STARPORT,
            body_id=12,
        )
        nav_ring = _mk_nav(
            locked_id=102,
            name='Planetary Ring',
            type_code=LT_TYPE_RING_OR_BELT,
            body_id=13,
        )
        planet_ahead = _mk_sphere(0.0, 0.0, 1.0, radius=0.40, body_class='planet', is_danger_rgba=False)
        off_axis_star = _mk_sphere(0.85, 0.0, 0.52, radius=0.15, body_class='star', is_danger_rgba=True, is_hazard=True)
        planet_clear = _mk_sphere(0.82, 0.0, 0.57, radius=0.15, body_class='planet', is_danger_rgba=False)

        # 1. Orbital station behind non-danger planet (target_obscured=True) -> planet_body detour.
        for lang in ('ko', 'en'):
            with self.subTest(case='station_behind_planet', lang=lang), use_language(lang):
                sit, dec = self._eval_one(
                    SafetySituationInput(
                        now_mono=1.0,
                        supercruise=True,
                        beacon_active=True,
                        target_obscured=True,
                        system_address=_SYS_A,
                        nav_target=nav_coriolis,
                        radar_snap=_mk_radar(planet_ahead),
                        compass_snap=_mk_compass(0.0, 0.0, 1.0),
                    )
                )
                self.assertEqual(sit.target_intent, TargetIntent.ORBITAL_STATION_APPROACH)
                self.assertFalse(sit.is_intended_body)
                self.assertTrue(sit.target_obscured)
                self.assertEqual(dec.tier, SafetyTier.ADVISORY_DETOUR)
                self.assertEqual(dec.reason, 'target_obscured')
                self.assertTrue(dec.detour_active)
                self.assertTrue(dec.override_beacon_target)
                self.assertIsNotNone(dec.speech_text(lang))

                router = EnhancedBeaconRouter()
                sol = build_solution_from_safety_decision(
                    router,
                    compass_snap=_mk_compass(0.0, 0.0, 1.0),
                    base_goal=(0.0, 1.0, 0.0),
                    has_dest=True,
                    colliders=[],
                    safety_decision=dec,
                    safety_situation=sit,
                    lookahead_scale=1.0,
                    has_native_tele=True,
                    safe_disengage_now=False,
                    speed_too_fast_now=False,
                    nav_dist_now=120_000.0,
                    nav_eta_now=15.0,
                    heat_pct=45.0,
                    recent_jump_arrival=False,
                    now=1.0,
                )
                self.assertTrue(sol.detour_active)
                self.assertEqual(sol.detour_kind, 'planet_body')

        # 2. Blocking non-danger planet + off-axis front star with target_obscured=True -> picks planet, not star.
        sit_pick, dec_pick = self._eval_one(
            SafetySituationInput(
                now_mono=2.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=True,
                heat_pct=45.0,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(off_axis_star, planet_ahead),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            )
        )
        self.assertEqual(sit_pick.threat_body_class, 'planet')
        self.assertFalse(sit_pick.is_intended_body)
        self.assertEqual(dec_pick.tier, SafetyTier.ADVISORY_DETOUR)
        self.assertEqual(dec_pick.reason, 'target_obscured')

        # 3. Mid-detour 12s TTL expiry (target_obscured turns False while threat_clearance_deg < exit_margin_deg)
        #    holds detour until limb clearance >= exit_margin_deg for _OCCLUSION_EXIT_HOLD_S (1.5s).
        b_ttl = CelestialSituationBuilder()
        a_ttl = CelestialSafetyArbiter()
        sit_enter, dec_enter = self._eval_one(
            SafetySituationInput(
                now_mono=0.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=True,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(planet_ahead),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b_ttl,
            arbiter=a_ttl,
        )
        self.assertTrue(dec_enter.detour_active)
        self.assertEqual(dec_enter.reason, 'target_obscured')

        # At t=12.1s, TTL expires (target_obscured=False) while planet is still ahead (clearance < exit_margin_deg)
        sit_ttl, dec_ttl = self._eval_one(
            SafetySituationInput(
                now_mono=12.1,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(planet_ahead),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b_ttl,
            arbiter=a_ttl,
        )
        self.assertTrue(sit_ttl.is_intended_body)
        self.assertLess(sit_ttl.threat_clearance_deg, 10.0)
        self.assertTrue(dec_ttl.detour_active)
        self.assertEqual(dec_ttl.tier, SafetyTier.ADVISORY_DETOUR)
        self.assertFalse(dec_ttl.detour_exited)

        # Limb clears (planet_clear: off_axis ~55 deg, ang_rad ~8.6 deg, clearance ~46 deg >= exit_margin_deg)
        # Holds until >= 1.5s continuous clearance, then exits cleanly with path_clear.
        _, dec_hold = self._eval_one(
            SafetySituationInput(
                now_mono=13.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(planet_clear),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b_ttl,
            arbiter=a_ttl,
        )
        self.assertTrue(dec_hold.detour_active)

        _, dec_still_hold = self._eval_one(
            SafetySituationInput(
                now_mono=14.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(planet_clear),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b_ttl,
            arbiter=a_ttl,
        )
        self.assertTrue(dec_still_hold.detour_active)

        _, dec_exit = self._eval_one(
            SafetySituationInput(
                now_mono=14.6,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(planet_clear),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b_ttl,
            arbiter=a_ttl,
        )
        self.assertFalse(dec_exit.detour_active)
        self.assertTrue(dec_exit.detour_exited)
        self.assertEqual(dec_exit.speech_event, 'path_clear')

        # 4. Orbital station in front of non-danger planet (target_obscured=False, impact_warning=False) -> CLEAR.
        sit_front, dec_front = self._eval_one(
            SafetySituationInput(
                now_mono=5.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                impact_warning=False,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(planet_ahead),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            )
        )
        self.assertTrue(sit_front.is_intended_body)
        self.assertFalse(sit_front.target_obscured)
        self.assertEqual(dec_front.tier, SafetyTier.CLEAR)
        self.assertFalse(dec_front.detour_active)

        # 5. Orbital station and RING_OR_RES_DROP with impact_warning=True -> SafetyTier.EMERGENCY ('impact_warning').
        for label, nav in (('coriolis', nav_coriolis), ('ring_drop', nav_ring)):
            for lang in ('ko', 'en'):
                with self.subTest(case=f'impact_{label}', lang=lang), use_language(lang):
                    sit_imp, dec_imp = self._eval_one(
                        SafetySituationInput(
                            now_mono=6.0,
                            supercruise=True,
                            beacon_active=True,
                            impact_warning=True,
                            system_address=_SYS_A,
                            nav_target=nav,
                            radar_snap=_mk_radar(planet_ahead),
                            compass_snap=_mk_compass(0.0, 0.0, 1.0),
                        )
                    )
                    self.assertFalse(sit_imp.is_intended_body)
                    self.assertEqual(dec_imp.tier, SafetyTier.EMERGENCY)
                    self.assertEqual(dec_imp.reason, 'impact_warning')
                    self.assertEqual(dec_imp.speech_event, 'emergency_impact')
                    self.assertIsNotNone(dec_imp.speech_text(lang))

        # 6. RING_OR_RES_DROP with target_obscured=True -> detour triggered (planet_body).
        sit_ring, dec_ring = self._eval_one(
            SafetySituationInput(
                now_mono=7.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=True,
                system_address=_SYS_A,
                nav_target=nav_ring,
                radar_snap=_mk_radar(planet_ahead),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            )
        )
        self.assertEqual(sit_ring.target_intent, TargetIntent.RING_OR_RES_DROP)
        self.assertFalse(sit_ring.is_intended_body)
        self.assertEqual(dec_ring.tier, SafetyTier.ADVISORY_DETOUR)
        self.assertEqual(dec_ring.reason, 'target_obscured')
        self.assertTrue(dec_ring.detour_active)

    def test_18_ttl_expiry_with_off_axis_star_preserves_planet_detour(self) -> None:
        nav_coriolis = _mk_nav(
            locked_id=111,
            name='Obscured Coriolis',
            type_code=LT_TYPE_CORIOLIS_STARPORT,
            body_id=12,
        )
        planet_ahead = _mk_sphere(0.0, 0.0, 1.0, radius=0.40, body_class='planet', is_danger_rgba=False)
        off_axis_star = _mk_sphere(0.85, 0.0, 0.52, radius=0.15, body_class='star', is_danger_rgba=True, is_hazard=True)
        planet_clear = _mk_sphere(0.82, 0.0, 0.57, radius=0.15, body_class='planet', is_danger_rgba=False)

        # Mid-detour 12s target_obscured TTL expiry with an off-axis front star MUST NOT
        # flip threat selection from blocking planet to off_axis_star or abort via close_star_flanking.
        b = CelestialSituationBuilder()
        a = CelestialSafetyArbiter()
        sit0, dec0 = self._eval_one(
            SafetySituationInput(
                now_mono=0.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=True,
                heat_pct=45.0,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(off_axis_star, planet_ahead),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b,
            arbiter=a,
        )
        self.assertEqual(sit0.threat_body_class, 'planet')
        self.assertTrue(dec0.detour_active)

        # At t=12.1s, TTL expires (target_obscured=False) while planet_ahead still blocks the Coriolis.
        sit_ttl, dec_ttl = self._eval_one(
            SafetySituationInput(
                now_mono=12.1,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                heat_pct=45.0,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(off_axis_star, planet_ahead),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b,
            arbiter=a,
        )
        self.assertEqual(sit_ttl.threat_body_class, 'planet')
        self.assertTrue(dec_ttl.detour_active)
        self.assertFalse(dec_ttl.detour_exited)
        self.assertNotEqual(dec_ttl.reason, 'close_star_flanking')

        # Once planet limb clears for _OCCLUSION_EXIT_HOLD_S (1.5s), detour exits cleanly.
        _, dec_hold = self._eval_one(
            SafetySituationInput(
                now_mono=13.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                heat_pct=45.0,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(off_axis_star, planet_clear),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b,
            arbiter=a,
        )
        self.assertTrue(dec_hold.detour_active)

        _, dec_exit = self._eval_one(
            SafetySituationInput(
                now_mono=14.6,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                heat_pct=45.0,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(off_axis_star, planet_clear),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            ),
            builder=b,
            arbiter=a,
        )
        self.assertFalse(dec_exit.detour_active)
        self.assertTrue(dec_exit.detour_exited)
        self.assertEqual(dec_exit.speech_event, 'path_clear')

    def test_19_impact_warning_non_danger_planet_activates_detour(self) -> None:
        nav_coriolis = _mk_nav(
            locked_id=111,
            name='Obscured Coriolis',
            type_code=LT_TYPE_CORIOLIS_STARPORT,
            body_id=12,
        )
        planet_ahead = _mk_sphere(0.0, 0.0, 1.0, radius=0.40, body_class='planet', is_danger_rgba=False)

        # impact_warning=True on non-danger planet during ORBITAL_STATION_APPROACH must activate
        # detour_active & override_beacon_target so the 3D beacon deflects away from the planet.
        sit_imp, dec_imp = self._eval_one(
            SafetySituationInput(
                now_mono=5.0,
                supercruise=True,
                beacon_active=True,
                impact_warning=True,
                target_obscured=False,
                heat_pct=45.0,
                system_address=_SYS_A,
                nav_target=nav_coriolis,
                radar_snap=_mk_radar(planet_ahead),
                compass_snap=_mk_compass(0.0, 0.0, 1.0),
            )
        )
        self.assertFalse(sit_imp.is_intended_body)
        self.assertEqual(dec_imp.tier, SafetyTier.EMERGENCY)
        self.assertEqual(dec_imp.reason, 'impact_warning')
        self.assertTrue(dec_imp.detour_active)
        self.assertTrue(dec_imp.override_beacon_target)

    def test_20_physical_body_radius_overrides_unscaled_radar_sphere_and_falls_back(self) -> None:
        from native.hubs.ship_state.views import NearbyBodyView, ShipBodyPhysicsView

        # @oasis1701's 13 deg visual RadarSphere vs 46 deg true physical planet (R=1,438,680m at D=2,000,000m)
        # Ship points at station (0, 0, 1); planet is 30 deg to the left (-sin 30, 0, cos 30).
        unscaled_planet = _mk_sphere(
            -math.sin(math.radians(30.0)), 0.0, math.cos(math.radians(30.0)),
            radius=math.sin(math.radians(13.0)),
            body_class='planet',
            is_danger_rgba=False,
        )
        nav_station = ShipNavTargetView(
            locked_target_id=201,
            target_name='Far Coriolis',
            target_type_code=LT_TYPE_CORIOLIS_STARPORT,
            body_address=((12 & 0x1FF) << 55) | _SYS_A,
            distance_m=5_000_000.0,
            compass_mode=8,
        )
        cmp_ahead = _mk_compass(0.0, 0.0, 1.0)

        # 1. Legacy fallback (no body_physics / nearby_bodies): uses 13 deg RadarSphere radius -> clearance ~ +17 deg
        sit_legacy, dec_legacy = self._eval_one(
            SafetySituationInput(
                now_mono=1.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                system_address=_SYS_A,
                nav_target=nav_station,
                radar_snap=_mk_radar(unscaled_planet),
                compass_snap=cmp_ahead,
            )
        )
        self.assertAlmostEqual(sit_legacy.threat_angular_radius_deg, 13.0, delta=0.3)
        self.assertAlmostEqual(sit_legacy.threat_clearance_deg, 17.0, delta=0.5)
        self.assertEqual(dec_legacy.tier, SafetyTier.CLEAR)
        self.assertFalse(dec_legacy.detour_active)

        # 2. Live ShipBodyPhysicsView (same_place=True, 46 deg angular radius) overrides 13 deg sphere -> detours!
        phys_planet = ShipBodyPhysicsView(
            captured_mono=1.0,
            name='Big World',
            distance_m=2_000_000.0,
            radius_m=math.sin(math.radians(46.0)) * 2_000_000.0,
            is_planet=True,
            is_star=False,
            same_place=True,
            direction_ruf=(-math.sin(math.radians(30.0)), 0.0, math.cos(math.radians(30.0))),
            body_id=12,
        )
        for lang in ('ko', 'en'):
            with self.subTest(source='body_physics', lang=lang), use_language(lang):
                sit_phys, dec_phys = self._eval_one(
                    SafetySituationInput(
                        now_mono=1.0,
                        supercruise=True,
                        beacon_active=True,
                        target_obscured=False,
                        system_address=_SYS_A,
                        nav_target=nav_station,
                        radar_snap=_mk_radar(unscaled_planet),
                        compass_snap=cmp_ahead,
                        body_physics=phys_planet,
                    )
                )
                self.assertAlmostEqual(sit_phys.threat_angular_radius_deg, 46.0, delta=0.3)
                self.assertAlmostEqual(sit_phys.threat_clearance_deg, -16.0, delta=0.5)
                self.assertTrue(sit_phys.target_obscured)
                self.assertFalse(sit_phys.is_intended_body)
                self.assertEqual(dec_phys.tier, SafetyTier.ADVISORY_DETOUR)
                self.assertTrue(dec_phys.detour_active)
                self.assertTrue(dec_phys.override_beacon_target)

        # 3. NearbyBodyView also overrides 13 deg RadarSphere and detects blocking body even without radar spheres
        nb_planet = NearbyBodyView(
            body_id=12,
            name='Big World',
            kind='planet',
            radius_m=math.sin(math.radians(46.0)) * 2_000_000.0,
            distance_m=2_000_000.0,
            direction_ruf=(-math.sin(math.radians(30.0)), 0.0, math.cos(math.radians(30.0))),
        )
        sit_nb, dec_nb = self._eval_one(
            SafetySituationInput(
                now_mono=1.0,
                supercruise=True,
                beacon_active=True,
                target_obscured=False,
                system_address=_SYS_A,
                nav_target=nav_station,
                radar_snap=None,
                compass_snap=cmp_ahead,
                nearby_bodies=(nb_planet,),
            )
        )
        self.assertTrue(sit_nb.threat_present)
        self.assertAlmostEqual(sit_nb.threat_angular_radius_deg, 46.0, delta=0.3)
        self.assertTrue(sit_nb.target_obscured)
        self.assertEqual(dec_nb.tier, SafetyTier.ADVISORY_DETOUR)
        self.assertTrue(dec_nb.detour_active)

        # 4. Invalid physical radius/distance (0 or radius >= distance) falls back cleanly to RadarSphere
        bad_phys = ShipBodyPhysicsView(
            distance_m=1_000_000.0,
            radius_m=1_500_000.0,
            is_planet=True,
            same_place=True,
            direction_ruf=(-math.sin(math.radians(30.0)), 0.0, math.cos(math.radians(30.0))),
        )
        sit_fb, _ = self._eval_one(
            SafetySituationInput(
                now_mono=1.0,
                supercruise=True,
                beacon_active=True,
                system_address=_SYS_A,
                nav_target=nav_station,
                radar_snap=_mk_radar(unscaled_planet),
                compass_snap=cmp_ahead,
                body_physics=bad_phys,
            )
        )
        self.assertAlmostEqual(sit_fb.threat_angular_radius_deg, 13.0, delta=0.3)

    def test_21_star_exclusion_scale_scooping_preservation_and_non_landable_self_target(self) -> None:
        from native.hubs.ship_state.views import NearbyBodyView

        nav_jump = _mk_nav(
            locked_id=301,
            name='Nahuatl',
            type_code=LT_TYPE_NEARBY_SYSTEM,
            body_id=0,
            system_address=_SYS_B,
        )
        star_ahead = _mk_sphere(
            -math.sin(math.radians(22.0)), 0.0, math.cos(math.radians(22.0)),
            radius=math.sin(math.radians(17.5)),
            body_class='star',
            is_danger_rgba=False,
            is_hazard=True,
        )
        star_behind = _mk_sphere(
            0.0, 0.0, -1.0,
            radius=0.25,
            body_class='star',
            is_danger_rgba=False,
            is_hazard=True,
        )
        star_danger_close = _mk_sphere(
            -math.sin(math.radians(24.0)), 0.0, math.cos(math.radians(24.0)),
            radius=math.sin(math.radians(19.9)),
            body_class='star',
            is_danger_rgba=True,
            is_hazard=True,
        )
        cmp_ahead = _mk_compass(0.0, 0.0, 1.0)

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # 1. Active star detour is preserved when ScoopingFuel=True.
                b = CelestialSituationBuilder()
                a = CelestialSafetyArbiter()
                _sit_enter, dec_enter = self._eval_one(
                    SafetySituationInput(
                        now_mono=1.0,
                        supercruise=True,
                        post_jump_arrival_active=True,
                        beacon_active=True,
                        heat_pct=46.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_ahead),
                        compass_snap=cmp_ahead,
                    ),
                    builder=b,
                    arbiter=a,
                )
                self.assertTrue(dec_enter.detour_active)

                sit_sc, dec_sc = self._eval_one(
                    SafetySituationInput(
                        now_mono=1.2,
                        supercruise=True,
                        fuel_scooping=True,
                        fuel_pct=85.0,
                        beacon_active=True,
                        heat_pct=39.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_ahead),
                        compass_snap=cmp_ahead,
                    ),
                    builder=b,
                    arbiter=a,
                )
                self.assertEqual(sit_sc.phase, FlightPhase.SUPERCRUISE_SCOOPING)
                self.assertTrue(dec_sc.detour_active)
                self.assertTrue(dec_sc.override_beacon_target)
                self.assertTrue(dec_sc.audio_cue_active)
                self.assertFalse(dec_sc.detour_exited)
                self.assertFalse(dec_sc.detour_cleared_geometrically)

                # Once star clears for >= 1.5s, detour exits cleanly with geometric clear and path_clear speech.
                star_clear = _mk_sphere(
                    math.sin(math.radians(45.0)), 0.0, math.cos(math.radians(45.0)),
                    radius=math.sin(math.radians(17.5)),
                    body_class='star',
                    is_danger_rgba=False,
                    is_hazard=True,
                )
                _sit_clr_hold, dec_clr_hold = self._eval_one(
                    SafetySituationInput(
                        now_mono=2.0,
                        supercruise=True,
                        fuel_scooping=False,
                        fuel_pct=86.0,
                        beacon_active=True,
                        heat_pct=38.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_clear),
                        compass_snap=cmp_ahead,
                    ),
                    builder=b,
                    arbiter=a,
                )
                self.assertTrue(dec_clr_hold.detour_active)
                self.assertFalse(dec_clr_hold.detour_exited)
                _sit_clr, dec_clr = self._eval_one(
                    SafetySituationInput(
                        now_mono=3.6,
                        supercruise=True,
                        fuel_scooping=False,
                        fuel_pct=86.0,
                        beacon_active=True,
                        heat_pct=38.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_clear),
                        compass_snap=cmp_ahead,
                    ),
                    builder=b,
                    arbiter=a,
                )
                self.assertFalse(dec_clr.detour_active)
                self.assertTrue(dec_clr.detour_exited)
                self.assertTrue(dec_clr.detour_cleared_geometrically)
                self.assertEqual(dec_clr.speech_event, 'path_clear')

                # Also verify moving star directly behind marks detour_cleared_geometrically=True (for path-clear chime).
                b_bh = CelestialSituationBuilder()
                a_bh = CelestialSafetyArbiter()
                self._eval_one(
                    SafetySituationInput(
                        now_mono=1.0,
                        supercruise=True,
                        beacon_active=True,
                        heat_pct=40.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_ahead),
                        compass_snap=cmp_ahead,
                    ),
                    builder=b_bh,
                    arbiter=a_bh,
                )
                _sit_bh, dec_bh = self._eval_one(
                    SafetySituationInput(
                        now_mono=2.0,
                        supercruise=True,
                        beacon_active=True,
                        heat_pct=38.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_behind),
                        compass_snap=cmp_ahead,
                    ),
                    builder=b_bh,
                    arbiter=a_bh,
                )
                self.assertFalse(dec_bh.detour_active)
                self.assertTrue(dec_bh.detour_exited)
                self.assertTrue(dec_bh.detour_cleared_geometrically)

                # 2. Tier 3 emergency during SUPERCRUISE_SCOOPING activates detour & beacon override.
                b_em = CelestialSituationBuilder()
                a_em = CelestialSafetyArbiter()
                sit_em, dec_em = self._eval_one(
                    SafetySituationInput(
                        now_mono=5.0,
                        supercruise=True,
                        fuel_scooping=True,
                        fuel_pct=85.0,
                        beacon_active=True,
                        heat_pct=55.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_danger_close),
                        compass_snap=cmp_ahead,
                    ),
                    builder=b_em,
                    arbiter=a_em,
                )
                self.assertEqual(sit_em.phase, FlightPhase.SUPERCRUISE_SCOOPING)
                self.assertEqual(dec_em.tier, SafetyTier.EMERGENCY)
                self.assertEqual(dec_em.reason, 'star_exclusion_imminent')
                self.assertTrue(dec_em.detour_active)
                self.assertTrue(dec_em.override_beacon_target)
                self.assertTrue(dec_em.audio_cue_active)

                # 3. Non-geometric exit (SCA) does NOT set detour_cleared_geometrically or path_just_cleared.
                b_ng = CelestialSituationBuilder()
                a_ng = CelestialSafetyArbiter()
                self._eval_one(
                    SafetySituationInput(
                        now_mono=1.0,
                        supercruise=True,
                        beacon_active=True,
                        heat_pct=40.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_ahead),
                        compass_snap=cmp_ahead,
                    ),
                    builder=b_ng,
                    arbiter=a_ng,
                )
                sit_sca, dec_sca = self._eval_one(
                    SafetySituationInput(
                        now_mono=1.2,
                        supercruise=True,
                        sca_active=True,
                        beacon_active=True,
                        heat_pct=40.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_ahead),
                        compass_snap=cmp_ahead,
                    ),
                    builder=b_ng,
                    arbiter=a_ng,
                )
                self.assertTrue(dec_sca.detour_exited)
                self.assertFalse(dec_sca.detour_cleared_geometrically)
                sol_sca = build_solution_from_safety_decision(
                    EnhancedBeaconRouter(),
                    compass_snap=cmp_ahead,
                    base_goal=(0.0, 1.0, 0.0),
                    has_dest=True,
                    colliders=[],
                    safety_decision=dec_sca,
                    safety_situation=sit_sca,
                    lookahead_scale=1.0,
                    has_native_tele=False,
                    safe_disengage_now=False,
                    speed_too_fast_now=False,
                    nav_dist_now=None,
                    nav_eta_now=None,
                    heat_pct=40.0,
                    recent_jump_arrival=False,
                    now=1.2,
                )
                self.assertFalse(sol_sca.path_just_cleared)

                # 4. EP3 replay: Star Exclusion Zone 1.45 R scaling triggers emergency alert & detour.
                star_r = 269_578_400.0
                dir_59 = (-math.sin(math.radians(59.0)), 0.0, math.cos(math.radians(59.0)))
                star_sp_ep3 = _mk_sphere(
                    dir_59[0] * 2.91, 0.0, dir_59[2] * 2.91,
                    radius=0.916,
                    body_class='star',
                    is_danger_rgba=True,
                    is_hazard=False,
                )
                nb_star_ep3 = NearbyBodyView(
                    body_id=0,
                    name='ICZ AV-X b1-4',
                    kind='star',
                    radius_m=star_r,
                    distance_m=1.50 * star_r,
                    direction_ruf=dir_59,
                )
                nav_planet_far = ShipNavTargetView(
                    locked_target_id=302,
                    target_name='ICZ AV-X b1-4 3',
                    target_type_code=LT_TYPE_PLANET,
                    body_address=((10 & 0x1FF) << 55) | _SYS_A,
                    distance_m=1.5e11,
                    compass_mode=8,
                )
                sit_ep3, dec_ep3 = self._eval_one(
                    SafetySituationInput(
                        now_mono=10.0,
                        supercruise=True,
                        fuel_scooping=True,
                        fuel_pct=74.0,
                        beacon_active=True,
                        heat_pct=46.0,
                        system_address=_SYS_A,
                        nav_target=nav_planet_far,
                        radar_snap=_mk_radar(star_sp_ep3),
                        compass_snap=cmp_ahead,
                        nearby_bodies=(nb_star_ep3,),
                    )
                )
                self.assertGreater(sit_ep3.threat_angular_radius_deg, 70.0)
                self.assertEqual(dec_ep3.tier, SafetyTier.EMERGENCY)
                self.assertEqual(dec_ep3.reason, 'star_exclusion_imminent')
                self.assertTrue(dec_ep3.detour_active)
                self.assertTrue(dec_ep3.override_beacon_target)

                # Safe grazing orbit outside 1.45 R exclusion cone (d=1.75 R, off_axis=78 deg -> ang~56 deg, clear~22 deg).
                dir_78 = (-math.sin(math.radians(78.0)), 0.0, math.cos(math.radians(78.0)))
                star_sp_safe = _mk_sphere(
                    dir_78[0] * 3.2, 0.0, dir_78[2] * 3.2,
                    radius=0.916,
                    body_class='star',
                    is_danger_rgba=True,
                    is_hazard=False,
                )
                nb_star_safe = NearbyBodyView(
                    body_id=0,
                    name='ICZ AV-X b1-4',
                    kind='star',
                    radius_m=star_r,
                    distance_m=1.75 * star_r,
                    direction_ruf=dir_78,
                )
                _sit_safe, dec_safe = self._eval_one(
                    SafetySituationInput(
                        now_mono=11.0,
                        supercruise=True,
                        fuel_scooping=True,
                        fuel_pct=74.0,
                        beacon_active=False,
                        heat_pct=46.0,
                        system_address=_SYS_A,
                        nav_target=nav_jump,
                        radar_snap=_mk_radar(star_sp_safe),
                        compass_snap=_mk_compass(0.0, 0.0, 1.0),
                        nearby_bodies=(nb_star_safe,),
                    )
                )
                self.assertEqual(dec_safe.tier, SafetyTier.CLEAR)
                self.assertFalse(dec_safe.detour_active)

                # 5. SURFACE_LANDING behind a star (perp = 1.25 R <= 1.05 * 1.45 R) still detours around star.
                star_d_land = 4.0 * star_r
                sin_land = (1.25 * star_r) / star_d_land
                dir_land_star = (-sin_land, 0.0, math.sqrt(1.0 - sin_land * sin_land))
                nb_star_block = NearbyBodyView(
                    body_id=0,
                    name='Primary Star',
                    kind='star',
                    radius_m=star_r,
                    distance_m=star_d_land,
                    direction_ruf=dir_land_star,
                )
                nav_land_behind = ShipNavTargetView(
                    locked_target_id=303,
                    target_name='Far Landable',
                    target_type_code=LT_TYPE_LANDABLE_PLANET,
                    body_address=((15 & 0x1FF) << 55) | _SYS_A,
                    distance_m=1.0e11,
                    compass_mode=8,
                )
                sit_lb, dec_lb = self._eval_one(
                    SafetySituationInput(
                        now_mono=12.0,
                        supercruise=True,
                        beacon_active=True,
                        heat_pct=40.0,
                        system_address=_SYS_A,
                        nav_target=nav_land_behind,
                        radar_snap=None,
                        compass_snap=cmp_ahead,
                        nearby_bodies=(nb_star_block,),
                    )
                )
                self.assertTrue(sit_lb.target_obscured)
                self.assertFalse(sit_lb.is_intended_body)
                self.assertTrue(dec_lb.detour_active)

                # 6. EP4 replay: non-landable planet (LT_TYPE_PLANET) does NOT self-occlude even with lag,
                #    while a different closer planet blocking it still triggers detour.
                dir_4_5 = (math.sin(math.radians(4.5)), 0.0, math.cos(math.radians(4.5)))
                planet_sp_ep4 = _mk_sphere(
                    dir_4_5[0] * 3.498, 0.0, dir_4_5[2] * 3.498,
                    radius=0.0,
                    body_class='planet',
                    is_danger_rgba=False,
                )
                nb_self = NearbyBodyView(
                    body_id=10,
                    name='ICZ AV-X b1-4 3',
                    kind='planet',
                    radius_m=5_755_266.0,
                    distance_m=1.0e11,
                    direction_ruf=dir_4_5,
                )
                nav_self = ShipNavTargetView(
                    locked_target_id=304,
                    target_name='ICZ AV-X b1-4 3',
                    target_type_code=LT_TYPE_PLANET,
                    body_address=((10 & 0x1FF) << 55) | _SYS_A,
                    distance_m=1.0005e11,
                    compass_mode=8,
                )
                sit_self, dec_self = self._eval_one(
                    SafetySituationInput(
                        now_mono=13.0,
                        supercruise=True,
                        beacon_active=True,
                        heat_pct=21.0,
                        system_address=_SYS_A,
                        nav_target=nav_self,
                        radar_snap=_mk_radar(planet_sp_ep4),
                        compass_snap=cmp_ahead,
                        nearby_bodies=(nb_self,),
                    )
                )
                self.assertFalse(sit_self.target_obscured)
                self.assertTrue(sit_self.is_intended_body)
                self.assertFalse(dec_self.detour_active)

                nb_other = NearbyBodyView(
                    body_id=7,
                    name='ICZ AV-X b1-4 1',
                    kind='planet',
                    radius_m=5_000_000.0,
                    distance_m=2.0e10,
                    direction_ruf=(0.0, 0.0, 1.0),
                )
                sit_other, dec_other = self._eval_one(
                    SafetySituationInput(
                        now_mono=14.0,
                        supercruise=True,
                        beacon_active=True,
                        heat_pct=21.0,
                        system_address=_SYS_A,
                        nav_target=nav_self,
                        radar_snap=_mk_radar(_mk_sphere(0.0, 0.0, 1.2, radius=0.05, body_class='planet', is_danger_rgba=False)),
                        compass_snap=cmp_ahead,
                        nearby_bodies=(nb_other,),
                    )
                )
                self.assertTrue(sit_other.target_obscured)
                self.assertFalse(sit_other.is_intended_body)
                self.assertTrue(dec_other.detour_active)


if __name__ == '__main__':
    unittest.main()
