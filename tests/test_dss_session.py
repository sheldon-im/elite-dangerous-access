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
from native.hubs.scaleform.hud.saa import SaaHudSnapshot, extrapolate_incidence_deg
from native.hubs.universe.dss_reader import (
    DssNativeSnapshot,
    DssPlanetFrame,
    DssProbeImpact,
    DssRingGeometry,
)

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
        self.entry_pips = 0
        self.pips: list[float] = []
        self.closed = False

    def set_aim(self, pan: float, gain: float, pitch_bend: float) -> None:
        self.aims.append((pan, gain, pitch_bend))

    def silence(self) -> None:
        self.silenced += 1

    def play_lock_chime(self) -> None:
        self.locks += 1

    def play_entry_pip(self) -> None:
        self.entry_pips += 1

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

        # Continuous transition across full 0..180 deg sphere: miss (180 deg) == on-planet 180 deg.
        miss_135 = compute_dss_aim_error(
            SaaHudSnapshot(active=True, angle_kind='miss', target_dot_visible=False, screen_angle_deg=135.0),
            center,
        )
        rad = 135.0 * (3.141592653589793 / 180.0)
        import math
        edge_d = 2658.9
        edge_135 = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='angle', angle_deg=180.0, screen_angle_deg=135.0,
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
        self.assertAlmostEqual(miss_135.gain, edge_135.gain, places=3)

        # Strict monotonic progression from 90 -> 135 -> 180 deg (no outer-half clamp plateau).
        p90 = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='angle', angle_deg=90.0, screen_angle_deg=135.0,
                target_dot_visible=True,
                target_dot_x_px=math.sin(rad) * 1575.6,
                target_dot_y_px=-math.cos(rad) * 1575.6,
                target_dot_dist_px=1575.6,
                tick_distances_px=LIVE_TICKS,
            ),
            center,
        )
        p135 = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='angle', angle_deg=135.0, screen_angle_deg=135.0,
                target_dot_visible=True,
                target_dot_x_px=math.sin(rad) * 2107.35,
                target_dot_y_px=-math.cos(rad) * 2107.35,
                target_dot_dist_px=2107.35,
                tick_distances_px=LIVE_TICKS,
            ),
            center,
        )
        self.assertLess(p90.pan, p135.pan)
        self.assertLess(p135.pan, edge_135.pan)
        self.assertGreater(p90.pitch_bend, p135.pitch_bend)
        self.assertGreater(p135.pitch_bend, edge_135.pitch_bend)
        self.assertLess(p90.gain, p135.gain)
        self.assertLess(p135.gain, edge_135.gain)

    def test_adaptive_lock_thresholds_by_efficiency_target_in_both_languages(self) -> None:
        small_moon_ticks = (
            (30.0, 45.0),
            (60.0, 70.0),
            (90.0, 95.0),
            (120.0, 120.0),
            (150.0, 145.0),
            (180.0, 170.0),
        )
        e1_enter, _ = lock_thresholds_for_efficiency(1)
        e2_enter, _ = lock_thresholds_for_efficiency(2)
        e7_enter, _ = lock_thresholds_for_efficiency(7)
        e22_enter, _ = lock_thresholds_for_efficiency(22)
        self.assertEqual(e1_enter, 75.0)
        self.assertGreater(e2_enter, e7_enter)
        self.assertGreater(e7_enter, e22_enter)

        # Screen-size widening: eff=2 tightens to 25.2 deg on LIVE_TICKS and widens to 45.0 deg on SMALL_MOON_TICKS.
        e2_live, _ = lock_thresholds_for_efficiency(2, ticks=LIVE_TICKS, target_incidence_deg=0.0)
        e2_small, _ = lock_thresholds_for_efficiency(2, ticks=small_moon_ticks, target_incidence_deg=0.0)
        self.assertAlmostEqual(e2_live, 25.2, places=2)
        self.assertAlmostEqual(e2_small, 45.0, places=2)

        # Off-center target_incidence_deg respects safe_max (0.55 * alpha, capped at 45 deg).
        e7_off, _ = lock_thresholds_for_efficiency(7, ticks=small_moon_ticks, target_incidence_deg=75.0)
        e22_off, _ = lock_thresholds_for_efficiency(22, ticks=small_moon_ticks, target_incidence_deg=75.0)
        self.assertLessEqual(e7_off, 24.5)
        self.assertLessEqual(e22_off, 13.6)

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

                # Large 22-probe gas giant: 12 deg does NOT lock yet (threshold 7.5 deg).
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

    def test_out_of_range_miss_silences_reminds_and_prefixes_readout(self) -> None:
        nat = DssNativeSnapshot(target_body_id=5, remaining_probes=3, total_probes=3, planet_side=0)
        for lang, oor_word in (('ko', '사거리 밖'), ('en', 'Out of range')):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(100.0)
                guide = DssSessionGuide(audio=audio, clock=clock)
                hud_oor_miss = SaaHudSnapshot(
                    active=True, target_name='21 Eridani ABCD 2 a',
                    remaining_probes=3, total_probes=3, efficiency_target=2,
                    status_kind='out_of_range', angle_kind='miss',
                    target_dot_visible=False, screen_angle_deg=180.0,
                )
                ev0 = dict(guide.update(nat, hud_oor_miss))
                self.assertIn('dss:status', ev0)
                self.assertNotIn('dss:aim', ev0)
                self.assertFalse(audio.aims)
                self.assertGreater(audio.silenced, 0)
                self.assertIn(oor_word, guide.format_aim_readout())

                # Before 6.0 s: no bare miss spam and no duplicate status reminder.
                clock.now += 3.0
                ev1 = dict(guide.update(nat, hud_oor_miss))
                self.assertNotIn('dss:aim', ev1)
                self.assertNotIn('dss:status', ev1)

                # At 6.0 s: reminds out_of_range cleanly.
                clock.now += 3.0
                ev2 = dict(guide.update(nat, hud_oor_miss))
                self.assertIn('dss:status', ev2)
                self.assertIn(oor_word, ev2['dss:status'])
                self.assertNotIn('dss:aim', ev2)

    def test_direction_flip_and_miss_entry_pip_in_both_languages(self) -> None:
        nat = DssNativeSnapshot(target_body_id=6, remaining_probes=3, total_probes=3, planet_side=0)
        for lang, down_word, up_word in (('ko', '아래', '위'), ('en', 'down', 'up')):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(50.0)
                guide = DssSessionGuide(audio=audio, clock=clock)

                # Enter with miss pointing DOWN.
                hud_miss_down = SaaHudSnapshot(
                    active=True, target_name='Moon X', remaining_probes=3, total_probes=3,
                    efficiency_target=2, angle_kind='miss', target_dot_visible=False,
                    screen_angle_deg=180.0, tick_distances_px=LIVE_TICKS,
                )
                ev0 = dict(guide.update(nat, hud_miss_down))
                self.assertIn(down_word, ev0['dss:aim'])

                # Same direction after 0.4 s stays suppressed (must wait 2.0 s).
                clock.now += 0.4
                self.assertNotIn('dss:aim', dict(guide.update(nat, hud_miss_down)))

                # Flip DOWN -> UP after 0.4 s speaks immediately.
                hud_miss_up = SaaHudSnapshot(
                    active=True, target_name='Moon X', remaining_probes=3, total_probes=3,
                    efficiency_target=2, angle_kind='miss', target_dot_visible=False,
                    screen_angle_deg=0.0, tick_distances_px=LIVE_TICKS,
                )
                ev_flip = dict(guide.update(nat, hud_miss_up))
                self.assertIn('dss:aim', ev_flip)
                self.assertIn(up_word, ev_flip['dss:aim'])

                # Miss -> on-planet transition plays entry pip and speaks after 0.4 s.
                clock.now += 0.4
                px_40 = 817.4 + (1215.65 - 817.4) * (10.0 / 30.0)
                hud_on_planet = SaaHudSnapshot(
                    active=True, target_name='Moon X', remaining_probes=3, total_probes=3,
                    efficiency_target=2, angle_kind='angle', angle_deg=40.0,
                    screen_angle_deg=0.0, target_dot_visible=True,
                    target_dot_x_px=0.0, target_dot_y_px=-px_40,
                    target_dot_dist_px=px_40, tick_distances_px=LIVE_TICKS,
                )
                ev_enter = dict(guide.update(nat, hud_on_planet))
                self.assertEqual(audio.entry_pips, 1)
                self.assertIn('dss:aim', ev_enter)
                self.assertIn(up_word, ev_enter['dss:aim'])

    def test_narrow_target_hint_once_and_state_exposes_adaptive_fields(self) -> None:
        small_moon_ticks = (
            (30.0, 45.0),
            (60.0, 70.0),
            (90.0, 95.0),
            (120.0, 120.0),
            (150.0, 145.0),
            (180.0, 170.0),
        )
        nat = DssNativeSnapshot(target_body_id=8, remaining_probes=3, total_probes=3, planet_side=0)
        for lang, hint_substr in (('ko', '조준 범위가 좁습니다'), ('en', 'Target appears small')):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(10.0)
                guide = DssSessionGuide(audio=audio, clock=clock)
                hud_small = SaaHudSnapshot(
                    active=True, target_name='Tiny Moon', remaining_probes=3, total_probes=3,
                    efficiency_target=2, angle_kind='angle', angle_deg=50.0,
                    screen_angle_deg=0.0, target_dot_visible=True,
                    target_dot_x_px=0.0, target_dot_y_px=-61.67,
                    target_dot_dist_px=61.67, tick_distances_px=small_moon_ticks,
                )
                ev0 = dict(guide.update(nat, hud_small))
                self.assertIn('dss:hint', ev0)
                self.assertIn(hint_substr, ev0['dss:hint'])
                st = guide.state()
                self.assertAlmostEqual(st['apparent_radius_px'], 95.0, places=2)
                self.assertAlmostEqual(st['lock_enter_deg'], 45.0, places=2)

                # Actual probe footprint (frac_area -> 27.75 deg half-angle) expands compressed outer lock thresholds.
                from elite_access.dss_aim import lock_thresholds_for_efficiency
                compressed_ticks = (
                    (30.0, 153.6), (60.0, 246.15), (90.0, 322.8),
                    (120.0, 390.05), (150.0, 450.85), (180.0, 506.75),
                )
                enter_deg, exit_deg = lock_thresholds_for_efficiency(
                    22,
                    ticks=compressed_ticks,
                    target_incidence_deg=135.0,
                    cap_half_angle_deg=27.75,
                )
                self.assertAlmostEqual(enter_deg, 15.26, places=2)
                self.assertAlmostEqual(exit_deg, 20.6, places=2)

                # Hint fires only once per body.
                clock.now += 0.5
                ev1 = dict(guide.update(nat, hud_small))
                self.assertNotIn('dss:hint', ev1)

    def test_multi_ring_pattern_and_antipode_shortest_radial_steering(self) -> None:
        for n in (1, 2, 3, 4, 5, 6, 7, 8, 10, 14, 22, 26):
            pat = build_probe_pattern(n)
            self.assertEqual(len(pat), n)

        pat2 = build_probe_pattern(2)
        self.assertEqual(pat2[0].incidence_deg, 0.0)
        self.assertEqual(pat2[1].incidence_deg, 180.0)
        self.assertEqual(pat2[1].side, 'back')

        pat22 = build_probe_pattern(22)
        inc_set = {t.incidence_deg for t in pat22}
        self.assertEqual(inc_set, {0.0, 50.0, 90.0, 135.0, 180.0})
        for lang in ('ko', 'en'):
            i18n.set_language(lang)
            labels = [t.label for t in pat22]
            self.assertEqual(len(set(labels)), 22, f'duplicate labels for {lang}: {labels}')

        # Antipode (back center, 180 deg) locks at tick180 from ANY radial direction.
        back_center = pat2[1]
        hud_back_bottom = SaaHudSnapshot(
            active=True, angle_kind='angle', angle_deg=180.0, screen_angle_deg=0.0,
            target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=-2658.9,
            target_dot_dist_px=2658.9, tick_distances_px=LIVE_TICKS,
        )
        aim_lock = compute_dss_aim_error(hud_back_bottom, back_center)
        self.assertIsNotNone(aim_lock)
        self.assertAlmostEqual(aim_lock.off_axis_deg, 0.0, places=2)
        self.assertTrue(aim_lock.locked)

        # From 120 deg at bottom (planet center is UP), back center steers straight DOWN (60 deg).
        hud_120_bottom = SaaHudSnapshot(
            active=True, angle_kind='angle', angle_deg=120.0, screen_angle_deg=0.0,
            target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=-1928.15,
            target_dot_dist_px=1928.15, tick_distances_px=LIVE_TICKS,
        )
        aim_radial = compute_dss_aim_error(hud_120_bottom, back_center)
        self.assertIsNotNone(aim_radial)
        self.assertFalse(aim_radial.locked)
        self.assertLess(aim_radial.err_up_px, 0.0)
        self.assertAlmostEqual(aim_radial.off_axis_deg, 60.0, places=1)

    def test_ring_occluded_target_auto_skips_and_guards_all_blocked_in_both_languages(self) -> None:
        import math

        nat = DssNativeSnapshot(target_body_id=11, remaining_probes=3, total_probes=3, planet_side=0, is_ring=True)
        for lang, skip_word, orbit_word in (('ko', '건너뜀', '궤도'), ('en', 'skipping', 'orbital')):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(100.0)
                guide = DssSessionGuide(audio=audio, clock=clock)
                # Enter on 22-probe ringed planet, move to target 1 (top 50 deg).
                hud_entry = SaaHudSnapshot(
                    active=True, target_name='21 Eridani ABCD 2', remaining_probes=3, total_probes=3,
                    efficiency_target=22, planet_side='front', angle_kind='angle', angle_deg=0.0,
                    target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
                    target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
                )
                guide.update(nat, hud_entry)
                guide.cycle_next_target()
                tgt1 = guide.current_target
                self.assertEqual(tgt1.incidence_deg, 50.0)
                # Place crosshair ~2 deg from top 50 deg (inside lock_enter_deg) while angle_kind='ring'.
                px_48 = 817.4 + (1215.65 - 817.4) * (18.0 / 30.0)
                hud_ring_on_tgt = SaaHudSnapshot(
                    active=True, target_name='21 Eridani ABCD 2', remaining_probes=3, total_probes=3,
                    efficiency_target=22, planet_side='front', angle_kind='ring', screen_angle_deg=180.0,
                    target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=px_48,
                    target_dot_dist_px=px_48, tick_distances_px=LIVE_TICKS,
                )
                ev0 = dict(guide.update(nat, hud_ring_on_tgt))
                self.assertNotIn('dss:skip', ev0)
                self.assertNotIn('dss:aim', ev0)
                self.assertEqual(guide.state()['pattern_idx'], 1)

                # Brief crossing (< 0.45 s) does not skip and suppresses chatter.
                clock.now += 0.30
                ev_dwell = dict(guide.update(nat, hud_ring_on_tgt))
                self.assertNotIn('dss:skip', ev_dwell)
                self.assertNotIn('dss:aim', ev_dwell)
                self.assertEqual(guide.state()['pattern_idx'], 1)

                # Sustained occlusion (>= 0.45 s) skips cleanly to target 2.
                clock.now += 0.20
                ev_skip = dict(guide.update(nat, hud_ring_on_tgt))
                self.assertIn('dss:skip', ev_skip)
                self.assertIn(skip_word, ev_skip['dss:skip'])
                self.assertEqual(guide.state()['pattern_idx'], 2)
                self.assertEqual(guide.state()['ring_skipped_count'], 1)

                # All targets blocked on a 2-probe body emits orbital hint once per 6.0 s.
                g2 = DssSessionGuide(audio=_FakeAudio(), clock=_FakeClock(10.0))
                g2_clock_ref = g2._clock
                c2 = _FakeClock(10.0)
                g2._clock = c2
                hud2_center_ring = SaaHudSnapshot(
                    active=True, target_name='Small Ringed Moon', remaining_probes=3, total_probes=3,
                    efficiency_target=2, planet_side='front', angle_kind='ring',
                    target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
                    target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
                )
                g2.update(nat, hud2_center_ring)
                c2.now += 0.50
                ev_skip0 = dict(g2.update(nat, hud2_center_ring))
                self.assertIn('dss:skip', ev_skip0)
                self.assertEqual(g2.state()['pattern_idx'], 1)
                # Force target 1 occluded at 180 deg as well.
                hud2_back_ring = SaaHudSnapshot(
                    active=True, target_name='Small Ringed Moon', remaining_probes=3, total_probes=3,
                    efficiency_target=2, planet_side='front', angle_kind='ring', screen_angle_deg=0.0,
                    target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=-2658.9,
                    target_dot_dist_px=2658.9, tick_distances_px=LIVE_TICKS,
                )
                g2.update(nat, hud2_back_ring)
                c2.now += 0.50
                ev_all = dict(g2.update(nat, hud2_back_ring))
                self.assertIn('dss:skip', ev_all)
                self.assertIn(orbit_word, ev_all['dss:skip'])
                c2.now += 2.0
                self.assertNotIn('dss:skip', dict(g2.update(nat, hud2_back_ring)))
                c2.now += 4.5
                self.assertIn('dss:skip', dict(g2.update(nat, hud2_back_ring)))
                self.assertTrue(math.isfinite(g2.state()['pattern_idx']))
                del g2_clock_ref

    def test_body_progress_retained_across_reset_and_cleared_on_complete_in_both_languages(self) -> None:
        nat = DssNativeSnapshot(target_body_id=21, remaining_probes=3, total_probes=3, planet_side=0)
        nat_other = DssNativeSnapshot(target_body_id=99, remaining_probes=3, total_probes=3, planet_side=0)
        for lang, cov_word, tgt_word in (('ko', '27퍼센트', '현재 목표'), ('en', '27 percent', 'current target')):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                audio = _FakeAudio()
                clock = _FakeClock(10.0)
                guide = DssSessionGuide(audio=audio, clock=clock)

                hud_start = SaaHudSnapshot(
                    active=True, target_name='21 Eridani ABCD 2', remaining_probes=3, total_probes=3,
                    efficiency_target=22, coverage_pct=0, planet_side='front', angle_kind='angle',
                    angle_deg=0.0, target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
                    target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
                )
                guide.update(nat, hud_start)
                for _ in range(4):
                    guide.cycle_next_target()
                self.assertEqual(guide.state()['pattern_idx'], 4)
                expected_label = guide.current_target.label

                # Cross 25% milestone once.
                hud_27 = SaaHudSnapshot(
                    active=True, target_name='21 Eridani ABCD 2', remaining_probes=3, total_probes=3,
                    efficiency_target=22, coverage_pct=27, planet_side='front', angle_kind='angle',
                    angle_deg=0.0, target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
                    target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
                )
                ev_cov = dict(guide.update(nat, hud_27))
                self.assertIn('dss:coverage', ev_cov)

                # Simulate closing and reopening DSS on the same body.
                guide.reset()
                ev_re = dict(guide.update(nat, hud_27))
                self.assertEqual(guide.state()['pattern_idx'], 4)
                self.assertEqual(guide.state()['ring_skipped_count'], 0)
                self.assertNotIn('dss:coverage', ev_re)
                self.assertIn(cov_word, ev_re['dss:enter'])
                self.assertIn(tgt_word, ev_re['dss:enter'])
                self.assertIn(expected_label, ev_re['dss:enter'])

                # Different body starts fresh at pattern_idx=0.
                hud_other = SaaHudSnapshot(
                    active=True, target_name='Other Moon', remaining_probes=3, total_probes=3,
                    efficiency_target=7, coverage_pct=0, planet_side='front',
                )
                guide.update(nat_other, hud_other)
                self.assertEqual(guide.state()['pattern_idx'], 0)

                # Completing saved body clears its saved progress.
                guide.on_saa_scan_complete('21 Eridani ABCD 2', 18, 22)
                guide.reset()
                guide.update(nat, hud_start)
                self.assertEqual(guide.state()['pattern_idx'], 0)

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

    def test_outer_ring_extrapolation_does_not_freeze_past_tick180(self) -> None:
        ticks = ((30.0, 150.0), (60.0, 240.0), (90.0, 315.0), (120.0, 380.0), (150.0, 440.0), (180.0, 490.0))
        self.assertGreater(extrapolate_incidence_deg(580.0, ticks), 180.0)
        tgt = ProbePatternTarget('뒷면 오른쪽 위 135도', 'back upper right 135 degrees', 45.0, 135.0, 'back')
        aim_far = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='ring', target_dot_visible=True,
                target_dot_x_px=-420.0, target_dot_y_px=420.0, target_dot_dist_px=593.97,
                screen_angle_deg=225.0, tick_distances_px=ticks,
            ),
            tgt, prefer_planet=True,
        )
        aim_closer = compute_dss_aim_error(
            SaaHudSnapshot(
                active=True, angle_kind='ring', target_dot_visible=True,
                target_dot_x_px=-370.0, target_dot_y_px=370.0, target_dot_dist_px=523.26,
                screen_angle_deg=225.0, tick_distances_px=ticks,
            ),
            tgt, prefer_planet=True,
        )
        self.assertGreater(aim_far.off_axis_deg, aim_closer.off_axis_deg)
        self.assertGreater(aim_far.off_axis_deg, 45.0)
        # Past tick180 over a ring: speech omits bogus >180 deg numbers while inside tick180 keeps degrees.
        for lang, outside_prefix, deg_tok in (
            ('ko', '고리 위, ', '도'),
            ('en', 'Over ring, steer ', 'degrees'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                aim_out = compute_dss_aim_error(
                    SaaHudSnapshot(
                        active=True, angle_kind='ring', target_dot_visible=True,
                        target_dot_x_px=-420.0, target_dot_y_px=420.0, target_dot_dist_px=593.97,
                        screen_angle_deg=225.0, tick_distances_px=ticks,
                    ),
                    tgt, prefer_planet=True,
                )
                self.assertTrue(aim_out.direction_text.startswith(outside_prefix))
                self.assertNotIn(deg_tok, aim_out.direction_text)
                if lang == 'ko':
                    self.assertTrue(aim_out.direction_text.endswith('방향'))
                aim_in = compute_dss_aim_error(
                    SaaHudSnapshot(
                        active=True, angle_kind='ring', target_dot_visible=True,
                        target_dot_x_px=-200.0, target_dot_y_px=200.0, target_dot_dist_px=282.84,
                        screen_angle_deg=225.0, tick_distances_px=ticks,
                    ),
                    tgt, prefer_planet=True,
                )
                self.assertIn(deg_tok, aim_in.direction_text)
                # Transient angle_kind='none' past tick180 also omits bogus >180 deg values.
                aim_none_out = compute_dss_aim_error(
                    SaaHudSnapshot(
                        active=True, angle_kind='none', target_dot_visible=True,
                        target_dot_x_px=-420.0, target_dot_y_px=420.0, target_dot_dist_px=593.97,
                        screen_angle_deg=225.0, tick_distances_px=ticks,
                    ),
                    tgt, prefer_planet=True,
                )
                self.assertNotIn(deg_tok, aim_none_out.direction_text)
                self.assertIn('방향' if lang == 'ko' else 'steer ', aim_none_out.direction_text)

    def test_double_launch_dedup_and_rapid_consecutive_shots(self) -> None:
        clock = _FakeClock(10.0)
        audio = _FakeAudio()
        guide = DssSessionGuide(audio=audio, clock=clock)
        nat0 = DssNativeSnapshot(active=True, target_body_id=101, remaining_probes=3, total_probes=3, active_probes_count=0)
        hud0 = SaaHudSnapshot(
            active=True, target_name='Test Planet', remaining_probes=3, total_probes=3,
            efficiency_target=7, angle_kind='angle', angle_deg=0.0,
            target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0, target_dot_dist_px=0.0,
            tick_distances_px=LIVE_TICKS,
        )
        guide.update(nat0, hud0)
        # Frame N: remaining drops 3 -> 2 while active_probes_count is still 0
        clock.now = 11.0
        nat1 = DssNativeSnapshot(active=True, target_body_id=101, remaining_probes=2, total_probes=3, active_probes_count=0)
        hud1 = SaaHudSnapshot(
            active=True, target_name='Test Planet', remaining_probes=2, total_probes=3,
            efficiency_target=7, angle_kind='angle', angle_deg=0.0,
            target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0, target_dot_dist_px=0.0,
            tick_distances_px=LIVE_TICKS,
        )
        ev1 = dict(guide.update(nat1, hud1))
        self.assertIn('dss:launch', ev1)
        self.assertEqual(guide.state()['pattern_idx'], 1)
        # Frame N+1 (+30ms): active_probes_count increments 0 -> 1 -> must NOT double-advance!
        clock.now = 11.03
        nat2 = DssNativeSnapshot(active=True, target_body_id=101, remaining_probes=2, total_probes=3, active_probes_count=1)
        ev2 = dict(guide.update(nat2, hud1))
        self.assertNotIn('dss:launch', ev2)
        self.assertEqual(guide.state()['pattern_idx'], 1)
        # Rapid real second shot: remaining drops 2 -> 1 immediately -> MUST advance!
        clock.now = 11.15
        nat3 = DssNativeSnapshot(active=True, target_body_id=101, remaining_probes=1, total_probes=3, active_probes_count=1)
        hud3 = SaaHudSnapshot(
            active=True, target_name='Test Planet', remaining_probes=1, total_probes=3,
            efficiency_target=7, angle_kind='angle', angle_deg=0.0,
            target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0, target_dot_dist_px=0.0,
            tick_distances_px=LIVE_TICKS,
        )
        ev3 = dict(guide.update(nat3, hud3))
        self.assertIn('dss:launch', ev3)
        self.assertEqual(guide.state()['pattern_idx'], 2)

    def test_post_lock_ring_grace_prevents_premature_skip(self) -> None:
        clock = _FakeClock(20.0)
        audio = _FakeAudio()
        guide = DssSessionGuide(audio=audio, clock=clock)
        nat = DssNativeSnapshot(active=True, target_body_id=102, remaining_probes=3, total_probes=3)
        hud_lock = SaaHudSnapshot(
            active=True, target_name='Ringed World', remaining_probes=3, total_probes=3,
            efficiency_target=7, angle_kind='angle', angle_deg=0.0,
            target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0, target_dot_dist_px=0.0,
            tick_distances_px=LIVE_TICKS,
        )
        guide.update(nat, hud_lock)
        self.assertTrue(guide.state()['locked'])
        # Slight nudge onto ring edge 0.50s after lock -> MUST NOT skip inside 0.85s grace!
        clock.now = 20.50
        hud_ring = SaaHudSnapshot(
            active=True, target_name='Ringed World', remaining_probes=3, total_probes=3,
            efficiency_target=7, angle_kind='ring',
            target_dot_visible=True, target_dot_x_px=120.0, target_dot_y_px=0.0, target_dot_dist_px=120.0,
            tick_distances_px=LIVE_TICKS,
        )
        ev_grace = dict(guide.update(nat, hud_ring))
        self.assertNotIn('dss:skip', ev_grace)
        self.assertEqual(guide.state()['pattern_idx'], 0)
        # Held on ring past grace + dwell (20.85 + 0.55 = 21.40) -> skips cleanly.
        clock.now = 20.90
        guide.update(nat, hud_ring)
        clock.now = 21.50
        ev_skip = dict(guide.update(nat, hud_ring))
        self.assertIn('dss:skip', ev_skip)

    def test_stationary_ring_speech_throttled_and_surface_audio_switched(self) -> None:
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                clock = _FakeClock(30.0)
                surfaces: list[str] = []

                class _SurfaceAudio(_FakeAudio):
                    def set_surface(self, mode: str) -> None:
                        surfaces.append(mode)

                guide = DssSessionGuide(audio=_SurfaceAudio(), clock=clock)
                nat = DssNativeSnapshot(active=True, target_body_id=103, remaining_probes=3, total_probes=3, is_ring=True)
                hud_ring = SaaHudSnapshot(
                    active=True, target_name='Ringed World', remaining_probes=3, total_probes=3,
                    efficiency_target=7, angle_kind='ring',
                    target_dot_visible=True, target_dot_x_px=600.0, target_dot_y_px=0.0, target_dot_dist_px=600.0,
                    tick_distances_px=LIVE_TICKS,
                )
                ev0 = dict(guide.update(nat, hud_ring))
                self.assertIn('dss:aim', ev0)
                self.assertIn('ring', surfaces)
                # Same stationary ring position 2.0s later -> suppressed!
                clock.now = 32.0
                ev1 = dict(guide.update(nat, hud_ring))
                self.assertNotIn('dss:aim', ev1)
                # Stationary reminder after 6.0s -> allowed.
                clock.now = 36.1
                ev2 = dict(guide.update(nat, hud_ring))
                self.assertIn('dss:aim', ev2)

    def test_dynamic_3d_coverage_reposition_and_mapped_readout_ko_and_en(self) -> None:
        ident = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
        r_m = 77_058_530.4
        frame = DssPlanetFrame(
            radius_m=r_m, distance_m=r_m * 8.14,
            planet_dir_world=(0.0, 0.0, 1.0), planet_axes_world=ident,
            rings=(DssRingGeometry(1, r_m * 1.6, r_m * 4.17, (-0.94, 0.0, 0.34), is_mapped=True),),
        )
        # Single front impact for readout mapped/unmapped check
        nat_open = DssNativeSnapshot(
            active=True, target_body_id=201, remaining_probes=3, total_probes=3,
            native_coverage=0.68273,
            probe_impacts=(DssProbeImpact((0.0, 0.0, -1.0), 0.057507, 10.0),),
            camera_axes=ident, ship_axes=ident,
            planet_frame=DssPlanetFrame(
                radius_m=r_m, distance_m=r_m * 8.14,
                planet_dir_world=(0.0, 0.0, 1.0), planet_axes_world=ident,
                rings=(DssRingGeometry(1, r_m * 1.6, r_m * 1.9, (0.0, 1.0, 0.0), is_mapped=True),),
            ),
        )
        hud = SaaHudSnapshot(
            active=True, target_name='21 Eridani ABCD 2', remaining_probes=3, total_probes=3,
            efficiency_target=22, coverage_pct=68, angle_kind='angle', angle_deg=0.0,
            target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0, target_dot_dist_px=0.0,
            tick_distances_px=LIVE_TICKS,
        )
        for lang, mapped_tok in (('ko', '이미 스캔된 구역'), ('en', 'already mapped')):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                guide = DssSessionGuide(audio=_FakeAudio(), clock=_FakeClock(50.0))
                guide.update(nat_open, hud)
                st = guide.state()
                self.assertTrue(st['dynamic_coverage_active'])
                self.assertEqual(st['mapped_rings_count'], 1)
                self.assertEqual(st['crosshair_surface'], 'mapped')
                self.assertIn(mapped_tok, guide.format_aim_readout())

        # Cover all non-occluded points on shallow ring frame -> proactive dss:reposition
        from elite_access.dss_coverage import screen_polar_to_world
        imps = tuple(
            DssProbeImpact(screen_polar_to_world(inc, ang, frame.planet_dir_world, ident), 0.095, 10.0)
            for inc, ang in (
                (0.0, 0.0), (50.0, 30.0), (50.0, 90.0), (50.0, 150.0),
                (90.0, 0.0), (90.0, 60.0), (90.0, 120.0), (90.0, 180.0),
                (130.0, 30.0), (130.0, 90.0), (130.0, 150.0), (180.0, 0.0),
                (60.0, 0.0), (60.0, 180.0), (120.0, 0.0), (120.0, 180.0),
                (40.0, 330.0), (40.0, 210.0), (140.0, 330.0), (140.0, 210.0),
            )
        )
        nat_blk = DssNativeSnapshot(
            active=True, target_body_id=202, remaining_probes=3, total_probes=3,
            native_coverage=0.68273, probe_impacts=imps,
            camera_axes=ident, ship_axes=ident, planet_frame=frame,
        )
        for lang, word in (('ko', '고리에 가려져'), ('en', 'behind the rings')):
            with self.subTest(reposition=lang):
                i18n.set_language(lang)
                guide = DssSessionGuide(audio=_FakeAudio(), clock=_FakeClock(60.0))
                ev = dict(guide.update(nat_blk, hud))
                self.assertIn('dss:reposition', ev)
                self.assertIn(word, ev['dss:reposition'])
                self.assertIn(word, guide.format_aim_readout())

    def test_live_21_eridani_focal_cache_triggers_reposition_ko_and_en(self) -> None:
        from elite_access.dss_coverage import _FIB_SPHERE_400, is_world_point_ring_occluded, screen_polar_to_world
        import math

        ident = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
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
            planet_axes_world=ident,
            rings=(
                DssRingGeometry(1, 122_935_038.8, 147_198_826.1, (0.0, 0.99998, -0.00631), is_mapped=True),
                DssRingGeometry(2, 147_298_824.8, 321_134_775.9, (0.0, 0.99998, -0.00631), is_mapped=True),
            ),
        )
        live_ticks = ((30.0, 153.6), (60.0, 246.15), (90.0, 322.8), (120.0, 390.05), (150.0, 450.85), (180.0, 506.75))
        sliver = screen_polar_to_world(104.0, 141.5, phat, cam_axes)
        cos_sliver = math.cos(math.radians(8.0))
        imps = tuple(
            DssProbeImpact(pt, 0.005, 10.0)
            for pt in _FIB_SPHERE_400
            if not is_world_point_ring_occluded(pt, frame, ticks=live_ticks, hud_focal_px=1049.13)
            and sum(pt[i] * sliver[i] for i in range(3)) < cos_sliver
        )
        nat = DssNativeSnapshot(
            active=True, target_body_id=396316851128177346, remaining_probes=3, total_probes=3,
            native_coverage=0.7059, probe_impacts=imps,
            camera_axes=cam_axes, ship_axes=ship_axes, planet_frame=frame,
        )
        hud = SaaHudSnapshot(
            active=True, target_name='21 Eridani ABCD 2', remaining_probes=3, total_probes=3,
            efficiency_target=22, coverage_pct=70, angle_kind='none',
            target_dot_visible=True, target_dot_x_px=-180.6, target_dot_y_px=-336.65,
            target_dot_dist_px=382.03, tick_distances_px=live_ticks,
        )
        for lang, word, dir_word in (('ko', '고리에 가려져', '왼쪽'), ('en', 'behind the rings', 'left')):
            with self.subTest(live_21_eridani=lang):
                i18n.set_language(lang)
                guide = DssSessionGuide(audio=_FakeAudio(), clock=_FakeClock(100.0))
                ev = dict(guide.update(nat, hud))
                self.assertIsNotNone(guide._hud_focal_px)
                self.assertAlmostEqual(guide._hud_focal_px, 1049.1, delta=5.0)
                self.assertIn('dss:reposition', ev)
                self.assertIn(word, ev['dss:reposition'])
                self.assertIn(dir_word, ev['dss:reposition'])
                self.assertTrue(guide.state()['all_remaining_ring_blocked'])

    def test_reposition_ship_guidance_wording_and_cooldown_survives_flicker(self) -> None:
        ident = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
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
        frame_blocked = DssPlanetFrame(
            radius_m=77_058_530.4,
            distance_m=581_675_636.9,
            planet_dir_world=phat,
            planet_axes_world=ident,
            rings=(
                DssRingGeometry(1, 122_935_038.8, 147_198_826.1, (0.0, 0.99998, -0.00631), is_mapped=True),
                DssRingGeometry(2, 147_298_824.8, 321_134_775.9, (0.0, 0.99998, -0.00631), is_mapped=True),
            ),
        )
        frame_open = DssPlanetFrame(
            radius_m=77_058_530.4,
            distance_m=581_675_636.9,
            planet_dir_world=phat,
            planet_axes_world=ident,
            rings=(),
        )
        from elite_access.dss_coverage import _FIB_SPHERE_400, is_world_point_ring_occluded, screen_polar_to_world
        import math

        live_ticks = ((30.0, 153.6), (60.0, 246.15), (90.0, 322.8), (120.0, 390.05), (150.0, 450.85), (180.0, 506.75))
        sliver = screen_polar_to_world(104.0, 141.5, phat, cam_axes)
        cos_sliver = math.cos(math.radians(8.0))
        imps = tuple(
            DssProbeImpact(pt, 0.005, 10.0)
            for pt in _FIB_SPHERE_400
            if not is_world_point_ring_occluded(pt, frame_blocked, ticks=live_ticks, hud_focal_px=1049.13)
            and sum(pt[i] * sliver[i] for i in range(3)) < cos_sliver
        )
        nat_blocked = DssNativeSnapshot(
            active=True, target_body_id=396316851128177346, remaining_probes=3, total_probes=3,
            native_coverage=0.7059, probe_impacts=imps,
            camera_axes=cam_axes, ship_axes=ship_axes, planet_frame=frame_blocked,
        )
        nat_open = DssNativeSnapshot(
            active=True, target_body_id=396316851128177346, remaining_probes=3, total_probes=3,
            native_coverage=0.7059, probe_impacts=imps,
            camera_axes=cam_axes, ship_axes=ship_axes, planet_frame=frame_open,
        )
        hud_with_ticks = SaaHudSnapshot(
            active=True, target_name='21 Eridani ABCD 2', remaining_probes=3, total_probes=3,
            efficiency_target=22, coverage_pct=70, angle_kind='none',
            target_dot_visible=True, target_dot_x_px=-180.6, target_dot_y_px=-336.65,
            target_dot_dist_px=382.03, tick_distances_px=live_ticks,
        )
        hud_miss_noticks = SaaHudSnapshot(
            active=True, target_name='21 Eridani ABCD 2', remaining_probes=3, total_probes=3,
            efficiency_target=22, coverage_pct=70, angle_kind='miss',
            target_dot_visible=False, screen_angle_deg=90.0, tick_distances_px=(),
        )
        for lang, ship_phrase, static_phrase in (
            ('ko', '스캐너를 닫고 함선', '스캐너를 닫고 함선'),
            ('en', 'Exit the scanner and fly your ship', 'Exit the scanner'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                clock = _FakeClock(100.0)
                guide = DssSessionGuide(audio=_FakeAudio(), clock=clock)
                ev0 = dict(guide.update(nat_blocked, hud_with_ticks))
                self.assertIn('dss:reposition', ev0)
                self.assertIn(ship_phrase, ev0['dss:reposition'])
                self.assertEqual(guide._last_valid_ticks, live_ticks)

                # Transient MISS frame without ticks preserves _last_valid_ticks.
                clock.now = 100.5
                guide.update(nat_blocked, hud_miss_noticks)
                self.assertEqual(guide._last_valid_ticks, live_ticks)

                # 1-frame open flicker followed by blocked within 8.0 s does NOT re-speak same direction.
                clock.now = 101.0
                guide.update(nat_open, hud_with_ticks)
                clock.now = 101.5
                ev_flicker = dict(guide.update(nat_blocked, hud_with_ticks))
                self.assertNotIn('dss:reposition', ev_flicker)

                # After >= 8.0 s reminder cooldown, speaks again.
                clock.now = 108.1
                ev_remind = dict(guide.update(nat_blocked, hud_with_ticks))
                self.assertIn('dss:reposition', ev_remind)

                # Static-pattern all-blocked fallback also instructs exiting scanner & shifting ship.
                g2_clock = _FakeClock(10.0)
                g2 = DssSessionGuide(audio=_FakeAudio(), clock=g2_clock)
                nat_s = DssNativeSnapshot(target_body_id=50, remaining_probes=3, total_probes=3, planet_side=0, is_ring=True)
                hud_s = SaaHudSnapshot(
                    active=True, target_name='Small Ringed Moon', remaining_probes=3, total_probes=3,
                    efficiency_target=1, planet_side='front', angle_kind='ring',
                    target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
                    target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
                )
                g2.update(nat_s, hud_s)
                g2_clock.now = 10.6
                ev_s = dict(g2.update(nat_s, hud_s))
                self.assertIn('dss:skip', ev_s)
                self.assertIn(static_phrase, ev_s['dss:skip'])

    def test_in_flight_probe_fifo_reconciliation_and_ttl(self) -> None:
        ident = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
        r_m = 77_058_530.4
        frame = DssPlanetFrame(
            radius_m=r_m, distance_m=r_m * 8.14,
            planet_dir_world=(0.0, 0.0, 1.0), planet_axes_world=ident,
            rings=(),
        )
        clock = _FakeClock(10.0)
        guide = DssSessionGuide(audio=_FakeAudio(), clock=clock)
        imp0 = DssProbeImpact((0.0, 0.0, -1.0), 0.05, 20.0)
        imp1 = DssProbeImpact((0.0, 1.0, 0.0), 0.05, 0.2)
        nat_3 = DssNativeSnapshot(
            active=True, target_body_id=301, remaining_probes=3, total_probes=3,
            probe_impacts=(imp0,), camera_axes=ident, ship_axes=ident, planet_frame=frame,
        )
        nat_2 = DssNativeSnapshot(
            active=True, target_body_id=301, remaining_probes=2, total_probes=3,
            probe_impacts=(imp0,), camera_axes=ident, ship_axes=ident, planet_frame=frame,
        )
        hud = SaaHudSnapshot(
            active=True, target_name='Gas Giant', remaining_probes=3, total_probes=3,
            efficiency_target=22, coverage_pct=10, angle_kind='angle', angle_deg=0.0,
            target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
            target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
        )
        hud_2 = SaaHudSnapshot(
            active=True, target_name='Gas Giant', remaining_probes=2, total_probes=3,
            efficiency_target=22, coverage_pct=10, angle_kind='angle', angle_deg=0.0,
            target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=0.0,
            target_dot_dist_px=0.0, tick_distances_px=LIVE_TICKS,
        )
        guide.update(nat_3, hud)
        # Shot A launched at t=10.0 -> 1 in-flight point.
        guide.update(nat_2, hud_2)
        self.assertEqual(len(guide._in_flight_world_pts), 1)
        # Reload and fire Shot B at t=18.0 -> 2 in-flight points.
        clock.now = 18.0
        guide.update(nat_3, hud)
        guide.update(nat_2, hud_2)
        self.assertEqual(len(guide._in_flight_world_pts), 2)
        shot_b_ts = guide._in_flight_world_pts[1][1]
        # Shot A lands at t=21.0 (impact count 1 -> 2, elapsed_s=0.2 < 1.5) -> FIFO pops ONLY Shot A, keeps Shot B!
        clock.now = 21.0
        nat_land = DssNativeSnapshot(
            active=True, target_body_id=301, remaining_probes=2, total_probes=3,
            probe_impacts=(imp0, imp1), camera_axes=ident, ship_axes=ident, planet_frame=frame,
        )
        guide.update(nat_land, hud_2)
        self.assertEqual(len(guide._in_flight_world_pts), 1)
        self.assertEqual(guide._in_flight_world_pts[0][1], shot_b_ts)
        # Past 16.0 s TTL (t=34.1), Shot B expires cleanly.
        clock.now = 34.1
        guide.update(nat_land, hud_2)
        self.assertEqual(len(guide._in_flight_world_pts), 0)

    def test_completion_dedup_and_already_mapped_reentry_in_both_languages(self) -> None:
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.exploration_speech import ExplorationSpeech

        for lang, done_tok, ring_tok in (
            ('ko', '이미 스캔 완료', '고리 대상'),
            ('en', 'already mapped', 'ring target'),
        ):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                # 1. Symmetric dedup: note_dss_completed suppresses Journal SAAScanComplete within 3.0s.
                engine = AccessibilityEngine()
                expl = ExplorationSpeech(engine)
                expl.note_dss_completed('21 Eridani ABCD 2')
                msgs = expl.on_journal(
                    'SAAScanComplete',
                    {'BodyName': '21 Eridani ABCD 2', 'BodyID': 11, 'SystemAddress': 83919573698, 'ProbesUsed': 43, 'EfficiencyTarget': 22},
                    verbosity='normal',
                )
                self.assertEqual(msgs, [])
                self.assertIsNotNone(expl.last_saa_body)

                # 2. Same-session re-entry with hud_snap=None on a completed body announces already mapped (no ring target).
                guide = DssSessionGuide(audio=_FakeAudio(), clock=_FakeClock(10.0))
                nat_unmapped = DssNativeSnapshot(
                    active=True, target_body_id=11, remaining_probes=3, total_probes=3,
                    is_ring=True, native_coverage=0.80, native_mapped=False,
                )
                hud_unmapped = SaaHudSnapshot(
                    active=True, target_name='21 Eridani ABCD 2', remaining_probes=3, total_probes=3,
                    efficiency_target=22, coverage_pct=80,
                )
                guide.update(nat_unmapped, hud_unmapped)
                guide.on_saa_scan_complete('21 Eridani ABCD 2', 43, 22)
                guide.reset()
                nat_reenter = DssNativeSnapshot(
                    active=True, target_body_id=11, remaining_probes=3, total_probes=3, is_ring=True,
                )
                ev_re = dict(guide.update(nat_reenter, None, fallback_body_name='21 Eridani ABCD 2'))
                self.assertIn('dss:enter', ev_re)
                self.assertIn(done_tok, ev_re['dss:enter'].casefold() if lang == 'en' else ev_re['dss:enter'])
                self.assertNotIn(ring_tok, ev_re['dss:enter'].casefold() if lang == 'en' else ev_re['dss:enter'])
                self.assertNotIn('dss:complete', ev_re)

                # 3. Cold-start re-entry: frame 1 lacks HUD & mapped flag; frame 2 receives delayed native_mapped=True.
                cold = DssSessionGuide(audio=_FakeAudio(), clock=_FakeClock(20.0))
                ev_c0 = dict(cold.update(nat_reenter, None, fallback_body_name='21 Eridani ABCD 2'))
                self.assertNotIn(ring_tok, ev_c0['dss:enter'].casefold() if lang == 'en' else ev_c0['dss:enter'])
                nat_mapped = DssNativeSnapshot(
                    active=True, target_body_id=11, remaining_probes=3, total_probes=3,
                    is_ring=True, native_coverage=0.90, native_mapped=True,
                )
                ev_c1 = dict(cold.update(nat_mapped, None, fallback_body_name='21 Eridani ABCD 2'))
                self.assertNotIn('dss:complete', ev_c1)
                self.assertIn('dss:status', ev_c1)
                self.assertIn(done_tok, ev_c1['dss:status'].casefold() if lang == 'en' else ev_c1['dss:status'])

    def test_focal_length_ignores_fast_panning_and_uses_stationary_median(self) -> None:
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
            planet_axes_world=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
            rings=(),
        )
        nat = DssNativeSnapshot(
            active=True, target_body_id=401, remaining_probes=3, total_probes=3,
            camera_axes=cam_axes, ship_axes=cam_axes, planet_frame=frame,
        )
        clock = _FakeClock(10.0)
        guide = DssSessionGuide(audio=_FakeAudio(), clock=clock)

        def _hud(dist_px: float) -> SaaHudSnapshot:
            return SaaHudSnapshot(
                active=True, target_name='21 Eridani ABCD 4', remaining_probes=3, total_probes=3,
                efficiency_target=22, coverage_pct=40, angle_kind='angle',
                target_dot_visible=True, target_dot_x_px=0.0, target_dot_y_px=-dist_px,
                target_dot_dist_px=dist_px, tick_distances_px=LIVE_TICKS,
            )

        # Initial calibration succeeds even on the first frame.
        guide.update(nat, _hud(382.03))
        base_f = guide._hud_focal_px
        self.assertIsNotNone(base_f)
        self.assertAlmostEqual(base_f, 1049.13, delta=0.5)

        # Large fast-panning jumps (|delta| > 10 px) are ignored after calibration.
        guide.update(nat, _hud(520.0))
        self.assertEqual(guide._hud_focal_px, base_f)
        guide.update(nat, _hud(290.0))
        self.assertEqual(guide._hud_focal_px, base_f)

        # Stationary frames (|delta| <= 10 px) accumulate and compute the median.
        from elite_access.dss_coverage import estimate_hud_focal_px
        expected_samples = []
        guide.update(nat, _hud(382.03))  # anchor prev_d (delta > 10 from 290.0 -> ignored)
        for d in (385.0, 383.0, 389.0, 381.0, 384.0):
            guide.update(nat, _hud(d))
            expected_samples.append(estimate_hud_focal_px(cam_axes, phat, d))
        self.assertEqual(len(guide._hud_focal_samples), len(expected_samples))
        expected_med = round(sorted(expected_samples)[len(expected_samples) // 2], 2)
        self.assertEqual(guide._hud_focal_px, expected_med)

        # Another fast-panning spike does not pollute samples or median.
        guide.update(nat, _hud(700.0))
        self.assertEqual(guide._hud_focal_px, expected_med)
        self.assertEqual(len(guide._hud_focal_samples), len(expected_samples))

    def test_mid_session_reposition_requires_dwell_and_suppresses_when_in_flight_finishing(self) -> None:
        from elite_access.dss_coverage import _FIB_SPHERE_400, is_world_point_ring_occluded, screen_polar_to_world
        import math

        ident = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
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
        frame_blocked = DssPlanetFrame(
            radius_m=77_058_530.4,
            distance_m=581_675_636.9,
            planet_dir_world=phat,
            planet_axes_world=ident,
            rings=(
                DssRingGeometry(1, 122_935_038.8, 147_198_826.1, (0.0, 0.99998, -0.00631), is_mapped=True),
                DssRingGeometry(2, 147_298_824.8, 321_134_775.9, (0.0, 0.99998, -0.00631), is_mapped=True),
            ),
        )
        frame_open = DssPlanetFrame(
            radius_m=77_058_530.4,
            distance_m=581_675_636.9,
            planet_dir_world=phat,
            planet_axes_world=ident,
            rings=(),
        )
        live_ticks = ((30.0, 153.6), (60.0, 246.15), (90.0, 322.8), (120.0, 390.05), (150.0, 450.85), (180.0, 506.75))
        sliver = screen_polar_to_world(104.0, 141.5, phat, cam_axes)
        cos_sliver = math.cos(math.radians(8.0))
        imps = tuple(
            DssProbeImpact(pt, 0.005, 10.0)
            for pt in _FIB_SPHERE_400
            if not is_world_point_ring_occluded(pt, frame_blocked, ticks=live_ticks, hud_focal_px=1049.13)
            and sum(pt[i] * sliver[i] for i in range(3)) < cos_sliver
        )
        # Cover almost all points (>= 88%) while leaving a small ring-blocked set for the finishing guard test.
        blocked_pts = [pt for pt in _FIB_SPHERE_400 if is_world_point_ring_occluded(pt, frame_blocked, ticks=live_ticks, hud_focal_px=1049.13)]
        high_cov_imps = tuple(
            DssProbeImpact(pt, 0.005, 10.0)
            for pt in _FIB_SPHERE_400
            if pt not in blocked_pts[:20]
        )
        hud = SaaHudSnapshot(
            active=True, target_name='21 Eridani ABCD 4', remaining_probes=3, total_probes=3,
            efficiency_target=22, coverage_pct=70, angle_kind='none',
            target_dot_visible=True, target_dot_x_px=-180.6, target_dot_y_px=-336.65,
            target_dot_dist_px=382.03, tick_distances_px=live_ticks,
        )
        for lang, dir_tok in (('ko', '왼쪽'), ('en', 'left')):
            with self.subTest(lang=lang):
                i18n.set_language(lang)
                clock = _FakeClock(10.0)
                guide = DssSessionGuide(audio=_FakeAudio(), clock=clock)
                nat_open = DssNativeSnapshot(
                    active=True, target_body_id=501, remaining_probes=3, total_probes=3,
                    native_coverage=0.70, probe_impacts=imps,
                    camera_axes=cam_axes, ship_axes=ship_axes, planet_frame=frame_open,
                )
                nat_blocked = DssNativeSnapshot(
                    active=True, target_body_id=501, remaining_probes=3, total_probes=3,
                    native_coverage=0.70, probe_impacts=imps,
                    camera_axes=cam_axes, ship_axes=ship_axes, planet_frame=frame_blocked,
                )
                guide.update(nat_open, hud)
                self.assertFalse(guide.state()['all_remaining_ring_blocked'])

                # Transient blocked flicker (< 0.65 s) mid-session does NOT emit dss:reposition.
                clock.now = 10.1
                self.assertNotIn('dss:reposition', dict(guide.update(nat_blocked, hud)))
                self.assertFalse(guide.state()['all_remaining_ring_blocked'])
                clock.now = 10.5
                self.assertNotIn('dss:reposition', dict(guide.update(nat_blocked, hud)))
                self.assertFalse(guide.state()['all_remaining_ring_blocked'])

                # Open clears dwell timer.
                clock.now = 10.6
                guide.update(nat_open, hud)
                self.assertIsNone(guide._reposition_blocked_since)

                # Sustained blocked >= 0.65 s emits dss:reposition cleanly.
                clock.now = 11.0
                self.assertNotIn('dss:reposition', dict(guide.update(nat_blocked, hud)))
                clock.now = 11.7
                ev_rep = dict(guide.update(nat_blocked, hud))
                self.assertIn('dss:reposition', ev_rep)
                self.assertIn(dir_tok, ev_rep['dss:reposition'])
                self.assertTrue(guide.state()['all_remaining_ring_blocked'])

                # High coverage (>= 88%) with active in-flight probe suppresses reposition even past dwell.
                fin_clock = _FakeClock(20.0)
                fin_audio = _FakeAudio()
                fin_guide = DssSessionGuide(audio=fin_audio, clock=fin_clock)
                nat_fin_open = DssNativeSnapshot(
                    active=True, target_body_id=502, remaining_probes=3, total_probes=3,
                    active_probes_count=1, native_coverage=0.92, probe_impacts=high_cov_imps,
                    camera_axes=cam_axes, ship_axes=ship_axes, planet_frame=frame_open,
                )
                nat_fin_blocked = DssNativeSnapshot(
                    active=True, target_body_id=502, remaining_probes=3, total_probes=3,
                    active_probes_count=1, native_coverage=0.92, probe_impacts=high_cov_imps,
                    camera_axes=cam_axes, ship_axes=ship_axes, planet_frame=frame_blocked,
                )
                fin_guide.update(nat_fin_open, hud)
                sil_before = fin_audio.silenced
                fin_clock.now = 20.1
                self.assertNotIn('dss:reposition', dict(fin_guide.update(nat_fin_blocked, hud)))
                fin_clock.now = 21.5
                self.assertNotIn('dss:reposition', dict(fin_guide.update(nat_fin_blocked, hud)))
                self.assertFalse(fin_guide.state()['all_remaining_ring_blocked'])
                self.assertGreater(fin_audio.silenced, sil_before)


if __name__ == '__main__':
    unittest.main()
