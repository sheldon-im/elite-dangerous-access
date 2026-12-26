"""Offline bilingual tests for concise verified post-jump system overview (Issue #78 / #234)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from elite_access.accessibility import AccessibilityEngine, FOCUS, INFO
from elite_access.dashboard import ShipDashboard
from elite_access.i18n import current_language, use_language
from elite_access.protocol import Observation
from elite_access.ship_feedback import ShipOperationFeedback
from elite_access.system_overview import extract_system_overview_fields, format_system_overview


class SystemOverviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        self.seq = 0
        self.engine = AccessibilityEngine(now=lambda: self.now)
        self.feedback = ShipOperationFeedback(self.engine)

    def _emit(self, event: str, payload: dict, *, verbosity: str = 'normal'):
        self.seq += 1
        data = {'event': event, 'timestamp': self.now.isoformat(), **payload}
        obs = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', event, data)
        self.engine.consume(obs)
        return self.feedback.on_observation(obs, verbosity=verbosity)

    def test_inhabited_system_overview_after_safety_alert(self) -> None:
        self._emit('LoadGame', {'GameMode': 'Solo', 'FuelCapacity': 8.0})
        self.now += timedelta(seconds=1)
        msgs = self._emit('FSDJump', {
            'StarSystem': 'Lave',
            'StarClass': 'G',
            'FuelLevel': 6.0,
            'SystemSecurity': '$SYSTEM_SECURITY_medium;',
            'SystemAllegiance': 'Alliance',
            'SystemEconomy': '$economy_Agri;',
            'SystemEconomy_Localised': 'Agriculture',
            'Population': 12345678,
        })
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0].priority, FOCUS)
        self.assertEqual(msgs[0].key, 'ship:fsd_arrival_safety')
        self.assertEqual(msgs[1].priority, INFO)
        self.assertEqual(msgs[1].key, 'ship:fsd_system_overview')
        if current_language() == 'ko':
            self.assertEqual(msgs[1].text, 'G형 연료 보충 가능, 보통 보안, 동맹, Agriculture, 유인 성계')
        else:
            self.assertEqual(msgs[1].text, 'Class G scoopable, Medium Security, Alliance, Agriculture, Inhabited')

    def test_uninhabited_system_omits_empty_and_raw_tokens(self) -> None:
        with use_language('en'):
            txt = format_system_overview({
                'StarClass': 'M',
                'SystemAllegiance': '',
                'SystemEconomy': '$economy_None;',
                'SystemSecurity': '$GAlaxy_None;',
                'Population': 0,
            })
            self.assertEqual(txt, 'Class M scoopable, Uninhabited')
        with use_language('ko'):
            txt_ko = format_system_overview({
                'StarClass': 'T',
                'SystemAllegiance': 'None',
                'SystemEconomy': '$economy_None;',
                'Population': 0,
            })
            self.assertEqual(txt_ko, 'T형 연료 보충 불가, 무인 성계')

    def test_minimal_payload_emits_no_overview(self) -> None:
        self._emit('LoadGame', {'GameMode': 'Solo', 'FuelCapacity': 4.0})
        self.now += timedelta(seconds=1)
        msgs = self._emit('FSDJump', {'StarSystem': 'Dromi', 'FuelLevel': 3.0})
        self.assertEqual([m.key for m in msgs], ['ship:fsd_arrival_safety'])

    def test_quiet_verbosity_suppresses_overview(self) -> None:
        self._emit('LoadGame', {'GameMode': 'Solo', 'FuelCapacity': 8.0})
        self.now += timedelta(seconds=1)
        msgs = self._emit('FSDJump', {
            'StarSystem': 'Lave', 'StarClass': 'G', 'Population': 1000,
        }, verbosity='quiet')
        self.assertEqual(msgs, [])

    def test_start_jump_star_carries_only_to_matching_system(self) -> None:
        self._emit('LoadGame', {'GameMode': 'Solo', 'FuelCapacity': 8.0})
        self.now += timedelta(seconds=1)
        self._emit('StartJump', {'JumpType': 'Hyperspace', 'StarSystem': 'Sol', 'StarClass': 'G'})
        self.now += timedelta(seconds=5)
        msgs = self._emit('FSDJump', {'StarSystem': 'Sol', 'FuelLevel': 6.0})
        self.assertEqual([m.key for m in msgs], ['ship:fsd_arrival_safety', 'ship:fsd_system_overview'])
        self.assertIn('G', msgs[1].text)

        # Mismatched system must NOT inherit previous star class.
        self.now += timedelta(seconds=1)
        self._emit('StartJump', {'JumpType': 'Hyperspace', 'StarSystem': 'Alpha', 'StarClass': 'O'})
        self.now += timedelta(seconds=5)
        msgs_mismatch = self._emit('FSDJump', {'StarSystem': 'Beta', 'FuelLevel': 6.0})
        self.assertEqual([m.key for m in msgs_mismatch], ['ship:fsd_arrival_safety'])

        # LoadGame / Died clears pending star class.
        self.now += timedelta(seconds=1)
        self._emit('StartJump', {'JumpType': 'Hyperspace', 'StarSystem': 'Gamma', 'StarClass': 'A'})
        self.now += timedelta(seconds=1)
        self._emit('LoadGame', {'GameMode': 'Solo', 'FuelCapacity': 8.0})
        self.now += timedelta(seconds=1)
        msgs_after_load = self._emit('FSDJump', {'StarSystem': 'Gamma', 'FuelLevel': 6.0})
        self.assertEqual([m.key for m in msgs_after_load], ['ship:fsd_arrival_safety'])

    def test_state_catalog_and_dashboard_location_detail(self) -> None:
        self._emit('Location', {
            'StarSystem': 'Sol',
            'Docked': False,
            'StarClass': 'G',
            'SystemSecurity_Localised': 'High Security',
            'SystemAllegiance': 'Federation',
            'SystemEconomy_Localised': 'Refinery',
            'Population': 22000000000,
        })
        fields = extract_system_overview_fields({
            'StarClass': 'G',
            'SystemSecurity_Localised': 'High Security',
            'SystemAllegiance': 'Federation',
            'SystemEconomy_Localised': 'Refinery',
            'Population': 22000000000,
        })
        self.assertEqual(fields['location.star_class'], 'G')
        self.assertEqual(fields['location.system_population'], 22000000000)

        dash = ShipDashboard(self.engine)
        with use_language('en'):
            items_en = dash._build_category_items('summary')
            loc_en = next(i for i in items_en if i.id == 'sum.location')
            self.assertIsNotNone(loc_en.detail_text)
            self.assertIn('Federation', loc_en.detail_text)
            self.assertIn('Refinery', loc_en.detail_text)
        with use_language('ko'):
            items_ko = dash._build_category_items('summary')
            loc_ko = next(i for i in items_ko if i.id == 'sum.location')
            self.assertIsNotNone(loc_ko.detail_text)
            self.assertIn('연방', loc_ko.detail_text)
            self.assertIn('유인 성계', loc_ko.detail_text)

        # StartJump clears overview fields so destination transitions never show stale metadata.
        self.now += timedelta(seconds=1)
        self._emit('StartJump', {'JumpType': 'Hyperspace', 'StarSystem': 'Alpha', 'StarClass': 'O'})
        items_jump = dash._build_category_items('summary')
        loc_jump = next(i for i in items_jump if i.id == 'sum.location')
        self.assertIsNone(loc_jump.detail_text)

        # LoadGame also clears system overview metadata.
        self.now += timedelta(seconds=1)
        self._emit('Location', {'StarSystem': 'Sol', 'Docked': False, 'StarClass': 'G', 'Population': 100})
        self.now += timedelta(seconds=1)
        self._emit('LoadGame', {'GameMode': 'Solo', 'FuelCapacity': 8.0})
        items_after = dash._build_category_items('summary')
        loc_after = next(i for i in items_after if i.id == 'sum.location')
        self.assertIsNone(loc_after.detail_text)


if __name__ == '__main__':
    unittest.main()
