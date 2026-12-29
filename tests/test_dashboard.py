"""Tests for the '/' modal dashboard (read-only status + explicit ship system controls)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from elite_access.accessibility import AccessibilityEngine
from elite_access.dashboard import (
    ShipDashboard, VK_OEM_2, format_module_label, resolve_dashboard_toggle_binding,
)
from elite_access.i18n import use_language
from elite_access.protocol import Observation


def _sample_bindings(include_night_vision: bool = False) -> dict:
    ship_actions = {
        'LandingGearToggle': [{'key': 'Key_L', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
        'DeployHardpointToggle': [{'key': 'Key_U', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
        'ToggleCargoScoop': [{'key': 'Key_Home', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
        'ToggleFlightAssist': [{'key': 'Key_Z', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
        'PlayerHUDModeToggle': [{'key': 'Key_M', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
        'ShipSpotLightToggle': [{'key': 'Key_Insert', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
        'CycleFireGroupNext': [{'key': 'Key_N', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
        'HyperSuperCombination': [{'key': 'Key_J', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
        'HumanoidWalkButton': [{'key': 'Key_Slash', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'}],
    }
    if include_night_vision:
        ship_actions['NightVisionToggle'] = [{'key': 'Key_V', 'modifiers': ['Key_LeftAlt'], 'preset': 'Custom', 'binding_slot': 'primary'}]
    return {
        'confirmed': True,
        'actions_by_context': {
            'general': ship_actions,
            'ship': ship_actions,
            'srv': ship_actions,
            'on_foot': ship_actions,
        },
    }


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(use_language('ko'))
        self.now = datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc)
        self.seq = 0
        self.engine = AccessibilityEngine(now=lambda: self.now)
        self.dash = ShipDashboard(self.engine, bindings=_sample_bindings())

    def _obs(self, source, kind, payload):
        self.seq += 1
        return Observation('build', 'sess', self.seq, self.now.isoformat(), source, kind, payload)

    def test_toggle_key_conflict_detection_ship_vs_on_foot(self):
        b = _sample_bindings()
        self.assertEqual(resolve_dashboard_toggle_binding(b, 'ship'), (VK_OEM_2, False))
        self.assertEqual(resolve_dashboard_toggle_binding(b, 'on_foot'), (VK_OEM_2, True))

    def test_browsing_and_quick_read_are_strictly_read_only(self):
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 2) | (1 << 3),
            'Pips': [4, 6, 2], 'FireGroup': 0,
            'Fuel': {'FuelMain': 10.5, 'FuelReservoir': 0.5}, 'Cargo': 8,
        }))
        self.engine.update_companion_snapshot('Cargo', {
            'event': 'Cargo', 'timestamp': self.now.isoformat(),
            'Inventory': [{'Name_Localised': 'Gold', 'Count': 8, 'Stolen': 0}],
        })
        opened = self.dash.open()
        self.assertTrue(self.dash.is_open)
        self.assertIsNone(opened.action)
        self.assertIn('대시보드 열림', opened.messages[0].text)

        for cmd in ('down', 'up', 'quick:fuel', 'quick:shields', 'quick:pips',
                    'quick:systems', 'quick:cargo', 'quick:warnings', 'quick:help'):
            res = self.dash.handle_command(cmd)
            self.assertIsNone(res.action)
            self.assertTrue(res.messages)

        self.assertIn('10.5톤', self.dash.handle_command('quick:fuel').messages[0].text)
        self.assertIn('Gold 8톤', self.dash.handle_command('quick:cargo').messages[0].text)
        # Continuous shield remains honestly unknown alongside boolean shields_up.
        shield_msg = self.dash.handle_command('quick:shields').messages[0].text
        self.assertIn('켜짐', shield_msg)
        self.assertIn('확인 불가', shield_msg)

    def test_docking_denied_reason_is_plain_and_noreason_is_left_out_ko_en(self):
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(), 'Flags': 1 << 24,
        }))
        self.dash.open()
        for code, ko, en in (
            ('NoSpace', '도킹 거부됨, 사유 빈 착륙 패드 없음', 'Docking denied, reason no free landing pad'),
            ('BrandNewCode', '도킹 거부됨, 사유 BrandNewCode', 'Docking denied, reason BrandNewCode'),
            ('NoReason', '도킹 거부됨', 'Docking denied'),
        ):
            self.now += timedelta(seconds=1)
            self.engine.consume(self._obs('journal', 'DockingDenied', {
                'event': 'DockingDenied', 'timestamp': self.now.isoformat(), 'Reason': code,
            }))
            for lang, expected, word in (('ko', ko, '사유'), ('en', en, 'reason')):
                with self.subTest(code=code, lang=lang), use_language(lang):
                    text = self.dash.handle_command('quick:location').messages[0].text
                    self.assertIn(expected, text)
                    self.assertEqual(word in text, code != 'NoReason')

    def test_explicit_ship_system_control_dispatches_verified_binding_or_reports_unbound(self):
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24),
        }))
        self.dash.open()
        # Move right once from 'summary' -> 'controls' category; first item is LandingGearToggle (Key_L).
        cat_res = self.dash.handle_command('right')
        self.assertIn('함선 제어', cat_res.messages[0].text)
        self.assertIn('착륙 장치', cat_res.messages[0].text)
        self.assertIsNone(cat_res.action)

        act_res = self.dash.handle_command('activate')
        self.assertIsNotNone(act_res.action)
        self.assertEqual(act_res.action.action_name, 'LandingGearToggle')
        self.assertEqual(act_res.action.key, 'Key_L')
        self.assertEqual(act_res.action.modifiers, ())

        # Navigate down to NightVisionToggle (index 6), which is unbound in default bindings.
        for _ in range(6):
            self.dash.handle_command('down')
        unbound_res = self.dash.handle_command('activate')
        self.assertIsNone(unbound_res.action)
        self.assertIn('지정되어 있지 않습니다', unbound_res.messages[0].text)

        # When NightVisionToggle is bound (Alt+V), activation returns that exact binding.
        self.dash.set_bindings(_sample_bindings(include_night_vision=True))
        bound_res = self.dash.handle_command('activate')
        self.assertIsNotNone(bound_res.action)
        self.assertEqual(bound_res.action.key, 'Key_V')
        self.assertEqual(bound_res.action.modifiers, ('Key_LeftAlt',))

        closed = self.dash.close()
        self.assertFalse(self.dash.is_open)
        self.assertIn('대시보드 닫힘', closed.messages[0].text)

    def test_balance_survives_loadgame_then_status_change_and_modules_read_loadout_and_moduleinfo(self):
        from datetime import timedelta
        clock = [datetime(2026, 11, 28, 2, 22, 0, tzinfo=timezone.utc)]
        engine = AccessibilityEngine(now=lambda: clock[0])
        dash = ShipDashboard(engine, bindings=_sample_bindings())
        seq = [0]

        def obs(source, kind, payload):
            seq[0] += 1
            return Observation('build', 'sess', seq[0], clock[0].isoformat(), source, kind, payload)

        # 1. Login LoadGame records starting balance (21,127 Cr)
        engine.consume(obs('journal', 'LoadGame', {
            'event': 'LoadGame', 'timestamp': clock[0].isoformat(),
            'Ship': 'SideWinder', 'Credits': 21127,
        }))
        engine.consume(obs('journal', 'Loadout', {
            'event': 'Loadout', 'timestamp': clock[0].isoformat(),
            'Ship': 'SideWinder',
            'Modules': [
                {'Slot': 'FrameShiftDrive', 'Item': 'int_hyperdrive_size2_class2', 'On': True, 'Health': 1.0},
                {'Slot': 'Slot04_Size1', 'Item': 'int_cargorack_size1_class1', 'On': True, 'Health': 1.0},
                {'Slot': 'Slot06_Size1', 'Item': 'int_dockingcomputer_advanced', 'On': True, 'Health': 1.0},
                {'Slot': 'PaintJob', 'Item': 'paintjob_sidewinder_default', 'On': True},
            ],
        }))
        # 2. Later Status.json updates Balance to 39,798 Cr after mission reward
        clock[0] = clock[0] + timedelta(seconds=30)
        engine.consume(obs('status', 'Status', {
            'event': 'Status', 'timestamp': clock[0].isoformat(),
            'Flags': (1 << 24) | 1, 'Balance': 39798, 'LegalState': 'Clean',
        }))
        # 3. Even 2 minutes later (Status.json stale > 5s while docked), balance MUST NOT conflict!
        clock[0] = clock[0] + timedelta(seconds=120)
        bal_entry = engine.read_state('commander.balance')
        self.assertEqual(bal_entry.value, 39798.0)
        self.assertNotIn(bal_entry.status, ('unknown', 'conflict'))

        dash.open()
        dash.handle_command('right')  # controls
        dash.handle_command('right')  # ship
        # Navigate to item 6 (ship.modules) and item 7 (ship.balance)
        for _ in range(5):
            res_mod = dash.handle_command('down')
        self.assertIn('장착 모듈', res_mod.messages[0].text)
        self.assertIn('모듈 3개 중 3개 켜짐', res_mod.messages[0].text)
        detail = dash.handle_command('activate').messages[0].text
        self.assertIn('Frame Shift Drive 2D 켜짐', detail)
        self.assertIn('Cargo Rack 1E 켜짐', detail)
        self.assertIn('Advanced Docking Computer 켜짐', detail)

        res_bal = dash.handle_command('down')
        self.assertIn('보유 크레딧: 39,798 크레딧', res_bal.messages[0].text)

        # 4. Fallback to ModulesInfo companion JSON (no 'On' field) counts Power > 0 accurately
        engine._loadout_modules.clear()
        engine.update_companion_snapshot('ModulesInfo', {
            'event': 'ModuleInfo',
            'timestamp': clock[0].isoformat(),
            'Modules': [
                {'Slot': 'MainEngines', 'Item': 'int_engine_size2_class1', 'Power': 2.0, 'Priority': 2},
                {'Slot': 'Slot04_Size1', 'Item': 'int_cargorack_size1_class1', 'Power': 0.0},
            ],
        })
        res_fallback = dash.handle_command('up')
        self.assertIn('모듈 2개 (전력 사용 1개', res_fallback.messages[0].text)
        detail_fb = dash.handle_command('activate').messages[0].text
        self.assertIn('Thrusters 2E 2MW', detail_fb)

    def test_focus_radar_panel_closes_dashboard_on_activate(self):
        bindings = _sample_bindings()
        bindings['actions_by_context']['ship']['FocusRadarPanel'] = [
            {'key': 'Key_3', 'modifiers': [], 'preset': 'KeyboardMouseOnly', 'binding_slot': 'primary'},
        ]
        self.dash.set_bindings(bindings)
        self.dash.open()
        self.dash.handle_command('right')  # controls
        # ctrl.panel_role is the last item in _CONTROLLABLE_SPECS -> press 'up' once to wrap to it.
        moved = self.dash.handle_command('up')
        self.assertIn('역할 패널 열기', moved.messages[0].text)

        res = self.dash.handle_command('activate')
        self.assertIsNotNone(res.action)
        self.assertEqual(res.action.action_name, 'FocusRadarPanel')
        self.assertEqual(res.action.key, 'Key_3')
        self.assertIs(res.opened, False)
        self.assertFalse(self.dash.is_open)
        self.assertIn('대시보드 닫힘', res.messages[0].text)

    def test_quick_read_calls_list_states_once_and_skips_modules_info_when_loadout_present(self):
        from unittest.mock import patch

        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 3),
        }))
        self.engine.consume(self._obs('journal', 'Loadout', {
            'event': 'Loadout', 'timestamp': self.now.isoformat(),
            'Ship': 'SideWinder',
            'Modules': [
                {'Slot': 'FrameShiftDrive', 'Item': 'int_hyperdrive_size2_class2', 'On': True},
            ],
        }))
        self.dash.open()

        orig_list_states = self.engine.list_states
        for topic in ('location', 'target', 'navigation', 'cargo', 'missions', 'warnings', 'comms', 'position'):
            calls = []
            def counting_list_states(context=None):
                calls.append(context)
                return orig_list_states(context)
            with patch.object(self.engine, 'list_states', side_effect=counting_list_states):
                self.dash.handle_command(f'quick:{topic}')
            self.assertEqual(len(calls), 1, f'quick:{topic} called list_states {len(calls)} times')

        # When loadout_modules is non-empty, building 'ship' tab must not fetch ModulesInfo companion snapshot.
        orig_companion = self.engine.companion_snapshot
        fetched = []
        def tracking_companion(kind):
            fetched.append(kind)
            return orig_companion(kind)
        with patch.object(self.engine, 'companion_snapshot', side_effect=tracking_companion):
            self.dash._build_category_items('ship')
        self.assertNotIn('ModulesInfo', fetched)

    def test_damaged_and_disabled_modules_surfaced_in_modules_and_warnings_and_cleared_on_repair(self):
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 3),
        }))
        self.engine.consume(self._obs('journal', 'Loadout', {
            'event': 'Loadout', 'timestamp': self.now.isoformat(),
            'Ship': 'SideWinder',
            'Modules': [
                {'Slot': 'FrameShiftDrive', 'Item': 'int_hyperdrive_size2_class3', 'On': True, 'Health': 1.0},
                {'Slot': 'CargoHatch', 'Item': 'modularcargobaydoor', 'On': True, 'Health': 0.44},
                {'Slot': 'Slot05_Size1', 'Item': 'int_supercruiseassist', 'On': True, 'Health': 0.0},
                {'Slot': 'Slot06_Size1', 'Item': 'int_dockingcomputer_advanced', 'On': True, 'Health': 0.0},
            ],
        }))

        sum_items = {it.id: it for it in self.dash._build_category_items('summary')}
        self.assertIn('비활성 모듈:', sum_items['sum.warnings'].value_text)
        self.assertIn('Advanced Docking Computer 0% 비활성', sum_items['sum.warnings'].value_text)
        self.assertIn('손상 모듈: Cargo Hatch 44%', sum_items['sum.warnings'].value_text)

        ship_items = {it.id: it for it in self.dash._build_category_items('ship')}
        self.assertIn('비활성 2개', ship_items['ship.modules'].value_text)
        self.assertIn('손상 1개(Cargo Hatch 44%)', ship_items['ship.modules'].value_text)
        self.assertTrue(ship_items['ship.modules'].detail_text.startswith('Cargo Hatch 44%'))
        self.assertIn('Supercruise Assist 0% 비활성', ship_items['ship.modules'].detail_text)
        self.assertIn('Advanced Docking Computer 0% 비활성', ship_items['ship.modules'].detail_text)

        # RebootRepair brings 0% slots back online (no longer 0% disabled)
        self.now += timedelta(seconds=10)
        self.engine.consume(self._obs('journal', 'RebootRepair', {
            'event': 'RebootRepair', 'timestamp': self.now.isoformat(),
            'Modules': ['Slot05_Size1', 'Slot06_Size1'],
        }))
        sum_after_reboot = {it.id: it for it in self.dash._build_category_items('summary')}
        self.assertNotIn('비활성 모듈', sum_after_reboot['sum.warnings'].value_text)
        self.assertIn('손상 모듈:', sum_after_reboot['sum.warnings'].value_text)

        # RepairAll clears all damaged module warnings
        self.now += timedelta(seconds=10)
        self.engine.consume(self._obs('journal', 'RepairAll', {
            'event': 'RepairAll', 'timestamp': self.now.isoformat(), 'Cost': 831,
        }))
        sum_after_repair = {it.id: it for it in self.dash._build_category_items('summary')}
        self.assertEqual(sum_after_repair['sum.warnings'].value_text, '활성 경고 없음')

    def test_runtime_module_faults_ship_messages_and_quick_read_hud_vitals(self):
        from native.hubs.scaleform.models import HudTelemetrySnapshot

        faults = ['FSD 오작동', '슈퍼크루즈 보조 비활성']
        msgs = ['과열 손상 발생 중', '슈퍼크루즈 보조 비활성화 경고']
        dash = ShipDashboard(
            self.engine,
            runtime_module_faults_getter=lambda: tuple(faults),
            ship_messages_getter=lambda: tuple(msgs),
        )
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 3),
        }))
        dash.set_hud_snapshot(HudTelemetrySnapshot(
            shield_text='92%', hull_text='84%', heat_text='61%', validated=True,
        ))
        sum_items = {it.id: it for it in dash._build_category_items('summary')}
        self.assertIn('실시간 모듈 이상: FSD 오작동, 슈퍼크루즈 보조 비활성', sum_items['sum.warnings'].value_text)
        tgt_items = {it.id: it for it in dash._build_category_items('target')}
        self.assertEqual(tgt_items['tgt.ship_computer'].value_text, '슈퍼크루즈 보조 비활성화 경고')
        self.assertIn('과열 손상 발생 중', tgt_items['tgt.ship_computer'].detail_text)
        # Quick-read S and H must reflect live HUD snapshot shield/hull/heat!
        self.assertIn('92%', dash._quick_read('shields'))
        self.assertIn('84%', dash._quick_read('hull_heat'))
        self.assertIn('61%', dash._quick_read('hull_heat'))

    def test_planetary_hotkeys_left_alt_only_and_nav_orbital_item(self):
        from elite_access.dashboard_input import DashboardKeyGate
        from native.hubs.scaleform.models import OrbitalHudSnapshot

        gate = DashboardKeyGate()
        # Left Alt + P -> hud:planetary_status, Left Alt + A -> hud:attitude_beacon
        self.assertFalse(gate.handle_key(0xA4, True))  # Left Alt down
        self.assertTrue(gate.handle_key(ord('P'), True))
        self.assertTrue(gate.handle_key(ord('P'), False))
        self.assertTrue(gate.handle_key(ord('A'), True))
        self.assertTrue(gate.handle_key(ord('A'), False))
        self.assertFalse(gate.handle_key(0xA4, False))

        cmds = []
        while not gate.commands.empty():
            cmds.append(gate.commands.get())
        self.assertEqual(cmds, ['hud:planetary_status', 'hud:attitude_beacon'])

        # Right Alt + P/A must NEVER be intercepted (Hangul toggle safety)
        self.assertFalse(gate.handle_key(0xA5, True))
        self.assertFalse(gate.handle_key(ord('P'), True))
        self.assertFalse(gate.handle_key(ord('A'), True))
        self.assertTrue(gate.commands.empty())

        # Dashboard navigation category shows nav.orbital when active
        orb = OrbitalHudSnapshot(
            active=True, pitch_deg=-10.5, roll_deg=176.7, heading_deg=40.0,
            altitude_text='165m', gravity_g=0.41, validated=True,
        )
        dash = ShipDashboard(self.engine, orbital_snapshot_getter=lambda: orb)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | (1 << 16) | (1 << 21),
            'BodyName': 'Dromi 3 a', 'Altitude': 165, 'Heading': 40,
            'Latitude': 3.96, 'Longitude': -73.35,
        }))
        nav_items = {it.id: it for it in dash._build_category_items('navigation')}
        self.assertIn('nav.orbital', nav_items)
        self.assertIn('Dromi 3 a', nav_items['nav.orbital'].value_text)
        self.assertIn('기체 뒤집힘 왼쪽으로 롤 177도', nav_items['nav.orbital'].value_text)

    def test_dashboard_preserves_official_legal_state_and_surfaces_wanted_warning(self):
        dash = ShipDashboard(self.engine)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24), 'LegalState': 'Clean',
        }))
        ship_clean = {it.id: it for it in dash._build_category_items('ship')}
        self.assertEqual(ship_clean['ship.legal'].value_text, 'Clean')
        tgt_clean = {it.id: it for it in dash._build_category_items('target')}
        self.assertEqual(tgt_clean['tgt.warnings'].value_text, '없음')

        self.now += timedelta(seconds=1)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24), 'LegalState': 'Wanted',
        }))
        ship_wanted = {it.id: it for it in dash._build_category_items('ship')}
        self.assertEqual(ship_wanted['ship.legal'].value_text, 'Wanted')
        tgt_wanted = {it.id: it for it in dash._build_category_items('target')}
        self.assertIn('법적 상태: Wanted', tgt_wanted['tgt.warnings'].value_text)

        self.now += timedelta(seconds=1)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24), 'LegalState': 'IllegalCargo',
        }))
        ship_illegal = {it.id: it for it in dash._build_category_items('ship')}
        self.assertEqual(ship_illegal['ship.legal'].value_text, 'Illegal Cargo')
        tgt_illegal = {it.id: it for it in dash._build_category_items('target')}
        self.assertIn('법적 상태: Illegal Cargo', tgt_illegal['tgt.warnings'].value_text)

    def test_english_parity_and_structured_control_flow_branches(self):
        from native.hubs.scaleform.models import HudTelemetrySnapshot

        with use_language('en'):
            dash = ShipDashboard(
                self.engine,
                bindings=_sample_bindings(),
                runtime_module_faults_getter=lambda: ('FSD malfunction',),
            )
            self.engine.consume(self._obs('status', 'Status', {
                'event': 'Status', 'timestamp': self.now.isoformat(),
                'Flags': (1 << 24) | (1 << 2) | (1 << 3),
                'Flags2': (1 << 22),  # NpcCrewActive without ship model/name
                'Pips': [4, 6, 2], 'FireGroup': 0,
                'Fuel': {'FuelMain': 10.5, 'FuelReservoir': 0.5},
                'Cargo': 8, 'Balance': 39798, 'LegalState': 'Wanted',
            }))
            self.engine.update_companion_snapshot('Cargo', {
                'event': 'Cargo', 'timestamp': self.now.isoformat(),
                'Inventory': [{'Name_Localised': 'Gold', 'Count': 8, 'Stolen': 0}],
            })
            # Reverse speed + HUD target fallback while destination is unavailable
            dash.set_hud_snapshot(HudTelemetrySnapshot(
                speed_text='45', throttle_desired=-0.5,
                target_name='Coelho Station', target_distance='4.2km',
                validated=True,
            ))

            opened = dash.open()
            self.assertIn('Dashboard opened. Summary.', opened.messages[0].text)
            self.assertIn('1 of 6', opened.messages[0].text)

            sum_items = {it.id: it for it in dash._build_category_items('summary')}
            # Structured ship_parts check: no "Unavailable, NPC crew active"
            self.assertEqual(sum_items['sum.ship'].value_text, 'NPC crew active')
            # Structured reverse check: does not double-prefix "Speed " on reverse speed
            self.assertNotIn('Speed ', sum_items['sum.flight'].value_text)

            ship_items = {it.id: it for it in dash._build_category_items('ship')}
            # Structured has_mods check: no ", Unavailable" appended when no loadout/ModulesInfo
            self.assertEqual(ship_items['ship.modules'].value_text, 'Live faults: FSD malfunction')
            self.assertEqual(ship_items['ship.legal'].value_text, 'Wanted')
            self.assertEqual(ship_items['ship.balance'].value_text, '39,798 credits')

            nav_items = {it.id: it for it in dash._build_category_items('navigation')}
            # Structured dest_available check: uses HUD target_name cleanly in EN mode
            self.assertEqual(nav_items['nav.destination'].value_text, 'Coelho Station, distance 4.2km')

            tgt_items = {it.id: it for it in dash._build_category_items('target')}
            self.assertIn('Legal state: Wanted', tgt_items['tgt.warnings'].value_text)

            # Quick reads in English
            self.assertIn('10.5 tons', dash.handle_command('quick:fuel').messages[0].text)
            self.assertIn('Gold 8 tons', dash.handle_command('quick:cargo').messages[0].text)
            self.assertIn('Dashboard help.', dash.handle_command('quick:help').messages[0].text)
            self.assertIn('Ship systems:', dash.handle_command('quick:systems').messages[0].text)

            # Controls in English (including NVDA Insert warning and unbound notice)
            cat_res = dash.handle_command('right')
            self.assertIn('Ship Controls.', cat_res.messages[0].text)
            self.assertIn('Landing gear:', cat_res.messages[0].text)
            ctrl_items = {it.id: it for it in dash._build_category_items('controls')}
            self.assertIn('NVDA modifier key', ctrl_items['ctrl.lights'].value_text)
            self.assertIn('Unbound', ctrl_items['ctrl.night_vision'].value_text)

            # Official English module names & English module summary
            self.assertEqual(format_module_label({'Item': 'int_hyperdrive_size2_class2'}), 'Frame Shift Drive 2D')
            self.assertEqual(format_module_label({'Item': 'int_repairer_size3_class5'}), 'Auto Field-Maintenance Unit 3A')
            self.assertEqual(format_module_label({'Item': 'hpt_plasmapointdefence_tiny'}), 'Point Defence')
            self.engine.consume(self._obs('journal', 'Loadout', {
                'event': 'Loadout', 'timestamp': self.now.isoformat(),
                'Ship': 'SideWinder',
                'Modules': [
                    {'Slot': 'FrameShiftDrive', 'Item': 'int_hyperdrive_size2_class2', 'On': True, 'Health': 1.0},
                    {'Slot': 'Slot05_Size1', 'Item': 'int_supercruiseassist', 'On': False, 'Health': 0.0},
                ],
            }))
            ship_en_mods = {it.id: it for it in dash._build_category_items('ship')}['ship.modules']
            self.assertIn('1 of 2 modules powered', ship_en_mods.value_text)
            self.assertIn('1 disabled (Supercruise Assist 0% disabled)', ship_en_mods.value_text)
            self.assertIn('Frame Shift Drive 2D powered', ship_en_mods.detail_text)

            closed = dash.close()
            self.assertEqual(closed.messages[0].text, 'Dashboard closed')

    def test_summary_and_navigation_preserve_last_known_supercruise_after_ttl(self):
        for lang, sc_label, normal_label, sca_label in (
            ('ko', '슈퍼크루즈', '일반 비행 또는 대기', '슈퍼크루즈 어시스트'),
            ('en', 'Supercruise', 'Normal flight or idle', 'Supercruise Assist'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                now = [datetime(2026, 12, 4, 9, 27, 0, tzinfo=timezone.utc)]
                engine = AccessibilityEngine(now=lambda: now[0])
                dash = ShipDashboard(engine)
                engine.consume(Observation(
                    'b' * 64, 'run', 1, now[0].isoformat(), 'status', 'Status',
                    {'event': 'Status', 'timestamp': now[0].isoformat(), 'Flags': (1 << 24) | (1 << 4),
                     'Flags2': 1 << 21, 'GuiFocus': 0},
                ))
                # Advance past 5s snapshot TTL so flight.supercruise becomes last_known (not invalidated).
                now[0] += timedelta(seconds=12)
                sum_items = {it.id: it for it in dash._build_category_items('summary')}
                self.assertIn(sc_label, sum_items['sum.flight'].value_text)
                self.assertNotIn(normal_label, sum_items['sum.flight'].value_text)
                nav_items = {it.id: it for it in dash._build_category_items('navigation')}
                self.assertIn(sca_label, nav_items['nav.fsd'].value_text)

                # Invalidated status must not falsely claim Supercruise or Supercruise Assist.
                engine.invalidate_official_source('status', 'invalid_status_snapshot')
                sum_after_inv = {it.id: it for it in dash._build_category_items('summary')}
                self.assertNotIn(sc_label, sum_after_inv['sum.flight'].value_text)
                nav_after_inv = {it.id: it for it in dash._build_category_items('navigation')}
                self.assertNotIn(sca_label, nav_after_inv['nav.fsd'].value_text)

    def test_missions_quick_read_prefers_localised_name_and_humanizes_raw_journal_keys(self):
        # 1. MissionAccepted carries LocalisedName; subsequent Missions snapshot omits it.
        self.engine.consume(self._obs('journal', 'MissionAccepted', {
            'event': 'MissionAccepted', 'timestamp': self.now.isoformat(),
            'MissionID': 101, 'Name': 'Mission_Courier',
            'LocalisedName': 'Boom Data Delivery',
        }))
        self.now += timedelta(seconds=1)
        self.engine.consume(self._obs('journal', 'Missions', {
            'event': 'Missions', 'timestamp': self.now.isoformat(),
            'Active': [
                {'MissionID': 101, 'Name': 'Mission_Courier_name', 'PassengerMission': False},
                {'MissionID': 102, 'Name': 'Mission_Courier_name', 'PassengerMission': False},
                {'MissionID': 103, 'Name': '$Mission_Delivery_Boom_name;', 'PassengerMission': False},
                {'MissionID': 104, 'Name': 'Mission_PassengerBulk_name', 'Name_Localised': 'Transport Tourists'},
            ],
        }))
        self.dash.open()

        for lang, count_prefix in (('ko', '4건:'), ('en', '4 missions:')):
            with self.subTest(lang=lang), use_language(lang):
                text = self.dash.handle_command('quick:missions').messages[0].text
                self.assertIn(count_prefix, text)
                self.assertIn('Boom Data Delivery', text)
                self.assertIn('Courier', text)
                self.assertIn('Delivery Boom', text)
                self.assertIn('Transport Tourists', text)
                self.assertNotIn('Mission_Courier_name', text)
                self.assertNotIn('$Mission_', text)

    def test_dashboard_help_lists_all_active_left_alt_shortcuts_in_ko_and_en(self):
        from elite_access.dashboard_input import FLIGHT_HOTKEY_MAP

        self.dash.open()
        with use_language('ko'):
            help_ko = self.dash.handle_command('quick:help').messages[0].text
            for letter in FLIGHT_HOTKEY_MAP:
                self.assertIn(f'왼쪽 Alt+{letter.upper()}', help_ko)
        with use_language('en'):
            help_en = self.dash.handle_command('quick:help').messages[0].text
            for letter in FLIGHT_HOTKEY_MAP:
                self.assertIn(f'Left Alt+{letter.upper()}', help_en)

    def test_summary_docked_not_masked_by_invalidated_peer_journal_source_ko_en(self):
        self.engine.consume(self._obs('journal', 'Docked', {
            'event': 'Docked', 'timestamp': self.now.isoformat(),
            'StationName': 'Mawson Dock', 'StarSystem': 'Dromi',
        }))
        self.engine.invalidate_official_source('journal', 'journal_rotated')
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': 1, 'Flags2': 0, 'GuiFocus': 0,
        }))

        for lang, expected_docked, expected_idle in (
            ('ko', '도킹됨', '일반 비행 또는 대기'),
            ('en', 'Docked', 'Normal flight or idle'),
        ):
            with self.subTest(lang=lang, phase='current'), use_language(lang):
                items = {it.id: it.value_text for it in self.dash._build_category_items('summary')}
                self.assertIn(expected_docked, items['sum.flight'])
                self.assertNotIn(expected_idle, items['sum.flight'])

        # Quiet TTL expiry on status (not invalidated) still preserves Docked despite invalidated journal peer.
        self.now = self.now + timedelta(seconds=12)
        for lang, expected_docked in (('ko', '도킹됨'), ('en', 'Docked')):
            with self.subTest(lang=lang, phase='last_known'), use_language(lang):
                items = {it.id: it.value_text for it in self.dash._build_category_items('summary')}
                self.assertIn(expected_docked, items['sum.flight'])

        # Once status itself is invalidated, Docked is no longer reported.
        self.engine.invalidate_official_source('status', 'invalid_status_snapshot')
        for lang, expected_docked, expected_idle in (
            ('ko', '도킹됨', '일반 비행 또는 대기'),
            ('en', 'Docked', 'Normal flight or idle'),
        ):
            with self.subTest(lang=lang, phase='status_invalidated'), use_language(lang):
                items = {it.id: it.value_text for it in self.dash._build_category_items('summary')}
                self.assertNotIn(expected_docked, items['sum.flight'])
                self.assertIn(expected_idle, items['sum.flight'])

    def test_native_ram_fuel_values_round_cleanly_without_float32_noise_ko_and_en(self):
        from types import SimpleNamespace

        native_snap = SimpleNamespace(
            fuel=SimpleNamespace(
                main_current=15.602652549743652,
                reservoir_current=0.49000000953674316,
                main_capacity=16.0,
                burn_rate_t_per_hr=0.58,
            ),
            heat=None,
            cargo=None,
            assist=None,
            nav_target=None,
            ship_computer=None,
        )
        dash = ShipDashboard(self.engine, ship_state_snapshot_getter=lambda: native_snap)
        dash.open()
        for lang, expected in (
            ('ko', '주 연료 15.6톤, 보조 0.49톤, 최대 16톤, 소모 0.58t/h'),
            ('en', 'Main 15.6 tons, reservoir 0.49 tons, capacity 16 tons, burn 0.58 t/h'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                items = {it.id: it.value_text for it in dash._build_category_items('ship')}
                self.assertEqual(items['ship.fuel'], expected)
                quick = dash.handle_command('quick:fuel').messages[0].text
                self.assertIn(expected, quick)

    def test_entry_invalidated_and_status_text_ignore_invalidated_peer_journal_ko_en(self):
        from elite_access import dashboard as dash_mod
        from elite_access.state_catalog import (
            state_entry_is_valid,
            state_entry_primary_invalidated,
            state_entry_value,
        )
        self.assertIs(dash_mod.state_entry_is_valid, state_entry_is_valid)
        self.assertIs(dash_mod.state_entry_primary_invalidated, state_entry_primary_invalidated)
        self.assertIs(dash_mod.state_entry_value, state_entry_value)

        self.engine.consume(self._obs('journal', 'Docked', {
            'event': 'Docked', 'timestamp': self.now.isoformat(),
            'StationName': 'Mawson Dock', 'StarSystem': 'Dromi',
        }))
        self.engine.invalidate_official_source('journal', 'journal_rotated')
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24) | 1, 'Flags2': 0, 'GuiFocus': 0,
        }))

        # Phase 1: status is current while peer journal is invalidated.
        entry_current = self.engine.read_state('vehicle.docked')
        self.assertEqual(entry_current.status, 'current')
        self.assertFalse(state_entry_primary_invalidated(entry_current))
        self.assertTrue(state_entry_is_valid(entry_current))
        self.assertIs(state_entry_value(entry_current), True)
        self.assertFalse(self.dash._entry_invalidated(entry_current))

        # Phase 2: quiet TTL expiry makes status last_known (not invalidated); peer journal stays invalidated.
        self.now = self.now + timedelta(seconds=12)
        entry_lk = self.engine.read_state('vehicle.docked')
        self.assertEqual(entry_lk.status, 'last_known')
        self.assertEqual(entry_lk.source, 'status')
        self.assertFalse(state_entry_primary_invalidated(entry_lk))
        self.assertTrue(state_entry_is_valid(entry_lk))
        self.assertIs(state_entry_value(entry_lk), True)
        self.assertFalse(self.dash._entry_invalidated(entry_lk))
        for lang, stale_tag in (('ko', '(이전 기록)'), ('en', '(stale)')):
            with self.subTest(lang=lang, phase='last_known_peer_invalidated'), use_language(lang):
                rendered = self.dash._status_text(entry_lk)
                self.assertNotIn(stale_tag, rendered)

        # Phase 3: once primary status source itself is invalidated, entry is flagged invalidated.
        self.engine.invalidate_official_source('status', 'invalid_status_snapshot')
        entry_inv = self.engine.read_state('vehicle.docked')
        self.assertEqual(entry_inv.status, 'last_known')
        self.assertTrue(state_entry_primary_invalidated(entry_inv))
        self.assertFalse(state_entry_is_valid(entry_inv))
        self.assertIsNone(state_entry_value(entry_inv))
        self.assertTrue(self.dash._entry_invalidated(entry_inv))
        for lang, stale_tag in (('ko', '(이전 기록)'), ('en', '(stale)')):
            with self.subTest(lang=lang, phase='primary_invalidated'), use_language(lang):
                rendered = self.dash._status_text(entry_inv)
                self.assertIn(stale_tag, rendered)

    def test_controls_branch_for_srv_vs_ship_ko_en(self):
        srv_bindings = {
            'confirmed': True,
            'actions_by_context': {
                'general': {},
                'ship': {
                    'LandingGearToggle': [{'key': 'Key_L', 'modifiers': ['Key_LeftControl'], 'preset': 'EliteAccessKeyboard', 'binding_slot': 'primary'}],
                },
                'srv': {
                    'AutoBreakBuggyButton': [{'key': 'Key_X', 'modifiers': [], 'preset': 'EliteAccessKeyboard', 'binding_slot': 'primary'}],
                    'ToggleDriveAssist': [{'key': 'Key_Z', 'modifiers': ['Key_LeftShift'], 'preset': 'EliteAccessKeyboard', 'binding_slot': 'primary'}],
                    'ToggleCargoScoop_Buggy': [{'key': 'Key_SemiColon', 'modifiers': ['Key_LeftShift'], 'preset': 'EliteAccessKeyboard', 'binding_slot': 'primary'}],
                    'ToggleBuggyTurretButton': [{'key': 'Key_U', 'modifiers': ['Key_LeftControl'], 'preset': 'EliteAccessKeyboard', 'binding_slot': 'primary'}],
                    'RecallDismissShip': [{'key': 'Key_H', 'modifiers': ['Key_LeftControl'], 'preset': 'EliteAccessKeyboard', 'binding_slot': 'primary'}],
                },
                'on_foot': {},
            },
        }
        dash = ShipDashboard(self.engine, bindings=srv_bindings)
        srv_flags = (1 << 26) | (1 << 9) | (1 << 12) | (1 << 14) | (1 << 15) | (1 << 31)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': srv_flags,
        }))

        for lang, hb_on, turret_ret, unbound_kw in (
            ('ko', '켜짐', '포탑 수납됨', '지정되어 있지 않습니다'),
            ('en', 'on', 'turret retracted', 'No keyboard binding is set'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                items = {it.id: it for it in dash._build_category_items('controls')}
                self.assertNotIn('ctrl.landing_gear', items)
                self.assertEqual(items['ctrl.srv_handbrake'].action_name, 'AutoBreakBuggyButton')
                self.assertEqual(items['ctrl.srv_handbrake'].action_context, 'srv')
                self.assertIn(hb_on, items['ctrl.srv_handbrake'].value_text)
                self.assertIn('X', items['ctrl.srv_handbrake'].value_text)
                self.assertEqual(items['ctrl.srv_drive_assist'].action_name, 'ToggleDriveAssist')
                self.assertEqual(items['ctrl.srv_cargo_scoop'].action_name, 'ToggleCargoScoop_Buggy')
                self.assertEqual(items['ctrl.srv_turret'].action_name, 'ToggleBuggyTurretButton')
                self.assertIn(turret_ret, items['ctrl.srv_turret'].value_text)
                self.assertEqual(items['ctrl.srv_headlights'].action_name, 'HeadlightsBuggyButton')
                self.assertEqual(items['ctrl.srv_headlights'].action_context, 'srv')
                self.assertIn(hb_on, items['ctrl.srv_headlights'].value_text)
                self.assertEqual(items['ctrl.srv_recall_ship'].action_name, 'RecallDismissShip')

                dash._open = True
                dash._cat_index = 1  # controls
                dash._item_indices['controls'] = 0
                act_hb = dash.handle_command('activate')
                self.assertIsNotNone(act_hb.action)
                self.assertEqual((act_hb.action.action_name, act_hb.action.context, act_hb.action.key), ('AutoBreakBuggyButton', 'srv', 'Key_X'))

                # Item 4 is HeadlightsBuggyButton (intentionally unbound in EliteAccessKeyboard).
                dash._item_indices['controls'] = 4
                act_hl = dash.handle_command('activate')
                self.assertIsNone(act_hl.action)
                self.assertIn(unbound_kw, act_hl.messages[0].text)

        # Switching back to ship restores ship controls.
        self.now += timedelta(seconds=1)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24),
        }))
        ship_items = {it.id: it for it in dash._build_category_items('controls')}
        self.assertIn('ctrl.landing_gear', ship_items)
        self.assertEqual(ship_items['ctrl.landing_gear'].action_context, 'ship')
        self.assertNotIn('ctrl.srv_handbrake', ship_items)

    def test_srv_controls_index_clamping_and_custom_bound_headlights(self):
        custom_bindings = {
            'confirmed': True,
            'actions_by_context': {
                'general': {},
                'ship': {},
                'srv': {
                    'HeadlightsBuggyButton': [{'key': 'Key_J', 'modifiers': ['Key_LeftControl'], 'preset': 'Custom', 'binding_slot': 'primary'}],
                },
                'on_foot': {},
            },
        }
        dash = ShipDashboard(self.engine, bindings=custom_bindings)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 24),
        }))
        dash._open = True
        dash._cat_index = 1
        ship_items = dash._build_category_items('controls')
        dash._item_indices['controls'] = len(ship_items) - 1  # out of range for SRV (18 items)

        self.now += timedelta(seconds=1)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 26) | (1 << 31),
        }))
        items, idx, cur = dash._current_item()
        self.assertEqual(idx, len(items) - 1)
        self.assertEqual(cur.id, 'ctrl.srv_panel_role')

        # Custom-bound HeadlightsBuggyButton executes in srv context.
        dash._item_indices['controls'] = 4
        act_hl = dash.handle_command('activate')
        self.assertIsNotNone(act_hl.action)
        self.assertEqual((act_hl.action.action_name, act_hl.action.context, act_hl.action.key), ('HeadlightsBuggyButton', 'srv', 'Key_J'))

        # Switching to fighter restores ship-slot controls without SRV actions.
        self.now += timedelta(seconds=1)
        self.engine.consume(self._obs('status', 'Status', {
            'event': 'Status', 'timestamp': self.now.isoformat(),
            'Flags': (1 << 25),
        }))
        fighter_items = {it.id: it for it in dash._build_category_items('controls')}
        self.assertIn('ctrl.landing_gear', fighter_items)
        self.assertNotIn('ctrl.srv_handbrake', fighter_items)

    def test_4_axis_celestial_safety_dashboard_cycle_controls_ko_en(self):
        from elite_access.dashboard import DashboardItem
        from elite_access.dashboard_safety_items import (
            build_celestial_safety_dashboard_items,
            handle_celestial_safety_dashboard_action,
        )

        state = {
            'celestial_guard_mode': 'balanced',
            'post_jump_behavior': 'dethrottle_only',
            'beacon_detour_policy': 'auto',
            'celestial_audio_mode': 'auto',
        }
        cycles = {
            'celestial_guard_mode': ('off', 'alert_only', 'balanced', 'assisted'),
            'post_jump_behavior': ('off', 'dethrottle_only', 'dethrottle_and_turn'),
            'beacon_detour_policy': ('never', 'emergency_only', 'auto'),
            'celestial_audio_mode': ('off', 'emergency_only', 'auto'),
        }

        def _cycle(key: str) -> str:
            opts = cycles[key]
            nxt = opts[(opts.index(state[key]) + 1) % len(opts)]
            state[key] = nxt
            return nxt

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                items = build_celestial_safety_dashboard_items(
                    DashboardItem,
                    celestial_settings_getter=lambda: dict(state),
                    on_cycle_celestial_setting=_cycle,
                )
                self.assertEqual(
                    [it.id for it in items],
                    [
                        'ctrl.celestial_guard_mode',
                        'ctrl.post_jump_behavior',
                        'ctrl.beacon_detour_policy',
                        'ctrl.celestial_audio_mode',
                    ],
                )
                for it in items:
                    spoken = handle_celestial_safety_dashboard_action(
                        it.action_name,
                        on_cycle_celestial_setting=_cycle,
                    )
                    self.assertIsNotNone(spoken)
                    self.assertIn(':', spoken)


if __name__ == '__main__':
    unittest.main()
