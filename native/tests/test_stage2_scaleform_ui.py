"""Comprehensive Stage 2 Scaleform UI, original-game-string, and KO/EN i18n unit tests."""
from __future__ import annotations

from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from elite_access.i18n import use_language
from native.hubs.scaleform.constants import BUILD_ID
from native.hubs.scaleform.labels import (
    CONTROL_FALLBACK_LABELS,
    GUI_FOCUS_TO_ROOT,
    ICON_CLASS_LABELS,
    POPUP_LABELS,
    ROOT_PRIORITY,
    SECTION_LABELS,
)
from native.hubs.scaleform.models import (
    CompassSnapshot,
    HudTelemetrySnapshot,
    OrbitalHudSnapshot,
    ShipComputerSnapshot,
    UIFocusSnapshot,
    UISessionCache,
)
from native.hubs.scaleform.focus_format import format_ui_focus
from native.hubs.scaleform.hud.ship_computer import read_ship_computer_hud
from native.hubs.scaleform.hud.telemetry_format import (
    _DIST_UNIT_KR,
    format_distance_value,
    format_hud_telemetry,
    format_speed_value,
    format_throttle_value,
    hud_is_reversing,
)
from native.hubs.scaleform.hud.compass_math import format_compass_direction
from native.hubs.scaleform.hud.orbital import (
    format_heading_korean,
    format_orbital_hud,
    format_pitch_korean,
    format_roll_korean,
    orbital_is_level,
)
from native.hubs.scaleform.screens.outfitting_helpers import _format_outfitting_compatibility
from native.hubs.scaleform.screens.station_services import _peek_ship_services_status
from native.hubs.scaleform.screens.map_ui import _read_map_route_summary, _read_map_selection_fallback
from native.hubs.scaleform.focus import read_active_ui_focus
from native.hubs.scaleform.focus_walk import _walk_focus_tree
from native.hubs.scaleform.root_select import _select_active_root

_HANGUL_RE = re.compile(r'[\uac00-\ud7a3]')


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
        if kind not in {'boolean', 'int32', 'uint32', 'number', 'string_node', 'reference_wrapper'}:
            raise KeyError(kind)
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


class Part1BilingualAndControlFlowTests(unittest.TestCase):
    def test_native_ingame_label_maps_preserve_english_while_mod_chrome_localizes(self):
        # Issue #138: Game-owned UI screen/section/popup/icon-tab labels stay faithful to native
        # in-game English wording across both KO and EN, while mod-authored telemetry/chrome
        # (such as distance units, screen-reader control states, and safety warnings) still localize.
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                for label_map in (SECTION_LABELS, POPUP_LABELS, CONTROL_FALLBACK_LABELS, ICON_CLASS_LABELS):
                    for key, val in label_map.items():
                        self.assertFalse(_HANGUL_RE.search(val), f'{key} leaked Hangul in {lang}: {val!r}')
                for k, (_r, lbl) in GUI_FOCUS_TO_ROOT.items():
                    self.assertFalse(_HANGUL_RE.search(lbl), f'GUI_FOCUS_TO_ROOT[{k}] leaked Hangul in {lang}: {lbl!r}')
                for k, (_p, _sk, lbl) in ROOT_PRIORITY.items():
                    self.assertFalse(_HANGUL_RE.search(lbl), f'ROOT_PRIORITY[{k}] leaked Hangul in {lang}: {lbl!r}')
                self.assertEqual(GUI_FOCUS_TO_ROOT[5], ('StationMenu2App', 'Starport Services'))
                self.assertEqual(GUI_FOCUS_TO_ROOT[6], ('MapUIApp', 'Galaxy Map'))
                self.assertEqual(GUI_FOCUS_TO_ROOT[8], ('MapUIApp', 'Orrery'))
                self.assertEqual(GUI_FOCUS_TO_ROOT[11], ('CodexApp', 'Codex'))
                self.assertEqual(ROOT_PRIORITY['StationMenu2App'][2], GUI_FOCUS_TO_ROOT[5][1])
                self.assertEqual(ROOT_PRIORITY['CockpitInternalPanelApp'][2], GUI_FOCUS_TO_ROOT[1][1])
                self.assertEqual(ROOT_PRIORITY['CockpitExternalPanelApp'][2], GUI_FOCUS_TO_ROOT[2][1])
                self.assertEqual(ROOT_PRIORITY['ChatWindowApp'][2], GUI_FOCUS_TO_ROOT[3][1])
                self.assertEqual(ROOT_PRIORITY['RolePanel3App'][2], GUI_FOCUS_TO_ROOT[4][1])
                self.assertEqual(ROOT_PRIORITY['LiveryApp'], (2, 'station_service', 'Livery'))
                self.assertEqual(SECTION_LABELS['locationPanel'], 'Navigation')
                self.assertEqual(SECTION_LABELS['CartographicsHomeLayout'], 'Universal Cartographics')
                self.assertEqual(POPUP_LABELS['ConfirmPurchasePopup'], 'Confirm Purchase')
                self.assertEqual(CONTROL_FALLBACK_LABELS['filtersbtn'], 'Filters')
                self.assertEqual(ICON_CLASS_LABELS['HardpointsIcon'], 'Hardpoints')

        with use_language('ko'):
            self.assertEqual(_DIST_UNIT_KR['Ls'], '광초')
            self.assertEqual(format_distance_value('14.2Ls'), '14.2 광초')
            self.assertEqual(format_distance_value('1,234 Ls'), '1,234 광초')

        with use_language('en'):
            for key, val in _DIST_UNIT_KR.items():
                self.assertFalse(_HANGUL_RE.search(val), f'_DIST_UNIT_KR[{key}] leaked Hangul in EN: {val!r}')
            self.assertEqual(format_distance_value('14.2Ls'), '14.2 light seconds')
            self.assertEqual(format_distance_value('7.93Mm'), '7.93 megameters')
            self.assertEqual(format_distance_value('1,234 Ls'), '1,234 light seconds')
            self.assertEqual(format_distance_value('12,345.6Ly'), '12,345.6 light years')

    def test_hud_is_reversing_and_telemetry_ko_en_parity(self):
        rev = HudTelemetrySnapshot(speed_text='130', throttle_desired=-0.5, target_name='Coelho Station', target_distance='2.4km', validated=True)
        fwd = HudTelemetrySnapshot(speed_text='130', throttle_desired=0.5, shield_text='100%', hull_text='95%', heat_text='38%', validated=True)
        sc = HudTelemetrySnapshot(speed_text='2.00c', throttle_desired=0.75, target_name='Matet 3', target_distance='14.0Ls', cruise_alignment='SAFE DISENGAGE READY', validated=True)
        docked = HudTelemetrySnapshot(speed_text='0', throttle_desired=0.0, validated=True)
        signed_rev = HudTelemetrySnapshot(speed_text='-45', throttle_desired=None, validated=True)

        self.assertTrue(hud_is_reversing(rev))
        self.assertTrue(hud_is_reversing(signed_rev))
        self.assertFalse(hud_is_reversing(fwd))
        self.assertFalse(hud_is_reversing(None))

        with use_language('ko'):
            self.assertEqual(format_speed_value('130', throttle_desired=-0.5), '후진 130 m/s')
            self.assertEqual(format_throttle_value(-0.5), '후진 스로틀 50%')
            self.assertEqual(format_hud_telemetry(rev, 'speed'), '후진 130 m/s, 후진 스로틀 50%')
            self.assertEqual(format_hud_telemetry(rev, 'summary'), '후진 130 m/s, Coelho Station 2.4km')
            self.assertIn('도달 약 7초', format_hud_telemetry(sc, 'distance', supercruise=True))

        with use_language('en'):
            self.assertEqual(format_speed_value('130', throttle_desired=-0.5), 'Reverse 130 m/s')
            self.assertEqual(format_throttle_value(-0.5), 'Reverse throttle 50%')
            self.assertEqual(format_throttle_value(0.75, supercruise=True), 'Supercruise throttle 75%')
            s_rev = format_hud_telemetry(rev, 'speed')
            self.assertEqual(s_rev, 'Reverse 130 m/s, Reverse throttle 50%')
            self.assertEqual(format_hud_telemetry(rev, 'summary'), 'Reverse 130 m/s, Coelho Station 2.4km')
            self.assertEqual(format_hud_telemetry(fwd, 'vitals'), 'Shields 100%, Hull 95%, Heat 38%')
            self.assertEqual(format_hud_telemetry(docked, 'speed', docked=True), 'Speed 0 m/s, Docked')
            sc_dist = format_hud_telemetry(sc, 'distance', supercruise=True)
            self.assertIn('14.0 light seconds', sc_dist)
            self.assertIn('ETA about 7 seconds', sc_dist)
            self.assertIn('SAFE DISENGAGE READY', sc_dist)
            for topic in ('speed', 'distance', 'vitals', 'summary'):
                for snap in (rev, fwd, sc, docked, None):
                    out = format_hud_telemetry(snap, topic, docked=(snap is docked), supercruise=(snap is sc))
                    self.assertFalse(_HANGUL_RE.search(out), f'EN telemetry leaked Hangul: {out!r}')

    def test_orbital_is_level_and_orbital_hud_ko_en_and_landing_feedback_precedence(self):
        lvl = OrbitalHudSnapshot(
            active=True, pitch_deg=0.8, roll_deg=-1.0, heading_deg=0.0,
            altitude_text='24m', gravity_g=1.85,
            landing_guide_shown=True, landing_guide_state=1,
            suitable_terrain=True, landing_locked=True,
            landing_feedback='SUITABLE TERRAIN', validated=True,
        )
        lvl_no_fb = OrbitalHudSnapshot(
            active=True, pitch_deg=0.8, roll_deg=-1.0, heading_deg=90.0,
            altitude_text='24m', gravity_g=0.41,
            landing_guide_shown=True, landing_guide_state=2,
            landing_feedback=None, validated=True,
        )
        inv = OrbitalHudSnapshot(
            active=True, pitch_deg=-12.0, roll_deg=-175.0, heading_deg=270.0,
            altitude_text='200m', gravity_g=0.5, validated=True,
        )
        self.assertTrue(orbital_is_level(lvl))
        self.assertFalse(orbital_is_level(inv))
        self.assertFalse(orbital_is_level(None))

        # Game landing_feedback ALWAYS wins over synthetic state descriptions in BOTH KO and EN.
        with use_language('ko'):
            txt_ko = format_orbital_hud(lvl, body_name='Achenar 3', mass_locked=True, glide_mode=True)
            self.assertIn('완전 수평', txt_ko)
            self.assertIn('SUITABLE TERRAIN', txt_ko)
            self.assertNotIn('착륙 가능 지형 수평 정렬 완료', txt_ko)
            self.assertIn('착륙 불가 기울기 과다', format_orbital_hud(lvl_no_fb))

        with use_language('en'):
            txt_en = format_orbital_hud(lvl, body_name='Achenar 3', mass_locked=True, glide_mode=True)
            self.assertIn('Gliding', txt_en)
            self.assertIn('Gravity 1.85G, high gravity caution', txt_en)
            self.assertIn('Altitude 24m', txt_en)
            self.assertIn('Level', txt_en)
            self.assertIn('Heading 0 degrees north', txt_en)
            self.assertIn('Mass locked', txt_en)
            self.assertIn('SUITABLE TERRAIN', txt_en)
            self.assertFalse(_HANGUL_RE.search(txt_en))

            txt_fb_en = format_orbital_hud(lvl_no_fb)
            self.assertIn('Unsuitable, attitude too steep', txt_fb_en)
            self.assertIn('Heading 90 degrees east', txt_fb_en)
            self.assertFalse(_HANGUL_RE.search(txt_fb_en))

            txt_inv_en = format_orbital_hud(inv)
            self.assertIn('Nose 12 degrees below horizon', txt_inv_en)
            self.assertIn('Inverted, roll right 175 degrees', txt_inv_en)
            self.assertIn('Heading 270 degrees west', txt_inv_en)
            self.assertFalse(_HANGUL_RE.search(txt_inv_en))

            self.assertEqual(format_pitch_korean(0.0), 'Nose level')
            self.assertEqual(format_roll_korean(0.0), 'Roll level')
            self.assertEqual(format_heading_korean(180.0), 'Heading 180 degrees south')
            self.assertIn('not active', format_orbital_hud(OrbitalHudSnapshot(active=False)))

    def test_compass_direction_en_and_verbatim_scoop_warning(self):
        behind_level = CompassSnapshot(
            active=True, in_front=False, prev_dir=3,
            azimuth_deg=150.0, elevation_deg=0.0, off_axis_deg=150.0, validated=True,
        )
        behind_up = CompassSnapshot(
            active=True, in_front=False, prev_dir=3,
            azimuth_deg=-140.0, elevation_deg=25.0, off_axis_deg=142.0, validated=True,
        )
        scoop = CompassSnapshot(
            active=True, in_front=True, prev_dir=1,
            azimuth_deg=10.0, elevation_deg=-5.0, off_axis_deg=11.0,
            source='cargo_scoop', scoop_in_range=False, scoop_warning='ALIGN SHIP',
            target_name='Gold', target_distance='150m', validated=True,
        )
        with use_language('en'):
            out_bl = format_compass_direction(behind_level, destination_name='Dromi')
            self.assertEqual(out_bl, 'Dromi, behind 150 degrees, right')
            self.assertNotIn('level', out_bl)
            out_bu = format_compass_direction(behind_up)
            self.assertEqual(out_bu, 'behind 142 degrees, left, up 25 degrees')
            out_sc = format_compass_direction(scoop)
            self.assertIn('Cargo scoop, Gold, distance 150m', out_sc)
            self.assertIn('right 5 degrees, down 3 degrees, outside capture zone, ALIGN SHIP', out_sc)
            self.assertFalse(_HANGUL_RE.search(out_sc))
        with use_language('ko'):
            out_sc_ko = format_compass_direction(scoop)
            self.assertTrue(out_sc_ko.endswith('ALIGN SHIP'))

    def test_outfitting_compatibility_never_suppresses_real_cost_desc_and_is_bilingual(self):
        with use_language('ko'):
            tags_real = _format_outfitting_compatibility(
                '2A', slot_size=2, cost_text='160,000 Cr', credits_text='65,000 Cr',
                cost_desc='Insufficient credits',
            )
            self.assertEqual(tags_real, ('장착 가능 (슬롯 2)', 'Insufficient credits'))
            tags_synth = _format_outfitting_compatibility(
                '2A', slot_size=2, cost_text='160,000 Cr', credits_text='65,000 Cr',
                cost_desc='Cost',
            )
            self.assertEqual(tags_synth, ('장착 가능 (슬롯 2)', '크레딧 부족'))

        with use_language('en'):
            tags_en_real = _format_outfitting_compatibility(
                '3D', slot_size=2, cost_text='160,000 Cr', credits_text='65,000 Cr',
                cost_desc='Insufficient credits',
            )
            self.assertEqual(tags_en_real, ('Too large (exceeds slot 2)', 'Insufficient credits'))
            tags_en_synth = _format_outfitting_compatibility(
                '1C', slot_size=2, cost_text='160,000 Cr', credits_text='65,000 Cr',
                cost_desc='Cost',
            )
            self.assertEqual(tags_en_synth, ('Fits (undersized, slot 2)', 'Insufficient credits'))
            for tag in tags_en_real + tags_en_synth:
                self.assertFalse(_HANGUL_RE.search(tag))

    def test_format_ui_focus_and_map_route_summary_en_parity(self):
        snap = UIFocusSnapshot(
            screen_kind='options', root_class='OptionScreen2App', screen_label='Options',
            section_name=None, section_label=None, popup_label=None,
            control_name='btn', control_class='Button',
            texts=('Pitch Up',), description='Adjust ship pitch.',
            focused_index=1, enabled=False, toggled=True, expanded=False,
        )
        with use_language('en'):
            out = format_ui_focus(snap)
            self.assertEqual(
                out,
                'Options, Pitch Up, collapsed, selected, unavailable, item 2, Description: Adjust ship pitch.',
            )
            self.assertFalse(_HANGUL_RE.search(out))

        # Map selection fallback excludes Current system structurally in EN too!
        nodes = {
            0x10: _n(0x10, None),
            0x11: _n(0x11, 'rightHandPanel'),
            0x14: _n(0x14, None),
            0x15: _n(0x15, 'title', kind='text'),
            0x1A: _n(0x1A, 'overlayRouteTracker'),
            0x1B: _n(0x1B, 'locationLbl', kind='text'),
            0x1C: _n(0x1C, 'destination', kind='text'),
        }
        objs = {
            0x10: _o(0x10, 'components::Content'),
            0x11: _o(0x11, 'components::RightHandPanel'),
            0x14: _o(0x14, 'components.rightHandPanels::GMSystemSummaryComponentRHS'),
            0x1A: _o(0x1A, 'components::NewRouteTracker'),
        }
        refs = {
            (objs[0x10]['as3'], 'rightHandPanel'): objs[0x11],
            (objs[0x11]['as3'], '_currentDisplayedPanel'): objs[0x14],
            (objs[0x10]['as3'], 'overlayRouteTracker'): objs[0x1A],
        }
        g = _FakeGraph(
            nodes, objs,
            {0x10: [nodes[0x11], nodes[0x1A]], 0x11: [nodes[0x14]], 0x14: [nodes[0x15]], 0x1A: [nodes[0x1B], nodes[0x1C]]},
            {0x15: 'Dromi', 0x1B: 'Matet', 0x1C: 'Sol'},
            refs_map=refs,
        )
        with use_language('en'):
            full_route = _read_map_route_summary(g, objs[0x10], None)
            self.assertEqual(full_route, ('Current system Matet', 'Route destination Sol'))
            fb = _read_map_selection_fallback(g, nodes[0x10], None, is_system_map=False)
            self.assertIsNotNone(fb)
            self.assertEqual(fb[1], 'Right panel')
            self.assertIn('Route destination Sol', fb[2])
            self.assertFalse(any('Current system' in s for s in fb[2]))
            for tok in fb[2]:
                self.assertFalse(_HANGUL_RE.search(tok))

    def test_ship_services_status_ignores_unfocused_header_without_english_literal(self):
        nodes = {
            0x10: _n(0x10, 'statusPanel'),
            0x11: _n(0x11, 'buttonNameLabel'),
            0x12: _n(0x12, '', kind='text'),
            0x13: _n(0x13, 'notificationContainer', visible=False),
            0x14: _n(0x14, 'notificationLabel'),
            0x15: _n(0x15, '', kind='text'),
        }
        objs = {
            0x10: _o(0x10, 'components::StatusPanel'),
            0x11: _o(0x11, 'core.components::Label'),
            0x13: _o(0x13, 'core.components::HBox', visible=False),
            0x14: _o(0x14, 'core.components::Label'),
            0x30: _o(0x30, 'stationservices.components.ItemRenderers::DSStationButton'),
        }

        class _CatalogGraph(_FakeGraph):
            def ensure_catalog(self, traits, as3):
                return {'containers': [{'slots': [{'name': '_currentMaintenanceChildFocused', 'storage': 'reference_wrapper', 'offset_or_index': 0x20}]}]}

        # 1. _currentMaintenanceChildFocused is None -> ignores default header in ANY language ('SCHIFFSDIENSTE')!
        g_unfocused = _CatalogGraph(
            nodes, objs, {0x11: [nodes[0x12]], 0x14: [nodes[0x15]]},
            {0x12: 'SCHIFFSDIENSTE', 0x15: 'Unavailable'},
            refs_map={(objs[0x10]['as3'], 'buttonNameLabel'): objs[0x11]},
        )
        self.assertEqual(_peek_ship_services_status(g_unfocused, ((nodes[0x10], 'components::StatusPanel'),)), (None, None))

        # 2. _currentMaintenanceChildFocused set -> returns live localized label, respects hidden notificationContainer.
        g_focused = _CatalogGraph(
            nodes, objs, {0x11: [nodes[0x12]], 0x14: [nodes[0x15]]},
            {0x12: 'Ausstattung', 0x15: 'Nicht verfügbar'},
            refs_map={
                (objs[0x10]['as3'], '_currentMaintenanceChildFocused'): objs[0x30],
                (objs[0x10]['as3'], 'buttonNameLabel'): objs[0x11],
                (objs[0x10]['as3'], 'notificationContainer'): objs[0x13],
                (objs[0x10]['as3'], 'notificationLabel'): objs[0x14],
            },
        )
        self.assertEqual(_peek_ship_services_status(g_focused, ((nodes[0x10], 'components::StatusPanel'),)), ('Ausstattung', None))


class Part2OriginalGameStringsTests(unittest.TestCase):
    def test_ship_computer_snapshot_reads_oxygen_depleted_label(self):
        snap_default = ShipComputerSnapshot()
        self.assertIsNone(snap_default.life_support_label)
        self.assertIn('life_support_label', snap_default.to_record())

        class _FakeSession:
            game = {'pid': 1234, 'creation': 133000000000000000, 'path': str(Path(__file__).resolve())}
            build_id = BUILD_ID
            module_base = 0x1000
            def begin(self, *a, **k): pass

        refs = {
            (1, 'content'): {'as3': 2, 'own_visible': True},
            (2, 'lifeSupportAlarm'): {'as3': 3, 'own_visible': True, 'display': 0x30},
        }
        texts = {
            (3, 'oxygenDepletedLabel'): 'OXYGEN DEPLETED IN',
        }
        ls_nodes = {
            0x30: _n(0x30, 'lifeSupportAlarm'),
            0x31: _n(0x31, 'timeAlert', kind='text'),
        }
        fake_graph = Mock()
        fake_graph.nodes = ls_nodes
        fake_graph.menu = _FakeMenu({0x30: [ls_nodes[0x31]]}, {0x31: '04:32'})
        fake_graph.from_display.return_value = {'as3': 1}
        with patch('native.hubs.scaleform.hud.ship_computer.read_ui_scheduler_components', return_value={'components': [0]}), \
             patch('native.hubs.scaleform.hud.ship_computer._read_registered_resources_fast', return_value={'settled': True, 'manager': '0x10', 'resources': [{'resource': '0x100', 'node': '0x200'}]}), \
             patch('native.hubs.scaleform.hud.ship_computer._read_resource_chain_fast', return_value={'root': '0x300', 'root_owner_slot': '0x301'}), \
             patch('native.hubs.scaleform.hud.ship_computer.DiscoveryPacket', return_value=fake_graph), \
             patch('native.hubs.scaleform.hud.ship_computer._cached_class_name', return_value='CockpitInfoPanelApp'), \
             patch('native.hubs.scaleform.hud.ship_computer._read_reference_fast', side_effect=lambda _g, obj, fld, _c: refs.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.ship_computer._read_field_fast', return_value=None), \
             patch('native.hubs.scaleform.hud.ship_computer._read_text_ref', side_effect=lambda _g, obj, fld, _c: texts.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.hud.ship_computer._finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True}):
            res = read_ship_computer_hud(_FakeSession(), game=_FakeSession.game)

        self.assertIsNotNone(res)
        self.assertTrue(res.life_support_visible)
        self.assertEqual(res.life_support_label, 'OXYGEN DEPLETED IN')
        self.assertEqual(res.life_support_time, '04:32')
        self.assertEqual(res.to_record()['life_support_label'], 'OXYGEN DEPLETED IN')

    def test_role_panel_screen_title_wins_over_icon_class_labels(self):
        nodes = {
            0x40: _n(0x40, 'tabbedContentPanel'),
            0x41: _n(0x41, 'tabBar'),
            0x42: _n(0x42, None),
            0x43: _n(0x43, None),
            0x44: _n(0x44, 'screenTitleLabel'),
            0x45: _n(0x45, 'tf', kind='text'),
        }
        objs = {
            0x40: _o(0x40, 'components::TabbedContentPanel', values={'_isFocused': False, '_isChildFocused': True}),
            0x41: _o(0x41, 'core.components::VBox', values={'_isFocused': False, '_isChildFocused': True}),
            0x42: _o(0x42, 'components::VerticalTab', values={'_isFocused': True, '_enabled': True}),
            0x43: _o(0x43, 'assets.RP_Icons::RP_Fighter'),
        }
        g = _FakeGraph(
            nodes, objs,
            {0x40: [nodes[0x41], nodes[0x44]], 0x41: [nodes[0x42]], 0x42: [nodes[0x43]], 0x44: [nodes[0x45]]},
            {0x45: 'FIGHTER BAY'},
        )
        with use_language('ko'):
            hit = _walk_focus_tree(g, nodes[0x40], root_class='RolePanel3App')
            self.assertIsNotNone(hit)
            self.assertEqual(hit['texts'], ('FIGHTER BAY',))

    def test_hud_popup_reads_real_title_text_directly_without_suppression(self):
        nodes = {
            0x10: _n(0x10, 'popup'),
            0x11: _n(0x11, 'title', kind='text'),
            0x20: _n(0x20, None),
            0x30: _n(0x30, None),
            0x31: _n(0x31, 'label', kind='text'),
            0x32: _n(0x32, 'check'),
        }
        ih_obj = {'as3': 0x900, 'traits': 9, 'owner_slot': 0x9, 'class': 'deprecated.core.focus::ListLinearFocusInputHandler', 'values': {}}
        objs = {
            0x10: _o(0x10, 'deprecated.elite.components::HUDPopup'),
            0x20: _o(0x20, 'deprecated.core.components::List', values={'_isFocused': False}),
            0x30: _o(0x30, 'deprecated.elite.components::HUDPopupRadioButton'),
        }
        g = _FakeGraph(
            nodes, objs,
            {0x10: [nodes[0x11], nodes[0x20]], 0x20: [nodes[0x30]], 0x30: [nodes[0x31], nodes[0x32]]},
            {0x11: 'SET FILTERS', 0x31: 'Stars'},
            refs_map={(objs[0x10]['as3'], 'inputHandler'): ih_obj, (0x900, '_focusedItem'): objs[0x30]},
        )
        with use_language('ko'):
            hit_ko = _walk_focus_tree(g, nodes[0x10], root_class='CockpitExternalPanelApp')
            self.assertEqual(hit_ko['popup_label'], 'SET FILTERS')
            self.assertEqual(hit_ko['texts'], ('Stars', '선택됨'))
        with use_language('en'):
            hit_en = _walk_focus_tree(g, nodes[0x10], root_class='CockpitExternalPanelApp')
            self.assertEqual(hit_en['popup_label'], 'SET FILTERS')
            self.assertEqual(hit_en['texts'], ('Stars', 'checked'))

    def test_navigation_details_popup_reads_facts_and_description_once(self):
        nodes = {
            0x10: _n(0x10, 'instance1092'), 0x11: _n(0x11, None, kind='text'), 0x12: _n(0x12, None, kind='text'),
            0x20: _n(0x20, None), 0x21: _n(0x21, 'labelField', kind='text'), 0x22: _n(0x22, 'valueField', kind='text'),
            0x30: _n(0x30, None), 0x31: _n(0x31, 'labelField', kind='text'), 0x32: _n(0x32, 'valueField', kind='text'),
            0x40: _n(0x40, None), 0x41: _n(0x41, None), 0x42: _n(0x42, 'buttonsLabel'), 0x43: _n(0x43, None, kind='text'),
            0x50: _n(0x50, 'backButton'), 0x51: _n(0x51, 'labelField', kind='text'),
        }
        objs = {
            0x10: _o(0x10, 'popups::InfoPopup', values={'_isFocused': False, '_isChildFocused': True}),
            0x20: _o(0x20, 'components::LocationPanelStat'), 0x30: _o(0x30, 'components::LocationPanelStat'),
            0x40: _o(0x40, 'components::IconOnlyButton', values={'_isFocused': True, '_enabled': True}),
            0x41: _o(0x41, 'components::IconOnlyButton', values={'_isFocused': False, '_enabled': True}),
            0x50: _o(0x50, 'components::Button', values={'_isFocused': False, '_enabled': True}),
        }
        g = _FakeGraph(
            nodes, objs,
            {0x10: [nodes[i] for i in (0x11, 0x12, 0x20, 0x30, 0x40, 0x41, 0x42, 0x50)], 0x20: [nodes[0x21], nodes[0x22]],
             0x30: [nodes[0x31], nodes[0x32]], 0x40: [], 0x41: [], 0x42: [nodes[0x43]], 0x50: [nodes[0x51]]},
            {0x11: 'Orna', 0x12: 'Class T dwarfs are brown dwarfs.', 0x21: 'Star Class', 0x22: 'T (brown dwarf) star',
             0x31: 'Can Fuel Scoop', 0x32: 'No', 0x43: 'Lock destination', 0x51: 'Back'},
        )
        from native.hubs.scaleform.screens.location_details import _peek_location_details
        ancestors = ((nodes[0x10], 'popups::InfoPopup'),)
        details = _peek_location_details(g, ancestors, ('Lock destination',), None, None)
        self.assertEqual(
            details, 'Can Fuel Scoop: No. Star Class: T (brown dwarf) star. Class T dwarfs are brown dwarfs.',
        )
        self.assertEqual(_peek_location_details(g, ancestors, ('Lock destination',), 'Kept', None), 'Kept')
        # The whole path, where the button caption comes from its sibling label.
        hit = _walk_focus_tree(g, nodes[0x10], root_class='CockpitExternalPanelApp')
        self.assertEqual((hit['popup_label'], hit['texts'], hit['description']), ('Details', ('Lock destination',), details))
        # A caption that lags behind the focus must not change the description.
        self.assertEqual(_peek_location_details(g, ancestors, ('System map',), None, None), details)
        self.assertIsNone(_peek_location_details(g, (), ('Lock destination',), None, None))

        def snap(button, desc=details):
            return UIFocusSnapshot(
                screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp', screen_label='External Panel',
                section_name=None, section_label=None, popup_label='Details', control_name=None,
                control_class='components::IconOnlyButton', texts=(button,), description=desc, enabled=True,
            )

        for lang in ('en', 'ko'):
            with self.subTest(lang=lang), use_language(lang):
                self.assertIn('Can Fuel Scoop: No', format_ui_focus(snap('Lock destination')))
                # Moving to the next button must not repeat the whole pop-up.
                moved = format_ui_focus(snap('System map'), prev_obs=snap('Lock destination'))
                self.assertIn('System map', moved)
                self.assertNotIn('Can Fuel Scoop', moved)
                self.assertIn('Can Fuel Scoop: No', format_ui_focus(snap('System map'), prev_obs=snap('System map'), full=True))

    def test_navigation_details_text_area_reads_each_fact_once(self):
        nodes = {
            0x10: _n(0x10, 'instance1'), 0x11: _n(0x11, None, kind='text'), 0x20: _n(0x20, None),
            0x21: _n(0x21, None, kind='text'),
            0x30: _n(0x30, None), 0x31: _n(0x31, 'labelField', kind='text'), 0x32: _n(0x32, 'valueField', kind='text'),
            0x40: _n(0x40, None), 0x42: _n(0x42, 'buttonsLabel'), 0x43: _n(0x43, None, kind='text'),
        }
        objs = {
            0x10: _o(0x10, 'popups::InfoPopup', values={'_isFocused': False, '_isChildFocused': True}),
            0x20: _o(0x20, 'core.components::ScrollPane', values={'_isFocused': True, '_enabled': True}),
            0x30: _o(0x30, 'components::LocationPanelStat'),
            0x40: _o(0x40, 'components::IconOnlyButton', values={'_isFocused': False, '_enabled': True}),
        }
        g = _FakeGraph(
            nodes, objs,
            {0x10: [nodes[i] for i in (0x11, 0x20, 0x40, 0x42)], 0x20: [nodes[0x21], nodes[0x30]],
             0x30: [nodes[0x31], nodes[0x32]], 0x40: [], 0x42: [nodes[0x43]]},
            {0x11: 'Dromi', 0x21: 'A nearby star system.', 0x31: 'Economy', 0x32: 'High Tech', 0x43: 'Lock destination'},
        )

        def snap(hit):
            fields = {k: hit[k] for k in ('section_name', 'section_label', 'popup_label', 'control_name',
                                          'control_class', 'texts', 'description', 'enabled')}
            return UIFocusSnapshot(screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp',
                                   screen_label='External Panel', **fields)

        details = 'Economy: High Tech. A nearby star system.'
        for lang, area in (('en', 'Text area'), ('ko', '텍스트 영역')):
            with self.subTest(lang=lang), use_language(lang):
                objs[0x20]['values']['_isFocused'], objs[0x40]['values']['_isFocused'] = True, False
                pane = snap(_walk_focus_tree(g, nodes[0x10], root_class='CockpitExternalPanelApp'))
                self.assertEqual((pane.texts, pane.description), ((area,), details))
                objs[0x20]['values']['_isFocused'], objs[0x40]['values']['_isFocused'] = False, True
                button = snap(_walk_focus_tree(g, nodes[0x10], root_class='CockpitExternalPanelApp'))
                self.assertEqual((button.texts, button.description), (('Lock destination',), details))
                spoken = format_ui_focus(pane, prev_obs=button)
                self.assertTrue(spoken.startswith(area))
                self.assertEqual((spoken.count('High Tech'), spoken.count('A nearby star system')), (1, 1))
                # Going back to the buttons must not read it all again.
                self.assertEqual(format_ui_focus(button, prev_obs=pane), 'Lock destination')

    def test_location_panel_sibling_labels_win_over_hardcoded_fallbacks(self):
        nodes = {
            0x10: _n(0x10, 'locationPanel'),
            0x11: _n(0x11, 'filtersLabel', kind='text'),
            0x12: _n(0x12, 'filtersbtn'),
            0x13: _n(0x13, 'galaxymapLabel', kind='text'),
            0x14: _n(0x14, 'galaxyMapbtn'),
        }
        objs = {
            0x10: _o(0x10, 'components.panels::LocationPanelNew', values={'_isFocused': False, '_isChildFocused': True}),
            0x12: _o(0x12, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
            0x14: _o(0x14, 'core.components::Button', values={'_isFocused': False, '_enabled': True}),
        }
        g = _FakeGraph(
            nodes, objs,
            {0x10: [nodes[0x11], nodes[0x12], nodes[0x13], nodes[0x14]], 0x12: [], 0x14: []},
            {0x11: 'SET FILTERS', 0x13: 'GALAXY MAP'},
        )
        with use_language('ko'):
            hit = _walk_focus_tree(g, nodes[0x10], root_class='CockpitExternalPanelApp')
            self.assertEqual(hit['texts'], ('SET FILTERS',))
            objs[0x12]['values']['_isFocused'] = False
            objs[0x14]['values']['_isFocused'] = True
            hit2 = _walk_focus_tree(g, nodes[0x10], root_class='CockpitExternalPanelApp')
            self.assertEqual(hit2['texts'], ('GALAXY MAP',))

    def test_navigation_row_says_selected_and_mission_objective_only_when_flagged(self):
        nodes = {
            0x10: _n(0x10, 'locationPanel'),
            0x20: _n(0x20, None),
            0x21: _n(0x21, 'label', kind='text'),
            0x22: _n(0x22, 'distanceLabel', kind='text'),
        }
        data: dict = {}
        objs = {
            0x10: _o(0x10, 'components.panels::LocationPanelNew', values={'_isFocused': False, '_isChildFocused': True}),
            0x20: _o(0x20, 'components.itemRenderers::LocationRow', values={
                '_isFocused': True, '_enabled': True, '_toggleable': False, '_toggled': False, '_data': data,
            }),
        }
        g = _FakeGraph(
            nodes, objs, {0x10: [nodes[0x20]], 0x20: [nodes[0x21], nodes[0x22]]},
            {0x21: 'Aitkins Hub', 0x22: '932Ls'},
        )
        # 'current' marks where the ship is, not where it is going.
        cases = (
            ({'isTargetLocation': True, 'current': False, 'isMissionObjective': False}, True, False),
            ({'isTargetLocation': False, 'current': True, 'isMissionObjective': False}, None, False),
            ({'isTargetLocation': False, 'current': False, 'isMissionObjective': True}, None, True),
            ({'isTargetLocation': True, 'current': False, 'isMissionObjective': True}, True, True),
            ({}, None, False),
        )
        for lang, word, mission_word in (('en', 'selected', 'mission objective'), ('ko', '선택됨', '임무 목표')):
            for row_data, expected, mission in cases:
                with self.subTest(lang=lang, data=row_data), use_language(lang):
                    data.clear()
                    data.update(row_data)
                    hit = _walk_focus_tree(g, nodes[0x10], root_class='CockpitExternalPanelApp')
                    self.assertIs(hit['toggled'], expected)
                    speech = format_ui_focus(UIFocusSnapshot(
                        screen_kind='cockpit_panel', root_class='CockpitExternalPanelApp',
                        screen_label='External Panel', section_name=hit['section_name'],
                        section_label=hit['section_label'], popup_label=None,
                        control_name=hit['control_name'], control_class=hit['control_class'],
                        texts=hit['texts'], toggled=hit['toggled'], enabled=hit['enabled'],
                    ))
                    self.assertIn('Aitkins Hub', speech)
                    self.assertEqual(word in speech, expected is True)
                    self.assertEqual(mission_word in speech, mission)

    def test_navigation_row_tells_planets_from_moons_by_the_row_above_them(self):
        from native.hubs.scaleform.screens.navigation import _peek_navigation_row

        # (name, type, depth) in list order. Dromi 3 is a star with a body of its own.
        rows = [
            ('Dromi', 1, 0), ('Dromi 1', 2, 1), ('Mawson Dock', 20, 2), ('Dromi 2', 2, 1), ('Dromi 2 a', 28, 2),
            ('Dimery Prospect', 7, 3), ('Dromi 3', 1, 1), ('Dromi 3 a', 28, 2), ('Hidden parent', 28, 4), ('Loose', 2, 0),
        ]
        expected = {
            'Dromi 1': ('planet', '행성'), 'Dromi 2': ('planet', '행성'),
            'Dromi 2 a': ('landable moon', '착륙 가능한 위성'), 'Dromi 3 a': ('landable planet', '착륙 가능한 행성'),
            'Hidden parent': ('landable planet or moon', '착륙 가능한 행성 또는 위성'),
            'Loose': ('planet or moon', '행성 또는 위성'),
        }
        list_node = _n(0x10, 'locationList')
        items = [{'type': kind, 'depth': depth} for _name, kind, depth in rows]
        g = _FakeGraph(
            {0x10: list_node}, {0x10: _o(0x10, 'components::VLocationList', values={'_filteredItems': items})}, {}, {},
        )
        ancestors = ((list_node, 'components::VLocationList'),)
        for lang, pos in (('en', 0), ('ko', 1)):
            for index, (name, _kind, _depth) in enumerate(rows):
                if name not in expected:
                    continue
                with self.subTest(lang=lang, name=name), use_language(lang):
                    texts, _ = _peek_navigation_row(
                        g, {'values': {'_data': items[index]}}, (name, '1Ls'), None, ancestors=ancestors, index=index,
                    )
                    self.assertEqual(texts, (name, expected[name][pos], '1Ls'))

    def test_navigation_list_array_is_read_only_when_its_layout_is_verified(self):
        import struct
        from native.hubs.scaleform.screens import navigation as nav

        base, array, values = 0x140000000, 0x20001000, 0x20002000
        head = bytearray(0x88)
        struct.pack_into('<Q', head, 0, base + nav._AS3_ARRAY_VTABLE_RVA)
        struct.pack_into('<II', head, 0x40, 2, 0xDEAD)  # the upper half is not part of the length
        struct.pack_into('<QQ', head, 0x78, values, 2)
        body = bytearray(64)
        for i in range(2):
            struct.pack_into('<I', body, i * 32, 0x0C)
            struct.pack_into('<Q', body, i * 32 + 16, 0x20003000 + i * 0x100)

        class _IO:
            def read(self, addr, size, _slot, _owner, _span):
                return bytes({array: head, values: body}[addr][:size])

        class _Graph:
            io, base = _IO(), 0x140000000

            def ensure_catalog(self, traits, as3):
                raise AssertionError('not needed')

        item = {'as3': 0x20000000, 'owner_slot': 0x10, 'traits': 1}
        with patch.object(nav, '_read_plain_ref_ptr', return_value=(array, 0x20000040)), \
             patch.object(nav, '_read_dynamic_object_strings', return_value={'type': 1, 'depth': 0}) as read_obj:
            self.assertEqual(nav._list_row_reader(_Graph(), item, 2, None)(1), {'type': 1, 'depth': 0})
            self.assertEqual(read_obj.call_args.kwargs['obj_ref'], (0x20003100, values + 32 + 16))
            self.assertIsNone(nav._list_row_reader(_Graph(), item, 3, None))  # fewer rows than expected
            struct.pack_into('<Q', head, 0x80, 1)
            self.assertIsNone(nav._list_row_reader(_Graph(), item, 2, None))  # fewer values stored than rows
            struct.pack_into('<Q', head, 0x80, 2)
            # A failed or short read gives no answer instead of an error, but a changed packet is still retried.
            good_read = _IO.read
            for bad in (ValueError('watch_read_invalid'), b'', b'\0' * 40):
                for bad_addr in (array, values):
                    def read(io_self, addr, size, *rest, bad=bad, bad_addr=bad_addr):
                        if addr != bad_addr:
                            return good_read(io_self, addr, size, *rest)
                        if isinstance(bad, Exception):
                            raise bad
                        return bad
                    with self.subTest(bad=bad, bad_addr=bad_addr), patch.object(_IO, 'read', read):
                        self.assertIsNone(nav._list_row_reader(_Graph(), item, 2, None))
            with patch.object(_IO, 'read', side_effect=nav.PacketAnchorChanged('moved')):
                self.assertRaises(nav.PacketAnchorChanged, nav._list_row_reader, _Graph(), item, 2, None)
            for bad_ptr in (0x20001004, 0x1000, 1 << 47):
                with patch.object(nav, '_read_plain_ref_ptr', return_value=(bad_ptr, 0x20000040)):
                    self.assertIsNone(nav._list_row_reader(_Graph(), item, 2, None))
            struct.pack_into('<Q', head, 0, base + 0x1000)
            self.assertIsNone(nav._list_row_reader(_Graph(), item, 2, None))  # not an AS3 Array

    def test_navigation_row_names_known_location_types_and_stays_silent_on_others(self):
        from native.hubs.scaleform.screens.navigation import _peek_navigation_row

        g = _FakeGraph({}, {}, {}, {})
        # Name, icon number seen in game, expected English and Korean type (None means silent).
        cases = (
            ('Dromi', 1, 'star', '항성'),
            ('Dromi 2', 2, 'planet or moon', '행성 또는 위성'),
            ('Dromi 3 a', 28, 'landable planet or moon', '착륙 가능한 행성 또는 위성'),
            ('Dimery Prospect', 7, 'outpost', '전초기지'),
            ('Aitkins Hub', 9, 'planetary port', '행성 항구'),
            ('Mawson Dock', 20, 'Coriolis station', '코리올리 스테이션'),
            ('Steel Menhir', 26, 'megaship', '메가쉽'),
            ("Pilots' Memorial", 5, None, None),
            ('Nav Beacon', 21, None, None),
            ('Hollatja', 0, 'star system', '성계'),
            ('Orna', 29, 'star system', '성계'),
            ('Dromi', 48, 'star system', '성계'),
            ('Future place', 999, None, None),
        )
        for lang in ('en', 'ko'):
            for name, kind, en, ko in cases:
                with self.subTest(lang=lang, name=name), use_language(lang):
                    texts, selected = _peek_navigation_row(
                        g, {'values': {'_data': {'type': kind}}}, (name, '932Ls'), None,
                    )
                    label = en if lang == 'en' else ko
                    self.assertEqual(texts, (name, label, '932Ls') if label else (name, '932Ls'))
                    self.assertIsNone(selected)
        with use_language('en'):
            self.assertEqual(
                _peek_navigation_row(g, {'values': {'_data': {'type': 14}}}, ('Rock Asteroid Base', '1Ls'), None)[0],
                ('Rock Asteroid Base', '1Ls'),
            )

    def test_outfitting_slots_screen_group_tooltip_and_group_name_win_over_icon_labels(self):
        nodes = {
            0x10: _n(0x10, 'slotsScreen'),
            0x11: _n(0x11, 'groupMenuItemTooltip'),
            0x12: _n(0x12, 'titleContainer', kind='text'),
            0x13: _n(0x13, 'groupName', kind='text'),
            0x20: _n(0x20, 'groupMenu'),
            0x21: _n(0x21, None),
        }
        objs = {
            0x10: _o(0x10, 'screens::SlotsScreen', values={'_isFocused': False, '_isChildFocused': True}),
            0x11: _o(0x11, 'components::ButtonToolTip'),
            0x20: _o(0x20, 'core.components::VMenu', values={'_isFocused': False, '_isChildFocused': True}),
            0x21: _o(0x21, 'itemRenderers::ItemSlotGroupButton', values={
                '_isFocused': True, '_enabled': True, '_icon': 'assets.HardpointsIcon',
            }),
        }
        g = _FakeGraph(
            nodes, objs,
            {0x10: [nodes[0x11], nodes[0x13], nodes[0x20]], 0x11: [nodes[0x12]], 0x20: [nodes[0x21]], 0x21: []},
            {0x12: 'HARDPOINTS', 0x13: 'OPTIONAL INTERNAL'},
        )
        with use_language('ko'):
            hit = _walk_focus_tree(g, nodes[0x10], root_class='Outfitting3App')
            self.assertEqual(hit['texts'], ('HARDPOINTS',))
            # When tooltip is hidden, groupName still wins over ICON_CLASS_LABELS
            nodes[0x11]['own_visible'] = False
            objs[0x11]['own_visible'] = False
            hit2 = _walk_focus_tree(g, nodes[0x10], root_class='Outfitting3App')
            self.assertEqual(hit2['texts'], ('OPTIONAL INTERNAL',))

    def test_internal_subpanel_active_viewstack_title_and_active_panel_tab_win(self):
        nodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'tabBar'),
            0x03: _n(0x03, None),
            0x04: _n(0x04, 'label', kind='text'),
            0x10: _n(0x10, 'shipPanel'),
            0x20: _n(0x20, 'subpanelSelection'),
            0x21: _n(0x21, None),
            0x22: _n(0x22, None),
            0x30: _n(0x30, 'viewStack'),
            0x31: _n(0x31, 'functionsPanel'),
            0x32: _n(0x32, 'titleField', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'components::Content', values={'_isFocused': False, '_isChildFocused': True}),
            0x02: _o(0x02, 'core.components::TabBar', values={'_isFocused': False, '_isChildFocused': False}),
            0x03: _o(0x03, 'deprecated.elite.components::PanelTab', values={'_highlighted': True}),
            0x10: _o(0x10, 'components.panels::ShipPanel', values={'_isFocused': False, '_isChildFocused': True}),
            0x20: _o(0x20, 'core.components::VBox', values={'_isFocused': False, '_isChildFocused': True}),
            0x21: _o(0x21, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
            0x22: _o(0x22, 'FunctionsIcon'),
            0x30: _o(0x30, 'core.components::ViewStack', values={'_isFocused': False, '_isChildFocused': False}),
            0x31: _o(0x31, 'components.panels::OptionsPanel'),
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [nodes[0x02], nodes[0x10]],
                0x02: [nodes[0x03]],
                0x03: [nodes[0x04]],
                0x10: [nodes[0x20], nodes[0x30]],
                0x20: [nodes[0x21]],
                0x21: [nodes[0x22]],
                0x30: [nodes[0x31]],
                0x31: [nodes[0x32]],
            },
            {0x04: 'SHIP', 0x32: 'SHIP FUNCTIONS'},
        )
        with use_language('ko'):
            hit = _walk_focus_tree(g, nodes[0x01], root_class='CockpitInternalPanelApp')
            self.assertIsNotNone(hit)
            self.assertEqual(hit['section_label'], 'SHIP')
            self.assertEqual(hit['texts'], ('SHIP FUNCTIONS',))


class Part3Stage2RootsAndExtractorsTests(unittest.TestCase):
    def test_all_6_new_roots_registered_orrery_codex_and_chat_window2_gating(self):
        for cls, expected_prio, expected_kind in (
            ('LiveryApp', 2, 'station_service'),
            ('CodexApp', 2, 'codex'),
            ('Squadrons2App', 2, 'overlay_panel'),
            ('CommanderLogApp', 2, 'overlay_panel'),
            ('SessionReportApp', 2, 'dialog_overlay'),
            ('ChatWindow2App', 3, 'chat_overlay'),
        ):
            self.assertIn(cls, ROOT_PRIORITY)
            self.assertEqual(ROOT_PRIORITY[cls][:2], (expected_prio, expected_kind))

        self.assertEqual(GUI_FOCUS_TO_ROOT[8][0], 'MapUIApp')
        self.assertEqual(GUI_FOCUS_TO_ROOT[11][0], 'CodexApp')

        # Test _select_active_root for GuiFocus=8 (MapUIApp), GuiFocus=11 (CodexApp),
        # and ChatWindow2App collapsed vs expanded gating!
        res_info = {
            0x1000: ('MainMenuApp', True, False),
            0x2000: ('ChatWindow2App', True, False),
            0x3000: ('MapUIApp', True, False),
            0x4000: ('CodexApp', True, False),
        }
        chat_state = {'expanded': False, 'in_focus': False}

        def _fake_registry(*args, **kwargs):
            return {'components': [{'manager': '0x5000', 'manager_owner_slot': '0x5010', 'component': '0x5100'}]}

        def _fake_resources(io, base, comp):
            return {
                'manager': '0x5000', 'settled': True,
                'resources': [
                    {'resource': hex(r), 'node': hex(0x6000 + i * 0x20), 'target_mask_set': True}
                    for i, r in enumerate(res_info)
                ],
            }

        def _fake_chain(io, base, res, slot, mgr):
            return {'root': hex(res + 0x100), 'root_owner_slot': hex(res + 0x110)}

        class _FakeDP:
            def __init__(self, io, base):
                self.nodes = {}
            def from_display(self, root_addr, slot):
                res = root_addr - 0x100
                cls, is_open, is_closing = res_info[res]
                return {'as3': res + 0x200, 'traits': res, 'owner_slot': slot, 'display': root_addr,
                        'class': cls, 'values': {'isOpen': is_open, 'isClosing': is_closing}}
            def class_name(self, item):
                return item['class']
            def value(self, item, name, kind):
                if name in item.get('values', {}):
                    return item['values'][name]
                return None
            def reference(self, item, name, *, text=False):
                if item.get('class') == 'ChatWindow2App' and name == '_content':
                    return {'as3': 0x9001, 'traits': 91, 'owner_slot': 1, 'display': 0x91, 'own_visible': True,
                            'class': 'components::Content', 'values': {'_isChildFocused': False}}
                if item.get('as3') == 0x9001 and name == 'textChatPanel':
                    return {'as3': 0x9002, 'traits': 92, 'owner_slot': 2, 'display': 0x92, 'own_visible': True,
                            'class': 'components::TextChatPanel',
                            'values': {'_isExpanded': chat_state['expanded'], '_inFocus': chat_state['in_focus']}}
                raise ValueError('no_ref')

        io = SimpleNamespace(read=None, module_read=None, phase='discovery')
        with patch('native.hubs.scaleform.root_select.read_ui_scheduler_components', side_effect=_fake_registry), \
             patch('native.hubs.scaleform.root_select._read_registered_resources_fast', side_effect=_fake_resources), \
             patch('native.hubs.scaleform.root_select._read_resource_chain_fast', side_effect=_fake_chain), \
             patch('native.hubs.scaleform.root_select.DiscoveryPacket', _FakeDP):
            # 1. Collapsed ChatWindow2App does NOT beat MainMenuApp (and returns None when MainMenuApp closed).
            res_info[0x3000] = ('MapUIApp', False, False)
            res_info[0x4000] = ('CodexApp', False, False)
            chosen_mm = _select_active_root(io, 0x140000000, gui_focus=0, cache=None)
            self.assertEqual(chosen_mm[1], 'MainMenuApp')

            res_info[0x1000] = ('MainMenuApp', False, False)
            self.assertIsNone(_select_active_root(io, 0x140000000, gui_focus=0, cache=None))

            # 2. Expanded ChatWindow2App IS selected when active!
            chat_state['expanded'] = True
            chosen_chat = _select_active_root(io, 0x140000000, gui_focus=0, cache=None)
            self.assertIsNotNone(chosen_chat)
            self.assertEqual(chosen_chat[1], 'ChatWindow2App')

            # 3. GuiFocus=8 selects MapUIApp (Orrery), GuiFocus=11 selects CodexApp!
            chat_state['expanded'] = False
            res_info[0x3000] = ('MapUIApp', True, False)
            res_info[0x4000] = ('CodexApp', True, False)
            chosen_orrery = _select_active_root(io, 0x140000000, gui_focus=8, cache=None)
            self.assertEqual(chosen_orrery[1], 'MapUIApp')
            chosen_codex = _select_active_root(io, 0x140000000, gui_focus=11, cache=None)
            self.assertEqual(chosen_codex[1], 'CodexApp')

    def test_livery_app_extractors_browse_confirm_purchase_change_name_filters(self):
        # 1. BrowseItemsScreen ItemButton -> sibling Content.itemInfoPanel
        nodes = {
            0x01: _n(0x01, 'content'),
            0x10: _n(0x10, 'browseItemsScreen'),
            0x11: _n(0x11, None),
            0x20: _n(0x20, 'itemInfoPanel'),
            0x21: _n(0x21, 'nameLabel', kind='text'),
            0x22: _n(0x22, 'price'),
            0x23: _n(0x23, 'priceLabelField', kind='text'),
            0x24: _n(0x24, 'onSaleTag', kind='text'),
            0x25: _n(0x25, 'descriptionText', kind='text'),
            0x26: _n(0x26, 'odysseyContentContainer', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'components.panels::BrowseItemsScreen', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'components.itemRenderers::ItemButton', values={'_isFocused': True, '_enabled': True}),
            0x20: _o(0x20, 'purchasing.components::InfoDisplayComponent'),
            0x22: _o(0x22, 'purchasing.components::AbstractPriceComponent'),
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [nodes[0x10], nodes[0x20]],
                0x10: [nodes[0x11]],
                0x11: [],
                0x20: [nodes[0x21], nodes[0x22], nodes[0x24], nodes[0x25], nodes[0x26]],
                0x22: [nodes[0x23]],
            },
            {
                0x21: 'Midnight Black',
                0x23: '3,250 ARX',
                0x24: '20% OFF',
                0x25: 'Stealth matte finish for Sidewinder.',
                0x26: 'Requires Odyssey',
            },
        )
        hit = _walk_focus_tree(g, nodes[0x01], root_class='LiveryApp')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Midnight Black', '3,250 ARX', '20% OFF', 'Requires Odyssey'))
        self.assertIn('Stealth matte finish', hit['description'])

        # 2. ConfirmPurchasePopup (ARX safety!)
        cnodes = {
            0x01: _n(0x01, 'confirmPurchasePopup'),
            0x02: _n(0x02, 'itemNameLbl', kind='text'),
            0x03: _n(0x03, 'itemCostTitle', kind='text'),
            0x04: _n(0x04, 'itemCost', kind='text'),
            0x05: _n(0x05, 'walletTitle', kind='text'),
            0x06: _n(0x06, 'wallet', kind='text'),
            0x07: _n(0x07, 'noCompatibleItemLabel', kind='text'),
            0x10: _n(0x10, 'buyItemButton'),
            0x11: _n(0x11, 'labelField', kind='text'),
        }
        cobjs = {
            0x01: _o(0x01, 'components.popups::ConfirmPurchasePopup', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        cg = _FakeGraph(
            cnodes, cobjs,
            {0x01: [cnodes[i] for i in (2, 3, 4, 5, 6, 7, 0x10)], 0x10: [cnodes[0x11]]},
            {
                0x02: 'Midnight Black', 0x03: 'Cost', 0x04: '3,250 ARX',
                0x05: 'Balance', 0x06: '5,000 ARX',
                0x07: 'You do not own a compatible ship', 0x11: 'Buy Now',
            },
        )
        chit = _walk_focus_tree(cg, cnodes[0x01], root_class='LiveryApp')
        self.assertEqual(chit['texts'], ('Buy Now',))
        self.assertIn('Midnight Black', chit['description'])
        self.assertIn('3,250 ARX', chit['description'])
        self.assertIn('5,000 ARX', chit['description'])
        self.assertIn('compatible ship', chit['description'])

        # 3. ChangeNamePopup
        nnodes = {
            0x01: _n(0x01, 'changeNamePopup'),
            0x02: _n(0x02, 'header', kind='text'),
            0x03: _n(0x03, 'nameLabel', kind='text'),
            0x04: _n(0x04, 'shipNameInput'),
            0x05: _n(0x05, 'tf', kind='text'),
        }
        nobjs = {
            0x01: _o(0x01, 'components.popups::ChangeNamePopup', values={'_isChildFocused': True}),
            0x04: _o(0x04, 'core.components::InputField', values={'_isFocused': True}),
        }
        ng = _FakeGraph(nnodes, nobjs, {0x01: [nnodes[2], nnodes[3], nnodes[4]], 0x04: [nnodes[5]]},
                        {0x02: 'Rename Ship', 0x03: 'Ship Name', 0x05: 'Sidewinder'})
        nhit = _walk_focus_tree(ng, nnodes[0x01], root_class='LiveryApp')
        self.assertEqual(nhit['texts'], ('Ship Name', 'Sidewinder'))
        self.assertIn('Rename Ship', nhit['description'])

    def test_codex_app_breadcrumbs_regions_stats_articles_and_collection_popup(self):
        # 1. GalacticRegionsScreen + breadCrumbs + AbstractGalacticRegion
        nodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'breadCrumbs'),
            0x03: _n(0x03, 'b1', kind='text'),
            0x04: _n(0x04, 'b2', kind='text'),
            0x10: _n(0x10, 'galacticRegionsScreen'),
            0x11: _n(0x11, 'regionLabel', kind='text'),
            0x12: _n(0x12, 'regionStat', kind='text'),
            0x13: _n(0x13, 'regionDesc', kind='text'),
            0x14: _n(0x14, 'regionMap'),
            0x15: _n(0x15, 'r1'),
        }
        objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'screens::GalacticRegionsScreen', values={'_isChildFocused': True}),
            0x14: _o(0x14, 'components::GalacticRegionsContainer', values={'_isChildFocused': True}),
            0x15: _o(0x15, 'components::AbstractGalacticRegion', values={'_isFocused': True}),
        }
        g = _FakeGraph(
            nodes, objs,
            {0x01: [nodes[0x02], nodes[0x10]], 0x02: [nodes[0x03], nodes[0x04]],
             0x10: [nodes[0x11], nodes[0x12], nodes[0x13], nodes[0x14]], 0x14: [nodes[0x15]], 0x15: []},
            {0x03: 'Codex', 0x04: 'Discoveries', 0x11: 'Inner Orion Spur',
             0x12: '142 / 350', 0x13: 'Home region of humanity.'},
        )
        hit = _walk_focus_tree(g, nodes[0x01], root_class='CodexApp')
        self.assertEqual(hit['section_label'], 'Codex > Discoveries')
        self.assertEqual(hit['texts'], ('Inner Orion Spur', '142 / 350'))
        self.assertIn('Home region of humanity.', hit['description'])

        # 2. StatisticsGrid tabular pairing
        snodes = {
            0x10: _n(0x10, None),
            0x11: _n(0x11, None),
            0x12: _n(0x12, 'label', kind='text'),
            0x13: _n(0x13, 'value', kind='text'),
            0x20: _n(0x20, None),
            0x21: _n(0x21, 'label', kind='text'),
            0x22: _n(0x22, 'value', kind='text'),
        }
        sobjs = {0x10: _o(0x10, 'components.itemRenderers::StatisticsGrid', values={'_isFocused': True})}
        sg = _FakeGraph(
            snodes, sobjs,
            {0x10: [snodes[0x11], snodes[0x20]], 0x11: [snodes[0x12], snodes[0x13]], 0x20: [snodes[0x21], snodes[0x22]]},
            {0x12: 'Systems Visited', 0x13: '42', 0x21: 'Total Hyperspace Distance', 0x22: '1,234 Ly'},
        )
        shit = _walk_focus_tree(sg, snodes[0x10], root_class='CodexApp')
        self.assertEqual(shit['texts'], ('Systems Visited: 42', 'Total Hyperspace Distance: 1,234 Ly'))

        # 3. ArticleScreen mainContent paragraphs & CollectionPopup
        anodes = {
            0x10: _n(0x10, None),
            0x11: _n(0x11, 'mainContent'),
            0x12: _n(0x12, 'p1', kind='text'),
            0x13: _n(0x13, 'p2', kind='text'),
        }
        aobjs = {
            0x10: _o(0x10, 'screens::ArticleScreen', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'core.components::ScrollPane', values={'_isFocused': True}),
        }
        ag = _FakeGraph(
            anodes, aobjs,
            {0x10: [anodes[0x11]], 0x11: [anodes[0x12], anodes[0x13]]},
            {0x12: 'The Pilots Federation', 0x13: 'Founded in 2805 to connect independent pilots across the galaxy.'},
        )
        ahit = _walk_focus_tree(ag, anodes[0x10], root_class='CodexApp')
        self.assertIn('The Pilots Federation', ahit['texts'])
        self.assertIn('Founded in 2805', ahit['description'])

        cnodes = {
            0x10: _n(0x10, 'collectionPopup'),
            0x11: _n(0x11, 'title', kind='text'),
            0x12: _n(0x12, 'varietiesValue', kind='text'),
            0x13: _n(0x13, 'back'),
            0x14: _n(0x14, 'labelField', kind='text'),
        }
        cobjs = {
            0x10: _o(0x10, 'components::CollectionPopup', values={'_isChildFocused': True}),
            0x13: _o(0x13, 'core.components::Button', values={'_isFocused': True}),
        }
        cg = _FakeGraph(cnodes, cobjs, {0x10: [cnodes[11-0], cnodes[12-0], cnodes[13-0]], 0x13: [cnodes[0x14]]} if False else
                        {0x10: [cnodes[0x11], cnodes[0x12], cnodes[0x13]], 0x13: [cnodes[0x14]]},
                        {0x11: 'Bark Mounds', 0x12: '3 / 5', 0x14: 'Back'})
        chit = _walk_focus_tree(cg, cnodes[0x10], root_class='CodexApp')
        self.assertEqual(chit['texts'], ('Back',))
        self.assertIn('Bark Mounds', chit['description'])
        self.assertIn('3 / 5', chit['description'])

    def test_station_contact_header_tabs_repair_refuel_steppers_cartographics_authority_sar(self):
        # 1. AbstractBasicPanel.header + CategoryTabButton -> tabToolTip
        nodes = {
            0x01: _n(0x01, 'panel'),
            0x02: _n(0x02, 'header'),
            0x03: _n(0x03, 'titleField', kind='text'),
            0x04: _n(0x04, 'subtitleField', kind='text'),
            0x10: _n(0x10, None),
            0x11: _n(0x11, 'tabToolTip'),
            0x12: _n(0x12, 'titleContainer', kind='text'),
            0x13: _n(0x13, 'subtitleContainer', kind='text'),
            0x14: _n(0x14, None),
        }
        objs = {
            0x01: _o(0x01, 'stationservices.components::AbstractBasicPanel', values={'_isChildFocused': True}),
            0x02: _o(0x02, 'stationservices.components::PanelHeader'),
            0x10: _o(0x10, 'stationservices.components.layouts::AdvancedMaintenanceLayout', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'stationservices.components::ButtonToolTip'),
            0x14: _o(0x14, 'stationservices.components.ItemRenderers::CategoryTabButton', values={'_isFocused': True}),
        }
        g = _FakeGraph(
            nodes, objs,
            {0x01: [nodes[0x02], nodes[0x10]], 0x02: [nodes[0x03], nodes[0x04]],
             0x10: [nodes[0x11], nodes[0x14]], 0x11: [nodes[0x12], nodes[0x13]], 0x14: []},
            {0x03: 'Advanced Maintenance', 0x04: 'Coelho Station', 0x12: 'Repair', 0x13: 'Ship Hull & Paintwork'},
        )
        hit = _walk_focus_tree(g, nodes[0x01], root_class='StationContactApp')
        self.assertEqual(hit['section_label'], 'Advanced Maintenance, Coelho Station')
        self.assertEqual(hit['texts'], ('Repair', 'Ship Hull & Paintwork'))

        # 2. ShipRepairPanel ProgressBarDSButton -> repairLabel + schematic ShipRepairItem % + costLabel
        rnodes = {
            0x10: _n(0x10, None),
            0x11: _n(0x11, 'repairLabel', kind='text'),
            0x12: _n(0x12, 'costLabel', kind='text'),
            0x13: _n(0x13, 'schematic'),
            0x14: _n(0x14, 'hull'),
            0x15: _n(0x15, 'valueLabel', kind='text'),
            0x20: _n(0x20, 'hullRepair'),
        }
        robjs = {
            0x10: _o(0x10, 'stationservices.components.layouts::ShipRepairPanel', values={'_isChildFocused': True}),
            0x13: _o(0x13, 'stationservices.components::ShipRepairSchematicItem'),
            0x14: _o(0x14, 'stationservices.components::ShipRepairItem'),
            0x20: _o(0x20, 'stationservices.components::ProgressBarDSButton', values={'_isFocused': True}),
        }
        rg = _FakeGraph(
            rnodes, robjs,
            {0x10: [rnodes[0x11], rnodes[0x12], rnodes[0x13], rnodes[0x20]], 0x13: [rnodes[0x14]], 0x14: [rnodes[0x15]], 0x20: []},
            {0x11: 'Hull Integrity', 0x12: '1,450 Cr', 0x15: '87%'},
        )
        rhit = _walk_focus_tree(rg, rnodes[0x10], root_class='StationContactApp')
        self.assertEqual(rhit['texts'], ('Hull Integrity', '87%', '1,450 Cr'))

        # 3. Generic NumericStepper / LimpetStepper + ConfirmationStepperButton confirm context
        snodes = {
            0x10: _n(0x10, None),
            0x11: _n(0x11, 'confirmDisplayTitle', kind='text'),
            0x12: _n(0x12, 'confirmDisplayStepper'),
            0x13: _n(0x13, 'currentValueField', kind='text'),
            0x14: _n(0x14, 'maxValueField', kind='text'),
            0x15: _n(0x15, 'confirmButton'),
            0x16: _n(0x16, 'labelField', kind='text'),
        }
        sobjs = {
            0x10: _o(0x10, 'stationservices.components.ItemRenderers::ConfirmationStepperButton', values={'_isChildFocused': True}),
            0x12: _o(0x12, 'stationservices.components.ItemRenderers::LimpetStepper', values={'_isFocused': False}),
            0x15: _o(0x15, 'core.components::Button', values={'_isFocused': True}),
        }
        sg = _FakeGraph(
            snodes, sobjs,
            {0x10: [snodes[0x11], snodes[0x12], snodes[0x15]], 0x12: [snodes[0x13], snodes[0x14]], 0x15: [snodes[0x16]]},
            {0x11: 'Restock Limpets', 0x13: '8', 0x14: '16', 0x16: 'Confirm'},
        )
        shit = _walk_focus_tree(sg, snodes[0x10], root_class='StationContactApp')
        self.assertEqual(shit['texts'], ('Restock Limpets', 'Confirm', '8 / 16'))

        # Direct stepper focus with slot fallback (_currValue / _maxValue)
        sobjs[0x15]['values']['_isFocused'] = False
        sobjs[0x12]['values'] = {'_isFocused': True, '_currValue': 5.0, '_maxValue': 12.0}
        sg2 = _FakeGraph(snodes, sobjs, {0x10: [snodes[0x11], snodes[0x12]], 0x12: []}, {0x11: 'Restock Limpets'})
        shit2 = _walk_focus_tree(sg2, snodes[0x10], root_class='StationContactApp')
        self.assertEqual(shit2['texts'], ('Restock Limpets', '5 / 12'))

        # 4. SurrenderSubPanel warning context
        unodes = {
            0x10: _n(0x10, None),
            0x11: _n(0x11, 'factionName', kind='text'),
            0x12: _n(0x12, 'bountyLabel', kind='text'),
            0x13: _n(0x13, 'surrenderInfoLoc', kind='text'),
            0x14: _n(0x14, 'confirmButton'),
            0x15: _n(0x15, 'labelField', kind='text'),
        }
        uobjs = {
            0x10: _o(0x10, 'stationservices.components.layouts::SurrenderSubPanel', values={'_isChildFocused': True}),
            0x14: _o(0x14, 'core.components::Button', values={'_isFocused': True}),
        }
        ug = _FakeGraph(
            unodes, uobjs,
            {0x10: [unodes[0x11], unodes[0x12], unodes[0x13], unodes[0x14]], 0x14: [unodes[0x15]]},
            {0x11: 'Pilots Federation', 0x12: '500 Cr', 0x13: 'You will be deported to a detention centre.', 0x15: 'Hand Yourself In'},
        )
        uhit = _walk_focus_tree(ug, unodes[0x10], root_class='StationContactApp')
        self.assertEqual(uhit['texts'], ('Hand Yourself In',))
        self.assertIn('detention centre', uhit['description'])
        self.assertIn('500 Cr', uhit['description'])

    def test_mission_board_passenger_details_cabins_profile_filter_tooltip_and_side_panel_tooltip(self):
        # 1. PassengerMissionDetailsPanel briefing Box
        pnodes = {
            0x10: _n(0x10, 'passengerMissionDetails'),
            0x11: _n(0x11, 'scrollBox'),
            0x12: _n(0x12, 'labelField', kind='text'),
            0x13: _n(0x13, 'desc', kind='text'),
        }
        pobjs = {
            0x10: _o(0x10, 'components.NewMissionBoard.panels::PassengerMissionDetailsPanel', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'core.components::Box', values={'_isFocused': True}),
        }
        pg = _FakeGraph(pnodes, pobjs, {0x10: [pnodes[0x11], pnodes[0x12], pnodes[0x13]], 0x11: []},
                        {0x12: 'Transport 6 Tourists', 0x13: 'Deliver passengers safely to Dromi without hull damage.'})
        phit = _walk_focus_tree(pg, pnodes[0x10], root_class='MissionBoardApp')
        self.assertIn('Transport 6 Tourists', phit['texts'])
        self.assertIn('Deliver passengers safely', phit['description'])

        # 2. CabinItem confirmBtn gets cabin name + occupancy
        cnodes = {
            0x10: _n(0x10, None),
            0x11: _n(0x11, 'labelField', kind='text'),
            0x12: _n(0x12, 'currValue', kind='text'),
            0x13: _n(0x13, 'maxValue', kind='text'),
            0x14: _n(0x14, 'confirmBtn'),
            0x15: _n(0x15, 'tf', kind='text'),
        }
        cobjs = {
            0x10: _o(0x10, 'components.PassengerLounge::CabinItem', values={'_isChildFocused': True}),
            0x14: _o(0x14, 'core.components::Button', values={'_isFocused': True}),
        }
        cg = _FakeGraph(cnodes, cobjs, {0x10: [cnodes[0x11], cnodes[0x12], cnodes[0x13], cnodes[0x14]], 0x14: [cnodes[0x15]]},
                        {0x11: '4E Economy Cabin', 0x12: '0', 0x13: '8', 0x15: 'Confirm'})
        chit = _walk_focus_tree(cg, cnodes[0x10], root_class='MissionBoardApp')
        self.assertEqual(chit['texts'], ('Confirm', '4E Economy Cabin', '0 / 8'))

        # 3. MissionContactFilter -> sibling filterTooltip
        fnodes = {
            0x01: _n(0x01, 'boardSelection'),
            0x02: _n(0x02, 'filterTooltip'),
            0x03: _n(0x03, 'factionContainer', kind='text'),
            0x04: _n(0x04, 'missionsNumberContainer', kind='text'),
            0x10: _n(0x10, None),
        }
        fobjs = {
            0x01: _o(0x01, 'components.NewMissionBoard::MissionBoardSelection', values={'_isChildFocused': True}),
            0x02: _o(0x02, 'components.NewMissionBoard.components::MissionContactFilterInformation'),
            0x10: _o(0x10, 'components.NewMissionBoard.components::MissionContactFilter', values={'_isFocused': True}),
        }
        fg = _FakeGraph(fnodes, fobjs, {0x01: [fnodes[0x02], fnodes[0x10]], 0x02: [fnodes[0x03], fnodes[0x04]], 0x10: []},
                        {0x03: 'Pilots Federation Admin', 0x04: '12 Missions'})
        fhit = _walk_focus_tree(fg, fnodes[0x01], root_class='MissionBoardApp')
        self.assertEqual(fhit['texts'], ('Pilots Federation Admin', '12 Missions'))

        # 4. FactionInformationPanel icon button -> buttonToolTip + errorBox
        snodes = {
            0x10: _n(0x10, 'factionInfoPanel'),
            0x11: _n(0x11, 'buttonToolTip'),
            0x12: _n(0x12, 'titleContainer', kind='text'),
            0x13: _n(0x13, 'errorTitle', kind='text'),
            0x14: _n(0x14, 'systemButton'),
        }
        sobjs = {
            0x10: _o(0x10, 'components.NewMissionBoard.panels::FactionInformationPanel', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'components::ButtonToolTipItem'),
            0x14: _o(0x14, 'core.components::Button', values={'_isFocused': True}),
        }
        sg = _FakeGraph(snodes, sobjs, {0x10: [snodes[0x11], snodes[0x13], snodes[0x14]], 0x11: [snodes[0x12]], 0x14: []},
                        {0x12: 'Open Galaxy Map', 0x13: 'Insufficient cargo space'})
        shit = _walk_focus_tree(sg, snodes[0x10], root_class='MissionBoardApp')
        self.assertEqual(shit['texts'], ('Open Galaxy Map',))
        self.assertIn('Insufficient cargo space', shit['description'])

    def test_trade_cargo_buy_sell_popup_and_market_info(self):
        nodes = {
            0x01: _n(0x01, 'buySellPopup'),
            0x02: _n(0x02, 'itemLabel', kind='text'),
            0x03: _n(0x03, 'cargoInfo', kind='text'),
            0x10: _n(0x10, 'generalBuySellData'),
            0x11: _n(0x11, 'stockStepper'),
            0x12: _n(0x12, 'currentValueField', kind='text'),
            0x13: _n(0x13, 'maxValueField', kind='text'),
            0x14: _n(0x14, 'totalValue', kind='text'),
            0x15: _n(0x15, 'perItemValue', kind='text'),
            0x16: _n(0x16, 'buySellButton'),
            0x17: _n(0x17, 'labelField', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'components::BuySellPopup', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'components::GeneralBuySellData', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'components::DSNumericStepper', values={'_isFocused': False}),
            0x16: _o(0x16, 'core.components::Button', values={'_isFocused': True}),
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [nodes[0x02], nodes[0x03], nodes[0x10]],
                0x10: [nodes[0x11], nodes[0x14], nodes[0x15], nodes[0x16]],
                0x11: [nodes[0x12], nodes[0x13]],
                0x16: [nodes[0x17]],
            },
            {
                0x02: 'Biowaste', 0x03: 'Cargo 4 / 8', 0x12: '4', 0x13: '8',
                0x14: '240 Cr', 0x15: '60 Cr / t', 0x17: 'Buy',
            },
        )
        with use_language('en'):
            hit = _walk_focus_tree(g, nodes[0x01], root_class='TradeCargoMenu2App')
        self.assertEqual(hit['texts'], ('Buy', '4 of 8', '240 credits'))
        self.assertEqual(hit['popup_label'], 'Biowaste, 60 credits / t')

    def test_ship_shop_browser_siblings_and_confirmation_popup_transaction_details(self):
        nodes = {
            0x01: _n(0x01, 'shipBrowserScreen'),
            0x02: _n(0x02, 'transactionDetails'),
            0x03: _n(0x03, 'shipModelName', kind='text'),
            0x04: _n(0x04, 'totalLine', kind='text'),
            0x05: _n(0x05, 'balanceRemainingLine', kind='text'),
            0x10: _n(0x10, 'confirmationPopup'),
            0x11: _n(0x11, 'labelText', kind='text'),
            0x12: _n(0x12, 'confirmButton'),
            0x13: _n(0x13, 'labelField', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'screens::ShipBrowserScreen', values={'_isChildFocused': True}),
            0x02: _o(0x02, 'components::TransactionDetails'),
            0x10: _o(0x10, 'components::ConfirmationPopup', values={'_isChildFocused': True}),
            0x12: _o(0x12, 'core.components::Button', values={'_isFocused': True}),
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [nodes[0x02], nodes[0x10]],
                0x02: [nodes[0x03], nodes[0x04], nodes[0x05]],
                0x10: [nodes[0x11], nodes[0x12]],
                0x12: [nodes[0x13]],
            },
            {
                0x03: 'Cobra Mk III', 0x04: 'Total: 349,718 Cr', 0x05: 'Remaining: 150,282 Cr',
                0x11: 'Confirm ship purchase?', 0x13: 'Confirm',
            },
        )
        hit = _walk_focus_tree(g, nodes[0x01], root_class='ShipShop2App')
        self.assertEqual(hit['texts'], ('Confirm',))
        self.assertIn('Confirm ship purchase?', hit['description'])
        self.assertIn('Cobra Mk III', hit['description'])
        self.assertIn('349,718 Cr', hit['description'])
        self.assertIn('150,282 Cr', hit['description'])

    def test_outfitting_slots_screen_item_details_and_popups(self):
        # 1. SlotsScreen.itemDetails (ItemDetailsPanel) on ItemSlot focus
        nodes = {
            0x01: _n(0x01, 'slotsScreen'),
            0x10: _n(0x10, 'itemSlot'),
            0x11: _n(0x11, 'cls', kind='text'),
            0x12: _n(0x12, 'name', kind='text'),
            0x20: _n(0x20, 'itemDetails'),
            0x21: _n(0x21, 'itemStats'),
            0x22: _n(0x22, 'row'),
            0x23: _n(0x23, 'label', kind='text'),
            0x24: _n(0x24, 'info', kind='text'),
            0x25: _n(0x25, 'effectName', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'screens::SlotsScreen', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'itemRenderers::ItemSlot', values={'_isFocused': True}),
            0x20: _o(0x20, 'components::ItemDetailsPanel'),
            0x21: _o(0x21, 'core.components::VBox'),
            0x22: _o(0x22, 'components.status::TableRow'),
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [nodes[0x10], nodes[0x20]],
                0x10: [nodes[0x11], nodes[0x12]],
                0x20: [nodes[0x21], nodes[0x25]],
                0x21: [nodes[0x22]],
                0x22: [nodes[0x23], nodes[0x24]],
            },
            {0x11: '2A', 0x12: 'Frame Shift Drive', 0x23: 'Optimal Mass', 0x24: '90 T', 0x25: 'Increased Range'},
        )
        with use_language('en'):
            hit = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
            self.assertEqual(hit['texts'], ('Frame Shift Drive', '2A'))
            self.assertIn('Specs: Optimal Mass: 90 T', hit['description'])
            self.assertIn('Increased Range', hit['description'])

        # 2. ShopItemPopup tooltip + sellModuleWarning + PopupSelectedSlotInfo
        pnodes = {
            0x01: _n(0x01, 'shopItemPopup'),
            0x02: _n(0x02, 'tooltipLabel', kind='text'),
            0x03: _n(0x03, 'sellModuleWarning', kind='text'),
            0x04: _n(0x04, 'selectedSlotInfo'),
            0x05: _n(0x05, 'replacingLabel', kind='text'),
            0x06: _n(0x06, 'moduleNameLabel', kind='text'),
            0x10: _n(0x10, 'buyButton'),
        }
        pobjs = {
            0x01: _o(0x01, 'popups::ShopItemPopup', values={'_isChildFocused': True}),
            0x04: _o(0x04, 'components::PopupSelectedSlotInfo'),
            0x10: _o(0x10, 'core.components::Button', values={'_isFocused': True}),
        }
        pg = _FakeGraph(
            pnodes, pobjs,
            {0x01: [pnodes[0x02], pnodes[0x03], pnodes[0x04], pnodes[0x10]], 0x04: [pnodes[0x05], pnodes[0x06]], 0x10: []},
            {0x02: 'Buy and Equip', 0x03: 'Equipped module will be sold!', 0x05: 'Replacing', 0x06: '2E Frame Shift Drive'},
        )
        phit = _walk_focus_tree(pg, pnodes[0x01], root_class='Outfitting3App')
        self.assertEqual(phit['texts'], ('Buy and Equip',))
        self.assertIn('Equipped module will be sold!', phit['description'])
        self.assertIn('2E Frame Shift Drive', phit['description'])

    def test_options_screen_dialog_box_and_option_item_renderer_primary_secondary_slots(self):
        # 1. OptionItemRenderer Primary / Secondary slots + right pane description/warning
        nodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'descriptionHeading', kind='text'),
            0x03: _n(0x03, 'description', kind='text'),
            0x04: _n(0x04, 'warning', kind='text'),
            0x10: _n(0x10, 'row'),
            0x11: _n(0x11, 'label', kind='text'),
            0x12: _n(0x12, 'valuesContainer'),
            0x13: _n(0x13, 'slot0'),
            0x14: _n(0x14, 'tf', kind='text'),
            0x15: _n(0x15, 'slot1'),
        }
        objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'frontend.components::OptionItemRenderer', values={'_isChildFocused': True}),
            0x12: _o(0x12, 'core.components::HSqueezePane', values={'_isChildFocused': True}),
            0x13: _o(0x13, 'core.components::Button', values={'_isFocused': True}),
            0x15: _o(0x15, 'core.components::Button', values={'_isFocused': False}),
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [nodes[0x02], nodes[0x03], nodes[0x04], nodes[0x10]],
                0x10: [nodes[0x11], nodes[0x12]],
                0x12: [nodes[0x13], nodes[0x15]],
                0x13: [nodes[0x14]],
                0x15: [],
            },
            {0x02: 'PITCH UP', 0x03: 'Pitches ship nose upward.', 0x04: 'Shared with SRV', 0x11: 'Pitch Up', 0x14: 'S'},
        )
        with use_language('ko'):
            h0 = _walk_focus_tree(g, nodes[0x01], root_class='OptionScreen2App')
            self.assertEqual(h0['texts'], ('Pitch Up', 'Primary', 'S'))
            self.assertIn('Pitches ship nose upward.', h0['description'])
            self.assertIn('Shared with SRV', h0['description'])

            objs[0x13]['values']['_isFocused'] = False
            objs[0x15]['values']['_isFocused'] = True
            h1 = _walk_focus_tree(g, nodes[0x01], root_class='OptionScreen2App')
            self.assertEqual(h1['texts'], ('Pitch Up', 'Secondary', '미지정'))

        with use_language('en'):
            h1_en = _walk_focus_tree(g, nodes[0x01], root_class='OptionScreen2App')
            self.assertEqual(h1_en['texts'], ('Pitch Up', 'Secondary', 'Unbound'))

        # 2. Content.dialogBox keybinding confirm modal
        dnodes = {
            0x01: _n(0x01, 'dialogBox'),
            0x02: _n(0x02, 'title', kind='text'),
            0x03: _n(0x03, 'dialog', kind='text'),
            0x04: _n(0x04, 'btn0'),
            0x05: _n(0x05, 'labelField', kind='text'),
        }
        dobjs = {
            0x01: _o(0x01, 'frontend.components::DialogBox', values={'_isChildFocused': True}),
            0x04: _o(0x04, 'core.components::Button', values={'_isFocused': True}),
        }
        dg = _FakeGraph(dnodes, dobjs, {0x01: [dnodes[0x02], dnodes[0x03], dnodes[0x04]], 0x04: [dnodes[0x05]]},
                        {0x02: 'CONFIRM BINDING', 0x03: 'Press key to bind Pitch Up', 0x05: 'Cancel'})
        dhit = _walk_focus_tree(dg, dnodes[0x01], root_class='OptionScreen2App')
        self.assertEqual(dhit['popup_label'], 'CONFIRM BINDING')
        self.assertEqual(dhit['texts'], ('Cancel',))
        self.assertIn('Press key to bind Pitch Up', dhit['description'])

    def test_options_audio_slider_and_mute_rows_exclude_keybind_tags_while_controls_keep_them(self):
        # 1. Audio row with verified AbstractOptionItemSkin._skin.label._skin.textField + [muteBtn, SliderItemRenderer]
        anodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'descriptionHeading', kind='text'),
            0x03: _n(0x03, 'description', kind='text'),
            0x10: _n(0x10, 'row'),
            0x11: _n(0x11, 'instance10'),       # AbstractOptionItemSkin
            0x12: _n(0x12, 'instance11'),       # core.components::Label (auto-named display node)
            0x13: _n(0x13, 'instance12'),       # TextAreaSkin
            0x14: _n(0x14, 'textField', kind='text'),
            0x20: _n(0x20, 'valuesContainer'),
            0x21: _n(0x21, 'muteBtn'),
            0x22: _n(0x22, 'muteLabel', kind='text'),
            0x23: _n(0x23, 'sliderItem'),
        }
        aobjs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'frontend.components::OptionItemRenderer', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'frontend.skins::AbstractOptionItemSkin'),
            0x12: _o(0x12, 'core.components::Label'),
            0x13: _o(0x13, 'elite.skins::TextAreaSkin'),
            0x14: _o(0x14, 'flash.text::TextField', text='Sound effects volume'),
            0x20: _o(0x20, 'core.components::HSqueezePane', values={'_isChildFocused': True}),
            0x21: _o(0x21, 'frontend.components::MenuListButton', values={'_isFocused': False}),
            0x23: _o(0x23, 'frontend.components::SliderItemRenderer',
                     values={'_isFocused': True, '_currValue': 1.0, '_minValue': 0.0, '_maxValue': 1.0}),
        }
        arefs = {
            (aobjs[0x10]['as3'], '_skin'): aobjs[0x11],
            (aobjs[0x11]['as3'], 'label'): aobjs[0x12],
            (aobjs[0x12]['as3'], '_skin'): aobjs[0x13],
            (aobjs[0x13]['as3'], 'textField'): aobjs[0x14],
        }
        ag = _FakeGraph(
            anodes, aobjs,
            {
                0x01: [anodes[0x02], anodes[0x03], anodes[0x10]],
                0x10: [anodes[0x11], anodes[0x20]],
                0x11: [anodes[0x12]],
                0x12: [anodes[0x13]],
                0x13: [anodes[0x14]],
                0x20: [anodes[0x21], anodes[0x23]],
                0x21: [anodes[0x22]],
                0x23: [],
            },
            {
                0x02: 'Sound effects volume',
                0x03: 'Controls the volume of sound effects.',
                0x14: 'Sound effects volume',
                0x22: 'unmuted',
            },
            refs_map=arefs,
        )
        for lang, bad_tags in (('ko', ('기본 키', '보조 키')), ('en', ('Primary', 'Secondary'))):
            with self.subTest(case='audio_slider', lang=lang), use_language(lang):
                aobjs[0x21]['values']['_isFocused'] = False
                aobjs[0x23]['values']['_isFocused'] = True
                h_slider = _walk_focus_tree(ag, anodes[0x01], root_class='OptionScreen2App')
                self.assertEqual(h_slider['texts'], ('Sound effects volume', 'unmuted', '100%'))
                for tag in bad_tags:
                    self.assertNotIn(tag, h_slider['texts'])
                self.assertEqual(h_slider['description'], 'Controls the volume of sound effects.')

                # Focusing the mute toggle in slot 0 must also never inject Primary / 기본 키.
                aobjs[0x21]['values']['_isFocused'] = True
                aobjs[0x23]['values']['_isFocused'] = False
                h_mute = _walk_focus_tree(ag, anodes[0x01], root_class='OptionScreen2App')
                self.assertEqual(h_mute['texts'], ('Sound effects volume', 'unmuted'))
                for tag in bad_tags:
                    self.assertNotIn(tag, h_mute['texts'])

        # 2. Audio row without row label child falls back to Content.descriptionHeading cleanly.
        mnodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'descriptionHeading', kind='text'),
            0x03: _n(0x03, 'description', kind='text'),
            0x10: _n(0x10, 'row'),
            0x20: _n(0x20, 'valuesContainer'),
            0x21: _n(0x21, 'slot0'),
            0x22: _n(0x22, 'muteTf', kind='text'),
            0x23: _n(0x23, 'slot1'),
        }
        mobjs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'frontend.components::OptionItemRenderer', values={'_isChildFocused': True}),
            0x20: _o(0x20, 'core.components::HSqueezePane', values={'_isChildFocused': True}),
            0x21: _o(0x21, 'core.components::Button', values={'_isFocused': False}),
            0x23: _o(0x23, 'frontend.components::SliderItemRenderer',
                     values={'_isFocused': True, '_currValue': 1.0, '_minValue': 0.0, '_maxValue': 1.0}),
        }
        mg = _FakeGraph(
            mnodes, mobjs,
            {
                0x01: [mnodes[0x02], mnodes[0x03], mnodes[0x10]],
                0x10: [mnodes[0x20]],
                0x20: [mnodes[0x21], mnodes[0x23]],
                0x21: [mnodes[0x22]],
                0x23: [],
            },
            {
                0x02: 'Music volume',
                0x03: 'Controls the volume of music.',
                0x22: 'unmuted',
            },
        )
        for lang in ('ko', 'en'):
            with self.subTest(case='audio_heading_fallback', lang=lang), use_language(lang):
                h_music = _walk_focus_tree(mg, mnodes[0x01], root_class='OptionScreen2App')
                self.assertEqual(h_music['texts'], ('Music volume', 'unmuted', '100%'))
                self.assertEqual(h_music['description'], 'Controls the volume of music.')

        # 3. Controls row with two MenuListButton slots preserves Primary/Secondary tags in KO and EN.
        cnodes = {
            0x01: _n(0x01, 'content'),
            0x10: _n(0x10, 'row'),
            0x11: _n(0x11, 'instance20'),
            0x12: _n(0x12, 'instance21'),
            0x13: _n(0x13, 'instance22'),
            0x14: _n(0x14, 'textField', kind='text'),
            0x20: _n(0x20, 'valuesContainer'),
            0x21: _n(0x21, 'bind0'),
            0x22: _n(0x22, 'bind0Tf', kind='text'),
            0x23: _n(0x23, 'bind1'),
        }
        cobjs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'frontend.components::OptionItemRenderer', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'frontend.skins::AbstractOptionItemSkin'),
            0x12: _o(0x12, 'core.components::Label'),
            0x13: _o(0x13, 'elite.skins::TextAreaSkin'),
            0x14: _o(0x14, 'flash.text::TextField', text='Yaw Left'),
            0x20: _o(0x20, 'core.components::HSqueezePane', values={'_isChildFocused': True}),
            0x21: _o(0x21, 'frontend.components::MenuListButton', values={'_isFocused': False}),
            0x23: _o(0x23, 'frontend.components::MenuListButton', values={'_isFocused': True}),
        }
        crefs = {
            (cobjs[0x10]['as3'], '_skin'): cobjs[0x11],
            (cobjs[0x11]['as3'], 'label'): cobjs[0x12],
            (cobjs[0x12]['as3'], '_skin'): cobjs[0x13],
            (cobjs[0x13]['as3'], 'textField'): cobjs[0x14],
        }
        cg = _FakeGraph(
            cnodes, cobjs,
            {
                0x01: [cnodes[0x10]],
                0x10: [cnodes[0x11], cnodes[0x20]],
                0x11: [cnodes[0x12]],
                0x12: [cnodes[0x13]],
                0x13: [cnodes[0x14]],
                0x20: [cnodes[0x21], cnodes[0x23]],
                0x21: [cnodes[0x22]],
                0x23: [],
            },
            {0x14: 'Yaw Left', 0x22: 'A'},
            refs_map=crefs,
        )
        for lang, sec_tag, unb_tag in (('ko', 'Secondary', '미지정'), ('en', 'Secondary', 'Unbound')):
            with self.subTest(case='controls_secondary', lang=lang), use_language(lang):
                h_ctrl = _walk_focus_tree(cg, cnodes[0x01], root_class='OptionScreen2App')
                self.assertEqual(h_ctrl['texts'], ('Yaw Left', sec_tag, unb_tag))

    def test_options_nested_keybind_rows_handle_builtin_sprite_traits_without_value_error(self):
        # Regression for Issue #26: live Controls rows nest MenuListButtons under
        # OptionItemRenderer -> valuesContainer (HSqueezePane) -> Box (_rendererContainer) ->
        # built-in Flash Sprite (_content, whose InstanceTraits raises ValueError('classname_traits_type_unverified')).
        class _BuiltinTraitsGraph(_FakeGraph):
            def class_name(self, obj):
                if obj['class'] is None:
                    raise ValueError('classname_traits_type_unverified')
                return obj['class']

        nodes = {
            0x01: _n(0x01, 'content'),
            0x10: _n(0x10, 'row'),
            0x11: _n(0x11, 'instance20'),
            0x12: _n(0x12, 'instance21'),
            0x13: _n(0x13, 'instance22'),
            0x14: _n(0x14, 'textField', kind='text'),
            0x20: _n(0x20, 'valuesContainer'),
            0x21: _n(0x21, 'skinChild'),
            0x22: _n(0x22, '_rendererContainer'),
            0x23: _n(0x23, '_content'),
            0x24: _n(0x24, 'bind0'),
            0x25: _n(0x25, 'bind0Tf', kind='text'),
            0x26: _n(0x26, 'bind1'),
            0x27: _n(0x27, 'bind1Tf', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'frontend.components::OptionItemRenderer', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'frontend.skins::AbstractOptionItemSkin'),
            0x12: _o(0x12, 'core.components::Label'),
            0x13: _o(0x13, 'elite.skins::TextAreaSkin'),
            0x14: _o(0x14, 'flash.text::TextField', text='UI Panel Up'),
            0x20: _o(0x20, 'core.components::HSqueezePane', values={'_isChildFocused': True}),
            0x21: _o(0x21, 'frontend.skins::HSqueezePaneSkin'),
            0x22: _o(0x22, 'core.components::Box', values={'_isChildFocused': True}),
            0x23: _o(0x23, None),  # built-in flash.display::Sprite triggers ValueError in qualified_class_name
            0x24: _o(0x24, 'frontend.components::MenuListButton', values={'_isFocused': True}),
            0x26: _o(0x26, 'frontend.components::MenuListButton', values={'_isFocused': False}),
        }
        refs = {
            (objs[0x10]['as3'], '_skin'): objs[0x11],
            (objs[0x11]['as3'], 'label'): objs[0x12],
            (objs[0x12]['as3'], '_skin'): objs[0x13],
            (objs[0x13]['as3'], 'textField'): objs[0x14],
        }
        g = _BuiltinTraitsGraph(
            nodes, objs,
            {
                0x01: [nodes[0x10]],
                0x10: [nodes[0x11], nodes[0x20]],
                0x11: [nodes[0x12]],
                0x12: [nodes[0x13]],
                0x13: [nodes[0x14]],
                0x20: [nodes[0x21], nodes[0x22]],
                0x22: [nodes[0x23]],
                0x23: [nodes[0x24], nodes[0x26]],
                0x24: [nodes[0x25]],
                0x26: [nodes[0x27]],
            },
            {0x14: 'UI Panel Up', 0x25: '[W]', 0x27: '[UP ARROW]'},
            refs_map=refs,
        )
        for lang, pri_tag, sec_tag in (('ko', 'Primary', 'Secondary'), ('en', 'Primary', 'Secondary')):
            with self.subTest(case='nested_controls', lang=lang), use_language(lang):
                objs[0x24]['values']['_isFocused'] = True
                objs[0x26]['values']['_isFocused'] = False
                h0 = _walk_focus_tree(g, nodes[0x01], root_class='OptionScreen2App')
                self.assertIsNotNone(h0)
                self.assertEqual(h0['texts'], ('UI Panel Up', pri_tag, '[W]'))

                objs[0x24]['values']['_isFocused'] = False
                objs[0x26]['values']['_isFocused'] = True
                h1 = _walk_focus_tree(g, nodes[0x01], root_class='OptionScreen2App')
                self.assertIsNotNone(h1)
                self.assertEqual(h1['texts'], ('UI Panel Up', sec_tag, '[UP ARROW]'))

        # Audio row with nested built-in Sprite wrapper around [muteBtn, SliderItemRenderer]
        # must still suppress Primary/Secondary tags cleanly without ValueError.
        objs[0x14]['text'] = 'Music volume'
        objs[0x26] = _o(
            0x26, 'frontend.components::SliderItemRenderer',
            values={'_isFocused': True, '_currValue': 0.5, '_minValue': 0.0, '_maxValue': 1.0},
        )
        objs[0x24]['values']['_isFocused'] = False
        g_audio = _BuiltinTraitsGraph(
            nodes, objs,
            {
                0x01: [nodes[0x10]],
                0x10: [nodes[0x11], nodes[0x20]],
                0x11: [nodes[0x12]],
                0x12: [nodes[0x13]],
                0x13: [nodes[0x14]],
                0x20: [nodes[0x21], nodes[0x22]],
                0x22: [nodes[0x23]],
                0x23: [nodes[0x24], nodes[0x26]],
                0x24: [nodes[0x25]],
                0x26: [],
            },
            {0x14: 'Music volume', 0x25: 'unmuted'},
            refs_map=refs,
        )
        for lang, bad_tags in (('ko', ('기본 키', '보조 키')), ('en', ('Primary', 'Secondary'))):
            with self.subTest(case='nested_audio_slider', lang=lang), use_language(lang):
                h_aud = _walk_focus_tree(g_audio, nodes[0x01], root_class='OptionScreen2App')
                self.assertIsNotNone(h_aud)
                self.assertEqual(h_aud['texts'], ('Music volume', 'unmuted', '50%'))
                for tag in bad_tags:
                    self.assertNotIn(tag, h_aud['texts'])

    def test_station_menu_board_selection_news_and_internal_panel_audio_cargo_perks(self):
        # 1. StationMenu2App BoardSelection
        bnodes = {
            0x01: _n(0x01, 'boardSelection'),
            0x02: _n(0x02, 'portLabel', kind='text'),
            0x03: _n(0x03, 'missionBoard'),
            0x04: _n(0x04, 'labelField', kind='text'),
        }
        bobjs = {
            0x01: _o(0x01, 'stationservices.components::BoardSelection', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'core.components::Button', values={'_isFocused': True}),
        }
        bg = _FakeGraph(bnodes, bobjs, {0x01: [bnodes[0x02], bnodes[0x03]], 0x03: [bnodes[0x04]]},
                        {0x02: 'COELHO STATION BOARDS', 0x04: 'Mission Board'})
        bhit = _walk_focus_tree(bg, bnodes[0x01], root_class='StationMenu2App')
        self.assertEqual(bhit['popup_label'], 'COELHO STATION BOARDS')
        self.assertEqual(bhit['texts'], ('Mission Board',))

        # 2. CockpitInternalPanelApp AudioPanel.autoRemoveToggle sibling TextArea + AudioPlayer.nowPlayingLabel
        anodes = {
            0x01: _n(0x01, 'audioPanel'),
            0x02: _n(0x02, 'nowPlayingLabel', kind='text'),
            0x03: _n(0x03, 'row'),
            0x04: _n(0x04, None, kind='text'),
            0x05: _n(0x05, 'autoRemoveToggle'),
            0x06: _n(0x06, 'playBtn'),
        }
        aobjs = {
            0x01: _o(0x01, 'components.panels::AudioPanel', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'core.components::HBox', values={'_isChildFocused': True}),
            0x05: _o(0x05, 'core.components::CheckBox', values={'_isFocused': True, '_toggled': True}),
            0x06: _o(0x06, 'core.components::Button', values={'_isFocused': False}),
        }
        ag = _FakeGraph(
            anodes, aobjs,
            {0x01: [anodes[0x02], anodes[0x03], anodes[0x06]], 0x03: [anodes[0x04], anodes[0x05]], 0x05: [], 0x06: []},
            {0x02: 'GalNet: Frontier News', 0x04: 'Auto-remove completed items'},
        )
        ahit = _walk_focus_tree(ag, anodes[0x01], root_class='CockpitInternalPanelApp')
        self.assertEqual(ahit['texts'], ('Auto-remove completed items',))
        self.assertTrue(ahit['toggled'])

        aobjs[0x05]['values']['_isFocused'] = False
        aobjs[0x03]['values']['_isChildFocused'] = False
        aobjs[0x06]['values']['_isFocused'] = True
        phit = _walk_focus_tree(ag, anodes[0x01], root_class='CockpitInternalPanelApp')
        self.assertEqual(phit['control_name'], 'playBtn')
        self.assertIn('GalNet: Frontier News', phit['description'])

        # 3. CockpitInternalPanelApp Perks (Synthesis) popup
        pnodes = {
            0x01: _n(0x01, 'perks'),
            0x02: _n(0x02, 'moduleLabel', kind='text'),
            0x03: _n(0x03, 'recipeInfo'),
            0x04: _n(0x04, 'row'),
            0x05: _n(0x05, 'label', kind='text'),
            0x06: _n(0x06, 'value', kind='text'),
            0x10: _n(0x10, 'tab0'),
            0x11: _n(0x11, 'labelField', kind='text'),
        }
        pobjs = {
            0x01: _o(0x01, 'components.popup::Perks', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'core.components::VBox'),
            0x04: _o(0x04, 'components.status::TableRow'),
            0x10: _o(0x10, 'components.popup::PerksTab', values={'_isFocused': True, '_toggled': True}),
        }
        pg = _FakeGraph(
            pnodes, pobjs,
            {0x01: [pnodes[0x02], pnodes[0x03], pnodes[0x10]], 0x03: [pnodes[0x04]], 0x04: [pnodes[0x05], pnodes[0x06]], 0x10: [pnodes[0x11]]},
            {0x02: 'FSD Injection', 0x05: 'Vanadium', 0x06: '2 / 1', 0x11: 'Basic'},
        )
        pkhit = _walk_focus_tree(pg, pnodes[0x01], root_class='CockpitInternalPanelApp')
        self.assertEqual(pkhit['popup_label'], 'FSD Injection')
        self.assertEqual(pkhit['texts'], ('Basic',))
        self.assertIn('Vanadium: 2 / 1', pkhit['description'])

        # 4. CockpitInternalPanelApp CargoTransferWarningPopup
        wnodes = {
            0x01: _n(0x01, 'warningPopup'),
            0x02: _n(0x02, 'warningHeader', kind='text'),
            0x03: _n(0x03, 'warningLabel', kind='text'),
            0x04: _n(0x04, 'closeButton'),
            0x05: _n(0x05, 'labelField', kind='text'),
        }
        wobjs = {
            0x01: _o(0x01, 'components.cargo::CargoTransferWarningPopup', values={'_isChildFocused': True}),
            0x04: _o(0x04, 'core.components::Button', values={'_isFocused': True}),
        }
        wg = _FakeGraph(wnodes, wobjs, {0x01: [wnodes[0x02], wnodes[0x03], wnodes[0x04]], 0x04: [wnodes[0x05]]},
                        {0x02: 'Cargo Full', 0x03: 'Cannot transfer additional items.', 0x05: 'Close'})
        whit = _walk_focus_tree(wg, wnodes[0x01], root_class='CockpitInternalPanelApp')
        self.assertEqual(whit['texts'], ('Close',))
        self.assertIn('Cargo Full', whit['description'])
        self.assertIn('Cannot transfer additional items.', whit['description'])

    def test_read_active_ui_focus_orrery_gui_focus_8_and_options_dialog_fallback(self):
        game = {'pid': 123, 'creation': 456, 'path': str(Path(__file__).resolve())}

        class _FakeSession:
            module_base = 0x140000000
            build_id = BUILD_ID
            closed = False
            connection_failed = False
            command_id = 0
            def __init__(self):
                self.game = game
            def begin(self, *a, **k): pass
            def end_retry(self):
                return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 5}

        # Case 1: GuiFocus=8 (Orrery) maps to MapUIApp with is_system_map=True in EN!
        content_node = _n(0x100, 'content')
        content_obj = _o(0x100, 'components::Content')
        root_obj = _o(0x50, 'MapUIApp')
        map_graph = _FakeGraph(
            {0x100: content_node},
            {0x100: content_obj},
            {0x100: []},
            {},
            refs_map={(root_obj['as3'], '_content'): content_obj},
        )
        with use_language('en'):
            chosen = (2, 'MapUIApp', 'map_ui', ROOT_PRIORITY['MapUIApp'][2], map_graph, {'root': '0x50'}, root_obj)
            seen_is_sys = []
            def _fake_fb(g, node, cache, *, is_system_map):
                seen_is_sys.append(is_system_map)
                return ('systemMapOverlay', None, ('Matet',), None)
            with patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen), \
                 patch('native.hubs.scaleform.focus._read_map_selection_fallback', side_effect=_fake_fb):
                snap = read_active_ui_focus(_FakeSession(), game=game, gui_focus=8)
            self.assertIsNotNone(snap)
            self.assertEqual(snap.screen_label, 'Orrery')
            self.assertEqual(seen_is_sys, [True])

        # Case 2: OptionScreen2App visible dialogBox waiting for key input (no focused button!)
        d_nodes = {
            0x100: _n(0x100, 'content'),
            0x200: _n(0x200, 'dialogBox'),
            0x201: _n(0x201, 'title', kind='text'),
            0x202: _n(0x202, 'dialog', kind='text'),
        }
        d_objs = {
            0x100: _o(0x100, 'components::Content', values={'_isFocused': False, '_isChildFocused': False}),
            0x200: _o(0x200, 'frontend.components::DialogBox', values={'_isFocused': False, '_isChildFocused': False}),
        }
        opt_root = _o(0x50, 'OptionScreen2App')
        opt_graph = _FakeGraph(
            d_nodes, d_objs,
            {0x100: [d_nodes[0x200]], 0x200: [d_nodes[0x201], d_nodes[0x202]]},
            {0x201: 'BIND CONTROL', 0x202: 'Press key for Primary Fire'},
            refs_map={(opt_root['as3'], 'content'): d_objs[0x100]},
        )
        with use_language('en'):
            chosen_opt = (2, 'OptionScreen2App', 'options', ROOT_PRIORITY['OptionScreen2App'][2], opt_graph, {'root': '0x50'}, opt_root)
            with patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen_opt):
                snap_opt = read_active_ui_focus(_FakeSession(), game=game, gui_focus=0)
            self.assertIsNotNone(snap_opt)
            self.assertEqual(snap_opt.popup_label, 'BIND CONTROL')
            self.assertEqual(snap_opt.texts, ('Press key for Primary Fire',))

    def test_external_panel_hud_popup_open_does_not_fallback_to_empty_transactions(self):
        # Regression for Issue #29: opening Navigation -> Set Filters (HUDPopup) while
        # inputHandler._focusedItem is unset must read the popup's first filter item (or wait
        # if still mounting) instead of falling through to background Transactions ("항목 없음").
        game = {'pid': 1, 'creation': 1, 'path': 'C:/ED.exe'}

        class _FakeSession:
            module_base = 0x140000000
            build_id = BUILD_ID
            closed = False
            connection_failed = False
            command_id = 0

            def __init__(self):
                self.game = game

            def begin(self, *a, **k):
                pass

            def end_retry(self):
                return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 5}

        ext_root = _o(0x50, 'CockpitExternalPanelApp')
        # Case 1: Visible HUDPopup ('Set Navigation Filters') with mounted radio items,
        # inputHandler._focusedItem unset and _focused=False, over an empty background Transactions panel.
        nodes = {
            0x100: _n(0x100, 'content'),
            0x110: _n(0x110, 'instance1040'),  # background MissionManagementNew (Transactions)
            0x120: _n(0x120, 'popup'),         # HUDPopup on top in Z-order
            0x121: _n(0x121, 'title', kind='text'),
            0x122: _n(0x122, 'list'),
            0x123: _n(0x123, 'item0'),
            0x124: _n(0x124, 'label', kind='text'),
            0x125: _n(0x125, 'check', visible=False),
            0x126: _n(0x126, 'item1'),
            0x127: _n(0x127, 'label', kind='text'),
            0x128: _n(0x128, 'check', visible=False),
        }
        objs = {
            0x100: _o(0x100, 'components::Content', values={'_isFocused': False, '_isChildFocused': False}),
            0x110: _o(0x110, 'components.panels::MissionManagementNew', values={'_isFocused': False, '_isChildFocused': False}),
            0x120: _o(0x120, 'deprecated.elite.components::HUDPopup', values={}),
            0x122: _o(0x122, 'deprecated.core.components::List', values={'_isFocused': False}),
            0x123: _o(0x123, 'deprecated.elite.components::HUDPopupRadioButton', values={'_focused': False}),
            0x126: _o(0x126, 'deprecated.elite.components::HUDPopupRadioButton', values={'_focused': False}),
        }
        g_open = _FakeGraph(
            nodes, objs,
            {
                0x100: [nodes[0x110], nodes[0x120]],
                0x110: [],
                0x120: [nodes[0x121], nodes[0x122]],
                0x122: [nodes[0x123], nodes[0x126]],
                0x123: [nodes[0x124], nodes[0x125]],
                0x126: [nodes[0x127], nodes[0x128]],
            },
            {0x121: 'Set Navigation Filters', 0x124: 'Stars', 0x127: 'Asteroid Clusters'},
            refs_map={(ext_root['as3'], '_content'): objs[0x100]},
        )
        for lang, expected_chk, expected_pos in (
            ('ko', '선택 안 됨', '1번째'),
            ('en', 'unchecked', 'item 1'),
        ):
            with self.subTest(case='popup_open_unset_focus', lang=lang), use_language(lang):
                chosen = (
                    3, 'CockpitExternalPanelApp', 'cockpit_panel',
                    ROOT_PRIORITY['CockpitExternalPanelApp'][2], g_open, {'root': '0x50'}, ext_root,
                )
                with patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen):
                    snap = read_active_ui_focus(_FakeSession(), game=game, gui_focus=2)
                self.assertIsNotNone(snap)
                self.assertEqual(snap.popup_label, 'Set Navigation Filters')
                self.assertEqual(snap.texts, ('Stars', expected_chk))
                self.assertEqual(snap.focused_index, 0)
                spoken = format_ui_focus(snap)
                self.assertIn('Set Navigation Filters', spoken)
                self.assertIn('Stars', spoken)
                self.assertIn(expected_pos, spoken)
                self.assertNotIn('Transactions', spoken)

        # Case 2: Visible HUDPopup whose radio items have not mounted yet must return None
        # (for UIProvider fast settle retry) rather than speaking background Transactions ("항목 없음").
        g_mounting = _FakeGraph(
            nodes, objs,
            {
                0x100: [nodes[0x110], nodes[0x120]],
                0x110: [],
                0x120: [nodes[0x121], nodes[0x122]],
                0x122: [],
            },
            {0x121: 'Set Navigation Filters'},
            refs_map={(ext_root['as3'], '_content'): objs[0x100]},
        )
        with use_language('ko'):
            chosen_m = (
                3, 'CockpitExternalPanelApp', 'cockpit_panel',
                ROOT_PRIORITY['CockpitExternalPanelApp'][2], g_mounting, {'root': '0x50'}, ext_root,
            )
            with patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen_m):
                snap_m = read_active_ui_focus(_FakeSession(), game=game, gui_focus=2)
            self.assertIsNone(snap_m)

        # Case 3: Without an open HUDPopup, genuinely empty Transactions tab still uses empty-section fallback.
        g_empty_tab = _FakeGraph(
            nodes, objs,
            {0x100: [nodes[0x110]], 0x110: []},
            {},
            refs_map={(ext_root['as3'], '_content'): objs[0x100]},
        )
        for lang, expected_sec, expected_empty in (
            ('ko', 'Transactions', '항목 없음'),
            ('en', 'Transactions', 'No items'),
        ):
            with self.subTest(case='genuine_empty_tab', lang=lang), use_language(lang):
                chosen_e = (
                    3, 'CockpitExternalPanelApp', 'cockpit_panel',
                    ROOT_PRIORITY['CockpitExternalPanelApp'][2], g_empty_tab, {'root': '0x50'}, ext_root,
                )
                with patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen_e):
                    snap_e = read_active_ui_focus(_FakeSession(), game=game, gui_focus=2)
                self.assertIsNotNone(snap_e)
                self.assertEqual(snap_e.section_label, expected_sec)
                self.assertEqual(snap_e.texts, (expected_empty,))

    def test_remaining_stage2_subpanels_refuel_cartographics_sar_trade_shipshop_outfitting_news_cargo(self):
        # 1. StationContactApp RefuelPanel (progressBar + stats)
        rf_nodes = {
            0x01: _n(0x01, 'refuelPanel'),
            0x02: _n(0x02, 'progressBar', kind='text'),
            0x03: _n(0x03, 'stats'),
            0x04: _n(0x04, 'row'),
            0x05: _n(0x05, 'label', kind='text'),
            0x06: _n(0x06, 'value', kind='text'),
            0x10: _n(0x10, 'refuelAllBtn'),
            0x11: _n(0x11, 'labelField', kind='text'),
        }
        rf_objs = {
            0x01: _o(0x01, 'stationservices.components.layouts::RefuelPanel', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'core.components::Button', values={'_isFocused': True}),
        }
        rf_g = _FakeGraph(
            rf_nodes, rf_objs,
            {0x01: [rf_nodes[0x02], rf_nodes[0x03], rf_nodes[0x10]], 0x03: [rf_nodes[0x04]],
             0x04: [rf_nodes[0x05], rf_nodes[0x06]], 0x10: [rf_nodes[0x11]]},
            {0x02: '65%', 0x05: 'Fuel Cost', 0x06: '120 Cr', 0x11: 'Refuel All'},
        )
        rf_hit = _walk_focus_tree(rf_g, rf_nodes[0x01], root_class='StationContactApp')
        self.assertEqual(rf_hit['texts'], ('Refuel All',))
        self.assertIn('65%', rf_hit['description'])
        self.assertIn('Fuel Cost: 120 Cr', rf_hit['description'])

        # 2. CartographicsAftermathLayout + SearchAndRescuePanel + JurisdictionPanel + VehicleRestockPanel
        ca_nodes = {
            0x01: _n(0x01, 'aftermath'),
            0x02: _n(0x02, 'panel'),
            0x03: _n(0x03, 'row'),
            0x04: _n(0x04, 'label', kind='text'),
            0x05: _n(0x05, 'value', kind='text'),
            0x10: _n(0x10, 'closeBtn'),
            0x11: _n(0x11, 'labelField', kind='text'),
        }
        ca_objs = {
            0x01: _o(0x01, 'stationservices.components.layouts::CartographicsAftermathLayout', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'core.components::Button', values={'_isFocused': True}),
        }
        ca_g = _FakeGraph(
            ca_nodes, ca_objs,
            {0x01: [ca_nodes[0x02], ca_nodes[0x10]], 0x02: [ca_nodes[0x03]], 0x03: [ca_nodes[0x04], ca_nodes[0x05]], 0x10: [ca_nodes[0x11]]},
            {0x04: 'First Discovery Bonus', 0x05: '45,000 Cr', 0x11: 'Continue'},
        )
        ca_hit = _walk_focus_tree(ca_g, ca_nodes[0x01], root_class='StationContactApp')
        self.assertEqual(ca_hit['texts'], ('Continue',))
        self.assertIn('First Discovery Bonus: 45,000 Cr', ca_hit['description'])

        sar_nodes = {
            0x01: _n(0x01, 'sar'),
            0x02: _n(0x02, 'title', kind='text'),
            0x03: _n(0x03, 'description', kind='text'),
            0x04: _n(0x04, 'offloadButton'),
            0x05: _n(0x05, 'labelField', kind='text'),
        }
        sar_objs = {
            0x01: _o(0x01, 'stationservices.components.layouts::SearchAndRescuePanel', values={'_isChildFocused': True}),
            0x04: _o(0x04, 'core.components::Button', values={'_isFocused': True}),
        }
        sar_g = _FakeGraph(
            sar_nodes, sar_objs,
            {0x01: [sar_nodes[0x02], sar_nodes[0x03], sar_nodes[0x04]], 0x04: [sar_nodes[0x05]]},
            {0x02: 'Occupied Escape Pod', 0x03: 'Hand in salvaged escape pods for reward.', 0x05: 'Turn In'},
        )
        sar_hit = _walk_focus_tree(sar_g, sar_nodes[0x01], root_class='StationContactApp')
        self.assertIn('Occupied Escape Pod', sar_hit['description'])

        # 3. MissionBoardApp PassengerHubPanel + PassengerShipInfo, PassengerProfilePopup, AcceptMissionPopup, MissionDepotButton, MissionRewardPanel
        ph_nodes = {
            0x01: _n(0x01, 'boardSelection'),
            0x02: _n(0x02, 'passengerShipInfo'),
            0x03: _n(0x03, 'economySeats', kind='text'),
            0x10: _n(0x10, 'passengerHubPanel'),
            0x11: _n(0x11, 'bulkButton'),
            0x12: _n(0x12, 'labelField', kind='text'),
        }
        ph_objs = {
            0x01: _o(0x01, 'components.NewMissionBoard::MissionBoardSelection', values={'_isChildFocused': True}),
            0x02: _o(0x02, 'components.PassengerLounge::PassengerShipInfo'),
            0x10: _o(0x10, 'components.PassengerLounge::PassengerHubPanel', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'core.components::Button', values={'_isFocused': True}),
        }
        ph_g = _FakeGraph(
            ph_nodes, ph_objs,
            {0x01: [ph_nodes[0x02], ph_nodes[0x10]], 0x02: [ph_nodes[0x03]], 0x10: [ph_nodes[0x11]], 0x11: [ph_nodes[0x12]]},
            {0x03: 'Economy: 16', 0x12: 'Transport Missions'},
        )
        ph_hit = _walk_focus_tree(ph_g, ph_nodes[0x01], root_class='MissionBoardApp')
        self.assertEqual(ph_hit['texts'], ('Transport Missions',))
        self.assertIn('Economy: 16', ph_hit['description'])

        pp_nodes = {
            0x01: _n(0x01, 'passengerProfilePopup'),
            0x02: _n(0x02, 'title', kind='text'),
            0x03: _n(0x03, 'traitsList'),
            0x04: _n(0x04, 'tr1', kind='text'),
            0x05: _n(0x05, 'closeButton'),
            0x06: _n(0x06, 'tf', kind='text'),
        }
        pp_objs = {
            0x01: _o(0x01, 'components.NewMissionBoard.components::PassengerProfilePopup', values={'_isChildFocused': True}),
            0x05: _o(0x05, 'core.components::Button', values={'_isFocused': True}),
        }
        pp_g = _FakeGraph(
            pp_nodes, pp_objs,
            {0x01: [pp_nodes[0x02], pp_nodes[0x03], pp_nodes[0x05]], 0x03: [pp_nodes[0x04]], 0x05: [pp_nodes[0x06]]},
            {0x02: 'Rich Tourist', 0x04: 'Secretive', 0x06: 'Close'},
        )
        pp_hit = _walk_focus_tree(pp_g, pp_nodes[0x01], root_class='MissionBoardApp')
        self.assertIn('Rich Tourist', pp_hit['description'])
        self.assertIn('Secretive', pp_hit['description'])

        # 4. TradeCargoMenu2App sibling marketInfo (GeneralMarketInfo)
        tm_nodes = {
            0x01: _n(0x01, 'content'),
            0x10: _n(0x10, 'marketContainer'),
            0x11: _n(0x11, 'row0'),
            0x12: _n(0x12, 'labelField', kind='text'),
            0x20: _n(0x20, 'marketInfo'),
            0x21: _n(0x21, 'generalMarketInfo'),
            0x22: _n(0x22, 'profitItem', kind='text'),
            0x23: _n(0x23, 'warningInfo', kind='text'),
        }
        tm_objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'core.components::VBox', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'components.itemRenderers::CommodityRow', values={'_isFocused': True}),
            0x20: _o(0x20, 'components::MarketInfoContainer'),
            0x21: _o(0x21, 'components::GeneralMarketInfo'),
        }
        tm_g = _FakeGraph(
            tm_nodes, tm_objs,
            {0x01: [tm_nodes[0x10], tm_nodes[0x20]], 0x10: [tm_nodes[0x11]], 0x11: [tm_nodes[0x12]],
             0x20: [tm_nodes[0x21]], 0x21: [tm_nodes[0x22], tm_nodes[0x23]]},
            {0x12: 'Gold', 0x22: '+1,250 Cr profit', 0x23: 'Illicit cargo in nearby system'},
        )
        tm_hit = _walk_focus_tree(tm_g, tm_nodes[0x01], root_class='TradeCargoMenu2App')
        self.assertEqual(tm_hit['texts'], ('Gold',))
        self.assertIn('+1,250 Cr profit', tm_hit['description'])
        self.assertIn('Illicit cargo', tm_hit['description'])

        # 5. ShipShop2App RemoteShipPanel + SellShipPanel
        ss_nodes = {
            0x01: _n(0x01, 'shipBrowserScreen'),
            0x02: _n(0x02, 'remoteShipPanel'),
            0x03: _n(0x03, 'systemLabel', kind='text'),
            0x04: _n(0x04, 'transferCostLabel', kind='text'),
            0x05: _n(0x05, 'transferTimeLabel', kind='text'),
            0x06: _n(0x06, 'sellShipPanel'),
            0x07: _n(0x07, 'shipValueLabel', kind='text'),
            0x10: _n(0x10, 'shipBtn'),
            0x11: _n(0x11, 'labelField', kind='text'),
        }
        ss_objs = {
            0x01: _o(0x01, 'screens::ShipBrowserScreen', values={'_isChildFocused': True}),
            0x02: _o(0x02, 'components::RemoteShipPanel'),
            0x06: _o(0x06, 'components::SellShipPanel'),
            0x10: _o(0x10, 'core.components::Button', values={'_isFocused': True}),
        }
        ss_g = _FakeGraph(
            ss_nodes, ss_objs,
            {0x01: [ss_nodes[0x02], ss_nodes[0x06], ss_nodes[0x10]],
             0x02: [ss_nodes[0x03], ss_nodes[0x04], ss_nodes[0x05]],
             0x06: [ss_nodes[0x07]], 0x10: [ss_nodes[0x11]]},
            {0x03: 'Dromi', 0x04: '1,200 Cr', 0x05: '00:05:00', 0x07: 'Sell value 28,000 Cr', 0x11: 'Hauler'},
        )
        ss_hit = _walk_focus_tree(ss_g, ss_nodes[0x01], root_class='ShipShop2App')
        self.assertEqual(ss_hit['texts'], ('Hauler',))
        self.assertIn('Dromi', ss_hit['description'])
        self.assertIn('1,200 Cr', ss_hit['description'])
        self.assertIn('Sell value 28,000 Cr', ss_hit['description'])

        # 6. Outfitting3App EquippedItemPopup + StoreMultiplePopup
        eq_nodes = {
            0x01: _n(0x01, 'equippedItemPopup'),
            0x02: _n(0x02, 'tooltipLabel', kind='text'),
            0x03: _n(0x03, 'warning1', kind='text'),
            0x04: _n(0x04, 'warning2', kind='text'),
            0x10: _n(0x10, 'sellButton'),
        }
        eq_objs = {
            0x01: _o(0x01, 'popups::EquippedItemPopup', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'core.components::Button', values={'_isFocused': True}),
        }
        eq_g = _FakeGraph(eq_nodes, eq_objs, {0x01: [eq_nodes[0x02], eq_nodes[0x03], eq_nodes[0x04], eq_nodes[0x10]], 0x10: []},
                          {0x02: 'Sell Module', 0x03: 'Engineered modifications will be lost', 0x04: 'Core slot replaced with 1E'})
        eq_hit = _walk_focus_tree(eq_g, eq_nodes[0x01], root_class='Outfitting3App')
        self.assertEqual(eq_hit['texts'], ('Sell Module',))
        self.assertIn('Engineered modifications will be lost', eq_hit['description'])
        self.assertIn('Core slot replaced with 1E', eq_hit['description'])

        sm_nodes = {
            0x01: _n(0x01, 'storeMultiple'),
            0x02: _n(0x02, 'notification', kind='text'),
            0x03: _n(0x03, 'storeButton'),
            0x04: _n(0x04, 'tf', kind='text'),
        }
        sm_objs = {
            0x01: _o(0x01, 'popups::StoreMultiplePopup', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'core.components::Button', values={'_isFocused': True}),
        }
        sm_g = _FakeGraph(sm_nodes, sm_objs, {0x01: [sm_nodes[0x02], sm_nodes[0x03]], 0x03: [sm_nodes[0x04]]},
                          {0x02: '3 modules selected for storage', 0x04: 'Store Selected'})
        sm_hit = _walk_focus_tree(sm_g, sm_nodes[0x01], root_class='Outfitting3App')
        self.assertIn('3 modules selected', sm_hit['description'])

        # 7. StationMenu2App NewsBoardLayout + CockpitInternalPanelApp CargoTransferSwitchPopup & CargoTransferPopup
        nb_nodes = {
            0x01: _n(0x01, 'newsBoard'),
            0x02: _n(0x02, 'headline', kind='text'),
            0x03: _n(0x03, 'body', kind='text'),
            0x10: _n(0x10, 'scrollBox'),
        }
        nb_objs = {
            0x01: _o(0x01, 'stationservices.components.layouts::NewsBoardLayout', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'core.components::ScrollPane', values={'_isFocused': True}),
        }
        nb_g = _FakeGraph(nb_nodes, nb_objs, {0x01: [nb_nodes[0x02], nb_nodes[0x03], nb_nodes[0x10]], 0x10: []},
                          {0x02: 'Matet Security Report', 0x03: 'Local authorities report calm shipping lanes this week.'})
        nb_hit = _walk_focus_tree(nb_g, nb_nodes[0x01], root_class='StationMenu2App')
        self.assertIn('Matet Security Report', nb_hit['texts'])
        self.assertIn('calm shipping lanes', nb_hit['description'])

        ct_nodes = {
            0x01: _n(0x01, 'cargoTransferPopup'),
            0x02: _n(0x02, 'leftHeader', kind='text'),
            0x03: _n(0x03, 'rightHeader', kind='text'),
            0x04: _n(0x04, 'toggleTooltip', kind='text'),
            0x05: _n(0x05, 'transferBtn'),
        }
        ct_objs = {
            0x01: _o(0x01, 'components.cargo::CargoTransferPopup', values={'_isChildFocused': True}),
            0x05: _o(0x05, 'core.components::Button', values={'_isFocused': True}),
        }
        ct_g = _FakeGraph(ct_nodes, ct_objs, {0x01: [ct_nodes[0x02], ct_nodes[0x03], ct_nodes[0x04], ct_nodes[0x05]], 0x05: []},
                          {0x02: 'Ship Cargo 4/8', 0x03: 'SRV Cargo 0/2', 0x04: 'Transfer to SRV'})
        ct_hit = _walk_focus_tree(ct_g, ct_nodes[0x01], root_class='CockpitInternalPanelApp')
        self.assertEqual(ct_hit['texts'], ('Transfer to SRV',))
        self.assertIn('Ship Cargo 4/8', ct_hit['description'])
        self.assertIn('SRV Cargo 0/2', ct_hit['description'])

        sw_nodes = {
            0x01: _n(0x01, 'switchPopup'),
            0x02: _n(0x02, 'titleLabel', kind='text'),
            0x03: _n(0x03, 'descriptionLabel', kind='text'),
            0x04: _n(0x04, 'confirmButton'),
            0x05: _n(0x05, 'tf', kind='text'),
        }
        sw_objs = {
            0x01: _o(0x01, 'components.cargo::CargoTransferSwitchPopup', values={'_isChildFocused': True}),
            0x04: _o(0x04, 'core.components::Button', values={'_isFocused': True}),
        }
        sw_g = _FakeGraph(sw_nodes, sw_objs, {0x01: [sw_nodes[0x02], sw_nodes[0x03], sw_nodes[0x04]], 0x04: [sw_nodes[0x05]]},
                          {0x02: 'Switch Transfer Mode', 0x03: 'Unsaved cargo allocations will be reset.', 0x05: 'Confirm'})
        sw_hit = _walk_focus_tree(sw_g, sw_nodes[0x01], root_class='CockpitInternalPanelApp')
        self.assertEqual(sw_hit['texts'], ('Confirm',))
        self.assertIn('Switch Transfer Mode', sw_hit['description'])
        self.assertIn('Unsaved cargo allocations', sw_hit['description'])

    def test_station_menu_contacts_popup_routes_through_station_contact_context(self):
        # 1. StationMenu2App.contactsPopup -> BasicPanel.header + SurrenderSubPanel detention warning
        nodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'contactsPopup'),
            0x03: _n(0x03, 'panel'),
            0x04: _n(0x04, 'header'),
            0x05: _n(0x05, 'titleField', kind='text'),
            0x06: _n(0x06, 'subtitleField', kind='text'),
            0x07: _n(0x07, 'surrender'),
            0x08: _n(0x08, 'factionName', kind='text'),
            0x09: _n(0x09, 'bountyLabel', kind='text'),
            0x0A: _n(0x0A, 'surrenderInfoLoc', kind='text'),
            0x0B: _n(0x0B, 'confirmBtn'),
            0x0C: _n(0x0C, 'labelField', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x02: _o(0x02, 'stationservices.components::StationContactPopup', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'stationservices.components::BasicPanel', values={'_isChildFocused': True}),
            0x04: _o(0x04, 'stationservices.components::PanelHeader'),
            0x07: _o(0x07, 'stationservices.components.layouts::SurrenderSubPanel', values={'_isChildFocused': True}),
            0x0B: _o(0x0B, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [nodes[0x02]],
                0x02: [nodes[0x03]],
                0x03: [nodes[0x04], nodes[0x07]],
                0x04: [nodes[0x05], nodes[0x06]],
                0x07: [nodes[0x08], nodes[0x09], nodes[0x0A], nodes[0x0B]],
                0x0B: [nodes[0x0C]],
            },
            {
                0x05: 'AUTHORITY CONTACT',
                0x06: 'HAND YOURSELF IN',
                0x08: 'Pilots Federation',
                0x09: '1,200 Cr',
                0x0A: 'You will be deported to a detention centre.',
                0x0C: 'Surrender',
            },
        )
        hit = _walk_focus_tree(g, nodes[0x01], root_class='StationMenu2App')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['section_label'], 'AUTHORITY CONTACT, HAND YOURSELF IN')
        self.assertEqual(hit['texts'], ('Surrender',))
        self.assertIn('Pilots Federation', hit['description'])
        self.assertIn('1,200 Cr', hit['description'])
        self.assertIn('detention centre', hit['description'])

        # 2. StationMenu2App.contactsPopup -> SearchAndRescuePanel title/description
        sar_nodes = {
            0x10: _n(0x10, 'contactsPopup'),
            0x11: _n(0x11, 'sarPanel'),
            0x12: _n(0x12, 'title', kind='text'),
            0x13: _n(0x13, 'description', kind='text'),
            0x14: _n(0x14, 'handInBtn'),
            0x15: _n(0x15, 'tf', kind='text'),
        }
        sar_objs = {
            0x10: _o(0x10, 'stationservices.components::StationContactPopup', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'stationservices.components.layouts::SearchAndRescuePanel', values={'_isChildFocused': True}),
            0x14: _o(0x14, 'stationservices.components.ItemRenderers::ContactButton', values={'_isFocused': True, '_enabled': True}),
        }
        sar_g = _FakeGraph(
            sar_nodes, sar_objs,
            {0x10: [sar_nodes[0x11]], 0x11: [sar_nodes[0x12], sar_nodes[0x13], sar_nodes[0x14]], 0x14: [sar_nodes[0x15]]},
            {0x12: 'Search and Rescue', 0x13: 'Hand in escape pods and black boxes.', 0x15: 'Occupied Escape Pod'},
        )
        sar_hit = _walk_focus_tree(sar_g, sar_nodes[0x10], root_class='StationMenu2App')
        self.assertEqual(sar_hit['texts'], ('Occupied Escape Pod',))
        self.assertIn('Search and Rescue', sar_hit['description'])
        self.assertIn('escape pods', sar_hit['description'])

    def test_shared_slider_stepper_and_combobox_subclasses(self):
        # 1. SliderItemRenderer (_currValue + sibling label), NavSlider (_currValue + _label), SliderOption (_value + text fallback)
        sl_nodes = {
            0x01: _n(0x01, 'row'),
            0x02: _n(0x02, 'rowLabel', kind='text'),
            0x03: _n(0x03, 'sliderItem'),
        }
        sl_objs = {
            0x01: _o(0x01, 'core.components::HBox', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'frontend.components::SliderItemRenderer',
                     values={'_isFocused': True, '_currValue': 0.75, '_minValue': 0.0, '_maxValue': 1.0}),
        }
        sl_g = _FakeGraph(sl_nodes, sl_objs, {0x01: [sl_nodes[0x02], sl_nodes[0x03]], 0x03: []}, {0x02: 'Master Volume'})
        sl_hit = _walk_focus_tree(sl_g, sl_nodes[0x01], root_class='OptionScreen2App')
        self.assertEqual(sl_hit['texts'], ('Master Volume', '75%'))

        ns_nodes = {0x10: _n(0x10, 'navSlider')}
        ns_objs = {
            0x10: _o(0x10, 'components.itemRenderers::NavSlider',
                     values={'_isFocused': True, '_currValue': 32.0, '_minValue': 0.0, '_maxValue': 64.0, '_label': 'Cargo Mass'}),
        }
        ns_g = _FakeGraph(ns_nodes, ns_objs, {0x10: []}, {})
        ns_hit = _walk_focus_tree(ns_g, ns_nodes[0x10], root_class='MapUIApp')
        self.assertEqual(ns_hit['texts'], ('Cargo Mass', '32 (50%)'))

        so_nodes = {0x20: _n(0x20, 'sliderOpt'), 0x21: _n(0x21, 'label', kind='text')}
        so_objs = {
            0x20: _o(0x20, 'components.options::SliderOption',
                     values={'_isFocused': True, '_value': 0.4, '_minValue': 0.0, '_maxValue': 1.0}),
        }
        so_g = _FakeGraph(so_nodes, so_objs, {0x20: [so_nodes[0x21]]}, {0x21: 'Interface Brightness'})
        so_hit = _walk_focus_tree(so_g, so_nodes[0x20], root_class='CockpitInternalPanelApp')
        self.assertEqual(so_hit['texts'], ('Interface Brightness', '40%'))

        # SliderOption with neither _currValue nor _value falls back cleanly to visible text children.
        so_objs[0x20]['values'] = {'_isFocused': True}
        so_hit_fb = _walk_focus_tree(so_g, so_nodes[0x20], root_class='CockpitInternalPanelApp')
        self.assertEqual(so_hit_fb['texts'], ('Interface Brightness',))

        # 2. DataStepper (labelField + _currIndex fallback KO/EN), LabelStepper (_labelOverride), DoubleLabelNumericStepper (headerLabel + labelField / numeric)
        ds_nodes = {0x30: _n(0x30, 'dataStepper'), 0x31: _n(0x31, 'labelField', kind='text')}
        ds_objs = {0x30: _o(0x30, 'components.elements::DataStepper', values={'_isFocused': True, '_currIndex': 2.0})}
        ds_g = _FakeGraph(ds_nodes, ds_objs, {0x30: [ds_nodes[0x31]]}, {0x31: 'Wavy Hair'})
        ds_hit = _walk_focus_tree(ds_g, ds_nodes[0x30], root_class='AvatarEditorApp')
        self.assertEqual(ds_hit['texts'], ('Wavy Hair',))

        ds_g_idx = _FakeGraph({0x30: ds_nodes[0x30]}, ds_objs, {0x30: []}, {})
        with use_language('ko'):
            self.assertEqual(_walk_focus_tree(ds_g_idx, ds_nodes[0x30], root_class='AvatarEditorApp')['texts'], ('3번째',))
        with use_language('en'):
            self.assertEqual(_walk_focus_tree(ds_g_idx, ds_nodes[0x30], root_class='AvatarEditorApp')['texts'], ('item 3',))

        ls_nodes = {0x40: _n(0x40, 'labelStepper'), 0x41: _n(0x41, 'headerLabel', kind='text')}
        ls_objs = {
            0x40: _o(0x40, 'squadrons.components::LabelStepper',
                     values={'_isFocused': True, '_labelOverride': 'Unlimited', '_maxValue': 100.0}),
        }
        ls_g = _FakeGraph(ls_nodes, ls_objs, {0x40: [ls_nodes[0x41]]}, {0x41: 'Withdrawal Limit'})
        ls_hit = _walk_focus_tree(ls_g, ls_nodes[0x40], root_class='Squadrons2App')
        self.assertEqual(ls_hit['texts'], ('Withdrawal Limit', 'Unlimited'))

        dls_nodes = {0x45: _n(0x45, 'dblStepper'), 0x46: _n(0x46, 'headerLabel', kind='text'), 0x47: _n(0x47, 'labelField', kind='text')}
        dls_objs = {
            0x45: _o(0x45, 'squadrons.components::DoubleLabelNumericStepper',
                     values={'_isFocused': True, '_currValue': 5.0, '_maxValue': 25.0}),
        }
        dls_g = _FakeGraph(dls_nodes, dls_objs, {0x45: [dls_nodes[0x46], dls_nodes[0x47]]}, {0x46: 'Tax Rate', 0x47: '5%'})
        dls_hit = _walk_focus_tree(dls_g, dls_nodes[0x45], root_class='Squadrons2App')
        self.assertEqual(dls_hit['texts'], ('Tax Rate', '5%'))

        # 3. ComboBox / ComboBoxItemRenderer: _menuVisible -> expanded + _defaultPrompt fallback
        cb_nodes = {0x50: _n(0x50, 'combo')}
        cb_objs = {
            0x50: _o(0x50, 'frontend.components::ComboBoxItemRenderer',
                     values={'_isFocused': True, '_menuVisible': True, '_defaultPrompt': 'Select Preset'}),
        }
        cb_g = _FakeGraph(cb_nodes, cb_objs, {0x50: []}, {})
        cb_hit = _walk_focus_tree(cb_g, cb_nodes[0x50], root_class='OptionScreen2App')
        self.assertEqual(cb_hit['texts'], ('Select Preset',))
        self.assertTrue(cb_hit['expanded'])

        cb_objs[0x50]['values'] = {'_isFocused': True, 'core.components:ComboBox::_menuVisible': False, '_defaultPrompt': 'Select Preset'}
        cb_hit_closed = _walk_focus_tree(cb_g, cb_nodes[0x50], root_class='OptionScreen2App')
        self.assertFalse(cb_hit_closed['expanded'])
        snap_cb = UIFocusSnapshot(
            screen_kind='options', root_class='OptionScreen2App', screen_label='Options',
            section_name=None, section_label=None, popup_label=None,
            control_name='combo', control_class='frontend.components::ComboBoxItemRenderer',
            texts=cb_hit_closed['texts'], expanded=cb_hit_closed['expanded'],
        )
        with use_language('ko'):
            self.assertIn('접힘', format_ui_focus(snap_cb))
        with use_language('en'):
            self.assertIn('collapsed', format_ui_focus(snap_cb))

    def test_linear_focus_input_handler_containers_and_unpruned_fallback(self):
        # 1. PopUp (inputHandler) with HUDPopupRadioButton checkbox state + fallback when handler is None
        p_nodes = {
            0x01: _n(0x01, 'popup'),
            0x02: _n(0x02, 'title', kind='text'),
            0x03: _n(0x03, 'item0'),
            0x04: _n(0x04, 'label', kind='text'),
            0x05: _n(0x05, 'check', visible=True),
            0x06: _n(0x06, 'item1'),
            0x07: _n(0x07, 'label', kind='text'),
        }
        ih_p = {'as3': 0x9001}
        p_objs = {
            0x01: _o(0x01, 'components.popup::PopUp'),
            0x03: _o(0x03, 'deprecated.elite.components::HUDPopupRadioButton'),
            0x06: _o(0x06, 'core.components::Button', values={'_isFocused': True}),
        }
        p_g = _FakeGraph(
            p_nodes, p_objs,
            {0x01: [p_nodes[0x02], p_nodes[0x03], p_nodes[0x06]], 0x03: [p_nodes[0x04], p_nodes[0x05]], 0x06: [p_nodes[0x07]]},
            {0x02: 'Synthesis', 0x04: 'Basic Ammo', 0x07: 'Premium Ammo'},
            refs_map={(p_objs[0x01]['as3'], 'inputHandler'): ih_p, (ih_p['as3'], '_focusedItem'): p_objs[0x03]},
        )
        with use_language('en'):
            p_hit = _walk_focus_tree(p_g, p_nodes[0x01], root_class='CockpitInternalPanelApp')
            self.assertEqual(p_hit['popup_label'], 'Synthesis')
            self.assertEqual(p_hit['texts'], ('Basic Ammo', 'checked'))
        # When inputHandler._focusedItem is None, PopUp MUST NOT prune normal _isFocused child recursion!
        p_g_fb = _FakeGraph(
            p_nodes, p_objs,
            {0x01: [p_nodes[0x02], p_nodes[0x03], p_nodes[0x06]], 0x03: [p_nodes[0x04], p_nodes[0x05]], 0x06: [p_nodes[0x07]]},
            {0x02: 'Synthesis', 0x04: 'Basic Ammo', 0x07: 'Premium Ammo'},
            refs_map={},
        )
        p_hit_fb = _walk_focus_tree(p_g_fb, p_nodes[0x01], root_class='CockpitInternalPanelApp')
        self.assertEqual(p_hit_fb['texts'], ('Premium Ammo',))

        # 2. ModuleManagementPopup (_inputHandler) reads moduleLabel + moduleSubLabel & preserves _selected; falls back cleanly
        mm_nodes = {
            0x10: _n(0x10, 'modulePopUp'),
            0x11: _n(0x11, 'moduleLabel', kind='text'),
            0x12: _n(0x12, 'moduleSubLabel', kind='text'),
            0x13: _n(0x13, 'list'),
            0x14: _n(0x14, 'btn0'),
            0x15: _n(0x15, 'labelField', kind='text'),
            0x16: _n(0x16, 'btn1'),
            0x17: _n(0x17, 'labelField', kind='text'),
        }
        ih_mm = {'as3': 0x9002}
        mm_objs = {
            0x10: _o(0x10, 'components.popup::ModuleManagementPopup'),
            0x13: _o(0x13, 'deprecated.core.components::List'),
            0x14: _o(0x14, 'components.popup::ModulePopUpButton', values={'_selected': True}),
            0x16: _o(0x16, 'components.popup::ModulePopUpButton', values={'_isFocused': True}),
        }
        mm_g = _FakeGraph(
            mm_nodes, mm_objs,
            {
                0x10: [mm_nodes[0x11], mm_nodes[0x12], mm_nodes[0x13]],
                0x13: [mm_nodes[0x14], mm_nodes[0x16]],
                0x14: [mm_nodes[0x15]],
                0x16: [mm_nodes[0x17]],
            },
            {0x11: 'Pulse Laser', 0x12: 'Class 1E', 0x15: 'Active', 0x17: 'Repair'},
            refs_map={(mm_objs[0x10]['as3'], '_inputHandler'): ih_mm, (ih_mm['as3'], '_focusedItem'): mm_objs[0x14]},
        )
        mm_hit = _walk_focus_tree(mm_g, mm_nodes[0x10], root_class='CockpitInternalPanelApp')
        self.assertEqual(mm_hit['popup_label'], 'Pulse Laser, Class 1E')
        self.assertEqual(mm_hit['texts'], ('Active',))
        self.assertTrue(mm_hit['toggled'])

        mm_g_fb = _FakeGraph(
            mm_nodes, mm_objs,
            {
                0x10: [mm_nodes[0x11], mm_nodes[0x12], mm_nodes[0x13]],
                0x13: [mm_nodes[0x14], mm_nodes[0x16]],
                0x14: [mm_nodes[0x15]],
                0x16: [mm_nodes[0x17]],
            },
            {0x11: 'Pulse Laser', 0x12: 'Class 1E', 0x15: 'Active', 0x17: 'Repair'},
            refs_map={},
        )
        mm_hit_fb = _walk_focus_tree(mm_g_fb, mm_nodes[0x10], root_class='CockpitInternalPanelApp')
        self.assertEqual(mm_hit_fb['popup_label'], 'Pulse Laser, Class 1E')
        self.assertEqual(mm_hit_fb['texts'], ('Repair',))

        # 3. RefineryBinsPanel (_focusInputHandler) & HorizontalScrollingList (_ListLinearFocusInputHandler)
        rb_nodes = {
            0x20: _n(0x20, 'refineryBins'),
            0x21: _n(0x21, 'bin0'),
            0x22: _n(0x22, 'name', kind='text'),
            0x23: _n(0x23, 'pct', kind='text'),
            0x24: _n(0x24, 'bin1'),
            0x25: _n(0x25, 'name', kind='text'),
        }
        ih_rb = {'as3': 0x9003}
        rb_objs = {
            0x20: _o(0x20, 'components.cargo::RefineryBinsPanel'),
            0x21: _o(0x21, 'components.cargo::RefineryBinItem'),
            0x24: _o(0x24, 'components.cargo::RefineryBinItem', values={'_isFocused': True}),
        }
        rb_g = _FakeGraph(
            rb_nodes, rb_objs,
            {0x20: [rb_nodes[0x21], rb_nodes[0x24]], 0x21: [rb_nodes[0x22], rb_nodes[0x23]], 0x24: [rb_nodes[0x25]]},
            {0x22: 'Gold', 0x23: '75%', 0x25: 'Silver'},
            refs_map={(rb_objs[0x20]['as3'], '_focusInputHandler'): ih_rb, (ih_rb['as3'], '_focusedItem'): rb_objs[0x21]},
        )
        rb_hit = _walk_focus_tree(rb_g, rb_nodes[0x20], root_class='CockpitInternalPanelApp')
        self.assertIsNone(rb_hit['popup_label'])
        self.assertEqual(rb_hit['texts'], ('Gold', '75%'))

        hs_nodes = {
            0x30: _n(0x30, 'hList'),
            0x31: _n(0x31, 'opt0'),
            0x32: _n(0x32, 'tf', kind='text'),
            0x33: _n(0x33, 'opt1'),
            0x34: _n(0x34, 'tf', kind='text'),
        }
        ih_hs = {'as3': 0x9004}
        hs_objs = {
            0x30: _o(0x30, 'components::HorizontalScrollingList'),
            0x31: _o(0x31, 'core.components::Button'),
            0x33: _o(0x33, 'core.components::Button', values={'_isFocused': True}),
        }
        hs_g = _FakeGraph(
            hs_nodes, hs_objs,
            {0x30: [hs_nodes[0x31], hs_nodes[0x33]], 0x31: [hs_nodes[0x32]], 0x33: [hs_nodes[0x34]]},
            {0x32: 'Enabled', 0x34: 'Disabled'},
            refs_map={(hs_objs[0x30]['as3'], '_ListLinearFocusInputHandler'): ih_hs, (ih_hs['as3'], '_focusedItem'): hs_objs[0x31]},
        )
        hs_hit = _walk_focus_tree(hs_g, hs_nodes[0x30], root_class='CockpitInternalPanelApp')
        self.assertEqual(hs_hit['texts'], ('Enabled',))
        self.assertEqual(hs_hit['focused_index'], 0)

        hs_g_fb = _FakeGraph(
            hs_nodes, hs_objs,
            {0x30: [hs_nodes[0x31], hs_nodes[0x33]], 0x31: [hs_nodes[0x32]], 0x33: [hs_nodes[0x34]]},
            {0x32: 'Enabled', 0x34: 'Disabled'},
            refs_map={},
        )
        hs_hit_fb = _walk_focus_tree(hs_g_fb, hs_nodes[0x30], root_class='CockpitInternalPanelApp')
        self.assertEqual(hs_hit_fb['texts'], ('Disabled',))

    def test_help_popup_app_and_landing_popup_app_extractors(self):
        for lang in ('ko', 'en'):
            with use_language(lang):
                self.assertEqual(ROOT_PRIORITY['HelpPopupApp'], (1, 'dialog_overlay', 'Help Popup'))

        # 1. HelpPopupApp: headerLabel, helpTextTitle, helpTextLabel, pageIndexLabel on focused nextButton
        hp_nodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'headerLabel', kind='text'),
            0x03: _n(0x03, 'helpTextTitle', kind='text'),
            0x04: _n(0x04, 'helpTextLabel', kind='text'),
            0x05: _n(0x05, 'pageIndexLabel', kind='text'),
            0x06: _n(0x06, 'nextButton'),
            0x07: _n(0x07, 'tf', kind='text'),
        }
        hp_objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x06: _o(0x06, 'components::HelpButton', values={'_isFocused': True, '_enabled': True}),
        }
        hp_g = _FakeGraph(
            hp_nodes, hp_objs,
            {0x01: [hp_nodes[0x02], hp_nodes[0x03], hp_nodes[0x04], hp_nodes[0x05], hp_nodes[0x06]], 0x06: [hp_nodes[0x07]]},
            {
                0x02: 'COLONISATION HELP',
                0x03: 'Claiming a System',
                0x04: 'Deploy a beacon to begin building a starport.',
                0x05: '1 / 4',
                0x07: 'Next',
            },
        )
        hp_hit = _walk_focus_tree(hp_g, hp_nodes[0x01], root_class='HelpPopupApp')
        self.assertEqual(hp_hit['section_label'], 'COLONISATION HELP')
        self.assertEqual(hp_hit['popup_label'], 'Claiming a System')
        self.assertEqual(hp_hit['texts'], ('Next',))
        self.assertIn('1 / 4', hp_hit['description'])
        self.assertIn('Deploy a beacon', hp_hit['description'])

        # 2. LandingPopupApp -> components::LandingPopup
        lp_nodes = {
            0x10: _n(0x10, 'content'),
            0x11: _n(0x11, 'landingPopup'),
            0x12: _n(0x12, 'mode', kind='text'),
            0x13: _n(0x13, 'matchmakingType', kind='text'),
            0x14: _n(0x14, 'desc', kind='text'),
            0x15: _n(0x15, 'commanderName', kind='text'),
            0x16: _n(0x16, 'commanderRank', kind='text'),
            0x17: _n(0x17, 'shipName', kind='text'),
            0x18: _n(0x18, 'shipType', kind='text'),
            0x19: _n(0x19, 'crimeDescLabel', kind='text'),
            0x1A: _n(0x1A, 'popup'),
            0x1B: _n(0x1B, 'continueButton'),
            0x1C: _n(0x1C, 'tf', kind='text'),
        }
        lp_objs = {
            0x10: _o(0x10, 'components::Content', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'components::LandingPopup', values={'_isChildFocused': True}),
            0x1A: _o(0x1A, 'core.components::VBox', values={'_isChildFocused': True}),
            0x1B: _o(0x1B, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        lp_g = _FakeGraph(
            lp_nodes, lp_objs,
            {
                0x10: [lp_nodes[0x11]],
                0x11: [lp_nodes[0x12], lp_nodes[0x13], lp_nodes[0x14], lp_nodes[0x15], lp_nodes[0x16],
                       lp_nodes[0x17], lp_nodes[0x18], lp_nodes[0x19], lp_nodes[0x1A]],
                0x1A: [lp_nodes[0x1B]],
                0x1B: [lp_nodes[0x1C]],
            },
            {
                0x12: 'Open Play',
                0x13: 'Solo Session',
                0x14: 'Welcome back to the galaxy.',
                0x15: 'CMDR Tester',
                0x16: 'Harmless',
                0x17: 'Starlight',
                0x18: 'Sidewinder',
                0x19: 'Clean status',
                0x1C: 'Continue',
            },
        )
        lp_hit = _walk_focus_tree(lp_g, lp_nodes[0x10], root_class='LandingPopupApp')
        self.assertEqual(lp_hit['section_label'], 'Open Play')
        self.assertEqual(lp_hit['popup_label'], 'Solo Session')
        self.assertEqual(lp_hit['texts'], ('Continue',))
        for expected in ('Welcome back', 'Clean status', 'CMDR Tester', 'Harmless', 'Starlight', 'Sidewinder'):
            self.assertIn(expected, lp_hit['description'])

        # 3. LandingPopupApp -> components::TutorialPopup
        tp_nodes = {
            0x20: _n(0x20, 'content'),
            0x21: _n(0x21, 'tutorialPopup'),
            0x22: _n(0x22, 'roleLabel', kind='text'),
            0x23: _n(0x23, 'title', kind='text'),
            0x24: _n(0x24, 'subtitle', kind='text'),
            0x25: _n(0x25, 'description', kind='text'),
            0x26: _n(0x26, 'continueButton'),
            0x27: _n(0x27, 'tf', kind='text'),
        }
        tp_objs = {
            0x20: _o(0x20, 'components::Content', values={'_isChildFocused': True}),
            0x21: _o(0x21, 'components::TutorialPopup', values={'_isChildFocused': True}),
            0x26: _o(0x26, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        tp_g = _FakeGraph(
            tp_nodes, tp_objs,
            {0x20: [tp_nodes[0x21]], 0x21: [tp_nodes[0x22], tp_nodes[0x23], tp_nodes[0x24], tp_nodes[0x25], tp_nodes[0x26]], 0x26: [tp_nodes[0x27]]},
            {0x22: 'Pilot', 0x23: 'Flight Training', 0x24: 'Basic Controls', 0x25: 'Learn pitch, yaw, and docking.', 0x27: 'OK'},
        )
        tp_hit = _walk_focus_tree(tp_g, tp_nodes[0x20], root_class='LandingPopupApp')
        self.assertEqual(tp_hit['section_label'], 'Pilot')
        self.assertEqual(tp_hit['popup_label'], 'Flight Training')
        self.assertEqual(tp_hit['texts'], ('OK',))
        self.assertIn('Basic Controls', tp_hit['description'])
        self.assertIn('Learn pitch, yaw, and docking.', tp_hit['description'])

    def test_death_insurance_menu_safe_rebuy_vs_permanent_loss_guard_ko_and_en(self):
        for lang in ('ko', 'en'):
            with use_language(lang):
                self.assertEqual(ROOT_PRIORITY['DeathInsuranceMenu2App'], (2, 'insurance_menu', 'Rebuy'))

        # 1. Safe affordable rebuy in RedeployPopup -> NO permanent-ship-loss warning, costs/balances surfaced
        safe_nodes = {
            0x01: _n(0x01, 'content'),
            0x02: _n(0x02, 'redeployPopup'),
            0x03: _n(0x03, 'popUpTitleContainer'),
            0x04: _n(0x04, 'tf', kind='text'),
            0x05: _n(0x05, 'vesselInformation'),
            0x06: _n(0x06, 'titleContainer'),
            0x07: _n(0x07, 'tf', kind='text'),
            0x08: _n(0x08, 'chargesTable'),
            0x09: _n(0x09, 'totalToPay'),
            0x0A: _n(0x0A, 'costTypeLabel', kind='text'),
            0x0B: _n(0x0B, 'creditsLabel', kind='text'),
            0x0C: _n(0x0C, 'remainingBalance'),
            0x0D: _n(0x0D, 'costTypeLabel', kind='text'),
            0x0E: _n(0x0E, 'creditsLabel', kind='text'),
            0x0F: _n(0x0F, 'insuranceBox'),
            0x10: _n(0x10, 'labelFieldContainer', kind='text'),
            0x11: _n(0x11, 'bankruptcyBox', visible=False),
            0x12: _n(0x12, 'confirmButton'),
            0x13: _n(0x13, 'tf', kind='text'),
        }
        safe_objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x02: _o(0x02, 'components.Panels::RedeployPopup', values={'_isChildFocused': True, '_credits': '5,000,000 CR'}),
            0x05: _o(0x05, 'components.ItemRenderers::VesselInformation'),
            0x08: _o(0x08, 'components.ItemRenderers::ChargesTable'),
            0x0F: _o(0x0F, 'components.ItemRenderers::InformationBox'),
            0x11: _o(0x11, 'components.ItemRenderers::InformationBox', visible=False),
            0x12: _o(0x12, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        safe_g = _FakeGraph(
            safe_nodes, safe_objs,
            {
                0x01: [safe_nodes[0x02]],
                0x02: [safe_nodes[0x03], safe_nodes[0x05], safe_nodes[0x08], safe_nodes[0x12]],
                0x03: [safe_nodes[0x04]],
                0x05: [safe_nodes[0x06]],
                0x06: [safe_nodes[0x07]],
                0x08: [safe_nodes[0x09], safe_nodes[0x0C], safe_nodes[0x0F], safe_nodes[0x11]],
                0x09: [safe_nodes[0x0A], safe_nodes[0x0B]],
                0x0C: [safe_nodes[0x0D], safe_nodes[0x0E]],
                0x0F: [safe_nodes[0x10]],
                0x12: [safe_nodes[0x13]],
            },
            {
                0x04: 'CONFIRM REDEPLOY',
                0x07: 'Cobra MkIII',
                0x0A: 'REBUY COST',
                0x0B: '125,000 CR',
                0x0D: 'REMAINING BALANCE',
                0x0E: '4,875,000 CR',
                0x10: '95% Insurance coverage',
                0x13: 'CONFIRM AND REDEPLOY',
            },
        )
        with use_language('ko'):
            safe_hit = _walk_focus_tree(safe_g, safe_nodes[0x01], root_class='DeathInsuranceMenu2App')
            self.assertEqual(safe_hit['popup_label'], 'CONFIRM REDEPLOY')
            self.assertEqual(safe_hit['texts'], ('CONFIRM AND REDEPLOY',))
            self.assertNotIn('영구 손실', ' '.join(safe_hit['texts']))
            self.assertIn('Cobra MkIII', safe_hit['description'])
            self.assertIn('125,000 CR', safe_hit['description'])
            self.assertIn('4,875,000 CR', safe_hit['description'])
            self.assertIn('95% Insurance coverage', safe_hit['description'])

        # 2. Free starter Sidewinder / bankruptcy guard in KO and EN (verbatim label preserved!)
        loss_nodes = {
            0x20: _n(0x20, 'content'),
            0x21: _n(0x21, 'redeployPopup'),
            0x22: _n(0x22, 'chargesTable'),
            0x23: _n(0x23, 'warningBox'),
            0x24: _n(0x24, 'labelFieldContainer', kind='text'),
            0x25: _n(0x25, 'totalToPay'),
            0x26: _n(0x26, 'creditsLabel', kind='text'),
            0x27: _n(0x27, 'confirmButton'),
            0x28: _n(0x28, 'tf', kind='text'),
        }
        loss_objs = {
            0x20: _o(0x20, 'components::Content', values={'_isChildFocused': True}),
            0x21: _o(0x21, 'components.Panels::RedeployPopup', values={'_isChildFocused': True, '_title': 'FREE SIDEWINDER'}),
            0x22: _o(0x22, 'components.ItemRenderers::ChargesTable'),
            0x23: _o(0x23, 'components.ItemRenderers::InformationBox'),
            0x27: _o(0x27, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        loss_g = _FakeGraph(
            loss_nodes, loss_objs,
            {
                0x20: [loss_nodes[0x21]],
                0x21: [loss_nodes[0x22], loss_nodes[0x27]],
                0x22: [loss_nodes[0x23], loss_nodes[0x25]],
                0x23: [loss_nodes[0x24]],
                0x25: [loss_nodes[0x26]],
                0x27: [loss_nodes[0x28]],
            },
            {
                0x24: 'You cannot afford rebuy and will permanently lose your current ship.',
                0x26: '0 CR',
                0x28: 'FREE SIDEWINDER',
            },
        )
        with use_language('ko'):
            loss_ko = _walk_focus_tree(loss_g, loss_nodes[0x20], root_class='DeathInsuranceMenu2App')
            self.assertEqual(loss_ko['texts'][0], '경고: 기존 함선 영구 손실 위험')
            self.assertIn('FREE SIDEWINDER', loss_ko['texts'])
            self.assertIn('0 CR', loss_ko['description'])
        with use_language('en'):
            loss_en = _walk_focus_tree(loss_g, loss_nodes[0x20], root_class='DeathInsuranceMenu2App')
            self.assertEqual(loss_en['texts'][0], 'Warning: permanent loss of current ship')
            self.assertIn('FREE SIDEWINDER', loss_en['texts'])
            self.assertFalse(_HANGUL_RE.search(' '.join(loss_en['texts'])))
            self.assertFalse(_HANGUL_RE.search(loss_en['description'] or ''))

        # 3. BankruptcyBox + Footer._isBankruptcy on Dashboard triggers permanent-loss guard
        bk_nodes = {
            0x30: _n(0x30, 'content'),
            0x31: _n(0x31, 'footer'),
            0x32: _n(0x32, 'dashboard'),
            0x33: _n(0x33, 'chargesTable'),
            0x34: _n(0x34, 'bankruptcyBox'),
            0x35: _n(0x35, 'labelFieldContainer', kind='text'),
            0x36: _n(0x36, 'largeOne'),
            0x37: _n(0x37, 'tf', kind='text'),
        }
        bk_objs = {
            0x30: _o(0x30, 'components::Content', values={'_isChildFocused': True}),
            0x31: _o(0x31, 'components::Footer', values={'_isBankruptcy': True}),
            0x32: _o(0x32, 'components.Panels::Dashboard', values={'_isChildFocused': True}),
            0x33: _o(0x33, 'components.ItemRenderers::ChargesTable'),
            0x34: _o(0x34, 'components.ItemRenderers::InformationBox'),
            0x36: _o(0x36, 'components.ItemRenderers::PanelButtonLarge', values={'_isFocused': True, '_enabled': True}),
        }
        bk_g = _FakeGraph(
            bk_nodes, bk_objs,
            {
                0x30: [bk_nodes[0x31], bk_nodes[0x32]],
                0x32: [bk_nodes[0x33], bk_nodes[0x36]],
                0x33: [bk_nodes[0x34]],
                0x34: [bk_nodes[0x35]],
                0x36: [bk_nodes[0x37]],
            },
            {
                0x35: 'Declare Bankruptcy to restart in a starter Sidewinder.',
                0x37: 'DECLARE BANKRUPTCY',
            },
        )
        with use_language('ko'):
            bk_hit = _walk_focus_tree(bk_g, bk_nodes[0x30], root_class='DeathInsuranceMenu2App')
            self.assertEqual(bk_hit['texts'][0], '경고: 기존 함선 영구 손실 위험')
            self.assertIn('DECLARE BANKRUPTCY', bk_hit['texts'])

        # 4. FinancePanel LoanComponent (_titleText / _percentText) & ReportPanel BlackBoxContent
        fin_nodes = {
            0x40: _n(0x40, 'content'),
            0x41: _n(0x41, 'financePanel'),
            0x42: _n(0x42, 'loanComp'),
            0x43: _n(0x43, 'confirmLoanBtn'),
            0x44: _n(0x44, 'tf', kind='text'),
        }
        fin_objs = {
            0x40: _o(0x40, 'components::Content', values={'_isChildFocused': True}),
            0x41: _o(0x41, 'components.Panels::FinancePanel', values={'_isChildFocused': True}),
            0x42: _o(0x42, 'components.FinancePanel::LoanComponent', values={'_titleText': 'PILOTS FEDERATION LOAN', '_percentText': '10%'}),
            0x43: _o(0x43, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        fin_g = _FakeGraph(
            fin_nodes, fin_objs,
            {0x40: [fin_nodes[0x41]], 0x41: [fin_nodes[0x42], fin_nodes[0x43]], 0x43: [fin_nodes[0x44]]},
            {0x44: 'Apply Loan'},
        )
        with use_language('ko'):
            fin_hit = _walk_focus_tree(fin_g, fin_nodes[0x40], root_class='DeathInsuranceMenu2App')
            self.assertEqual(fin_hit['texts'], ('Apply Loan',))
            self.assertIn('PILOTS FEDERATION LOAN', fin_hit['description'])
            self.assertIn('10%', fin_hit['description'])

        rep_nodes = {
            0x50: _n(0x50, 'content'),
            0x51: _n(0x51, 'reportPanel'),
            0x52: _n(0x52, 'blackBox'),
            0x53: _n(0x53, 'labelContainer', kind='text'),
            0x54: _n(0x54, 'continueButton'),
            0x55: _n(0x55, 'tf', kind='text'),
        }
        rep_objs = {
            0x50: _o(0x50, 'components::Content', values={'_isChildFocused': True}),
            0x51: _o(0x51, 'components.Panels::ReportPanel', values={'_isChildFocused': True}),
            0x52: _o(0x52, 'components.ReportPanel::BlackBoxContent'),
            0x54: _o(0x54, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        rep_g = _FakeGraph(
            rep_nodes, rep_objs,
            {0x50: [rep_nodes[0x51]], 0x51: [rep_nodes[0x52], rep_nodes[0x54]], 0x52: [rep_nodes[0x53]], 0x54: [rep_nodes[0x55]]},
            {0x53: 'DESTROYED BY CMDR PIRATE', 0x55: 'Continue'},
        )
        with use_language('ko'):
            rep_hit = _walk_focus_tree(rep_g, rep_nodes[0x50], root_class='DeathInsuranceMenu2App')
            self.assertEqual(rep_hit['texts'], ('Continue',))
            self.assertIn('DESTROYED BY CMDR PIRATE', rep_hit['description'])

        # 5. SellShipPopup permanent-loss guard in KO and EN
        sell_nodes = {
            0x60: _n(0x60, 'content'),
            0x61: _n(0x61, 'sellPopUp'),
            0x62: _n(0x62, 'confirmButton'),
            0x63: _n(0x63, 'tf', kind='text'),
        }
        sell_objs = {
            0x60: _o(0x60, 'components::Content', values={'_isChildFocused': True}),
            0x61: _o(0x61, 'components.FinancePanel::SellShipPopup', values={
                '_isChildFocused': True,
                '_title': 'SELL STORED SHIP',
                '_valueAmount': '1,200,000 CR',
            }),
            0x62: _o(0x62, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        sell_g = _FakeGraph(
            sell_nodes, sell_objs,
            {0x60: [sell_nodes[0x61]], 0x61: [sell_nodes[0x62]], 0x62: [sell_nodes[0x63]]},
            {0x63: 'Confirm Sell Ship'},
        )
        with use_language('ko'):
            sell_ko = _walk_focus_tree(sell_g, sell_nodes[0x60], root_class='DeathInsuranceMenu2App')
            self.assertEqual(sell_ko['texts'][0], '경고: 기존 함선 영구 손실 위험')
            self.assertIn('Confirm Sell Ship', sell_ko['texts'])
            self.assertIn('1,200,000 CR', sell_ko['description'])
        with use_language('en'):
            sell_en = _walk_focus_tree(sell_g, sell_nodes[0x60], root_class='DeathInsuranceMenu2App')
            self.assertEqual(sell_en['texts'][0], 'Warning: permanent loss of current ship')
            self.assertIn('Confirm Sell Ship', sell_en['texts'])
            self.assertFalse(_HANGUL_RE.search(' '.join(sell_en['texts'])))

    def test_combat_telemetry_ko_en_parity_and_no_hangul_leak(self):
        snap = HudTelemetrySnapshot(
            speed_text='210',
            shield_text='82%',
            hull_text='94%',
            heat_text='41%',
            target_name='CMDR Viper',
            target_type='Fer-de-Lance',
            target_distance='1.8km',
            target_shield_state='recharging',
            target_shield_pct=35,
            target_hull_text='52%',
            target_info_lines=('CMDR Viper', 'WANTED', 'Dangerous'),
            target_module_name='FSD',
            target_module_health='61%',
            legal_plate_text='WANTED',
            validated=True,
        )
        with use_language('ko'):
            ko_c = format_hud_telemetry(snap, 'combat')
            self.assertIn('표적 보호막 충전 중 35%', ko_c)
            self.assertIn('하위 표적 FSD 61%', ko_c)
            ko_all = format_hud_telemetry(snap, 'all')
            self.assertIn('속도 210 m/s', ko_all)
            self.assertIn('CMDR Viper', ko_all)
        with use_language('en'):
            for topic in ('combat', 'target', 'all'):
                en_out = format_hud_telemetry(snap, topic)
                self.assertFalse(_HANGUL_RE.search(en_out), f'EN {topic} leaked Hangul: {en_out!r}')
                self.assertIn('CMDR Viper', en_out)
                self.assertIn('WANTED', en_out)
                self.assertIn('FSD 61%', en_out)

    def test_outfitting_shop_browser_selected_slot_outside_main_area_slot_availability_merc_and_storage_ko_en(self):
        # Live ShopBrowserScreen layout: selectedSlotInfo is a sibling of mainArea (not inside mainArea).
        nodes = {
            0x01: _n(0x01, 'shopBrowserScreen'),
            0x02: _n(0x02, 'mainArea'),
            0x03: _n(0x03, 'itemMenu'),
            0x10: _n(0x10, 'shopItem'),
            0x11: _n(0x11, 'name', kind='text'),
            0x12: _n(0x12, 'cls', kind='text'),
            0x20: _n(0x20, 'selectedSlotInfo'),
            0x21: _n(0x21, 'slotSizeLabel'),
            0x22: _n(0x22, 'textField', kind='text'),
            0x30: _n(0x30, 'infoBox'),
            0x31: _n(0x31, 'itemName'),
            0x32: _n(0x32, 'textField', kind='text'),
            0x33: _n(0x33, 'itemCost'),
            0x34: _n(0x34, 'costLabel'),
            0x35: _n(0x35, 'textField', kind='text'),
            0x36: _n(0x36, 'slotAvailability'),
            0x37: _n(0x37, 'unavailableLabel'),
            0x38: _n(0x38, 'textField', kind='text'),
            0x39: _n(0x39, 'storageStatus'),
            0x40: _n(0x40, 'itemStatsScrollPane'),
            0x41: _n(0x41, 'title', kind='text'),
            0x42: _n(0x42, 'row'),
            0x43: _n(0x43, 'label', kind='text'),
            0x44: _n(0x44, 'info', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'screens::ShopBrowserScreen', values={'_isChildFocused': True}),
            0x02: _o(0x02, 'core.components::HBox', values={'_isChildFocused': True}),
            0x03: _o(0x03, 'core.components::VGridMenu', values={'_isChildFocused': True}),
            0x10: _o(
                0x10, 'itemRenderers::ShopItem',
                values={'_isFocused': True, '_enabled': True, '_isMercCoinsActive': True},
            ),
            0x20: _o(0x20, 'components::SelectedSlotInfo'),
            0x21: _o(0x21, 'core.components::Label', text='Class 2'),
            0x30: _o(0x30, 'components::ShopItemDetailsPanel'),
            0x31: _o(0x31, 'core.components::Label', text='Cargo Rack (CAP: 32)(Pre-Engineered)'),
            0x33: _o(0x33, 'components::ItemCost'),
            0x34: _o(0x34, 'core.components::Label', text='550'),
            0x36: _o(0x36, 'components::SlotAvailability'),
            0x37: _o(0x37, 'core.components::Label', text='INCOMPATIBLE SLOT'),
            0x39: _o(
                0x39, 'components::StorageStatus',
                values={'_storageSystem': 'Dromi', '_transferTime': '6 MIN'},
            ),
            0x40: _o(0x40, 'core.components::ScrollPane'),
            0x42: _o(0x42, 'components.status::TableRow'),
        }
        refs_map = {
            (objs[0x01]['as3'], 'selectedSlotInfo'): objs[0x20],
            (objs[0x01]['as3'], 'infoBox'): objs[0x30],
            (objs[0x20]['as3'], 'slotSizeLabel'): objs[0x21],
            (objs[0x30]['as3'], 'itemName'): objs[0x31],
            (objs[0x30]['as3'], 'itemCost'): objs[0x33],
            (objs[0x30]['as3'], 'slotAvailability'): objs[0x36],
            (objs[0x30]['as3'], 'storageStatus'): objs[0x39],
            (objs[0x30]['as3'], 'itemStatsScrollPane'): objs[0x40],
            (objs[0x33]['as3'], 'costLabel'): objs[0x34],
            (objs[0x36]['as3'], 'unavailableLabel'): objs[0x37],
        }
        children = {
            0x01: [nodes[0x02], nodes[0x20], nodes[0x30]],
            0x02: [nodes[0x03]],
            0x03: [nodes[0x10]],
            0x10: [nodes[0x11], nodes[0x12]],
            0x20: [nodes[0x21]],
            0x21: [nodes[0x22]],
            0x30: [nodes[0x31], nodes[0x33], nodes[0x36], nodes[0x39], nodes[0x40]],
            0x31: [nodes[0x32]],
            0x33: [nodes[0x34]],
            0x34: [nodes[0x35]],
            0x36: [nodes[0x37]],
            0x37: [nodes[0x38]],
            0x40: [nodes[0x41], nodes[0x42]],
            0x42: [nodes[0x43], nodes[0x44]],
        }
        texts = {
            0x11: 'Cargo Rack (CAP: 32)(Pre-Engineered)',
            0x12: '5E',
            0x22: 'Class 2',
            0x32: 'Cargo Rack (CAP: 32)(Pre-Engineered)',
            0x35: '550',
            0x38: 'INCOMPATIBLE SLOT',
            0x41: 'Module stats',
            0x43: 'Cargo capacity',
            0x44: '34',
        }
        g = _FakeGraph(nodes, objs, children, texts, refs_map=refs_map)

        with use_language('ko'):
            hit_ko = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
            self.assertIn('550 머크 코인', hit_ko['texts'])
            self.assertIn('장착 불가 (슬롯 2 초과)', hit_ko['texts'])
            self.assertIn('보관 위치 Dromi', hit_ko['texts'])
            self.assertIn('이송 6 MIN', hit_ko['texts'])
            self.assertIn('Cargo capacity: 34', hit_ko['description'])
            self.assertNotIn('Module stats', hit_ko['description'])

        with use_language('en'):
            hit_en = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
            self.assertIn('550 Merc Coins', hit_en['texts'])
            self.assertIn('Too large (exceeds slot 2)', hit_en['texts'])
            self.assertIn('Stored at Dromi', hit_en['texts'])
            self.assertIn('Transfer 6 MIN', hit_en['texts'])
            self.assertFalse(_HANGUL_RE.search(' '.join(hit_en['texts'])))
            self.assertNotIn('Module stats', hit_en['description'])

        # Non-size incompatibility (slotAvailability.unavailableLabel when slot_size fits) still surfaces.
        texts[0x12] = '2E'
        with use_language('ko'):
            hit_unavail = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
            self.assertIn('INCOMPATIBLE SLOT', hit_unavail['texts'])

        # Merc Coin item cost must never trigger a false Credit affordability warning even if Credit balance is lower.
        nodes[0x50] = _n(0x50, 'creditsText', kind='text')
        children[0x01].append(nodes[0x50])
        texts[0x50] = '100 Cr'
        for lang, forbidden in (('ko', '크레딧 부족'), ('en', 'Insufficient credits')):
            with self.subTest(lang=lang), use_language(lang):
                hit_merc = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
                self.assertNotIn(forbidden, hit_merc['texts'])

    def test_outfitting_stale_right_hand_details_panel_rejected_and_item_slot_metadata_ko_en(self):
        # Right-hand itemDetails still holds stale Power Plant stats while focus moved to Thrusters.
        nodes = {
            0x01: _n(0x01, 'slotsScreen'),
            0x10: _n(0x10, 'itemSlot'),
            0x11: _n(0x11, 'name', kind='text'),
            0x12: _n(0x12, 'cls', kind='text'),
            0x20: _n(0x20, 'itemDetails'),
            0x21: _n(0x21, 'itemTitle'),
            0x22: _n(0x22, 'textField', kind='text'),
            0x23: _n(0x23, 'itemStats'),
            0x24: _n(0x24, 'row'),
            0x25: _n(0x25, 'label', kind='text'),
            0x26: _n(0x26, 'info', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'screens::SlotsScreen', values={'_isChildFocused': True}),
            0x10: _o(
                0x10, 'itemRenderers::ItemSlot',
                values={
                    '_isFocused': True,
                    '_slotName': 'Power Plant',
                    '_slotSize': 2,
                    '_slotEnabled': False,
                    '_slotDisabledText': 'Incompatible slot',
                },
            ),
            0x20: _o(0x20, 'components::ItemDetailsPanel'),
            0x21: _o(0x21, 'core.components::Label', text='2E Power Plant (Loaned)'),
            0x23: _o(0x23, 'core.components::VBox'),
            0x24: _o(0x24, 'components.status::TableRow'),
        }
        refs_map = {
            (objs[0x01]['as3'], 'itemDetails'): objs[0x20],
            (objs[0x20]['as3'], 'itemTitle'): objs[0x21],
            (objs[0x20]['as3'], 'itemStats'): objs[0x23],
        }
        children = {
            0x01: [nodes[0x10], nodes[0x20]],
            0x10: [nodes[0x11], nodes[0x12]],
            0x20: [nodes[0x21], nodes[0x23]],
            0x21: [nodes[0x22]],
            0x23: [nodes[0x24]],
            0x24: [nodes[0x25], nodes[0x26]],
        }
        texts = {
            0x11: 'Thrusters (Loaned)',
            0x12: '2E',
            0x22: '2E Power Plant (Loaned)',
            0x25: 'Power capacity',
            0x26: '6.40MW',
        }
        g = _FakeGraph(nodes, objs, children, texts, refs_map=refs_map)

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                hit = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
                # Real slot name, class size, and incompatible reason are surfaced; stale Power Plant stats rejected.
                self.assertEqual(hit['texts'][0], 'Power Plant')
                self.assertIn('Class 2', hit['texts'])
                self.assertIn('Incompatible slot', hit['texts'])
                self.assertIsNone(hit['description'])

        # Non-loaned Core Internal slot where _slotName == fitted module name ('Power Plant') must STILL reject
        # a stale sibling right-hand panel ('2E Power Distributor') that only shares the token 'power'.
        objs[0x10]['values']['_slotName'] = 'Power Plant'
        objs[0x10]['values']['_slotEnabled'] = True
        objs[0x21]['text'] = '2E Power Distributor'
        texts[0x11] = 'Power Plant'
        texts[0x22] = '2E Power Distributor'
        for lang in ('ko', 'en'):
            with self.subTest(stale_sibling=lang), use_language(lang):
                hit_sib = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
                self.assertIn('Power Plant', hit_sib['texts'])
                self.assertIsNone(hit_sib['description'])

    def test_outfitting_group_and_category_badges_labeled_and_ordered_ko_en(self):
        # 1. ShopGroupButton with stored/credits/merc badge containers (and raw reversed DFS text order)
        gnodes = {
            0x01: _n(0x01, 'groupBtn'),
            0x02: _n(0x02, 'label', kind='text'),
            0x03: _n(0x03, 'storedFieldContainer'),
            0x04: _n(0x04, 'storedField', kind='text'),
            0x05: _n(0x05, 'mercCoinsFieldContainer'),
            0x06: _n(0x06, 'mercCoinsField', kind='text'),
            0x07: _n(0x07, 'balanceFieldContainer'),
            0x08: _n(0x08, 'balanceField', kind='text'),
        }
        gobjs = {
            0x01: _o(0x01, 'itemRenderers::ShopGroupButton', values={'_isFocused': True}),
        }
        gchildren = {
            0x01: [gnodes[0x02], gnodes[0x03], gnodes[0x05], gnodes[0x07]],
            0x03: [gnodes[0x04]],
            0x05: [gnodes[0x06]],
            0x07: [gnodes[0x08]],
        }
        gtexts = {0x02: 'All modules', 0x04: '2', 0x06: '24', 0x08: '54'}
        gg = _FakeGraph(gnodes, gobjs, gchildren, gtexts)

        with use_language('ko'):
            gh_ko = _walk_focus_tree(gg, gnodes[0x01], root_class='Outfitting3App')
            self.assertEqual(gh_ko['texts'], ('All modules', '보관 2', '크레딧 54', '머크 코인 24'))
        with use_language('en'):
            gh_en = _walk_focus_tree(gg, gnodes[0x01], root_class='Outfitting3App')
            self.assertEqual(gh_en['texts'], ('All modules', '2 stored', '54 for credits', '24 for Merc Coins'))

        # 2. ShopCategoryItem with AS3 count fields (and 0 stored omitted)
        cnodes = {
            0x10: _n(0x10, 'catItem'),
            0x11: _n(0x11, 'merc', kind='text'),
            0x12: _n(0x12, 'bal', kind='text'),
            0x13: _n(0x13, 'title', kind='text'),
        }
        cobjs = {
            0x10: _o(
                0x10, 'itemRenderers::ShopCategoryItem',
                values={
                    '_isFocused': True,
                    '_itemName': 'Cargo Racks',
                    '_ownedItemCount': 0,
                    '_balanceCountValue': '3',
                    '_mercCoinsCountValue': '2',
                },
            ),
        }
        cg = _FakeGraph(
            cnodes, cobjs,
            {0x10: [cnodes[0x11], cnodes[0x12], cnodes[0x13]]},
            {0x11: '2', 0x12: '3', 0x13: 'Cargo Racks'},
        )
        with use_language('ko'):
            ch_ko = _walk_focus_tree(cg, cnodes[0x10], root_class='Outfitting3App')
            self.assertEqual(ch_ko['texts'], ('Cargo Racks', '크레딧 3', '머크 코인 2'))
        with use_language('en'):
            ch_en = _walk_focus_tree(cg, cnodes[0x10], root_class='Outfitting3App')
            self.assertEqual(ch_en['texts'], ('Cargo Racks', '3 for credits', '2 for Merc Coins'))

    def test_outfitting_verbosity_hides_stat_wall_on_normal_move_and_keeps_on_verbose_or_full_ko_en(self):
        from native.hubs.scaleform.models import UIFocusSnapshot
        from native.hubs.scaleform.focus_format import format_ui_focus

        snap = UIFocusSnapshot(
            screen_kind='station_service',
            root_class='Outfitting3App',
            screen_label='장비 장착',
            section_name=None,
            section_label=None,
            popup_label=None,
            control_name=None,
            control_class='itemRenderers::ShopItem',
            texts=('2C', 'Frame Shift Drive (SCO)', '64,090 Cr', '장착 가능 (슬롯 2)'),
            description='스펙: Mass: 2.50 t, Optimised mass: 90.0 t. Faster-than-light drive.',
            focused_index=0,
            enabled=True,
            toggled=None,
            expanded=None,
        )
        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                concise = format_ui_focus(snap, verbosity='normal', full=False)
                self.assertIn('Frame Shift Drive (SCO)', concise)
                self.assertNotIn('Mass: 2.50 t', concise)

                quiet = format_ui_focus(snap, verbosity='quiet', full=False)
                self.assertNotIn('Mass: 2.50 t', quiet)

                verbose = format_ui_focus(snap, verbosity='verbose', full=False)
                self.assertIn('Mass: 2.50 t', verbose)

                repeated = format_ui_focus(snap, verbosity='normal', full=True)
                self.assertIn('Mass: 2.50 t', repeated)

    def test_outfitting_equip_mode_reads_real_empty_and_occupied_slots_instead_of_preview_ko_en(self):
        # Mirrors live Outfitting3App SlotsScreen during Stored Modules -> Equip module ("Select slot"):
        # focused ItemSlot tile overwrites its own TextFields with the incoming 2E Cargo Rack preview.
        nodes = {
            0x01: _n(0x01, 'slotsScreen'),
            0x02: _n(0x02, 'titleLabel'),
            0x03: _n(0x03, 'textField', kind='text'),
            0x04: _n(0x04, 'groupName'),
            0x05: _n(0x05, 'textField', kind='text'),
            0x10: _n(0x10, 'itemSlot'),
            0x11: _n(0x11, 'labelField', kind='text'),
            0x12: _n(0x12, 'valueField', kind='text'),
            0x13: _n(0x13, 'textField', kind='text'),
            0x14: _n(0x14, 'textField', kind='text'),
            0x20: _n(0x20, 'itemDetails', visible=False),
            0x21: _n(0x21, 'itemTitle'),
            0x22: _n(0x22, 'textField', kind='text'),
            0x23: _n(0x23, 'itemStats'),
            0x24: _n(0x24, 'row'),
            0x25: _n(0x25, 'label', kind='text'),
            0x26: _n(0x26, 'info', kind='text'),
            0x30: _n(0x30, 'equipItemDetails', visible=True),
            0x31: _n(0x31, 'itemTitle'),
            0x32: _n(0x32, 'textField', kind='text'),
            0x33: _n(0x33, 'actionLabel'),
            0x34: _n(0x34, 'textField', kind='text'),
            0x35: _n(0x35, 'itemStats'),
            0x36: _n(0x36, 'row'),
            0x37: _n(0x37, 'label', kind='text'),
            0x38: _n(0x38, 'info', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'screens::SlotsScreen', values={
                '_isChildFocused': True, '_equipGroupID': 8, '_equipCategoryID': 34,
            }),
            0x02: _o(0x02, 'core.components::Label', text='Select slot'),
            0x04: _o(0x04, 'core.components::Label', text='Optional Internal'),
            0x10: _o(0x10, 'itemRenderers::ItemSlot', values={
                '_isFocused': True,
                '_slotID': 4300,
                '_slotName': '$Slot05_Size2;',
                '_slotSize': 2,
                '_slotEnabled': True,
                '_itemID': -1,
                '_itemCategoryID': -1,
                '_equipItemID': 1064,
                '_equipItemCategoryID': 34,
            }),
            0x20: _o(0x20, 'components::ItemDetailsPanel', visible=False),
            0x21: _o(0x21, 'core.components::Label', text='1E Cargo Rack (CAP: 2)'),
            0x23: _o(0x23, 'core.components::VBox'),
            0x24: _o(0x24, 'components.status::TableRow'),
            0x30: _o(0x30, 'components::ItemDetailsPanel', visible=True),
            0x31: _o(0x31, 'core.components::Label', text='2E Cargo Rack (CAP: 4)'),
            0x33: _o(0x33, 'core.components::Label', text='Module will be installed into slot'),
            0x35: _o(0x35, 'core.components::VBox'),
            0x36: _o(0x36, 'components.status::TableRow'),
        }
        refs_map = {
            (objs[0x01]['as3'], 'titleLabel'): objs[0x02],
            (objs[0x01]['as3'], 'groupName'): objs[0x04],
            (objs[0x01]['as3'], 'itemDetails'): objs[0x20],
            (objs[0x01]['as3'], 'equipItemDetails'): objs[0x30],
            (objs[0x20]['as3'], 'itemTitle'): objs[0x21],
            (objs[0x20]['as3'], 'itemStats'): objs[0x23],
            (objs[0x30]['as3'], 'itemTitle'): objs[0x31],
            (objs[0x30]['as3'], 'actionLabel'): objs[0x33],
            (objs[0x30]['as3'], 'itemStats'): objs[0x35],
        }
        children = {
            0x01: [nodes[0x02], nodes[0x04], nodes[0x10], nodes[0x20], nodes[0x30]],
            0x02: [nodes[0x03]],
            0x04: [nodes[0x05]],
            0x10: [nodes[0x11], nodes[0x12], nodes[0x13], nodes[0x14]],
            0x20: [nodes[0x21], nodes[0x23]],
            0x21: [nodes[0x22]],
            0x23: [nodes[0x24]],
            0x24: [nodes[0x25], nodes[0x26]],
            0x30: [nodes[0x31], nodes[0x33], nodes[0x35]],
            0x31: [nodes[0x32]],
            0x33: [nodes[0x34]],
            0x35: [nodes[0x36]],
            0x36: [nodes[0x37], nodes[0x38]],
        }
        texts = {
            0x03: 'Select slot',
            0x05: 'Optional Internal',
            0x11: 'Class',
            0x12: '2',
            0x13: 'Cargo Rack (CAP: 4)',
            0x14: '2E',
            0x22: '1E Cargo Rack (CAP: 2)',
            0x25: 'Optimal Mass',
            0x26: '285 T',
            0x32: '2E Cargo Rack (CAP: 4)',
            0x34: 'Module will be installed into slot',
            0x37: 'Cargo capacity',
            0x38: '4',
        }
        g = _FakeGraph(nodes, objs, children, texts, refs_map=refs_map)

        # 1. Empty slot (Class 2, _itemID=-1) must announce Empty + Install here, never the preview Cargo Rack or stale hidden itemDetails.
        for lang, empty_lbl, act_lbl, sec_tok in (
            ('ko', '비어 있음', '장착 가능', '슬롯 선택'),
            ('en', 'Empty', 'Install here', 'Select slot'),
        ):
            with self.subTest(case='empty', lang=lang), use_language(lang):
                hit = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
                self.assertEqual(hit['texts'], ('Class 2', empty_lbl, act_lbl))
                self.assertEqual(hit['slot_id'], 4300)
                self.assertIn(sec_tok, hit['section_label'])
                self.assertIn('Optional Internal', hit['section_label'])
                self.assertIn('2E Cargo Rack (CAP: 4)', hit['section_label'])
                self.assertEqual(hit['description'], 'Module will be installed into slot')

        # 2. Occupied compatible slot holding a DIFFERENT module (4E Shield Generator) must read it from itemDetails,
        # not reject it as stale against the preview Cargo Rack.
        objs[0x10]['values'].update({'_slotID': 4100, '_slotSize': 4, '_itemID': 32801, '_itemCategoryID': 15})
        nodes[0x20]['own_visible'] = True
        objs[0x20]['own_visible'] = True
        objs[0x21]['text'] = '4E Shield Generator'
        texts[0x12] = '4'
        texts[0x22] = '4E Shield Generator'
        for lang, cur_lbl, rep_lbl in (
            ('ko', '현재 4E Shield Generator', '교체'),
            ('en', 'Current 4E Shield Generator', 'Replace'),
        ):
            with self.subTest(case='occupied_diff', lang=lang), use_language(lang):
                hit = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
                self.assertEqual(hit['texts'], ('Class 4', cur_lbl, rep_lbl))
                self.assertEqual(hit['slot_id'], 4100)
                self.assertIn('Optimal Mass: 285 T', hit['description'])

        # 3. Occupied incompatible slot (Class 1 disabled, itemDetails hidden) marks Occupied + Incompatible with slot_id for UIRootHub
        #    and must NOT attach contradictory equip_action_text ('Module will be installed into slot') to description.
        objs[0x10]['values'].update({
            '_slotID': 4500, '_slotSize': 1, '_slotEnabled': False, '_itemID': 36001, '_itemCategoryID': 72,
        })
        nodes[0x20]['own_visible'] = False
        objs[0x20]['own_visible'] = False
        texts[0x12] = '1'
        for lang, occ_lbl, inc_lbl in (
            ('ko', '점유됨', '장착 불가'),
            ('en', 'Occupied', 'Incompatible'),
        ):
            with self.subTest(case='disabled_occupied', lang=lang), use_language(lang):
                hit = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
                self.assertEqual(hit['texts'], ('Class 1', occ_lbl, inc_lbl))
                self.assertEqual(hit['slot_id'], 4500)
                self.assertIsNone(hit['description'])

        # 3b. Empty incompatible slot (Class 1 disabled, _itemID=-1) must NOT attach equip_action_text either.
        objs[0x10]['values'].update({'_slotID': 4600, '_itemID': -1, '_itemCategoryID': -1})
        for lang, empty_lbl, inc_lbl in (
            ('ko', '비어 있음', '장착 불가'),
            ('en', 'Empty', 'Incompatible'),
        ):
            with self.subTest(case='disabled_empty', lang=lang), use_language(lang):
                hit = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
                self.assertEqual(hit['texts'], ('Class 1', empty_lbl, inc_lbl))
                self.assertEqual(hit['slot_id'], 4600)
                self.assertIsNone(hit['description'])

        # 3c. UIFocusSnapshot.signature must distinguish adjacent disabled slots with distinct slot_id when focused_index is None.
        from native.hubs.scaleform.models import UIFocusSnapshot
        sig_a = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name='outfitting_equip_slots:Optional Internal:2E Cargo Rack (CAP: 4)',
            section_label='슬롯 선택', popup_label=None, control_name=None,
            control_class='itemRenderers::ItemSlot', texts=('Class 1', '점유됨', '장착 불가'),
            description=None, focused_index=None, enabled=True, slot_id=4500,
        )
        sig_b = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name='outfitting_equip_slots:Optional Internal:2E Cargo Rack (CAP: 4)',
            section_label='슬롯 선택', popup_label=None, control_name=None,
            control_class='itemRenderers::ItemSlot', texts=('Class 1', '점유됨', '장착 불가'),
            description=None, focused_index=None, enabled=True, slot_id=4600,
        )
        self.assertNotEqual(sig_a.signature, sig_b.signature)

        # 4. Normal browse empty slot strips redundant 'Browse' chrome token and carries group section label.
        objs[0x01]['values'].update({'_equipGroupID': -1, '_equipCategoryID': -1})
        objs[0x02]['text'] = 'Ship loadout'
        texts[0x03] = 'Ship loadout'
        nodes[0x30]['own_visible'] = False
        objs[0x30]['own_visible'] = False
        objs[0x10]['values'].update({
            '_slotID': 4300, '_slotSize': 2, '_slotEnabled': True,
            '_itemID': -1, '_itemCategoryID': -1, '_equipItemID': -1, '_equipItemCategoryID': -1,
        })
        texts[0x12] = '2'
        texts[0x13] = 'empty Internal compartment'
        texts[0x14] = 'Browse'
        for lang, sec_expected in (('ko', 'Optional Internal 슬롯'), ('en', 'Optional Internal slots')):
            with self.subTest(case='normal_empty', lang=lang), use_language(lang):
                hit = _walk_focus_tree(g, nodes[0x01], root_class='Outfitting3App')
                self.assertEqual(hit['texts'], ('Class 2', 'empty Internal compartment'))
                self.assertEqual(hit['section_label'], sec_expected)
                self.assertIsNone(hit['description'])

    def test_outfitting_sort_combo_clock_cleanup_and_popup_repeat_suppression_ko_en(self):
        from native.hubs.scaleform.models import UIFocusSnapshot
        from native.hubs.scaleform.focus_format import format_ui_focus

        # 1. SortOnComboBox announces sort role & label in KO and EN.
        cnodes = {0x01: _n(0x01, 'shopBrowserScreen'), 0x10: _n(0x10, 'sortOnComboBox'), 0x11: _n(0x11, 'label', kind='text')}
        cobjs = {
            0x01: _o(0x01, 'screens::ShopBrowserScreen', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'components::SortOnComboBox', values={'_isFocused': True, '_enabled': True}),
        }
        cg = _FakeGraph(cnodes, cobjs, {0x01: [cnodes[0x10]], 0x10: [cnodes[0x11]]}, {0x11: 'Price - Low to High'})
        with use_language('ko'):
            h_ko = _walk_focus_tree(cg, cnodes[0x01], root_class='Outfitting3App')
            self.assertEqual(h_ko['texts'], ('Sort', '콤보상자', 'Price - Low to High'))
        with use_language('en'):
            h_en = _walk_focus_tree(cg, cnodes[0x01], root_class='Outfitting3App')
            self.assertEqual(h_en['texts'], ('Sort', 'Combo box', 'Price - Low to High'))

        # 2. Stored here + '[clock] 0 min' omits redundant local transfer/location tags; remote '[clock] 5 min' strips '[clock]'.
        snodes = {
            0x01: _n(0x01, 'shopBrowserScreen'),
            0x10: _n(0x10, 'shopItem'),
            0x11: _n(0x11, 'name', kind='text'),
            0x12: _n(0x12, 'status', kind='text'),
            0x13: _n(0x13, 'cls', kind='text'),
            0x20: _n(0x20, 'infoBox'),
            0x21: _n(0x21, 'itemName'),
            0x22: _n(0x22, 'textField', kind='text'),
            0x23: _n(0x23, 'storageStatus'),
        }
        sobjs = {
            0x01: _o(0x01, 'screens::ShopBrowserScreen', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'itemRenderers::ShopItem', values={'_isFocused': True, '_enabled': True}),
            0x20: _o(0x20, 'components::ShopItemDetailsPanel'),
            0x21: _o(0x21, 'core.components::Label', text='Cargo Rack (CAP: 4)'),
            0x23: _o(0x23, 'components::StorageStatus', values={
                '_storageSystem': 'Dromi', '_transferTime': '[clock] 0 min',
            }),
        }
        srefs = {
            (sobjs[0x01]['as3'], 'infoBox'): sobjs[0x20],
            (sobjs[0x20]['as3'], 'itemName'): sobjs[0x21],
            (sobjs[0x20]['as3'], 'storageStatus'): sobjs[0x23],
        }
        stexts = {0x11: 'Cargo Rack (CAP: 4)', 0x12: 'Stored here', 0x13: '2E', 0x22: 'Cargo Rack (CAP: 4)'}
        sg = _FakeGraph(
            snodes, sobjs,
            {0x01: [snodes[0x10], snodes[0x20]], 0x10: [snodes[0x11], snodes[0x12], snodes[0x13]], 0x20: [snodes[0x21], snodes[0x23]], 0x21: [snodes[0x22]]},
            stexts,
            refs_map=srefs,
        )
        for lang in ('ko', 'en'):
            with self.subTest(case='stored_here_zero', lang=lang), use_language(lang):
                hit = _walk_focus_tree(sg, snodes[0x01], root_class='Outfitting3App')
                joined = ' '.join(hit['texts'])
                self.assertNotIn('[clock]', joined)
                self.assertNotIn('0 min', joined)
                self.assertNotIn('Dromi', joined)
        # Remote module: '[clock] 5 min' strips '[clock]' and keeps location + transfer time.
        sobjs[0x23]['values'].update({'_storageSystem': 'Matet', '_transferTime': '[clock] 5 min'})
        stexts[0x12] = '100 Cr'
        for lang, loc_tok, tr_tok in (('ko', '보관 위치 Matet', '이송 5 min'), ('en', 'Stored at Matet', 'Transfer 5 min')):
            with self.subTest(case='remote_transfer', lang=lang), use_language(lang):
                hit = _walk_focus_tree(sg, snodes[0x01], root_class='Outfitting3App')
                self.assertIn(loc_tok, hit['texts'])
                self.assertIn(tr_tok, hit['texts'])
                self.assertNotIn('[clock]', ' '.join(hit['texts']))

        # 3. Outfitting popup suppresses identical module lore description on intra-popup moves; Required module marks disabled.
        lore = '2C Frame Shift Drive (SCO), Faster-than-light capable ship drive.'
        p_replace = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name=None, section_label=None, popup_label='장착 모듈',
            control_name='shopButton', control_class='components::ButtonWithDescription',
            texts=('Replace module',), description=lore, enabled=True,
        )
        p_back = UIFocusSnapshot(
            screen_kind='station_service', root_class='Outfitting3App', screen_label='장비 장착',
            section_name=None, section_label=None, popup_label='장착 모듈',
            control_name='backButton', control_class='core.components::Button',
            texts=('Back',), description=lore, enabled=True,
        )
        for lang in ('ko', 'en'):
            with self.subTest(case='popup_dedup', lang=lang), use_language(lang):
                first = format_ui_focus(p_replace, prev_obs=None)
                self.assertIn('Faster-than-light', first)
                second = format_ui_focus(p_back, prev_obs=p_replace)
                self.assertEqual(second, 'Back')
                repeated = format_ui_focus(p_back, prev_obs=p_replace, full=True)
                self.assertIn('Faster-than-light', repeated)

        rnodes = {0x01: _n(0x01, 'equippedItemPopup'), 0x10: _n(0x10, 'sellButton'), 0x11: _n(0x11, 'label', kind='text')}
        robjs = {
            0x01: _o(0x01, 'popups::EquippedItemPopup', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'core.components::Button', values={'_isFocused': True, '_enabled': True}),
        }
        rg = _FakeGraph(rnodes, robjs, {0x01: [rnodes[0x10]], 0x10: [rnodes[0x11]]}, {0x11: 'Required module'})
        rhit = _walk_focus_tree(rg, rnodes[0x01], root_class='Outfitting3App')
        self.assertIs(rhit['enabled'], False)

    def test_commodity_market_conciseness_pane_summary_and_buysell_stepper_dedup_ko_en(self):
        from native.hubs.scaleform.models import UIFocusSnapshot
        from native.hubs.scaleform.focus_format import format_ui_focus

        # 1. MarketItem hides 400-char commodity lore at normal verbosity while keeping mission/illicit/profit cues
        #    (preserving thousands-separated numbers like '+1,250 Cr profit') and reading full details on full=True / verbose.
        fish_desc = (
            'Buy from market, 613 Cr, +1,250 Cr profit, Galactic average Price, Per unit, '
            'Mission goods sell with care, Produced by: Agricultural Consumed by: All except Agricultural '
            'Flesh from once-living aquatic organisms sold as food.'
        )
        m_snap = UIFocusSnapshot(
            screen_kind='station_service', root_class='TradeCargoMenu2App', screen_label='상품 시장',
            section_name='market_commodity_list', section_label='상품 목록', popup_label=None,
            control_name=None, control_class='components.itemRenderers::MarketItem',
            texts=('Fish', '9,965', '461 Cr', '150 Cr'), description=fish_desc, focused_index=8, enabled=True,
        )
        for lang in ('ko', 'en'):
            with self.subTest(case='market_item', lang=lang), use_language(lang):
                concise = format_ui_focus(m_snap, prev_obs=m_snap, verbosity='normal', full=False)
                self.assertIn('Fish', concise)
                self.assertIn('+1,250 Cr profit', concise)
                self.assertNotIn(', 250 Cr profit', concise)
                self.assertIn('Mission goods sell with care', concise)
                self.assertNotIn('aquatic organisms', concise)
                self.assertNotIn('Galactic average', concise)
                verbose = format_ui_focus(m_snap, prev_obs=m_snap, verbosity='verbose', full=False)
                self.assertIn('aquatic organisms', verbose)
                repeated = format_ui_focus(m_snap, prev_obs=m_snap, verbosity='normal', full=True)
                self.assertIn('aquatic organisms', repeated)

        # 2. Right-hand paneContents VBox separates mission summary from nearby-systems trade table
        #    and labels the pane so the player knows they left the commodity list.
        pnodes = {
            0x01: _n(0x01, 'content'),
            0x10: _n(0x10, 'paneContents'),
            0x11: _n(0x11, 't1', kind='text'),
            0x12: _n(0x12, 't2', kind='text'),
            0x13: _n(0x13, 't3', kind='text'),
            0x14: _n(0x14, 't4', kind='text'),
            0x15: _n(0x15, 't5', kind='text'),
            0x16: _n(0x16, 't6', kind='text'),
            0x17: _n(0x17, 't7', kind='text'),
            0x18: _n(0x18, 't8', kind='text'),
        }
        pobjs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'core.components::VBox', values={'_isFocused': True, '_enabled': True}),
        }
        pg = _FakeGraph(
            pnodes, pobjs,
            {0x01: [pnodes[0x10]], 0x10: [pnodes[k] for k in range(0x11, 0x19)]},
            {
                0x11: 'Active missions require this commodity',
                0x12: '13: Total Units Needed:',
                0x13: 'Consumed By:',
                0x14: 'Anekaliti (8.06Ly)',
                0x15: '1013 Cr',
                0x16: 'Bean Terminal',
                0x17: 'Mission goods sell with care',
                0x18: 'Description',
            },
        )
        for lang, sec_lbl in (('ko', 'Commodity Details'), ('en', 'Commodity Details')):
            with self.subTest(case='pane_contents', lang=lang), use_language(lang):
                phit = _walk_focus_tree(pg, pnodes[0x01], root_class='TradeCargoMenu2App')
                self.assertEqual(phit['section_label'], sec_lbl)
                self.assertEqual(
                    phit['texts'],
                    ('Active missions require this commodity', '13: Total Units Needed:', 'Mission goods sell with care'),
                )
                self.assertIn('Anekaliti (8.06Ly)', phit['description'])
                psnap = UIFocusSnapshot(
                    screen_kind='station_service', root_class='TradeCargoMenu2App', screen_label='상품 시장',
                    section_name=phit['section_name'], section_label=phit['section_label'], popup_label=None,
                    control_name='paneContents', control_class='core.components::VBox',
                    texts=phit['texts'], description=phit['description'], enabled=True,
                )
                normal_txt = format_ui_focus(psnap, prev_obs=m_snap, verbosity='normal')
                self.assertIn(sec_lbl, normal_txt)
                self.assertIn('13: Total Units Needed:', normal_txt)
                self.assertNotIn('Anekaliti', normal_txt)
                full_txt = format_ui_focus(psnap, prev_obs=m_snap, full=True)
                self.assertIn('Anekaliti', full_txt)

        # 2b. paneContents with >4 pre-table summary lines preserves overflow lines in description instead of dropping them.
        ov_nodes = {
            0x01: _n(0x01, 'content'),
            0x10: _n(0x10, 'paneContents'),
            **{0x20 + i: _n(0x20 + i, f't{i}', kind='text') for i in range(6)},
        }
        ov_objs = {
            0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'core.components::VBox', values={'_isFocused': True, '_enabled': True}),
        }
        ov_g = _FakeGraph(
            ov_nodes, ov_objs,
            {0x01: [ov_nodes[0x10]], 0x10: [ov_nodes[0x20 + i] for i in range(6)]},
            {0x20 + i: f'Summary line {i + 1}' for i in range(6)},
        )
        ov_hit = _walk_focus_tree(ov_g, ov_nodes[0x01], root_class='TradeCargoMenu2App')
        self.assertEqual(ov_hit['texts'], ('Summary line 1', 'Summary line 2', 'Summary line 3', 'Summary line 4'))
        self.assertIn('Summary line 5', ov_hit['description'])
        self.assertIn('Summary line 6', ov_hit['description'])

        # 3. NumericStepper deduplicates '1/26' labelField vs '1 / 26' _currValue/_maxValue,
        #    and BuySellPopup suppresses repeated commodity title & per-unit description across ticks.
        bnodes = {
            0x01: _n(0x01, 'buySellPopup'),
            0x02: _n(0x02, 'itemLabel', kind='text'),
            0x10: _n(0x10, 'generalBuySellData'),
            0x11: _n(0x11, 'stockStepper'),
            0x12: _n(0x12, 'labelField', kind='text'),
            0x14: _n(0x14, 'totalValue', kind='text'),
            0x15: _n(0x15, 'perItemValue', kind='text'),
        }
        bobjs = {
            0x01: _o(0x01, 'components::BuySellPopup', values={'_isChildFocused': True}),
            0x10: _o(0x10, 'components::GeneralBuySellData', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'core.components::NumericStepper', values={
                '_isFocused': True, '_enabled': True, '_currValue': 1, '_maxValue': 26,
            }),
        }
        bg = _FakeGraph(
            bnodes, bobjs,
            {0x01: [bnodes[0x02], bnodes[0x10]], 0x10: [bnodes[0x11], bnodes[0x14], bnodes[0x15]], 0x11: [bnodes[0x12]]},
            {0x02: 'Fish', 0x12: '1/26', 0x14: '461 Cr', 0x15: '461 Cr per unit'},
        )
        with use_language('en'):
            bhit = _walk_focus_tree(bg, bnodes[0x01], root_class='TradeCargoMenu2App')
        self.assertEqual(bhit['texts'], ('Amount', '1 of 26', '461 credits'))

        s0 = UIFocusSnapshot(
            screen_kind='station_service', root_class='TradeCargoMenu2App', screen_label='상품 시장',
            section_name=None, section_label=None, popup_label='거래 확인',
            control_name='stockStepper', control_class='core.components::NumericStepper',
            texts=('Fish', '0 / 26', '0 Cr'), description='461 Cr per unit', enabled=True,
        )
        s1 = UIFocusSnapshot(
            screen_kind='station_service', root_class='TradeCargoMenu2App', screen_label='상품 시장',
            section_name=None, section_label=None, popup_label='거래 확인',
            control_name='stockStepper', control_class='core.components::NumericStepper',
            texts=('Fish', '1 / 26', '461 Cr'), description='461 Cr per unit', enabled=True,
        )
        s_buy = UIFocusSnapshot(
            screen_kind='station_service', root_class='TradeCargoMenu2App', screen_label='상품 시장',
            section_name=None, section_label=None, popup_label='거래 확인',
            control_name='buySellButton', control_class='core.components::Button',
            texts=('Fish', 'Buy', '1 / 26', '461 Cr'), description='461 Cr per unit', enabled=True,
        )
        for lang in ('ko', 'en'):
            with self.subTest(case='buysell_stepper', lang=lang), use_language(lang):
                entry = format_ui_focus(s0, prev_obs=m_snap)
                self.assertIn('Fish', entry)
                self.assertIn('461 Cr per unit', entry)
                step1 = format_ui_focus(s1, prev_obs=s0)
                self.assertEqual(step1, '1 / 26, 461 Cr')
                buy_btn = format_ui_focus(s_buy, prev_obs=s1)
                self.assertEqual(buy_btn, 'Fish, Buy, 1 / 26, 461 Cr')

    def test_map_bookmark_panel_hydration_empty_count_button_and_panel_chrome(self):
        # 1. Hydrating panelsViewStack -> BookmarkListPanelComponent with empty bookmarkList & hidden emptyState
        def _make_bm_graph(*, empty_visible=False, rows=(), focus_on='panelsViewStack', use_bm_cls=True,
                           empty_title='No bookmarks', empty_desc='Save a system to find it quickly.'):
            nodes = {
                0x01: _n(0x01, 'leftHandPanel'),
                0x02: _n(0x02, 'panelsViewStack'),
                0x03: _n(0x03, 'bmListPanel'),
                0x04: _n(0x04, 'bookmarkList'),
                0x05: _n(0x05, 'emptyState', visible=empty_visible),
                0x06: _n(0x06, 'emptyTitle', kind='text'),
                0x07: _n(0x07, 'emptyDescription', kind='text'),
            }
            objs = {
                0x01: _o(0x01, 'map.components::LeftHandPanel', values={'_isChildFocused': True}),
                0x02: _o(0x02, 'core.components::ViewStack',
                         values={'_visibleIndex': 0, '_isFocused': focus_on == 'panelsViewStack',
                                 '_isChildFocused': focus_on != 'panelsViewStack'}),
                0x03: _o(0x03, 'map.components::BookmarkListPanelComponent',
                         values={'_isFocused': focus_on == 'bmListPanel',
                                 '_isChildFocused': focus_on in ('bookmarkList', 'row0')}),
                0x04: _o(0x04, 'core.components::VMenu',
                         values={'_isFocused': focus_on == 'bookmarkList',
                                 '_isChildFocused': focus_on == 'row0'}),
                0x05: _o(0x05, 'core.components::VBox',
                         values={'includeInLayoutAndVisible': empty_visible}),
            }
            row_nodes = []
            children = {
                0x01: [nodes[0x02]],
                0x02: [nodes[0x03]],
                0x03: [nodes[0x04], nodes[0x05]],
                0x05: [nodes[0x06], nodes[0x07]],
            }
            texts = {0x06: empty_title, 0x07: empty_desc}
            for idx, rlabel in enumerate(rows):
                rn_addr = 0x20 + idx * 2
                rt_addr = rn_addr + 1
                nodes[rn_addr] = _n(rn_addr, f'row{idx}')
                nodes[rt_addr] = _n(rt_addr, 'labelField', kind='text')
                objs[rn_addr] = _o(
                    rn_addr,
                    'map.components::BookmarkButton' if use_bm_cls else 'core.components::Box',
                    values={'_isFocused': (focus_on == 'row0' and idx == 0)},
                )
                children[rn_addr] = [nodes[rt_addr]]
                texts[rt_addr] = rlabel
                row_nodes.append(nodes[rn_addr])
            children[0x04] = row_nodes
            return _FakeGraph(nodes, objs, children, texts), nodes

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # Scenario 1: Hydrating empty bookmarkList with hidden emptyState -> is_wait_state=True, no fake 'No items'.
                g_hyd, n_hyd = _make_bm_graph(empty_visible=False, rows=(), focus_on='panelsViewStack')
                hit_hyd = _walk_focus_tree(g_hyd, n_hyd[0x01], root_class='MapUIApp')
                self.assertIsNotNone(hit_hyd)
                self.assertTrue(hit_hyd['is_wait_state'])
                self.assertEqual(hit_hyd['texts'], ())
                self.assertNotIn('항목 없음', hit_hyd['texts'])
                self.assertNotIn('No items', hit_hyd['texts'])

                # Scenario 1b: read_active_ui_focus preserves is_wait_state=True snapshot instead of dropping it to None.
                map_root = _o(0x50, 'MapUIApp')
                chosen = (2, 'MapUIApp', 'map_ui', ROOT_PRIORITY['MapUIApp'][2], g_hyd, {'root': '0x50'}, map_root)
                fake_sess = SimpleNamespace(
                    game={'pid': 1}, build_id=BUILD_ID, module_base=0x1000, supports_fast_packet=False,
                    begin=lambda *a, **k: None,
                )
                fake_end = {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 1}
                with (
                    patch('native.hubs.scaleform.focus.identity_key', return_value=(1,)),
                    patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen),
                    patch('native.hubs.scaleform.focus._read_focus_via_focus_manager', return_value=hit_hyd),
                    patch('native.hubs.scaleform.focus._finish_packet', return_value=fake_end),
                ):
                    snap = read_active_ui_focus(fake_sess, game={'pid': 1}, gui_focus=6)
                self.assertIsNotNone(snap)
                self.assertTrue(snap.is_wait_state)
                self.assertEqual(snap.texts, ())

                # Scenario 2: Visible emptyState -> real emptyTitle / emptyDescription, is_wait_state=False.
                g_empty, n_empty = _make_bm_graph(empty_visible=True, rows=(), focus_on='panelsViewStack')
                hit_empty = _walk_focus_tree(g_empty, n_empty[0x01], root_class='MapUIApp')
                self.assertIsNotNone(hit_empty)
                self.assertFalse(hit_empty['is_wait_state'])
                self.assertEqual(hit_empty['texts'], ('No bookmarks', 'Save a system to find it quickly.'))

                # Scenario 3: Populated bookmarkList (plural & singular) with container focus -> count + press-Down cue.
                g_pop2, n_pop2 = _make_bm_graph(empty_visible=False, rows=('Sol', 'Achenar'), focus_on='panelsViewStack')
                hit_pop2 = _walk_focus_tree(g_pop2, n_pop2[0x01], root_class='MapUIApp')
                self.assertFalse(hit_pop2['is_wait_state'])
                expected_2 = '북마크 2개, 아래 키로 선택' if lang == 'ko' else '2 bookmarks, press Down to select'
                self.assertEqual(hit_pop2['texts'], (expected_2,))

                g_pop1, n_pop1 = _make_bm_graph(empty_visible=False, rows=('Sol',), focus_on='bookmarkList', use_bm_cls=False)
                hit_pop1 = _walk_focus_tree(g_pop1, n_pop1[0x01], root_class='MapUIApp')
                self.assertFalse(hit_pop1['is_wait_state'])
                expected_1 = '북마크 1개, 아래 키로 선택' if lang == 'ko' else '1 bookmark, press Down to select'
                self.assertEqual(hit_pop1['texts'], (expected_1,))

                # Scenario 4: Focused BookmarkButton preserves its own label and does not overwrite with count cue.
                g_btn, n_btn = _make_bm_graph(empty_visible=False, rows=('Sol', 'Achenar'), focus_on='row0')
                hit_btn = _walk_focus_tree(g_btn, n_btn[0x01], root_class='MapUIApp')
                self.assertFalse(hit_btn['is_wait_state'])
                self.assertEqual(hit_btn['texts'], ('Sol',))

                # Scenario 5: Unrelated empty container under leftHandPanel / rightHandPanel never fabricates 'No items'.
                for panel_name, panel_cls in (('leftHandPanel', 'LeftHandPanel'), ('rightHandPanel', 'RightHandPanel')):
                    u_nodes = {0x01: _n(0x01, panel_name), 0x02: _n(0x02, 'emptyHolder')}
                    u_objs = {
                        0x01: _o(0x01, f'map.components::{panel_cls}', values={'_isChildFocused': True}),
                        0x02: _o(0x02, 'core.components::VMenu', values={'_isFocused': True}),
                    }
                    u_graph = _FakeGraph(u_nodes, u_objs, {0x01: [u_nodes[0x02]], 0x02: []}, {})
                    u_hit = _walk_focus_tree(u_graph, u_nodes[0x01], root_class='MapUIApp')
                    self.assertIsNotNone(u_hit)
                    self.assertFalse(u_hit['is_wait_state'])
                    self.assertEqual(u_hit['texts'], ())

    def test_map_bookmark_empty_desc_dedup_and_dual_header_format(self):
        from native.hubs.scaleform.screens.map_ui import _peek_map_bookmark_panel_state, _peek_map_ui_context

        long_desc = 'Save a system or station to find it quickly later in the galaxy map bookmarks list.'
        nodes = {
            0x01: _n(0x01, 'leftHandPanel'),
            0x02: _n(0x02, 'panelsViewStack'),
            0x03: _n(0x03, 'bmListPanel'),
            0x04: _n(0x04, 'lhsHeader'),
            0x05: _n(0x05, 'headingLabel', kind='text'),
            0x06: _n(0x06, 'mainHeadingLabel', kind='text'),
            0x07: _n(0x07, 'emptyState', visible=True),
            0x08: _n(0x08, 'emptyTitle', kind='text'),
            0x09: _n(0x09, 'emptyDescription', kind='text'),
            0x0A: _n(0x0A, 'bookmarkList', visible=False),
            0x0B: _n(0x0B, 'row0'),
            0x0C: _n(0x0C, 'labelField', kind='text'),
        }
        objs = {
            0x01: _o(0x01, 'map.components::LeftHandPanel'),
            0x02: _o(0x02, 'core.components::ViewStack', values={'_visibleIndex': 0}),
            0x03: _o(0x03, 'map.components::BookmarkListPanelComponent'),
            0x04: _o(0x04, 'map.components::LHSHeaderDetails'),
            0x07: _o(0x07, 'core.components::VBox', values={'includeInLayoutAndVisible': True}),
            0x0A: _o(0x0A, 'core.components::VMenu'),
            0x0B: _o(0x0B, 'map.components::BookmarkButton'),
        }
        children = {
            0x01: [nodes[0x02]],
            0x02: [nodes[0x03]],
            0x03: [nodes[0x04], nodes[0x07], nodes[0x0A]],
            0x04: [nodes[0x05], nodes[0x06]],
            0x07: [nodes[0x08], nodes[0x09]],
            0x0A: [nodes[0x0B]],
            0x0B: [nodes[0x0C]],
        }
        texts = {
            0x05: 'Bookmarks',
            0x06: 'System',
            0x08: 'No bookmarks',
            0x09: long_desc,
            0x0C: 'Sol',
        }
        refs = {(objs[0x03]['as3'], 'lhsHeader'): objs[0x04]}
        graph = _FakeGraph(nodes, objs, children, texts, refs_map=refs)
        panel_anc = ((nodes[0x01], objs[0x01]['class']), (nodes[0x02], objs[0x02]['class']))
        btn_anc = panel_anc + ((nodes[0x03], objs[0x03]['class']), (nodes[0x0A], objs[0x0A]['class']))

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                sec_lbl, out_texts, out_desc, is_wait = _peek_map_bookmark_panel_state(
                    graph, nodes[0x03], objs[0x03], 'BookmarkListPanelComponent',
                    panel_anc, 'Left panel', (), long_desc, None,
                    prefer_bookmark_summary=True,
                )
                self.assertFalse(is_wait)
                self.assertEqual(sec_lbl, 'Bookmarks, System')
                self.assertEqual(out_texts, ('No bookmarks', long_desc))
                self.assertIsNone(out_desc)

                prev_lvl1 = UIFocusSnapshot(
                    screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
                    section_name='leftHandPanel', section_label='Left panel', popup_label=None,
                    control_name='menuButton', control_class='LHSMenuButton',
                    texts=('System',), gui_focus=6,
                )
                empty_snap = UIFocusSnapshot(
                    screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
                    section_name='leftHandPanel', section_label=sec_lbl, popup_label=None,
                    control_name='bmListPanel', control_class='BookmarkListPanelComponent',
                    texts=out_texts, description=out_desc, gui_focus=6,
                )
                spoken_empty = format_ui_focus(empty_snap, prev_obs=prev_lvl1)
                self.assertIn('Bookmarks, System', spoken_empty)
                self.assertEqual(spoken_empty.count(long_desc), 1)

                btn_sec, _pop, btn_texts, _btn_desc = _peek_map_ui_context(
                    graph, nodes[0x0B], objs[0x0B], 'BookmarkButton', btn_anc,
                    'Left panel', None, ['Sol'], None, None,
                )
                self.assertEqual(btn_sec, 'Bookmarks, System')
                btn_snap = UIFocusSnapshot(
                    screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
                    section_name='leftHandPanel', section_label=btn_sec, popup_label=None,
                    control_name='row0', control_class='BookmarkButton',
                    texts=btn_texts, gui_focus=6,
                )
                spoken_btn = format_ui_focus(btn_snap, prev_obs=empty_snap)
                self.assertNotIn('Bookmarks, System', spoken_btn)
                self.assertIn('Sol', spoken_btn)

    def test_map_bookmark_panel_hardening_bfs_truncation_budget_and_popup_guard(self):
        from native.hubs.scaleform.screens import map_ui as map_ui_mod

        skip_names = (
            'vScrollbar', 'backgroundIconAsset', 'lhsHeader', 'emptyState',
            'background', 'track', 'thumb', 'hitBox',
        )

        def _make_list_panel_graph(*, pre_skip=0, row_count=0, row_cls='map.components::BookmarkButton',
                                   with_row_text=True, focus_on='bookmarkList'):
            nodes = {
                0x01: _n(0x01, 'leftHandPanel'),
                0x02: _n(0x02, 'panelsViewStack'),
                0x03: _n(0x03, 'bmListPanel'),
                0x04: _n(0x04, 'bookmarkList'),
            }
            objs = {
                0x01: _o(0x01, 'map.components::LeftHandPanel', values={'_isChildFocused': True}),
                0x02: _o(0x02, 'core.components::ViewStack',
                         values={'_visibleIndex': 0, '_isFocused': False, '_isChildFocused': True}),
                0x03: _o(0x03, 'map.components::BookmarkListPanelComponent',
                         values={'_isFocused': False, '_isChildFocused': True}),
                0x04: _o(0x04, 'core.components::VMenu',
                         values={'_isFocused': focus_on == 'bookmarkList', '_isChildFocused': False}),
            }
            children = {0x01: [nodes[0x02]], 0x02: [nodes[0x03]], 0x03: [nodes[0x04]]}
            texts = {}
            list_children = []
            for i in range(pre_skip):
                addr = 0x100 + i
                nodes[addr] = _n(addr, skip_names[i % len(skip_names)])
                objs[addr] = _o(addr, 'core.components::Box')
                list_children.append(nodes[addr])
            for i in range(row_count):
                r_addr = 0x200 + i * 2
                t_addr = r_addr + 1
                nodes[r_addr] = _n(r_addr, f'row{i}')
                objs[r_addr] = _o(r_addr, row_cls)
                if with_row_text:
                    nodes[t_addr] = _n(t_addr, 'labelField', kind='text')
                    children[r_addr] = [nodes[t_addr]]
                    texts[t_addr] = f'Bookmark {i}'
                else:
                    children[r_addr] = []
                list_children.append(nodes[r_addr])
            children[0x04] = list_children
            return _FakeGraph(nodes, objs, children, texts), nodes

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # (a) >20 skipped chrome children before BookmarkButton rows do not exhaust max_nodes=48.
                g_skip, n_skip = _make_list_panel_graph(pre_skip=24, row_count=4)
                self.assertEqual(
                    map_ui_mod._count_visible_bookmark_rows(g_skip, n_skip[0x04], None, max_nodes=48, max_depth=3),
                    (4, False),
                )
                hit_skip = _walk_focus_tree(g_skip, n_skip[0x01], root_class='MapUIApp')
                self.assertIsNotNone(hit_skip)
                self.assertFalse(hit_skip['is_wait_state'])
                exp_skip = '북마크 4개, 아래 키로 선택' if lang == 'ko' else '4 bookmarks, press Down to select'
                self.assertEqual(hit_skip['texts'], (exp_skip,))

                # (b) >32 visible BookmarkButton rows sets truncated=True and announces 32+.
                g_trunc, n_trunc = _make_list_panel_graph(row_count=35)
                self.assertEqual(
                    map_ui_mod._count_visible_bookmark_rows(g_trunc, n_trunc[0x04], None, max_nodes=48, max_depth=3),
                    (32, True),
                )
                hit_trunc = _walk_focus_tree(g_trunc, n_trunc[0x01], root_class='MapUIApp')
                self.assertIsNotNone(hit_trunc)
                self.assertFalse(hit_trunc['is_wait_state'])
                exp_trunc = '북마크 32개 이상, 아래 키로 선택' if lang == 'ko' else '32+ bookmarks, press Down to select'
                self.assertEqual(hit_trunc['texts'], (exp_trunc,))

                # (c) Fallback non-BookmarkButton containers stay strictly bounded to <= max_nodes (12 x 4 = 48).
                real_collect = map_ui_mod._collect_named_texts
                for with_text, exp_count in ((False, 0), (True, 12)):
                    g_fb, n_fb = _make_list_panel_graph(
                        row_count=15, row_cls='core.components::Box', with_row_text=with_text,
                    )
                    calls = []

                    def _spy_collect(graph, node, *, max_nodes=48, _calls=calls, _real=real_collect):
                        _calls.append((node['address'], max_nodes))
                        return _real(graph, node, max_nodes=max_nodes)

                    with patch.object(map_ui_mod, '_collect_named_texts', side_effect=_spy_collect):
                        res = map_ui_mod._count_visible_bookmark_rows(
                            g_fb, n_fb[0x04], None, max_nodes=48, max_depth=3,
                        )
                    self.assertEqual(res, (exp_count, True))
                    self.assertEqual(len(calls), 12)
                    self.assertTrue(all(m == 4 for _, m in calls))
                    self.assertLessEqual(sum(m for _, m in calls), 48)
                    if with_text:
                        hit_fb = _walk_focus_tree(g_fb, n_fb[0x01], root_class='MapUIApp')
                        self.assertFalse(hit_fb['is_wait_state'])
                        exp_fb = '북마크 12개 이상, 아래 키로 선택' if lang == 'ko' else '12+ bookmarks, press Down to select'
                        self.assertEqual(hit_fb['texts'], (exp_fb,))

                # (d1) BookmarkManagementPopup with empty bookmarkList child keeps popup text and is_wait_state=False.
                p_nodes = {
                    0x01: _n(0x01, 'content'),
                    0x02: _n(0x02, 'bookmarkManagementPopup'),
                    0x03: _n(0x03, 'tabToolTip', kind='text'),
                    0x04: _n(0x04, 'bookmarkList'),
                }
                p_objs = {
                    0x01: _o(0x01, 'components::Content', values={'_isChildFocused': True}),
                    0x02: _o(0x02, 'map.popups::BookmarkManagementPopup', values={'_isChildFocused': True}),
                    0x04: _o(0x04, 'core.components::VMenu', values={'_isFocused': True}),
                }
                p_graph = _FakeGraph(
                    p_nodes, p_objs,
                    {0x01: [p_nodes[0x02]], 0x02: [p_nodes[0x03], p_nodes[0x04]], 0x04: []},
                    {0x03: 'Manage Bookmarks'},
                )
                p_hit = _walk_focus_tree(p_graph, p_nodes[0x01], root_class='MapUIApp')
                self.assertIsNotNone(p_hit)
                self.assertEqual(p_hit['popup_label'], POPUP_LABELS['BookmarkManagementPopup'])
                self.assertFalse(p_hit['is_wait_state'])
                self.assertEqual(p_hit['texts'], ('Manage Bookmarks',))

                # (d2) Differently-named VMenu ('filterMenu') under BookmarkListPanelComponent is not overwritten.
                f_nodes = {
                    0x01: _n(0x01, 'leftHandPanel'),
                    0x02: _n(0x02, 'panelsViewStack'),
                    0x03: _n(0x03, 'bmListPanel'),
                    0x04: _n(0x04, 'bookmarkList'),
                    0x05: _n(0x05, 'row0'),
                    0x06: _n(0x06, 'labelField', kind='text'),
                    0x07: _n(0x07, 'filterMenu'),
                    0x08: _n(0x08, 'labelField', kind='text'),
                }
                f_objs = {
                    0x01: _o(0x01, 'map.components::LeftHandPanel', values={'_isChildFocused': True}),
                    0x02: _o(0x02, 'core.components::ViewStack', values={'_visibleIndex': 0, '_isChildFocused': True}),
                    0x03: _o(0x03, 'map.components::BookmarkListPanelComponent', values={'_isChildFocused': True}),
                    0x04: _o(0x04, 'core.components::VMenu', values={'_isFocused': False}),
                    0x05: _o(0x05, 'map.components::BookmarkButton'),
                    0x07: _o(0x07, 'core.components::VMenu', values={'_isFocused': True}),
                }
                f_graph = _FakeGraph(
                    f_nodes, f_objs,
                    {
                        0x01: [f_nodes[0x02]], 0x02: [f_nodes[0x03]],
                        0x03: [f_nodes[0x04], f_nodes[0x07]],
                        0x04: [f_nodes[0x05]], 0x05: [f_nodes[0x06]], 0x07: [f_nodes[0x08]],
                    },
                    {0x06: 'Sol', 0x08: 'All bookmarks'},
                )
                f_hit = _walk_focus_tree(f_graph, f_nodes[0x01], root_class='MapUIApp')
                self.assertIsNotNone(f_hit)
                self.assertFalse(f_hit['is_wait_state'])
                self.assertEqual(f_hit['texts'], ('All bookmarks',))

    def test_map_bookmark_panel_tolerates_builtin_sprite_traits_and_filters_fallback_rows(self):
        from native.hubs.scaleform.screens import map_ui as map_ui_mod

        class _BuiltinTraitsGraph(_FakeGraph):
            def class_name(self, obj):
                if obj['class'] is None:
                    raise ValueError('classname_traits_type_unverified')
                return obj['class']

        skip_names = (
            'vScrollbar', 'backgroundIconAsset', 'lhsHeader', 'emptyState',
            'background', 'track', 'thumb', 'hitBox',
        )

        def _make_sprite_graph(*, panel_cls, rows, focus_on='bookmarkList'):
            nodes = {
                0x01: _n(0x01, 'leftHandPanel'),
                0x02: _n(0x02, 'panelsViewStack'),
                0x03: _n(0x03, 'bmListPanel'),
                0x04: _n(0x04, 'bookmarkList'),
                0x05: _n(0x05, '_content'),
            }
            objs = {
                0x01: _o(0x01, 'map.components::LeftHandPanel', values={'_isChildFocused': True}),
                0x02: _o(0x02, 'core.components::ViewStack',
                         values={'_visibleIndex': 0, '_isFocused': focus_on == 'panelsViewStack',
                                 '_isChildFocused': focus_on != 'panelsViewStack'}),
                0x03: _o(0x03, panel_cls,
                         values={'_isFocused': False, '_isChildFocused': focus_on == 'bookmarkList'}),
                0x04: _o(0x04, 'core.components::VMenu',
                         values={'_isFocused': focus_on == 'bookmarkList', '_isChildFocused': False}),
                0x05: _o(0x05, None),  # built-in Flash Sprite raising classname_traits_type_unverified
            }
            children = {
                0x01: [nodes[0x02]],
                0x02: [nodes[0x03]],
                0x03: [nodes[0x04]],
                0x04: [nodes[0x05]],
            }
            texts = {}
            row_nodes = []
            for idx, rlabel in enumerate(rows):
                r_addr = 0x20 + idx * 2
                t_addr = r_addr + 1
                nodes[r_addr] = _n(r_addr, f'row{idx}')
                nodes[t_addr] = _n(t_addr, 'labelField', kind='text')
                objs[r_addr] = _o(r_addr, 'map.components::BookmarkButton')
                children[r_addr] = [nodes[t_addr]]
                texts[t_addr] = rlabel
                row_nodes.append(nodes[r_addr])
            children[0x05] = row_nodes
            return _BuiltinTraitsGraph(nodes, objs, children, texts), nodes

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                # (a1) Built-in Flash Sprite wrapper inside bookmarkList does not raise and counts BookmarkButton rows.
                g_bm2, n_bm2 = _make_sprite_graph(
                    panel_cls='map.components::BookmarkListPanelComponent',
                    rows=('Sol', 'Achenar'),
                    focus_on='bookmarkList',
                )
                self.assertEqual(map_ui_mod._count_visible_bookmark_rows(g_bm2, n_bm2[0x04], None), (2, False))
                hit_bm2 = _walk_focus_tree(g_bm2, n_bm2[0x01], root_class='MapUIApp')
                self.assertIsNotNone(hit_bm2)
                self.assertFalse(hit_bm2['is_wait_state'])
                exp_2 = '북마크 2개, 아래 키로 선택' if lang == 'ko' else '2 bookmarks, press Down to select'
                self.assertEqual(hit_bm2['texts'], (exp_2,))

                # (a2) Built-in Flash Sprite child inside panelsViewStack wrapping bookmarkList + Sprite + BookmarkButton.
                g_vs1, n_vs1 = _make_sprite_graph(
                    panel_cls=None,
                    rows=('Sol',),
                    focus_on='panelsViewStack',
                )
                hit_vs1 = _walk_focus_tree(g_vs1, n_vs1[0x01], root_class='MapUIApp')
                self.assertIsNotNone(hit_vs1)
                self.assertFalse(hit_vs1['is_wait_state'])
                exp_1 = '북마크 1개, 아래 키로 선택' if lang == 'ko' else '1 bookmark, press Down to select'
                self.assertEqual(hit_vs1['texts'], (exp_1,))

                # (b) >32 skipped chrome children ahead of non-BookmarkButton fallback rows still detects rows and truncates >12.
                fb_nodes = {
                    0x01: _n(0x01, 'leftHandPanel'),
                    0x02: _n(0x02, 'panelsViewStack'),
                    0x03: _n(0x03, 'bmListPanel'),
                    0x04: _n(0x04, 'bookmarkList'),
                }
                fb_objs = {
                    0x01: _o(0x01, 'map.components::LeftHandPanel', values={'_isChildFocused': True}),
                    0x02: _o(0x02, 'core.components::ViewStack',
                             values={'_visibleIndex': 0, '_isFocused': False, '_isChildFocused': True}),
                    0x03: _o(0x03, 'map.components::BookmarkListPanelComponent',
                             values={'_isFocused': False, '_isChildFocused': True}),
                    0x04: _o(0x04, 'core.components::VMenu',
                             values={'_isFocused': True, '_isChildFocused': False}),
                }
                fb_children = {0x01: [fb_nodes[0x02]], 0x02: [fb_nodes[0x03]], 0x03: [fb_nodes[0x04]]}
                fb_texts = {}
                list_children = []
                for i in range(36):
                    addr = 0x100 + i
                    fb_nodes[addr] = _n(addr, skip_names[i % len(skip_names)])
                    fb_objs[addr] = _o(addr, 'core.components::Box')
                    list_children.append(fb_nodes[addr])
                for i in range(15):
                    r_addr = 0x200 + i * 2
                    t_addr = r_addr + 1
                    fb_nodes[r_addr] = _n(r_addr, f'row{i}')
                    fb_nodes[t_addr] = _n(t_addr, 'labelField', kind='text')
                    fb_objs[r_addr] = _o(r_addr, 'core.components::Box')
                    fb_children[r_addr] = [fb_nodes[t_addr]]
                    fb_texts[t_addr] = f'Bookmark {i}'
                    list_children.append(fb_nodes[r_addr])
                fb_children[0x04] = list_children
                g_fb = _FakeGraph(fb_nodes, fb_objs, fb_children, fb_texts)

                visible_rows = map_ui_mod._visible_row_children(g_fb, fb_nodes[0x04])
                self.assertEqual(len(visible_rows), 15)
                self.assertEqual(visible_rows[0]['name'], 'row0')
                self.assertEqual(
                    map_ui_mod._count_visible_bookmark_rows(g_fb, fb_nodes[0x04], None, max_nodes=48, max_depth=3),
                    (12, True),
                )
                hit_fb = _walk_focus_tree(g_fb, fb_nodes[0x01], root_class='MapUIApp')
                self.assertIsNotNone(hit_fb)
                self.assertFalse(hit_fb['is_wait_state'])
                exp_fb = '북마크 12개 이상, 아래 키로 선택' if lang == 'ko' else '12+ bookmarks, press Down to select'
                self.assertEqual(hit_fb['texts'], (exp_fb,))


if __name__ == '__main__':
    unittest.main()
