"""Tests for instant non-steering ship operation feedback."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from elite_access.accessibility import AccessibilityEngine
from elite_access.i18n import use_language
from elite_access.protocol import Observation
from elite_access.ship_feedback import ShipOperationFeedback


class ShipFeedbackTests(unittest.TestCase):
    def setUp(self):
        ctx = use_language('ko')
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.now = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc)
        self.seq = 0
        self.engine = AccessibilityEngine(now=lambda: self.now)
        self.feedback = ShipOperationFeedback(self.engine)

    def _emit(self, source, kind, payload, *, verbosity='normal'):
        self.seq += 1
        obs = Observation('build', 'sess', self.seq, self.now.isoformat(), source, kind, payload)
        self.engine.consume(obs)
        return self.feedback.on_observation(obs, verbosity=verbosity)

    def test_first_status_seeds_silently_and_subsequent_toggles_announce(self):
        base = {'event': 'Status', 'timestamp': self.now.isoformat(), 'Flags': (1 << 24) | (1 << 3),
                'Pips': [4, 4, 4], 'FireGroup': 0}
        self.assertEqual(self._emit('status', 'Status', base), [])

        self.now += timedelta(seconds=1)
        # Toggle landing gear ON + HUD analysis mode ON + Pips changed + FireGroup changed.
        next_status = {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 3) | (1 << 2) | (1 << 27),
            'Pips': [2, 8, 2], 'FireGroup': 1,
        }
        msgs = self._emit('status', 'Status', next_status)
        texts = [m.text for m in msgs]
        self.assertIn('착륙 장치 전개', texts)
        self.assertIn('HUD 분석 모드', texts)
        self.assertIn('전력 시스템 1, 엔진 4, 무기 1', texts)
        self.assertIn('사격 그룹 2', texts)

        # Quiet mode suppresses routine toggles but preserves shield drop warning.
        self.now += timedelta(seconds=1)
        shield_down = {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 27),  # shields_up off, landing gear off
            'Pips': [2, 8, 2], 'FireGroup': 1,
        }
        quiet_msgs = self._emit('status', 'Status', shield_down, verbosity='quiet')
        self.assertEqual([m.text for m in quiet_msgs], ['보호막 해제'])

    def test_journal_target_fsd_and_docking_feedback(self):
        self._emit('status', 'Status', {'event': 'Status', 'timestamp': self.now.isoformat(), 'Flags': 1 << 24})
        fsd = self._emit('journal', 'FSDTarget', {
            'event': 'FSDTarget', 'timestamp': self.now.isoformat(),
            'Name': 'Alpha Centauri', 'StarClass': 'G', 'RemainingJumpsInRoute': 2,
        })
        self.assertIn('Alpha Centauri', fsd[0].text)
        self.assertIn('연료 보충 가능', fsd[0].text)

        tgt = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'Ship_Localised': 'Anaconda', 'LegalStatus': 'Wanted',
            'ShieldHealth': 50.0, 'HullHealth': 80.0,
        })
        self.assertIn('표적 Anaconda', tgt[0].text)
        self.assertIn('Wanted', tgt[0].text)

        sub = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'Ship_Localised': 'Anaconda', 'LegalStatus': 'Wanted',
            'ShieldHealth': 50.0, 'HullHealth': 80.0,
            'Subsystem_Localised': 'FSD', 'SubsystemHealth': 65.0,
        })
        self.assertEqual(sub[0].text, '서브시스템 FSD 65퍼센트')

    def test_load_game_and_location_progress_announcements(self):
        # Bare Location without LoadGame stays silent.
        bare = self._emit('journal', 'Location', {
            'event': 'Location', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Matet', 'StationName': 'Coelho Station',
        })
        self.assertEqual(bare, [])

        self.now += timedelta(seconds=1)
        lg = self._emit('journal', 'LoadGame', {
            'event': 'LoadGame', 'timestamp': self.now.isoformat(),
            'Commander': 'Tester', 'GameMode': 'Solo', 'Ship': 'SideWinder',
        })
        self.assertEqual([m.text for m in lg], ['Solo 로딩 중입니다'])

        self.now += timedelta(seconds=2)
        loc = self._emit('journal', 'Location', {
            'event': 'Location', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Matet', 'StationName': 'Coelho Station', 'Docked': True,
        })
        self.assertEqual([m.text for m in loc], ['조종석 진입 완료, Matet, Coelho Station'])

        # Duplicate/subsequent Location without another LoadGame does not repeat.
        self.now += timedelta(seconds=1)
        loc2 = self._emit('journal', 'Location', {
            'event': 'Location', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Matet', 'Body': 'Matet 3',
        })
        self.assertEqual(loc2, [])

        # Undocked body fallback + Open mode uses official mode name.
        self.now += timedelta(seconds=1)
        lg_open = self._emit('journal', 'LoadGame', {
            'event': 'LoadGame', 'timestamp': self.now.isoformat(),
            'Commander': 'Tester', 'GameMode': 'Open', 'Ship': 'SideWinder',
        })
        self.assertEqual([m.text for m in lg_open], ['Open 로딩 중입니다'])
        self.now += timedelta(seconds=1)
        loc_body = self._emit('journal', 'Location', {
            'event': 'Location', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Matet', 'Body': 'Matet 3',
        })
        self.assertEqual([m.text for m in loc_body], ['조종석 진입 완료, Matet, Matet 3'])

    def test_docking_denied_auto_dock_auto_launch_and_nofire_zone_receive_text(self):
        self.seq += 1
        denied_obs = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', 'DockingDenied', {
            'event': 'DockingDenied', 'timestamp': self.now.isoformat(), 'Reason': 'Distance',
            'StationName': 'Coelho Station',
        })
        denied_msgs = self.engine.consume(denied_obs)
        self.assertEqual([m.text for m in denied_msgs], ['도킹 거부, Distance'])

        # $STATION_docking_denied ReceiveText is NOT suppressed and speaks Message_Localised directly!
        self.now += timedelta(seconds=1)
        denied_comms = self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From': 'Coelho Station', 'Message': '$STATION_docking_denied_distance;',
            'Message_Localised': 'Docking request denied. Move closer to the station.', 'Channel': 'npc',
        })
        self.assertEqual([m.text for m in denied_comms], ['Coelho Station: Docking request denied. Move closer to the station.'])

        # Benign $STATION_docking_granted and $STATION_docking_requested stay suppressed in normal mode.
        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From': 'Coelho Station', 'Message': '$STATION_docking_granted;',
            'Message_Localised': 'Docking request granted.', 'Channel': 'npc',
        }), [])
        self.assertEqual(self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From': 'Coelho Station', 'Message': '$STATION_docking_requested;',
            'Message_Localised': 'Docking request received.', 'Channel': 'npc',
        }), [])

        self.now += timedelta(seconds=1)
        nf_in = self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From': 'Coelho Station', 'Message': '$STATION_NoFireZone_entered;',
            'Message_Localised': 'No fire zone entered.', 'Channel': 'npc',
        })
        self.assertEqual([m.text for m in nf_in], ['Coelho Station: No fire zone entered.'])

        # Auto-Dock start -> Docked -> Refuel -> Undocked -> Auto-Launch start -> Handoff completion
        self.now += timedelta(seconds=1)
        self._emit('journal', 'DockingGranted', {
            'event': 'DockingGranted', 'timestamp': self.now.isoformat(),
            'LandingPad': 27, 'StationName': 'Coelho Station',
        })
        self.now += timedelta(seconds=1)
        dc_start = self._emit('journal', 'Music', {
            'event': 'Music', 'timestamp': self.now.isoformat(), 'MusicTrack': 'DockingComputer',
        })
        self.assertEqual([m.text for m in dc_start], ['자동 도킹 컴퓨터 작동 시작'])

        self.now += timedelta(seconds=30)
        self._emit('journal', 'Docked', {
            'event': 'Docked', 'timestamp': self.now.isoformat(), 'StationName': 'Coelho Station',
        })
        self._emit('journal', 'Music', {
            'event': 'Music', 'timestamp': self.now.isoformat(), 'MusicTrack': 'Starport',
        })

        self.now += timedelta(seconds=1)
        refuel = self._emit('journal', 'RefuelAll', {
            'event': 'RefuelAll', 'timestamp': self.now.isoformat(), 'Cost': 25, 'Amount': 1.5,
        })
        self.assertEqual([m.text for m in refuel], ['연료 보급 완료'])

        self.now += timedelta(seconds=2)
        self._emit('journal', 'Undocked', {
            'event': 'Undocked', 'timestamp': self.now.isoformat(), 'StationName': 'Coelho Station',
        })
        al_start = self._emit('journal', 'Music', {
            'event': 'Music', 'timestamp': self.now.isoformat(), 'MusicTrack': 'DockingComputer',
        })
        self.assertEqual([m.text for m in al_start], ['자동 이륙 진행 중'])

        self.now += timedelta(seconds=40)
        al_done = self._emit('journal', 'Music', {
            'event': 'Music', 'timestamp': self.now.isoformat(), 'MusicTrack': 'NoTrack',
        })
        self.assertEqual([m.text for m in al_done], ['자동 이륙 완료, 조종 권한이 반환됐습니다'])

        self.now += timedelta(seconds=5)
        nf_out = self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From': 'Coelho Station', 'Message': '$STATION_NoFireZone_exited;',
            'Message_Localised': 'No fire zone left.', 'Channel': 'npc',
        })
        self.assertEqual([m.text for m in nf_out], ['Coelho Station: No fire zone left.'])

    def test_journal_batch_events_stay_current_until_source_invalidated(self):
        live_engine = AccessibilityEngine(
            live=True, expected_build_id='build', expected_session_id='sess', now=lambda: self.now,
        )
        live_fb = ShipOperationFeedback(live_engine)
        seq = 0

        def push(kind, payload):
            nonlocal seq
            seq += 1
            obs = Observation('build', 'sess', seq, self.now.isoformat(), 'journal', kind, payload)
            return live_engine.consume(obs) + live_fb.on_observation(obs, verbosity='normal')

        push('LoadGame', {
            'event': 'LoadGame', 'timestamp': self.now.isoformat(),
            'Commander': 'Tester', 'GameMode': 'Solo', 'Ship': 'SideWinder',
        })
        loc_msgs = push('Location', {
            'event': 'Location', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Matet', 'Body': 'Coelho Station',
        })
        push('Music', {'event': 'Music', 'timestamp': self.now.isoformat(), 'MusicTrack': 'NoTrack'})
        push('Loadout', {'event': 'Loadout', 'timestamp': self.now.isoformat(), 'Ship': 'sidewinder'})
        self.assertEqual([m.text for m in loc_msgs], ['조종석 진입 완료, Matet, Coelho Station'])
        self.assertTrue(live_engine.message_is_current(loc_msgs[0]))

        live_engine.invalidate_official_source('journal', 'stream_lost')
        self.assertFalse(live_engine.message_is_current(loc_msgs[0]))

    def test_supercruise_exit_context_heat_warning_and_fsd_jump_arrival_safety(self):
        self._emit('journal', 'LoadGame', {
            'event': 'LoadGame', 'timestamp': self.now.isoformat(),
            'GameMode': 'Solo', 'FuelCapacity': 2.0,
        })
        self.engine.update_companion_snapshot('NavRoute', {
            'Route': [
                {'StarSystem': 'Matet', 'StarClass': 'M'},
                {'StarSystem': 'Dromi', 'StarClass': 'K'},
                {'StarSystem': 'Orna', 'StarClass': 'G'},
            ],
        })
        self.now += timedelta(seconds=2)

        self._emit('journal', 'SupercruiseDestinationDrop', {
            'event': 'SupercruiseDestinationDrop', 'timestamp': self.now.isoformat(),
            'Type': 'Coelho Station', 'Threat': 0, 'MarketID': 1,
        })
        st_ex = self._emit('journal', 'SupercruiseExit', {
            'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
            'Body': 'Coelho Station', 'BodyType': 'Station',
        })
        self.assertEqual(st_ex[0].text, 'Coelho Station 정거장 구역 도착, 도킹 요청 가능 거리 7.5킬로미터')

        self.now += timedelta(seconds=2)
        hw = self._emit('journal', 'HeatWarning', {'event': 'HeatWarning', 'timestamp': self.now.isoformat()})
        self.assertEqual(hw[0].text, '과열 경고')
        star_ex = self._emit('journal', 'SupercruiseExit', {
            'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
            'Body': 'Matet', 'BodyType': 'Star',
        })
        self.assertEqual(star_ex[0].text, 'Matet 항성 근접 비상 이탈')

        self.now += timedelta(seconds=2)
        self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 4),
            'Destination': {'System': 1, 'Body': 12, 'Name': 'Coelho Station'},
        })
        self.now += timedelta(seconds=1)
        pl_ex = self._emit('journal', 'SupercruiseExit', {
            'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
            'Body': 'Matet 3', 'BodyType': 'Planet',
        })
        self.assertIn('정거장 구역이 아닙니다', pl_ex[0].text)
        self.assertGreaterEqual(pl_ex[0].priority, 80)

        self.now += timedelta(seconds=2)
        sj = self._emit('journal', 'StartJump', {
            'event': 'StartJump', 'timestamp': self.now.isoformat(),
            'JumpType': 'Hyperspace', 'StarSystem': 'Dromi', 'StarClass': 'K',
        })
        self.assertIn('Dromi 성간 도약 시작', sj[0].text)
        self.assertIn('연료 보충 가능', sj[0].text)

        self.now += timedelta(seconds=15)
        arr = self._emit('journal', 'FSDJump', {
            'event': 'FSDJump', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Dromi', 'FuelLevel': 1.6,
        })
        self.assertIn('항성 앞 도착, X 키로 감속하세요', arr[0].text)
        self.assertIn('연료 80%', arr[0].text)
        self.assertIn('다음 경유지 Orna', arr[0].text)

        self.now += timedelta(seconds=2)
        ma = self._emit('journal', 'MissionAccepted', {
            'event': 'MissionAccepted', 'timestamp': self.now.isoformat(),
            'LocalisedName': 'Courier Job',
        })
        self.assertEqual(ma[0].text, 'Courier Job 수락 완료')
        mb = self._emit('journal', 'MarketBuy', {
            'event': 'MarketBuy', 'timestamp': self.now.isoformat(),
            'Type_Localised': 'Biowaste', 'Count': 4,
        })
        self.assertEqual(mb[0].text, 'Biowaste 4톤 구매 완료')

    def test_nav_route_companion_snapshot_end_to_end_intermediate_and_final_hop(self):
        self._emit('journal', 'LoadGame', {
            'event': 'LoadGame', 'timestamp': self.now.isoformat(),
            'GameMode': 'Solo', 'FuelCapacity': 4.0,
        })
        self.engine.update_companion_snapshot('NavRoute', {
            'Route': [
                {'StarSystem': 'Matet', 'StarClass': 'M'},
                {'StarSystem': 'Dromi', 'StarClass': 'K'},
                {'StarSystem': 'Orna', 'StarClass': 'G'},
            ],
        })
        self.now += timedelta(seconds=2)
        mid = self._emit('journal', 'FSDJump', {
            'event': 'FSDJump', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Dromi', 'FuelLevel': 3.0,
        })
        self.assertIn('연료 75%', mid[0].text)
        self.assertIn('다음 경유지 Orna, 남은 1회', mid[0].text)

        self.now += timedelta(seconds=2)
        final = self._emit('journal', 'FSDJump', {
            'event': 'FSDJump', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Orna', 'FuelLevel': 2.0,
        })
        self.assertIn('연료 50%', final[0].text)
        self.assertIn('최종 목적지 성계 도착', final[0].text)
        self.assertIn('내비게이션 패널에서 목표로 지정하세요', final[0].text)

    def test_quiet_mode_keeps_internal_state_fresh_on_verbosity_switch(self):
        self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 3), 'Pips': [4, 4, 4], 'FireGroup': 0,
        })
        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('journal', 'LoadGame', {
            'event': 'LoadGame', 'timestamp': self.now.isoformat(),
            'GameMode': 'Solo', 'FuelCapacity': 8.0,
        }, verbosity='quiet'), [])
        self.assertEqual(self.feedback._fuel_capacity, 8.0)

        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('journal', 'Location', {
            'event': 'Location', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Matet', 'StationName': 'Coelho Station',
        }, verbosity='quiet'), [])
        self.assertFalse(self.feedback._awaiting_location_after_load)

        self.now += timedelta(seconds=1)
        self._emit('journal', 'DockingGranted', {
            'event': 'DockingGranted', 'timestamp': self.now.isoformat(), 'LandingPad': 5,
        }, verbosity='quiet')
        self.assertEqual(self._emit('journal', 'Music', {
            'event': 'Music', 'timestamp': self.now.isoformat(), 'MusicTrack': 'DockingComputer',
        }, verbosity='quiet'), [])
        self.assertTrue(self.feedback._docking_computer_active)
        self.assertEqual(self._emit('journal', 'DockingCancelled', {
            'event': 'DockingCancelled', 'timestamp': self.now.isoformat(),
        }, verbosity='quiet'), [])
        self.assertIsNone(self.feedback._docking_phase)
        self.assertFalse(self.feedback._docking_computer_active)

        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 3) | (1 << 11),
            'Pips': [2, 8, 2], 'FireGroup': 1,
        }, verbosity='quiet'), [])

        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 3) | (1 << 11),
            'Pips': [2, 8, 2], 'FireGroup': 1,
        }, verbosity='verbose'), [])

        self.now += timedelta(seconds=2)
        arr = self._emit('journal', 'FSDJump', {
            'event': 'FSDJump', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Dromi', 'FuelLevel': 6.0,
        }, verbosity='normal')
        self.assertIn('연료 75%', arr[0].text)

    def test_on_status_uses_targeted_read_state_not_list_states(self):
        from unittest.mock import patch

        with patch.object(self.engine, 'list_states', side_effect=AssertionError('must not scan all states')):
            self._emit('status', 'Status', {
                'event': 'Status', 'timestamp': self.now.isoformat(),
                'Flags': (1 << 24) | (1 << 3), 'Flags2': 0, 'Pips': [4, 4, 4], 'FireGroup': 0,
            })
            self.now += timedelta(seconds=1)
            msgs = self._emit('status', 'Status', {
                'event': 'Status', 'timestamp': self.now.isoformat(),
                'Flags': (1 << 24) | (1 << 3) | (1 << 2), 'Pips': [4, 4, 4], 'FireGroup': 0,
            })
            self.assertEqual([m.text for m in msgs], ['착륙 장치 전개'])

    def test_mission_completed_deduplicated_across_engine_and_ship_feedback(self):
        from elite_access.assistive_controls import AssistiveController

        controller = AssistiveController(self.engine, mode='product')
        self.seq += 1
        obs = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', 'MissionCompleted', {
            'event': 'MissionCompleted', 'timestamp': self.now.isoformat(),
            'MissionID': 42, 'LocalisedName': 'Courier Job', 'Reward': 12500,
        })
        msgs = controller.consume(obs)
        self.assertEqual(len(msgs), 1)
        self.assertIn('미션 완료', msgs[0].text)
        self.assertIn('Courier Job', msgs[0].text)
        self.assertIn('12,500 크레딧', msgs[0].text)

    def test_collect_cargo_and_material_collected_announcements(self):
        mission_cargo = self._emit('journal', 'CollectCargo', {
            'event': 'CollectCargo', 'timestamp': self.now.isoformat(),
            'Type': 'encrypteddatastorage', 'Type_Localised': 'Encrypted Data Storage',
            'Stolen': False, 'MissionID': 1072401678,
        })
        self.assertEqual([m.text for m in mission_cargo], ['Encrypted Data Storage 화물 수거 완료, 미션 화물'])

        self.now += timedelta(seconds=1)
        stolen_cargo = self._emit('journal', 'CollectCargo', {
            'event': 'CollectCargo', 'timestamp': self.now.isoformat(),
            'Type': 'polymers', 'Type_Localised': 'Polymers',
            'Stolen': True,
        })
        self.assertEqual([m.text for m in stolen_cargo], ['Polymers 화물 수거 완료, 불법 화물'])

        self.now += timedelta(seconds=1)
        mat = self._emit('journal', 'MaterialCollected', {
            'event': 'MaterialCollected', 'timestamp': self.now.isoformat(),
            'Category': 'Manufactured', 'Name': 'salvagedalloys', 'Name_Localised': 'Salvaged Alloys', 'Count': 3,
        })
        self.assertEqual([m.text for m in mat], ['Salvaged Alloys 3개 소재 수집 완료'])

        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('journal', 'USSDrop', {
            'event': 'USSDrop', 'timestamp': self.now.isoformat(),
            'USSType': '$USS_Type_Salvage;', 'USSType_Localised': 'Degraded emissions', 'USSThreat': 0,
        }), [])
        self.now += timedelta(seconds=2)
        uss_ex = self._emit('journal', 'SupercruiseExit', {
            'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Dromi', 'Body': 'Dromi', 'BodyType': 'Star',
        })
        self.assertEqual([m.text for m in uss_ex], ['Degraded emissions 신호원 구역 진입'])
        self.now += timedelta(seconds=2)
        self.assertEqual(self._emit('journal', 'SupercruiseEntry', {
            'event': 'SupercruiseEntry', 'timestamp': self.now.isoformat(), 'StarSystem': 'Dromi',
        }), [])

    def test_star_escape_supercruise_entry_announces_factual_state(self):
        self._emit('journal', 'SupercruiseExit', {
            'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Matet', 'Body': 'Matet', 'BodyType': 'Star',
        })
        self.now += timedelta(seconds=10)
        esc = self._emit('journal', 'SupercruiseEntry', {
            'event': 'SupercruiseEntry', 'timestamp': self.now.isoformat(), 'StarSystem': 'Matet',
        })
        self.assertEqual([m.text for m in esc], ['항성 이탈 후 슈퍼크루즈 진입'])
        self.assertEqual(esc[0].key, 'ship:star_escape_supercruise')

        self.now += timedelta(seconds=10)
        self._emit('journal', 'SupercruiseExit', {
            'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
            'StarSystem': 'Matet', 'Body': 'Matet', 'BodyType': 'Star',
        })
        self.now += timedelta(seconds=2)
        self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 3) | (1 << 20),
        })
        self.now += timedelta(seconds=5)
        esc_hot = self._emit('journal', 'SupercruiseEntry', {
            'event': 'SupercruiseEntry', 'timestamp': self.now.isoformat(), 'StarSystem': 'Matet',
        })
        self.assertEqual([m.text for m in esc_hot], ['항성 이탈 후 슈퍼크루즈 진입, 과열 상태'])
        self.assertEqual(esc_hot[0].key, 'ship:star_escape_supercruise:hot')

        self.now += timedelta(seconds=5)
        hot_only = self._emit('journal', 'SupercruiseEntry', {
            'event': 'SupercruiseEntry', 'timestamp': self.now.isoformat(), 'StarSystem': 'Matet',
        })
        self.assertEqual([m.text for m in hot_only], ['과열 상태로 슈퍼크루즈 진입'])

    def test_module_damage_reboot_repair_and_ship_computer_warnings(self):
        # 1. Loadout reports 0% disabled & damaged modules using official English game module names
        loadout_payload = {
            'event': 'Loadout',
            'timestamp': self.now.isoformat(),
            'Ship': 'SideWinder',
            'Modules': [
                {'Slot': 'FrameShiftDrive', 'Item': 'int_hyperdrive_size2_class3', 'On': True, 'Health': 1.0},
                {'Slot': 'CargoHatch', 'Item': 'modularcargobaydoor', 'On': True, 'Health': 0.44},
                {'Slot': 'Slot05_Size1', 'Item': 'int_supercruiseassist', 'On': True, 'Health': 0.0},
                {'Slot': 'Slot06_Size1', 'Item': 'int_dockingcomputer_advanced', 'On': True, 'Health': 0.0},
            ],
        }
        mod_msgs = self._emit('journal', 'Loadout', loadout_payload)
        self.assertEqual(len(mod_msgs), 1)
        self.assertIn('비활성 모듈: Supercruise Assist 0% 비활성, Advanced Docking Computer 0% 비활성', mod_msgs[0].text)
        self.assertIn('손상 모듈: Cargo Hatch 44%', mod_msgs[0].text)
        self.now += timedelta(seconds=2)
        self.assertEqual(self._emit('journal', 'Loadout', {**loadout_payload, 'timestamp': self.now.isoformat()}), [])

        # 2. RebootRepair resolves slot IDs into official English module names
        self.now += timedelta(seconds=2)
        rb = self._emit('journal', 'RebootRepair', {
            'event': 'RebootRepair', 'timestamp': self.now.isoformat(),
            'Modules': ['Slot05_Size1', 'Slot06_Size1'],
        })
        self.assertEqual([m.text for m in rb], ['재부팅 수리 완료, Supercruise Assist, Advanced Docking Computer 복구'])

        # 3. AfmuRepairs & HeatDamage escalation
        self.now += timedelta(seconds=2)
        afmu = self._emit('journal', 'AfmuRepairs', {
            'event': 'AfmuRepairs', 'timestamp': self.now.isoformat(),
            'Module': '$int_hyperdrive_size2_class3_name;', 'Module_Localised': 'Frame Shift Drive',
            'FullyRepaired': True, 'Health': 1.0,
        })
        self.assertEqual([m.text for m in afmu], ['AFMU 수리 완료, Frame Shift Drive 100%'])

        self.now += timedelta(seconds=2)
        hd1 = self._emit('journal', 'HeatDamage', {'event': 'HeatDamage', 'timestamp': self.now.isoformat()})
        self.assertEqual([m.text for m in hd1], ['과열 손상이 발생하고 있습니다'])
        self.now += timedelta(seconds=2)
        hd2 = self._emit('journal', 'HeatDamage', {'event': 'HeatDamage', 'timestamp': self.now.isoformat()})
        self.assertEqual([m.text for m in hd2], ['과열 손상이 지속되고 있습니다, 모듈 비활성 여부를 확인하세요'])

        # 4. Critical ship computer journal events
        self.now += timedelta(seconds=2)
        self.assertIn('캐노피 파손', self._emit('journal', 'CockpitBreached', {'event': 'CockpitBreached', 'timestamp': self.now.isoformat()})[0].text)
        self.now += timedelta(seconds=2)
        ua = self._emit('journal', 'UnderAttack', {'event': 'UnderAttack', 'timestamp': self.now.isoformat(), 'Target': 'You'})
        self.assertEqual([m.text for m in ua], ['피격 경고'])
        self.now += timedelta(seconds=2)
        sc = self._emit('journal', 'Scanned', {'event': 'Scanned', 'timestamp': self.now.isoformat(), 'ScanType': 'Cargo'})
        self.assertEqual([m.text for m in sc], ['Cargo 스캔 감지'])
        self.now += timedelta(seconds=2)
        esc = self._emit('journal', 'EscapeInterdiction', {'event': 'EscapeInterdiction', 'timestamp': self.now.isoformat()})
        self.assertEqual([m.text for m in esc], ['인터딕션 회피 완료'])
        self.now += timedelta(seconds=2)
        sub = self._emit('journal', 'Interdicted', {'event': 'Interdicted', 'timestamp': self.now.isoformat(), 'Submitted': True})
        self.assertIn('인터딕션 항복', sub[0].text)
        self.now += timedelta(seconds=2)
        redir = self._emit('journal', 'MissionRedirected', {
            'event': 'MissionRedirected', 'timestamp': self.now.isoformat(),
            'NewDestinationSystem': 'Matet', 'NewDestinationStation': 'Coelho Station',
        })
        self.assertEqual([m.text for m in redir], ['미션 목적지 변경, Matet, Coelho Station'])

        # 5. ReceiveText filters high-signal pirate/station/police alerts speaking Message_Localised directly,
        # while ignoring commuter chatter in normal mode.
        self.now += timedelta(seconds=2)
        pirate = self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From': 'DanZ', 'Message': '$Pirate_OnStartScanCargo11;',
            'Message_Localised': 'I hope you have something good in your hold.', 'Channel': 'npc',
        })
        self.assertEqual([m.text for m in pirate], ['DanZ: I hope you have something good in your hold.'])
        self.assertGreaterEqual(pirate[0].priority, 70)

        self.now += timedelta(seconds=2)
        tres = self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From': 'Coelho Station', 'Message': '$STATION_Trespass01;',
            'Message_Localised': 'Warning: Trespass detected. Leave the station immediately.', 'Channel': 'npc',
        })
        self.assertEqual([m.text for m in tres], ['Coelho Station: Warning: Trespass detected. Leave the station immediately.'])
        self.assertGreaterEqual(tres[0].priority, 70)

        self.now += timedelta(seconds=2)
        police_ok = self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From': 'System Authority Vessel', 'Message': '$Police_ThankYouPassedStopAndSearch07;',
            'Message_Localised': 'All clear, Commander. You are free to go.', 'Channel': 'npc',
        })
        self.assertEqual([m.text for m in police_ok], ['System Authority Vessel: All clear, Commander. You are free to go.'])

        self.now += timedelta(seconds=2)
        chatter = self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText', 'timestamp': self.now.isoformat(),
            'From': 'Fred Vyse', 'Message': '$Commuter_AuthorityScan03;',
            'Message_Localised': 'Will this take long?', 'Channel': 'npc',
        })
        self.assertEqual(chatter, [])

    def test_interdiction_onset_submission_and_fsd_cooldown_escape_cue(self):
        self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 4), 'Pips': [4, 4, 4], 'FireGroup': 0,
        })
        self.now += timedelta(seconds=1)
        onset = self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 4) | (1 << 23), 'Pips': [4, 4, 4], 'FireGroup': 0,
        })
        self.assertTrue(any('파란 탈출 벡터' in m.text and 'X 키' in m.text for m in onset))
        guide = [m for m in onset if m.key == 'ship:interdiction_guidance']
        self.assertEqual(len(guide), 1)
        self.assertLess(guide[0].priority, 80)

        self.now += timedelta(seconds=2)
        sub = self._emit('journal', 'Interdicted', {
            'event': 'Interdicted', 'timestamp': self.now.isoformat(), 'Submitted': True,
        })
        self.assertIn('짧은 FSD 냉각', sub[0].text)
        self.now += timedelta(seconds=1)
        self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 18), 'Pips': [4, 4, 4], 'FireGroup': 0,
        })
        self.now += timedelta(seconds=10)
        ready = self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24), 'Pips': [4, 4, 4], 'FireGroup': 0,
        })
        self.assertEqual([m.text for m in ready], ['FSD 냉각 완료, 지금 Ctrl+J 키로 도주할 수 있습니다'])

        self.now += timedelta(seconds=2)
        self._emit('journal', 'Interdicted', {
            'event': 'Interdicted', 'timestamp': self.now.isoformat(), 'Submitted': False,
        })
        self.now += timedelta(seconds=1)
        self._emit('journal', 'Died', {'event': 'Died', 'timestamp': self.now.isoformat()})
        self.now += timedelta(seconds=2)
        self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 18), 'Pips': [4, 4, 4], 'FireGroup': 0,
        })
        self.now += timedelta(seconds=5)
        after_death = self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24), 'Pips': [4, 4, 4], 'FireGroup': 0,
        })
        self.assertFalse(any('도주' in m.text for m in after_death))

        self.now += timedelta(seconds=2)
        afmu_unk = self._emit('journal', 'AfmuRepairs', {
            'event': 'AfmuRepairs', 'timestamp': self.now.isoformat(),
            'Module': '$int_shieldcellbank_size2_class2_name;',
            'FullyRepaired': True, 'Health': 1.0,
        })
        self.assertNotIn('?', afmu_unk[0].text)
        self.assertIn('Shield Cell Bank 2D', afmu_unk[0].text)

    def test_docking_pad_loitering_warning_and_hostile_comms_are_urgent_critical(self):
        warn = self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText',
            'timestamp': self.now.isoformat(),
            'From': 'Aitkins Hub',
            'Message': '$DockingPadBlockWarningComms;',
            'Message_Localised': 'Warning. Loitering is a crime, punishable by death.',
            'Channel': 'npc',
        })
        self.assertEqual(len(warn), 1)
        self.assertGreaterEqual(warn[0].priority, 80)
        self.assertEqual(warn[0].text, 'Aitkins Hub: Warning. Loitering is a crime, punishable by death.')

        self.now += timedelta(seconds=1)
        hostile = self._emit('journal', 'ReceiveText', {
            'event': 'ReceiveText',
            'timestamp': self.now.isoformat(),
            'From': 'Aitkins Hub',
            'Message': '$DockingPadBlockHostileComms;',
            'Message_Localised': 'Station defences engaging hostile vessel.',
            'Channel': 'npc',
        })
        self.assertEqual(len(hostile), 1)
        self.assertGreaterEqual(hostile[0].priority, 85)
        self.assertEqual(hostile[0].text, 'Aitkins Hub: Station defences engaging hostile vessel.')

    def test_crime_anonymous_access_scoop_synthesis_and_station_journal_confirmations(self):
        self._emit('journal', 'LoadGame', {
            'event': 'LoadGame', 'timestamp': self.now.isoformat(),
            'GameMode': 'Solo', 'FuelCapacity': 4.0,
        })
        self.now += timedelta(seconds=1)
        self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 4), 'Fuel': {'FuelMain': 2.0, 'FuelReservoir': 0.2},
            'Pips': [4, 4, 4], 'FireGroup': 0,
        })

        # 1. Fuel scooping starts in normal mode with current fuel %
        self.now += timedelta(seconds=1)
        sc_on = self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 4) | (1 << 11),
            'Fuel': {'FuelMain': 2.0, 'FuelReservoir': 0.2},
            'Pips': [4, 4, 4], 'FireGroup': 0,
        })
        self.assertTrue(any('연료 스쿠핑 시작, 현재 연료 50%' in m.text for m in sc_on))

        self.now += timedelta(seconds=1)
        sc_full = self._emit('journal', 'FuelScoop', {
            'event': 'FuelScoop', 'timestamp': self.now.isoformat(),
            'Scooped': 2.0, 'Total': 4.0,
        })
        self.assertTrue(any('연료 보충 완료' in m.text for m in sc_full))

        # 2. CommitCrime + Docked ActiveFine Anonymous Access + PayFines/RedeemVoucher
        self.now += timedelta(seconds=1)
        crime_f = self._emit('journal', 'CommitCrime', {
            'event': 'CommitCrime', 'timestamp': self.now.isoformat(),
            'CrimeType': 'dockingMinorBlockingLandingPad', 'Fine': 200,
        })
        self.assertIn('Blocking landing pad', crime_f[0].text)
        self.assertIn('200 크레딧', crime_f[0].text)

        self.now += timedelta(seconds=1)
        crime_b = self._emit('journal', 'CommitCrime', {
            'event': 'CommitCrime', 'timestamp': self.now.isoformat(),
            'CrimeType': 'assault', 'Bounty': 400,
        })
        self.assertIn('현상금 부과', crime_b[0].text)
        self.assertIn('Assault', crime_b[0].text)

        self.now += timedelta(seconds=1)
        anon = self._emit('journal', 'Docked', {
            'event': 'Docked', 'timestamp': self.now.isoformat(),
            'StationName': 'Aitkins Hub', 'StarSystem': 'Dromi', 'ActiveFine': True,
        })
        self.assertTrue(any('익명 접근 상태' in m.text for m in anon))

        self.now += timedelta(seconds=1)
        paid = self._emit('journal', 'PayFines', {
            'event': 'PayFines', 'timestamp': self.now.isoformat(),
            'Amount': 200, 'BrokerPercentage': 25.0,
        })
        self.assertIn('200 크레딧', paid[0].text)
        self.assertIn('25%', paid[0].text)

        self.now += timedelta(seconds=1)
        redeem = self._emit('journal', 'RedeemVoucher', {
            'event': 'RedeemVoucher', 'timestamp': self.now.isoformat(),
            'Type': 'bounty', 'Amount': 12500,
        })
        self.assertEqual(redeem[0].text, 'Bounty 12,500 크레딧 수령 완료')

        # 3. Synthesis (verbatim Name), Exploration, Limpets, Outfitting, Shipyard, CargoDepot
        self.now += timedelta(seconds=1)
        syn = self._emit('journal', 'Synthesis', {
            'event': 'Synthesis', 'timestamp': self.now.isoformat(), 'Name': 'Life Support',
        })
        self.assertEqual(syn[0].text, 'Life Support 합성 완료')

        self.now += timedelta(seconds=1)
        carto = self._emit('journal', 'MultiSellExplorationData', {
            'event': 'MultiSellExplorationData', 'timestamp': self.now.isoformat(),
            'TotalEarnings': 450000, 'Bonus': 50000,
        })
        self.assertIn('450,000 크레딧', carto[0].text)
        self.assertIn('보너스 50,000 크레딧', carto[0].text)

        self.now += timedelta(seconds=1)
        drones = self._emit('journal', 'BuyDrones', {
            'event': 'BuyDrones', 'timestamp': self.now.isoformat(), 'Count': 8,
        })
        self.assertIn('림펫 8개 구매 완료', drones[0].text)

        self.now += timedelta(seconds=1)
        mod_buy = self._emit('journal', 'ModuleBuy', {
            'event': 'ModuleBuy', 'timestamp': self.now.isoformat(),
            'BuyItem': '$int_fuelscoop_size2_class5_name;', 'BuyPrice': 14200,
        })
        self.assertEqual(mod_buy[0].text, 'Fuel Scoop 2A 구매 및 장착 완료, 14,200 크레딧')

        self.now += timedelta(seconds=1)
        ship_tr = self._emit('journal', 'ShipyardTransfer', {
            'event': 'ShipyardTransfer', 'timestamp': self.now.isoformat(),
            'ShipType_Localised': 'Cobra Mk III', 'TransferTime': 300,
        })
        self.assertIn('Cobra Mk III 이송 요청 완료, 약 5분 소요', ship_tr[0].text)

        self.now += timedelta(seconds=1)
        depot = self._emit('journal', 'CargoDepot', {
            'event': 'CargoDepot', 'timestamp': self.now.isoformat(),
            'UpdateType': 'Deliver', 'ItemsDelivered': 6, 'TotalItemsToDeliver': 10,
        })
        self.assertIn('미션 화물 배달 6/10톤, 남은 4톤', depot[0].text)

    def test_english_parity_status_toggles_and_journal_events(self):
        with use_language('en'):
            self._emit('status', 'Status', {
                'event': 'Status', 'timestamp': self.now.isoformat(),
                'Flags': (1 << 24) | (1 << 3), 'Flags2': 0, 'Pips': [4, 4, 4], 'FireGroup': 0,
            })
            self.now += timedelta(seconds=1)
            toggles = self._emit('status', 'Status', {
                'event': 'Status', 'timestamp': self.now.isoformat(),
                'Flags': (1 << 24) | (1 << 2) | (1 << 27),  # shields off, gear on, analysis on
                'Flags2': 1 << 20,  # SCO active
                'Pips': [2, 8, 2], 'FireGroup': 1,
            })
            texts = [m.text for m in toggles]
            self.assertIn('Landing gear deployed', texts)
            self.assertIn('HUD analysis mode', texts)
            self.assertIn('Shields offline', texts)
            self.assertIn('Supercruise Overcharge active', texts)
            self.assertIn('Power systems 1, engines 4, weapons 1', texts)
            self.assertIn('Fire group 2', texts)

            self.now += timedelta(seconds=1)
            lg = self._emit('journal', 'LoadGame', {
                'event': 'LoadGame', 'timestamp': self.now.isoformat(),
                'GameMode': 'Open', 'FuelCapacity': 4.0,
            })
            self.assertEqual([m.text for m in lg], ['Loading Open'])

            self.now += timedelta(seconds=1)
            loc = self._emit('journal', 'Location', {
                'event': 'Location', 'timestamp': self.now.isoformat(),
                'StarSystem': 'Matet', 'StationName': 'Coelho Station',
            })
            self.assertEqual([m.text for m in loc], ['Cockpit ready, Matet, Coelho Station'])

            self.now += timedelta(seconds=1)
            syn = self._emit('journal', 'Synthesis', {
                'event': 'Synthesis', 'timestamp': self.now.isoformat(), 'Name': 'Life Support',
            })
            self.assertEqual([m.text for m in syn], ['Synthesized Life Support'])

            self.now += timedelta(seconds=1)
            crime = self._emit('journal', 'CommitCrime', {
                'event': 'CommitCrime', 'timestamp': self.now.isoformat(),
                'CrimeType': 'dockingMinorBlockingLandingPad', 'Fine': 200,
            })
            self.assertEqual(
                crime[0].text,
                'Fine incurred, Blocking landing pad, 200 credits. Pay at Administrative Contact',
            )

            self.now += timedelta(seconds=1)
            sc = self._emit('journal', 'Scanned', {
                'event': 'Scanned', 'timestamp': self.now.isoformat(), 'ScanType': 'Cargo',
            })
            self.assertEqual([m.text for m in sc], ['Cargo scan detected'])

            self.now += timedelta(seconds=1)
            redeem = self._emit('journal', 'RedeemVoucher', {
                'event': 'RedeemVoucher', 'timestamp': self.now.isoformat(),
                'Type': 'combatbond', 'Amount': 25000,
            })
            self.assertEqual([m.text for m in redeem], ['Redeemed Combat Bond, 25,000 credits'])

            self.now += timedelta(seconds=1)
            mb = self._emit('journal', 'MarketBuy', {
                'event': 'MarketBuy', 'timestamp': self.now.isoformat(),
                'Type_Localised': 'Biowaste', 'Count': 4,
            })
            self.assertEqual([m.text for m in mb], ['Bought 4 tons of Biowaste'])

            self.now += timedelta(seconds=1)
            drones = self._emit('journal', 'BuyDrones', {
                'event': 'BuyDrones', 'timestamp': self.now.isoformat(), 'Count': 1,
            })
            self.assertEqual([m.text for m in drones], ['Bought 1 limpet'])

            self.now += timedelta(seconds=1)
            loadout_en = self._emit('journal', 'Loadout', {
                'event': 'Loadout', 'timestamp': self.now.isoformat(),
                'Modules': [
                    {'Slot': 'Slot05_Size1', 'Item': 'int_supercruiseassist', 'On': True, 'Health': 0.0},
                    {'Slot': 'CargoHatch', 'Item': 'modularcargobaydoor', 'On': True, 'Health': 0.50},
                ],
            })
            self.assertEqual(
                loadout_en[0].text,
                'Disabled modules: Supercruise Assist 0% disabled, Damaged modules: Cargo Hatch 50%',
            )

            self.now += timedelta(seconds=1)
            rb_en = self._emit('journal', 'RebootRepair', {
                'event': 'RebootRepair', 'timestamp': self.now.isoformat(),
                'Modules': ['Slot05_Size1'],
            })
            self.assertEqual([m.text for m in rb_en], ['Reboot and repair complete, restored Supercruise Assist'])

            self.now += timedelta(seconds=1)
            fsd_en = self._emit('journal', 'FSDJump', {
                'event': 'FSDJump', 'timestamp': self.now.isoformat(),
                'StarSystem': 'Dromi', 'FuelLevel': 3.0,
            })
            self.assertEqual([m.text for m in fsd_en], ['Arrived at star, press X to zero throttle, Fuel 75%'])

    def test_ship_targeted_scan_stages_health_drops_and_dedup(self):
        # ScanStage 0 -> 1 -> 2 -> 3 reveals newly discovered details without repeating ship name.
        s0 = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 0, 'Ship_Localised': 'Cobra Mk III',
        })
        self.assertEqual([m.text for m in s0], ['표적 Cobra Mk III'])

        # Identical payload is deduplicated.
        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 0, 'Ship_Localised': 'Cobra Mk III',
        }), [])

        # Stage 1 reveals rank concisely without repeating Cobra Mk III.
        self.now += timedelta(seconds=1)
        s1 = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 1, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
        })
        self.assertEqual([m.text for m in s1], ['Competent'])
        self.assertNotIn('Cobra Mk III', s1[0].text)

        # Stage 2 reveals initial shields and hull.
        self.now += timedelta(seconds=1)
        s2 = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 2, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'ShieldHealth': 100.0, 'HullHealth': 100.0,
        })
        self.assertEqual([m.text for m in s2], ['보호막 100%, 선체 100%'])

        # Stage 3 reveals legal status and bounty.
        self.now += timedelta(seconds=1)
        s3 = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'Faction': 'Crimson Pirates', 'LegalStatus': 'Wanted', 'Bounty': 45000,
            'ShieldHealth': 100.0, 'HullHealth': 100.0,
        })
        self.assertEqual([m.text for m in s3], ['Wanted, 현상금 45,000 크레딧'])

        # Small shield drop (< 25%) stays silent.
        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'LegalStatus': 'Wanted', 'Bounty': 45000,
            'ShieldHealth': 82.0, 'HullHealth': 100.0,
        }), [])

        # >= 25% shield drop announces.
        self.now += timedelta(seconds=1)
        sh_drop = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'LegalStatus': 'Wanted', 'Bounty': 45000,
            'ShieldHealth': 70.0, 'HullHealth': 100.0,
        })
        self.assertEqual([m.text for m in sh_drop], ['표적 보호막 70%'])

        # Shield drops to 0% -> target shields down.
        self.now += timedelta(seconds=1)
        sh_zero = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'LegalStatus': 'Wanted', 'Bounty': 45000,
            'ShieldHealth': 0.0, 'HullHealth': 100.0,
        })
        self.assertEqual([m.text for m in sh_zero], ['표적 보호막 해제'])

        # Hull crosses 75% then jumps past 50% and 25% to 22%, then 10% to 8%.
        self.now += timedelta(seconds=1)
        h75 = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'LegalStatus': 'Wanted', 'Bounty': 45000,
            'ShieldHealth': 0.0, 'HullHealth': 74.0,
        })
        self.assertEqual([m.text for m in h75], ['표적 선체 74%'])

        self.now += timedelta(seconds=1)
        h22 = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'LegalStatus': 'Wanted', 'Bounty': 45000,
            'ShieldHealth': 0.0, 'HullHealth': 22.0,
        })
        self.assertEqual([m.text for m in h22], ['표적 선체 22%'])

        # Subsystem selection + health drop + disabled.
        self.now += timedelta(seconds=1)
        sub_sel = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'LegalStatus': 'Wanted', 'Bounty': 45000,
            'ShieldHealth': 0.0, 'HullHealth': 22.0,
            'Subsystem_Localised': 'Power Plant', 'SubsystemHealth': 90.0,
        })
        self.assertEqual([m.text for m in sub_sel], ['서브시스템 Power Plant 90퍼센트'])

        self.now += timedelta(seconds=1)
        sub_drop = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'LegalStatus': 'Wanted', 'Bounty': 45000,
            'ShieldHealth': 0.0, 'HullHealth': 22.0,
            'Subsystem_Localised': 'Power Plant', 'SubsystemHealth': 60.0,
        })
        self.assertEqual([m.text for m in sub_drop], ['Power Plant 60%'])

        self.now += timedelta(seconds=1)
        sub_zero = self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Cobra Mk III',
            'PilotName_Localised': 'Dread Pirate', 'PilotRank': 'Competent',
            'LegalStatus': 'Wanted', 'Bounty': 45000,
            'ShieldHealth': 0.0, 'HullHealth': 8.0,
            'Subsystem_Localised': 'Power Plant', 'SubsystemHealth': 0.0,
        })
        self.assertEqual([m.text for m in sub_zero], ['표적 선체 8%, Power Plant 무력화'])

        # Quiet mode stays silent while keeping state fresh.
        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('journal', 'ShipTargeted', {
            'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
            'TargetLocked': False,
        }, verbosity='quiet'), [])

        # English parity check on shield down and scan progression.
        with use_language('en'):
            self.now += timedelta(seconds=1)
            en0 = self._emit('journal', 'ShipTargeted', {
                'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
                'TargetLocked': True, 'ScanStage': 0, 'Ship_Localised': 'Viper Mk III',
            })
            self.assertEqual([m.text for m in en0], ['Target Viper Mk III'])
            self.now += timedelta(seconds=1)
            en2 = self._emit('journal', 'ShipTargeted', {
                'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
                'TargetLocked': True, 'ScanStage': 2, 'Ship_Localised': 'Viper Mk III',
                'PilotRank': 'Master', 'ShieldHealth': 100.0, 'HullHealth': 100.0,
            })
            self.assertEqual([m.text for m in en2], ['Master, Shields 100%, Hull 100%'])
            self.now += timedelta(seconds=1)
            en_down = self._emit('journal', 'ShipTargeted', {
                'event': 'ShipTargeted', 'timestamp': self.now.isoformat(),
                'TargetLocked': True, 'ScanStage': 3, 'Ship_Localised': 'Viper Mk III',
                'PilotRank': 'Master', 'LegalStatus': 'Wanted', 'Bounty': 12000,
                'ShieldHealth': 0.0, 'HullHealth': 100.0,
            })
            self.assertEqual([m.text for m in en_down], ['Wanted, Bounty 12,000 credits', 'Target shields down'])

    def test_mission_failed_deduplicated_across_engine_and_ship_feedback(self):
        from elite_access.assistive_controls import AssistiveController

        controller = AssistiveController(self.engine, mode='product')
        self.seq += 1
        obs = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', 'MissionFailed', {
            'event': 'MissionFailed', 'timestamp': self.now.isoformat(),
            'MissionID': 88, 'LocalisedName': 'Courier Job',
        })
        msgs = controller.consume(obs)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].text, '미션 실패, Courier Job')
        self.assertEqual(msgs[0].key, 'journal:MissionFailed')

        with use_language('en'):
            self.now += timedelta(seconds=1)
            self.seq += 1
            obs_en = Observation('build', 'sess', self.seq, self.now.isoformat(), 'journal', 'MissionFailed', {
                'event': 'MissionFailed', 'timestamp': self.now.isoformat(),
                'MissionID': 89, 'LocalisedName': 'Salvage Operation',
            })
            msgs_en = controller.consume(obs_en)
            self.assertEqual(len(msgs_en), 1)
            self.assertEqual(msgs_en[0].text, 'Mission failed, Salvage Operation')

    def test_supercruise_exit_planet_ring_smallbody_avoids_false_station_warning(self):
        # 1. Intentional planet drop (no destination) -> INFO neutral arrival, no false warning.
        pl = self._emit('journal', 'SupercruiseExit', {
            'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
            'Body': 'Deciat 6 A', 'BodyType': 'Planet',
        })
        self.assertEqual([m.text for m in pl], ['Deciat 6 A 천체 근처 일반 우주 진입'])
        self.assertEqual(pl[0].priority, 10)

        # 2. Intentional mining ring drop -> INFO neutral arrival.
        self.now += timedelta(seconds=2)
        self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 4),
            'Destination': {'System': 1, 'Body': 5, 'Name': 'Resource Extraction Site [High]'},
        })
        self.now += timedelta(seconds=1)
        ring = self._emit('journal', 'SupercruiseExit', {
            'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
            'Body': 'Matet 3 A Ring', 'BodyType': 'PlanetaryRing',
        })
        self.assertEqual([m.text for m in ring], ['Matet 3 A Ring 천체 근처 일반 우주 진입'])
        self.assertEqual(ring[0].priority, 10)

        # 3. Missed station drop near Planet while targeting a station -> WARNING.
        self.now += timedelta(seconds=2)
        self._emit('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 4),
            'Destination': {'System': 1, 'Body': 12, 'Name': 'Mawson Dock'},
        })
        self.now += timedelta(seconds=1)
        missed = self._emit('journal', 'SupercruiseExit', {
            'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
            'Body': 'Dromi 1', 'BodyType': 'Planet',
        })
        self.assertEqual([m.text for m in missed], ['Dromi 1 천체 근처 일반 우주 이탈, 정거장 구역이 아닙니다'])
        self.assertGreaterEqual(missed[0].priority, 80)

        # 4. English neutral arrival on SmallBody.
        with use_language('en'):
            self.now += timedelta(seconds=2)
            self._emit('status', 'Status', {
                'event': 'Status', 'timestamp': self.now.isoformat(),
                'Flags': (1 << 24) | (1 << 4),
                'Destination': {'System': 1, 'Body': 9, 'Name': 'Dromi A Belt Cluster 1'},
            })
            self.now += timedelta(seconds=1)
            sb = self._emit('journal', 'SupercruiseExit', {
                'event': 'SupercruiseExit', 'timestamp': self.now.isoformat(),
                'Body': 'Dromi A Belt Cluster 1', 'BodyType': 'SmallBody',
            })
            self.assertEqual([m.text for m in sb], ['Dropped into normal space near Dromi A Belt Cluster 1'])
            self.assertEqual(sb[0].priority, 10)

    def test_approach_settlement_touchdown_liftoff_and_repair_drone_ko_and_en(self):
        # ApproachSettlement announces, deduplicates, and arms docking state.
        st1 = self._emit('journal', 'ApproachSettlement', {
            'event': 'ApproachSettlement', 'timestamp': self.now.isoformat(),
            'Name': 'Farseer Inc', 'BodyName': 'Deciat 6 A',
        })
        self.assertEqual([m.text for m in st1], ['Farseer Inc 정착지 접근'])
        self.assertEqual(self.feedback.last_approached_settlement, 'Farseer Inc')
        self.assertTrue(self.feedback.settlement_docking_armed)

        # Duplicate settlement event stays silent.
        self.now += timedelta(seconds=1)
        self.assertEqual(self._emit('journal', 'ApproachSettlement', {
            'event': 'ApproachSettlement', 'timestamp': self.now.isoformat(),
            'Name': 'Farseer Inc',
        }), [])

        # Touchdown (player-controlled) disarms settlement docking and dedups timestamp.
        self.now += timedelta(seconds=5)
        td_ts = self.now.isoformat()
        td1 = self._emit('journal', 'Touchdown', {
            'event': 'Touchdown', 'timestamp': td_ts, 'PlayerControlled': True,
        })
        self.assertEqual([m.text for m in td1], ['지표면 착륙 완료'])
        self.assertFalse(self.feedback.settlement_docking_armed)
        self.assertEqual(self._emit('journal', 'Touchdown', {
            'event': 'Touchdown', 'timestamp': td_ts, 'PlayerControlled': True,
        }), [])

        # Touchdown (unmanned recall) and Liftoff (dismiss vs player takeoff).
        self.now += timedelta(seconds=2)
        td_recall = self._emit('journal', 'Touchdown', {
            'event': 'Touchdown', 'timestamp': self.now.isoformat(), 'PlayerControlled': False,
        })
        self.assertEqual([m.text for m in td_recall], ['호출한 함선이 지표면에 착륙했습니다'])

        self.now += timedelta(seconds=2)
        lo_dismiss = self._emit('journal', 'Liftoff', {
            'event': 'Liftoff', 'timestamp': self.now.isoformat(), 'PlayerControlled': False,
        })
        self.assertEqual([m.text for m in lo_dismiss], ['함선이 궤도로 이륙했습니다'])

        self.now += timedelta(seconds=2)
        lo_ts = self.now.isoformat()
        lo_player = self._emit('journal', 'Liftoff', {
            'event': 'Liftoff', 'timestamp': lo_ts, 'PlayerControlled': True,
        })
        self.assertEqual([m.text for m in lo_player], ['지표면 이륙 완료'])
        self.assertEqual(self._emit('journal', 'Liftoff', {
            'event': 'Liftoff', 'timestamp': lo_ts, 'PlayerControlled': True,
        }), [])

        # RepairDrone with hull, cockpit, and corrosion.
        self.now += timedelta(seconds=2)
        rd_ko = self._emit('journal', 'RepairDrone', {
            'event': 'RepairDrone', 'timestamp': self.now.isoformat(),
            'HullRepaired': 115.0, 'CockpitRepaired': 12.5, 'CorrosionRepaired': 1.0,
        })
        self.assertEqual([m.text for m in rd_ko], ['수리 림펫 완료, 선체 115, 캐노피 12.5, 부식 제거'])

        # English parity.
        with use_language('en'):
            self.now += timedelta(seconds=2)
            st_en = self._emit('journal', 'ApproachSettlement', {
                'event': 'ApproachSettlement', 'timestamp': self.now.isoformat(),
                'Name': 'Black Hide',
            })
            self.assertEqual([m.text for m in st_en], ['Approaching settlement Black Hide'])
            self.assertEqual(self.feedback.last_approached_settlement, 'Black Hide')
            self.assertTrue(self.feedback.settlement_docking_armed)

            self.now += timedelta(seconds=2)
            td_en = self._emit('journal', 'Touchdown', {
                'event': 'Touchdown', 'timestamp': self.now.isoformat(), 'PlayerControlled': True,
            })
            self.assertEqual([m.text for m in td_en], ['Touchdown on surface'])

            self.now += timedelta(seconds=2)
            td_rec_en = self._emit('journal', 'Touchdown', {
                'event': 'Touchdown', 'timestamp': self.now.isoformat(), 'PlayerControlled': False,
            })
            self.assertEqual([m.text for m in td_rec_en], ['Recalled ship has landed'])

            self.now += timedelta(seconds=2)
            lo_en = self._emit('journal', 'Liftoff', {
                'event': 'Liftoff', 'timestamp': self.now.isoformat(), 'PlayerControlled': True,
            })
            self.assertEqual([m.text for m in lo_en], ['Liftoff from surface'])

            self.now += timedelta(seconds=2)
            lo_dis_en = self._emit('journal', 'Liftoff', {
                'event': 'Liftoff', 'timestamp': self.now.isoformat(), 'PlayerControlled': False,
            })
            self.assertEqual([m.text for m in lo_dis_en], ['Ship dismissed to orbit'])

            self.now += timedelta(seconds=2)
            rd_en = self._emit('journal', 'RepairDrone', {
                'event': 'RepairDrone', 'timestamp': self.now.isoformat(),
                'HullRepaired': 240.0, 'CorrosionRepaired': 1.0,
            })
            self.assertEqual([m.text for m in rd_en], ['Repair limpet complete, hull 240, corrosion cleared'])

    def test_nav_route_plotted_and_cleared_announcements_ko_en(self):
        route_2hop = [
            {'StarSystem': 'Dromi'},
            {'StarSystem': 'Tarnkappe'},
            {'StarSystem': 'Matet'},
        ]
        route_1hop = [
            {'StarSystem': 'Dromi'},
            {'StarSystem': 'Sharur'},
        ]
        for lang, exp_2, exp_1, exp_clr in (
            (
                'ko',
                '경로 설정 완료, 목적지 성계 Matet, 2회 점프, 다음 경유지 Tarnkappe',
                '경로 설정 완료, 목적지 성계 Sharur, 1회 점프',
                '항로가 해제되었습니다',
            ),
            (
                'en',
                'Route plotted to star system Matet, 2 jumps, Next hop Tarnkappe',
                'Route plotted to star system Sharur, 1 jump',
                'Route cleared',
            ),
        ):
            with self.subTest(lang=lang), use_language(lang):
                self.engine.update_companion_snapshot('NavRoute', {'event': 'NavRoute', 'Route': route_2hop})
                self.now += timedelta(seconds=1)
                m2 = self._emit('journal', 'NavRoute', {'event': 'NavRoute', 'timestamp': self.now.isoformat()})
                self.assertEqual([m.text for m in m2], [exp_2])

                self.engine.update_companion_snapshot('NavRoute', {'event': 'NavRoute', 'Route': route_1hop})
                self.now += timedelta(seconds=1)
                m1 = self._emit('journal', 'NavRoute', {'event': 'NavRoute', 'timestamp': self.now.isoformat()})
                self.assertEqual([m.text for m in m1], [exp_1])

                self.engine.update_companion_snapshot('NavRoute', {'event': 'NavRoute', 'Route': []})
                self.now += timedelta(seconds=1)
                mc = self._emit('journal', 'NavRouteClear', {'event': 'NavRouteClear', 'timestamp': self.now.isoformat()})
                self.assertEqual([m.text for m in mc], [exp_clr])


if __name__ == '__main__':
    unittest.main()
