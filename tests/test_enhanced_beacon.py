"""Comprehensive offline KO/EN unit tests for the Enhanced 3D Beacon system."""
from __future__ import annotations

import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import wave

from elite_access.enhanced_beacon import (
    ASSETS_DIR,
    ColliderPoint,
    ColliderSoundscapeEngine,
    EnhancedBeaconRouter,
    MIN_BEACON_DUCK_SCALE,
    TurnCountdownMonitor,
    format_turn_directive,
    load_soundscape_wav_bytes,
    parse_speed_lookahead_scale,
    ship_angular_speed_deg_s,
    ship_local_linear_velocity,
)
from elite_access.i18n import use_language
from elite_access.launcher_settings import LauncherSettings, load_launcher_settings, save_launcher_settings
from elite_access.post_jump_avoidance import PostJumpAvoidanceAssist
from elite_access.spatial_beacon import SpatialCompassBeacon
from native.hubs.ship_state.bridges.collision import CollisionSpatialSnapshot
from native.hubs.ship_state.bridges.radar import RadarSnapshot, RadarSphere, compute_star_escape_vector
from native.hubs.scaleform.models import CompassSnapshot
from native.hubs.ship_state.views import ShipNavTargetView, ShipPhysicsView


def _sphere(x: float, y: float, z: float, radius: float, *, is_hazard: bool = False) -> RadarSphere:
    dist = (x * x + y * y + z * z) ** 0.5
    esc_vec, esc_code, behind_safe = compute_star_escape_vector(x, y, z)
    return RadarSphere(
        kind=('hazard_body' if is_hazard else 'body'),
        is_hazard=is_hazard,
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


class _FakeSoundscapeBackend:
    def __init__(self, *, wav_assets: dict[str, bytes], max_emitters: int) -> None:
        self.wav_assets = wav_assets
        self.max_emitters = max_emitters
        self.emitters: dict[int, tuple[str | None, tuple[float, float, float], float, float]] = {}
        self.oneshots: list[tuple[str, tuple[float, float, float], float]] = []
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
        self.oneshots.append((kind, position, gain))

    def close(self) -> None:
        self.closed = True


class _FakeCompassBackend:
    def __init__(self, *, solid_wav: bytes, chime_wav: bytes) -> None:
        self.calls: list[tuple[tuple[float, float, float], float, float]] = []
        self.chimes = 0
        self.closed = False

    def set_solid(self, position: tuple[float, float, float], gain: float, pitch_bend: float) -> None:
        self.calls.append((position, gain, pitch_bend))

    def play_lock_chime(self) -> None:
        self.chimes += 1

    def close(self) -> None:
        self.closed = True


class SoundscapeAssetsTests(unittest.TestCase):
    def test_approved_mono_44100_wav_assets_and_attribution_exist(self):
        expected = (
            'hazard_star_loop.wav',
            'planet_body_loop.wav',
            'normal_obstacle_loop.wav',
            'collision_impact.wav',
            'path_clear_chime.wav',
        )
        for fname in expected:
            p = ASSETS_DIR / fname
            self.assertTrue(p.is_file(), f'Missing approved soundscape asset: {p}')
            with wave.open(str(p), 'rb') as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 44100)
                self.assertGreater(wf.getnframes(), 10000)
        attr = ASSETS_DIR / 'ATTRIBUTION.md'
        self.assertTrue(attr.is_file())
        self.assertIn('elevenlabs.io', attr.read_text(encoding='utf-8').lower())

        loaded = load_soundscape_wav_bytes(ASSETS_DIR)
        self.assertEqual(
            set(loaded.keys()),
            {'hazard_star', 'planet_body', 'normal_obstacle', 'collision_impact', 'path_clear_chime'},
        )
        # Missing directory still falls back cleanly to valid mono WAV bytes
        with tempfile.TemporaryDirectory() as td:
            fb = load_soundscape_wav_bytes(Path(td))
            for data in fb.values():
                with wave.open(io.BytesIO(data), 'rb') as wf:
                    self.assertEqual(wf.getnchannels(), 1)
                    self.assertEqual(wf.getframerate(), 44100)


class SpeedLookaheadAndRouterTests(unittest.TestCase):
    def test_speed_lookahead_scales_monotonically_in_supercruise_and_normal_space(self):
        sc_slow, _ = parse_speed_lookahead_scale('30.0 km/s', supercruise=True)
        sc_mid, _ = parse_speed_lookahead_scale('500 Mm/s', supercruise=True)
        sc_fast, _ = parse_speed_lookahead_scale('25.0 c', supercruise=True)
        self.assertGreater(sc_mid, sc_slow)
        self.assertGreater(sc_fast, sc_mid)

        ns_slow, _ = parse_speed_lookahead_scale('45', supercruise=False)
        ns_fast, _ = parse_speed_lookahead_scale('420 m/s', supercruise=False)
        self.assertEqual(ns_slow, 1.0)
        self.assertGreater(ns_fast, 1.8)

    def test_star_occlusion_detours_smoothly_ducks_beacon_and_fires_path_clear(self):
        router = EnhancedBeaconRouter()
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        # Arrival hazard star dead ahead blocking the destination
        star_ahead = RadarSnapshot(
            visible=True,
            spheres=(_sphere(0.0, 0.0, 0.75, 0.28, is_hazard=True),),
        )
        sol1 = router.evaluate(
            dest_ahead,
            radar_snap=star_ahead,
            supercruise=True,
            speed_text='30.0 km/s',
            now_mono=10.0,
        )
        self.assertTrue(sol1.detour_active)
        self.assertTrue(sol1.detour_entered)
        self.assertFalse(sol1.path_just_cleared)
        self.assertEqual(sol1.detour_kind, 'hazard_star')
        # Star is placed at its actual 3D position (ahead +Y)
        self.assertEqual(len(sol1.colliders), 1)
        self.assertEqual(sol1.colliders[0].kind, 'hazard_star')
        self.assertGreater(sol1.colliders[0].position_unit[1], 0.9)
        # Beacon is deflected away from dead ahead and ducked (never cut off!)
        self.assertGreater(sol1.guided_off_axis_deg, 15.0)
        self.assertLess(sol1.beacon_duck_scale, 0.7)
        self.assertGreaterEqual(sol1.beacon_duck_scale, MIN_BEACON_DUCK_SCALE)

        # Second dead-center frame stays on the SAME deterministic side (no oscillation)
        sol2 = router.evaluate(
            dest_ahead,
            radar_snap=star_ahead,
            supercruise=True,
            speed_text='30.0 km/s',
            now_mono=10.2,
        )
        self.assertTrue(sol2.detour_active)
        self.assertFalse(sol2.detour_entered)
        self.assertGreater(sol1.guided_vector[2] * sol2.guided_vector[2], 0.0)

        # Once star moves safely behind (-Z in radar -> -Y in Synthizer), path clears cleanly after >= 0.75s hysteresis
        star_behind = RadarSnapshot(
            visible=True,
            spheres=(_sphere(-0.1, -0.1, -0.95, 0.25, is_hazard=True),),
        )
        sol_c1 = router.evaluate(dest_ahead, radar_snap=star_behind, supercruise=True, speed_text='30.0 km/s', now_mono=12.0)
        # Brief 0.2s clear must NOT prematurely fire path_clear (prevents rim chatter)
        sol_c2 = router.evaluate(dest_ahead, radar_snap=star_behind, supercruise=True, speed_text='30.0 km/s', now_mono=12.2)
        self.assertFalse(sol_c1.path_just_cleared)
        self.assertFalse(sol_c2.path_just_cleared)
        # Sustained >= 0.75s clearance fires path_just_cleared cleanly ONCE
        sol_c3 = router.evaluate(dest_ahead, radar_snap=star_behind, supercruise=True, speed_text='30.0 km/s', now_mono=12.85)
        self.assertTrue(sol_c3.path_just_cleared)
        self.assertFalse(sol_c3.detour_active)

    def test_distant_zero_radius_rear_sphere_at_447c_never_triggers_false_detour(self):
        """Regression test from live session 20261205T102958Z (447c Dromi flight)."""
        router = EnhancedBeaconRouter()
        dest_up = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.35, 0.50, 0.79), azimuth_deg=35.0, elevation_deg=52.0,
            off_axis_deg=60.0, aligned=False, validated=True,
        )
        distant_rear_dot = RadarSnapshot(
            visible=True,
            spheres=(_sphere(2.195, 3.071, -1.370, 0.0, is_hazard=False),),
        )
        sol = router.evaluate(
            dest_up,
            radar_snap=distant_rear_dot,
            supercruise=True,
            speed_text='447c',
            now_mono=50.0,
        )
        self.assertEqual(len(sol.colliders), 0)
        self.assertFalse(sol.detour_active)
        self.assertEqual(sol.beacon_duck_scale, 1.0)

        # Contrast: real live blocking star (radius=0.572, dist=2.428 ahead) MUST trigger detour!
        real_star = RadarSnapshot(
            visible=True,
            spheres=(_sphere(-0.248, -0.071, 2.414, 0.572, is_hazard=False),),
        )
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        sol_star = router.evaluate(
            dest_ahead,
            radar_snap=real_star,
            supercruise=True,
            speed_text='30.0 km/s',
            now_mono=55.0,
        )
        self.assertEqual(len(sol_star.colliders), 1)
        self.assertTrue(sol_star.detour_active)

    def test_multi_collider_gap_threading_places_each_collider_at_actual_3d_side(self):
        router = EnhancedBeaconRouter()
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        # Star on LEFT (-X), planet on RIGHT (+X) with an open center gap
        radar = RadarSnapshot(
            visible=True,
            spheres=(
                _sphere(-0.55, 0.0, 0.75, 0.22, is_hazard=True),
                _sphere(0.60, 0.0, 0.78, 0.20, is_hazard=False),
            ),
        )
        sol = router.evaluate(dest_ahead, radar_snap=radar, supercruise=True, speed_text='2.0 c', now_mono=20.0)
        self.assertEqual(len(sol.colliders), 2)
        kinds_x = {c.kind: c.position_unit[0] for c in sol.colliders}
        self.assertLess(kinds_x['hazard_star'], -0.4)   # Left ear!
        self.assertGreater(kinds_x['planet_body'], 0.4)  # Right ear!
        # Guided vector threads cleanly through the open 3D corridor (in front, centered laterally,
        # and strictly outside both bodies' angular radii!)
        self.assertTrue(sol.guided_in_front)
        self.assertLess(abs(sol.guided_vector[0]), 0.55)
        self.assertGreater(sol.guided_vector[1], 0.40)
        for c in sol.colliders:
            dot_gc = (
                sol.guided_vector[0] * c.position_unit[0]
                + sol.guided_vector[1] * c.position_unit[1]
                + sol.guided_vector[2] * c.position_unit[2]
            )
            ang_gc = __import__('math').degrees(__import__('math').acos(max(-1.0, min(1.0, dot_gc))))
            self.assertGreater(ang_gc, c.angular_radius_deg)

    def test_landing_approach_suppresses_destination_planet_repulsion(self):
        router = EnhancedBeaconRouter()
        dest_ahead = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        planet_ahead = RadarSnapshot(
            visible=True,
            spheres=(_sphere(0.0, -0.05, 0.70, 0.25, is_hazard=False),),
        )
        sol = router.evaluate(
            dest_ahead,
            radar_snap=planet_ahead,
            supercruise=True,
            landing_approach=True,
            body_is_planet=True,
            now_mono=30.0,
        )
        self.assertEqual(len(sol.colliders), 0)
        self.assertFalse(sol.detour_active)
        self.assertEqual(sol.beacon_duck_scale, 1.0)

    def test_final_system_arrival_star_with_no_target_still_fires_star_fire_and_escape_beacon(self):
        """Regression from live Matet arrival (20261205T110839Z @ 11:24:01Z):
        No next route target selected (`compass_snap=None`) and arrival star still in shader 9
        (`is_hazard=False`, xyz=(1.386, -1.194, 2.833), radius=0.753) -> MUST classify as
        `hazard_star`, activate detour, and synthesize an active guided beacon steering up-left!
        """
        router = EnhancedBeaconRouter()
        matet_star = RadarSnapshot(
            visible=True,
            spheres=(_sphere(1.386, -1.194, 2.833, 0.753, is_hazard=False),),
        )
        sol = router.evaluate(
            None,
            radar_snap=matet_star,
            supercruise=True,
            speed_text='30.0 km/s',
            body_is_planet=False,
            recent_jump_arrival=True,
            now_mono=60.0,
        )
        self.assertEqual(len(sol.colliders), 1)
        self.assertEqual(sol.colliders[0].kind, 'hazard_star')
        self.assertTrue(sol.detour_active)
        self.assertEqual(sol.detour_kind, 'hazard_star')
        self.assertIsNotNone(sol.guided_snapshot)
        self.assertTrue(sol.guided_snapshot.active)
        # Star is at right-below (+X, -Z in Synthizer) -> guide beacon MUST steer left-up (-X, +Z)
        self.assertLess(sol.guided_vector[0], -0.15)
        self.assertGreater(sol.guided_vector[2], 0.15)

    def test_supercruise_impact_breaks_locked_aligned_silence_for_ringed_planet(self):
        """Regression from live Dromi 2 A Ring encounter (20261205T114557Z @ 12:01:44Z):
        Ship locked aligned on Mawson Dock while planet core sits 71 deg off-axis (`xyz=(3.717, -1.627, 1.372)`,
        `radius=0.325`), HUD flashes IMPACT -> MUST immediately force detour and wake up the silent 3D beacon!
        """
        router = EnhancedBeaconRouter()
        dest_locked = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        ringed_planet = RadarSnapshot(
            visible=True,
            spheres=(_sphere(3.717, -1.627, 1.372, 0.325, is_hazard=False),),
        )
        sol = router.evaluate(
            dest_locked,
            radar_snap=ringed_planet,
            supercruise=True,
            speed_text='1.5 c',
            body_is_planet=False,
            recent_jump_arrival=False,
            impact=True,
            now_mono=70.0,
        )
        self.assertTrue(sol.detour_active)
        self.assertEqual(sol.detour_kind, 'planet_body')
        self.assertEqual(len(sol.colliders), 1)
        self.assertGreaterEqual(sol.colliders[0].threat, 0.85)
        # Deflected cleanly left-up away from planet at 2 o'clock below!
        self.assertLess(sol.guided_vector[0], -0.25)
        self.assertGreater(sol.guided_vector[2], 0.15)
        # Verify SpatialCompassBeacon wakes up from locked_aligned silence immediately!
        created: list[_FakeCompassBackend] = []
        beacon = SpatialCompassBeacon(
            backend_factory=lambda *, solid_wav, chime_wav: (
                created.append(_FakeCompassBackend(solid_wav=solid_wav, chime_wav=chime_wav)) or created[-1]
            )
        )
        try:
            beacon.set_enabled(True)
            beacon.update_compass(dest_locked, suppress_lock_chime=False)
            for _ in range(10):
                beacon.step_once()
            self.assertEqual(created[0].calls[-1][1], 0.0)  # Was silent while locked aligned
            # IMPACT detour arrives -> immediately breaks silence and guides left-up!
            beacon.set_duck_scale(sol.beacon_duck_scale)
            beacon.update_compass(sol.guided_snapshot, suppress_lock_chime=sol.detour_active)
            for _ in range(10):
                beacon.step_once()
            pos, gain, _pitch = created[0].calls[-1]
            self.assertGreater(gain, 0.20)
            self.assertLess(pos[0], -0.4)
        finally:
            beacon.close()

    def test_normal_space_collision_obstacle_placed_at_actual_impact_side(self):
        router = EnhancedBeaconRouter()
        dest = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        # Obstacle wall on LEFT-FRONT (-12m right, 0m up, +28m forward), escape normal points RIGHT (+X)
        col = CollisionSpatialSnapshot(
            ship_position=(0.0, 0.0, 0.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            impact_state=2,
            proximity_state=2,
            impact_distance_m=30.0,
            impact_local_ruf=(-12.0, 0.0, 28.0),
            escape_local_ruf=(0.9, 0.2, 0.1),
            escape_direction_code='right',
        )
        sol = router.evaluate(dest, collision_snap=col, supercruise=False, speed_text='180 m/s', now_mono=40.0)
        self.assertEqual(len(sol.colliders), 1)
        self.assertEqual(sol.colliders[0].kind, 'normal_obstacle')
        self.assertLess(sol.colliders[0].position_unit[0], -0.25)  # Obstacle sound on LEFT!
        self.assertTrue(sol.detour_active)
        self.assertGreater(sol.guided_vector[0], 0.25)  # Guide beacon steers RIGHT away from wall!
        self.assertLess(sol.beacon_duck_scale, 0.65)
        self.assertGreaterEqual(sol.beacon_duck_scale, MIN_BEACON_DUCK_SCALE)


class SoundscapeEngineAndDuckingTests(unittest.TestCase):
    def test_spatial_beacon_smooth_ducking_never_mutes_and_suppresses_detour_lock_chime(self):
        created: list[_FakeCompassBackend] = []
        beacon = SpatialCompassBeacon(
            backend_factory=lambda *, solid_wav, chime_wav: (
                created.append(_FakeCompassBackend(solid_wav=solid_wav, chime_wav=chime_wav)) or created[-1]
            )
        )
        try:
            beacon.set_enabled(True)
            off = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.5, 0.866, 0.0), azimuth_deg=30.0, elevation_deg=0.0,
                off_axis_deg=30.0, aligned=False, validated=True,
            )
            beacon.update_compass(off)
            for _ in range(15):
                beacon.step_once()
            full_gain = created[0].calls[-1][1]

            beacon.set_duck_scale(0.40)
            for _ in range(20):
                beacon.step_once()
            ducked_gain = created[0].calls[-1][1]
            self.assertGreater(ducked_gain, 0.18)
            self.assertLess(ducked_gain, full_gain * 0.55)

            # Aligning while detour is active must NOT fire the final lock chime
            aligned_detour = CompassSnapshot(
                active=True, in_front=True, prev_dir=1,
                vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
                off_axis_deg=0.0, aligned=True, validated=True,
            )
            beacon.update_compass(aligned_detour, suppress_lock_chime=True)
            for _ in range(8):
                beacon.step_once()
            self.assertEqual(created[0].chimes, 0)

            # Once detour clears, real destination alignment fires lock chime once
            beacon.update_compass(aligned_detour, suppress_lock_chime=False)
            beacon.step_once()
            self.assertEqual(created[0].chimes, 1)
        finally:
            beacon.close()

    def test_collider_soundscape_multi_emitter_impact_and_path_clear(self):
        created: list[_FakeSoundscapeBackend] = []
        engine = ColliderSoundscapeEngine(
            enabled=True,
            start_thread=False,
            backend_factory=lambda *, wav_assets, max_emitters: (
                created.append(_FakeSoundscapeBackend(wav_assets=wav_assets, max_emitters=max_emitters)) or created[-1]
            ),
        )
        try:
            c_star = ColliderPoint(
                collider_id='sc:0', kind='hazard_star', position_unit=(-0.8, 0.6, 0.0),
                gain=0.9, pitch_bend=1.04, threat=0.9, angular_radius_deg=25.0,
                off_axis_deg=53.0, distance_metric=0.6,
            )
            c_planet = ColliderPoint(
                collider_id='sc:1', kind='planet_body', position_unit=(0.7, 0.7, -0.1),
                gain=0.7, pitch_bend=1.0, threat=0.6, angular_radius_deg=18.0,
                off_axis_deg=45.0, distance_metric=0.8,
            )
            engine.update_colliders((c_star, c_planet))
            for _ in range(8):
                engine.step_once()
            self.assertEqual(len(created), 1)
            b = created[0]
            self.assertEqual(b.emitters[0][0], 'hazard_star')
            self.assertLess(b.emitters[0][1][0], -0.5)  # Left side in 3D space (unit sphere)
            self.assertGreater(b.emitters[0][2], 0.5)
            self.assertEqual(b.emitters[1][0], 'planet_body')
            self.assertGreater(b.emitters[1][1][0], 0.5)  # Right side in 3D space (unit sphere)

            engine.play_path_clear_chime()
            self.assertTrue(engine.play_impact((-0.6, 0.8, 0.0), now_mono=100.0))
            # Cooldown suppresses immediate duplicate impact
            self.assertFalse(engine.play_impact((-0.6, 0.8, 0.0), now_mono=100.3))
            engine.step_once()
            kinds = [o[0] for o in b.oneshots]
            self.assertEqual(kinds, ['path_clear_chime', 'collision_impact'])
            self.assertLess(b.oneshots[1][1][0], -0.5)  # Directional impact on left

            # Docking silences all emitters smoothly
            engine.update_context(docked=True)
            for _ in range(15):
                engine.step_once()
            self.assertEqual(b.emitters[0][2], 0.0)
            self.assertEqual(b.emitters[1][2], 0.0)
        finally:
            engine.close()
        self.assertTrue(created[0].closed)


class TurnDirectiveAndCountdownTests(unittest.TestCase):
    def test_format_turn_directive_bilingual_front_rear_detour_and_aligned(self):
        front_ru = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.55, 0.78, 0.26), azimuth_deg=35.0, elevation_deg=15.0,
            off_axis_deg=38.0, aligned=False, validated=True,
        )
        rear_r = CompassSnapshot(
            active=True, in_front=False, prev_dir=3,
            vector=(0.76, -0.64, 0.0), azimuth_deg=130.0, elevation_deg=0.0,
            off_axis_deg=130.0, aligned=False, validated=True,
        )
        aligned = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0,
            off_axis_deg=0.0, aligned=True, validated=True,
        )
        with use_language('ko'):
            txt_ru = format_turn_directive(front_ru)
            self.assertIn('오른쪽으로 35도', txt_ru)
            self.assertIn('위로 15도', txt_ru)
            self.assertIn('회전', txt_ru)
            self.assertIn('오른쪽 뒤로 130도 회전', format_turn_directive(rear_r))
            self.assertIn('항성 우회', format_turn_directive(front_ru, detour_active=True, detour_kind='hazard_star'))
            self.assertEqual(
                format_turn_directive(aligned, detour_active=True, detour_kind='planet_body'),
                '행성 우회 방향 유지',
            )
            self.assertEqual(format_turn_directive(aligned, jump_ready=True), '정면 정렬, 점프 가능')
        with use_language('en'):
            txt_en = format_turn_directive(front_ru)
            self.assertIn('Turn right 35 degrees', txt_en)
            self.assertIn('up 15 degrees', txt_en)
            self.assertIn('Turn right behind 130 degrees', format_turn_directive(rear_r))
            self.assertIn('Star detour', format_turn_directive(front_ru, detour_active=True, detour_kind='hazard_star'))
            self.assertEqual(
                format_turn_directive(aligned, detour_active=True, detour_kind='planet_body'),
                'Hold planet detour heading',
            )
            self.assertEqual(format_turn_directive(aligned, jump_ready=True), 'Aligned ahead, ready to jump')

    def test_turn_countdown_monitor_real_time_steps_manual_sync_and_quiet_mode(self):
        def _snap(az: float, el: float = 0.0, *, in_front: bool = True, off: float | None = None):
            off_v = abs(az) if off is None else off
            return CompassSnapshot(
                active=True, in_front=in_front, prev_dir=(1 if in_front else 3),
                vector=(0.5, 0.866 if in_front else -0.866, 0.0),
                azimuth_deg=az, elevation_deg=el, off_axis_deg=off_v,
                aligned=(in_front and off_v <= 5.5), validated=True,
            )

        with use_language('ko'):
            mon = TurnCountdownMonitor(step_cooldown_s=0.35, settle_delay_s=0.35, manual_suppress_s=2.0)
            # Initial seed is silent
            self.assertIsNone(mon.update(_snap(100.0, in_front=False, off=100.0), now_mono=1.0))
            # Crossing 90 deg while turning closer
            c90 = mon.update(_snap(88.0, off=88.0), now_mono=1.5)
            self.assertIsNotNone(c90)
            self.assertIn('90도', c90[0])
            # Crossing 60 deg
            c60 = mon.update(_snap(58.0, off=58.0), now_mono=2.0)
            self.assertIsNotNone(c60)
            self.assertIn('60도', c60[0])
            # Crossing 30 deg -> 15 deg
            c30 = mon.update(_snap(28.0, off=28.0), now_mono=2.5)
            self.assertIsNotNone(c30)
            self.assertIn('30도', c30[0])
            c15 = mon.update(_snap(14.0, off=14.0), now_mono=3.0)
            self.assertIsNotNone(c15)
            self.assertIn('15도', c15[0])

            # Manual Left Alt + G suppresses immediate duplicate chatter (Issue #44)
            mon.note_manual_read(now_mono=4.0)
            self.assertIsNone(mon.update(_snap(35.0, off=35.0), now_mono=4.5))

            # Quiet verbosity suppresses step chatter but still speaks detour_entered and path_just_cleared
            det = mon.update(
                _snap(40.0, off=40.0),
                detour_active=True,
                detour_kind='hazard_star',
                detour_entered=True,
                verbosity='quiet',
                now_mono=10.0,
            )
            self.assertIsNotNone(det)
            self.assertIn('항성 우회', det[0])
            clr = mon.update(
                _snap(18.0, off=18.0),
                detour_active=False,
                path_just_cleared=True,
                verbosity='quiet',
                now_mono=12.0,
            )
            self.assertIsNotNone(clr)
            self.assertEqual(clr[0], '경로 개방')

        with use_language('en'):
            mon_en = TurnCountdownMonitor(step_cooldown_s=0.35)
            self.assertIsNone(mon_en.update(_snap(-50.0, off=50.0), now_mono=1.0))
            c45 = mon_en.update(_snap(-44.0, off=44.0), now_mono=1.5)
            self.assertIsNotNone(c45)
            self.assertIn('Left 45 degrees', c45[0])


class SeamlessPostJumpTests(unittest.TestCase):
    def test_seamless_dethrottle_only_stops_at_zero_and_skips_auto_pitch_and_cruise(self):
        t_s = [100.0]
        sent: list[str] = []
        outcomes: list[str] = []

        def clk() -> int:
            return int(t_s[0] * 1_000_000_000)

        def sender(key, _mods, dur):
            sent.append(key)
            t_s[0] += dur
            return True

        bindings = {
            'confirmed': True,
            'actions_by_context': {
                'ship': {
                    'SetSpeedZero': [{'device': 'Keyboard', 'key': 'Key_X', 'modifiers': []}],
                    'SetSpeed50': [{'device': 'Keyboard', 'key': 'Key_F3', 'modifiers': []}],
                    'PitchUpButton': [{'device': 'Keyboard', 'key': 'Key_I', 'modifiers': []}],
                },
            },
        }
        assist = PostJumpAvoidanceAssist(
            key_sender=sender,
            on_complete=outcomes.append,
            bindings=bindings,
            enabled=True,
            seamless_dethrottle_only=True,
            clock_ns=clk,
        )
        assist._ensure_thread_locked = lambda: None
        assist.update_context(supercruise=True, docked=False, gui_focus=0, dashboard_open=False, foreground=True)
        self.assertTrue(assist.on_hyperspace_arrival(star_class='G', ship_name='Sidewinder'))

        # Step 1 sends SetSpeedZero only
        res1 = assist.step_once()
        self.assertEqual(res1[0], 'stop_speed')
        self.assertEqual(sent, ['Key_X'])

        # After settle wait, completes immediately with 'seamless_ready' (zero PitchUp/SetSpeed50 keys!)
        t_s[0] += 0.30
        assist.update_hud(SimpleNamespace(throttle_desired=0.0, heat_text='50%', cruise_alignment=None))
        self.assertIsNone(assist.step_once())
        self.assertEqual(outcomes, ['seamless_ready'])
        self.assertEqual(sent, ['Key_X'])
        self.assertFalse(assist.active)

    def test_seamless_dethrottle_waits_for_witchspace_exit_and_confirms_stop(self):
        t_s = [200.0]
        sent: list[str] = []
        outcomes: list[str] = []

        def clk() -> int:
            return int(t_s[0] * 1_000_000_000)

        def sender(key, _mods, dur):
            sent.append(key)
            t_s[0] += dur
            return True

        bindings = {
            'confirmed': True,
            'actions_by_context': {
                'ship': {'SetSpeedZero': [{'device': 'Keyboard', 'key': 'Key_X', 'modifiers': []}]},
            },
        }
        assist = PostJumpAvoidanceAssist(
            key_sender=sender,
            on_complete=outcomes.append,
            bindings=bindings,
            enabled=True,
            seamless_dethrottle_only=True,
            clock_ns=clk,
        )
        assist._ensure_thread_locked = lambda: None
        # Still inside witchspace tunnel (fsd_jump=True, supercruise=False)
        assist.update_context(supercruise=False, fsd_jump=True, docked=False, gui_focus=0, dashboard_open=False, foreground=True)
        self.assertTrue(assist.on_hyperspace_arrival(star_class='M', ship_name='Sidewinder'))

        self.assertEqual(assist.step_once()[0], 'stop_speed')
        t_s[0] += 0.35
        # Must NOT complete while still in witchspace!
        self.assertIsNone(assist.step_once())
        self.assertEqual(outcomes, [])
        self.assertTrue(assist.active)

        # Witchspace finishes at +1.4s -> sends confirmation SetSpeedZero, then completes!
        t_s[0] += 1.1
        assist.update_context(supercruise=True, fsd_jump=False)
        self.assertEqual(assist.step_once()[0], 'stop_speed')
        self.assertEqual(len(sent), 2)
        t_s[0] += 0.30
        self.assertIsNone(assist.step_once())
        self.assertEqual(outcomes, ['seamless_ready'])
        self.assertFalse(assist.active)

    def test_launcher_settings_seamless_post_jump_beacon_default_and_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            project = Path(td)
            self.assertTrue(LauncherSettings().seamless_post_jump_beacon)
            saved_off = save_launcher_settings(project, LauncherSettings(seamless_post_jump_beacon=False))
            self.assertFalse(saved_off.seamless_post_jump_beacon)
            self.assertFalse(load_launcher_settings(project).seamless_post_jump_beacon)
            # Legacy mapping without field defaults to True
            self.assertTrue(LauncherSettings.from_mapping({'verbosity': 'normal'}).seamless_post_jump_beacon)


class ShipStateHubEnhancedBeaconTests(unittest.TestCase):
    def test_native_speed_overrides_missing_or_stale_hud_speed_text(self):
        # Supercruise 16.5c directly from EngineSystem (no Scaleform speed_text needed!)
        scale_sc, mps_sc = parse_speed_lookahead_scale(
            None,
            supercruise=True,
            speed_ms_native=16.5 * 299_792_458.0,
        )
        self.assertGreater(scale_sc, 2.2)
        self.assertAlmostEqual(mps_sc, 16.5 * 299_792_458.0, delta=1e5)

        # Normal space 340 m/s overrides stale "0" HUD text
        scale_ns, mps_ns = parse_speed_lookahead_scale(
            '0',
            supercruise=False,
            speed_ms_native=340.0,
        )
        self.assertGreater(scale_ns, 1.7)
        self.assertAlmostEqual(mps_ns, 340.0, places=2)

    def test_directional_closing_velocity_distinguishes_approaching_vs_receding(self):
        col = CollisionSpatialSnapshot(
            impact_state=0,
            proximity_state=1,
            impact_local_ruf=(0.0, 0.0, 120.0),
            escape_local_ruf=(1.0, 0.0, 0.0),
            impact_distance_m=120.0,
            ship_position=(0.0, 0.0, 0.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
        )
        phys_closing = ShipPhysicsView(
            ship_pos=(0.0, 0.0, 0.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            linear_velocity=(0.0, 0.0, 220.0),
            angular_velocity=(0.0, 0.0, 0.0),
            speed_m_s=220.0,
        )
        phys_receding = ShipPhysicsView(
            ship_pos=(0.0, 0.0, 0.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            linear_velocity=(0.0, 0.0, -220.0),
            angular_velocity=(0.0, 0.0, 0.0),
            speed_m_s=220.0,
        )
        self.assertEqual(ship_local_linear_velocity(phys_closing), (0.0, 220.0, 0.0))
        self.assertEqual(ship_local_linear_velocity(phys_receding), (0.0, -220.0, 0.0))

        sol_close = EnhancedBeaconRouter().evaluate(
            None,
            collision_snap=col,
            supercruise=False,
            speed_ms_native=220.0,
            ship_physics=phys_closing,
            now_mono=10.0,
        )
        sol_recede = EnhancedBeaconRouter().evaluate(
            None,
            collision_snap=col,
            supercruise=False,
            speed_ms_native=220.0,
            ship_physics=phys_receding,
            now_mono=10.0,
        )
        self.assertEqual(sol_close.telemetry_source, 'ship_state_hub')
        self.assertGreater(sol_close.colliders[0].threat, sol_recede.colliders[0].threat)

    def test_angular_velocity_suppresses_premature_settle_during_slow_turn(self):
        phys_turning = ShipPhysicsView(
            ship_pos=(0.0, 0.0, 0.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            linear_velocity=(0.0, 0.0, 0.0),
            angular_velocity=(0.0, 0.20, 0.0),  # ~11.46 deg/s
            speed_m_s=0.0,
        )
        ang_dps = ship_angular_speed_deg_s(phys_turning)
        self.assertIsNotNone(ang_dps)
        self.assertGreater(ang_dps, 10.0)

        mon = TurnCountdownMonitor(step_cooldown_s=0.35, settle_delay_s=0.35)
        s0 = CompassSnapshot(active=True, in_front=True, vector=(0.6428, 0.7660, 0.0), azimuth_deg=40.0, elevation_deg=0.0, off_axis_deg=40.0, aligned=False, validated=True)
        s1 = CompassSnapshot(active=True, in_front=True, vector=(0.5736, 0.8192, 0.0), azimuth_deg=35.0, elevation_deg=0.0, off_axis_deg=35.0, aligned=False, validated=True)
        self.assertIsNone(mon.update(s0, angular_speed_deg_s=ang_dps, now_mono=10.0))
        self.assertIsNone(mon.update(s1, angular_speed_deg_s=ang_dps, now_mono=10.1))
        # Even after 0.5s with <3 deg delta, active angular velocity keeps turn moving (no premature settle!)
        self.assertIsNone(mon.update(s1, angular_speed_deg_s=ang_dps, now_mono=10.6))
        # Once rotation stops (0 deg/s) and settle_delay elapses, settle readout fires cleanly!
        cue = mon.update(s1, angular_speed_deg_s=0.0, now_mono=11.05)
        self.assertIsNotNone(cue)
        self.assertEqual(cue[2], 'beacon:turn_settle')

    def test_nav_target_safe_disengage_and_bilingual_directive(self):
        nav = ShipNavTargetView(
            locked_target_id=12001,
            system_target_count=85,
            target_name='Fuzong Base',
            target_system='Orna',
            target_type_code=8,
            target_type_name='starport',
            distance_m=650_000.0,
            compass_mode=8,
            compass_mode_name='nav_destination',
            cruise_approach_active=True,
            safe_disengage_ready=True,
            cruise_dist_m=650_000.0,
            cruise_dist_min_m=0.0,
            cruise_dist_max_m=1_000_000.0,
            cruise_speed_m_s=420_000.0,
            cruise_speed_max_m_s=1_000_000.0,
        )
        aligned_cmp = CompassSnapshot(
            active=True,
            in_front=True,
            vector=(0.0, 1.0, 0.0),
            azimuth_deg=0.0,
            elevation_deg=0.0,
            off_axis_deg=0.0,
            aligned=True,
            validated=True,
        )
        sol = EnhancedBeaconRouter().evaluate(
            aligned_cmp,
            supercruise=True,
            speed_ms_native=420_000.0,
            nav_target=nav,
            now_mono=50.0,
        )
        self.assertTrue(sol.safe_disengage_ready)
        self.assertFalse(sol.speed_too_fast)
        self.assertAlmostEqual(sol.nav_distance_m, 650_000.0, places=1)
        self.assertAlmostEqual(sol.nav_eta_s, 650_000.0 / 420_000.0, places=2)
        self.assertEqual(sol.telemetry_source, 'ship_state_hub')
        rec = sol.to_record()
        self.assertTrue(rec['safe_disengage_ready'])
        self.assertEqual(rec['telemetry_source'], 'ship_state_hub')

        with use_language('ko'):
            ko = format_turn_directive(aligned_cmp, destination_name='Fuzong Base', safe_disengage_ready=True)
            self.assertIn('안전 해제 가능', ko)
        with use_language('en'):
            en = format_turn_directive(aligned_cmp, destination_name='Fuzong Base', safe_disengage_ready=True)
            self.assertIn('safe disengage ready', en.lower())

    def test_low_speed_supercruise_ignores_thruster_leak_and_rejects_hyperspace_ang_spike(self):
        # In <0.01c Supercruise, 221 m/s thruster leak must fall back to HUD '420 km/s'
        scale_sc, mps_sc = parse_speed_lookahead_scale(
            '420 km/s',
            supercruise=True,
            speed_ms_native=221.08,
        )
        self.assertAlmostEqual(mps_sc, 420_000.0, places=1)
        self.assertGreater(scale_sc, 1.2)

        # Hyperspace angular velocity spike (>360 deg/s) returns None instead of blocking settle
        phys_spike = ShipPhysicsView(
            ship_pos=(0.0, 0.0, 0.0),
            ship_right=(1.0, 0.0, 0.0),
            ship_up=(0.0, 1.0, 0.0),
            ship_forward=(0.0, 0.0, 1.0),
            linear_velocity=(0.0, 0.0, 0.0),
            angular_velocity=(233.8, 0.0, 0.0),
            speed_m_s=0.0,
        )
        self.assertIsNone(ship_angular_speed_deg_s(phys_spike))

    def test_radar_contact_directive_preserves_lock_hint_and_callback_safety_and_wav_guards(self):
        import queue
        import threading
        from elite_access.runtime import ProductWorker

        # 1) format_turn_directive delegates radar_contact to format_compass_direction with lock_key_hint
        rad_contact = CompassSnapshot(
            active=True,
            in_front=True,
            prev_dir=1,
            vector=(0.5, 0.866, 0.0),
            azimuth_deg=30.0,
            elevation_deg=0.0,
            off_axis_deg=30.0,
            aligned=False,
            validated=True,
            source='radar_contact',
            target_name='Unlocked hostile ship',
            target_distance='1.4 km',
        )
        with use_language('ko'):
            ko_txt = format_turn_directive(rad_contact, destination_name='미잠금 적대 함선', lock_key_hint='T')
            self.assertIn('T', ko_txt)
        with use_language('en'):
            en_txt = format_turn_directive(rad_contact, destination_name='Unlocked hostile ship', lock_key_hint='T')
            self.assertIn('T', en_txt)

        # 2) load_soundscape_wav_bytes rejects corrupt non-RIFF/WAVE files and falls back cleanly
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / 'hazard_star_loop.wav').write_bytes(b'NOT_A_WAV_FILE_' * 10)
            wavs = load_soundscape_wav_bytes(p)
            self.assertEqual(wavs['hazard_star'][:4], b'RIFF')
            self.assertEqual(wavs['hazard_star'][8:12], b'WAVE')

        # 3) SpatialCompassBeacon.set_duck_scale rejects bool and NaN cleanly
        sb = SpatialCompassBeacon()
        try:
            sb.set_duck_scale(True)  # type: ignore[arg-type]
            self.assertEqual(sb._target_duck_scale, 1.0)
            sb.set_duck_scale(float('nan'))
            self.assertEqual(sb._target_duck_scale, 1.0)
            sb.set_duck_scale(0.45)
            self.assertAlmostEqual(sb._target_duck_scale, 0.45, places=3)
        finally:
            sb.close()

        # 4) _evaluate_enhanced_beacon(from_callback=True) never reads unlocked engine.read_state
        #    and never pushes radar_contact/radar_target to compass_align.
        rt = object.__new__(ProductWorker)
        rt.engine = SimpleNamespace(read_state=lambda _sid: (_ for _ in ()).throw(AssertionError('engine.read_state called from callback!')))
        rt.provider = None
        rt.controller = None
        rt.dashboard_gate = None
        rt.input_observer = None
        rt.post_jump_avoidance = None
        rt.star_avoidance = None
        rt.ship_computer_monitor = None
        rt.collider_soundscape = None
        rt.enhanced_router = EnhancedBeaconRouter()
        rt.turn_countdown = TurnCountdownMonitor()
        rt._enhanced_lock = threading.RLock()
        rt._enhanced_speech_queue = queue.SimpleQueue()
        rt._owner_thread_id = threading.get_ident()
        rt._proximity_audio_enabled = False
        rt._latest_radar_snap = None
        rt._latest_collision_snap = None
        rt._latest_hud_speed_text = None
        rt._latest_enhanced_solution = None
        rt._latest_raw_compass_snap = None
        rt._last_sc_impact_mono = -1e9
        rt._last_fsd_jump_arrival_mono = -1e9
        rt._escape_align_active = False
        rt._star_blocks_forward_path = False
        rt._cached_enhanced_ctx = {
            'docked': False,
            'supercruise': False,
            'glide': False,
            'overheating': False,
            'scooping': False,
            'gui_focus': 0,
            'dash_open': False,
            'is_fg': True,
            'body_name': None,
            'dest_name': None,
            'near_planet': False,
            'approach_bid': None,
            'dest_bid': None,
            'verbosity': 'normal',
            'post_jump_active': False,
        }
        rt.state = {}
        beacon_calls = []
        align_calls = []
        rt.spatial_beacon = SimpleNamespace(
            enabled=True,
            set_duck_scale=lambda s: None,
            update_compass=lambda snap, suppress_lock_chime=False: beacon_calls.append((snap, suppress_lock_chime)),
        )
        rt.compass_align = SimpleNamespace(
            update_context=lambda **_kw: None,
            update_compass=lambda snap: align_calls.append(snap),
        )
        sol = rt._evaluate_enhanced_beacon(compass_snap=rad_contact, enqueue_speech=True, from_callback=True)
        self.assertIsNotNone(sol)
        self.assertEqual(len(beacon_calls), 1)
        self.assertEqual(align_calls, [None])
        # Callback must not mutate rt.state directly
        self.assertEqual(rt.state, {})

    def test_qa_regressions_heat_witchspace_interdiction_passthrough_and_teardown(self):
        import queue
        import threading
        import time
        from elite_access.runtime import ProductWorker

        # (a) _fresh_heat_pct() reads numeric ShipStateSnapshot.best_heat_percent cleanly
        rt_h = object.__new__(ProductWorker)
        rt_h.provider = None
        rt_h._latest_heat_pct = None
        rt_h._latest_heat_pct_mono = 0.0
        rt_h._latest_ship_state_snapshot = lambda: SimpleNamespace(
            best_heat_percent=64.5,
            captured_mono=time.monotonic(),
        )
        self.assertAlmostEqual(rt_h._fresh_heat_pct(), 64.5, places=1)

        # (b) seamless_dethrottle_only waits for witchspace exit even if HUD throttle_desired > 0.05
        t_ns = [1_000_000_000]
        sent = []
        completed = []
        pja = PostJumpAvoidanceAssist(
            key_sender=lambda k, mods, dur: (sent.append((k, t_ns[0])), True)[1],
            on_complete=lambda out: completed.append(out),
            enabled=True,
            seamless_dethrottle_only=True,
            clock_ns=lambda: t_ns[0],
        )
        pja._ensure_thread_locked = lambda: None
        try:
            pja.update_context(docked=False, supercruise=False, fsd_jump=True, gui_focus=0, dashboard_open=False, foreground=True)
            pja.update_hud(SimpleNamespace(throttle_desired=1.0, heat_text='40%', cruise_alignment=''))
            self.assertTrue(pja.on_hyperspace_arrival(star_class='G', ship_name='Sidewinder'))
            pja.step_once()  # initial SetSpeedZero sent on arrival
            self.assertEqual(len(sent), 1)
            # Advance past settle while STILL in witchspace with throttle_desired=1.0:
            # MUST NOT burn confirmation retry inside witchspace!
            t_ns[0] += 600_000_000
            pja.step_once()
            self.assertEqual(len(sent), 1)
            self.assertEqual(completed, [])
            # Now witchspace exits (fsd_jump=False, supercruise=True): confirmation retry fires post-exit!
            pja.update_context(docked=False, supercruise=True, fsd_jump=False, gui_focus=0, dashboard_open=False, foreground=True)
            t_ns[0] += 200_000_000
            pja.step_once()
            self.assertEqual(len(sent), 2)
            # After settle, completes cleanly with 'seamless_ready'
            t_ns[0] += 500_000_000
            pja.step_once()
            self.assertEqual(completed, ['seamless_ready'])
        finally:
            pja.close()

        # (c) _evaluate_enhanced_beacon keeps compass_align suspended during interdiction
        #     and stops cleanly after self.stop.set() without respawning ColliderSoundscapeEngine.
        rt = object.__new__(ProductWorker)
        rt.stop = threading.Event()
        rt.engine = SimpleNamespace(make_message=lambda *a, **kw: (a, kw))
        rt.provider = None
        rt.controller = None
        rt.dashboard_gate = None
        rt.input_observer = None
        rt.post_jump_avoidance = None
        rt.star_avoidance = None
        rt.ship_computer_monitor = None
        rt.collider_soundscape = None
        rt.enhanced_router = EnhancedBeaconRouter()
        rt.turn_countdown = TurnCountdownMonitor()
        rt._enhanced_lock = threading.RLock()
        rt._enhanced_speech_queue = queue.SimpleQueue()
        rt._owner_thread_id = threading.get_ident()
        rt._proximity_audio_enabled = True
        rt._latest_radar_snap = None
        rt._latest_radar_snap_mono = 0.0
        rt._latest_collision_snap = None
        rt._latest_hud_speed_text = None
        rt._latest_enhanced_solution = None
        rt._latest_raw_compass_snap = None
        rt._last_sc_impact_mono = -1e9
        rt._last_fsd_jump_arrival_mono = -1e9
        rt._escape_align_active = False
        rt._star_blocks_forward_path = False
        rt._cached_enhanced_ctx = {
            'docked': False, 'supercruise': True, 'glide': False,
            'overheating': False, 'scooping': False, 'interdicted': True,
            'docking_computer': False, 'gui_focus': 0, 'dash_open': False,
            'is_fg': True, 'body_name': None, 'dest_name': None,
            'near_planet': False, 'approach_bid': None, 'dest_bid': None,
            'verbosity': 'normal', 'post_jump_active': False,
        }
        rt.state = {}
        align_ctx = []
        rt.spatial_beacon = SimpleNamespace(
            enabled=True,
            set_duck_scale=lambda s: None,
            update_compass=lambda snap, suppress_lock_chime=False: None,
        )
        rt.compass_align = SimpleNamespace(
            update_context=lambda **kw: align_ctx.append(kw),
            update_compass=lambda snap: None,
        )
        cmp_nav = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=(0.3, 0.954, 0.0),
            azimuth_deg=17.5, elevation_deg=0.0, off_axis_deg=17.5, aligned=False,
            validated=True, source='compass',
        )
        rt._evaluate_enhanced_beacon(compass_snap=cmp_nav, enqueue_speech=False, from_callback=True)
        self.assertTrue(align_ctx and align_ctx[-1].get('suspended') is True)

        # Post-stop guard prevents respawn of ColliderSoundscapeEngine
        rt.stop.set()
        self.assertIsNone(rt._evaluate_enhanced_beacon(compass_snap=cmp_nav, enqueue_speech=False, from_callback=True))
        self.assertIsNone(rt.collider_soundscape)

        # (d) Non-detour cargo_scoop snapshot passes through unchanged (aligned=False preserved at 4.5 deg)
        router = EnhancedBeaconRouter()
        scoop_snap = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=(0.0785, 0.9969, 0.0),
            azimuth_deg=4.5, elevation_deg=0.0, off_axis_deg=4.5, aligned=False,
            validated=True, source='cargo_scoop', scoop_in_range=False,
        )
        sol_scoop = router.evaluate(scoop_snap, supercruise=False, now_mono=10.0)
        self.assertFalse(sol_scoop.detour_active)
        self.assertIs(sol_scoop.guided_snapshot, scoop_snap)
        self.assertFalse(sol_scoop.guided_snapshot.aligned)

        # (e) SpatialCompassBeacon.set_enabled(False) resets detour_active and duck_scale
        sb = SpatialCompassBeacon()
        try:
            sb.set_duck_scale(0.4)
            sb.update_compass(cmp_nav, suppress_lock_chime=True)
            sb.set_enabled(False)
            st = sb.status()
            self.assertFalse(st['detour_active'])
            self.assertEqual(st['duck_scale'], 1.0)
        finally:
            sb.close()

    def test_pr111_code_qa_fixes_detour_sources_launcher_persistence_impact_gating_and_path_clear(self):
        import queue
        import threading
        from elite_access.launcher_controller import LauncherController
        from elite_access.runtime import ProductWorker

        # 1) MUST #1: detour_active=True overrides location_pointer and cargo_scoop with deflected turn directive
        loc_detour = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            raw_x=0, raw_y=0,
            vector=(0.5, 0.866, 0.0), azimuth_deg=30.0, elevation_deg=0.0, off_axis_deg=30.0,
            aligned=False, validated=True, source='location_pointer', target_name='Dromi Station',
        )
        scoop_detour = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(-0.5, 0.866, 0.0), azimuth_deg=-30.0, elevation_deg=0.0, off_axis_deg=30.0,
            aligned=False, validated=True, source='cargo_scoop', scoop_in_range=True, target_name='Canister',
        )
        with use_language('ko'):
            loc_ko = format_turn_directive(loc_detour, detour_active=True, detour_kind='planet_body', concise=True)
            scoop_ko = format_turn_directive(scoop_detour, detour_active=True, detour_kind='normal_obstacle', concise=True)
            self.assertIn('행성 우회', loc_ko)
            self.assertIn('오른쪽으로 30도', loc_ko)
            self.assertIn('장애물 우회', scoop_ko)
            self.assertIn('왼쪽으로 30도', scoop_ko)
        with use_language('en'):
            loc_en = format_turn_directive(loc_detour, detour_active=True, detour_kind='planet_body', concise=True)
            scoop_en = format_turn_directive(scoop_detour, detour_active=True, detour_kind='normal_obstacle', concise=True)
            self.assertIn('Planet detour', loc_en)
            self.assertIn('right 30 degrees', loc_en)
            self.assertIn('Obstacle detour', scoop_en)
            self.assertIn('left 30 degrees', scoop_en)

        # 2) MUST #2: LauncherController preserves seamless_post_jump_beacon=False across unrelated saves & install_root override
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td)
            save_launcher_settings(proj, LauncherSettings(seamless_post_jump_beacon=False, verbosity='normal'))
            ctrl = LauncherController(
                proj,
                install_root=str(proj / 'ed-root'),
                process_finder=lambda _n: [],
                discover_install_fn=lambda **_kw: None,
            )
            self.assertFalse(ctrl._settings.seamless_post_jump_beacon)
            updated = ctrl.update_setting(verbosity='verbose')
            self.assertFalse(updated.seamless_post_jump_beacon)
            self.assertFalse(load_launcher_settings(proj).seamless_post_jump_beacon)

        # 3) MUST #3: _play_collider_impact suppresses lazy instantiation when docked, in panel, or auto-docking
        for scenario in (
            {'docked': True, 'gui_focus': 0, 'docking_computer': False},
            {'docked': False, 'gui_focus': 2, 'docking_computer': False},
            {'docked': False, 'gui_focus': 0, 'docking_computer': True},
        ):
            rt = object.__new__(ProductWorker)
            rt.stop = threading.Event()
            rt.engine = SimpleNamespace()
            rt.collider_soundscape = None
            rt._enhanced_lock = threading.RLock()
            rt._proximity_audio_enabled = True
            rt._latest_enhanced_solution = None
            rt._snapshot_enhanced_context = lambda from_callback=False, s=scenario: {
                'docked': s['docked'], 'supercruise': False, 'glide': False,
                'overheating': False, 'scooping': False, 'interdicted': False,
                'docking_computer': s['docking_computer'], 'gui_focus': s['gui_focus'],
                'dash_open': False, 'is_fg': True, 'body_name': None, 'dest_name': None,
                'near_planet': False, 'approach_bid': None, 'dest_bid': None,
                'verbosity': 'normal', 'post_jump_active': False,
            }
            rt._play_collider_impact(intensity=1.0)
            self.assertIsNone(rt.collider_soundscape)

        # 4) FOLLOW-UP #5: TurnCountdownMonitor emits Path clear even with snapshot=None (no destination)
        mon = TurnCountdownMonitor()
        with use_language('ko'):
            cue_ko = mon.update(None, path_just_cleared=True, now_mono=10.0)
            self.assertIsNotNone(cue_ko)
            self.assertEqual(cue_ko[0], '경로 개방')
        with use_language('en'):
            cue_en = mon.update(None, path_just_cleared=True, now_mono=12.0)
            self.assertIsNotNone(cue_en)
            self.assertEqual(cue_en[0], 'Path clear')

        # 5) OBSERVATION #6: ColliderSoundscapeEngine.update_context(docked=True) preserves prior _gui_focus
        snd = ColliderSoundscapeEngine(enabled=True, start_thread=False)
        try:
            snd.update_context(gui_focus=3)
            snd.update_context(docked=True)
            self.assertEqual(snd._gui_focus, 3)
            snd.update_context(gui_focus=0)
            self.assertEqual(snd._gui_focus, 0)
        finally:
            snd.close()

    def test_interdiction_and_escape_align_preserve_raw_escape_vector_and_toggle_passes_main_thread_flags(self):
        import queue
        import threading
        import time
        from elite_access.runtime import ProductWorker

        star_ahead = _sphere(0.0, 0.0, 0.9, 0.38, is_hazard=True)
        rad_star = RadarSnapshot(visible=True, spheres=(star_ahead,))
        escape_cmp = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=(0.15, 0.9887, 0.0),
            azimuth_deg=8.6, elevation_deg=0.0, off_axis_deg=8.6, aligned=False,
            validated=True, source='compass',
        )

        for mode_name, interdicted_flag, escape_flag, expected_duck in (
            ('interdiction', True, False, 1.0),
            ('escape_align', False, True, 1.0),
        ):
            with self.subTest(mode=mode_name):
                rt = object.__new__(ProductWorker)
                rt.stop = threading.Event()
                rt.engine = SimpleNamespace()
                rt.provider = None
                rt.controller = None
                rt.dashboard_gate = None
                rt.input_observer = None
                rt.post_jump_avoidance = None
                rt.star_avoidance = None
                rt.ship_computer_monitor = None
                rt.collider_soundscape = None
                rt.enhanced_router = EnhancedBeaconRouter()
                rt.turn_countdown = TurnCountdownMonitor()
                rt._enhanced_lock = threading.RLock()
                rt._enhanced_speech_queue = queue.SimpleQueue()
                rt._owner_thread_id = threading.get_ident()
                rt._proximity_audio_enabled = False
                rt._latest_radar_snap = rad_star
                rt._latest_radar_snap_mono = time.monotonic()
                rt._latest_collision_snap = None
                rt._latest_collision_snap_mono = 0.0
                rt._latest_hud_speed_text = '2.0c'
                rt._latest_enhanced_solution = None
                rt._latest_raw_compass_snap = None
                rt._last_sc_impact_mono = -1e9
                rt._last_fsd_jump_arrival_mono = -1e9
                rt._escape_align_active = escape_flag
                rt._star_blocks_forward_path = False
                rt._cached_enhanced_ctx = {
                    'docked': False, 'supercruise': True, 'glide': False,
                    'overheating': False, 'scooping': False, 'interdicted': interdicted_flag,
                    'docking_computer': False, 'gui_focus': 0, 'dash_open': False,
                    'is_fg': True, 'body_name': None, 'dest_name': None,
                    'near_planet': False, 'approach_bid': None, 'dest_bid': None,
                    'verbosity': 'normal', 'post_jump_active': False,
                }
                rt.state = {}
                ducks = []
                beacon_snaps = []
                align_snaps = []
                rt.spatial_beacon = SimpleNamespace(
                    enabled=True,
                    set_duck_scale=lambda s: ducks.append(s),
                    update_compass=lambda snap, suppress_lock_chime=False: beacon_snaps.append((snap, suppress_lock_chime)),
                )
                rt.compass_align = SimpleNamespace(
                    update_context=lambda **_kw: None,
                    update_compass=lambda snap: align_snaps.append(snap),
                )
                sol = rt._evaluate_enhanced_beacon(compass_snap=escape_cmp, enqueue_speech=True, from_callback=True)
                self.assertIsNotNone(sol)
                assert sol is not None
                # Router detected the star detour, but beacon & countdown MUST preserve raw Escape Vector!
                self.assertTrue(sol.detour_active)
                self.assertEqual(len(beacon_snaps), 1)
                self.assertIs(beacon_snaps[0][0], escape_cmp)
                self.assertFalse(beacon_snaps[0][1])
                if expected_duck is not None:
                    self.assertEqual(ducks[-1], expected_duck)
                if escape_flag:
                    self.assertEqual(align_snaps, [escape_cmp])
                self.assertTrue(rt._enhanced_speech_queue.empty())

    def test_20hz_countdown_milestones_and_hotkey_escape_vector_preservation(self):
        import math
        from elite_access.enhanced_beacon import GuidedBeaconSolution
        from elite_access.runtime import ProductWorker

        # 1) BLOCK #1: 20 Hz smooth turn at 15 deg/s (0.75 deg/tick) crosses 90, 60, 45, 30, 15 reliably
        mon = TurnCountdownMonitor()
        t_s = 10.0
        fired: list[str] = []
        with use_language('en'):
            for step in range(121):  # 100.0 deg -> 10.0 deg in 0.75 deg increments at 50 ms
                deg = 100.0 - step * 0.75
                rad = math.radians(deg)
                snap = CompassSnapshot(
                    active=True, in_front=(deg <= 90.0), prev_dir=(1 if deg <= 90.0 else 3),
                    vector=(math.sin(rad), math.cos(rad), 0.0),
                    azimuth_deg=deg, elevation_deg=0.0, off_axis_deg=deg,
                    aligned=False, validated=True, source='compass',
                )
                cue = mon.update(snap, now_mono=t_s)
                if cue is not None and cue[2].startswith('beacon:countdown:'):
                    fired.append(cue[2])
                t_s += 0.05
        self.assertEqual(
            fired,
            [
                'beacon:countdown:90',
                'beacon:countdown:60',
                'beacon:countdown:45',
                'beacon:countdown:30',
                'beacon:countdown:15',
            ],
        )

        # Boundary jitter around 60 deg during an active turn must fire 60 once and never double-fire
        mon_j = TurnCountdownMonitor()
        with use_language('en'):
            j_fired = []
            for deg, t_now in (
                (65.0, 20.0),
                (61.5, 20.2),
                (60.2, 20.4),
                (59.8, 20.5),
                (60.1, 21.0),
                (59.7, 21.5),
            ):
                rad = math.radians(deg)
                s = CompassSnapshot(
                    active=True, in_front=True, prev_dir=1,
                    vector=(math.sin(rad), math.cos(rad), 0.0),
                    azimuth_deg=deg, elevation_deg=0.0, off_axis_deg=deg,
                    aligned=False, validated=True, source='compass',
                )
                cue = mon_j.update(s, angular_speed_deg_s=12.0, now_mono=t_now)
                if cue is not None and cue[2].startswith('beacon:countdown:'):
                    j_fired.append(cue[2])
            self.assertEqual(j_fired, ['beacon:countdown:60'])

        # 2) BLOCK #2: Manual Left Alt + G during interdiction / escape-align speaks raw Escape Vector, never detour
        raw_escape = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=(0.1736, 0.9848, 0.0),
            azimuth_deg=10.0, elevation_deg=0.0, off_axis_deg=10.0, aligned=False,
            validated=True, source='compass',
        )
        deflected = CompassSnapshot(
            active=True, in_front=True, prev_dir=1, vector=(-0.866, 0.5, 0.0),
            azimuth_deg=-60.0, elevation_deg=0.0, off_axis_deg=60.0, aligned=False,
            validated=True, source='compass',
        )
        fake_detour_sol = GuidedBeaconSolution(
            guided_snapshot=deflected,
            detour_active=True,
            detour_kind='hazard_star',
        )
        for interdicted_flag, escape_flag in ((True, False), (False, True)):
            with use_language('ko'):
                rt = object.__new__(ProductWorker)
                rt.provider = None
                rt._latest_enhanced_solution = fake_detour_sol
                rt._escape_align_active = escape_flag
                rt._last_whisper_mono = 0.0
                rt._last_whispered_input_ns = 0
                rt._read_valid_state = lambda sid, inter=interdicted_flag: (inter if sid == 'warning.interdicted' else None)
                rt._resolve_live_compass_snapshot = lambda _s, allow_radar_fallback=False: raw_escape
                rt._recent_destination_name = lambda: 'Escape Vector'
                rt._latest_ship_state_snapshot = lambda: None
                rt._human_input_probe = lambda: (False, 0)
                rt._note_turn_countdown_manual_read = lambda: None
                delivered = []
                rt.engine = SimpleNamespace(make_message=lambda txt, prio, key, scope='dashboard': txt)
                rt.deliver = lambda msgs: delivered.extend(msgs)
                rt.record = lambda *a, **kw: None
                rt._handle_compass_angle_hotkey()
                self.assertEqual(len(delivered), 1)
                self.assertIn('오른쪽으로 10도', delivered[0])
                self.assertNotIn('Escape Vector', delivered[0])  # Left Alt + D names the destination.
                self.assertNotIn('항성 우회', delivered[0])
                self.assertNotIn('왼쪽으로 60도', delivered[0])

    def test_turn_countdown_reanchors_on_path_just_cleared(self):
        import math

        def _snap(deg: float) -> CompassSnapshot:
            rad = math.radians(deg)
            return CompassSnapshot(
                active=True, in_front=(deg <= 90.0), prev_dir=(1 if deg <= 90.0 else 3),
                vector=(math.sin(rad), math.cos(rad), 0.0),
                azimuth_deg=deg, elevation_deg=0.0, off_axis_deg=deg,
                aligned=False, validated=True, source='compass',
            )

        mon = TurnCountdownMonitor()
        with use_language('en'):
            # Aligned closely to a detour heading (10 deg off-axis)
            self.assertIsNotNone(mon.update(_snap(10.0), detour_active=True, detour_entered=True, now_mono=10.0))
            self.assertIsNone(mon.update(_snap(10.0), detour_active=True, now_mono=10.5))

            # Path clears and switches back to destination 48 deg off-axis -> must re-anchor at 48 deg
            cleared = mon.update(_snap(48.0), detour_active=False, path_just_cleared=True, now_mono=11.0)
            self.assertIsNotNone(cleared)
            self.assertEqual(cleared[2], 'beacon:path_clear')

            # Turning closer from 48 -> 42 deg must cross 45 (never bogus 30 from stale 10 deg ref)
            self.assertIsNone(mon.update(_snap(46.0), now_mono=11.2))
            cue_42 = mon.update(_snap(42.0), now_mono=11.5)
            self.assertIsNotNone(cue_42)
            self.assertEqual(cue_42[2], 'beacon:countdown:45')

            # Continuing to turn closer past 30 deg announces the real 30-degree milestone cleanly
            self.assertIsNone(mon.update(_snap(36.0), now_mono=11.8))
            cue_29 = mon.update(_snap(29.0), now_mono=12.1)
            self.assertIsNotNone(cue_29)
            self.assertEqual(cue_29[2], 'beacon:countdown:30')

    def test_uss_token_cleanup_and_combat_beacon_suppresses_attitude_chatter(self):
        import queue
        import threading
        from types import SimpleNamespace
        from elite_access.enhanced_beacon.speech import clean_beacon_destination_name
        from elite_access.runtime.monitors_flight import FlightMonitorsMixin

        raw_uss = '$USS_Mission; $USS_Type_MissionTarget; $USS_ThreatLevel:#threatLevel=1;'
        with use_language('ko'):
            cleaned_ko = clean_beacon_destination_name(raw_uss)
            self.assertIsNotNone(cleaned_ko)
            self.assertNotIn('$', cleaned_ko)
            self.assertIn('임무 신호원', cleaned_ko)
            self.assertIn('위험도 1', cleaned_ko)
            dir_ko = format_turn_directive(
                CompassSnapshot(active=True, in_front=True, vector=(0.0, 1.0, 0.0), azimuth_deg=0.0, elevation_deg=0.0, off_axis_deg=0.0, aligned=True, validated=True),
                destination_name=raw_uss,
            )
            self.assertNotIn('$', dir_ko)
            self.assertIn('임무 신호원', dir_ko)
        with use_language('en'):
            cleaned_en = clean_beacon_destination_name(raw_uss)
            self.assertIsNotNone(cleaned_en)
            self.assertNotIn('$', cleaned_en)
            self.assertIn('Mission signal source', cleaned_en)
            self.assertIn('Threat 1', cleaned_en)

        # Attitude heading chatter suppressed while 3D beacon actively tracks combat radar target
        class _Host(FlightMonitorsMixin):
            def __init__(self, cmp_source: str) -> None:
                self.stop = threading.Event()
                self.provider = None
                self.controller = SimpleNamespace(verbosity='normal')
                self.dashboard_gate = None
                self.spatial_beacon = SimpleNamespace(enabled=True)
                self._latest_raw_compass_snap = CompassSnapshot(
                    active=True, in_front=True, vector=(0.5, 0.86, 0.0),
                    azimuth_deg=30.0, elevation_deg=0.0, off_axis_deg=30.0,
                    aligned=False, validated=True, source=cmp_source,
                )
                self._orbital_samples = queue.Queue()
                self._orbital_samples.put(SimpleNamespace(active=True, heading_deg=330.0))
                self._orbital_monitor_active = True
                self._orbital_hold_level = False
                self._last_orbital_body_name = None
                self.attitude_monitor = SimpleNamespace(
                    update=lambda *a, **kw: [('방위 330도', 40, 'attitude:step')],
                )
                self.planetary_monitor = SimpleNamespace(
                    update=lambda *a, **kw: SimpleNamespace(hold_level=False, terrain_ready_chime=False, alerts=[]),
                )
                self.delivered: list = []
                self.engine = SimpleNamespace(
                    make_message=lambda text, prio, key, scope='status': SimpleNamespace(text=text, priority=prio, key=key),
                )

            def _read_valid_state(self, sid: str):
                return None

            def _is_game_foreground(self) -> bool:
                return True

            def deliver(self, msgs):
                self.delivered.extend(msgs)

        # 1. Combat radar target active -> attitude heading suppressed
        h_combat = _Host('radar_target')
        h_combat._poll_attitude_monitor()
        self.assertEqual(h_combat.delivered, [])

        # 2. Normal nav compass active -> attitude heading still delivered normally
        h_nav = _Host('compass')
        h_nav._poll_attitude_monitor()
        self.assertEqual(len(h_nav.delivered), 1)
        self.assertIn('330', h_nav.delivered[0].text)

    def test_normal_obstacle_detour_updates_and_clears_without_radar_while_sc_star_pauses_ko_en(self):
        import queue
        import threading
        from unittest.mock import patch
        from elite_access.runtime import ProductWorker

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                fake_now = [100.0]
                dest_cmp = CompassSnapshot(
                    active=True, in_front=True, prev_dir=1, vector=(0.0, 1.0, 0.0),
                    azimuth_deg=0.0, elevation_deg=0.0, off_axis_deg=0.0, aligned=True,
                    validated=True, source='compass',
                )
                obstacle_col = CollisionSpatialSnapshot(
                    impact_state=2,
                    proximity_state=1,
                    impact_local_ruf=(0.0, 0.0, 35.0),
                    escape_local_ruf=(1.0, 0.0, 0.0),
                    impact_distance_m=35.0,
                    ship_position=(0.0, 0.0, 0.0),
                    ship_right=(1.0, 0.0, 0.0),
                    ship_up=(0.0, 1.0, 0.0),
                    ship_forward=(0.0, 0.0, 1.0),
                )
                clear_col = CollisionSpatialSnapshot(
                    impact_state=0,
                    proximity_state=0,
                    impact_local_ruf=None,
                    escape_local_ruf=None,
                    impact_distance_m=None,
                    ship_position=(0.0, 0.0, 0.0),
                    ship_right=(1.0, 0.0, 0.0),
                    ship_up=(0.0, 1.0, 0.0),
                    ship_forward=(0.0, 0.0, 1.0),
                )

                rt = object.__new__(ProductWorker)
                rt.stop = threading.Event()
                rt.engine = SimpleNamespace()
                rt.provider = None
                rt.controller = None
                rt.dashboard_gate = None
                rt.input_observer = None
                rt.post_jump_avoidance = None
                rt.star_avoidance = None
                rt.ship_computer_monitor = None
                rt.collider_soundscape = None
                rt.enhanced_router = EnhancedBeaconRouter()
                rt.turn_countdown = TurnCountdownMonitor()
                rt._enhanced_lock = threading.RLock()
                rt._enhanced_speech_queue = queue.SimpleQueue()
                rt._owner_thread_id = threading.get_ident()
                rt._proximity_audio_enabled = False
                rt._latest_radar_snap = None
                rt._latest_radar_snap_mono = 0.0
                rt._last_scanner_picture = None
                rt._latest_collision_snap = obstacle_col
                rt._latest_collision_snap_mono = fake_now[0]
                rt._latest_hud_speed_text = '120'
                rt._latest_enhanced_solution = None
                rt._latest_raw_compass_snap = dest_cmp
                rt._last_sc_impact_mono = -1e9
                rt._last_fsd_jump_arrival_mono = -1e9
                rt._escape_align_active = False
                rt._star_blocks_forward_path = False
                rt._cached_enhanced_ctx = {
                    'in_game': True, 'docked': False, 'supercruise': False, 'glide': False,
                    'overheating': False, 'scooping': False, 'interdicted': False,
                    'docking_computer': False, 'supercruise_assist': False,
                    'gui_focus': 0, 'dash_open': False, 'is_fg': True,
                    'body_name': None, 'dest_name': None, 'near_planet': False,
                    'approach_bid': None, 'dest_bid': None,
                    'verbosity': 'normal', 'post_jump_active': False,
                }
                rt.state = {}
                beacon_snaps = []
                rt.spatial_beacon = SimpleNamespace(
                    enabled=True,
                    set_duck_scale=lambda _s: None,
                    update_compass=lambda snap, suppress_lock_chime=False: beacon_snaps.append((snap, suppress_lock_chime)),
                )
                rt.compass_align = None

                with patch('elite_access.runtime.enhanced_beacon_sync.time.monotonic', side_effect=lambda: fake_now[0]), \
                     patch('elite_access.enhanced_beacon.router.time.monotonic', side_effect=lambda: fake_now[0]):
                    # Tick 1: enters normal-space obstacle detour with rad_snap=None
                    sol1 = rt._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True, from_callback=True)
                    self.assertIsNotNone(sol1)
                    self.assertTrue(sol1.detour_active)
                    self.assertEqual(rt.enhanced_router.detour_kind, 'normal_obstacle')
                    self.assertNotEqual(sol1.guided_snapshot.source, 'no_scanner')

                    # Tick 2: still rad_snap=None, live col_snap continues guiding (does NOT pause)
                    fake_now[0] += 0.2
                    rt._latest_collision_snap_mono = fake_now[0]
                    sol2 = rt._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True, from_callback=True)
                    self.assertIsNotNone(sol2)
                    self.assertTrue(sol2.detour_active)
                    self.assertTrue(sol2.guided_snapshot.active)
                    self.assertNotEqual(sol2.guided_snapshot.source, 'no_scanner')

                    # If collision sensor itself drops out during normal_obstacle detour, beacon pauses safely
                    rt._latest_collision_snap = None
                    sol_col_lost = rt._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True, from_callback=True)
                    self.assertIsNotNone(sol_col_lost)
                    self.assertEqual(sol_col_lost.guided_snapshot.source, 'no_scanner')
                    self.assertTrue(rt.enhanced_router.leading_around)

                    # Collision sensor returns clear -> detour clears cleanly without radar!
                    rt._latest_collision_snap = clear_col
                    fake_now[0] += 0.2
                    rt._latest_collision_snap_mono = fake_now[0]
                    rt._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True, from_callback=True)
                    fake_now[0] += 1.6
                    rt._latest_collision_snap_mono = fake_now[0]
                    sol_clear = rt._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True, from_callback=True)
                    self.assertIsNotNone(sol_clear)
                    self.assertFalse(sol_clear.detour_active)
                    self.assertTrue(sol_clear.path_just_cleared)
                    self.assertIsNone(rt.enhanced_router.detour_kind)

                    # Supercruise star detour still pauses when radar scanner drops out
                    rt._cached_enhanced_ctx['supercruise'] = True
                    star_rad = SimpleNamespace(
                        visible=True,
                        spheres=(_sphere(0.0, 0.0, 0.55, 0.45, is_hazard=True),),
                        primary_body=_sphere(0.0, 0.0, 0.55, 0.45, is_hazard=True),
                    )
                    rt._latest_radar_snap = star_rad
                    rt._latest_radar_snap_mono = fake_now[0]
                    sol_sc = rt._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True, from_callback=True)
                    self.assertIsNotNone(sol_sc)
                    self.assertTrue(sol_sc.detour_active)
                    self.assertEqual(rt.enhanced_router.detour_kind, 'hazard_star')

                    fake_now[0] += 3.0  # Exceeds SCANNER_PICTURE_S
                    rt._latest_radar_snap = None
                    sol_sc_blind = rt._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True, from_callback=True)
                    self.assertIsNotNone(sol_sc_blind)
                    self.assertEqual(sol_sc_blind.guided_snapshot.source, 'no_scanner')

    def test_supercruise_ring_approach_speech_and_safety_bypass_sca_suppression_ko_en(self):
        import math
        import queue
        import threading
        from unittest.mock import patch
        from elite_access.runtime import ProductWorker
        from native.core.location_types import LT_TYPE_RES_SITE
        from native.hubs.ship_state.views import NearbyBodyView, NearbyRingView

        def _norm(v):
            m = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
            return (v[0] / m, v[1] / m, v[2] / m)

        # Tilted planetary ring blocking straight path to RES site
        ring_v = NearbyRingView(
            ring_id=9,
            parent_body_id=3,
            name='Borann A 2 A Ring',
            inner_m=8_000_000.0,
            outer_m=22_000_000.0,
            normal_ruf=_norm((0.0, 0.70710678, 0.70710678)),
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
        tv = _norm((0.0, -0.35, 0.94))
        dest_cmp = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(tv[0], tv[2], tv[1]),
            azimuth_deg=0.0, elevation_deg=-20.4, off_axis_deg=20.4,
            aligned=False, validated=True, source='compass',
        )
        clear_tv = _norm((0.0, 0.70710678, -0.70710678))
        clear_cmp = CompassSnapshot(
            active=True, in_front=False, prev_dir=3,
            vector=(clear_tv[0], clear_tv[2], clear_tv[1]),
            azimuth_deg=0.0, elevation_deg=45.0, off_axis_deg=135.0,
            aligned=False, validated=True, source='compass',
        )

        def _make_worker(now_ref):
            w = object.__new__(ProductWorker)
            w.stop = threading.Event()
            w.state = {'product_running': True}
            w.engine = SimpleNamespace(
                make_message=lambda txt, prio, key, scope='status': SimpleNamespace(
                    text=txt, priority=prio, key=key, scope=scope,
                ),
            )
            w.provider = None
            w.controller = SimpleNamespace(verbosity='normal')
            w.dashboard_gate = None
            w.input_observer = None
            w.post_jump_avoidance = None
            w.star_avoidance = None
            w.ship_computer_monitor = None
            w.collider_soundscape = None
            w.enhanced_router = EnhancedBeaconRouter()
            w.turn_countdown = TurnCountdownMonitor()
            w._enhanced_lock = threading.RLock()
            w._enhanced_speech_queue = queue.SimpleQueue()
            w._owner_thread_id = threading.get_ident()
            w._proximity_audio_enabled = False
            w._celestial_guard_mode = 'balanced'
            w._beacon_detour_policy = 'auto'
            w._celestial_audio_mode = 'auto'
            w._latest_radar_snap = None
            w._latest_radar_snap_mono = 0.0
            w._last_scanner_picture = None
            w._latest_collision_snap = None
            w._latest_collision_snap_mono = 0.0
            w._latest_hud_speed_text = '1.0 Mm/s'
            w._latest_enhanced_solution = None
            w._latest_raw_compass_snap = dest_cmp
            w._last_sc_impact_mono = -1e9
            w._last_fsd_jump_arrival_mono = -1e9
            w._escape_align_active = False
            w._star_blocks_forward_path = False
            w._last_beacon_mode_decision = None
            w._latest_heat_pct = 40.0
            w._latest_heat_pct_mono = now_ref[0]
            w._cached_enhanced_ctx = {
                'in_game': True, 'docked': False, 'landed': False, 'supercruise': True,
                'glide': False, 'overheating': False, 'scooping': False, 'interdicted': False,
                'docking_computer': False, 'supercruise_assist': False, 'fsd_charging': False,
                'fsd_jump': False, 'gui_focus': 0, 'dash_open': False, 'is_fg': True,
                'body_name': None, 'system_name': 'Borann', 'dest_name': 'Resource Extraction Site',
                'near_planet': False, 'approach_bid': None, 'dest_bid': None,
                'verbosity': 'normal', 'post_jump_active': False,
            }
            w._state_map = {
                'flight.supercruise': True, 'flight.glide_mode': False,
                'flight.supercruise_assist': False, 'flight.fsd_charging': False,
                'flight.fsd_jump': False, 'flight.scooping_fuel': False,
                'warning.overheating': False, 'vehicle.docked': False, 'vehicle.landed': False,
                'context.vehicle': 'ship', 'navigation.gui_focus': 0,
            }
            w._read_valid_state = lambda sid: w._state_map.get(sid)
            w._is_in_game_cockpit = lambda: True
            w._is_game_foreground = lambda: True
            w._latest_ship_state_snapshot = lambda: SimpleNamespace(
                physics=None, nav_target=nav_res, best_speed_m_s=1_000_000.0,
                body_physics=None, nearby_bodies=(body_nb,), nearby_rings=(ring_v,),
            )
            w.spatial_beacon = SimpleNamespace(enabled=True, set_duck_scale=lambda _s: None, update_compass=lambda *_a, **_kw: None)
            w.compass_align = None
            w._drain = lambda: [w._enhanced_speech_queue.get_nowait() for _ in range(w._enhanced_speech_queue.qsize())]
            return w

        for lang, ring_kw, clear_kw in (
            ('ko', '길을 막음', '경로 개방'),
            ('en', 'in the way', 'Path clear'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                fake_now = [10.0]
                with patch('elite_access.runtime.enhanced_beacon_sync.time.monotonic', side_effect=lambda: fake_now[0]):
                    w = _make_worker(fake_now)
                    # 1. Supercruise ring detour emits RingSpeechMonitor KO/EN speech
                    sol_ring = w._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    self.assertIsNotNone(sol_ring)
                    self.assertTrue(sol_ring.detour_active)
                    self.assertEqual(sol_ring.detour_kind, 'ring_approach')
                    items1 = w._drain()
                    ring_msgs = [item for item in items1 if str(item[2]).startswith('ring:')]
                    self.assertEqual(len(ring_msgs), 1)
                    self.assertIn('Borann A 2 A Ring', ring_msgs[0][0])
                    self.assertIn(ring_kw, ring_msgs[0][0])

                    # 2. Left Alt + X bypass suppresses ring detour and resets RingSpeechMonitor
                    w._celestial_bypass_dummy = w.celestial_safety_arbiter.toggle_bypass(w._latest_celestial_situation)
                    fake_now[0] += 0.5
                    sol_bp = w._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    self.assertFalse(sol_bp.detour_active)
                    self.assertIsNone(sol_bp.detour_kind)
                    self.assertEqual([i for i in w._drain() if str(i[2]).startswith('ring:')], [])
                    self.assertFalse(w.ring_speech_monitor._was_leading)
                    w.celestial_safety_arbiter.clear_bypass()

                    # 3. SCA (auto_pilot_pauses_beacon) suppresses ring speech and resets monitor
                    fake_now[0] += 0.5
                    w._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    w._drain()
                    w._cached_enhanced_ctx['supercruise_assist'] = True
                    w._state_map['flight.supercruise_assist'] = True
                    fake_now[0] += 0.5
                    w._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    self.assertEqual([i for i in w._drain() if str(i[2]).startswith('ring:')], [])
                    self.assertFalse(w.ring_speech_monitor._was_leading)
                    w._cached_enhanced_ctx['supercruise_assist'] = False
                    w._state_map['flight.supercruise_assist'] = False

                    # 4. CelestialSafetyArbiter EMERGENCY overrides ring detour & suppresses ring speech
                    w_emg = _make_worker(fake_now)
                    w_emg._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    w_emg._drain()
                    w_emg._latest_radar_snap = RadarSnapshot(visible=True, spheres=(_sphere(0.0, 0.0, 1.0, 0.40, is_hazard=True),))
                    w_emg._latest_radar_snap_mono = fake_now[0]
                    w_emg._cached_enhanced_ctx['overheating'] = True
                    w_emg._state_map['warning.overheating'] = True
                    w_emg._latest_heat_pct = 88.0
                    fake_now[0] += 0.5
                    sol_emg = w_emg._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    self.assertNotEqual(sol_emg.detour_kind, 'ring_approach')
                    self.assertEqual([i for i in w_emg._drain() if str(i[2]).startswith('ring:')], [])
                    self.assertFalse(w_emg.ring_speech_monitor._was_leading)

                    # 5. Clearing ring path after >= 1.0s speaks ring:path_clear once
                    w_clr = _make_worker(fake_now)
                    w_clr._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    w_clr._drain()
                    fake_now[0] += 0.2
                    w_clr._evaluate_enhanced_beacon(compass_snap=clear_cmp, enqueue_speech=True)
                    w_clr._drain()
                    fake_now[0] += 1.2
                    sol_clr = w_clr._evaluate_enhanced_beacon(compass_snap=clear_cmp, enqueue_speech=True)
                    self.assertFalse(sol_clr.detour_active)
                    self.assertTrue(sol_clr.path_just_cleared)
                    clr_msgs = [i for i in w_clr._drain() if str(i[2]) == 'ring:path_clear']
                    self.assertEqual(len(clr_msgs), 1)
                    self.assertIn(clear_kw, clr_msgs[0][0])

                    # 6. Regression: active ring_approach transitioning to (a) nearby_rings=() in SC
                    #    and (b) supercruise=False must NEVER get trapped in blind ('no_scanner')
                    for exit_mode in ('empty_rings_in_sc', 'drop_from_sc'):
                        with self.subTest(exit_mode=exit_mode):
                            w_ex = _make_worker(fake_now)
                            beacon_seen = []
                            w_ex.spatial_beacon = SimpleNamespace(
                                enabled=True,
                                set_duck_scale=lambda _s: None,
                                update_compass=lambda snap, suppress_lock_chime=False: beacon_seen.append(snap),
                            )
                            sol_in = w_ex._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                            self.assertTrue(sol_in.detour_active)
                            self.assertEqual(sol_in.detour_kind, 'ring_approach')
                            w_ex._drain()

                            if exit_mode == 'empty_rings_in_sc':
                                w_ex._latest_ship_state_snapshot = lambda: SimpleNamespace(
                                    physics=None, nav_target=nav_res, best_speed_m_s=1_000_000.0,
                                    body_physics=None, nearby_bodies=(), nearby_rings=(),
                                )
                            else:
                                w_ex._cached_enhanced_ctx['supercruise'] = False
                                w_ex._state_map['flight.supercruise'] = False
                                w_ex._latest_hud_speed_text = '200'

                            fake_now[0] += 0.2
                            sol_ex1 = w_ex._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                            self.assertIsNotNone(sol_ex1)
                            self.assertIsNotNone(sol_ex1.guided_snapshot)
                            self.assertTrue(sol_ex1.guided_snapshot.active)
                            self.assertNotEqual(sol_ex1.guided_snapshot.source, 'no_scanner')

                            fake_now[0] += 5.0  # Past SAY_BLIND_S (4.0s) and router 0.75s hold
                            sol_ex2 = w_ex._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                            self.assertIsNotNone(sol_ex2)
                            self.assertFalse(sol_ex2.detour_active)
                            self.assertIsNone(sol_ex2.detour_kind)
                            self.assertIs(sol_ex2.guided_snapshot, dest_cmp)
                            self.assertTrue(beacon_seen and beacon_seen[-1] is dest_cmp)
                            blind_msgs = [i for i in w_ex._drain() if str(i[2]) == 'beacon:no_scanner']
                            self.assertEqual(blind_msgs, [])

    def test_ring_speech_monitor_preserves_state_across_non_speaking_evaluations_ko_en(self):
        import math
        import queue
        import threading
        from unittest.mock import patch
        from elite_access.runtime import ProductWorker
        from native.core.location_types import LT_TYPE_RES_SITE
        from native.hubs.ship_state.views import NearbyBodyView, NearbyRingView

        def _norm(v):
            m = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
            return (v[0] / m, v[1] / m, v[2] / m)

        ring_v = NearbyRingView(
            ring_id=9,
            parent_body_id=3,
            name='Borann A 2 A Ring',
            inner_m=8_000_000.0,
            outer_m=22_000_000.0,
            normal_ruf=_norm((0.0, 0.70710678, 0.70710678)),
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
        tv = _norm((0.0, -0.35, 0.94))
        dest_cmp = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            vector=(tv[0], tv[2], tv[1]),
            azimuth_deg=0.0, elevation_deg=-20.4, off_axis_deg=20.4,
            aligned=False, validated=True, source='compass',
        )
        clear_tv = _norm((0.0, 0.70710678, -0.70710678))
        clear_cmp = CompassSnapshot(
            active=True, in_front=False, prev_dir=3,
            vector=(clear_tv[0], clear_tv[2], clear_tv[1]),
            azimuth_deg=0.0, elevation_deg=45.0, off_axis_deg=135.0,
            aligned=False, validated=True, source='compass',
        )

        def _make_worker(now_ref):
            w = object.__new__(ProductWorker)
            w.stop = threading.Event()
            w.state = {'product_running': True}
            w.engine = SimpleNamespace(
                make_message=lambda txt, prio, key, scope='status': SimpleNamespace(
                    text=txt, priority=prio, key=key, scope=scope,
                ),
            )
            w.provider = None
            w.controller = SimpleNamespace(verbosity='normal')
            w.dashboard_gate = None
            w.input_observer = None
            w.post_jump_avoidance = None
            w.star_avoidance = None
            w.ship_computer_monitor = None
            w.collider_soundscape = None
            w.enhanced_router = EnhancedBeaconRouter()
            w.turn_countdown = TurnCountdownMonitor()
            w._enhanced_lock = threading.RLock()
            w._enhanced_speech_queue = queue.SimpleQueue()
            w._owner_thread_id = threading.get_ident()
            w._proximity_audio_enabled = False
            w._celestial_guard_mode = 'balanced'
            w._beacon_detour_policy = 'auto'
            w._celestial_audio_mode = 'auto'
            w._latest_radar_snap = None
            w._latest_radar_snap_mono = 0.0
            w._last_scanner_picture = None
            w._latest_collision_snap = None
            w._latest_collision_snap_mono = 0.0
            w._latest_hud_speed_text = '1.0 Mm/s'
            w._latest_enhanced_solution = None
            w._latest_raw_compass_snap = dest_cmp
            w._last_sc_impact_mono = -1e9
            w._last_fsd_jump_arrival_mono = -1e9
            w._escape_align_active = False
            w._star_blocks_forward_path = False
            w._last_beacon_mode_decision = None
            w._latest_heat_pct = 40.0
            w._latest_heat_pct_mono = now_ref[0]
            w._cached_enhanced_ctx = {
                'in_game': True, 'docked': False, 'landed': False, 'supercruise': True,
                'glide': False, 'overheating': False, 'scooping': False, 'interdicted': False,
                'docking_computer': False, 'supercruise_assist': False, 'fsd_charging': False,
                'fsd_jump': False, 'gui_focus': 0, 'dash_open': False, 'is_fg': True,
                'body_name': None, 'system_name': 'Borann', 'dest_name': 'Resource Extraction Site',
                'near_planet': False, 'approach_bid': None, 'dest_bid': None,
                'verbosity': 'normal', 'post_jump_active': False,
            }
            w._state_map = {
                'flight.supercruise': True, 'flight.glide_mode': False,
                'flight.supercruise_assist': False, 'flight.fsd_charging': False,
                'flight.fsd_jump': False, 'flight.scooping_fuel': False,
                'warning.overheating': False, 'vehicle.docked': False, 'vehicle.landed': False,
                'context.vehicle': 'ship', 'navigation.gui_focus': 0,
            }
            w._read_valid_state = lambda sid: w._state_map.get(sid)
            w._is_in_game_cockpit = lambda: True
            w._is_game_foreground = lambda: True
            w._latest_ship_state_snapshot = lambda: SimpleNamespace(
                physics=None, nav_target=nav_res, best_speed_m_s=1_000_000.0,
                body_physics=None, nearby_bodies=(body_nb,), nearby_rings=(ring_v,),
            )
            w.spatial_beacon = SimpleNamespace(enabled=True, set_duck_scale=lambda _s: None, update_compass=lambda *_a, **_kw: None)
            w.compass_align = None
            w._drain = lambda: [w._enhanced_speech_queue.get_nowait() for _ in range(w._enhanced_speech_queue.qsize())]
            return w

        for lang, clear_kw in (('ko', '경로 개방'), ('en', 'Path clear')):
            with self.subTest(lang=lang), use_language(lang):
                fake_now = [10.0]
                with patch('elite_access.runtime.enhanced_beacon_sync.time.monotonic', side_effect=lambda: fake_now[0]):
                    w = _make_worker(fake_now)
                    # Tick 1: enter ring_approach and emit initial ring:around cue
                    w._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    items1 = [i for i in w._drain() if str(i[2]).startswith('ring:')]
                    self.assertEqual(len(items1), 1)
                    self.assertEqual(items1[0][2], 'ring:around')
                    self.assertTrue(w.ring_speech_monitor._was_leading)

                    # Tick 2: enqueue_speech=False (e.g. Left Alt + G angle read) preserves state
                    fake_now[0] += 0.3
                    w._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=False)
                    self.assertEqual([i for i in w._drain() if str(i[2]).startswith('ring:')], [])
                    self.assertTrue(w.ring_speech_monitor._was_leading)

                    # Tick 3: resumed enqueue_speech=True must NOT duplicate ring:around
                    fake_now[0] += 0.3
                    w._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    self.assertEqual([i for i in w._drain() if str(i[2]).startswith('ring:')], [])
                    self.assertTrue(w.ring_speech_monitor._was_leading)

                    # Tick 4: cockpit_clear=False (gui_focus=1) preserves state without speaking
                    fake_now[0] += 0.3
                    w._cached_enhanced_ctx['gui_focus'] = 1
                    w._state_map['navigation.gui_focus'] = 1
                    w._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    self.assertEqual([i for i in w._drain() if str(i[2]).startswith('ring:')], [])
                    self.assertTrue(w.ring_speech_monitor._was_leading)

                    # Tick 5: returning to cockpit (gui_focus=0) must NOT duplicate ring:around
                    fake_now[0] += 0.3
                    w._cached_enhanced_ctx['gui_focus'] = 0
                    w._state_map['navigation.gui_focus'] = 0
                    w._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    self.assertEqual([i for i in w._drain() if str(i[2]).startswith('ring:')], [])
                    self.assertTrue(w.ring_speech_monitor._was_leading)

                    # Tick 6-7: clearing ring path after >= CLEAR_FOR_S emits ring:path_clear once
                    fake_now[0] += 0.2
                    w._evaluate_enhanced_beacon(compass_snap=clear_cmp, enqueue_speech=True)
                    w._drain()
                    fake_now[0] += 1.2
                    w._evaluate_enhanced_beacon(compass_snap=clear_cmp, enqueue_speech=True)
                    clr_msgs = [i for i in w._drain() if str(i[2]) == 'ring:path_clear']
                    self.assertEqual(len(clr_msgs), 1)
                    self.assertIn(clear_kw, clr_msgs[0][0])
                    self.assertFalse(w.ring_speech_monitor._was_leading)

                    # Hard reset via Left Alt + X bypass MUST reset even when enqueue_speech=False
                    w_bp = _make_worker(fake_now)
                    w_bp._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    w_bp._drain()
                    self.assertTrue(w_bp.ring_speech_monitor._was_leading)
                    w_bp.celestial_safety_arbiter.toggle_bypass(w_bp._latest_celestial_situation)
                    fake_now[0] += 0.3
                    w_bp._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=False)
                    self.assertFalse(w_bp.ring_speech_monitor._was_leading)

                    # Regression: if path_just_cleared=True occurs on a non-speaking tick
                    # (enqueue_speech=False, e.g. hotkey or suppress_speech), the next
                    # speaking tick must still deliver ring:path_clear instead of swallowing it.
                    w_qc = _make_worker(fake_now)
                    w_qc._evaluate_enhanced_beacon(compass_snap=dest_cmp, enqueue_speech=True)
                    self.assertTrue(any(str(i[2]) == 'ring:around' for i in w_qc._drain()))
                    fake_now[0] += 0.2
                    w_qc._evaluate_enhanced_beacon(compass_snap=clear_cmp, enqueue_speech=True)
                    w_qc._drain()
                    fake_now[0] += 1.2
                    sol_qc = w_qc._evaluate_enhanced_beacon(compass_snap=clear_cmp, enqueue_speech=False)
                    self.assertTrue(sol_qc.path_just_cleared)
                    fake_now[0] += 0.1
                    w_qc._evaluate_enhanced_beacon(compass_snap=clear_cmp, enqueue_speech=True)
                    clr_after = [i for i in w_qc._drain() if str(i[2]) == 'ring:path_clear']
                    self.assertEqual(len(clr_after), 1)
                    self.assertIn(clear_kw, clr_after[0][0])
                    self.assertFalse(w_qc.ring_speech_monitor._was_leading)


if __name__ == '__main__':
    unittest.main()
