from __future__ import annotations

import unittest

from elite_access import i18n
from elite_access.proximity_beacon import ProximityAudioBeacon, compute_star_evasion_audio_params
from elite_access.star_avoidance import StarAvoidanceAdvisor, format_clock_bearing
from native.hubs.ship_state.bridges.radar import RadarBlip, RadarSnapshot, RadarSphere, compute_star_escape_vector


def _make_sphere(x: float, y: float, z: float, *, is_hazard: bool = True, radius: float = 0.35) -> RadarSphere:
    vec, code, safe = compute_star_escape_vector(x, y, z)
    from native.hubs.ship_state.bridges.radar import classify_radar_clock, classify_radar_elevation
    import math
    return RadarSphere(
        kind='hazard_body' if is_hazard else 'body',
        is_hazard=is_hazard,
        x=x,
        y=y,
        z=z,
        radius=radius,
        rgba=(1.0, 0.2, 0.0, 1.0),
        distance_norm=math.sqrt(x * x + y * y + z * z),
        clock=classify_radar_clock(x, z),
        elevation=classify_radar_elevation(x, y, z),
        escape_local_ruf=vec,
        escape_direction_code=code,
        behind_safe=safe,
    )


class _StubBackend:
    def __init__(self, **_kw):
        self.ticks: list[tuple[int, float, float, str | None]] = []
        self.silenced = 0

    def play_tick(self, level: int, *, pan: float = 0.0, pitch_bend: float = 1.0, cue_kind: str | None = None):
        self.ticks.append((level, pan, pitch_bend, cue_kind))

    def silence(self):
        self.silenced += 1

    def close(self):
        pass


class StarAvoidanceTests(unittest.TestCase):
    def setUp(self):
        self._prev_lang = i18n.get_language_setting()

    def tearDown(self):
        i18n.set_language(self._prev_lang)

    def test_clock_bearing_ko_and_en(self):
        self.assertEqual(format_clock_bearing(12, 'level', ko=True), '정면 12시')
        self.assertEqual(format_clock_bearing(6, 'level', ko=True), '등 뒤 6시')
        self.assertEqual(format_clock_bearing(7, 'below', ko=True), '7시 아래')
        self.assertEqual(format_clock_bearing(2, 'above', ko=False), "2 o'clock above")

    def test_thermal_guidance_and_behind_safe_transition(self):
        adv = StarAvoidanceAdvisor()
        # Star front-left-down while overheating
        s_front = _make_sphere(-0.6, -0.5, 0.6, is_hazard=True)
        snap1 = RadarSnapshot(visible=True, spheres=(s_front,))
        dec1 = adv.evaluate(snap1, overheating=True, supercruise=True, now_mono=10.0, ko=True)
        self.assertIsNotNone(dec1.speech)
        self.assertIn('오른쪽 위', dec1.speech)
        self.assertTrue(dec1.audio_active)
        self.assertFalse(dec1.behind_safe)
        self.assertEqual(dec1.urgency, 2)

        # Still turning 2s later with audio active -> no voice spam
        dec2 = adv.evaluate(snap1, overheating=True, supercruise=True, audio_evasion_active=True, now_mono=12.0, ko=True)
        self.assertIsNone(dec2.speech)
        self.assertTrue(dec2.audio_active)

        # Pilot turns so star is now directly behind -> speaks once & silences turn cue
        s_behind = _make_sphere(0.05, -0.05, -0.95, is_hazard=True)
        snap3 = RadarSnapshot(visible=True, spheres=(s_behind,))
        dec3 = adv.evaluate(snap3, overheating=True, supercruise=True, audio_evasion_active=True, now_mono=13.0, ko=True)
        self.assertIsNotNone(dec3.speech)
        self.assertIn('등 뒤 6시', dec3.speech)
        self.assertIn('전진', dec3.speech)
        self.assertFalse(dec3.audio_active)
        self.assertTrue(dec3.behind_safe)

    def test_target_obscured_and_fsd_charge_warning(self):
        adv = StarAvoidanceAdvisor()
        s_right = _make_sphere(0.75, 0.0, 0.55, is_hazard=False)
        snap = RadarSnapshot(visible=True, spheres=(s_right,))

        msg = adv.format_target_obscured_guidance(snap, now_mono=20.0, ko=True)
        self.assertIn('가렸습니다', msg)
        self.assertIn('왼쪽', msg)
        self.assertTrue(adv.is_obscured_armed(now_mono=25.0))

        # Normal space obscured -> MUST instruct Supercruise entry instead of flying around at 217 m/s!
        ns_msg = adv.format_target_obscured_guidance(
            None, supercruise=False, supercruise_key_label='K', now_mono=26.0, ko=True,
        )
        self.assertIn('일반 공간', ns_msg)
        self.assertIn('K', ns_msg)
        ns_msg_nobind = adv.format_target_obscured_guidance(
            None, supercruise=False, supercruise_key_label=None, now_mono=27.0, ko=True,
        )
        self.assertIn('목적지 잠금을 해제', ns_msg_nobind)

        # Behind-safe speech deduplication: does NOT repeat within 15s even if sphere flickers!
        s_behind = _make_sphere(0.05, 0.05, -3.5, is_hazard=False)
        snap_b = RadarSnapshot(visible=True, spheres=(s_behind,))
        d1 = adv.evaluate(snap_b, overheating=True, supercruise=True, now_mono=40.0, ko=True)
        self.assertIsNotNone(d1.speech)
        # Simulate sphere drop then reappear 5s later
        adv.evaluate(RadarSnapshot(visible=True, spheres=()), overheating=True, supercruise=True, now_mono=43.0, ko=True)
        d2 = adv.evaluate(snap_b, overheating=True, supercruise=True, now_mono=45.0, ko=True)
        self.assertIsNone(d2.speech)

        warn = adv.format_fsd_charge_thermal_warning(snap, overheating=True, heat_pct=86.0, now_mono=30.0, ko=True)
        self.assertIsNotNone(warn)
        self.assertIn('86%', warn)
        self.assertIn('왼쪽', warn)

    def test_radar_summary_hotkey_ko_and_en(self):
        adv = StarAvoidanceAdvisor()
        s_front = _make_sphere(0.0, 0.0, 0.9, is_hazard=True)
        hostile = RadarBlip(
            shape='pyramid', hollow=False, hardpoints=True, targeted=True,
            affiliation='hostile_red', x=0.6, y=0.4, z=0.5,
            rgba=(0.95, 0.01, 0.01, 1.0), distance_norm=0.87, clock=2, elevation='above',
        )
        snap = RadarSnapshot(visible=True, spheres=(s_front,), blips=(hostile,))
        ko_text = adv.format_radar_summary(snap, ko=True)
        self.assertIn('위험 항성', ko_text)
        self.assertIn('적대 접촉 1개', ko_text)
        en_text = adv.format_radar_summary(snap, ko=False)
        self.assertIn('Hazard star', en_text)
        self.assertIn('1 hostile', en_text)

    def test_proximity_beacon_star_evasion_pans_and_silences_behind(self):
        self.assertIsNone(compute_star_evasion_audio_params(active=True, behind_safe=True))
        clock_t = [100.0]
        holder: list[_StubBackend] = []

        def factory(**kw):
            b = _StubBackend(**kw)
            holder.append(b)
            return b

        beacon = ProximityAudioBeacon(
            enabled=True,
            backend_factory=factory,
            _clock=lambda: clock_t[0],
            lazy_init=False,
            start_thread=False,
        )
        try:
            # Star on left-down -> escape up-right (pan > 0, pitch > 1)
            live = beacon.update_star_evasion(
                active=True,
                escape_local_ruf=(0.75, 0.65, 0.0),
                escape_direction_code='up_right',
                urgency=2,
                behind_safe=False,
            )
            self.assertTrue(live)
            self.assertTrue(beacon.step_once())
            lvl, pan, pitch, cue = holder[0].ticks[-1]
            self.assertEqual(lvl, 2)
            self.assertGreater(pan, 0.5)
            self.assertGreater(pitch, 1.1)
            self.assertEqual(cue, 'evade')

            # Once star is behind ship -> silences cleanly
            live2 = beacon.update_star_evasion(
                active=True,
                escape_local_ruf=(0.0, 0.0, 1.0),
                escape_direction_code='forward_clear',
                urgency=2,
                behind_safe=True,
            )
            self.assertFalse(live2)
            self.assertFalse(beacon.status()['star_evasion_active'])
        finally:
            beacon.close()

    def test_product_runtime_state_ids_and_sources_are_all_valid(self):
        import ast
        from pathlib import Path
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.protocol import SOURCES

        runtime_dir = Path(__file__).resolve().parents[1] / 'src' / 'elite_access' / 'runtime'
        src_files = sorted(runtime_dir.glob('*.py'))
        self.assertTrue(src_files, 'Expected modular runtime files under src/elite_access/runtime/')
        engine = AccessibilityEngine()

        bad_state_ids: list[tuple[str, int, str]] = []
        bad_sources: list[tuple[str, int, str]] = []
        for src_path in src_files:
            tree = ast.parse(src_path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args or not isinstance(node.args[0], ast.Constant):
                    continue
                val = node.args[0].value
                if not isinstance(val, str):
                    continue
                is_state_call = (
                    (isinstance(node.func, ast.Name) and node.func.id in ('_val', '_is_true', '_recent_value'))
                    or (isinstance(node.func, ast.Attribute) and node.func.attr == 'read_state')
                )
                if is_state_call:
                    try:
                        engine.read_state(val)
                    except KeyError:
                        bad_state_ids.append((src_path.name, node.lineno, val))
                elif (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'record'
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == 'self'
                    and val not in SOURCES
                ):
                    bad_sources.append((src_path.name, node.lineno, val))

        self.assertEqual(bad_state_ids, [], f'Invalid state IDs in runtime package: {bad_state_ids}')
        self.assertEqual(bad_sources, [], f'Invalid record() sources in runtime package: {bad_sources}')

    def test_supercruise_looming_star_blocks_forward_path_before_overheating(self):
        # Live Dromi geometry: radius=1.70, distance_norm=3.12 (ratio ~0.54 >= 0.22) ahead of nose,
        # BEFORE heat rises (heat_pct=42.0, overheating=False).
        snap = RadarSnapshot(
            visible=True,
            spheres=(
                _make_sphere(0.15, 0.10, 3.12, is_hazard=False, radius=1.70),
            ),
        )
        for lang, ko, expected_phrase in (
            ('ko', True, '전방 항성이 경로를 막고 있습니다'),
            ('en', False, 'Star blocking path ahead'),
        ):
            with self.subTest(lang=lang):
                adv = StarAvoidanceAdvisor()
                dec = adv.evaluate(
                    snap,
                    supercruise=True,
                    overheating=False,
                    heat_pct=42.0,
                    now_mono=10.0,
                    ko=ko,
                )
                self.assertTrue(dec.blocks_forward_path)
                self.assertTrue(dec.audio_active)
                self.assertEqual(dec.urgency, 2)
                self.assertIsNotNone(dec.speech)
                self.assertIn(expected_phrase, dec.speech)

        # Once nose clears star (z/dist <= 0.10), blocks_forward_path clears!
        snap_clear = RadarSnapshot(
            visible=True,
            spheres=(
                _make_sphere(0.0, -3.12, -0.45, is_hazard=False, radius=1.70),
            ),
        )
        adv2 = StarAvoidanceAdvisor()
        dec_clear = adv2.evaluate(
            snap_clear,
            supercruise=True,
            overheating=False,
            heat_pct=42.0,
            now_mono=12.0,
            ko=True,
        )
        self.assertFalse(dec_clear.blocks_forward_path)

    def test_scoop_out_of_cone_uses_live_3d_radar_target_instead_of_frozen_exit_vector(self):
        from types import SimpleNamespace
        from elite_access.runtime import ProductWorker
        from native.hubs.scaleform.models import CompassSnapshot

        rt = object.__new__(ProductWorker)
        rt._latest_radar_target_pos = None
        rt._latest_radar_target_mono = 0.0
        rt._last_scoop_out_of_cone_snap = None
        rt._last_scoop_out_of_cone_mono = 0.0
        rt._last_compass_was_inactive = False
        rt._manual_beacon_enabled = False
        rt.post_jump_avoidance = None
        import queue
        rt._radar_samples = queue.SimpleQueue()

        beacon_updates: list = []
        align_updates: list = []
        rt.spatial_beacon = SimpleNamespace(update_compass=lambda s: beacon_updates.append(s))
        rt.compass_align = SimpleNamespace(update_compass=lambda s: align_updates.append(s))

        # 1. Frozen 2D scoop exit vector claims rear-right-up (in_front=False, vy=-0.5),
        #    while live 3D radar +0x168 reports canister is actually front-right-down!
        frozen_scoop = CompassSnapshot(
            active=True, in_front=False, prev_dir=3,
            vector=(0.507, -0.5, 0.702), azimuth_deg=135.0, elevation_deg=44.6, off_axis_deg=120.0,
            aligned=False, validated=True, source='cargo_scoop',
            scoop_in_range=False, scoop_out_of_cone=True, target_name='Encrypted Data Storage',
        )
        rt._on_radar_sample(RadarSnapshot(visible=True, targeted_position=(0.473, -0.179, 0.863)))
        rt._on_compass_sample(frozen_scoop)

        self.assertEqual(len(beacon_updates), 1)
        got1 = beacon_updates[-1]
        self.assertEqual(got1.source, 'cargo_scoop')
        self.assertTrue(got1.scoop_out_of_cone)
        self.assertTrue(got1.in_front)
        self.assertGreater(got1.vector[1], 0.8)  # Live forward, NOT frozen -0.5!
        self.assertLess(got1.vector[2], -0.1)    # Live below, NOT frozen +0.702!
        self.assertEqual(got1.target_name, 'Encrypted Data Storage')

        # 2. As pilot turns ship, subsequent 3D radar updates drive beacon & auto-align immediately!
        rt._on_radar_sample(RadarSnapshot(visible=True, targeted_position=(0.05, 0.02, 0.998)))
        self.assertEqual(len(beacon_updates), 2)
        self.assertEqual(len(align_updates), 2)
        self.assertTrue(beacon_updates[-1].aligned)
        self.assertAlmostEqual(beacon_updates[-1].vector[1], 0.9985, places=3)

    def test_normal_space_target_obscured_never_arms_evasion_and_sc_drop_disarms(self):
        # Distant non-looming star ahead-right (not overheating, not impact).
        s_right = _make_sphere(0.75, 0.0, 0.55, is_hazard=False, radius=0.10)
        snap = RadarSnapshot(visible=True, spheres=(s_right,))

        for lang, ko, expected_ns, expected_sc in (
            ('ko', True, '일반 공간', '왼쪽'),
            ('en', False, 'normal space', 'turn left'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                adv = StarAvoidanceAdvisor()

                # 1. Normal space obscured guidance must NOT arm obscured evasion audio/speech.
                ns_msg = adv.format_target_obscured_guidance(
                    snap,
                    supercruise=False,
                    supercruise_key_label='K',
                    now_mono=10.0,
                    ko=ko,
                )
                self.assertIn(expected_ns, ns_msg)
                self.assertFalse(adv.is_obscured_armed(now_mono=10.5))
                dec_ns = adv.evaluate(snap, supercruise=False, now_mono=11.0, ko=ko)
                self.assertFalse(dec_ns.audio_active)
                self.assertIsNone(dec_ns.speech)
                self.assertTrue(dec_ns.primary_body_present)

                # 2. Supercruise obscured guidance still arms evasion normally.
                sc_msg = adv.format_target_obscured_guidance(
                    snap,
                    supercruise=True,
                    now_mono=20.0,
                    ko=ko,
                )
                self.assertIn(expected_sc, sc_msg)
                self.assertTrue(adv.is_obscured_armed(now_mono=21.0))
                dec_sc = adv.evaluate(snap, supercruise=True, now_mono=21.0, ko=ko)
                self.assertTrue(dec_sc.audio_active)
                self.assertEqual(dec_sc.escape_direction_code, 'left')

                # 3. Dropping from supercruise to normal space disarms obscured evasion immediately.
                dec_drop = adv.evaluate(snap, supercruise=False, now_mono=22.0, ko=ko)
                self.assertFalse(dec_drop.audio_active)
                self.assertIsNone(dec_drop.speech)
                self.assertFalse(adv.is_obscured_armed(now_mono=22.0))

                # 4. Also disarms even if the drop frame has no visible primary body.
                adv.arm_target_obscured(duration_s=12.0, now_mono=30.0)
                self.assertTrue(adv.is_obscured_armed(now_mono=31.0))
                dec_empty_drop = adv.evaluate(
                    RadarSnapshot(visible=True, spheres=()),
                    supercruise=False,
                    now_mono=31.5,
                    ko=ko,
                )
                self.assertFalse(dec_empty_drop.audio_active)
                self.assertIsNone(dec_empty_drop.speech)
                self.assertFalse(adv.is_obscured_armed(now_mono=31.5))

    def test_normal_space_gate_never_fires_on_impact_or_planet_ko_en(self):
        # Huge non-hazard planet ahead in Normal Space (e.g. post-orbital-exclusion drop at Dromi 3 a)
        planet = _make_sphere(0.17, 2.19, 1.84, is_hazard=False, radius=4.73)
        snap = RadarSnapshot(visible=True, spheres=(planet,))
        for lang, ko in (('ko', True), ('en', False)):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                adv = StarAvoidanceAdvisor()
                # Impact + overheating in Normal Space near planet must NEVER fire star avoidance!
                dec_imp = adv.evaluate(
                    snap, supercruise=False, impact=True, overheating=True,
                    body_is_planet=True, now_mono=10.0, ko=ko,
                )
                self.assertIsNone(dec_imp.speech)
                self.assertFalse(dec_imp.audio_active)
                self.assertFalse(dec_imp.blocks_forward_path)

                # Even without body_is_planet, Normal Space residual impact on non-hazard body must NOT fire.
                dec_ns_imp = adv.evaluate(
                    snap, supercruise=False, impact=True, overheating=False,
                    body_is_planet=False, now_mono=12.0, ko=ko,
                )
                self.assertIsNone(dec_ns_imp.speech)
                self.assertFalse(dec_ns_imp.audio_active)

    def test_planet_obstruction_wording_landing_suppression_and_flicker_cooldown_ko_en(self):
        # Dromi 3 a looming at 11 o'clock (radius=4.24, distance_norm=2.89, is_hazard=False)
        planet = _make_sphere(-1.306, -0.579, 2.513, is_hazard=False, radius=4.244)
        snap = RadarSnapshot(visible=True, spheres=(planet,))
        empty_snap = RadarSnapshot(visible=True, spheres=())

        for lang, ko, exp_prefix, exp_subj, forbidden_star, exp_obsc, exp_sum in (
            ('ko', True, '전방 행성이 경로를 막고 있습니다', '행성이', '항성', '목표가 행성에 가렸습니다', '주변 행성'),
            ('en', False, 'Planet blocking path ahead', 'Planet at', 'Star', 'Target obscured by planet', 'Nearby planet'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                adv = StarAvoidanceAdvisor()

                # 1. Landing approach to same planet suppresses looming warning completely
                dec_land = adv.evaluate(
                    snap, supercruise=True, body_is_planet=True, suppress_planet_looming=True,
                    now_mono=10.0, ko=ko,
                )
                self.assertIsNone(dec_land.speech)
                self.assertFalse(dec_land.audio_active)
                self.assertFalse(dec_land.blocks_forward_path)

                # 2. Flying past planet toward another station (suppress_planet_looming=False):
                #    uses planet wording (NEVER Star/항성) and enforces >=15s cooldown even across radar flickers!
                dec1 = adv.evaluate(
                    snap, supercruise=True, body_is_planet=True, suppress_planet_looming=False,
                    audio_evasion_active=True, now_mono=20.0, ko=ko,
                )
                self.assertIsNotNone(dec1.speech)
                self.assertIn(exp_prefix, dec1.speech)
                self.assertIn(exp_subj, dec1.speech)
                self.assertNotIn(forbidden_star, dec1.speech)

                # Simulate repeated 1.9s radar drop/reappear flickers -> MUST NOT spam!
                for t_s in (21.0, 21.9, 23.0, 23.8, 26.0, 29.0, 32.0):
                    adv.evaluate(
                        empty_snap, supercruise=True, body_is_planet=True,
                        audio_evasion_active=True, now_mono=t_s - 0.2, ko=ko,
                    )
                    dec_flicker = adv.evaluate(
                        snap, supercruise=True, body_is_planet=True, suppress_planet_looming=False,
                        audio_evasion_active=True, now_mono=t_s, ko=ko,
                    )
                    self.assertIsNone(dec_flicker.speech, f'Spammed on flicker at t={t_s}: {dec_flicker.speech}')

                # After >= 15s calm cooldown, reminder is allowed once
                dec_due = adv.evaluate(
                    snap, supercruise=True, body_is_planet=True, suppress_planet_looming=False,
                    audio_evasion_active=True, now_mono=35.5, ko=ko,
                )
                self.assertIsNotNone(dec_due.speech)
                self.assertNotIn(forbidden_star, dec_due.speech)

                # 3. Obscured & radar summary near planet also use planet wording
                obsc = adv.format_target_obscured_guidance(
                    snap, supercruise=True, body_is_planet=True, now_mono=40.0, ko=ko,
                )
                self.assertIn(exp_obsc, obsc)
                self.assertNotIn(forbidden_star, obsc)

                summary = adv.format_radar_summary(snap, body_is_planet=True, ko=ko)
                self.assertIn(exp_sum, summary)
                self.assertNotIn(forbidden_star, summary)

    def test_supercruise_under_belly_planet_does_not_false_trigger_forward_blocking(self):
        # Live Matet / Coelho Station approach geometry (2026-12-06 06:43:46Z):
        # planet 84 deg straight beneath ship belly (z/dist = +0.104, angular_ratio = 0.220).
        under_belly = _make_sphere(0.321, -3.188, 0.335, is_hazard=False, radius=0.709)
        snap = RadarSnapshot(visible=True, spheres=(under_belly,))
        for lang, ko in (('ko', True), ('en', False)):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                adv = StarAvoidanceAdvisor()
                dec = adv.evaluate(
                    snap,
                    supercruise=True,
                    overheating=False,
                    heat_pct=38.0,
                    body_is_planet=True,
                    now_mono=10.0,
                    ko=ko,
                )
                self.assertFalse(dec.blocks_forward_path)
                self.assertFalse(dec.audio_active)
                self.assertIsNone(dec.speech)

    def test_radar_summary_includes_native_distance_and_closing_cue_ko_en(self):
        from native.hubs.ship_state.bridges.radar import RadarBlip

        snap = RadarSnapshot(
            visible=True,
            blips=(
                RadarBlip(
                    shape='pyramid', hollow=False, hardpoints=True, targeted=True,
                    affiliation='hostile_red', x=0.0, y=0.0, z=1.0,
                    rgba=(1.0, 0.0, 0.0, 1.0), distance_norm=1.0, clock=12, elevation='level',
                    distance_m=1400.0, speed_mps=150.0, closing_speed_mps=180.0, sensor_enriched=True,
                ),
                RadarBlip(
                    shape='pyramid', hollow=False, hardpoints=True, targeted=False,
                    affiliation='hostile_red', x=-1.0, y=0.0, z=0.0,
                    rgba=(1.0, 0.0, 0.0, 1.0), distance_norm=0.99, clock=9, elevation='level',
                    distance_m=7500.0, speed_mps=120.0, closing_speed_mps=-60.0, sensor_enriched=True,
                ),
            ),
            targeted_position=(0.0, 0.0, 1.0),
            targeted_distance_m=1400.0,
            targeted_closing_speed_mps=180.0,
            sensor_enriched=True,
        )
        adv = StarAvoidanceAdvisor()
        ko_sum = adv.format_radar_summary(snap, target_name='Solar Fluke', ko=True)
        en_sum = adv.format_radar_summary(snap, target_name='Solar Fluke', ko=False)
        self.assertIn('1.4km', ko_sum)
        self.assertIn('접근 중', ko_sum)
        self.assertIn('1.4 km', en_sum)
        self.assertIn('closing', en_sum)
        # No duplicated distance when targeted == closest hostile h0
        self.assertEqual(ko_sum.count('1.4km'), 1)
        self.assertEqual(en_sum.count('1.4 km'), 1)

    def test_format_radar_distance_tiers_and_non_hostile_locked_closing_cue_ko_en(self):
        from elite_access.star_avoidance import format_radar_distance
        from native.hubs.ship_state.bridges.radar import RadarBlip

        # Distance rounding & tier boundary checks (KO & EN)
        self.assertEqual(format_radar_distance(84.4, ko=True), '84m')
        self.assertEqual(format_radar_distance(84.4, ko=False), '84 m')
        self.assertEqual(format_radar_distance(654.0, ko=True), '650m')
        self.assertEqual(format_radar_distance(654.0, ko=False), '650 m')
        self.assertEqual(format_radar_distance(996.0, ko=True), '1.0km')
        self.assertEqual(format_radar_distance(996.0, ko=False), '1.0 km')
        self.assertEqual(format_radar_distance(9960.0, ko=True), '10km')
        self.assertEqual(format_radar_distance(9960.0, ko=False), '10 km')
        self.assertEqual(format_radar_distance(14200.0, ko=True), '14km')
        self.assertEqual(format_radar_distance(14200.0, ko=False), '14 km')
        for bad in (None, -5.0, float('nan'), float('inf'), True, False):
            self.assertEqual(format_radar_distance(bad, ko=True), '')  # type: ignore[arg-type]

        # Non-hostile locked target receives distance + opening cue without duplication
        neutral_tgt = RadarBlip(
            shape='rectangle', hollow=False, hardpoints=False, targeted=True,
            affiliation='neutral_orange', x=0.0, y=0.0, z=1.0,
            rgba=(1.0, 0.5, 0.0, 1.0), distance_norm=0.7, clock=12, elevation='level',
            distance_m=2300.0, speed_mps=120.0, closing_speed_mps=-80.0, sensor_enriched=True,
        )
        snap = RadarSnapshot(
            visible=True,
            blips=(neutral_tgt,),
            targeted_position=(0.0, 0.0, 1.0),
            targeted_distance_m=2300.0,
            targeted_closing_speed_mps=-80.0,
            sensor_enriched=True,
        )
        adv = StarAvoidanceAdvisor()
        ko_text = adv.format_radar_summary(snap, target_name='System Authority', ko=True)
        en_text = adv.format_radar_summary(snap, target_name='System Authority', ko=False)
        self.assertIn('2.3km', ko_text)
        self.assertIn('이탈 중', ko_text)
        self.assertEqual(ko_text.count('2.3km'), 1)
        self.assertIn('2.3 km', en_text)
        self.assertIn('opening', en_text)
        self.assertEqual(en_text.count('2.3 km'), 1)

        # Neutral closing speed (|cs| < 35 m/s) omits closing/opening suffix
        neutral_steady = RadarBlip(
            shape='rectangle', hollow=False, hardpoints=False, targeted=True,
            affiliation='neutral_orange', x=0.0, y=0.0, z=1.0,
            rgba=(1.0, 0.5, 0.0, 1.0), distance_norm=0.7, clock=12, elevation='level',
            distance_m=2300.0, speed_mps=120.0, closing_speed_mps=10.0, sensor_enriched=True,
        )
        snap_steady = RadarSnapshot(visible=True, blips=(neutral_steady,), targeted_position=(0.0, 0.0, 1.0))
        self.assertNotIn('접근 중', adv.format_radar_summary(snap_steady, ko=True))
        self.assertNotIn('closing', adv.format_radar_summary(snap_steady, ko=False))

    def test_radar_compass_predictive_lead_override_distance_fallback_and_unlocked_contact_ko_en(self):
        import time
        from elite_access.runtime import ProductWorker
        from native.hubs.scaleform.models import CompassSnapshot

        now = time.monotonic()

        def make_worker(*, combat_active: bool = True, rad_snap=None, rad_mono=None):
            rt = object.__new__(ProductWorker)
            rt.provider = None
            rt.engine = None
            rt._owner_thread_id = None
            rt._cached_combat_context_active = combat_active
            rt._cached_engine_target_name = 'Solar Fluke'
            rt._latest_radar_snap = rad_snap
            rt._latest_radar_snap_mono = now if rad_mono is None else rad_mono
            rt._latest_radar_target_pos = getattr(rad_snap, 'targeted_position', None)
            rt._latest_radar_target_mono = now
            return rt

        rad_combat = RadarSnapshot(
            visible=True,
            targeted_position=(0.0, 0.0, 1.0),
            targeted_distance_m=1450.0,
            lead_position=(0.2, 0.0, 0.98),
            sensor_enriched=True,
        )

        for lang, expected_dist, expected_contact_dist in (('ko', '1.4km', '1.2km'), ('en', '1.4 km', '1.2 km')):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                # 1) Combat active + forward lead_position overrides aim_pos, raw_x, and falls back to targeted_distance_m
                rt = make_worker(combat_active=True, rad_snap=rad_combat)
                snap_lead = rt._build_radar_target_compass_snapshot(from_callback=True)
                self.assertIsNotNone(snap_lead)
                assert snap_lead is not None
                self.assertGreater(snap_lead.azimuth_deg, 8.0)
                self.assertEqual(snap_lead.raw_x, 200)
                self.assertEqual(snap_lead.target_distance, expected_dist)

                # 2) Combat inactive, cargo_scoop, rear lead, NaN lead, and stale radar all fall back to targeted_position
                rt_peace = make_worker(combat_active=False, rad_snap=rad_combat)
                snap_peace = rt_peace._build_radar_target_compass_snapshot(from_callback=True)
                self.assertAlmostEqual(snap_peace.azimuth_deg, 0.0, delta=0.5)

                scoop_base = CompassSnapshot(
                    active=True, in_front=True, prev_dir=1, vector=(0.0, 1.0, 0.0),
                    azimuth_deg=0.0, elevation_deg=0.0, off_axis_deg=0.0, aligned=True,
                    validated=True, source='cargo_scoop', scoop_out_of_cone=True, target_name='Canister',
                )
                snap_scoop = rt._build_radar_target_compass_snapshot(base_snap=scoop_base, from_callback=True)
                self.assertEqual(snap_scoop.source, 'cargo_scoop')
                self.assertAlmostEqual(snap_scoop.azimuth_deg, 0.0, delta=0.5)

                rad_rear = RadarSnapshot(visible=True, targeted_position=(0.0, 0.0, 1.0), lead_position=(0.2, 0.0, -0.5))
                snap_rear = make_worker(combat_active=True, rad_snap=rad_rear)._build_radar_target_compass_snapshot(from_callback=True)
                self.assertAlmostEqual(snap_rear.azimuth_deg, 0.0, delta=0.5)

                rad_nan = RadarSnapshot(visible=True, targeted_position=(0.0, 0.0, 1.0), lead_position=(float('nan'), 0.0, 1.0))
                snap_nan = make_worker(combat_active=True, rad_snap=rad_nan)._build_radar_target_compass_snapshot(from_callback=True)
                self.assertAlmostEqual(snap_nan.azimuth_deg, 0.0, delta=0.5)

                snap_stale = make_worker(combat_active=True, rad_snap=rad_combat, rad_mono=now - 10.0)._build_radar_target_compass_snapshot(from_callback=True)
                self.assertAlmostEqual(snap_stale.azimuth_deg, 0.0, delta=0.5)
                self.assertIsNone(snap_stale.target_distance)

                # 3) Unlocked radar_contact selects genuinely closer hostile via distance_m over rim-clamped distance_norm
                far_h = RadarBlip(
                    shape='pyramid', hollow=False, hardpoints=True, targeted=False,
                    affiliation='hostile_red', x=-0.99, y=0.0, z=0.0,
                    rgba=(1.0, 0.0, 0.0, 1.0), distance_norm=0.99, clock=9, elevation='level',
                    distance_m=6200.0, sensor_enriched=True,
                )
                near_h = RadarBlip(
                    shape='pyramid', hollow=False, hardpoints=True, targeted=False,
                    affiliation='hostile_red', x=0.0, y=0.0, z=1.0,
                    rgba=(1.0, 0.0, 0.0, 1.0), distance_norm=1.0, clock=12, elevation='level',
                    distance_m=1200.0, sensor_enriched=True,
                )
                rad_contacts = RadarSnapshot(visible=True, blips=(far_h, near_h))
                rt_c = make_worker(combat_active=True, rad_snap=rad_contacts)
                cs = rt_c._build_radar_contact_compass_snapshot()
                self.assertIsNotNone(cs)
                assert cs is not None
                self.assertEqual(cs.source, 'radar_contact')
                self.assertAlmostEqual(cs.azimuth_deg, 0.0, delta=0.5)
                self.assertEqual(cs.target_distance, expected_contact_dist)

    def test_is_safe_fuel_scooping_boundary_and_fail_closed_matrix(self):
        from elite_access.star_avoidance import SAFE_SCOOPING_HEAT_CEILING_PCT, is_safe_fuel_scooping

        self.assertEqual(SAFE_SCOOPING_HEAT_CEILING_PCT, 68.0)
        self.assertTrue(is_safe_fuel_scooping(supercruise=True, scooping=True, heat_pct=0.0))
        self.assertTrue(is_safe_fuel_scooping(supercruise=True, scooping=True, heat_pct=58.0))
        self.assertTrue(is_safe_fuel_scooping(supercruise=True, scooping=True, heat_pct=67.9))

        # Threshold & invalid heat values fail closed
        for bad_heat in (68.0, 80.0, None, float('nan'), float('inf'), -1.0, True, False):
            with self.subTest(heat_pct=bad_heat):
                self.assertFalse(is_safe_fuel_scooping(supercruise=True, scooping=True, heat_pct=bad_heat))  # type: ignore[arg-type]

        # Safety overrides always fail closed
        self.assertFalse(is_safe_fuel_scooping(supercruise=True, scooping=True, heat_pct=55.0, overheating=True))
        self.assertFalse(is_safe_fuel_scooping(supercruise=True, scooping=True, heat_pct=55.0, impact=True))
        self.assertFalse(is_safe_fuel_scooping(supercruise=True, scooping=True, heat_pct=55.0, obscured=True))
        self.assertFalse(is_safe_fuel_scooping(supercruise=False, scooping=True, heat_pct=55.0))
        self.assertFalse(is_safe_fuel_scooping(supercruise=True, scooping=False, heat_pct=55.0))

    def test_safe_fuel_scooping_relaxes_star_avoidance_and_reengages_on_hazards_ko_en(self):
        star_ahead = RadarSnapshot(
            visible=True,
            spheres=(_make_sphere(0.15, 0.05, 1.8, is_hazard=True, radius=0.65),),
        )
        for lang, ko, exp_fsd in (
            ('ko', True, '항성 열권에서 FSD 충전 중'),
            ('en', False, 'charging FSD while hot near star'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                adv = StarAvoidanceAdvisor()

                # 1. Safe-heat scooping suppresses speech, audio evasion, and forward-path block
                dec_safe = adv.evaluate(
                    star_ahead, supercruise=True, scooping=True, heat_pct=60.0, now_mono=10.0, ko=ko,
                )
                self.assertIsNone(dec_safe.speech)
                self.assertFalse(dec_safe.audio_active)
                self.assertFalse(dec_safe.blocks_forward_path)
                self.assertTrue(dec_safe.primary_body_present)

                # 2. Crossing 68.0% immediately re-engages full evasion
                dec_hot = adv.evaluate(
                    star_ahead, supercruise=True, scooping=True, heat_pct=68.0, now_mono=10.05, ko=ko,
                )
                self.assertIsNotNone(dec_hot.speech)
                self.assertTrue(dec_hot.audio_active)

                # 3. Overheating, impact, obscured, missing heat, or scooping end all re-engage cleanly
                for idx, kw in enumerate((
                    dict(scooping=True, heat_pct=58.0, overheating=True),
                    dict(scooping=True, heat_pct=58.0, impact=True),
                    dict(scooping=True, heat_pct=None),
                    dict(scooping=False, heat_pct=58.0),
                )):
                    adv_case = StarAvoidanceAdvisor()
                    self.assertFalse(
                        adv_case.evaluate(
                            star_ahead, supercruise=True, scooping=True, heat_pct=58.0, now_mono=20.0, ko=ko,
                        ).audio_active
                    )
                    dec_re = adv_case.evaluate(
                        star_ahead, supercruise=True, now_mono=20.05 + idx, ko=ko, **kw,
                    )
                    self.assertTrue(dec_re.audio_active, f'Expected re-engagement for {kw}')
                    self.assertIsNotNone(dec_re.speech, f'Expected speech for {kw}')

                adv_obs = StarAvoidanceAdvisor()
                adv_obs.arm_target_obscured(duration_s=12.0, now_mono=30.0)
                dec_obs = adv_obs.evaluate(
                    star_ahead, supercruise=True, scooping=True, heat_pct=55.0, now_mono=30.5, ko=ko,
                )
                self.assertTrue(dec_obs.audio_active)
                self.assertIsNotNone(dec_obs.speech)

                # 4. FSD charge warning STILL fires while scooping at safe heat (58%)
                warn = adv.format_fsd_charge_thermal_warning(
                    star_ahead, overheating=False, heat_pct=58.0, scooping=True, now_mono=50.0, ko=ko,
                )
                self.assertIsNotNone(warn)
                self.assertIn(exp_fsd, warn)
                self.assertIn('58%', warn)

    def test_star_latched_removed_and_native_planet_not_promoted_to_star(self):
        from elite_access.enhanced_beacon import EnhancedBeaconRouter

        adv = StarAvoidanceAdvisor()
        router = EnhancedBeaconRouter()
        self.assertFalse(hasattr(adv, '_star_latched'))
        self.assertFalse(hasattr(router, '_star_latched'))

        planet_sp = RadarSphere(
            kind='body',
            is_hazard=False,
            is_danger_rgba=True,
            body_class='planet',
            x=0.0,
            y=0.0,
            z=1.5,
            radius=0.35,
            rgba=(1.0, 0.2, 0.0, 1.0),
            distance_norm=1.5,
            clock=12,
            elevation='level',
            escape_local_ruf=(0.0, 1.0, 0.0),
            escape_direction_code='up',
            behind_safe=False,
        )
        snap = RadarSnapshot(visible=True, spheres=(planet_sp,))
        sol = router.evaluate(
            None, radar_snap=snap, supercruise=True, heat_pct=88.0, overheating=True, now_mono=10.0,
        )
        if sol.colliders:
            self.assertTrue(all(c.kind != 'hazard_star' for c in sol.colliders))


if __name__ == '__main__':
    unittest.main()
