"""A normal drop out of Supercruise must not announce alarms or stale approach lines."""
from __future__ import annotations

from datetime import timedelta
import unittest

from elite_access.alarm_settle import AlarmSettle
from elite_access.flight_monitor import FlightStateMonitor
from elite_access.i18n import use_language
from elite_access.ship_computer_monitor import ShipComputerMonitor
from native.scaleform.models import HudTelemetrySnapshot, ShipComputerSnapshot
from test_issue44_situational_awareness import _FeedbackHarness

NAV_BEACON = {'Type': '$MULTIPLAYER_SCENARIO42_TITLE;', 'Type_Localised': 'Nav Beacon', 'Threat': 2}
QUIET = ShipComputerSnapshot(validated=True)
ALL_LIT = ShipComputerSnapshot(
    validated=True, missile_alarm_state=1, proximity_alarm_state=2, navigation_alarm_state=1, life_support_visible=True,
)
MISSILE = ShipComputerSnapshot(validated=True, missile_alarm_state=1)


class AlarmSettleTests(unittest.TestCase):
    def _keys(self, samples, event='SupercruiseExit', event_at=100.0):
        settle, monitor, keys = AlarmSettle(), ShipComputerMonitor(), []
        if event:
            settle.on_journal_event(event, event_at)
        for at, snap in samples:
            keys.append([key for _, _, key in monitor.update(settle.apply(snap, at), docked=False)])
        return keys

    def test_alarms_that_flash_during_a_drop_are_silent(self):
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertEqual(self._keys([(100.2, ALL_LIT), (101.1, ALL_LIT), (102.0, QUIET), (103.0, QUIET)]), [[]] * 4)

    def test_same_flash_away_from_a_drop_is_spoken_at_once(self):
        first = self._keys([(200.0, ALL_LIT)])[0]
        self.assertEqual(set(first), {'sc:missile', 'sc:proximity_danger', 'sc:nav_alarm', 'sc:life_support'})
        self.assertEqual(self._keys([(100.2, MISSILE)], event=None), [['sc:missile']])

    def test_real_alarm_during_a_drop_is_spoken_after_the_hold(self):
        spoken = self._keys([(100.2, MISSILE), (101.1, MISSILE), (102.0, MISSILE), (102.9, MISSILE)])
        self.assertEqual(spoken, [[], [], [], ['sc:missile']])

    def test_alarm_already_on_before_the_drop_is_not_switched_off(self):
        settle = AlarmSettle()
        self.assertIs(settle.apply(MISSILE, 99.0), MISSILE)
        settle.on_journal_event('SupercruiseExit', 100.0)
        self.assertIs(settle.apply(MISSILE, 100.2), MISSILE)

    def test_other_events_do_not_open_the_window(self):
        self.assertEqual(self._keys([(100.2, MISSILE)], event='Docked'), [['sc:missile']])


class StarDropWordingTests(unittest.TestCase):
    def test_nav_beacon_drop_is_an_arrival(self):
        for lang, expected, emergency in (
            ('ko', 'Nav Beacon 도착', 'Dromi 항성 근접 비상 이탈'),
            ('en', 'Arrived at Nav Beacon', 'Emergency drop near star Dromi'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                h = _FeedbackHarness()
                h.emit('journal', 'SupercruiseDestinationDrop', NAV_BEACON)
                msgs = h.emit('journal', 'SupercruiseExit', {'Body': 'Dromi', 'BodyType': 'Star'})
                self.assertEqual([m.text for m in msgs], [expected])
                # Being thrown out by the star itself is still an emergency, even when it was the destination.
                for drop in (None, {'Type': 'Dromi'}):
                    h.now += timedelta(seconds=30)
                    if drop:
                        h.emit('journal', 'SupercruiseDestinationDrop', drop)
                    msgs = h.emit('journal', 'SupercruiseExit', {'Body': 'Dromi', 'BodyType': 'Star'})
                    self.assertEqual([m.text for m in msgs], [emergency])


class ApproachLinesAfterDropTests(unittest.TestCase):
    def _update(self, mon, dist, speed, at, supercruise=True):
        snap = HudTelemetrySnapshot(target_name='Nav Beacon', cruise_distance=dist, speed_text=speed, validated=True)
        return mon.update(snap, supercruise=supercruise, docked=False, now_mono=at)

    def test_no_approach_line_once_the_drop_has_started(self):
        mon = FlightStateMonitor()
        self._update(mon, '4.80Mm', '800km/s', 1.0)
        mon.on_flight_mode_event('SupercruiseDestinationDrop')
        mon.on_flight_mode_event('SupercruiseExit')
        self.assertEqual(self._update(mon, '2.10km', '30.0km/s', 2.0), [])

    def test_approach_lines_return_on_the_next_supercruise(self):
        for back in ('entry', 'normal space'):
            with self.subTest(back=back):
                mon = FlightStateMonitor()
                mon.on_flight_mode_event('SupercruiseExit')
                if back == 'entry':
                    mon.on_flight_mode_event('SupercruiseEntry')
                else:
                    self._update(mon, '2.10km', '100', 1.0, supercruise=False)
                self._update(mon, '1.20Mm', '300km/s', 2.0)
                keys = [key for _, _, key in self._update(mon, '900km', '300km/s', 3.0)]
                self.assertEqual(keys, ['flight:sc_safe_zone_near'])


if __name__ == '__main__':
    unittest.main()
