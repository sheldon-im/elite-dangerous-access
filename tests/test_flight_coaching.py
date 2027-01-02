"""Offline unit tests for src/elite_access/flight_coaching.py in KO and EN."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from elite_access.flight_coaching import (
    MANEUVER_ROLL_PITCH_COOLDOWN_S,
    MANEUVER_ROLL_PITCH_HOLD_S,
    PRECISION_SPEED_COOLDOWN_S,
    ManeuverCoachingMonitor,
)
from elite_access.i18n import use_language


def _compass(
    *,
    active: bool = True,
    aligned: bool = False,
    in_front: bool = True,
    azimuth_deg: float = 70.0,
    elevation_deg: float = 10.0,
    off_axis_deg: float = 70.0,
):
    return SimpleNamespace(
        active=active,
        aligned=aligned,
        in_front=in_front,
        azimuth_deg=azimuth_deg,
        elevation_deg=elevation_deg,
        off_axis_deg=off_axis_deg,
    )


class ManeuverCoachingMonitorTests(unittest.TestCase):
    def test_suppressed_when_docked_supercruise_or_quiet(self) -> None:
        mon = ManeuverCoachingMonitor()
        lateral = _compass()
        self.assertEqual(mon.evaluate(lateral, docked=True, speed_ms=200.0, prox_active=True, now_mono=1.0), [])
        self.assertEqual(mon.evaluate(lateral, supercruise=True, speed_ms=200.0, prox_active=True, now_mono=2.0), [])
        self.assertEqual(mon.evaluate(lateral, verbosity='quiet', speed_ms=200.0, prox_active=True, now_mono=3.0), [])
        # Suppressed calls must have cleared the hold timer.
        self.assertIsNone(mon._roll_pitch_offset_since)

    def test_roll_pitch_coaching_hold_cooldown_and_reset_bilingual(self) -> None:
        mon = ManeuverCoachingMonitor()
        lateral = _compass(azimuth_deg=70.0, elevation_deg=10.0)
        with use_language('ko'):
            self.assertEqual(mon.evaluate(lateral, now_mono=10.0), [])
            self.assertEqual(mon.evaluate(lateral, now_mono=10.0 + MANEUVER_ROLL_PITCH_HOLD_S - 0.1), [])
            fired = mon.evaluate(lateral, now_mono=10.0 + MANEUVER_ROLL_PITCH_HOLD_S)
            self.assertEqual([k for _, _, k in fired], ['flight:maneuver_roll_pitch'])
            self.assertTrue(fired[0][0])
            # Cooldown suppresses repeat until elapsed.
            self.assertEqual(mon.evaluate(lateral, now_mono=10.0 + MANEUVER_ROLL_PITCH_HOLD_S + 5.0), [])
            # Clock rewind resets hold timer cleanly.
            self.assertEqual(mon.evaluate(lateral, now_mono=1.0), [])
            self.assertEqual(mon._roll_pitch_offset_since, 1.0)

        mon.reset()
        behind = _compass(in_front=False, azimuth_deg=10.0, elevation_deg=60.0, off_axis_deg=90.0)
        with use_language('en'):
            self.assertEqual(mon.evaluate(behind, now_mono=50.0), [])
            fired = mon.evaluate(behind, now_mono=50.0 + MANEUVER_ROLL_PITCH_HOLD_S)
            self.assertEqual([k for _, _, k in fired], ['flight:maneuver_roll_pitch'])
            self.assertEqual(
                mon.evaluate(behind, now_mono=50.0 + MANEUVER_ROLL_PITCH_HOLD_S + MANEUVER_ROLL_PITCH_COOLDOWN_S - 0.1),
                [],
            )
            fired2 = mon.evaluate(
                behind, now_mono=50.0 + MANEUVER_ROLL_PITCH_HOLD_S + MANEUVER_ROLL_PITCH_COOLDOWN_S
            )
            self.assertEqual([k for _, _, k in fired2], ['flight:maneuver_roll_pitch'])

        # Returning inside bounds clears hold timer.
        self.assertEqual(mon.evaluate(_compass(aligned=True), now_mono=100.0), [])
        self.assertIsNone(mon._roll_pitch_offset_since)

    def test_precision_speed_warning_thresholds_and_invalid_values(self) -> None:
        mon = ManeuverCoachingMonitor()
        with use_language('ko'):
            # Bool and NaN/inf inputs must never trigger false speed warnings.
            self.assertEqual(mon.evaluate(None, speed_ms=True, prox_active=True, now_mono=1.0), [])
            self.assertEqual(mon.evaluate(None, speed_ms=float('nan'), prox_active=True, now_mono=2.0), [])
            self.assertEqual(mon.evaluate(None, throttle_ratio=float('inf'), waypoint_active=True, now_mono=3.0), [])
            # High speed without obstacle/waypoint stays silent.
            self.assertEqual(mon.evaluate(None, speed_ms=150.0, now_mono=4.0), [])
            # Speed >= 115 near obstacle triggers warning and enforces 12s cooldown.
            w1 = mon.evaluate(None, speed_ms=120.0, prox_active=True, now_mono=10.0)
            self.assertEqual([k for _, _, k in w1], ['flight:precision_speed_warning'])
            self.assertEqual(mon.evaluate(None, speed_ms=150.0, prox_active=True, now_mono=10.0 + PRECISION_SPEED_COOLDOWN_S - 0.5), [])

        with use_language('en'):
            w2 = mon.evaluate(None, throttle_ratio=0.70, waypoint_active=True, now_mono=10.0 + PRECISION_SPEED_COOLDOWN_S)
            self.assertEqual([k for _, _, k in w2], ['flight:precision_speed_warning'])
            self.assertTrue(w2[0][0])

        mon.reset()
        with use_language('en'):
            w3 = mon.evaluate(None, speed_ms=130.0, prox_active=True, now_mono=11.0)
            self.assertEqual([k for _, _, k in w3], ['flight:precision_speed_warning'])

    def test_suppress_roll_pitch_silences_maneuver_but_keeps_precision_speed_warning(self) -> None:
        mon = ManeuverCoachingMonitor()
        lateral = _compass(azimuth_deg=75.0, elevation_deg=5.0)
        behind = _compass(in_front=False, azimuth_deg=10.0, elevation_deg=60.0, off_axis_deg=95.0)
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                mon.reset()
                self.assertEqual(mon.evaluate(lateral, suppress_roll_pitch=True, now_mono=1.0), [])
                self.assertEqual(mon.evaluate(lateral, suppress_roll_pitch=True, now_mono=1.0 + MANEUVER_ROLL_PITCH_HOLD_S + 2.0), [])
                self.assertIsNone(mon._roll_pitch_offset_since)
                # Precision speed warning near obstacles must still fire while roll-pitch is suppressed.
                alerts = mon.evaluate(behind, speed_ms=130.0, prox_active=True, suppress_roll_pitch=True, now_mono=10.0)
                self.assertEqual([k for _, _, k in alerts], ['flight:precision_speed_warning'])


if __name__ == '__main__':
    unittest.main()
