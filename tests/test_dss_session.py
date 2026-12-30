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
        # Live-verified dot (-317.15, +403.0) is down-left of center; steering to center is RIGHT + UP.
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
        self.assertGreater(aim.err_right_px, 0.0)
        self.assertGreater(aim.err_up_px, 0.0)
        self.assertGreater(aim.pan, 0.0)
        self.assertGreater(aim.pitch_bend, 1.0)
        self.assertFalse(aim.locked)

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

        # Miss never locks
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
        self.assertLess(miss_aim.pan, 0.0)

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


if __name__ == '__main__':
    unittest.main()
