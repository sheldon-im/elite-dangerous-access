"""Offline KO/EN regression tests for shared beacon math, high-elevation lateral cues, and alignment unity."""
from __future__ import annotations

import math
import unittest

from elite_access._beacon_math import (
    exp_smoothing_alpha,
    resolve_inverted_roll_sign,
    roll_guidance_pan_ramp,
    semitone_pitch_bend,
    slerp_unit_vec,
)
from elite_access.compass_align_assist import compute_align_pulse
from elite_access.enhanced_beacon.models import _angles_from_unit_vec, _clone_compass_snapshot
from elite_access.enhanced_beacon.speech import TurnCountdownMonitor, format_turn_directive
from elite_access.i18n import use_language
from elite_access.runtime.enhanced_beacon_sync import _flatten_compass_horizontal
from elite_access.spatial_beacon import ALIGN_ENTER_DEG
from native.hubs.scaleform.hud.compass_math import (
    COMPASS_ALIGN_ENTER_DEG,
    compass_display_horizontal_deg,
    compass_lateral_arc_deg,
    compass_vector_from_twips,
    format_compass_direction,
)
from native.hubs.scaleform.models import CompassSnapshot


class SharedBeaconMathTests(unittest.TestCase):
    def test_exp_smoothing_alpha_is_dt_invariant(self):
        tau = 0.04
        a_1x = exp_smoothing_alpha(1.0 / 60.0, tau)
        a_4x = exp_smoothing_alpha(1.0 / 240.0, tau)
        a_10x = exp_smoothing_alpha(1.0 / 600.0, tau)

        def _converge(alpha: float, steps: int) -> float:
            x = 0.0
            for _ in range(steps):
                x += (1.0 - x) * alpha
            return x

        x1 = _converge(a_1x, 1)
        x4 = _converge(a_4x, 4)
        x10 = _converge(a_10x, 10)
        self.assertAlmostEqual(x1, x4, places=9)
        self.assertAlmostEqual(x1, x10, places=9)

    def test_slerp_unit_vec_preserves_unit_norm_across_antipodal_flip(self):
        cur = (0.0, 1.0, 0.0)
        target = (0.0, -1.0, 0.0)
        for alpha in (0.1, 0.25, 0.5, 0.75, 0.9):
            out = slerp_unit_vec(cur, target, alpha)
            norm = math.sqrt(out[0] ** 2 + out[1] ** 2 + out[2] ** 2)
            self.assertAlmostEqual(norm, 1.0, places=6)
        mid = slerp_unit_vec(cur, target, 0.5)
        self.assertAlmostEqual(abs(mid[1]), 0.0, places=5)
        # Normal Z-pole antipodal case uses X-axis orthogonal fallback without NaN.
        mid_z = slerp_unit_vec((0.0, 0.0, 1.0), (0.0, 0.0, -1.0), 0.5)
        self.assertAlmostEqual(math.sqrt(sum(c * c for c in mid_z)), 1.0, places=6)

    def test_semitone_pitch_bend_is_musically_symmetric(self):
        for deg in (5.0, 15.0, 30.0, 45.0, 90.0):
            up = semitone_pitch_bend(deg, max_deg=90.0, max_semitones=6.0, exponent=0.72)
            dn = semitone_pitch_bend(-deg, max_deg=90.0, max_semitones=6.0, exponent=0.72)
            self.assertAlmostEqual(up * dn, 1.0, places=6)
        for deg in (5.0, 15.0, 30.0, 60.0, 90.0):
            up = semitone_pitch_bend(deg, max_deg=90.0, max_semitones=7.0, exponent=0.72)
            dn = semitone_pitch_bend(-deg, max_deg=90.0, max_semitones=7.0, exponent=0.72)
            self.assertAlmostEqual(up * dn, 1.0, places=6)
        self.assertEqual(semitone_pitch_bend(float('nan')), 1.0)
        self.assertEqual(semitone_pitch_bend(True), 1.0)

    def test_roll_guidance_pan_ramp_is_continuous_and_inverted_hysteresis_latches(self):
        # Continuous across 3.0 deg boundary (no 0.22 step snap)
        self.assertEqual(roll_guidance_pan_ramp(3.0), 0.0)
        self.assertLess(abs(roll_guidance_pan_ramp(3.01)), 0.02)
        self.assertLess(roll_guidance_pan_ramp(10.0), -0.15)
        self.assertAlmostEqual(roll_guidance_pan_ramp(90.0), -1.0, places=6)

        # Hysteresis around +-180 deg locks recovery side until |roll| <= 165 deg
        sign = resolve_inverted_roll_sign(179.0, None)
        self.assertEqual(sign, -1.0)
        sign = resolve_inverted_roll_sign(-179.0, sign)
        self.assertEqual(sign, -1.0)
        self.assertEqual(roll_guidance_pan_ramp(-179.0, committed_inverted_pan_sign=sign), -1.0)
        sign = resolve_inverted_roll_sign(-168.0, sign)
        self.assertEqual(sign, -1.0)
        sign = resolve_inverted_roll_sign(-164.0, sign)
        self.assertIsNone(sign)


class HighElevationLateralMathTests(unittest.TestCase):
    def test_compass_lateral_arc_eliminates_pole_blowup(self):
        # Near zenith: raw_x=-1, raw_y=-640 -> az=-90 deg, el=+89.9 deg, true lateral=-0.09 deg
        vec, az, el, off, _aligned = compass_vector_from_twips(-1, -640, 1)
        lat = compass_lateral_arc_deg(az, el)
        self.assertAlmostEqual(lat, math.degrees(math.asin(vec[0])), places=2)
        self.assertLess(abs(lat), 1.0)

        # High elevation 80 deg, planar azimuth 30 deg -> true lateral arc ~5.0 deg
        lat80, disp80 = compass_display_horizontal_deg(30.0, 80.0)
        self.assertAlmostEqual(lat80, disp80, places=6)
        self.assertLess(abs(lat80), 6.0)

        # Moderate elevation 30 deg, planar azimuth 35 deg -> preserves planar azimuth 35 deg
        _lat30, disp30 = compass_display_horizontal_deg(35.0, 30.0)
        self.assertEqual(disp30, 35.0)

        zenith = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=vec, azimuth_deg=az, elevation_deg=el,
            off_axis_deg=off, aligned=False, validated=True,
        )
        with use_language('ko'):
            txt_ko = format_compass_direction(zenith)
            self.assertIn('좌우 정면', txt_ko)
            self.assertIn('위 90도', txt_ko)
            self.assertNotIn('왼쪽 90도', txt_ko)
            turn_ko = format_turn_directive(zenith)
            self.assertIn('위로 90도', turn_ko)
            self.assertNotIn('왼쪽으로', turn_ko)
        with use_language('en'):
            txt_en = format_compass_direction(zenith)
            self.assertIn('centered horizontally', txt_en)
            self.assertIn('up 90 degrees', txt_en)
            self.assertNotIn('left 90 degrees', txt_en)
            turn_en = format_turn_directive(zenith)
            self.assertIn('Pitch up 90 degrees', turn_en)
            self.assertNotIn('left', turn_en)

        # TurnCountdownMonitor treats near-zenith as vertical, not lateral
        with use_language('ko'):
            self.assertEqual(
                TurnCountdownMonitor._format_step_callout(90, az=-90.0, el=89.0, in_front=True),
                '위로 90도',
            )
        with use_language('en'):
            self.assertEqual(
                TurnCountdownMonitor._format_step_callout(90, az=-90.0, el=89.0, in_front=True),
                'Up 90 degrees',
            )

    def test_compass_align_assist_uses_true_lateral_at_high_elevation(self):
        # el=80, az=40 -> true lateral ~6.4 deg (must pitch up, and if orbital must pitch out of pole first)
        high_front = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.112, 0.133, 0.985), azimuth_deg=40.0, elevation_deg=80.0,
            off_axis_deg=82.4, aligned=False, validated=True,
        )
        p_norm = compute_align_pulse(high_front, orbital_active=False)
        self.assertIsNotNone(p_norm)
        self.assertEqual(p_norm[0], 'pitch_up')

        p_orb = compute_align_pulse(high_front, orbital_active=True)
        self.assertIsNotNone(p_orb)
        self.assertEqual(p_orb[0], 'pitch_up')

        # Even if azimuth reads 80 deg (outside 30 deg yaw cone) at el=85 deg, true lateral is ~5 deg -> yaw pulse allowed and tiny!
        high_near_pole = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.086, 0.015, 0.996), azimuth_deg=80.0, elevation_deg=85.0,
            off_axis_deg=89.1, aligned=False, validated=True,
        )
        # With pitch suppressed (e.g. near pitch limit), yaw uses ~5 deg lateral instead of 80 deg rejection
        p_yaw = compute_align_pulse(high_near_pole, pitch_capture_deg=10.0)
        self.assertIsNotNone(p_yaw)
        self.assertEqual(p_yaw[0], 'yaw_right')
        self.assertLessEqual(p_yaw[1], 0.16)

    def test_compass_display_horizontal_smooth_blend_and_guards(self):
        # Dense sweep across 30.0..60.0 deg in 0.25 deg steps: no step discontinuity around 45 deg
        prev_h = None
        for step in range(120, 241):
            el = step * 0.25
            _lat, h_deg = compass_display_horizontal_deg(60.0, el)
            if prev_h is not None:
                self.assertLess(abs(h_deg - prev_h), 1.0, msg=f'step jump at el={el}')
            prev_h = h_deg

        # Bounded delta directly across 44.9 -> 45.1 deg
        _lat_lo, h_44_9 = compass_display_horizontal_deg(60.0, 44.9)
        _lat_hi, h_45_1 = compass_display_horizontal_deg(60.0, 45.1)
        self.assertLess(abs(h_45_1 - h_44_9), 1.0)

        # Endpoints: <= 35 deg preserves planar azimuth; >= 55 deg equals true lateral arc
        for el in (-35.0, -30.0, 0.0, 30.0, 35.0):
            _lat, disp = compass_display_horizontal_deg(60.0, el)
            self.assertEqual(disp, 60.0)
        for el in (-60.0, -55.0, 55.0, 60.0):
            lat, disp = compass_display_horizontal_deg(60.0, el)
            self.assertEqual(disp, lat)

        # Step fallback when band_half_width_deg <= 0
        _lat_step_lo, step_lo = compass_display_horizontal_deg(60.0, 44.9, band_half_width_deg=0.0)
        lat_step_hi, step_hi = compass_display_horizontal_deg(60.0, 45.0, band_half_width_deg=0.0)
        self.assertEqual(step_lo, 60.0)
        self.assertEqual(step_hi, lat_step_hi)

        # Sign symmetry across (+-az, +-el)
        for az, el in ((60.0, 40.0), (60.0, 45.0), (60.0, 50.0), (30.0, 70.0)):
            lat_pp, h_pp = compass_display_horizontal_deg(az, el)
            lat_np, h_np = compass_display_horizontal_deg(-az, el)
            lat_pn, h_pn = compass_display_horizontal_deg(az, -el)
            self.assertAlmostEqual(lat_np, -lat_pp, places=12)
            self.assertAlmostEqual(h_np, -h_pp, places=12)
            self.assertAlmostEqual(lat_pn, lat_pp, places=12)
            self.assertAlmostEqual(h_pn, h_pp, places=12)

        # Finite and bool guards return safe (0.0, 0.0)
        for bad_az, bad_el in (
            (float('nan'), 45.0),
            (45.0, float('nan')),
            (float('inf'), 45.0),
            (45.0, float('-inf')),
            (True, 45.0),
            (45.0, False),
        ):
            self.assertEqual(compass_display_horizontal_deg(bad_az, bad_el), (0.0, 0.0))
            self.assertEqual(compass_lateral_arc_deg(bad_az, bad_el), 0.0)

    def test_compass_align_assist_continuous_across_45_deg(self):
        # Smooth yaw pulse across 44.9 -> 45.1 deg (no sudden jump at 45 deg)
        def _snap(az: float, el: float, *, source: str = 'compass') -> CompassSnapshot:
            el_r = math.radians(el)
            az_r = math.radians(az)
            vx = math.cos(el_r) * math.sin(az_r)
            vy = math.cos(el_r) * math.cos(az_r)
            vz = math.sin(el_r)
            off = math.degrees(math.acos(max(-1.0, min(1.0, vy))))
            return CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(vx, vy, vz), azimuth_deg=az, elevation_deg=el,
                off_axis_deg=off, aligned=False, validated=True, source=source,
            )

        p_lo = compute_align_pulse(_snap(25.0, 44.9), orbital_active=True)
        p_hi = compute_align_pulse(_snap(25.0, 45.1), orbital_active=True)
        self.assertIsNotNone(p_lo)
        self.assertIsNotNone(p_hi)
        self.assertEqual(p_lo[0], 'yaw_right')
        self.assertEqual(p_hi[0], 'yaw_right')
        self.assertLessEqual(abs(p_hi[1] - p_lo[1]), 0.01)

        # Cargo scoop still preserves planar azimuth directly
        p_scoop = compute_align_pulse(_snap(35.0, 60.0, source='cargo_scoop'), pitch_capture_deg=10.0)
        self.assertIsNotNone(p_scoop)
        self.assertEqual(p_scoop[0], 'yaw_right')

    def test_alignment_threshold_constants_are_unified_at_compass_align_enter_deg(self):
        self.assertEqual(ALIGN_ENTER_DEG, COMPASS_ALIGN_ENTER_DEG)
        # 6.0 deg off-axis is inside 6.5 deg unified cone -> ALL readers must agree aligned=True
        rad = math.radians(6.0)
        vec = (math.sin(rad), math.cos(rad), 0.0)
        _az, _el, _off, _front, aligned_models = _angles_from_unit_vec(vec)
        self.assertTrue(aligned_models)
        base = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=vec, azimuth_deg=6.0, elevation_deg=0.0,
            off_axis_deg=6.0, aligned=True, validated=True,
        )
        self.assertTrue(_clone_compass_snapshot(base, vec).aligned)
        # Flattening a slight downward vector with 6.0 deg azimuth also agrees aligned=True
        down_vec = (math.sin(rad) * 0.98, math.cos(rad) * 0.98, -math.sqrt(1.0 - 0.98 ** 2))
        down_snap = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=down_vec, azimuth_deg=6.0, elevation_deg=-11.5,
            off_axis_deg=13.0, aligned=False, validated=True,
        )
        self.assertTrue(_flatten_compass_horizontal(down_snap).aligned)


if __name__ == '__main__':
    unittest.main()
