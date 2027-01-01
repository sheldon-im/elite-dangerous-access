"""Tests for New Commander creation, Avatar Editor (Holo-Me), text-input accessibility,
generic interactive root fallback, and '/' dashboard bypass while typing.
"""
from __future__ import annotations

from pathlib import Path
import re
import threading
import time
import unittest
from unittest.mock import Mock, patch

from elite_access.accessibility import AccessibilityEngine
from elite_access.dashboard import VK_OEM_2
from elite_access.dashboard_input import DashboardKeyGate, VK_DIVIDE
from elite_access.i18n import use_language
from elite_access.input_observation import InputEpochGate
from elite_access.product_provider import HostContextProof
from elite_access.product_provider import ProductContext, ProviderStopProof
from elite_access.ui import UIProvider
from native.hubs.scaleform.constants import BUILD_ID
from native.hubs.scaleform.labels import NON_UI_HUD_APPS, ROOT_PRIORITY, _humanize_app_name
from native.hubs.scaleform.models import UIFocusSnapshot, UISessionCache
from native.hubs.scaleform.focus_format import format_ui_focus
from native.hubs.scaleform.focus import read_active_ui_focus
from native.hubs.scaleform.focus_walk import _walk_focus_tree
from native.hubs.scaleform.root_select import _select_active_root

_HANGUL_RE = re.compile(r'[\uac00-\ud7a3]')
_CONTEXT = ProductContext('a' * 64, 'new-cmdr-test', 1, 22, 123456, 'C:/synthetic/Game.exe')
_CLOSED = ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')


class _FakeMenu:
    def __init__(self, children_map, texts_map):
        self._children = children_map
        self._texts = texts_map

    def children(self, node):
        return self._children.get(node['address'], ())

    def text(self, node):
        return self._texts[node['address']]


class _FakeGraph:
    def __init__(self, nodes, as3_map, children_map, texts_map, refs_map=None):
        self.nodes = nodes
        self._as3 = as3_map
        self._refs = refs_map or {}
        self.menu = _FakeMenu(children_map, texts_map)

    def from_display(self, addr, slot):
        if addr not in self._as3:
            raise ValueError('no_as3')
        return self._as3[addr]

    def class_name(self, obj):
        return obj['class']

    def value(self, obj, name, kind):
        if name not in obj.get('values', {}):
            raise ValueError('missing')
        return obj['values'][name]

    def reference(self, obj, name, *, text=False):
        ref = self._refs.get((obj['as3'], name))
        if ref is None:
            raise ValueError('missing_ref')
        return ref


def _n(addr: int, name: str | None = None, *, kind: str = 'container', visible: bool = True) -> dict:
    return {'address': addr, 'owner_slot': addr, 'name': name, 'kind': kind, 'own_visible': visible}


def _o(addr: int, cls: str, *, values: dict | None = None, visible: bool = True, text: str | None = None) -> dict:
    item = {
        'as3': addr + 0x10000,
        'traits': addr & 0xFFF,
        'owner_slot': addr,
        'display': addr,
        'class': cls,
        'own_visible': visible,
        'values': dict(values or {}),
    }
    if text is not None:
        item['text'] = text
    return item


class _StubSession:
    def __init__(self, game):
        self.game = game
        self.build_id = BUILD_ID
        self.module_base = 0x140000000
        self.supports_fast_packet = False
        self.supports_read_batch = False
        self.packet_id = None
        self.connection_failed = False
        self.closed = False

    def begin(self, max_requests, max_ms, fast=False):
        self.packet_id = 1

    def end_retry(self):
        self.packet_id = None
        return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 4}

    def discard(self):
        self.packet_id = None


class NewCommanderRootRegistrationTests(unittest.TestCase):
    def test_new_commander_and_onboarding_roots_registered_ko_and_en(self):
        expected = (
            'NewCommanderScreen2App',
            'NewCommanderApp',
            'AvatarEditorScreenApp',
            'AvatarEditorApp',
            'AccountLinkingApp',
            'LandingPopupApp',
            'LocalisationOptionsScreenApp',
            'InitialInteractiveScreenApp',
            'BasicMenuApp',
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                for cls in expected:
                    self.assertIn(cls, ROOT_PRIORITY)
                    _p, _k, lbl = ROOT_PRIORITY[cls]
                    self.assertTrue(lbl)
                    self.assertFalse(_HANGUL_RE.search(lbl), f'{cls} leaked Hangul in {lang}: {lbl!r}')
                self.assertEqual(ROOT_PRIORITY['NewCommanderScreen2App'], (2, 'commander_creation', 'New Commander'))
                self.assertEqual(ROOT_PRIORITY['AvatarEditorScreenApp'], (2, 'avatar_editor', 'Holo-Me'))
                self.assertEqual(ROOT_PRIORITY['AccountLinkingApp'], (1, 'dialog_overlay', 'Account Linking'))

    def test_humanize_app_name(self):
        self.assertEqual(_humanize_app_name('NewCommanderScreen2App'), 'New Commander')
        self.assertEqual(_humanize_app_name('OdysseyOnboardingWizardApp'), 'Odyssey Onboarding Wizard')
        self.assertEqual(_humanize_app_name('frontend::CustomScreenApp'), 'Custom')

    def test_select_active_root_new_commander_dialog_preemption_secondary_and_generic_fallback(self):
        registry = {'components': [{'manager': '0x1000', 'component': '0x2000', 'manager_owner_slot': '0x3000'}]}
        io = Mock()
        io.phase = None

        # Build synthetic resource catalog mapping resource -> (cls, is_open, graph_or_None)
        def _run_select(rows, res_specs, *, gui_focus=None, cache=None):
            group = {'manager': '0x1000', 'settled': True, 'resources': rows}

            def _fake_chain(_io, _base, res, res_slot, mgr):
                return {
                    'resource': hex(res),
                    'resource_owner_slot': hex(res_slot),
                    'manager': hex(mgr),
                    'holder': hex(res + 0x100),
                    'root': hex(res + 0x200),
                    'root_owner_slot': hex(res + 0x208),
                }

            class _GraphShim:
                def __init__(self, _io, _base):
                    self.nodes = {}
                    self.instances = {}
                    self.menu = _FakeMenu({}, {})
                    self._as3 = {}
                    self._refs = {}

                def from_display(self, addr, _slot):
                    if addr in self._as3:
                        return self._as3[addr]
                    res = addr - 0x200
                    if res not in res_specs:
                        raise ValueError('no_as3')
                    spec = res_specs[res]
                    if spec.get('graph') is not None:
                        g = spec['graph']
                        self.nodes = g.nodes
                        self.menu = g.menu
                        self._as3 = g._as3
                        self._refs = g._refs
                        return g.from_display(addr, _slot)
                    self.nodes[addr] = _n(addr, 'root')
                    return _o(addr, spec['cls'], values={'isOpen': spec['open'], 'isClosing': False})

                def class_name(self, obj):
                    return obj['class']

                def value(self, obj, name, kind):
                    if name not in obj.get('values', {}):
                        raise ValueError('missing')
                    return obj['values'][name]

                def reference(self, obj, name, *, text=False):
                    refs = getattr(self, '_refs', {})
                    if (obj['as3'], name) not in refs:
                        raise ValueError('missing')
                    return refs[(obj['as3'], name)]

            with patch('native.hubs.scaleform.root_select.read_ui_scheduler_components', return_value=registry), \
                 patch('native.hubs.scaleform.root_select._read_registered_resources_fast', return_value=group), \
                 patch('native.hubs.scaleform.root_select._read_resource_chain_fast', side_effect=_fake_chain), \
                 patch('native.hubs.scaleform.root_select.DiscoveryPacket', _GraphShim):
                return _select_active_root(io, 0x140000000, gui_focus=gui_focus, cache=cache)

        # 1. NewCommanderScreen2App in primary_rows is selected when gui_focus is None.
        res1 = 0x10000
        rows1 = [{'resource': hex(res1), 'node': hex(0x50000), 'target_mask_set': True}]
        with use_language('ko'):
            chosen = _run_select(rows1, {res1: {'cls': 'NewCommanderScreen2App', 'open': True}}, gui_focus=None)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen[1], 'NewCommanderScreen2App')
        self.assertEqual(chosen[2], 'commander_creation')
        self.assertEqual(chosen[3], 'New Commander')

        # 2. DialogBoxApp (EULA / error dialog) preempts NewCommanderScreen2App.
        res2 = 0x20000
        rows2 = [
            {'resource': hex(res1), 'node': hex(0x50000), 'target_mask_set': True},
            {'resource': hex(res2), 'node': hex(0x50100), 'target_mask_set': True},
        ]
        chosen_dlg = _run_select(
            rows2,
            {
                res1: {'cls': 'NewCommanderScreen2App', 'open': True},
                res2: {'cls': 'DialogBoxApp', 'open': True},
            },
            gui_focus=0,
        )
        self.assertIsNotNone(chosen_dlg)
        self.assertEqual(chosen_dlg[1], 'DialogBoxApp')

        # 3. NewCommanderScreen2App in secondary_rows (target_mask_set=False) is STILL discovered!
        rows3 = [{'resource': hex(res1), 'node': hex(0x50000), 'target_mask_set': False}]
        chosen_sec = _run_select(rows3, {res1: {'cls': 'NewCommanderScreen2App', 'open': True}}, gui_focus=None)
        self.assertIsNotNone(chosen_sec)
        self.assertEqual(chosen_sec[1], 'NewCommanderScreen2App')

        # 4. Generic interactive fallback: passive unknown root rejected, interactive unknown root selected,
        #    and NON_UI_HUD_APPS never selected!
        res_passive = 0x30000
        res_active = 0x40000
        res_hud = 0x50000

        # Build a focused tree for res_active (root = res_active + 0x200)
        aroot = res_active + 0x200
        abtn = aroot + 1
        atxt = aroot + 2
        active_nodes = {aroot: _n(aroot, 'root'), abtn: _n(abtn, 'continueBtn'), atxt: _n(atxt, 'label', kind='text')}
        active_objs = {
            aroot: _o(aroot, 'OdysseyOnboardingWizardApp', values={'isOpen': True, 'isClosing': False, '_isChildFocused': True}),
            abtn: _o(abtn, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        active_graph = _FakeGraph(
            active_nodes, active_objs,
            {aroot: [active_nodes[abtn]], abtn: [active_nodes[atxt]]},
            {atxt: 'Create Commander'},
        )

        # Build a passive unknown app with NO focused child
        proot = res_passive + 0x200
        pnodes = {proot: _n(proot, 'root')}
        pobjs = {proot: _o(proot, 'AmbientTelemetryOverlayApp', values={'isOpen': True, 'isClosing': False})}
        passive_graph = _FakeGraph(pnodes, pobjs, {}, {})

        # 4a. Passive unknown app + NON_UI_HUD_APPS only -> fail-closed None!
        rows_passive_only = [
            {'resource': hex(res_hud), 'node': hex(0x50200), 'target_mask_set': True},
            {'resource': hex(res_passive), 'node': hex(0x50300), 'target_mask_set': True},
        ]
        chosen_none = _run_select(
            rows_passive_only,
            {
                res_hud: {'cls': 'CockpitGaugePanelApp', 'open': True},
                res_passive: {'cls': 'AmbientTelemetryOverlayApp', 'open': True, 'graph': passive_graph},
            },
            gui_focus=0,
        )
        self.assertIsNone(chosen_none)

        # 4b. Passive unknown app + Interactive unknown app -> skips passive and selects interactive!
        rows_mixed = [
            {'resource': hex(res_passive), 'node': hex(0x50300), 'target_mask_set': True},
            {'resource': hex(res_active), 'node': hex(0x50400), 'target_mask_set': True},
        ]
        chosen_gen = _run_select(
            rows_mixed,
            {
                res_passive: {'cls': 'AmbientTelemetryOverlayApp', 'open': True, 'graph': passive_graph},
                res_active: {'cls': 'OdysseyOnboardingWizardApp', 'open': True, 'graph': active_graph},
            },
            gui_focus=None,
        )
        self.assertIsNotNone(chosen_gen)
        self.assertEqual(chosen_gen[1], 'OdysseyOnboardingWizardApp')
        self.assertEqual(chosen_gen[2], 'generic_ui')
        self.assertEqual(chosen_gen[3], 'Odyssey Onboarding Wizard')

        # 4c. Generic fallback NEVER triggers when gui_focus is an active cockpit panel (e.g. gui_focus=1).
        chosen_panel = _run_select(
            [{'resource': hex(res_active), 'node': hex(0x50400), 'target_mask_set': True}],
            {res_active: {'cls': 'OdysseyOnboardingWizardApp', 'open': True, 'graph': active_graph}},
            gui_focus=1,
        )
        self.assertIsNone(chosen_panel)


class TextInputAndWizardExtractorTests(unittest.TestCase):
    def test_empty_and_live_typed_commander_name_input_ko_and_en(self):
        nodes = {
            0x01: _n(0x01, 'nameScreen'),
            0x02: _n(0x02, 'nameLabel', kind='text'),
            0x03: _n(0x03, 'commanderNameInput'),
            0x04: _n(0x04, 'textField', kind='text'),
            0x05: _n(0x05, 'defaultText', kind='text'),
            0x06: _n(0x06, 'errorMessage', kind='text', visible=False),
        }
        objs = {
            0x01: _o(0x01, 'components::NameScreen', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'core.components::InputField', values={'_isFocused': True, '_defaultText': 'Enter Commander Name'}),
        }

        # 1. Empty field (only placeholder visible)
        g_empty = _FakeGraph(
            nodes, objs,
            {0x01: [nodes[2], nodes[3], nodes[6]], 0x03: [nodes[4], nodes[5]]},
            {0x02: 'Commander Name', 0x04: '', 0x05: 'Enter Commander Name', 0x06: ''},
        )
        with use_language('ko'):
            hit_empty = _walk_focus_tree(g_empty, nodes[0x01], root_class='NewCommanderScreen2App')
            self.assertIsNotNone(hit_empty)
            self.assertTrue(hit_empty['is_text_input'])
            self.assertEqual(hit_empty['input_value'], '')
            self.assertEqual(hit_empty['texts'], ('Commander Name', '비어 있음'))
            snap_empty = UIFocusSnapshot(
                screen_kind='commander_creation', root_class='NewCommanderScreen2App',
                screen_label='신규 사령관 생성', section_name=None, section_label=None, popup_label=None,
                control_name=hit_empty['control_name'], control_class=hit_empty['control_class'],
                texts=hit_empty['texts'], description=hit_empty['description'],
                is_text_input=True, input_value='',
            )
            self.assertEqual(
                format_ui_focus(snap_empty),
                '신규 사령관 생성, Commander Name, 텍스트 입력창, 비어 있음',
            )

        with use_language('en'):
            hit_empty_en = _walk_focus_tree(g_empty, nodes[0x01], root_class='NewCommanderScreen2App')
            snap_empty_en = UIFocusSnapshot(
                screen_kind='commander_creation', root_class='NewCommanderScreen2App',
                screen_label='New Commander', section_name=None, section_label=None, popup_label=None,
                control_name=hit_empty_en['control_name'], control_class=hit_empty_en['control_class'],
                texts=hit_empty_en['texts'], description=hit_empty_en['description'],
                is_text_input=True, input_value='',
            )
            self.assertEqual(
                format_ui_focus(snap_empty_en),
                'New Commander, Commander Name, Text input, Empty',
            )

        # 2. Live typing inside the same InputField -> concise echo without repeating header/prompt/role!
        nodes_typed = dict(nodes)
        nodes_typed[0x05] = _n(0x05, 'defaultText', kind='text', visible=False)
        g_typed = _FakeGraph(
            nodes_typed, objs,
            {0x01: [nodes_typed[2], nodes_typed[3], nodes_typed[6]], 0x03: [nodes_typed[4], nodes_typed[5]]},
            {0x02: 'Commander Name', 0x04: 'Tester', 0x05: 'Enter Commander Name', 0x06: ''},
        )
        with use_language('ko'):
            hit_typed = _walk_focus_tree(g_typed, nodes_typed[0x01], root_class='NewCommanderScreen2App')
            self.assertEqual(hit_typed['input_value'], 'Tester')
            snap_typed = UIFocusSnapshot(
                screen_kind='commander_creation', root_class='NewCommanderScreen2App',
                screen_label='신규 사령관 생성', section_name=None, section_label=None, popup_label=None,
                control_name=hit_typed['control_name'], control_class=hit_typed['control_class'],
                texts=hit_typed['texts'], description=hit_typed['description'],
                is_text_input=True, input_value='Tester',
            )
            self.assertNotEqual(snap_empty.signature, snap_typed.signature)
            self.assertEqual(format_ui_focus(snap_typed, prev_obs=snap_empty), 'Tester')
            # Repeat hotkey (full=True) announces full context!
            self.assertEqual(
                format_ui_focus(snap_typed, prev_obs=snap_empty, full=True),
                '신규 사령관 생성, Commander Name, 텍스트 입력창, Tester',
            )

        # 3. Validation error appearing while focus stays on same InputField is spoken immediately!
        nodes_err = dict(nodes_typed)
        nodes_err[0x06] = _n(0x06, 'errorMessage', kind='text', visible=True)
        g_err = _FakeGraph(
            nodes_err, objs,
            {0x01: [nodes_err[2], nodes_err[3], nodes_err[6]], 0x03: [nodes_err[4]]},
            {0x02: 'Commander Name', 0x04: 'Tester', 0x06: 'Commander name already in use'},
        )
        with use_language('ko'):
            hit_err = _walk_focus_tree(g_err, nodes_err[0x01], root_class='NewCommanderScreen2App')
            self.assertIn('Commander name already in use', hit_err['texts'])
            snap_err = UIFocusSnapshot(
                screen_kind='commander_creation', root_class='NewCommanderScreen2App',
                screen_label='신규 사령관 생성', section_name=None, section_label=None, popup_label=None,
                control_name=hit_err['control_name'], control_class=hit_err['control_class'],
                texts=hit_err['texts'], description=hit_err['description'],
                is_text_input=True, input_value='Tester',
            )
            self.assertEqual(format_ui_focus(snap_err, prev_obs=snap_typed), 'Commander name already in use')

    def test_text_entry_infocus_password_mask_and_slider_value(self):
        # 1. components::TextEntry with _infocus=True / _editing=True (no _isFocused slot!)
        nodes_te = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'chatEntry'),
            0x03: _n(0x03, '_inputField', kind='text'),
        }
        objs_te = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x02: _o(0x02, 'components::TextEntry', values={'_infocus': True, '_editing': True}),
        }
        g_te = _FakeGraph(nodes_te, objs_te, {0x01: [nodes_te[2]], 0x02: [nodes_te[3]]}, {0x03: 'o7 CMDR'})
        hit_te = _walk_focus_tree(g_te, nodes_te[0x01], root_class='ChatWindow2App')
        self.assertIsNotNone(hit_te)
        self.assertTrue(hit_te['is_text_input'])
        self.assertEqual(hit_te['input_value'], 'o7 CMDR')

        # 2. Password field never leaks plaintext!
        nodes_pw = {
            0x01: _n(0x01, 'passwordRow'),
            0x02: _n(0x02, 'label', kind='text'),
            0x03: _n(0x03, 'inputField'),
            0x04: _n(0x04, 'textField', kind='text'),
        }
        objs_pw = {
            0x01: _o(0x01, 'squadrons.components::SettingsItemInputField', values={'_isChildFocused': True, '_displayAsPassword': True}),
            0x03: _o(0x03, 'squadrons.components::SquadronsInputField', values={'_isFocused': True, '_displayAsPassword': True}),
        }
        g_pw = _FakeGraph(
            nodes_pw, objs_pw,
            {0x01: [nodes_pw[2], nodes_pw[3]], 0x03: [nodes_pw[4]]},
            {0x02: 'Password', 0x04: 'S3cr3t!'},
        )
        with use_language('ko'):
            hit_pw_ko = _walk_focus_tree(g_pw, nodes_pw[0x01], root_class='AccountLinkingApp')
            self.assertTrue(hit_pw_ko['is_text_input'])
            self.assertNotIn('S3cr3t!', str(hit_pw_ko['texts']))
            self.assertIn('비밀번호 7자 입력됨', hit_pw_ko['texts'])
        with use_language('en'):
            hit_pw_en = _walk_focus_tree(g_pw, nodes_pw[0x01], root_class='AccountLinkingApp')
            self.assertNotIn('S3cr3t!', str(hit_pw_en['texts']))
            self.assertIn('Password, 7 characters', hit_pw_en['texts'])

        # 3. AvatarEditorScreenApp HSlider announces sibling label + percentage!
        nodes_sl = {
            0x01: _n(0x01, 'sliderRow'),
            0x02: _n(0x02, 'label', kind='text'),
            0x03: _n(0x03, 'ageSlider'),
        }
        objs_sl = {
            0x01: _o(0x01, 'core.components::HBox', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'core.components::HSlider', values={
                '_isFocused': True, '_currValue': 0.65, '_minValue': 0.0, '_maxValue': 1.0,
            }),
        }
        g_sl = _FakeGraph(nodes_sl, objs_sl, {0x01: [nodes_sl[2], nodes_sl[3]]}, {0x02: 'Age'})
        hit_sl = _walk_focus_tree(g_sl, nodes_sl[0x01], root_class='AvatarEditorScreenApp')
        self.assertIsNotNone(hit_sl)
        self.assertEqual(hit_sl['texts'], ('Age', '65%'))

    def test_new_commander_screen_level_fallback_when_no_button_focused(self):
        game = {'pid': 10, 'creation': 1, 'path': 'C:/synthetic/Game.exe'}
        session = _StubSession(game)
        nodes = {
            0x10: _n(0x10, 'root'),
            0x11: _n(0x11, 'title', kind='text'),
            0x12: _n(0x12, 'summary', kind='text'),
        }
        objs = {
            0x10: _o(0x10, 'NewCommanderScreen2App', values={'isOpen': True, 'isClosing': False}),
        }
        g = _FakeGraph(nodes, objs, {0x10: [nodes[0x11], nodes[0x12]]}, {
            0x11: 'Commander Summary',
            0x12: 'CMDR Tester, Sidewinder',
        })
        chosen = (2, 'NewCommanderScreen2App', 'commander_creation', '신규 사령관 생성', g, {'root': '0x10'}, objs[0x10])
        with use_language('ko'), \
             patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen):
            snap = read_active_ui_focus(session, game=game, gui_focus=None)
        self.assertIsNotNone(snap)
        self.assertEqual(snap.screen_kind, 'commander_creation')
        self.assertIn('Commander Summary', snap.texts)
        self.assertEqual(snap.description, 'CMDR Tester, Sidewinder')
        with use_language('ko'):
            spoken = format_ui_focus(snap)
            self.assertIn('Commander Summary', spoken)
            self.assertIn('CMDR Tester, Sidewinder', spoken)

    def test_dialog_box_app_reads_body_and_tracks_focused_dialog_button_without_repeating_body(self):
        game = {'pid': 10, 'creation': 1, 'path': 'C:/synthetic/Game.exe'}
        session = _StubSession(game)
        nodes = {
            0x10: _n(0x10, 'root'),
            0x20: _n(0x20, '_dialogBox'),
            0x21: _n(0x21, 'titleField', kind='text'),
            0x22: _n(0x22, 'dialogText', kind='text'),
            0x23: _n(0x23, 'dialogButtonList'),
            0x24: _n(0x24, '_content'),
            0x25: _n(0x25, 'btnCancel'),
            0x26: _n(0x26, 'labelField', kind='text'),
            0x27: _n(0x27, 'btnOK'),
            0x28: _n(0x28, 'labelField', kind='text'),
        }
        ih_obj = {'as3': 0x99000, 'traits': 0x99, 'owner_slot': 0x23, 'class': 'ListLinearFocusInputHandler', 'values': {}}
        objs = {
            0x10: _o(0x10, 'DialogBoxApp', values={'isOpen': True, 'isClosing': False}),
            0x20: _o(0x20, 'components::DialogBox'),
            0x23: _o(0x23, 'components::DialogButtonList', values={'_current': 0}),
            0x25: _o(0x25, 'components::DialogButton'),
            0x27: _o(0x27, 'components::DialogButton'),
        }
        refs = {
            (objs[0x10]['as3'], '_dialogBox'): objs[0x20],
            (objs[0x20]['as3'], 'dialogButtonList'): objs[0x23],
            (objs[0x23]['as3'], '_focusInputHandler'): ih_obj,
            (ih_obj['as3'], '_focusedItem'): objs[0x25],
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x10: [nodes[0x20]],
                0x20: [nodes[0x21], nodes[0x22], nodes[0x23]],
                0x23: [nodes[0x24]],
                0x24: [nodes[0x25], nodes[0x27]],
                0x25: [nodes[0x26]],
                0x27: [nodes[0x28]],
            },
            {
                0x21: 'Clear save',
                0x22: 'Are you sure you want to delete CMDR TESTER ONE? All progress will be lost.',
                0x26: 'Cancel',
                0x28: 'OK',
            },
            refs_map=refs,
        )
        chosen = (0, 'DialogBoxApp', 'dialog', '대화상자', g, {'root': '0x10'}, objs[0x10])
        with use_language('ko'), \
             patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen):
            snap_cancel = read_active_ui_focus(session, game=game, gui_focus=None)
            self.assertIsNotNone(snap_cancel)
            self.assertEqual(snap_cancel.popup_label, 'Clear save')
            self.assertEqual(snap_cancel.texts, ('Cancel',))
            self.assertEqual(snap_cancel.focused_index, 0)
            self.assertIn('Are you sure you want to delete', snap_cancel.description)
            first_speech = format_ui_focus(snap_cancel)
            self.assertIn('Clear save', first_speech)
            self.assertIn('Cancel', first_speech)
            self.assertIn('Are you sure you want to delete', first_speech)

            # Moving focus to OK switches button cleanly WITHOUT repeating the long dialog body!
            refs[(ih_obj['as3'], '_focusedItem')] = objs[0x27]
            objs[0x23]['values']['_current'] = 1
            snap_ok = read_active_ui_focus(session, game=game, gui_focus=None)
            self.assertIsNotNone(snap_ok)
            self.assertEqual(snap_ok.texts, ('OK',))
            self.assertEqual(snap_ok.focused_index, 1)
            move_speech = format_ui_focus(snap_ok, prev_obs=snap_cancel)
            self.assertIn('OK', move_speech)
            self.assertNotIn('Are you sure you want to delete', move_speech)
            # Repeat (full=True) still reads the entire warning body!
            repeat_speech = format_ui_focus(snap_ok, prev_obs=snap_cancel, full=True)
            self.assertIn('Are you sure you want to delete', repeat_speech)

    def test_try_select_active_root_fast_invalidates_on_target_mask_swap_with_same_count(self):
        import struct
        from types import SimpleNamespace
        from native.collector.packet_session import Limits
        from native.hubs.scaleform.constants import VT
        from native.hubs.scaleform import focus_manager as _fm, root_select as _rs
        from native.hubs.scaleform.constants import BUTTON_GROUP_VTABLE_RVA
        from native.hubs.scaleform.constants import REGISTRY_RVA as _SCHEDULER_REGISTRY_RVA

        base = 0x140000000
        mem: dict[tuple[int, int], bytes] = {}
        mod_mem: dict[tuple[int, int], bytes] = {}

        def put(addr: int, data: bytes) -> None:
            mem[(addr, len(data))] = data

        mod_mem[(_SCHEDULER_REGISTRY_RVA + 0x30, 16)] = struct.pack('<2Q', 1, 0x200000)
        rec = 0x210000
        vec_raw = struct.pack('<6Q', 0, 0, 0, 4, 1, 0x220000)
        put(rec + 0x18, vec_raw)

        mgr = 0x230000
        node_main, node_dlg = 0x240000, 0x240100
        res_main, res_dlg = 0x250000, 0x350000
        sentinel = mgr + 0x5b0 + 0x28
        grp_buf = bytearray(0x60)
        struct.pack_into('<5Q', grp_buf, 0, base + BUTTON_GROUP_VTABLE_RVA, 1, 2, 4, 8)
        struct.pack_into('<2Q', grp_buf, 0x28, node_main, node_dlg)
        grp_buf[0x38] = 0
        struct.pack_into('<I', grp_buf, 0x3c, 1)  # stored_target_count = 1
        put(mgr + 0x5b0, bytes(grp_buf))
        put(node_main, struct.pack('<3Q', node_dlg, sentinel, res_main))
        put(node_dlg, struct.pack('<3Q', sentinel, node_main, res_dlg))

        # Initially: MainMenuApp has target_mask_set=True (0x08), DialogBoxApp has target_mask_set=False (0x00).
        put(res_main + 0xE0, struct.pack('<Q', 0x08))
        put(res_dlg + 0xE0, struct.pack('<Q', 0x00))

        holder, movie, sr, stage, root_disp, root_as3, root_traits = (
            0x260000, 0x270000, 0x280000, 0x290000, 0x2a0000, 0x2b0000, 0x2c0000,
        )
        put(res_main + 0x3a8, struct.pack('<Q', holder))
        put(holder + 0x18, struct.pack('<Q', movie))
        put(movie + 0x18, struct.pack('<Q', sr))
        put(sr + 0x198, struct.pack('<Q', stage))
        put(stage + 0x110, struct.pack('<Q', root_disp))
        rd_buf = bytearray(0x70)
        struct.pack_into('<Q', rd_buf, 0, base + VT['container'])
        struct.pack_into('<Q', rd_buf, 0x38, stage)
        struct.pack_into('<H', rd_buf, 0x6a, 0x4000)
        rd_buf[0x6d] = 0x10
        put(root_disp, bytes(rd_buf))
        root_as3_slot = root_disp + 0x50
        put(root_as3_slot, struct.pack('<Q', root_as3))
        ra_buf = bytearray(0x90)
        struct.pack_into('<Q', ra_buf, 0, base + 0x04ec3fe0)
        struct.pack_into('<Q', ra_buf, 0x28, root_traits)
        struct.pack_into('<Q', ra_buf, 0x88, root_disp)
        put(root_as3, bytes(ra_buf))
        put(root_as3 + 0x40, b'\x01')  # MainMenuApp stays isOpen=True in background!
        put(root_as3 + 0x41, b'\x00')

        from native.hubs.scaleform.constants import BUILD_ID as _SF_BUILD_ID

        class _FakeIO:
            session = SimpleNamespace(supports_read_batch=True, build_id=_SF_BUILD_ID)
            limits = Limits(max_requests=500, max_seconds=3.0)
            phase = ''

            def module_read(self, rva: int, size: int) -> bytes:
                return mod_mem[(rva, size)]

            def read(self, addr: int, size: int, _slot: int, _owner: int, _span: int) -> bytes:
                return mem[(addr, size)]

            def read_many(self, keys):
                return tuple(mem[(k[0], k[1])] for k in keys)

        cache = UISessionCache(base)
        cache.active_root_fast = {
            'gui_focus': None,
            'module_base': base,
            'group_count': 1,
            'group_array': 0x200000,
            'records': ({'record': rec, 'record_slot': 0x200008, 'vectors_raw': vec_raw},),
            'groups': ({
                'manager': mgr,
                'manager_slot': 0x2200d0,
                'component': 0x220000,
                'first': node_main,
                'last': node_dlg,
                'stored_target_count': 1,
                'list_nodes': (
                    (node_main, sentinel, node_dlg, sentinel, res_main),
                    (node_dlg, node_main, sentinel, node_main, res_dlg),
                ),
                'list_node_tmasks': (True, False),
            },),
            'higher_prio_checks': (),
            'chosen': {
                'prio': 1,
                'cls': 'MainMenuApp',
                'screen_kind': 'main_menu',
                'screen_label': '메인 메뉴',
                'resource': res_main,
                'resource_slot': node_main + 16,
                'manager': mgr,
                'holder': holder,
                'movie': movie,
                'script_root': sr,
                'stage': stage,
                'root': root_disp,
                'root_bridge_index': 0x10,
                'root_as3': root_as3,
                'root_as3_slot': root_as3_slot,
                'root_traits': root_traits,
                'root_instance_vtable_rva': 0x04ec3fe0,
                'is_open_off': 0x40,
                'is_closing_off': 0x41,
                'chain': {'root': hex(root_disp), 'root_owner_slot': hex(stage + 0x110), 'holder': hex(holder)},
            },
        }
        io = _FakeIO()
        # 1. Clean hit while MainMenuApp owns target_mask_set.
        self.assertIsNotNone(_rs._try_select_active_root_fast(io, base, gui_focus=None, cache=cache))

        # 2. Modal swap: MainMenuApp loses target_mask_set (1->0) AND DialogBoxApp gains it (0->1)
        #    while stored_target_count stays 1 and MainMenuApp.isOpen stays 1!
        put(res_main + 0xE0, struct.pack('<Q', 0x00))
        put(res_dlg + 0xE0, struct.pack('<Q', 0x08))
        self.assertIsNone(_rs._try_select_active_root_fast(io, base, gui_focus=None, cache=cache))
        self.assertIsNone(cache.active_root_fast)

    def test_resolve_ancestors_fast_survives_native_sprite_classname_error(self):
        import struct
        from types import SimpleNamespace
        from native.collector.packet_session import Limits
        from native.hubs.scaleform.constants import VT
        from native.hubs.scaleform import focus_manager as _fm, root_select as _rs
        from native.hubs.scaleform.constants import BUTTON_GROUP_VTABLE_RVA
        from native.hubs.scaleform.constants import REGISTRY_RVA as _SCHEDULER_REGISTRY_RVA

        base = 0x140000000
        mem: dict[tuple[int, int], bytes] = {}

        def put(addr: int, data: bytes) -> None:
            mem[(addr, len(data))] = data

        foc_disp = 0x500000
        sprite_disp = 0x501000
        row_disp = 0x502000
        root_disp = 0x503000
        sprite_as3, row_as3, root_as3 = 0x601000, 0x602000, 0x603000
        sprite_traits, row_traits, root_traits = 0x701000, 0x702000, 0x703000

        def make_disp(addr: int, parent: int, bidx: int) -> None:
            buf = bytearray(0x78)
            struct.pack_into('<Q', buf, 0, base + VT['container'])
            struct.pack_into('<Q', buf, 0x38, parent)
            struct.pack_into('<H', buf, 0x6a, 0x4000)  # own_visible=True
            buf[0x6d] = bidx
            struct.pack_into('<Q', buf, 0x70, 0)  # extra=0
            put(addr, bytes(buf))

        def make_bridge_and_as3(disp: int, bidx: int, as3: int, traits: int) -> None:
            br = bytearray(32)
            struct.pack_into('<Q', br, 0, base + VT['movieclip_bridge'])
            struct.pack_into('<Q', br, 16, as3)
            struct.pack_into('<Q', br, 24, disp)
            put(disp + bidx * 4, bytes(br))
            ab = bytearray(0x90)
            struct.pack_into('<Q', ab, 0, base + 0x04ec3fe0)
            struct.pack_into('<Q', ab, 0x28, traits)
            struct.pack_into('<Q', ab, 0x88, disp)
            put(as3, bytes(ab))

        make_disp(sprite_disp, row_disp, 0x10)
        make_disp(row_disp, root_disp, 0x10)
        make_disp(root_disp, 0, 0x10)
        make_bridge_and_as3(sprite_disp, 0x10, sprite_as3, sprite_traits)
        make_bridge_and_as3(row_disp, 0x10, row_as3, row_traits)
        make_bridge_and_as3(root_disp, 0x10, root_as3, root_traits)
        put(row_as3 + 0x58, struct.pack('<i', 2))

        class _IO:
            session = SimpleNamespace(supports_read_batch=True, build_id=BUILD_ID)

            def read(self, addr: int, size: int, _slot: int, _owner: int, _span: int) -> bytes:
                return mem[(addr, size)]

            def read_many(self, keys):
                return tuple(mem[(k[0], k[1])] for k in keys)

        class _Graph:
            def __init__(self):
                self.io = _IO()
                self.base = base
                self.nodes = {}
                self.instances = {}
                self.menu = None

            def class_name(self, item: dict) -> str:
                if item['traits'] == sprite_traits:
                    raise ValueError('classname_traits_type_unverified')
                if item['traits'] == row_traits:
                    return 'components.itemRenderers::HSelectorItem'
                if item['traits'] == root_traits:
                    return 'AvatarEditorApp'
                raise ValueError('unknown')

        cache = UISessionCache(base)
        cache.field_offsets[(row_traits, '_focusedIndex', 'int32')] = 0x58
        cache.field_offsets[(sprite_traits, '_focusedIndex', 'int32')] = None
        cache.field_offsets[(root_traits, '_focusedIndex', 'int32')] = None

        res = _fm._resolve_ancestors_fast(
            _Graph(),
            {'address': foc_disp, 'parent': sprite_disp},
            root_display=root_disp,
            holder=0x900000,
            root_class='AvatarEditorApp',
            cache=cache,
        )
        self.assertIsNotNone(res)
        ancestors, _sname, _slbl, _plbl, fidx = res
        self.assertEqual([cls for _n, cls in ancestors], [
            'AvatarEditorApp',
            'components.itemRenderers::HSelectorItem',
            None,
        ])
        self.assertEqual(fidx, 2)

    def test_avatar_editor_tabbar_row_renderers_grid_panels_and_name_entry_editing_ko_and_en(self):
        # 1. TabBar (_currentTabIndex=1 -> 'Complexion') + HSelectorItem / RandomiseHeaderItem / CollapsibleItem / SwatchItem
        nodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'tabBar'),
            0x03: _n(0x03, '_content'),
            0x04: _n(0x04, 'tab0'),
            0x05: _n(0x05, 'labelField', kind='text'),
            0x06: _n(0x06, 'tab1'),
            0x07: _n(0x07, 'labelField', kind='text'),
            0x10: _n(0x10, 'hSelRow'),
            0x11: _n(0x11, 'title', kind='text'),
            0x12: _n(0x12, 'selector'),
            0x13: _n(0x13, 'labelField', kind='text'),
            0x20: _n(0x20, 'randRow'),
            0x21: _n(0x21, 'title', kind='text'),
            0x22: _n(0x22, 'randomise'),
            0x30: _n(0x30, 'collRow'),
            0x31: _n(0x31, 'label', kind='text'),
            0x32: _n(0x32, 'button'),
            0x40: _n(0x40, 'swatchRow'),
            0x41: _n(0x41, 'title', kind='text'),
            0x42: _n(0x42, 'button'),
        }
        objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True, '_currentTabIndex': 1}),
            0x02: _o(0x02, 'core.components::TabBar', values={'_selectedIndex': 1}),
            0x03: _o(0x03, 'flash.display::Sprite'),
            0x10: _o(0x10, 'components.itemRenderers::HSelectorItem', values={'_isChildFocused': True}),
            0x12: _o(0x12, 'components.elements::DataStepper', values={'_isFocused': True, '_enabled': True}),
            0x20: _o(0x20, 'components.itemRenderers::RandomiseHeaderItem', values={'_isChildFocused': False}),
            0x22: _o(0x22, 'core.components::Button', values={'_isFocused': False, '_enabled': True}),
            0x30: _o(0x30, 'components.itemRenderers::CollapsibleItem', values={'_isChildFocused': False, '_expanded': True}),
            0x32: _o(0x32, 'core.components::Button', values={'_isFocused': False, '_enabled': True}),
            0x40: _o(0x40, 'components.itemRenderers::SwatchItem', values={'_isChildFocused': False}),
            0x42: _o(0x42, 'core.components::Button', values={'_isFocused': False, '_enabled': True}),
        }
        refs = {
            (objs[0x01]['as3'], 'tabBar'): objs[0x02],
            (objs[0x02]['as3'], '_content'): objs[0x03],
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [nodes[0x02], nodes[0x10], nodes[0x20], nodes[0x30], nodes[0x40]],
                0x02: [nodes[0x03]],
                0x03: [nodes[0x04], nodes[0x06]],
                0x04: [nodes[0x05]],
                0x06: [nodes[0x07]],
                0x10: [nodes[0x11], nodes[0x12]],
                0x12: [nodes[0x13]],
                0x20: [nodes[0x21], nodes[0x22]],
                0x30: [nodes[0x31], nodes[0x32]],
                0x40: [nodes[0x41], nodes[0x42]],
            },
            {
                0x05: 'Body',
                0x07: 'Complexion',
                0x11: 'Preset\r',
                0x13: 'Female Preset 01',
                0x21: 'Complexion\r',
                0x31: 'Eye Shape\r',
                0x41: 'Eye Colour\r',
            },
            refs_map=refs,
        )
        # 1a. HSelectorItem
        hit_hs = _walk_focus_tree(g, nodes[0x01], root_class='AvatarEditorApp')
        self.assertIsNotNone(hit_hs)
        self.assertEqual(hit_hs['section_name'], 'avatar_tab_1')
        self.assertEqual(hit_hs['section_label'], 'Complexion')
        self.assertEqual(hit_hs['texts'], ('Preset', 'Female Preset 01'))

        # 1b. RandomiseHeaderItem randomise button (KO & EN)
        objs[0x10]['values']['_isChildFocused'] = False
        objs[0x12]['values']['_isFocused'] = False
        objs[0x20]['values']['_isChildFocused'] = True
        objs[0x22]['values']['_isFocused'] = True
        with use_language('ko'):
            hit_rnd_ko = _walk_focus_tree(g, nodes[0x01], root_class='AvatarEditorApp')
            self.assertEqual(hit_rnd_ko['texts'], ('Complexion', 'Randomise'))
        with use_language('en'):
            hit_rnd_en = _walk_focus_tree(g, nodes[0x01], root_class='AvatarEditorApp')
            self.assertEqual(hit_rnd_en['texts'], ('Complexion', 'Randomise'))

        # 1c. CollapsibleItem with _expanded=True
        objs[0x20]['values']['_isChildFocused'] = False
        objs[0x22]['values']['_isFocused'] = False
        objs[0x30]['values']['_isChildFocused'] = True
        objs[0x32]['values']['_isFocused'] = True
        hit_coll = _walk_focus_tree(g, nodes[0x01], root_class='AvatarEditorApp')
        self.assertEqual(hit_coll['texts'], ('Eye Shape',))
        self.assertIs(hit_coll['expanded'], True)

        # 1d. SwatchItem with icon-only button
        objs[0x30]['values']['_isChildFocused'] = False
        objs[0x32]['values']['_isFocused'] = False
        objs[0x40]['values']['_isChildFocused'] = True
        objs[0x42]['values']['_isFocused'] = True
        hit_sw = _walk_focus_tree(g, nodes[0x01], root_class='AvatarEditorApp')
        self.assertEqual(hit_sw['texts'], ('Eye Colour',))

        # 2. ItemSelectorPanel + InfoDisplayComponent (itemInfo) + EquipableItem (zero own texts + tickbox)
        inodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'tabBar'),
            0x03: _n(0x03, '_content'),
            0x04: _n(0x04, 'tab0'),
            0x05: _n(0x05, 'labelField', kind='text'),
            0x06: _n(0x06, 'tab1'),
            0x07: _n(0x07, 'labelField', kind='text'),
            0x50: _n(0x50, 'itemPanel'),
            0x51: _n(0x51, 'optionLabel', kind='text'),
            0x52: _n(0x52, 'categoryLabel', kind='text'),
            0x53: _n(0x53, 'itemInfo'),
            0x54: _n(0x54, 'nameLabel', kind='text'),
            0x55: _n(0x55, 'priceLabel', kind='text'),
            0x56: _n(0x56, 'price', kind='text', visible=False),
            0x57: _n(0x57, 'gridMenu'),
            0x58: _n(0x58, 'tile0'),
            0x59: _n(0x59, 'tickbox', visible=True),
        }
        iobjs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True, '_currentTabIndex': 1}),
            0x02: _o(0x02, 'core.components::TabBar', values={'_selectedIndex': 1}),
            0x03: _o(0x03, 'flash.display::Sprite'),
            0x50: _o(0x50, 'components.panels::ItemSelectorPanel', values={'_isChildFocused': True}),
            0x53: _o(0x53, 'purchasing.components::InfoDisplayComponent', values={'_isOwned': True}),
            0x57: _o(0x57, 'core.components::VGridMenu', values={'_isChildFocused': True, '_focusedIndex': 0}),
            0x58: _o(0x58, 'components::EquipableItem', values={'_isFocused': True, '_enabled': True}),
            0x59: _o(0x59, 'flash.display::MovieClip', visible=True),
        }
        irefs = {
            (iobjs[0x01]['as3'], 'tabBar'): iobjs[0x02],
            (iobjs[0x02]['as3'], '_content'): iobjs[0x03],
            (iobjs[0x50]['as3'], 'itemInfo'): iobjs[0x53],
            (iobjs[0x58]['as3'], 'tickbox'): iobjs[0x59],
        }
        ig = _FakeGraph(
            inodes, iobjs,
            {
                0x01: [inodes[0x02], inodes[0x50]],
                0x02: [inodes[0x03]],
                0x03: [inodes[0x04], inodes[0x06]],
                0x04: [inodes[0x05]],
                0x06: [inodes[0x07]],
                0x50: [inodes[0x51], inodes[0x52], inodes[0x53], inodes[0x57]],
                0x53: [inodes[0x54], inodes[0x55], inodes[0x56]],
                0x57: [inodes[0x58]],
                0x58: [inodes[0x59]],
            },
            {
                0x05: 'Body',
                0x07: 'Complexion',
                0x51: 'Complexion // ',
                0x52: 'Skin Base',
                0x54: 'Pale',
                0x55: 'Cost',
                0x56: '1,650 ARX',
            },
            refs_map=irefs,
        )
        hit_eq = _walk_focus_tree(ig, inodes[0x01], root_class='AvatarEditorApp')
        self.assertIsNotNone(hit_eq)
        self.assertEqual(hit_eq['section_label'], 'Complexion')
        self.assertEqual(hit_eq['popup_label'], 'Skin Base')
        self.assertEqual(hit_eq['texts'], ('Pale',))
        self.assertIs(hit_eq['toggled'], True)

        # Unowned ARX item shows price cleanly and does not mark toggled when tickbox is hidden.
        iobjs[0x53]['values']['_isOwned'] = False
        inodes[0x56] = _n(0x56, 'price', kind='text', visible=True)
        inodes[0x59] = _n(0x59, 'tickbox', visible=False)
        iobjs[0x59]['own_visible'] = False
        ig_arx = _FakeGraph(
            inodes, iobjs,
            {
                0x01: [inodes[0x02], inodes[0x50]],
                0x02: [inodes[0x03]],
                0x03: [inodes[0x04], inodes[0x06]],
                0x04: [inodes[0x05]],
                0x06: [inodes[0x07]],
                0x50: [inodes[0x51], inodes[0x52], inodes[0x53], inodes[0x57]],
                0x53: [inodes[0x54], inodes[0x55], inodes[0x56]],
                0x57: [inodes[0x58]],
                0x58: [inodes[0x59]],
            },
            {
                0x05: 'Body',
                0x07: 'Complexion',
                0x51: 'Complexion // ',
                0x52: 'Hair',
                0x54: 'Mohawk',
                0x55: 'Cost',
                0x56: '1,650 ARX',
            },
            refs_map=irefs,
        )
        hit_arx = _walk_focus_tree(ig_arx, inodes[0x01], root_class='AvatarEditorApp')
        self.assertEqual(hit_arx['texts'], ('Mohawk', '1,650 ARX'))
        self.assertIsNone(hit_arx['toggled'])

        # 3. AvatarEditorApp NameEntry + InputFieldSkin._inSoftKeyboardMode editing mode (KO & EN)
        nnodes = {
            0x01: _n(0x01, 'content'),
            0x10: _n(0x10, 'nameEntry'),
            0x11: _n(0x11, 'vbox'),
            0x12: _n(0x12, None, kind='text'),
            0x13: _n(0x13, None, kind='text'),
            0x14: _n(0x14, None, kind='text'),
            0x15: _n(0x15, 'inputField'),
            0x16: _n(0x16, 'textField', kind='text'),
            0x17: _n(0x17, 'nameErrorLabel', kind='text', visible=False),
            0x18: _n(0x18, 'waitSpinner', visible=False),
            0x20: _n(0x20, 'saveLoadContainer'),
            0x21: _n(0x21, 'confirmBtn'),
            0x22: _n(0x22, 'labelField', kind='text'),
        }
        skin_obj = {'as3': 0x91000, 'traits': 0x91, 'owner_slot': 0x15, 'class': 'elite.skins::InputFieldSkin', 'values': {'_inSoftKeyboardMode': False}}
        nobjs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'components::NameEntry', values={'_isChildFocused': True}),
            0x15: _o(0x15, 'core.components::InputField', values={'_isFocused': True, '_enabled': True}),
            0x17: _o(0x17, 'core.components::Label', visible=False),
            0x18: _o(0x18, 'anims::LoadingRing', visible=False),
            0x20: _o(0x20, 'components::SaveLoadContainer', values={'_isChildFocused': False}),
            0x21: _o(0x21, 'core.components::Button', values={'_isFocused': False, '_enabled': True}),
        }
        nrefs = {
            (nobjs[0x01]['as3'], 'nameEntry'): nobjs[0x10],
            (nobjs[0x10]['as3'], 'inputField'): nobjs[0x15],
            (nobjs[0x10]['as3'], 'nameErrorLabel'): nobjs[0x17],
            (nobjs[0x10]['as3'], 'waitSpinner'): nobjs[0x18],
            (nobjs[0x15]['as3'], '_skin'): skin_obj,
        }
        ng = _FakeGraph(
            nnodes, nobjs,
            {
                0x01: [nnodes[0x10], nnodes[0x20]],
                0x10: [nnodes[0x11], nnodes[0x15], nnodes[0x17], nnodes[0x18]],
                0x11: [nnodes[0x12], nnodes[0x13], nnodes[0x14]],
                0x15: [nnodes[0x16]],
                0x20: [nnodes[0x21]],
                0x21: [nnodes[0x22]],
            },
            {
                0x12: "Welcome to the Pilots'\xa0Federation\r",
                0x13: "Please register your name in the Pilots' Federation database\r(Maximum 20 characters)\r",
                0x14: 'CMDR\r',
                0x16: 'TESTER ONE',
                0x17: 'Name already taken',
                0x22: 'Confirm',
            },
            refs_map=nrefs,
        )
        # Highlighted (not editing yet)
        hit_ne_hl = _walk_focus_tree(ng, nnodes[0x01], root_class='AvatarEditorApp')
        self.assertEqual(hit_ne_hl['section_name'], 'nameEntry')
        self.assertEqual(hit_ne_hl['section_label'], "Welcome to the Pilots' Federation")
        self.assertEqual(hit_ne_hl['texts'], ('CMDR', 'TESTER ONE'))
        self.assertIs(hit_ne_hl['is_text_input'], True)
        self.assertIs(hit_ne_hl['is_editing'], False)
        snap_hl = UIFocusSnapshot(
            screen_kind='avatar_editor', root_class='AvatarEditorApp', screen_label='홀로-미',
            section_name=hit_ne_hl['section_name'], section_label=hit_ne_hl['section_label'],
            popup_label=None, control_name='inputField', control_class='core.components::InputField',
            texts=hit_ne_hl['texts'], description=hit_ne_hl['description'],
            is_text_input=True, input_value='TESTER ONE', is_editing=False,
        )
        # Enter editing mode (_inSoftKeyboardMode=True)
        skin_obj['values']['_inSoftKeyboardMode'] = True
        hit_ne_ed = _walk_focus_tree(ng, nnodes[0x01], root_class='AvatarEditorApp')
        self.assertIs(hit_ne_ed['is_editing'], True)
        snap_ed = UIFocusSnapshot(
            screen_kind='avatar_editor', root_class='AvatarEditorApp', screen_label='홀로-미',
            section_name=hit_ne_ed['section_name'], section_label=hit_ne_ed['section_label'],
            popup_label=None, control_name='inputField', control_class='core.components::InputField',
            texts=hit_ne_ed['texts'], description=hit_ne_ed['description'],
            is_text_input=True, input_value='TESTER ONE', is_editing=True,
        )
        self.assertNotEqual(snap_hl.signature, snap_ed.signature)
        with use_language('ko'):
            self.assertEqual(format_ui_focus(snap_ed, prev_obs=snap_hl), '편집 중')
            self.assertEqual(format_ui_focus(snap_hl, prev_obs=snap_ed), '편집 종료, TESTER ONE')
        with use_language('en'):
            self.assertEqual(format_ui_focus(snap_ed, prev_obs=snap_hl), 'Editing')
            self.assertEqual(format_ui_focus(snap_hl, prev_obs=snap_ed), 'Editing finished, TESTER ONE')

        # Focus moves to Confirm button while NameEntry is still open -> attaches entered CMDR name!
        nobjs[0x10]['values']['_isChildFocused'] = False
        nobjs[0x15]['values']['_isFocused'] = False
        nobjs[0x20]['values']['_isChildFocused'] = True
        nobjs[0x21]['values']['_isFocused'] = True
        hit_confirm = _walk_focus_tree(ng, nnodes[0x01], root_class='AvatarEditorApp')
        self.assertEqual(hit_confirm['section_label'], "Welcome to the Pilots' Federation")
        self.assertEqual(hit_confirm['texts'], ('Confirm',))
        self.assertEqual(hit_confirm['description'], 'CMDR TESTER ONE')

    def test_fast_path_packet_anchor_changed_clears_poisoned_caches_and_recovers(self):
        import struct
        from types import SimpleNamespace
        from native.collector.packet_session import Limits
        from native.hubs.scaleform.constants import VT
        from native.hubs.scaleform import focus_manager as _fm, root_select as _rs
        from native.hubs.scaleform.constants import BUTTON_GROUP_VTABLE_RVA
        from native.hubs.scaleform.constants import REGISTRY_RVA as _SCHEDULER_REGISTRY_RVA
        from native.collector.packet_session import PacketAnchorChanged

        base = 0x140000000

        # 1. _try_select_active_root_fast clears cache.active_root_fast on PacketAnchorChanged!
        from native.hubs.scaleform.constants import BUILD_ID as _SF_BUILD_ID

        class _AnchorFailIO:
            session = SimpleNamespace(supports_read_batch=True, build_id=_SF_BUILD_ID)
            phase = ''

            def module_read(self, _rva: int, _size: int) -> bytes:
                return struct.pack('<2Q', 1, 0x200000)

            def read_many(self, _keys):
                raise PacketAnchorChanged(7)

        cache = UISessionCache(base)
        cache.active_root_fast = {
            'gui_focus': None,
            'module_base': base,
            'group_count': 1,
            'group_array': 0x200000,
            'records': (),
            'groups': (),
            'higher_prio_checks': (),
            'chosen': {
                'prio': 2, 'cls': 'AvatarEditorApp', 'screen_kind': 'avatar_editor',
                'screen_label': '홀로-미', 'resource': 0x1000, 'resource_slot': 0x1010,
                'manager': 0x2000, 'holder': 0x3000, 'movie': 0x4000, 'script_root': 0x5000,
                'stage': 0x6000, 'root': 0x7000, 'root_bridge_index': 1,
                'root_as3': 0x8000, 'root_as3_slot': 0x8010, 'root_traits': 0x9000,
                'root_instance_vtable_rva': 0x100, 'is_open_off': 0x40, 'is_closing_off': 0x41,
                'chain': {},
            },
        }
        with self.assertRaises(PacketAnchorChanged):
            _rs._try_select_active_root_fast(_AnchorFailIO(), base, gui_focus=None, cache=cache)
        self.assertIsNone(cache.active_root_fast)

        # 2. _resolve_ancestors_fast pops stale ancestor_chains entry on PacketAnchorChanged!
        cache_key = (0x3000, 0x501000)
        cache.ancestor_chains[cache_key] = {
            'root_display': 0x503000,
            'section_name': None,
            'section_label': None,
            'popup_label': None,
            'entries': ({
                'address': 0x501000, 'vtable_rva': VT['container'], 'parent': 0x503000,
                'bridge_index': 0, 'name': None, 'cls': None, 'as3': 0, 'as3_slot': 0,
                'focused_index_off': None,
            },),
        }
        fake_graph = SimpleNamespace(io=_AnchorFailIO(), base=base, nodes={})
        with self.assertRaises(PacketAnchorChanged):
            _fm._resolve_ancestors_fast(
                fake_graph, {'address': 0x500000, 'parent': 0x501000},
                root_display=0x503000, holder=0x3000, root_class='AvatarEditorApp', cache=cache,
            )
        self.assertNotIn(cache_key, cache.ancestor_chains)

        # 3. End-to-end read_active_ui_focus recovers on Attempt #2 when Attempt #1 hits PacketAnchorChanged!
        game = {'pid': 10, 'creation': 1, 'path': 'C:/synthetic/Game.exe'}
        session = _StubSession(game)
        nodes = {
            0x10: _n(0x10, 'root'),
            0x11: _n(0x11, 'btnStart'),
            0x12: _n(0x12, 'labelField', kind='text'),
        }
        objs = {
            0x10: _o(0x10, 'MainMenuApp', values={'isOpen': True, 'isClosing': False, '_isChildFocused': True}),
            0x11: _o(0x11, 'components.itemRenderers::HomeButton', values={'_isFocused': True, '_enabled': True}),
        }
        g_main = _FakeGraph(nodes, objs, {0x10: [nodes[0x11]], 0x11: [nodes[0x12]]}, {0x12: 'Start'})
        chosen_main = (1, 'MainMenuApp', 'main_menu', '메인 메뉴', g_main, {'root': '0x10'}, objs[0x10])
        cache2 = UISessionCache(session.module_base)
        cache2.active_root_fast = {'stale': True}
        calls = {'n': 0}

        def _select_once_raced(_io, _base, *, gui_focus, cache):
            calls['n'] += 1
            if cache is not None and cache.active_root_fast is not None:
                raise PacketAnchorChanged(calls['n'])
            return chosen_main

        with use_language('ko'), \
             patch('native.hubs.scaleform.focus._select_active_root', side_effect=_select_once_raced):
            snap = read_active_ui_focus(session, game=game, gui_focus=None, cache=cache2)
        self.assertIsNotNone(snap)
        self.assertEqual(calls['n'], 2)
        self.assertIsNone(cache2.active_root_fast)
        self.assertEqual(snap.root_class, 'MainMenuApp')
        self.assertEqual(snap.texts, ('Start',))

    def test_avatar_editor_transient_null_focus_suppressed_and_save_exit_popup_reads_unnamed_body(self):
        # 1. Transient null focus inside AvatarEditorApp does NOT spam footer '[MOUSE 2] Rotate'.
        game = {'pid': 10, 'creation': 1, 'path': 'C:/synthetic/Game.exe'}
        session = _StubSession(game)
        nodes = {
            0x10: _n(0x10, 'root'),
            0x11: _n(0x11, 'rotate', kind='text'),
            0x12: _n(0x12, 'undoRedoLabel', kind='text'),
        }
        objs = {0x10: _o(0x10, 'AvatarEditorApp', values={'isOpen': True, 'isClosing': False})}
        g_ae = _FakeGraph(
            nodes, objs, {0x10: [nodes[0x11], nodes[0x12]]},
            {0x11: '[MOUSE 2] Rotate', 0x12: '[undo] Undo - Redo [redo]'},
        )
        chosen = (2, 'AvatarEditorApp', 'avatar_editor', '홀로-미', g_ae, {'root': '0x10'}, objs[0x10])
        with patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen):
            snap = read_active_ui_focus(session, game=game, gui_focus=None)
        self.assertIsNone(snap)

        # 2. SaveExitPopup with unnamed body label reads confirmation message while excluding button texts!
        pnodes = {
            0x01: _n(0x01, 'saveExitPopup'),
            0x02: _n(0x02, None, kind='text'),
            0x03: _n(0x03, 'backButton'),
            0x04: _n(0x04, 'labelField', kind='text'),
            0x05: _n(0x05, 'confirmButton'),
            0x06: _n(0x06, 'labelField', kind='text'),
        }
        pobjs = {
            0x01: _o(0x01, 'components::SaveExitPopup', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
            0x05: _o(0x05, 'core.components::Button', values={'_isFocused': False, '_enabled': True}),
        }
        prefs = {
            (pobjs[0x01]['as3'], 'backButton'): pobjs[0x03],
            (pobjs[0x01]['as3'], 'confirmButton'): pobjs[0x05],
        }
        pg = _FakeGraph(
            pnodes, pobjs,
            {0x01: [pnodes[0x02], pnodes[0x03], pnodes[0x05]], 0x03: [pnodes[0x04]], 0x05: [pnodes[0x06]]},
            {0x02: 'Are you sure you want to exit to the main menu?', 0x04: 'Back', 0x06: 'Confirm'},
            refs_map=prefs,
        )
        with use_language('ko'):
            hit_pop = _walk_focus_tree(pg, pnodes[0x01], root_class='AvatarEditorApp')
            self.assertIsNotNone(hit_pop)
            self.assertEqual(hit_pop['popup_label'], 'Save and Exit')
            self.assertEqual(hit_pop['texts'], ('Back',))
            self.assertEqual(hit_pop['description'], 'Are you sure you want to exit to the main menu?')


class TextInputDashboardBypassTests(unittest.TestCase):
    def test_ui_provider_tracks_in_text_input_and_preserves_across_typing_keydowns(self):
        s_input = UIFocusSnapshot(
            screen_kind='commander_creation', root_class='NewCommanderScreen2App',
            screen_label='신규 사령관 생성', section_name=None, section_label=None, popup_label=None,
            control_name='commanderNameInput', control_class='core.components::InputField',
            texts=('Commander Name', '비어 있음'), is_text_input=True, input_value='',
        )
        s_typed = UIFocusSnapshot(
            screen_kind='commander_creation', root_class='NewCommanderScreen2App',
            screen_label='신규 사령관 생성', section_name=None, section_label=None, popup_label=None,
            control_name='commanderNameInput', control_class='core.components::InputField',
            texts=('Commander Name', 'A'), is_text_input=True, input_value='A',
        )
        s_btn = UIFocusSnapshot(
            screen_kind='commander_creation', root_class='NewCommanderScreen2App',
            screen_label='신규 사령관 생성', section_name=None, section_label=None, popup_label=None,
            control_name='confirmButton', control_class='core.components::Button',
            texts=('Confirm',), is_text_input=False, input_value=None,
        )

        class _StepReader:
            def __init__(self):
                self.current = s_input

            def read_focus(self, context, *, gui_focus, should_abort=None):
                return self.current, time.monotonic_ns()

            def close(self):
                return _CLOSED

        reader = _StepReader()
        owned = object()
        gate = InputEpochGate(_CONTEXT, owned)
        gate.bind()
        gate.foreground(True, neutral=True)

        provider = UIProvider(
            Path('C:/synthetic'),
            host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
            _reader_factory=lambda _proj: reader,
        )
        provider.IDLE_POLL_SECONDS = 0.02
        provider.bind_input_gate(gate)
        stop = threading.Event()
        with use_language('ko'):
            provider.start(_CONTEXT, owned_handle=owned, stop=stop)
            try:
                self.assertTrue(provider.publication_ready.wait(2.0))
                self.assertTrue(provider.in_text_input())
                self.assertTrue(provider.status()['in_text_input'])
                msgs0 = provider.poll_messages(verified_only=True)
                self.assertEqual(len(msgs0), 1)
                provider.message_started(msgs0[0])
                provider.message_finished(msgs0[0], {'outcome': 'completed', 'status_code': 0}, True)

                # Simulate pressing 'A' key while inside the text box: in_text_input stays True (no race gap!).
                reader.current = s_typed
                provider.publication_ready.clear()
                gate.event(ord('A'), True)
                self.assertTrue(provider.in_text_input())
                gate.event(ord('A'), False)
                self.assertTrue(provider.publication_ready.wait(2.0))
                msgs1 = provider.poll_messages(verified_only=True)
                self.assertEqual([m.text for m in msgs1], ['A'])
                self.assertTrue(provider.in_text_input())
                provider.message_started(msgs1[0])
                provider.message_finished(msgs1[0], {'outcome': 'completed', 'status_code': 0}, True)

                # Moving focus to Confirm button clears in_text_input immediately.
                reader.current = s_btn
                provider.publication_ready.clear()
                gate.event(0x28, True)  # Down arrow
                gate.event(0x28, False)
                self.assertTrue(provider.publication_ready.wait(2.0))
                self.assertFalse(provider.in_text_input())
            finally:
                stop.set()
                self.assertTrue(provider.stop().complete)

    def test_product_worker_blocks_slash_dashboard_while_ui_provider_in_text_input(self):
        from datetime import datetime, timezone
        from elite_access import runtime as product
        from elite_access.protocol import Observation

        worker = product.ProductWorker.__new__(product.ProductWorker)
        worker.dashboard_gate = DashboardKeyGate()
        worker.engine = AccessibilityEngine(expected_build_id='a' * 64, expected_session_id='s1')
        worker.state = {'game': {'pid': 101}}
        worker.input_observer = None
        worker.spatial_beacon = None
        worker.horizon_beacon = None
        worker.compass_align = None
        worker.post_jump_avoidance = None
        worker.bindings = {}
        worker._toggle_binding_cache = {}
        worker._beacon_error_announced = False
        worker._horizon_error_announced = False
        worker._escape_align_active = False
        worker._escape_probe_active = False
        worker._scoop_auto_beacon_active = False
        worker._interdiction_auto_beacon_active = False
        worker._near_body_for_escape = False
        worker._fsd_charge_started_mono = None
        worker._prev_fsd_jump_flag = False
        worker._pending_fsd_jump_arrival = None
        worker._horizon_beacon_enabled = False
        worker._orbital_monitor_active = False
        worker._orbital_hud_live = False
        worker._last_orbital_pitch_deg = None
        worker._orbital_hold_level = False
        worker._last_valid_near_planet_mono = 0.0
        worker._last_orbital_body_name = None
        worker._last_generic_hud_message = None
        worker._last_dashboard_sync_key = None
        worker._sc_monitor_active = False
        worker._sc_monitor_interval_s = 1.0
        worker._hud_monitor_active = False
        worker._hud_monitor_interval_s = 1.25
        worker._manual_beacon_enabled = False
        worker._scoop_auto_suppressed = False
        worker._interdiction_auto_suppressed = False
        import queue as _q
        worker._flight_hud_samples = _q.SimpleQueue()
        worker._ship_computer_samples = _q.SimpleQueue()
        worker._orbital_samples = _q.SimpleQueue()

        ti_flag = {'active': True}
        worker.provider = Mock(spec=UIProvider)
        worker.provider.in_text_input.side_effect = lambda: ti_flag['active']
        worker.provider._compass_streaming = False
        worker.provider.latest_compass_snapshot.return_value = None

        with patch('elite_access.runtime.dashboard_sync.foreground_pid', return_value=101):
            # Out-of-game frontend (NewCommanderScreen2 / unseeded pre-LoadGame): '/' and Numpad '/'
            # stay blocked both while typing and after leaving text input.
            worker._sync_dashboard_context()
            self.assertTrue(worker.dashboard_gate.status()['in_game_blocked'])
            self.assertTrue(worker.dashboard_gate.status()['text_input_blocked'])
            self.assertFalse(worker.dashboard_gate.handle_key(VK_OEM_2, True))
            self.assertFalse(worker.dashboard_gate.handle_key(VK_DIVIDE, True))
            self.assertFalse(worker.dashboard_gate.is_open)

            ti_flag['active'] = False
            worker._sync_dashboard_context()
            self.assertTrue(worker.dashboard_gate.status()['in_game_blocked'])
            self.assertFalse(worker.dashboard_gate.status()['text_input_blocked'])
            self.assertFalse(worker.dashboard_gate.handle_key(VK_OEM_2, True))
            self.assertFalse(worker.dashboard_gate.is_open)

            # In active cockpit gameplay (InMainShip): text input blocks '/', and leaving text input
            # (catalog rev unchanged!) immediately invalidates sync_key and re-enables '/'!
            now_iso = datetime.now(timezone.utc).isoformat()
            worker.engine.consume(Observation(
                'a' * 64, 's1', 1, now_iso, 'status', 'Status',
                {'event': 'Status', 'timestamp': now_iso, 'Flags': (1 << 24), 'GuiFocus': 0},
            ))
            ti_flag['active'] = True
            worker._sync_dashboard_context()
            self.assertFalse(worker.dashboard_gate.status()['in_game_blocked'])
            self.assertTrue(worker.dashboard_gate.status()['text_input_blocked'])
            self.assertFalse(worker.dashboard_gate.handle_key(VK_OEM_2, True))
            self.assertFalse(worker.dashboard_gate.handle_key(VK_DIVIDE, True))
            self.assertFalse(worker.dashboard_gate.is_open)

            ti_flag['active'] = False
            worker._sync_dashboard_context()
            self.assertFalse(worker.dashboard_gate.status()['in_game_blocked'])
            self.assertFalse(worker.dashboard_gate.status()['text_input_blocked'])
            self.assertTrue(worker.dashboard_gate.handle_key(VK_OEM_2, True))
            self.assertTrue(worker.dashboard_gate.is_open)


if __name__ == '__main__':
    unittest.main()
