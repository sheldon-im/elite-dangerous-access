"""The pickup in Sharur on 2026-12-24: no warnings about the canister itself, and it stays the target until it is collected."""
from __future__ import annotations

import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from elite_access.combat_tactical_monitor import CombatTacticalMonitor
from elite_access.i18n import use_language
from elite_access.runtime.monitors_flight import FlightMonitorsMixin
from elite_access.runtime.monitors_tactical import TacticalMonitorsMixin
from elite_access.scoop_target_filter import ScoopAlarmFilter
from elite_access.ship_computer_monitor import ShipComputerMonitor
from elite_access.ui import UIProvider
from native.scaleform.models import ShipComputerSnapshot
from test_scoop_target_filter import _canister, _collision

# Seconds, distance on the scoop panel, distance to the impact, proximity of the sensor, proximity in the cockpit, its text.
PICKUP = (
    (0.0, 126, None, 0, 0, None), (0.7, 113, None, 1, 0, None), (1.2, 109, 101.9, 1, 1, 'PROX IMPACT'), (1.8, 103, 94.1, 1, 1, 'PROX IMPACT'),
    (3.6, 77, 70.1, 1, 1, 'PROX IMPACT'), (5.5, 53, 45.5, 1, 1, 'PROX IMPACT'), (7.3, 29, 22.2, 1, 1, 'PROX IMPACT'),
    (7.6, 25, 21.9, 2, 2, 'PROX IMPACT'), (8.0, 20, None, 2, 2, 'PROX'), (9.2, 5, None, 2, 2, 'PROX'),
    (9.8, None, None, 1, 1, 'PROX'), (11.0, None, None, 1, 1, 'PROX'), (11.6, None, None, 0, 1, 'PROX'), (12.2, None, None, 0, 0, None),
    (12.8, None, None, 0, 0, None), (13.4, None, None, 0, 0, None),
)


def ahead(distance, proximity=0):
    return _collision(1 if distance else 0, proximity, distance, (0.0, 0.0, distance) if distance else None)


def fly(steps, canister=True):
    """What the ship computer says on the way."""
    monitor, scoop, spoken = ShipComputerMonitor(), ScoopAlarmFilter(), []
    with patch('elite_access.ship_computer_monitor.time.monotonic') as clock:
        for at, target, impact, near, alarm, text in steps:
            clock.return_value = 100.0 + at
            snap = ShipComputerSnapshot(alarm_text=text, proximity_alarm_state=alarm, validated=True)
            panel = _canister(f'{target}m' if target else None, (0.0, 1.0, 0.0), active=target is not None) if canister else None
            spoken += monitor.update(scoop.apply(snap, ahead(impact, near), panel, 100.0 + at), docked=False)
    return [a[0] for a in spoken]


class Warnings(unittest.TestCase):
    def test_nothing_warns_about_the_canister(self):
        with use_language('en'):
            self.assertEqual(fly(PICKUP), [])
            self.assertIn('Proximity danger', fly(PICKUP, canister=False))

    def test_something_else_still_warns(self):
        for name, collision, panel in (
            ('a rock in front of the canister', ahead(40.0, 1), _canister('110m', (0.0, 1.0, 0.0))),
            ('a rock beside the canister', _collision(1, 1, 80.0, (75.0, 0.0, 28.0)), _canister('80m', (0.0, 1.0, 0.0))),
            ('the canister is far away', ahead(None, 1), _canister('300m', (0.0, 1.0, 0.0))),
            ('no canister', ahead(80.0, 1), None),
            ('no reading of the sensor', None, _canister('80m', (0.0, 1.0, 0.0))),
        ):
            with self.subTest(name):
                snap = ShipComputerSnapshot(alarm_text='PROX IMPACT', proximity_alarm_state=2)
                self.assertIs(ScoopAlarmFilter().apply(snap, collision, panel, 1.0), snap)

    def test_an_alarm_that_the_sensor_never_explains_is_held_back_for_a_second_only(self):
        scoop, snap, panel = ScoopAlarmFilter(), ShipComputerSnapshot(alarm_text='IMPACT'), _canister('80m', (0.0, 1.0, 0.0))
        scoop.apply(ShipComputerSnapshot(), ahead(None), panel, 1.0)
        self.assertIsNone(scoop.apply(snap, ahead(None), panel, 1.5).alarm_text)
        self.assertIs(scoop.apply(snap, ahead(None), panel, 2.5), snap)

    def test_other_messages_are_left_alone(self):
        snap = ShipComputerSnapshot(alarm_text='MISSILE', generic_message='Cargo scoop deployed', missile_alarm_state=1, proximity_alarm_state=2,
                                    new_log_entries=('Impact site found', 'IMPACT'))
        found = ScoopAlarmFilter().apply(snap, ahead(None, 2), _canister('30m'), 1.0)
        self.assertEqual((found.alarm_text, found.generic_message, found.missile_alarm_state, found.proximity_alarm_state, found.new_log_entries),
                         ('MISSILE', 'Cargo scoop deployed', 1, 0, ('Impact site found',)))

    def test_the_worker_uses_only_fresh_readings(self):
        for age, quiet in ((0.2, True), (5.0, False)):
            with self.subTest(age=age):
                worker, now = object.__new__(FlightMonitorsMixin), time.monotonic()
                worker._latest_collision_snap, worker._latest_collision_snap_mono = ahead(70.0, 1), now - age
                worker._latest_scoop_reference = (_canister('77m', (0.0, 1.0, 0.0)), now)
                found = worker._without_canister_alarms(ShipComputerSnapshot(alarm_text='PROX IMPACT', proximity_alarm_state=1))
                self.assertEqual((found.alarm_text, found.proximity_alarm_state), (None, 0) if quiet else ('PROX IMPACT', 1))


class Provider(UIProvider):
    def __init__(self):
        self.compass = None

    def has_active_ui_context(self):
        return False

    def latest_combat_snapshot(self, max_age_s=2.5):
        return None

    def latest_hud_snapshot(self, max_age_s=2.5):
        return SimpleNamespace(target_name='Encrypted Data Storage')

    def latest_compass_snapshot(self, max_age_s=1.5):
        return self.compass


class Worker(TacticalMonitorsMixin):
    def __init__(self):
        states = {'navigation.gui_focus': 0}
        self.engine = SimpleNamespace(
            read_state=lambda sid: SimpleNamespace(status='current', value=states.get(sid), evidence=()),
            companion_snapshot=lambda _k: None, loadout_modules=lambda: [],
            make_message=lambda text, prio, key, scope='status': text)
        self.combat_tactical_monitor, self.provider = CombatTacticalMonitor(), Provider()
        self.dashboard_gate = self.controller = self.combat_audio = None
        self.bindings, self.spoken = {}, []
        self._latest_radar_snap = SimpleNamespace(visible=True, blips=())

    def _read_valid_state(self, sid):
        return self.engine.read_state(sid).value

    def _is_game_foreground(self):
        return True

    def _refresh_flight_flags_cache(self):
        return {}

    def _radar_combat_flags(self):
        return False, False, False, False

    def _resolve_live_compass_snapshot(self, snapshot, **_):
        return snapshot

    def _record_shots(self, *_):
        pass

    def _fresh_heat_pct(self):
        return None

    def deliver(self, messages):
        self.spoken += messages

    def record(self, *_):
        pass

    def see(self, clock, now, compass):
        clock.return_value = self._latest_radar_snap_mono = now
        self.provider.compass = compass
        self._poll_combat_tactical_monitor()


class StaysTheTarget(unittest.TestCase):
    TARGET = staticmethod(lambda: SimpleNamespace(source='radar_target', active=True, in_front=True, off_axis_deg=1.0, target_name='Encrypted Data Storage'))

    def fly(self, *steps):
        worker = Worker()
        with use_language('en'), patch('elite_access.runtime.monitors_tactical.time.monotonic') as clock:
            for now, compass in steps:
                worker.see(clock, now, compass)
        return worker.spoken

    def test_opening_the_scoop_does_not_clear_the_target(self):
        self.assertEqual(self.fly((10.0, self.TARGET()), (11.0, _canister('640m')), (15.0, _canister('500m')), (20.0, _canister('300m'))),
                         ['Target locked: Encrypted Data Storage'])

    def test_a_collected_canister_is_not_called_cleared(self):
        self.assertEqual(self.fly((10.0, _canister('60m')), (12.0, _canister('6m')), (12.5, None), (14.0, None)), ['Target locked: Encrypted Data Storage'])

    def test_a_target_given_up_from_afar_is_still_called_cleared(self):
        self.assertEqual(self.fly((10.0, _canister('600m')), (12.0, None), (14.0, None)), ['Target locked: Encrypted Data Storage', 'Target cleared'])


if __name__ == '__main__':
    unittest.main()
