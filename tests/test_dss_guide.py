"""Offline KO/EN unit tests for DSS Phase 1: entry guards, arbiter lock, spherical math & audio core."""
from __future__ import annotations

import json
import math
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from elite_access.combat_arbiter import evaluate_beacon_mode
from elite_access.dss_guide import (
    DSS_GUI_FOCUS,
    DSS_LOCK_ENTER_DEG,
    DSS_LOCK_EXIT_DEG,
    DSS_STANDARD_TARGETS,
    DssAudioBackend,
    DssGuide,
    HUD_ANALYSIS_MODE_BIT,
    SUPERCRUISE_BIT,
    evaluate_dss_entry_guard,
    format_dss_entry_status,
    great_circle_error_deg,
    latlon_to_unit_vec,
    spherical_aim_cue,
)
from elite_access.enhanced_beacon import EnhancedBeaconRouter
from elite_access.i18n import use_language
from elite_access.runtime.enhanced_beacon_sync import EnhancedBeaconSyncMixin
from elite_access.runtime.mining_sonar_sync import MiningSonarSyncMixin
from elite_access.runtime.radar_compass import RadarCompassMixin


class DssEntryGuardTests(unittest.TestCase):
    def test_requires_all_four_prerequisites_ko_and_en(self):
        flags_ready = (1 << SUPERCRUISE_BIT) | (1 << HUD_ANALYSIS_MODE_BIT)
        for lang in ('ko', 'en'):
            with self.subTest(lang), use_language(lang):
                ready = evaluate_dss_entry_guard(
                    gui_focus=DSS_GUI_FOCUS,
                    flags=flags_ready,
                    body_name='AY Indi A 2',
                )
                self.assertTrue(ready.ready)
                self.assertTrue(ready.dss_screen_open)
                self.assertTrue(ready.analysis_mode)
                self.assertTrue(ready.supercruise)
                self.assertEqual(ready.body_name, 'AY Indi A 2')
                self.assertEqual(ready.missing_reasons, ())
                self.assertIn('AY Indi A 2', format_dss_entry_status(ready))

                # Missing Supercruise (bit 4)
                no_sc = evaluate_dss_entry_guard(
                    gui_focus=DSS_GUI_FOCUS,
                    flags=(1 << HUD_ANALYSIS_MODE_BIT),
                    body_name='AY Indi A 2',
                )
                self.assertFalse(no_sc.ready)
                self.assertIn('not_in_supercruise', no_sc.missing_reasons)
                self.assertTrue(no_sc.hint_text)

                # Missing Analysis Mode (bit 27)
                no_ana = evaluate_dss_entry_guard(
                    gui_focus=DSS_GUI_FOCUS,
                    flags=(1 << SUPERCRUISE_BIT),
                    body_name='AY Indi A 2',
                )
                self.assertFalse(no_ana.ready)
                self.assertIn('not_in_analysis_mode', no_ana.missing_reasons)
                self.assertTrue(no_ana.hint_text)

                # Missing location.body
                no_body = evaluate_dss_entry_guard(
                    gui_focus=DSS_GUI_FOCUS,
                    hud_analysis_mode=True,
                    supercruise=True,
                    body_name='   ',
                )
                self.assertFalse(no_body.ready)
                self.assertIn('no_target_body', no_body.missing_reasons)
                self.assertTrue(no_body.hint_text)

                # DSS screen closed (GuiFocus != 10)
                closed = evaluate_dss_entry_guard(
                    gui_focus=0,
                    hud_analysis_mode=True,
                    supercruise=True,
                    body_name='AY Indi A 2',
                )
                self.assertFalse(closed.ready)
                self.assertEqual(closed.missing_reasons, ('dss_screen_closed',))
                self.assertTrue(closed.hint_text)


class DssArbiterLockTests(unittest.TestCase):
    def test_dss_active_locks_out_combat_mining_and_compass_align(self):
        # Even in supercruise OR with hostile/mining flags active, dss_active=True locks all competing audio/steering.
        for extra in (
            dict(supercruise=True, hud_analysis_mode=True, compass_source='compass', compass_active=True),
            dict(
                hardpoints=True,
                hud_analysis_mode=False,
                in_danger=True,
                compass_source='radar_target',
                compass_active=True,
                compass_in_front=True,
                radar_target_is_ship=True,
                target_is_hostile=True,
                radar_has_hostile=True,
                in_range=True,
                mining_sonar_enabled=True,
                in_planetary_ring=True,
            ),
        ):
            with self.subTest(extra=extra):
                dec = evaluate_beacon_mode(dss_active=True, **extra)
                self.assertEqual(dec.mode, 'navigation')
                self.assertEqual(dec.reason, 'dss_mode_lock')
                self.assertFalse(dec.allow_compass_align)
                self.assertFalse(dec.allow_crosshair)
                self.assertFalse(dec.allow_hostile_soundscape)
                self.assertFalse(dec.allow_mining_sonar)
                self.assertTrue(dec.suppress_nav_whispers)

    def test_radar_compass_and_mining_sonar_sync_forward_gui_focus_10(self):
        class _DummyRadarHost(RadarCompassMixin):
            def __init__(self):
                self._cached_flight_flags = {
                    'supercruise': True,
                    'hud_analysis_mode': True,
                    'gui_focus': DSS_GUI_FOCUS,
                }
                self._latest_radar_snap = None
                self._latest_radar_snap_mono = 0.0
                self._mining_sonar_enabled = True
                self._mining_sonar_in_ring = True
                self.mining_sonar = mock.Mock()
                self.combat_audio = mock.Mock(enabled=True)
                self.spatial_beacon = mock.Mock()
                self.compass_align = mock.Mock()
                self.enhanced_router = None
                self.provider = None
                self.engine = None

        rt = _DummyRadarHost()
        cmp_snap = SimpleNamespace(
            active=True,
            in_front=True,
            source='compass',
            azimuth_deg=15.0,
            elevation_deg=5.0,
            off_axis_deg=15.8,
        )
        rt._push_effective_compass_to_assists(cmp_snap, from_callback=True)
        self.assertEqual(rt._last_beacon_mode_decision.reason, 'dss_mode_lock')
        rt.mining_sonar.update_context.assert_called_with(arbiter_allows=False)
        rt.combat_audio.update_crosshair.assert_called_with(None)
        rt.combat_audio.update_hostiles.assert_called_with(())
        rt.spatial_beacon.update_compass.assert_called_with(None)
        rt.compass_align.update_compass.assert_called_with(None)

        class _DummyMiningHost(MiningSonarSyncMixin):
            def __init__(self):
                self._cached_flight_flags = {'gui_focus': DSS_GUI_FOCUS}
                self._latest_radar_snap = None
                self._latest_radar_snap_mono = 0.0
                self._latest_raw_compass_snap = None
                self._latest_raw_compass_snap_mono = 0.0
                self._mining_sonar_enabled = True

            def _radar_combat_flags(self):
                return (False, False, False, False)

        mh = _DummyMiningHost()
        dec = mh._evaluate_mining_arbiter_decision(
            docked_now=False,
            landed_now=False,
            supercruise_now=False,
            fsd_jump_now=False,
            glide_now=False,
            interdicted_now=False,
            docking_comp_now=False,
            cargo_scoop_now=False,
            hardpoints_now=False,
            analysis_mode_now=True,
            in_danger_now=False,
            in_ring_now=True,
        )
        self.assertEqual(dec.reason, 'dss_mode_lock')
        self.assertFalse(dec.allow_mining_sonar)


class SphericalGuidanceMathTests(unittest.TestCase):
    def test_great_circle_error_and_antimeridian_wrap(self):
        self.assertAlmostEqual(great_circle_error_deg(0.0, 0.0, 0.0, 0.0), 0.0, places=6)
        self.assertAlmostEqual(great_circle_error_deg(0.0, 0.0, 90.0, 0.0), 90.0, places=6)
        self.assertAlmostEqual(great_circle_error_deg(0.0, 0.0, 0.0, 180.0), 180.0, places=6)
        self.assertAlmostEqual(great_circle_error_deg(90.0, 0.0, -90.0, 0.0), 180.0, places=6)
        self.assertAlmostEqual(great_circle_error_deg(0.0, 179.0, 0.0, -179.0), 2.0, places=6)
        pole = latlon_to_unit_vec(90.0, 0.0)
        self.assertAlmostEqual(pole[0], 0.0, places=12)
        self.assertAlmostEqual(pole[1], 0.0, places=12)
        self.assertAlmostEqual(pole[2], 1.0, places=12)

        with self.assertRaises(ValueError):
            latlon_to_unit_vec(math.nan, 0.0)
        with self.assertRaises(ValueError):
            great_circle_error_deg(0.0, math.inf, 0.0, 0.0)

    def test_pan_pitch_far_side_and_lock_hysteresis(self):
        with use_language('en'):
            right_up = spherical_aim_cue(0.0, 0.0, 15.0, 20.0)
            self.assertGreater(right_up.pan, 0.0)
            self.assertGreater(right_up.pitch_bend, 1.0)
            self.assertTrue(right_up.in_front)
            self.assertFalse(right_up.locked)
            self.assertGreater(right_up.gain, 0.0)

            left_down = spherical_aim_cue(0.0, 0.0, -15.0, -20.0)
            self.assertLess(left_down.pan, 0.0)
            self.assertLess(left_down.pitch_bend, 1.0)

            far_right = spherical_aim_cue(0.0, 0.0, 0.0, 135.0)
            self.assertFalse(far_right.in_front)
            self.assertAlmostEqual(far_right.pan, 1.0, places=5)
            self.assertIn('far side', far_right.direction_text)

            # Hysteresis: inside enter (4.0) locks; between enter (4.0) and exit (6.5) stays locked iff was_locked
            self.assertTrue(spherical_aim_cue(0.0, 0.0, 0.0, DSS_LOCK_ENTER_DEG - 0.5, was_locked=False).locked)
            mid_err = (DSS_LOCK_ENTER_DEG + DSS_LOCK_EXIT_DEG) * 0.5
            self.assertFalse(spherical_aim_cue(0.0, 0.0, 0.0, mid_err, was_locked=False).locked)
            self.assertTrue(spherical_aim_cue(0.0, 0.0, 0.0, mid_err, was_locked=True).locked)
            self.assertFalse(spherical_aim_cue(0.0, 0.0, 0.0, DSS_LOCK_EXIT_DEG + 0.5, was_locked=True).locked)


class DssGuideLifecycleTests(unittest.TestCase):
    def test_entry_aim_coverage_milestones_and_saa_complete_ko_en(self):
        for lang, enter_txt, locked_txt, cov50_txt, done_txt, exit_txt in (
            (
                'ko',
                '지표면 스캐너 활성, AY Indi A 2',
                '목표 구역 조준 정렬',
                '스캔 진행률 50퍼센트',
                '지표면 스캔 완료, AY Indi A 2, 프로브 4개, 효율 목표 6개 달성',
                '지표면 스캐너 종료',
            ),
            (
                'en',
                'Surface scanner active, AY Indi A 2',
                'Target sector centred',
                'Mapping coverage 50 percent',
                'Surface scan complete, AY Indi A 2, 4 probes, efficiency target 6 met',
                'Surface scanner closed',
            ),
        ):
            with self.subTest(lang), use_language(lang):
                now = [10.0]
                audio = mock.Mock()
                guide = DssGuide(audio=audio, clock=lambda: now[0])

                # Blocked before entry -> silent and inactive
                self.assertEqual(
                    guide.update_entry_state(
                        gui_focus=0, hud_analysis_mode=True, supercruise=True, body_name='AY Indi A 2',
                    ),
                    [],
                )
                self.assertFalse(guide.active)

                # Enter DSS
                self.assertEqual(
                    guide.update_entry_state(
                        gui_focus=DSS_GUI_FOCUS,
                        hud_analysis_mode=True,
                        supercruise=True,
                        body_name='AY Indi A 2',
                    ),
                    [('dss:enter', enter_txt)],
                )
                self.assertTrue(guide.active)

                # Aim toward north pole at 20 Hz ticks (50 ms)
                north = DSS_STANDARD_TARGETS['north_pole']
                guide.set_target(north.lat_deg, north.lon_deg, label=north.label)
                aim_msgs = guide.update_aim(0.0, 0.0)
                self.assertEqual(len(aim_msgs), 1)
                self.assertEqual(aim_msgs[0][0], 'dss:aim')
                audio.set_aim.assert_called()

                # Small 50 ms jitter does not spam speech, then steady move onto pole locks & chimes
                now[0] += 0.05
                self.assertEqual(guide.update_aim(1.0, 0.0), [])
                now[0] += 0.05
                self.assertEqual(guide.update_aim(88.0, 0.0), [('dss:locked', locked_txt)])
                audio.play_lock_chime.assert_called_once()
                audio.silence.assert_called()

                # Coverage milestones: jumping from 0 -> 60% speaks highest crossed (50%) once
                self.assertEqual(guide.update_coverage(15.0, probes_used=1, efficiency_target=6), [])
                self.assertEqual(
                    guide.update_coverage(60.0, probes_used=2, efficiency_target=6),
                    [('dss:coverage', cov50_txt)],
                )
                audio.play_milestone_pip.assert_called_with(0.5)
                self.assertEqual(guide.update_coverage(62.0, probes_used=2), [])

                # SAAScanComplete finalizes, plays completion pip (1.0), and dedups repeat
                self.assertEqual(
                    guide.on_saa_scan_complete({
                        'BodyName': 'AY Indi A 2',
                        'ProbesUsed': 4,
                        'EfficiencyTarget': 6,
                    }),
                    [('dss:complete', done_txt)],
                )
                audio.play_milestone_pip.assert_called_with(1.0)
                self.assertEqual(
                    guide.on_saa_scan_complete({
                        'BodyName': 'AY Indi A 2',
                        'ProbesUsed': 4,
                        'EfficiencyTarget': 6,
                    }),
                    [],
                )

                # JSON-safe state (no tuples)
                st = guide.state()
                json.dumps(st)
                self.assertTrue(st['scan_complete'])
                self.assertEqual(st['milestones_spoken'], [25, 50, 75, 90])

                # Leaving DSS silences audio cleanly
                audio.silence.reset_mock()
                self.assertEqual(
                    guide.update_entry_state(
                        gui_focus=0, hud_analysis_mode=True, supercruise=True, body_name='AY Indi A 2',
                    ),
                    [('dss:exit', exit_txt)],
                )
                self.assertFalse(guide.active)
                audio.silence.assert_called()

    def test_audio_backend_reuses_synthizer_context_and_respects_close_guard(self):
        from elite_access import dss_guide as dg

        acquires = [0]
        releases = [0]

        class _FakeProp:
            def __init__(self):
                self.value = None

        class _FakeObj:
            def __init__(self):
                self.gain = _FakeProp()
                self.panning_scalar = _FakeProp()
                self.buffer = _FakeProp()
                self.looping = _FakeProp()
                self.pitch_bend = _FakeProp()
                self.closed = False

            def add_generator(self, _g):
                pass

            def remove_generator(self, _g):
                pass

            def dec_ref(self):
                self.closed = True

        fake_sy = SimpleNamespace(
            Buffer=SimpleNamespace(from_encoded_data=lambda _b: _FakeObj()),
            ScalarPannedSource=lambda *_a, **_kw: _FakeObj(),
            BufferGenerator=lambda *_a, **_kw: _FakeObj(),
        )
        fake_ctx = object()

        def fake_acquire():
            acquires[0] += 1
            return fake_sy, fake_ctx

        def fake_release():
            releases[0] += 1

        fake_tone = mock.Mock()
        with mock.patch.object(dg, 'acquire_synthizer_context', fake_acquire), \
                mock.patch.object(dg, 'release_synthizer_context', fake_release):
            backend = DssAudioBackend(tone=fake_tone)
            self.assertEqual(acquires[0], 0)  # Lazy init
            backend.set_aim(0.5, 0.3, 1.1)
            self.assertEqual(acquires[0], 1)
            backend.play_entry_pip()
            self.assertEqual(acquires[0], 1)
            self.assertEqual(len(backend._oneshots), 1)
            backend.play_milestone_pip(0.75)
            fake_tone.play.assert_called_with(0.75)
            backend.close()
            backend.close()
            self.assertEqual(releases[0], 1)
            # Post-close calls never reacquire Synthizer or call tone
            fake_tone.reset_mock()
            backend.set_aim(0.0, 0.3, 1.0)
            backend.play_lock_chime()
            backend.play_entry_pip()
            backend.play_milestone_pip(1.0)
            self.assertEqual(acquires[0], 1)
            fake_tone.play.assert_not_called()

    def test_enhanced_beacon_mutes_spatial_beacon_when_dss_mode_locked(self):
        class _EnhancedRadarHost(RadarCompassMixin, EnhancedBeaconSyncMixin):
            def __init__(self):
                self._enhanced_lock = threading.Lock()
                self.enhanced_router = EnhancedBeaconRouter()
                self.engine = mock.Mock()
                self.engine.read_state.return_value = SimpleNamespace(status='current', value=DSS_GUI_FOCUS)
                self.spatial_beacon = mock.Mock(enabled=True)
                self.compass_align = mock.Mock()
                self.combat_audio = mock.Mock(enabled=False)
                self.mining_sonar = mock.Mock()
                self.provider = None
                self._cached_flight_flags = {
                    'supercruise': True,
                    'hud_analysis_mode': True,
                    'gui_focus': DSS_GUI_FOCUS,
                }
                self._last_synced_gui_focus = DSS_GUI_FOCUS
                self._latest_radar_snap = None
                self._latest_radar_snap_mono = 0.0
                self._latest_collision_snap = None
                self._latest_collision_snap_mono = 0.0
                self._mining_sonar_enabled = False
                self._mining_sonar_in_ring = False
                self.state = {}

            def _snapshot_enhanced_context(self, *, from_callback=False):
                return {
                    'in_game': True,
                    'fsd_jump': False,
                    'docked': False,
                    'supercruise': True,
                    'glide': False,
                    'overheating': False,
                    'scooping': False,
                    'interdicted': False,
                    'docking_computer': False,
                    'supercruise_assist': False,
                    'gui_focus': DSS_GUI_FOCUS,
                    'dash_open': False,
                    'is_fg': True,
                    'body_name': 'AY Indi A 2',
                    'dest_name': 'AY Indi A 2',
                    'near_planet': True,
                    'approach_bid': 9,
                    'dest_bid': 9,
                    'verbosity': 'normal',
                    'post_jump_active': False,
                    'near_star': False,
                    'cargo_scoop': False,
                    'system_name': 'AY Indi',
                    'star_bid': 0,
                    'star_name': 'AY Indi',
                    'sys_addr': 1,
                }

            def _latest_ship_state_snapshot(self):
                return None

            def _fresh_heat_pct(self):
                return None

            def _is_game_foreground(self):
                return True

            def _read_valid_state(self, sid):
                return DSS_GUI_FOCUS if sid == 'navigation.gui_focus' else None

        host = _EnhancedRadarHost()
        cmp_snap = SimpleNamespace(
            active=True,
            in_front=True,
            source='compass',
            azimuth_deg=25.0,
            elevation_deg=5.0,
            off_axis_deg=25.5,
            vector=(0.42, 0.90, 0.08),
        )
        host._push_effective_compass_to_assists(cmp_snap, from_callback=True)
        self.assertEqual(host._last_beacon_mode_decision.reason, 'dss_mode_lock')
        host.spatial_beacon.update_compass.assert_called_with(None)
        host.compass_align.update_compass.assert_called_with(None)

    def test_guide_close_deactivates_and_blocks_post_close_reentry(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang), use_language(lang):
                audio = mock.Mock()
                tone = mock.Mock()
                guide = DssGuide(audio=audio, tone=tone)
                guide.update_entry_state(
                    gui_focus=DSS_GUI_FOCUS,
                    hud_analysis_mode=True,
                    supercruise=True,
                    body_name='AY Indi A 2',
                )
                guide.set_target(0.0, 0.0)
                guide.close()
                self.assertFalse(guide.active)

                audio.reset_mock()
                tone.reset_mock()
                self.assertEqual(guide.update_aim(0.0, 20.0), [])
                self.assertEqual(guide.update_coverage(50.0), [])
                self.assertEqual(guide.on_saa_scan_complete({'BodyName': 'AY Indi A 2', 'ProbesUsed': 2}), [])
                self.assertEqual(
                    guide.update_entry_state(
                        gui_focus=DSS_GUI_FOCUS,
                        hud_analysis_mode=True,
                        supercruise=True,
                        body_name='AY Indi A 3',
                    ),
                    [],
                )
                self.assertFalse(guide.active)
                audio.set_aim.assert_not_called()
                audio.play_milestone_pip.assert_not_called()
                tone.play.assert_not_called()

    def test_polar_zenith_avoids_floating_point_noise_in_azimuth_and_pan(self):
        for pole_lat in (90.0, -90.0):
            cue = spherical_aim_cue(pole_lat, 180.0, 0.0, 0.0)
            self.assertAlmostEqual(abs(cue.elevation_deg), 90.0, places=6)
            self.assertTrue(cue.in_front)
            self.assertAlmostEqual(cue.azimuth_deg, 0.0, places=6)
            self.assertAlmostEqual(cue.pan, 0.0, places=6)

    def test_dss_ring_tone_wav_and_surface_mode_toggle(self):
        from elite_access._spatial_synth import synth_dss_ring_tone
        wav = synth_dss_ring_tone()
        self.assertTrue(wav.startswith(b'RIFF'))
        self.assertGreater(len(wav), 44100)
        backend = DssAudioBackend(tone=mock.Mock())
        backend.set_surface('ring')
        self.assertEqual(backend._surface_mode, 'ring')
        backend.set_surface('planet')
        self.assertEqual(backend._surface_mode, 'planet')
        backend.close()


if __name__ == '__main__':
    unittest.main()
