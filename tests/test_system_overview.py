"""Offline bilingual tests for concise verified post-jump system overview (Issue #78 / #234)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import queue
import threading
import time
from types import SimpleNamespace
import unittest

from elite_access.accessibility import AccessibilityEngine, FOCUS, INFO
from elite_access.assistive_controls import AssistiveController
from elite_access.dashboard import ShipDashboard
from elite_access.i18n import current_language, use_language
from elite_access.protocol import Observation
from elite_access.runtime.enhanced_beacon_sync import EnhancedBeaconSyncMixin, POST_JUMP_SPEECH_QUIET_S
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

    def test_auto_dethrottle_prioritizes_arrival_and_overview_via_controller(self) -> None:
        ctrl = AssistiveController(self.engine, ship_feedback=True)
        ctrl._ship_feedback.post_jump_avoidance_enabled = True
        ctrl._ship_feedback.seamless_post_jump_beacon = True

        self.seq += 1
        load_obs = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', 'LoadGame', {
            'event': 'LoadGame', 'timestamp': self.now.isoformat(), 'GameMode': 'Solo', 'FuelCapacity': 8.0,
        })
        ctrl.consume(load_obs)
        self.now += timedelta(seconds=1)
        self.seq += 1
        jump_obs = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', 'FSDJump', {
            'event': 'FSDJump',
            'timestamp': self.now.isoformat(),
            'StarSystem': 'Baker',
            'StarClass': 'M',
            'FuelLevel': 6.0,
            'SystemSecurity': '$SYSTEM_SECURITY_medium;',
            'SystemSecurity_Localised': 'Medium Security',
            'SystemAllegiance': 'Independent',
            'SystemEconomy_Localised': 'Industrial',
            'Population': 50000,
        })
        msgs = ctrl.consume(jump_obs)
        self.assertEqual([m.key for m in msgs], [
            'journal:FSDJump',
            'ship:fsd_system_overview',
            'ship:fsd_arrival_safety',
        ])
        self.assertEqual([m.priority for m in msgs], [FOCUS + 2, FOCUS + 1, FOCUS])

        ctrl.verbosity = 'quiet'
        self.now += timedelta(seconds=1)
        self.seq += 1
        jump_quiet = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', 'FSDJump', {
            'event': 'FSDJump', 'timestamp': self.now.isoformat(), 'StarSystem': 'QuietSys', 'StarClass': 'G', 'Population': 1,
        })
        self.assertEqual(ctrl.consume(jump_quiet), [])

        # Manual braking mode (auto-dethrottle OFF) keeps safety alert first.
        ctrl.verbosity = 'normal'
        ctrl._ship_feedback.post_jump_avoidance_enabled = False
        self.now += timedelta(seconds=1)
        self.seq += 1
        jump_manual = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', 'FSDJump', {
            'event': 'FSDJump', 'timestamp': self.now.isoformat(), 'StarSystem': 'ManualSys', 'StarClass': 'K', 'Population': 1,
        })
        manual_msgs = ctrl.consume(jump_manual)
        self.assertEqual([m.key for m in manual_msgs], [
            'ship:fsd_arrival_safety',
            'journal:FSDJump',
            'ship:fsd_system_overview',
        ])

    def test_security_localised_mapped_in_ko_and_preserved_in_en(self) -> None:
        cases = (
            ('$SYSTEM_SECURITY_high;', 'High Security', '높은 보안', 'High Security'),
            ('$SYSTEM_SECURITY_medium;', 'Medium Security', '보통 보안', 'Medium Security'),
            ('$SYSTEM_SECURITY_low;', 'Low Security', '낮은 보안', 'Low Security'),
            ('$GAlAXY_MAP_INFO_state_anarchy;', 'Anarchy', '무법 지대', 'Anarchy'),
            ('$GAlAXY_MAP_INFO_state_lawless;', 'Lawless', '치안 없음', 'Lawless'),
            ('$GAlAXY_MAP_INFO_state_anarchy;', 'Un-policed', '치안 없음', 'Un-policed'),
            ('$CUSTOM_SEC;', 'Custom Tier', 'Custom Tier', 'Custom Tier'),
        )
        for raw, loc, exp_ko, exp_en in cases:
            with self.subTest(loc=loc):
                payload = {'StarClass': 'M', 'SystemSecurity': raw, 'SystemSecurity_Localised': loc, 'Population': 0}
                with use_language('ko'):
                    self.assertIn(exp_ko, format_system_overview(payload))
                with use_language('en'):
                    self.assertIn(exp_en, format_system_overview(payload))

        self._emit('Location', {
            'StarSystem': 'SecKo', 'Docked': False, 'StarClass': 'G',
            'SystemSecurity_Localised': 'High Security', 'Population': 100,
        })
        dash = ShipDashboard(self.engine)
        with use_language('ko'):
            loc_item = next(i for i in dash._build_category_items('summary') if i.id == 'sum.location')
            self.assertIn('높은 보안', loc_item.detail_text)

        self.now += timedelta(seconds=1)
        self._emit('Location', {
            'StarSystem': 'UnpolKo', 'Docked': False, 'StarClass': 'M',
            'SystemSecurity': '$GAlAXY_MAP_INFO_state_anarchy;',
            'SystemSecurity_Localised': 'Un-policed', 'Population': 0,
        })
        with use_language('ko'):
            loc_item2 = next(i for i in dash._build_category_items('summary') if i.id == 'sum.location')
            self.assertIn('치안 없음', loc_item2.detail_text)

    def test_post_jump_suppresses_charge_off_and_cooldown_on_only(self) -> None:
        flag_main = 1 << 24
        flag_sc = 1 << 4
        flag_chg = 1 << 17
        flag_cd = 1 << 18

        def _status(flags: int):
            self.now += timedelta(seconds=1)
            return self._emit_status(flags)

        self._emit_status(flag_main | flag_sc | flag_chg)
        self.now += timedelta(seconds=1)
        self._emit('FSDJump', {'StarSystem': 'Sol', 'FuelLevel': 6.0})

        # First charge-off and cooldown-on after FSDJump are muted.
        self.assertEqual([m.key for m in _status(flag_main | flag_sc)], [])
        self.assertEqual([m.key for m in _status(flag_main | flag_sc | flag_cd)], [])
        # Cooldown completion ALWAYS speaks!
        done_msgs = _status(flag_main | flag_sc)
        self.assertEqual([m.key for m in done_msgs], ['ship:fsd_cooldown'])

        # Cancelled charge without FSDJump STILL speaks charge ended.
        _status(flag_main | flag_sc | flag_chg)
        cancel_msgs = _status(flag_main | flag_sc)
        self.assertEqual([m.key for m in cancel_msgs], ['ship:fsd_charging'])

        # Interdicted and SupercruiseExit clear suppression flags symmetrically.
        self._emit('FSDJump', {'StarSystem': 'Alpha', 'FuelLevel': 6.0})
        self.assertTrue(self.feedback._suppress_next_fsd_cooldown_on)
        self._emit('Interdicted', {'Submitted': True})
        self.assertFalse(self.feedback._suppress_next_fsd_charge_off)
        self.assertFalse(self.feedback._suppress_next_fsd_cooldown_on)

        self._emit('FSDJump', {'StarSystem': 'Beta', 'FuelLevel': 6.0})
        self.assertTrue(self.feedback._suppress_next_fsd_cooldown_on)
        self._emit('SupercruiseExit', {'Body': 'Beta', 'BodyType': 'Star'})
        self.assertFalse(self.feedback._suppress_next_fsd_charge_off)
        self.assertFalse(self.feedback._suppress_next_fsd_cooldown_on)

    def _emit_status(self, flags: int):
        self.seq += 1
        data = {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': flags, 'Pips': [4, 4, 4], 'FireGroup': 0,
        }
        obs = Observation('build', 'sess', self.seq, self.now.isoformat(), 'status', 'Status', data)
        self.engine.consume(obs)
        return self.feedback.on_observation(obs, verbosity='normal')

    def test_enhanced_beacon_quiets_non_urgent_cues_during_post_jump_window(self) -> None:
        class _Host(EnhancedBeaconSyncMixin):
            def __init__(self) -> None:
                self.engine = SimpleNamespace(make_message=lambda text, prio, key, scope='': (text, prio, key))
                self._enhanced_speech_queue = queue.Queue()
                self.spatial_beacon = SimpleNamespace(enabled=True)
                self.dashboard_gate = None
                self.stop = threading.Event()
                self._last_beacon_mode_decision = None
                self._last_fsd_jump_arrival_mono = time.monotonic()
                self.delivered: list[tuple[str, int, str]] = []

            def _read_valid_state(self, sid: str):
                return True if sid == 'flight.supercruise' else ('ship' if sid == 'context.vehicle' else 0)

            def _is_in_game_cockpit(self) -> bool:
                return True

            def _is_game_foreground(self) -> bool:
                return True

            def deliver(self, msgs) -> None:
                self.delivered.extend(msgs)

        host = _Host()
        # Inside 4.0s post-jump lock window: detour_enter/countdown/turn_settle muted.
        host._enhanced_speech_queue.put(('항성 우회', 66, 'beacon:detour_enter'))
        host._enhanced_speech_queue.put(('왼쪽으로 60도', 46, 'beacon:countdown:60'))
        host._drain_enhanced_speech()
        self.assertEqual(host.delivered, [])

        # Urgent priority >= 75 and path_clear still pass through immediately.
        host._enhanced_speech_queue.put(('열 위험', 80, 'beacon:heat'))
        host._drain_enhanced_speech()
        self.assertEqual(len(host.delivered), 1)
        self.assertEqual(host.delivered[0][0], '열 위험')

        host.delivered.clear()
        host._enhanced_speech_queue.put(('경로 개방', 60, 'beacon:path_clear'))
        host._drain_enhanced_speech()
        self.assertEqual(len(host.delivered), 1)
        self.assertEqual(host.delivered[0][0], '경로 개방')

        # After POST_JUMP_SPEECH_QUIET_S elapses, normal countdown cues resume.
        host.delivered.clear()
        host._last_fsd_jump_arrival_mono = time.monotonic() - (POST_JUMP_SPEECH_QUIET_S + 0.5)
        host._enhanced_speech_queue.put(('왼쪽으로 45도', 46, 'beacon:countdown:45'))
        host._drain_enhanced_speech()
        self.assertEqual(len(host.delivered), 1)
        self.assertEqual(host.delivered[0][0], '왼쪽으로 45도')


if __name__ == '__main__':
    unittest.main()
