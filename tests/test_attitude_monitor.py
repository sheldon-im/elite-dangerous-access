"""Unit tests for AttitudeSpeechMonitor (Option 3B: 15-deg crossings + settle + inverted alerts)."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from elite_access.attitude_monitor import AttitudeSpeechMonitor
from elite_access.i18n import use_language


def _orb(*, active: bool = True, pitch=0.0, roll=0.0, heading=0.0):
    return SimpleNamespace(active=active, pitch_deg=pitch, roll_deg=roll, heading_deg=heading)


class AttitudeSpeechMonitorTests(unittest.TestCase):
    def setUp(self):
        ctx = use_language('ko')
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def test_initial_seed_upright_is_silent_but_inverted_warns_immediately(self):
        mon = AttitudeSpeechMonitor()
        self.assertEqual(mon.update(_orb(pitch=-10.0, roll=12.0, heading=40.0), now_mono=1.0), [])

        mon_inv = AttitudeSpeechMonitor()
        alerts = mon_inv.update(_orb(pitch=-10.7, roll=176.7, heading=40.0), now_mono=1.0)
        self.assertEqual(len(alerts), 1)
        self.assertIn('기체 뒤집힘', alerts[0][0])
        self.assertIn('왼쪽으로 롤 177도', alerts[0][0])
        self.assertIn('기수 수평 아래 11도', alerts[0][0])

    def test_pitch_15_deg_steps_level_crossing_and_exact_settle_only_changed_axis(self):
        mon = AttitudeSpeechMonitor()
        mon.update(_orb(pitch=-10.0, roll=20.0, heading=40.0), now_mono=0.0)

        # Level crossing through 0 deg
        a1 = mon.update(_orb(pitch=0.5, roll=20.0, heading=40.0), now_mono=0.4)
        self.assertEqual([t for t, _, _ in a1], ['기수 수평'])

        # Cross +15 deg -> exact 15 deg step
        a2 = mon.update(_orb(pitch=16.0, roll=20.0, heading=40.0), now_mono=0.9)
        self.assertEqual([t for t, _, _ in a2], ['기수 수평 위 15도'])

        # Jittering around 15 deg does NOT chatter
        self.assertEqual(mon.update(_orb(pitch=14.9, roll=20.0, heading=40.0), now_mono=1.3), [])
        self.assertEqual(mon.update(_orb(pitch=15.2, roll=20.0, heading=40.0), now_mono=1.7), [])

        # Cross +30 deg -> exact 30 deg step
        a3 = mon.update(_orb(pitch=31.0, roll=20.0, heading=40.0), now_mono=2.1)
        self.assertEqual([t for t, _, _ in a3], ['기수 수평 위 30도'])

        # Stop moving at +34.2 deg; after 0.28s settle -> exact settled pitch only (no roll/heading!)
        self.assertEqual(mon.update(_orb(pitch=34.2, roll=20.0, heading=40.0), now_mono=2.3), [])
        a4 = mon.update(_orb(pitch=34.2, roll=20.0, heading=40.0), now_mono=2.65)
        self.assertEqual([t for t, _, _ in a4], ['기수 수평 위 34도'])

    def test_inverted_recovery_and_combined_full_level_announcement(self):
        mon = AttitudeSpeechMonitor()
        alerts = mon.update(_orb(pitch=-11.0, roll=176.7, heading=40.0), now_mono=0.0)
        self.assertEqual(len(alerts), 1)
        self.assertIn('기체 뒤집힘', alerts[0][0])

        # Roll back below 80 deg -> upright recovery alert (positive roll -> turn left to level)
        a_up = mon.update(_orb(pitch=-11.0, roll=72.0, heading=40.0), now_mono=0.5)
        self.assertEqual(len(a_up), 1)
        self.assertIn('정자세 복귀', a_up[0][0])
        self.assertIn('롤 왼쪽으로 72도', a_up[0][0])

        # Level roll first while pitch still -11 -> '롤 수평'
        a_rl = mon.update(_orb(pitch=-11.0, roll=1.5, heading=40.0), now_mono=1.0)
        self.assertEqual([t for t, _, _ in a_rl], ['롤 수평'])

        # Now level pitch too -> combined '완전 수평' once!
        a_full = mon.update(_orb(pitch=-1.0, roll=1.2, heading=40.0), now_mono=1.5)
        self.assertEqual([t for t, _, _ in a_full], ['완전 수평'])

        # Staying level stays silent
        self.assertEqual(mon.update(_orb(pitch=0.5, roll=-0.8, heading=40.0), now_mono=2.0), [])

    def test_heading_circular_wrap_crosses_north_cardinal_and_settles(self):
        mon = AttitudeSpeechMonitor()
        mon.update(_orb(pitch=0.0, roll=0.0, heading=6.0), now_mono=0.0)

        # Yaw left across 0 deg North to 356 deg
        a1 = mon.update(_orb(pitch=0.0, roll=0.0, heading=356.0), now_mono=0.5)
        self.assertEqual([t for t, _, _ in a1], ['방위 0도 북쪽'])

        # Continue left across 345 deg to 344 deg
        a2 = mon.update(_orb(pitch=0.0, roll=0.0, heading=344.0), now_mono=1.0)
        self.assertEqual([t for t, _, _ in a2], ['방위 345도'])

        # Settle at 338 deg -> delta >= 4 deg from 345 -> announces exact 338 deg
        mon.update(_orb(pitch=0.0, roll=0.0, heading=338.0), now_mono=1.2)
        a3 = mon.update(_orb(pitch=0.0, roll=0.0, heading=338.0), now_mono=1.55)
        self.assertEqual([t for t, _, _ in a3], ['방위 338도'])

    def test_quiet_verbosity_and_docked_reset(self):
        mon = AttitudeSpeechMonitor()
        mon.update(_orb(pitch=0.0, roll=10.0, heading=40.0), now_mono=0.0, verbosity='quiet')
        # Routine pitch step suppressed in quiet mode
        self.assertEqual(mon.update(_orb(pitch=20.0, roll=10.0, heading=40.0), now_mono=0.6, verbosity='quiet'), [])
        # Inverted safety alert still fires in quiet mode
        inv = mon.update(_orb(pitch=20.0, roll=120.0, heading=40.0), now_mono=1.2, verbosity='quiet')
        self.assertEqual(len(inv), 1)
        self.assertIn('기체 뒤집힘', inv[0][0])

        # Landed resets cleanly
        self.assertEqual(mon.update(_orb(pitch=0.0, roll=0.0, heading=40.0), landed=True, now_mono=2.0), [])
        # Re-seeding upright after reset stays silent
        self.assertEqual(mon.update(_orb(pitch=5.0, roll=5.0, heading=40.0), now_mono=3.0), [])

    def test_english_parity_inverted_pitch_roll_level_and_heading(self):
        with use_language('en'):
            mon = AttitudeSpeechMonitor()
            inv = mon.update(_orb(pitch=-10.7, roll=176.7, heading=40.0), now_mono=0.0)
            self.assertEqual([t for t, _, _ in inv], ['Ship inverted, roll left 177 degrees, Nose 11 degrees below horizon'])

            up = mon.update(_orb(pitch=-11.0, roll=-72.0, heading=40.0), now_mono=0.5)
            self.assertEqual([t for t, _, _ in up], ['Upright recovered, Roll right 72 degrees'])

            rl = mon.update(_orb(pitch=-11.0, roll=1.0, heading=40.0), now_mono=1.0)
            self.assertEqual([t for t, _, _ in rl], ['Roll level'])

            full = mon.update(_orb(pitch=0.5, roll=1.0, heading=40.0), now_mono=1.5)
            self.assertEqual([t for t, _, _ in full], ['Fully level'])

            p15 = mon.update(_orb(pitch=16.0, roll=1.0, heading=40.0), now_mono=2.0)
            self.assertEqual([t for t, _, _ in p15], ['Nose 15 degrees above horizon'])

            mon_h = AttitudeSpeechMonitor()
            mon_h.update(_orb(pitch=0.0, roll=0.0, heading=6.0), now_mono=0.0)
            h0 = mon_h.update(_orb(pitch=0.0, roll=0.0, heading=356.0), now_mono=0.5)
            self.assertEqual([t for t, _, _ in h0], ['Heading 0 degrees North'])

    def test_pitch_readings_stay_distinct_from_beacon_instructions_ko_en(self):
        from elite_access.attitude_monitor import _fmt_pitch_deg
        from elite_access.enhanced_beacon.speech import format_turn_directive
        from native.hubs.scaleform.hud.orbital import format_pitch_korean

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                for deg in (15.0, -15.0, 30.0, -30.0):
                    att_read = _fmt_pitch_deg(deg)
                    hud_read = format_pitch_korean(deg)
                    self.assertEqual(att_read, hud_read)
                    beacon_cmd = format_turn_directive(
                        SimpleNamespace(
                            active=True,
                            in_front=True,
                            azimuth_deg=0.0,
                            elevation_deg=deg,
                            off_axis_deg=abs(deg),
                        ),
                    )
                    self.assertNotEqual(att_read, beacon_cmd)
                    self.assertNotEqual(hud_read, beacon_cmd)
                self.assertEqual(_fmt_pitch_deg(0.0), format_pitch_korean(0.0))

    def test_heading_callouts_suppressed_near_vertical_gimbal_pole(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                mon = AttitudeSpeechMonitor()
                mon.update(_orb(pitch=85.0, roll=0.0, heading=10.0), now_mono=0.0)
                # Large heading jumps at pitch=+85 deg must emit NO heading step or settle callouts
                self.assertEqual(mon.update(_orb(pitch=85.0, roll=0.0, heading=95.0), now_mono=0.5), [])
                self.assertEqual(mon.update(_orb(pitch=85.0, roll=0.0, heading=190.0), now_mono=1.0), [])
                self.assertEqual(mon.update(_orb(pitch=85.0, roll=0.0, heading=190.0), now_mono=1.5), [])
                # Same at steep dive pitch=-82 deg (pitch readout allowed, heading still suppressed)
                mon.update(_orb(pitch=-82.0, roll=0.0, heading=20.0), now_mono=2.0)
                dive_alerts = mon.update(_orb(pitch=-82.0, roll=0.0, heading=140.0), now_mono=2.5)
                self.assertFalse(any(('방위' in txt or 'Heading' in txt) for txt, _, _ in dive_alerts))
                # Leaving gimbal pole to pitch=+20 deg must NOT burst stale heading steps
                exit_alerts = mon.update(_orb(pitch=20.0, roll=0.0, heading=142.0), now_mono=3.0)
                self.assertFalse(any(('방위' in txt or 'Heading' in txt) for txt, _, _ in exit_alerts))


if __name__ == '__main__':
    unittest.main()
