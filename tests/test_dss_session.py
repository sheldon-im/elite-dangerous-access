"""Offline unit tests for live DSS guidance engine (src/elite_access/dss_session.py)."""
from __future__ import annotations

import os
import unittest

from elite_access import i18n
from elite_access.dss_session import (
    DssSessionGuide,
    ProbePatternTarget,
    build_probe_pattern,
    compute_dss_aim_error,
    is_ring_body_name,
    lock_thresholds_for_efficiency,
    ring_parent_body_name,
)
from native.hubs.scaleform.hud.saa import SaaHudSnapshot
from native.hubs.universe.dss_reader import DssNativeSnapshot

LIVE_TICKS = (
    (30.0, 817.4),
    (60.0, 1215.65),
    (90.0, 1575.6),
    (120.0, 1928.15),
    (150.0, 2286.55),
    (180.0, 2658.9),
)


class _FakeAudio:
    def __init__(self) -> None:
        self.aims: list[tuple[float, float, float]] = []
        self.silenced = 0
        self.locks = 0
        self.pips: list[float] = []
        self.closed = False

    def set_aim(self, pan: float, gain: float, pitch_bend: float) -> None:
        self.aims.append((pan, gain, pitch_bend))

    def silence(self) -> None:
        self.silenced += 1

    def play_lock_chime(self) -> None:
        self.locks += 1

    def play_milestone_pip(self, norm: float) -> None:
        self.pips.append(norm)

    def close(self) -> None:
        self.closed = True


class _FakeClock:
    def __init__(self, start: float = 10.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class DssSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_lang = os.environ.get('ELITE_ACCESS_LANG')
        i18n.set_language(self._orig_lang or 'ko')

    def tearDown(self) -> None:
        if self._orig_lang is None:
            os.environ.pop('ELITE_ACCESS_LANG', None)
        else:
            os.environ['ELITE_ACCESS_LANG'] = self._orig_lang
        i18n.set_language(self._orig_lang or 'ko')

    def test_build_probe_pattern_sizes(self) -> None:
        for n in (1, 2, 3, 4, 5, 6, 7, 8, 10):
            pat = build_probe_pattern(n)
            self.assertEqual(len(pat), n)
        self.assertEqual(len(build_probe_pattern(None)), 7)

    def test_aim_error_matches_flash_y_down_convention(self) -> None:
        # Proven Reticle.setTargetData convention (Flash +X right, +Y down):
        # crosshair is at (0, 0) and targetDot is the PLANET CENTER relative to crosshair.
        # So dot (-317.15, +403.0) means planet center is DOWN-LEFT -> steer LEFT + DOWN.
        hud = SaaHudSnapshot(
            active=True,
            target_dot_visible=True,
            target_dot_x_px=-317.15,
            target_dot_y_px=403.0,
            target_dot_dist_px=512.8,
            screen_angle_deg=218.2,
            tick_distances_px=LIVE_TICKS,
        )
        center = ProbePatternTarget('앞면 중앙', 'front center', 0.0, 0.0, 'front')
        aim = compute_dss_aim_error(hud, center)
        self.assertIsNotNone(aim)
        self.assertLess(aim.err_right_px, 0.0)
        self.assertLess(aim.err_up_px, 0.0)
        self.assertLess(aim.pan, 0.0)
        self.assertLess(aim.pitch_bend, 1.0)
        self.assertFalse(aim.locked)

        # Off-center target (top 75 deg): from planet center (0, 0), steer UP.
        top_75 = ProbePatternTarget('상단 75도', 'top 75 degrees', 0.0, 75.0, 'front')
        hud_center = SaaHudSnapshot(
            active=True,
            angle_kind='angle',
            angle_deg=0.0,
            target_dot_visible=True,
            target_dot_x_px=0.0,
            target_dot_y_px=0.0,
            target_dot_dist_px=0.0,
            tick_distances_px=LIVE_TICKS,
        )
        aim_up = compute_dss_aim_error(hud_center, top_75)
        self.assertIsNotNone(aim_up)
        self.assertGreater(aim_up.err_up_px, 0.0)
        self.assertGreater(aim_up.pitch_bend, 1.0)
        self.assertFalse(aim_up.locked)

        # When crosshair reaches top 75 deg, planet center shifts DOWN to (0, +tgt_px), screenAngle=180.
        tgt_px = (1215.65 + 1575.6) / 2.0
        hud_on_top_75 = SaaHudSnapshot(
            active=True,
            angle_kind='angle',
            angle_deg=75.0,
            screen_angle_deg=180.0,
            target_dot_visible=True,
            target_dot_x_px=0.0,
            target_dot_y_px=tgt_px,
            target_dot_dist_px=tgt_px,
            tick_distances_px=LIVE_TICKS,
        )
        aim_locked = compute_dss_aim_error(hud_on_top_75, top_75)
        self.assertIsNotNone(aim_locked)
        self.assertAlmostEqual(aim_locked.off_axis_deg, 0.0, places=2)
        self.assertTrue(aim_locked.locked)

    def test_lock_hysteresis_and_ring_and_miss(self) -> None:
        center = ProbePatternTarget('앞면 중앙', 'front center', 0.0, 0.0, 'front')
        # 6 deg: not locked on enter (<=5), stays locked if already locked (<=8)
        px_6 = 817.4 * (6.0 / 30.0)
        hud_6 = SaaHudSnapshot(
            active=True,
            angle_kind='angle',
            angle_deg=6.0,
            screen_angle_deg=0.0,
            target_dot_visible=True,
            target_dot_x_px=0.0,
            target_dot_y_px=-px_6,
            target_dot_dist_px=px_6,
            tick_distances_px=LIVE_TICKS,
        )
        self.assertFalse(compute_dss_aim_error(hud_6, center, was_locked=False).locked)
        self.assertTrue(compute_dss_aim_error(hud_6, center, was_locked=True).locked)

        # Ring hit locks immediately
        hud_ring = SaaHudSnapshot(active=True, angle_kind='ring')
        ring_aim = compute_dss_aim_error(hud_ring, center, is_ring=True)
        self.assertTrue(ring_aim.locked)
        self.assertTrue(ring_aim.is_ring)

        # Miss never locks; planet center at +1200 px (RIGHT) -> pan > 0.
        hud_miss = SaaHudSnapshot(
            active=True,
            angle_kind='miss',
            target_dot_visible=True,
            target_dot_x_px=1200.0,
            target_dot_y_px=0.0,
            target_dot_dist_px=1200.0,
            tick_distances_px=LIVE_TICKS,
        )
        miss_aim = compute_dss_aim_error(hud_miss, center)
        self.assertTrue(miss_aim.is_miss)
        self.assertFalse(miss_aim.locked)
        self.assertGreater(miss_aim.pan, 0.0)

        # Hidden-dot miss uses direction.rotation (screen_angle_deg=135 -> down-right).
        for lang, expected in (('ko', '오른쪽 아래'), ('en', 'right down')):
            i18n.set_language(lang)
            hud_miss_arrow = SaaHudSnapshot(
                active=True,
                angle_kind='miss',
                target_dot_visible=False,
                screen_angle_deg=135.0,
            )
            arrow_aim = compute_dss_aim_error(hud_miss_arrow, center)
            self.assertIsNotNone(arrow_aim)
            self.assertTrue(arrow_aim.is_miss)
            self.assertFalse(arrow_aim.locked)
            self.assertGreater(arrow_aim.pan, 0.0)
            self.assertLess(arrow_aim.pitch_bend, 1.0)
            self.assertGreater(arrow_aim.gain, 0.0)
            self.assertIn(expected, arrow_aim.direction_text)

        # Hidden-dot ring hit in planet-first mode guides via direction arrow (225 -> down-left).
        for lang, prefix, dir_word in (('ko', '고리 위', '왼쪽 아래'), ('en', 'Over ring', 'left down')):
            i18n.set_language(lang)
            hud_ring_arrow = SaaHudSnapshot(
                active=True,
                angle_kind='ring',
                target_dot_visible=False,
                screen_angle_deg=225.0,
            )
            r_arrow = compute_dss_aim_error(hud_ring_arrow, center, is_ring=True, prefer_planet=True)
            self.assertIsNotNone(r_arrow)
            self.assertTrue(r_arrow.is_ring)
            self.assertFalse(r_arrow.locked)
            self.assertLess(r_arrow.pan, 0.0)
            self.assertLess(r_arrow.pitch_bend, 1.0)
            self.assertGreater(r_arrow.gain, 0.0)
            self.assertIn(prefix, r_arrow.direction_text)
            self.assertIn(dir_word, r_arrow.direction_text)

    def test_session_lifecycle_events_in_both_languages(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(100.0)
                guide = DssSessionGuide(audio=audio, clock=clock)

                nat0 = DssNativeSnapshot(
                    target_body_id=123,
                    remaining_probes=3,
                    total_probes=3,
                    max_launch_speed_m_s=3000000.0,
                    planet_side=0,
                    active_probes_count=0,
                )
                hud0 = SaaHudSnapshot(
                    active=True,
                    target_name='WISE J004945 4',
                    coverage_pct=0,
                    total_probes=3,
                    remaining_probes=3,
                    efficiency_target=7,
                    probe_state='ready',
                    planet_side='front',
                    target_dot_visible=True,
                    target_dot_x_px=-317.15,
                    target_dot_y_px=403.0,
                    target_dot_dist_px=512.8,
                    tick_distances_px=LIVE_TICKS,
                )
                ev = guide.update(nat0, hud0)
                keys = [k for k, _t in ev]
                self.assertIn('dss:enter', keys)
                self.assertTrue(audio.aims)

                # Probe launched + too fast warning
                clock.now += 0.5
                nat1 = DssNativeSnapshot(
                    target_body_id=123,
                    remaining_probes=2,
                    total_probes=3,
                    max_launch_speed_m_s=3000000.0,
                    planet_side=0,
                    active_probes_count=1,
                )
                hud1 = SaaHudSnapshot(
                    active=True,
                    target_name='WISE J004945 4',
                    coverage_pct=28,
                    total_probes=3,
                    remaining_probes=2,
                    efficiency_target=7,
                    probe_state='blocked',
                    status_kind='too_fast',
                    planet_side='front',
                    target_dot_visible=True,
                    target_dot_x_px=0.0,
                    target_dot_y_px=0.0,
                    target_dot_dist_px=0.0,
                    tick_distances_px=LIVE_TICKS,
                )
                ev1 = dict(guide.update(nat1, hud1))
                self.assertIn('dss:launch', ev1)
                self.assertIn('dss:status', ev1)
                self.assertIn('3000', ev1['dss:status'])
                self.assertIn('dss:coverage', ev1)
                self.assertIn(0.25, audio.pips)

                # Back side + over-efficiency + completion + filter
                clock.now += 1.0
                hud2 = SaaHudSnapshot(
                    active=True,
                    target_name='WISE J004945 4',
                    coverage_pct=100,
                    total_probes=3,
                    remaining_probes=2,
                    efficiency_target=7,
                    num_impacts=8,
                    impacts_over_efficiency=True,
                    probe_state='ready',
                    planet_side='back',
                    active_filter='Stratum',
                )
                ev2 = dict(guide.update(nat1, hud2))
                self.assertIn('dss:side', ev2)
                self.assertIn('dss:efficiency', ev2)
                self.assertIn('dss:complete', ev2)
                self.assertIn('dss:filter', ev2)

                # Summary & aim readout & target cycle
                summary = guide.format_summary()
                self.assertIn('WISE J004945 4', summary)
                self.assertTrue(guide.format_aim_readout())
                self.assertTrue(guide.cycle_next_target())

                # Dashboard open silences audio; close() silences but does not close caller-owned audio
                sil_before = audio.silenced
                guide.update(nat1, hud0, dashboard_open=True)
                self.assertGreater(audio.silenced, sil_before)
                guide.close()
                self.assertFalse(audio.closed)

    def test_journal_complete_marks_done(self) -> None:
        audio = _FakeAudio()
        guide = DssSessionGuide(audio=audio)
        guide.on_saa_scan_complete('Body A', 5, 7)
        st = guide.state()
        self.assertTrue(st['scan_complete'])
        self.assertEqual(st['coverage_pct'], 100)
        self.assertEqual(st['num_impacts'], 5)

    def test_native_only_poll_preserves_warning_and_probe_count(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                guide = DssSessionGuide(audio=audio, clock=_FakeClock(10.0))
                nat = DssNativeSnapshot(target_body_id=1, remaining_probes=3, total_probes=3, max_launch_speed_m_s=3000000.0)
                hud_fast = SaaHudSnapshot(active=True, target_name='Body A', remaining_probes=3, total_probes=3, status_kind='too_fast')
                ev0 = dict(guide.update(nat, hud_fast))
                self.assertIn('dss:status', ev0)

                # Native-only poll (hud_snap=None) with missing remaining_probes must not clear warning or probe count
                nat_partial = DssNativeSnapshot(target_body_id=1, remaining_probes=None, total_probes=3)
                ev1 = dict(guide.update(nat_partial, None))
                self.assertNotIn('dss:status', ev1)
                self.assertEqual(guide.state()['status_kind'], 'too_fast')
                self.assertEqual(guide.state()['remaining_probes'], 3)

    def test_inactive_snapshots_do_not_activate_guide_in_both_languages(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                guide = DssSessionGuide(audio=audio, clock=_FakeClock(10.0))
                sil_0 = audio.silenced
                self.assertEqual(guide.update(None, SaaHudSnapshot(active=False)), [])
                self.assertFalse(guide.state()['active'])
                self.assertGreater(audio.silenced, sil_0)

                self.assertEqual(
                    guide.update(DssNativeSnapshot(active=False), SaaHudSnapshot(active=False)),
                    [],
                )
                self.assertFalse(guide.state()['active'])

                self.assertEqual(guide.update(DssNativeSnapshot(active=False), None), [])
                self.assertFalse(guide.state()['active'])

    def test_non_finite_target_dot_fails_closed_in_both_languages(self) -> None:
        center = ProbePatternTarget('앞면 중앙', 'front center', 0.0, 0.0, 'front')
        for bad_kwargs in (
            {'target_dot_x_px': float('nan'), 'target_dot_y_px': 0.0},
            {'target_dot_x_px': 0.0, 'target_dot_y_px': float('inf')},
            {'target_dot_x_px': 10.0, 'target_dot_y_px': 20.0, 'target_dot_dist_px': float('nan')},
        ):
            hud_bad = SaaHudSnapshot(
                active=True,
                target_dot_visible=True,
                tick_distances_px=LIVE_TICKS,
                **bad_kwargs,
            )
            self.assertIsNone(compute_dss_aim_error(hud_bad, center))

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                guide = DssSessionGuide(audio=audio, clock=_FakeClock(10.0))
                hud_nan = SaaHudSnapshot(
                    active=True,
                    target_name='Body A',
                    target_dot_visible=True,
                    target_dot_x_px=float('nan'),
                    target_dot_y_px=0.0,
                    tick_distances_px=LIVE_TICKS,
                )
                ev = dict(guide.update(None, hud_nan))
                self.assertNotIn('dss:locked', ev)
                self.assertFalse(guide.state()['locked'])
                self.assertFalse(audio.aims)
                self.assertGreater(audio.silenced, 0)

    def test_ring_body_name_helpers(self) -> None:
        self.assertTrue(is_ring_body_name('21 Eridani ABCD 2 B Ring'))
        self.assertEqual(ring_parent_body_name('21 Eridani ABCD 2 B Ring'), '21 Eridani ABCD 2')
        self.assertTrue(is_ring_body_name('Body A A Ring'))
        self.assertEqual(ring_parent_body_name('Body A A Ring'), 'Body A')
        self.assertTrue(is_ring_body_name('Body 1 Ring'))
        self.assertEqual(ring_parent_body_name('Body 1 Ring'), 'Body 1')
        for non_ring in ('21 Eridani ABCD 2', 'Spring', 'Bering', '', '   ', None):
            self.assertFalse(is_ring_body_name(non_ring), f'unexpected ring match: {non_ring!r}')
            self.assertIsNone(ring_parent_body_name(non_ring))

    def test_ring_scan_complete_does_not_mark_planet_complete_in_both_languages(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(100.0)
                guide = DssSessionGuide(audio=audio, clock=clock)

                # 10 Hz replay: enter 21 Eridani ABCD 2 aiming at its ring.
                # Planet-first default (efficiency_target=22) must NOT emit a fake ring lock chime.
                nat_ring = DssNativeSnapshot(
                    target_body_id=396316851128177346,
                    remaining_probes=3,
                    total_probes=3,
                    max_launch_speed_m_s=3000000.0,
                    planet_side=0,
                    is_ring=True,
                )
                hud_ring = SaaHudSnapshot(
                    active=True,
                    target_name='21 Eridani ABCD 2',
                    coverage_pct=0,
                    total_probes=3,
                    remaining_probes=3,
                    efficiency_target=22,
                    num_impacts=0,
                    planet_side='front',
                    angle_kind='ring',
                    screen_angle_deg=90.0,
                )
                ev0 = dict(guide.update(nat_ring, hud_ring))
                self.assertIn('dss:enter', ev0)
                self.assertIn('22', ev0['dss:enter'])
                self.assertNotIn('dss:locked', ev0)
                self.assertFalse(guide.state()['locked'])
                self.assertTrue(guide.state()['prefer_planet'])
                self.assertTrue(audio.aims)
                self.assertGreater(audio.aims[-1][0], 0.0)

                # Pure ring target (efficiency_target=0) still emits ring lock cue.
                pure_ring_guide = DssSessionGuide(audio=_FakeAudio(), clock=_FakeClock(10.0))
                ev_pure = dict(pure_ring_guide.update(
                    nat_ring,
                    SaaHudSnapshot(
                        active=True, target_name='21 Eridani ABCD 2 B Ring',
                        remaining_probes=3, total_probes=3, efficiency_target=0,
                        planet_side='front', angle_kind='ring',
                    ),
                ))
                self.assertIn('dss:locked', ev_pure)
                self.assertTrue(pure_ring_guide.state()['locked'])

                # Launch 1 probe at ring -> Journal SAAScanComplete arrives for B Ring.
                clock.now += 0.1
                nat_launch = DssNativeSnapshot(
                    target_body_id=396316851128177346,
                    remaining_probes=2,
                    total_probes=3,
                    max_launch_speed_m_s=3000000.0,
                    planet_side=0,
                    is_ring=True,
                    active_probes_count=1,
                )
                guide.update(nat_launch, hud_ring)
                guide.on_saa_scan_complete('21 Eridani ABCD 2 B Ring', 1, 0)
                st = guide.state()
                self.assertFalse(st['scan_complete'])
                self.assertEqual(st['coverage_pct'], 0)
                self.assertFalse(st['locked'])
                self.assertEqual(st['mapped_rings_count'], 1)
                self.assertTrue(st['prefer_planet'])

                # Aiming back at planet resumes steering immediately without restarting DSS.
                clock.now += 0.1
                nat_planet = DssNativeSnapshot(
                    target_body_id=396316851128177346,
                    remaining_probes=3,
                    total_probes=3,
                    max_launch_speed_m_s=3000000.0,
                    planet_side=0,
                    is_ring=False,
                )
                hud_planet = SaaHudSnapshot(
                    active=True,
                    target_name='21 Eridani ABCD 2',
                    coverage_pct=0,
                    total_probes=3,
                    remaining_probes=3,
                    efficiency_target=22,
                    num_impacts=0,
                    planet_side='front',
                    angle_kind='angle',
                    angle_deg=25.0,
                    target_dot_visible=True,
                    target_dot_x_px=-317.15,
                    target_dot_y_px=403.0,
                    target_dot_dist_px=512.8,
                    tick_distances_px=LIVE_TICKS,
                )
                aims_before = len(audio.aims)
                guide.update(nat_planet, hud_planet)
                self.assertGreater(len(audio.aims), aims_before)
                summary = guide.format_summary()
                self.assertIn('고리 1개 완료' if lang == 'ko' else '1 ring mapped', summary)

                # Completion of an unrelated body is ignored.
                guide.on_saa_scan_complete('21 Eridani ABCD 1', 4, 7)
                self.assertFalse(guide.state()['scan_complete'])

                # Actual planet completion marks done.
                guide.on_saa_scan_complete('21 Eridani ABCD 2', 18, 22)
                self.assertTrue(guide.state()['scan_complete'])
                self.assertEqual(guide.state()['coverage_pct'], 100)
                self.assertEqual(guide.state()['num_impacts'], 18)

    def test_ring_crossing_does_not_hijack_planet_mapping_in_both_languages(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(50.0)
                guide = DssSessionGuide(audio=audio, clock=clock)
                guide.note_mapped_ring('21 Eridani ABCD 2 B Ring')

                # Exit and re-enter DSS: mapped ring memory must survive reset().
                guide.reset()
                nat_ring = DssNativeSnapshot(
                    target_body_id=396316851128177346,
                    remaining_probes=3,
                    total_probes=3,
                    planet_side=0,
                    is_ring=True,
                )
                hud_ring_dot = SaaHudSnapshot(
                    active=True,
                    target_name='21 Eridani ABCD 2',
                    coverage_pct=0,
                    remaining_probes=3,
                    total_probes=3,
                    efficiency_target=22,
                    planet_side='front',
                    angle_kind='ring',
                    target_dot_visible=True,
                    target_dot_x_px=-317.15,
                    target_dot_y_px=403.0,
                    target_dot_dist_px=512.8,
                    tick_distances_px=LIVE_TICKS,
                )
                ev0 = dict(guide.update(nat_ring, hud_ring_dot))
                self.assertIn('dss:enter', ev0)
                self.assertIn('고리 1개 완료' if lang == 'ko' else '1 ring mapped', ev0['dss:enter'])
                self.assertNotIn('dss:locked', ev0)
                self.assertFalse(guide.state()['locked'])
                self.assertEqual(audio.locks, 0)
                self.assertTrue(audio.aims)
                readout = guide.format_aim_readout()
                self.assertIn('고리 위' if lang == 'ko' else 'Over ring', readout)

                # Crossing ring with hidden dot must clear lock and report over-ring without chiming.
                clock.now += 2.5
                hud_ring_nodot = SaaHudSnapshot(
                    active=True,
                    target_name='21 Eridani ABCD 2',
                    coverage_pct=0,
                    remaining_probes=3,
                    total_probes=3,
                    efficiency_target=22,
                    planet_side='front',
                    angle_kind='ring',
                    target_dot_visible=False,
                )
                ev1 = dict(guide.update(nat_ring, hud_ring_nodot))
                self.assertNotIn('dss:locked', ev1)
                self.assertFalse(guide.state()['locked'])
                self.assertIn('dss:aim', ev1)
                self.assertIn('고리 위' if lang == 'ko' else 'Over ring', ev1['dss:aim'])
                self.assertEqual(audio.locks, 0)

                # Flickering native_snap.is_ring=True while angle_kind='angle' steers to current_target (not center).
                guide.cycle_next_target()  # target index 1 (off-center at 75 deg)
                tgt = guide.current_target
                self.assertGreater(tgt.incidence_deg, 0.0)
                hud_angle_at_center = SaaHudSnapshot(
                    active=True,
                    target_name='21 Eridani ABCD 2',
                    coverage_pct=0,
                    remaining_probes=3,
                    total_probes=3,
                    efficiency_target=22,
                    planet_side='front',
                    angle_kind='angle',
                    angle_deg=0.0,
                    target_dot_visible=True,
                    target_dot_x_px=0.0,
                    target_dot_y_px=0.0,
                    target_dot_dist_px=0.0,
                    tick_distances_px=LIVE_TICKS,
                )
                aim = compute_dss_aim_error(hud_angle_at_center, tgt, is_ring=True, prefer_planet=True)
                self.assertIsNotNone(aim)
                self.assertFalse(aim.locked)
                self.assertGreater(aim.off_axis_deg, 30.0)
                self.assertGreater(aim.gain, 0.0)

    def test_off_target_and_ring_launches_do_not_advance_pattern_in_both_languages(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(10.0)
                guide = DssSessionGuide(audio=audio, clock=clock)
                guide.note_mapped_ring('Body Z B Ring')

                nat_3 = DssNativeSnapshot(target_body_id=9, remaining_probes=3, total_probes=3, planet_side=0, is_ring=False)
                nat_2 = DssNativeSnapshot(target_body_id=9, remaining_probes=2, total_probes=3, planet_side=0, is_ring=False, active_probes_count=1)
                hud_angle = SaaHudSnapshot(
                    active=True,
                    target_name='Body Z',
                    remaining_probes=3,
                    total_probes=3,
                    efficiency_target=7,
                    planet_side='front',
                    angle_kind='angle',
                    angle_deg=0.0,
                    target_dot_visible=True,
                    target_dot_x_px=0.0,
                    target_dot_y_px=0.0,
                    target_dot_dist_px=0.0,
                    tick_distances_px=LIVE_TICKS,
                )
                guide.update(nat_3, hud_angle)
                self.assertEqual(guide.state()['pattern_idx'], 0)

                # Launch on ring -> stays at 0.
                hud_ring = SaaHudSnapshot(
                    active=True, target_name='Body Z', remaining_probes=2, total_probes=3,
                    efficiency_target=7, planet_side='front', angle_kind='ring',
                )
                ev_r = dict(guide.update(nat_2, hud_ring))
                self.assertEqual(guide.state()['pattern_idx'], 0)
                self.assertIn('유지' if lang == 'ko' else 'keeping', ev_r['dss:launch'])

                # Reload back to 3, launch on miss -> stays at 0.
                guide.update(nat_3, hud_angle)
                hud_miss = SaaHudSnapshot(
                    active=True, target_name='Body Z', remaining_probes=2, total_probes=3,
                    efficiency_target=7, planet_side='front', angle_kind='miss', target_dot_visible=False,
                )
                ev_m = dict(guide.update(nat_2, hud_miss))
                self.assertEqual(guide.state()['pattern_idx'], 0)
                self.assertIn('유지' if lang == 'ko' else 'keeping', ev_m['dss:launch'])

                # Reload back to 3, launch with hidden dot -> stays at 0.
                guide.update(nat_3, hud_angle)
                hud_hidden = SaaHudSnapshot(
                    active=True, target_name='Body Z', remaining_probes=2, total_probes=3,
                    efficiency_target=7, planet_side='front', angle_kind='none', target_dot_visible=False,
                )
                guide.update(nat_2, hud_hidden)
                self.assertEqual(guide.state()['pattern_idx'], 0)

                # Native-only launch right after hidden/miss aim -> stays at 0.
                guide.update(nat_3, hud_hidden)
                guide.update(nat_2, None)
                self.assertEqual(guide.state()['pattern_idx'], 0)

                # Valid planet launch -> advances to 1.
                guide.update(nat_3, hud_angle)
                hud_angle_2 = SaaHudSnapshot(
                    active=True,
                    target_name='Body Z',
                    remaining_probes=2,
                    total_probes=3,
                    efficiency_target=7,
                    planet_side='front',
                    angle_kind='angle',
                    angle_deg=0.0,
                    target_dot_visible=True,
                    target_dot_x_px=0.0,
                    target_dot_y_px=0.0,
                    target_dot_dist_px=0.0,
                    tick_distances_px=LIVE_TICKS,
                )
                guide.update(nat_2, hud_angle_2)
                self.assertEqual(guide.state()['pattern_idx'], 1)

    def test_hidden_dot_and_miss_clear_stale_lock_and_report_readout_in_both_languages(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(20.0)
                guide = DssSessionGuide(audio=audio, clock=clock)
                nat = DssNativeSnapshot(target_body_id=7, remaining_probes=3, total_probes=3, max_launch_speed_m_s=3000000.0)
                hud_locked = SaaHudSnapshot(
                    active=True, target_name='Body Q', remaining_probes=3, total_probes=3,
                    efficiency_target=7, planet_side='front', angle_kind='angle', angle_deg=0.0,
                    target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
                    target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
                )
                guide.update(nat, hud_locked)
                self.assertTrue(guide.state()['locked'])

                # Hidden dot with angle_kind='none' clears stale lock and reports off planet.
                clock.now += 2.5
                hud_off = SaaHudSnapshot(
                    active=True, target_name='Body Q', remaining_probes=3, total_probes=3,
                    efficiency_target=7, planet_side='front', angle_kind='none', target_dot_visible=False,
                )
                ev = dict(guide.update(nat, hud_off))
                self.assertFalse(guide.state()['locked'])
                self.assertIn('dss:aim', ev)
                self.assertIn('조준 이탈' if lang == 'ko' else 'off planet', guide.format_aim_readout())

                # Explicit miss with hidden dot reports miss instead of unavailable.
                clock.now += 2.5
                hud_miss_hidden = SaaHudSnapshot(
                    active=True, target_name='Body Q', remaining_probes=3, total_probes=3,
                    efficiency_target=7, planet_side='front', angle_kind='miss', target_dot_visible=False,
                )
                guide.update(nat, hud_miss_hidden)
                self.assertFalse(guide.state()['locked'])
                self.assertIn('빗나감' if lang == 'ko' else 'Miss', guide.format_aim_readout())

                # Status warning (e.g. out_of_range) surfaces when aim is unavailable.
                hud_oor = SaaHudSnapshot(
                    active=True, target_name='Body Q', remaining_probes=3, total_probes=3,
                    efficiency_target=7, status_kind='out_of_range', target_dot_visible=False,
                )
                guide.update(nat, hud_oor)
                self.assertIn('사거리 밖' if lang == 'ko' else 'Out of range', guide.format_aim_readout())

                # Corrupt NaN dot still fails closed to unavailable.
                hud_nan = SaaHudSnapshot(
                    active=True, target_name='Body Q', remaining_probes=3, total_probes=3,
                    efficiency_target=7, angle_kind='angle', target_dot_visible=True,
                    target_dot_x_px=float('nan'), target_dot_y_px=0.0, tick_distances_px=LIVE_TICKS,
                )
                guide.update(nat, hud_nan)
                self.assertEqual(
                    guide.format_aim_readout(),
                    '조준 위치를 읽을 수 없습니다' if lang == 'ko' else 'Aim position unavailable',
                )

    def test_dss_sync_remembers_ring_completed_while_dss_closed(self) -> None:
        from elite_access.runtime.dss_sync import DssSyncMixin

        class _DummyHost(DssSyncMixin):
            def __init__(self) -> None:
                self.provider = None
                self.engine = None

        host = _DummyHost()
        # Before guide is created -> buffered in pending list.
        host._on_dss_journal_complete({'BodyName': '21 Eridani ABCD 2 B Ring', 'ProbesUsed': 1, 'EfficiencyTarget': 0})
        self.assertEqual(host._dss_pending_mapped_rings, ['21 Eridani ABCD 2 B Ring'])

        # Simulate creating guide and replaying pending rings (without opening real audio).
        audio = _FakeAudio()
        guide = DssSessionGuide(audio=audio)
        host._dss_guide = guide
        host._dss_active = False
        for ring_name in host._dss_pending_mapped_rings:
            guide.note_mapped_ring(ring_name)
        host._dss_pending_mapped_rings = None

        # Ring completed while guide exists but DSS is closed -> still remembered.
        host._on_dss_journal_complete({'BodyName': '21 Eridani ABCD 2 A Ring', 'ProbesUsed': 1, 'EfficiencyTarget': 0})
        nat = DssNativeSnapshot(target_body_id=396316851128177346, remaining_probes=3, total_probes=3, is_ring=True)
        hud = SaaHudSnapshot(active=True, target_name='21 Eridani ABCD 2', efficiency_target=22, remaining_probes=3, total_probes=3)
        guide.update(nat, hud)
        self.assertEqual(guide.state()['mapped_rings_count'], 2)
        self.assertTrue(guide.state()['prefer_planet'])

        # Close clears pending rings and guide.
        host._dss_pending_mapped_rings = ['Body X A Ring']
        host._close_dss()
        self.assertIsNone(host._dss_pending_mapped_rings)
        self.assertIsNone(host._dss_guide)

    def test_hud_only_poll_preserves_active_probes_and_ring_state_in_both_languages(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(30.0)
                guide = DssSessionGuide(audio=audio, clock=clock)

                # Enter planet body and launch 1 valid probe (active_probes_count=1, remaining=2).
                nat0 = DssNativeSnapshot(target_body_id=42, remaining_probes=3, total_probes=3, planet_side=0, is_ring=False, active_probes_count=0)
                hud0 = SaaHudSnapshot(
                    active=True, target_name='Body M', remaining_probes=3, total_probes=3,
                    efficiency_target=7, planet_side='front', angle_kind='angle', angle_deg=0.0,
                    target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
                    target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
                )
                guide.update(nat0, hud0)
                self.assertEqual(guide.state()['pattern_idx'], 0)

                nat_launch = DssNativeSnapshot(target_body_id=42, remaining_probes=2, total_probes=3, planet_side=0, is_ring=False, active_probes_count=1)
                hud_launch = SaaHudSnapshot(
                    active=True, target_name='Body M', remaining_probes=2, total_probes=3,
                    efficiency_target=7, planet_side='front', angle_kind='angle', angle_deg=0.0,
                    target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
                    target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
                )
                ev_launch = dict(guide.update(nat_launch, hud_launch))
                self.assertIn('dss:launch', ev_launch)
                self.assertEqual(guide.state()['pattern_idx'], 1)

                # Transient HUD-only poll (native_snap=None) must not reset active_probes_count or emit launch.
                ev_hud_only = dict(guide.update(None, hud_launch))
                self.assertNotIn('dss:launch', ev_hud_only)
                self.assertEqual(guide.state()['pattern_idx'], 1)

                # Native recovery with same in-flight probe must not trigger duplicate launch or advance pattern.
                ev_recover = dict(guide.update(nat_launch, hud_launch))
                self.assertNotIn('dss:launch', ev_recover)
                self.assertEqual(guide.state()['pattern_idx'], 1)

                # Ring state preservation across HUD-only poll and reset on body change.
                guide_ring = DssSessionGuide(audio=_FakeAudio(), clock=_FakeClock(40.0))
                nat_ring = DssNativeSnapshot(target_body_id=99, remaining_probes=3, total_probes=3, planet_side=0, is_ring=True)
                hud_ring = SaaHudSnapshot(active=True, target_name='Ringed Body', remaining_probes=3, total_probes=3, efficiency_target=22, angle_kind='ring')
                guide_ring.update(nat_ring, hud_ring)
                self.assertTrue(guide_ring.state()['is_ring'])

                guide_ring.update(None, hud_ring)
                self.assertTrue(guide_ring.state()['is_ring'])

                hud_other = SaaHudSnapshot(active=True, target_name='Other Body', remaining_probes=3, total_probes=3, efficiency_target=7, angle_kind='angle')
                guide_ring.update(None, hud_other)
                self.assertFalse(guide_ring.state()['is_ring'])

    def test_proportional_pan_and_pitch_smooth_near_center_and_continuous_at_miss_edge(self) -> None:
        center = ProbePatternTarget('앞면 중앙', 'front center', 0.0, 0.0, 'front')
        px_6 = 817.4 * (6.0 / 30.0)

        # 6 deg pure right vs 6 deg pure left -> gentle proportional pan near 0 (not +-1.0 cliff).
        right_6 = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='angle', angle_deg=6.0, screen_angle_deg=90.0,
                target_dot_visible=True, target_dot_x_px=px_6, target_dot_y_px=0.0,
                target_dot_dist_px=px_6, tick_distances_px=LIVE_TICKS,
            ),
            center,
        )
        left_6 = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='angle', angle_deg=6.0, screen_angle_deg=270.0,
                target_dot_visible=True, target_dot_x_px=-px_6, target_dot_y_px=0.0,
                target_dot_dist_px=px_6, tick_distances_px=LIVE_TICKS,
            ),
            center,
        )
        self.assertGreater(right_6.pan, 0.0)
        self.assertLess(right_6.pan, 0.25)
        self.assertLess(left_6.pan, 0.0)
        self.assertGreater(left_6.pan, -0.25)
        self.assertLess(right_6.pan - left_6.pan, 0.4)

        # 6 deg pure up vs 6 deg pure down -> smooth pitch bend near 1.0 (not 0.68 / 1.42 cliff).
        up_6 = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='angle', angle_deg=6.0, screen_angle_deg=0.0,
                target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=-px_6,
                target_dot_dist_px=px_6, tick_distances_px=LIVE_TICKS,
            ),
            center,
        )
        down_6 = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='angle', angle_deg=6.0, screen_angle_deg=180.0,
                target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=px_6,
                target_dot_dist_px=px_6, tick_distances_px=LIVE_TICKS,
            ),
            center,
        )
        self.assertGreater(up_6.pitch_bend, 1.0)
        self.assertLess(up_6.pitch_bend, 1.1)
        self.assertLess(down_6.pitch_bend, 1.0)
        self.assertGreater(down_6.pitch_bend, 0.9)

        # Continuous transition across miss edge: 135 deg hidden-dot miss == 135 deg 90-deg on-planet.
        miss_135 = compute_dss_aim_error(
            SaaHudSnapshot(active=True, angle_kind='miss', target_dot_visible=False, screen_angle_deg=135.0),
            center,
        )
        rad = 135.0 * (3.141592653589793 / 180.0)
        import math
        edge_d = 1575.6
        edge_135 = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='angle', angle_deg=90.0, screen_angle_deg=135.0,
                target_dot_visible=True,
                target_dot_x_px=math.sin(rad) * edge_d,
                target_dot_y_px=-math.cos(rad) * edge_d,
                target_dot_dist_px=edge_d,
                tick_distances_px=LIVE_TICKS,
            ),
            center,
        )
        self.assertAlmostEqual(miss_135.pan, edge_135.pan, places=3)
        self.assertAlmostEqual(miss_135.pitch_bend, edge_135.pitch_bend, places=3)

    def test_adaptive_lock_thresholds_by_efficiency_target_in_both_languages(self) -> None:
        self.assertEqual(lock_thresholds_for_efficiency(2), (15.0, 20.0))
        self.assertEqual(lock_thresholds_for_efficiency(7), (10.0, 14.0))
        self.assertEqual(lock_thresholds_for_efficiency(22), (8.0, 11.0))
        self.assertEqual(lock_thresholds_for_efficiency(None), (10.0, 14.0))

        px_12 = 817.4 * (12.0 / 30.0)
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                # Small 2-probe moon (21 Eridani ABCD 2 a): 12 deg locks cleanly.
                moon_audio = _FakeAudio()
                moon_guide = DssSessionGuide(audio=moon_audio, clock=_FakeClock(10.0))
                nat_moon = DssNativeSnapshot(target_body_id=1, remaining_probes=3, total_probes=3, planet_side=0)
                hud_moon = SaaHudSnapshot(
                    active=True, target_name='21 Eridani ABCD 2 a',
                    remaining_probes=3, total_probes=3, efficiency_target=2,
                    planet_side='front', angle_kind='angle', angle_deg=12.0,
                    screen_angle_deg=135.0, target_dot_visible=True,
                    target_dot_x_px=px_12 * 0.7071, target_dot_y_px=px_12 * 0.7071,
                    target_dot_dist_px=px_12, tick_distances_px=LIVE_TICKS,
                )
                ev_moon = dict(moon_guide.update(nat_moon, hud_moon))
                self.assertTrue(moon_guide.state()['locked'])
                self.assertIn('dss:locked', ev_moon)

                # Large 22-probe gas giant: 12 deg does NOT lock yet (threshold 8 deg).
                giant_guide = DssSessionGuide(audio=_FakeAudio(), clock=_FakeClock(10.0))
                hud_giant = SaaHudSnapshot(
                    active=True, target_name='21 Eridani ABCD 2',
                    remaining_probes=3, total_probes=3, efficiency_target=22,
                    planet_side='front', angle_kind='angle', angle_deg=12.0,
                    screen_angle_deg=135.0, target_dot_visible=True,
                    target_dot_x_px=px_12 * 0.7071, target_dot_y_px=px_12 * 0.7071,
                    target_dot_dist_px=px_12, tick_distances_px=LIVE_TICKS,
                )
                ev_giant = dict(giant_guide.update(nat_moon, hud_giant))
                self.assertFalse(giant_guide.state()['locked'])
                self.assertNotIn('dss:locked', ev_giant)

    def test_direction_words_suppress_diagonal_chatter_near_axes_in_both_languages(self) -> None:
        center = ProbePatternTarget('앞면 중앙', 'front center', 0.0, 0.0, 'front')
        for ang in (170.0, 190.0):
            i18n.set_language('ko')
            aim_ko = compute_dss_aim_error(
                SaaHudSnapshot(active=True, angle_kind='miss', target_dot_visible=False, screen_angle_deg=ang),
                center,
            )
            self.assertIn('아래', aim_ko.direction_text)
            self.assertNotIn('오른쪽', aim_ko.direction_text)
            self.assertNotIn('왼쪽', aim_ko.direction_text)

            i18n.set_language('en')
            aim_en = compute_dss_aim_error(
                SaaHudSnapshot(active=True, angle_kind='miss', target_dot_visible=False, screen_angle_deg=ang),
                center,
            )
            self.assertIn('down', aim_en.direction_text)
            self.assertNotIn('right', aim_en.direction_text)
            self.assertNotIn('left', aim_en.direction_text)


if __name__ == '__main__':
    unittest.main()
