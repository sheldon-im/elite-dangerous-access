"""Speech for the discovery scan, identified bodies and their signals, through the real ship feedback."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest import mock

from elite_access.accessibility import AccessibilityEngine, FOCUS
from elite_access.i18n import use_language
from elite_access.protocol import Observation
from elite_access.ship_feedback import ShipOperationFeedback

PLANET = {
    'ScanType': 'Detailed', 'BodyName': 'AY Indi A 2', 'BodyID': 9, 'StarSystem': 'AY Indi',
    'SystemAddress': 4756844024538, 'PlanetClass': 'High metal content body',
    'TerraformState': 'Terraformable', 'Landable': True, 'WasDiscovered': False,
}


class ExplorationSpeechTests(unittest.TestCase):
    def _start(self, lang):
        self.now = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
        self.seq = 0
        self.engine = AccessibilityEngine(now=lambda: self.now)
        self.feedback = ShipOperationFeedback(self.engine)
        return use_language(lang)

    def _say(self, event, verbosity='normal', **fields):
        self.seq += 1
        self.now += timedelta(seconds=1)
        payload = {'event': event, 'timestamp': self.now.isoformat(), **fields}
        obs = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', event, payload)
        self.engine.consume(obs)
        self.assertIsNone(self.engine.last_rejection)
        self.last = self.feedback.on_observation(obs, verbosity=verbosity)
        return [m.text for m in self.last]

    def test_discovery_scan(self):
        for lang, many, one in (
            ('ko', '탐색 스캔 완료, 천체 12개, 기타 신호 5개', '탐색 스캔 완료, 천체 1개'),
            ('en', 'Discovery scan complete, 12 bodies, 5 other signals', 'Discovery scan complete, 1 body'),
        ):
            with self.subTest(lang), self._start(lang):
                self.assertEqual(self._say('FSSDiscoveryScan', Progress=0.2, BodyCount=12, NonBodyCount=5), [many])
                self.assertEqual(self.last[0].priority, FOCUS)
                self.assertEqual(self.feedback.exploration.last_count[0], 12)
                self.assertEqual(self.feedback.exploration.body_count, 12)
                self.assertEqual(self._say('FSSDiscoveryScan', BodyCount=1, NonBodyCount=0), [one])

    def test_no_body_is_missing_once_all_are_known(self):
        with self._start('en'):
            self._say('FSSDiscoveryScan', Progress=1.0, BodyCount=13, NonBodyCount=32)
            self.assertIsNone(self.feedback.exploration.body_count)
            self.assertEqual(self.feedback.exploration.last_count[0], 13)
            self._say('FSSDiscoveryScan', Progress=0.5, BodyCount=13, NonBodyCount=32)
            self.assertEqual(self.feedback.exploration.body_count, 13)
            self._say('FSSAllBodiesFound', Count=13)
            self.assertIsNone(self.feedback.exploration.body_count)

    def test_a_carrier_jump_forgets_the_last_system(self):
        with self._start('en'):
            self._say('FSSDiscoveryScan', Progress=0.5, BodyCount=13, NonBodyCount=0)
            self._say('CarrierJump', StarSystem='Lai', SystemAddress=1)
            self.assertIsNone(self.feedback.exploration.body_count)

    def test_identified_bodies(self):
        for lang, planet, star in (
            ('ko', 'A 2, High metal content body, 테라포밍 가능, 착륙 가능, 최초 발견', 'AY Indi, M형 항성'),
            ('en', 'A 2, High metal content body, terraformable, landable, not discovered before',
             'AY Indi, Class M star'),
        ):
            with self.subTest(lang), self._start(lang):
                self.assertEqual(self._say('Scan', **PLANET), [planet])
                self.assertEqual(self._say('Scan', ScanType='Detailed', BodyName='AY Indi', BodyID=0,
                                           StarSystem='AY Indi', StarType='M', WasDiscovered=True), [star])

    def test_a_second_scan_of_the_same_body_is_silent_until_the_next_system(self):
        with self._start('en'):
            self.assertEqual(len(self._say('Scan', **PLANET)), 1)
            self.assertEqual(self._say('Scan', **PLANET), [])
            self._say('FSDJump', StarSystem='Lai', SystemAddress=1)
            self.assertIsNone(self.feedback.exploration.body_count)
            self.assertEqual(len(self._say('Scan', **PLANET)), 1)

    def test_scans_nobody_asked_for_are_silent(self):
        with self._start('en'):
            for kind in ('AutoScan', 'NavBeaconDetail', None):
                self.assertEqual(self._say('Scan', **{**PLANET, 'ScanType': kind}), [])
            self.assertEqual(len(self._say('Scan', **PLANET)), 1)

    def test_signals_on_a_body(self):
        signals = [
            {'Type': '$SAA_SignalType_Biological;', 'Type_Localised': 'Biological', 'Count': 2},
            {'Type': '$SAA_SignalType_Geological;', 'Type_Localised': 'Geological', 'Count': 3},
            {'Type': '$SAA_SignalType_Unknown;', 'Count': 1},
        ]
        for lang, said in (('ko', 'AY Indi A 2 신호, Biological 2, Geological 3'),
                           ('en', 'AY Indi A 2 signals, Biological 2, Geological 3')):
            with self.subTest(lang), self._start(lang):
                body = {'BodyName': 'AY Indi A 2', 'BodyID': 9, 'SystemAddress': 1}
                self.assertEqual(self._say('FSSBodySignals', Signals=signals, **body), [said])
                self.assertEqual(self._say('FSSBodySignals', Signals=signals, **body), [])

    def test_all_bodies_found(self):
        for lang, said in (('ko', '모든 천체 발견, 12개'), ('en', 'All bodies found, 12')):
            with self.subTest(lang), self._start(lang):
                self.assertEqual(self._say('FSSAllBodiesFound', SystemName='AY Indi', Count=12), [said])

    def test_in_the_scanner_all_bodies_found_waits_for_the_screen(self):
        for lang, text in (('en', 'All bodies found, 5'), ('ko', '모든 천체 발견, 5개')):
            with self.subTest(lang), self._start(lang):
                state = SimpleNamespace(status='current', value=9)
                with mock.patch.object(self.feedback.exploration.engine, 'read_state', return_value=state):
                    said = self.feedback.exploration.on_journal('FSSAllBodiesFound', {'Count': 5}, verbosity='normal')
                self.assertEqual(said, [])
                self.assertEqual(self.feedback.exploration.held_all_found[:2], (text, 5))

    def test_distance_of_a_body(self):
        for lang, said in (('en', 'AB 1, Icy body, 4587 light seconds'), ('ko', 'AB 1, Icy body, 4587광초')):
            with self.subTest(lang), self._start(lang):
                self.assertEqual(self._say('Scan', ScanType='Detailed', BodyName='AY Indi AB 1', BodyID=22,
                                           StarSystem='AY Indi', PlanetClass='Icy body', Landable=False,
                                           WasDiscovered=True, DistanceFromArrivalLS=4586.791254), [said])
                self.assertEqual(self.feedback.exploration.last_body[0], 'AY Indi AB 1')

    def test_quiet_and_damaged_events_say_nothing(self):
        with self._start('en'):
            self.assertEqual(self._say('Scan', verbosity='quiet', **PLANET), [])
            self.assertEqual(self._say('Scan', ScanType='Detailed'), [])
            self.assertEqual(self._say('FSSBodySignals', BodyName='X', Signals=None), [])


if __name__ == '__main__':
    unittest.main()
