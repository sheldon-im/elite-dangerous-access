"""Offline KO/EN unit tests for pure 3D DSS coverage, ring occlusion, and gap solver."""
from __future__ import annotations

import math
import unittest

from elite_access.dss_coverage import (
    _FIB_SPHERE_400,
    compute_ring_clearance_guidance,
    estimate_hud_focal_px,
    evaluate_crosshair_surface_state,
    evaluate_dss_coverage,
    impact_cos_alpha,
    is_world_point_ring_occluded,
    screen_polar_to_world,
    world_to_screen_polar,
)
from native.hubs.universe.dss_reader import DssPlanetFrame, DssProbeImpact, DssRingGeometry

_IDENTITY = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))


def _make_21_eridani_frame(*, elev_deg: float = 19.45) -> DssPlanetFrame:
    """Realistic 21 Eridani ABCD 2 geometry (R=77058km, d=8.14R, B Ring 1.91..4.17R)."""
    r_m = 77_058_530.4
    d_m = r_m * 8.14
    # Ship looks along +Z toward planet; ring normal tilted left so left hemisphere is behind ring.
    el = math.radians(elev_deg)
    nw = (-math.cos(el), 0.0, math.sin(el))
    return DssPlanetFrame(
        radius_m=r_m,
        distance_m=d_m,
        planet_dir_world=(0.0, 0.0, 1.0),
        planet_axes_world=_IDENTITY,
        rings=(
            DssRingGeometry(1, r_m * 1.60, r_m * 1.91, nw, is_mapped=True),
            DssRingGeometry(2, r_m * 1.91, r_m * 4.17, nw, is_mapped=True),
        ),
    )


class DssCoverageTests(unittest.TestCase):
    def test_world_screen_polar_roundtrip_and_live_2a_snapshot(self) -> None:
        # Live Snapshot 2A-2 camera matrix and planet direction
        cam_r = (0.05606, -0.99604, -0.06893)
        cam_u = (0.67434, 0.08869, -0.73308)
        cam_f = (0.73629, -0.00539, 0.67664)
        pw = (303398773.4, 209004251.0, 498867386.4)
        pm = math.sqrt(sum(v * v for v in pw))
        phat = tuple(v / pm for v in pw)
        # Project cam center vector -> should match HUD screen_angle_deg ~237.7 deg
        pc_r = sum(phat[i] * cam_r[i] for i in range(3))
        pc_u = sum(phat[i] * cam_u[i] for i in range(3))
        scr_ang = math.degrees(math.atan2(pc_r, pc_u)) % 360.0
        self.assertAlmostEqual(scr_ang, 237.70, delta=0.1)

        # Round-trip polar <-> world for several targets
        for inc, ang in ((0.0, 0.0), (50.0, 45.0), (90.0, 270.0), (135.0, 120.0), (180.0, 0.0)):
            qw = screen_polar_to_world(inc, ang, phat, (cam_r, cam_u, cam_f))
            got_inc, got_ang = world_to_screen_polar(qw, phat, (cam_r, cam_u, cam_f))
            self.assertAlmostEqual(got_inc, inc, delta=0.2)
            if 5.0 < inc < 175.0:
                diff = abs(((got_ang - ang + 180.0) % 360.0) - 180.0)
                self.assertLess(diff, 0.5)

    def test_ring_occlusion_shallow_vs_steep_orbit(self) -> None:
        shallow = _make_21_eridani_frame(elev_deg=19.45)
        front = screen_polar_to_world(0.0, 0.0, shallow.planet_dir_world, _IDENTITY)
        right = screen_polar_to_world(85.0, 90.0, shallow.planet_dir_world, _IDENTITY)
        left_far = screen_polar_to_world(87.5, 270.0, shallow.planet_dir_world, _IDENTITY)
        self.assertFalse(is_world_point_ring_occluded(front, shallow))
        self.assertFalse(is_world_point_ring_occluded(right, shallow))
        self.assertTrue(is_world_point_ring_occluded(left_far, shallow))

        # Steep pole-over orbit clears the ring plane cleanly.
        steep = _make_21_eridani_frame(elev_deg=70.0)
        self.assertFalse(is_world_point_ring_occluded(left_far, steep))

    def test_all_remaining_ring_blocked_emits_reposition_direction(self) -> None:
        frame = _make_21_eridani_frame(elev_deg=19.45)
        # Cover all clear points (right hemisphere & front/back center) so only left ring-blocked gap remains.
        impacts: list[DssProbeImpact] = []
        for inc, ang in (
            (0.0, 0.0), (50.0, 30.0), (50.0, 90.0), (50.0, 150.0),
            (90.0, 0.0), (90.0, 60.0), (90.0, 120.0), (90.0, 180.0),
            (130.0, 30.0), (130.0, 90.0), (130.0, 150.0), (180.0, 0.0),
            (60.0, 0.0), (60.0, 180.0), (120.0, 0.0), (120.0, 180.0),
            (40.0, 330.0), (40.0, 210.0), (140.0, 330.0), (140.0, 210.0),
        ):
            qw = screen_polar_to_world(inc, ang, frame.planet_dir_world, _IDENTITY)
            impacts.append(DssProbeImpact(qw, 0.095, 10.0))

        advice = evaluate_dss_coverage(frame, _IDENTITY, _IDENTITY, impacts, 22)
        self.assertGreater(advice.ring_blocked_uncovered_count, 0)
        self.assertTrue(advice.all_remaining_ring_blocked)
        self.assertIsNotNone(advice.reposition_direction_ko)
        self.assertIsNotNone(advice.reposition_direction_en)
        self.assertIn('왼쪽', advice.reposition_direction_ko)
        self.assertIn('left', advice.reposition_direction_en)

        # After moving to steep pole-over orbit, the same unmapped gap becomes clear and targetable!
        steep = _make_21_eridani_frame(elev_deg=70.0)
        adv_clear = evaluate_dss_coverage(steep, _IDENTITY, _IDENTITY, impacts, 22)
        self.assertFalse(adv_clear.all_remaining_ring_blocked)
        self.assertIsNotNone(adv_clear.recommended_target)
        self.assertIsNotNone(adv_clear.recommended_world_pt)

    def test_crosshair_surface_state_and_impact_expansion(self) -> None:
        self.assertAlmostEqual(impact_cos_alpha(0.057507, 0.0), 1.0, places=6)
        self.assertLess(impact_cos_alpha(0.057507, 5.0), impact_cos_alpha(0.057507, 2.5))
        frame = _make_21_eridani_frame(elev_deg=70.0)
        front_imp = (DssProbeImpact((0.0, 0.0, -1.0), 0.057507, 10.0),)
        self.assertEqual(evaluate_crosshair_surface_state(_IDENTITY, frame, 0.0, front_imp), 'mapped')
        # Aiming 90 deg right -> unmapped
        cam_right = ((0.0, 0.0, -1.0), (0.0, 1.0, 0.0), (1.0, 0.0, 0.0))
        self.assertEqual(evaluate_crosshair_surface_state(cam_right, frame, 90.0, front_imp), 'unmapped')
        self.assertEqual(evaluate_crosshair_surface_state(None, frame, 0.0, front_imp), 'unknown')

    def test_ring_clearance_guidance_fallback(self) -> None:
        ko, en = compute_ring_clearance_guidance((0.0, 0.0, 1.0), (0.0, 0.0, 1.0), _IDENTITY)
        self.assertTrue(ko)
        self.assertTrue(en)

    def test_ring_clearance_guidance_all_eight_directions_ko_and_en(self) -> None:
        cases = (
            ((1.0, 0.0, 0.0), '오른쪽', 'right'),
            ((-1.0, 0.0, 0.0), '왼쪽', 'left'),
            ((0.0, 1.0, 0.0), '위', 'up'),
            ((0.0, -1.0, 0.0), '아래', 'down'),
            ((1.0, 1.0, 0.0), '오른쪽 위', 'right up'),
            ((-1.0, 1.0, 0.0), '왼쪽 위', 'left up'),
            ((1.0, -1.0, 0.0), '오른쪽 아래', 'right down'),
            ((-1.0, -1.0, 0.0), '왼쪽 아래', 'left down'),
        )
        for vec, exp_ko, exp_en in cases:
            with self.subTest(vec=vec):
                got_ko, got_en = compute_ring_clearance_guidance(vec, vec, _IDENTITY)
                self.assertEqual(got_ko, exp_ko)
                self.assertEqual(got_en, exp_en)
                ko_folded = got_ko.casefold()
                for en_tok in ('up', 'down', 'left', 'right'):
                    self.assertNotIn(en_tok, ko_folded)

    def test_estimate_hud_focal_px_valid_and_bounds(self) -> None:
        cam_axes = (
            (0.046962447464466095, -0.9830521941184998, 0.17720770835876465),
            (0.9600430130958557, -0.004576890729367733, -0.2798145115375519),
            (0.27588337659835815, 0.18326786160469055, 0.9435575008392334),
        )
        phat = (0.5411, 0.32983, 0.77358)
        f_px = estimate_hud_focal_px(cam_axes, phat, 382.03)
        self.assertIsNotNone(f_px)
        self.assertAlmostEqual(f_px, 1049.1, delta=5.0)
        # Dead-center (< 1 deg), tiny dot (< 20 px), and invalid values fail closed to None.
        self.assertIsNone(estimate_hud_focal_px(_IDENTITY, (0.0, 0.0, 1.0), 300.0))
        self.assertIsNone(estimate_hud_focal_px(cam_axes, phat, 10.0))
        self.assertIsNone(estimate_hud_focal_px(cam_axes, phat, float('nan')))
        self.assertIsNone(estimate_hud_focal_px(None, phat, 389.16))
        self.assertIsNone(estimate_hud_focal_px(cam_axes, None, 389.16))
        self.assertIsNone(estimate_hud_focal_px(cam_axes, phat, True))

    def test_screen_pixel_reticle_ray_matches_live_21_eridani_targets(self) -> None:
        cam_axes = (
            (0.046962447464466095, -0.9830521941184998, 0.17720770835876465),
            (0.9600430130958557, -0.004576890729367733, -0.2798145115375519),
            (0.27588337659835815, 0.18326786160469055, 0.9435575008392334),
        )
        phat = (0.5411, 0.32983, 0.77358)
        frame = DssPlanetFrame(
            radius_m=77_058_530.4,
            distance_m=581_675_636.9,
            planet_dir_world=phat,
            planet_axes_world=_IDENTITY,
            rings=(
                DssRingGeometry(432345648147141314, 122_935_038.8, 147_198_826.1, (0.0, 0.99998, -0.00631), is_mapped=True),
                DssRingGeometry(468374445166105282, 147_298_824.8, 321_134_775.9, (0.0, 0.99998, -0.00631), is_mapped=True),
            ),
        )
        ticks = ((30.0, 153.6), (60.0, 246.15), (90.0, 322.8), (120.0, 390.05), (150.0, 450.85), (180.0, 506.75))
        f_px = 1049.13
        for inc, ang in ((141.0, 180.0), (134.0, 180.0), (152.0, 225.0), (40.0, 225.0), (134.0, 340.0)):
            qw = screen_polar_to_world(inc, ang, phat, cam_axes)
            self.assertTrue(
                is_world_point_ring_occluded(qw, frame, ticks=ticks, hud_focal_px=f_px),
                msg=f'expected ring occlusion at ({inc}, {ang})',
            )
        clear_qw = screen_polar_to_world(104.0, 141.5, phat, cam_axes)
        self.assertFalse(is_world_point_ring_occluded(clear_qw, frame, ticks=ticks, hud_focal_px=f_px))

    def test_sliver_clear_with_majority_ring_blocked_triggers_reposition(self) -> None:
        cam_axes = (
            (0.046962447464466095, -0.9830521941184998, 0.17720770835876465),
            (0.9600430130958557, -0.004576890729367733, -0.2798145115375519),
            (0.27588337659835815, 0.18326786160469055, 0.9435575008392334),
        )
        ship_axes = (
            (0.26002833247184753, -0.8907614946365356, 0.3727320730686188),
            (0.941616415977478, 0.31941676139831543, 0.10644963383674622),
            (-0.21387812495231628, 0.32329070568084717, 0.9218130707740784),
        )
        phat = (0.5411, 0.32983, 0.77358)
        frame = DssPlanetFrame(
            radius_m=77_058_530.4,
            distance_m=581_675_636.9,
            planet_dir_world=phat,
            planet_axes_world=_IDENTITY,
            rings=(
                DssRingGeometry(1, 122_935_038.8, 147_198_826.1, (0.0, 0.99998, -0.00631), is_mapped=True),
                DssRingGeometry(2, 147_298_824.8, 321_134_775.9, (0.0, 0.99998, -0.00631), is_mapped=True),
            ),
        )
        ticks = ((30.0, 153.6), (60.0, 246.15), (90.0, 322.8), (120.0, 390.05), (150.0, 450.85), (180.0, 506.75))
        f_px = 1049.13
        # Cover all clear points except a single 1-point sliver at (104, 141.5), leaving ring-blocked points uncovered.
        sliver = screen_polar_to_world(104.0, 141.5, phat, cam_axes)
        cos_sliver = math.cos(math.radians(8.0))
        impacts = [
            DssProbeImpact(pt, 0.005, 10.0)
            for pt in _FIB_SPHERE_400
            if not is_world_point_ring_occluded(pt, frame, ticks=ticks, hud_focal_px=f_px)
            and sum(pt[i] * sliver[i] for i in range(3)) < cos_sliver
        ]
        advice = evaluate_dss_coverage(
            frame, cam_axes, ship_axes, impacts, 22,
            current_target_world=sliver,
            ticks=ticks, hud_focal_px=f_px,
        )
        self.assertGreater(advice.clear_uncovered_count, 0)
        self.assertGreater(advice.ring_blocked_uncovered_count, 0)
        self.assertTrue(advice.all_remaining_ring_blocked)
        self.assertIsNotNone(advice.reposition_direction_ko)
        self.assertIsNotNone(advice.reposition_direction_en)
        self.assertIn('왼쪽', advice.reposition_direction_ko)
        self.assertIn('left', advice.reposition_direction_en)

    def test_exhausted_ring_skipped_candidates_triggers_reposition_instead_of_recycling(self) -> None:
        frame = _make_21_eridani_frame(elev_deg=19.45)
        # Skip all currently clear points on a ringed planet without covering them.
        clear_pts = [pt for pt in _FIB_SPHERE_400 if not is_world_point_ring_occluded(pt, frame)]
        self.assertGreater(len(clear_pts), 0)
        advice = evaluate_dss_coverage(
            frame, _IDENTITY, _IDENTITY, (), 22,
            ring_skipped_world=tuple(clear_pts),
        )
        self.assertTrue(advice.all_remaining_ring_blocked)
        self.assertIsNone(advice.recommended_target)
        self.assertIsNotNone(advice.reposition_direction_ko)
        self.assertIsNotNone(advice.reposition_direction_en)


if __name__ == '__main__':
    unittest.main()
