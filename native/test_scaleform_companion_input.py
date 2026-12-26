"""Offline KO/EN regression tests for Wave 2 companion input-scope resolver and station tabs."""
from __future__ import annotations

import unittest

from native.scaleform import companion, focus_extract, focus_format
from native.scaleform.models import UIFocusSnapshot


def _n(addr: int, name: str | None, *, kind: str = 'container', vis: bool = True) -> dict:
    return {'address': addr, 'name': name, 'kind': kind, 'own_visible': vis, 'owner_slot': 0, 'path': []}


def _o(addr: int, cls: str, *, values: dict | None = None, refs: dict | None = None, vis: bool = True) -> dict:
    return {
        'as3': addr, 'traits': addr, 'owner_slot': 0, 'display': addr,
        'cls': cls, 'values': dict(values or {}), 'refs': dict(refs or {}),
        'own_visible': vis,
    }


class _FakeMenu:
    def __init__(self, children_map, text_map=None) -> None:
        self._children = children_map
        self._texts = text_map or {}

    def children(self, node):
        return self._children.get(node['address'], ())

    def text(self, node):
        return self._texts.get(node['address'], '')


class _FakeGraph:
    def __init__(self, nodes, objs, children_map, text_map=None) -> None:
        self.nodes = nodes
        self._objs = objs
        self.menu = _FakeMenu(children_map, text_map)

    def from_display(self, addr, _slot):
        return self._objs.get(addr)

    def class_name(self, item):
        return item['cls']

    def reference(self, item, field_name, text: bool = False):
        return item.get('refs', {}).get(field_name)

    def value(self, item, field_name, kind: str):
        val = item.get('values', {}).get(field_name)
        if kind == 'string_node':
            return val if isinstance(val, str) else None
        return val


class TestCompanionInputScope(unittest.TestCase):
    def _build_limpet_dialog(self, qty: int, cost: str, *, stepper_on_conf: bool = False):
        panel = _n(0x01, 'limpetRestockPanel')
        item = _n(0x02, 'limpetPurchaseItem')
        conf = _n(0x03, 'confirmationDisplay')
        stepper = _n(0x04, 'additionalItemAsComp')
        cancel_btn = _n(0x05, 'cancelButton')
        cancel_txt = _n(0x06, 'labelField', kind='text')
        cost_txt = _n(0x07, 'costField', kind='text')
        cargo_txt = _n(0x08, 'cargo', kind='text')
        jump_txt = _n(0x09, 'jumpRange', kind='text')
        nodes = {n['address']: n for n in (panel, item, conf, stepper, cancel_btn, cancel_txt, cost_txt, cargo_txt, jump_txt)}
        stepper_ref = {'display': 0x04, 'owner_slot': 0, 'own_visible': True}
        objs = {
            0x01: _o(0x01, 'stationservices.components::LimpetRestockPanel', refs={'cargo': {'display': 0x08, 'owner_slot': 0, 'text': 'Cargo 12 / 64'}, 'jumpRange': {'display': 0x09, 'owner_slot': 0, 'text': 'Jump 34.2 Ly'}}),
            0x02: _o(0x02, 'stationservices.components.ItemRenderers::LimpetPurchaseItem', refs={} if stepper_on_conf else {'additionalItemAsComp': stepper_ref}),
            0x03: _o(0x03, 'stationservices.components::ConfirmationDataDisplay', refs={
                'costField': {'display': 0x07, 'owner_slot': 0, 'text': cost},
                **({'additionalItemAsComp': stepper_ref} if stepper_on_conf else {}),
            }),
            0x04: _o(0x04, 'stationservices.components.ItemRenderers::LimpetStepper', values={
                '_currValue': float(qty),
                'stationservices.components.ItemRenderers:LimpetStepper::_startValue': 0.0,
                '_maxValue': 16.0,
            }),
            0x05: _o(0x05, 'core.components::Button', values={'_isFocused': True}),
        }
        g = _FakeGraph(
            nodes, objs,
            {
                0x01: [item, cargo_txt, jump_txt],
                0x02: [conf] if stepper_on_conf else [conf, stepper],
                0x03: [cancel_btn, cost_txt, stepper] if stepper_on_conf else [cancel_btn, cost_txt],
                0x05: [cancel_txt],
            },
            {0x06: 'Cancel', 0x07: cost, 0x08: 'Cargo 12 / 64', 0x09: 'Jump 34.2 Ly'},
        )
        anc = (
            (panel, 'stationservices.components::LimpetRestockPanel'),
            (item, 'stationservices.components.ItemRenderers::LimpetPurchaseItem'),
            (conf, 'stationservices.components::ConfirmationDataDisplay'),
        )
        return g, cancel_btn, objs[0x05], anc, conf

    def _run_limpet_ticks(self, *, stepper_on_conf: bool) -> list[str]:
        prev_snap = None
        speeches: list[str] = []
        for qty, cost in ((0, '0 Cr'), (1, '101 Cr'), (7, '707 Cr')):
            g, btn, btn_obj, anc, conf = self._build_limpet_dialog(qty, cost, stepper_on_conf=stepper_on_conf)
            hit = focus_extract._extract_focused_node_hit(
                g, btn, btn_obj, btn_obj['cls'],
                root_class='StationContactApp',
                section_name='AdvancedMaintenanceLayout',
                section_label='Advanced Maintenance',
                ancestors=anc,
                focus_locked=True,
                focus_locked_above=conf['address'],
            )
            self.assertIsNotNone(hit)
            snap = UIFocusSnapshot(
                screen_kind='station_service',
                root_class='StationContactApp',
                screen_label='Station Facilities',
                section_name=hit['section_name'],
                section_label=hit['section_label'],
                popup_label=hit['popup_label'],
                control_name=hit['control_name'],
                control_class=hit['control_class'],
                texts=hit['texts'],
                description=hit['description'],
                companion_texts=hit['companion_texts'],
                focus_locked=hit['focus_locked'],
            )
            speeches.append(focus_format.format_ui_focus(snap, prev_obs=prev_snap))
            prev_snap = snap
        return speeches

    def test_limpet_locked_confirmation_ticks_0_to_1_to_7(self) -> None:
        for stepper_on_conf in (True, False):
            with self.subTest(stepper_on_conf=stepper_on_conf):
                speeches = self._run_limpet_ticks(stepper_on_conf=stepper_on_conf)
                self.assertIn('Cancel', speeches[0])
                self.assertIn('0 / 16', speeches[0])
                self.assertIn('0 Cr', speeches[0])
                self.assertIn('1 / 16 (+1)', speeches[1])
                self.assertIn('101 Cr', speeches[1])
                self.assertNotIn('Cancel', speeches[1])
                self.assertIn('7 / 16 (+7)', speeches[2])
                self.assertIn('707 Cr', speeches[2])
                self.assertNotIn('Cancel', speeches[2])

    def test_generic_locked_unknown_panel_reads_companion_stepper(self) -> None:
        panel = _n(0x10, 'mysteryModal')
        stepper = _n(0x11, 'qty')
        btn = _n(0x12, 'confirmBtn')
        lbl = _n(0x13, 'labelField', kind='text')
        nodes = {n['address']: n for n in (panel, stepper, btn, lbl)}
        objs = {
            0x10: _o(0x10, 'custom::MysteryModal'),
            0x11: _o(0x11, 'core.components::NumericStepper', values={'_currValue': 3.0, '_maxValue': 10.0}),
            0x12: _o(0x12, 'core.components::Button', values={'_isFocused': True}),
        }
        g = _FakeGraph(nodes, objs, {0x10: [stepper, btn], 0x12: [lbl]}, {0x13: 'Confirm'})
        hit = focus_extract._extract_focused_node_hit(
            g, btn, objs[0x12], objs[0x12]['cls'],
            root_class='UnknownApp',
            ancestors=((panel, 'custom::MysteryModal'),),
            focus_locked=True,
            focus_locked_above=panel['address'],
        )
        self.assertEqual(hit['companion_texts'], ('3 / 10',))
        self.assertTrue(hit['focus_locked'])

    def test_search_and_rescue_confirm_reads_companion_stepper(self) -> None:
        sar = _n(0x20, 'sarPanel')
        stepper = _n(0x21, 'amount')
        btn = _n(0x22, 'confirmButton')
        lbl = _n(0x23, 'labelField', kind='text')
        nodes = {n['address']: n for n in (sar, stepper, btn, lbl)}
        objs = {
            0x20: _o(0x20, 'stationservices.components::SearchAndRescuePanel'),
            0x21: _o(0x21, 'core.components::NumericStepper', values={'_currValue': 4.0, '_maxValue': 9.0}),
            0x22: _o(0x22, 'core.components::Button', values={'_isFocused': True}),
        }
        g = _FakeGraph(nodes, objs, {0x20: [stepper, btn], 0x22: [lbl]}, {0x23: 'Hand In'})
        hit = focus_extract._extract_focused_node_hit(
            g, btn, objs[0x22], objs[0x22]['cls'],
            root_class='StationContactApp',
            section_name='SearchAndRescuePanel',
            section_label='Search and Rescue',
            ancestors=((sar, 'stationservices.components::SearchAndRescuePanel'),),
        )
        self.assertEqual(hit['companion_texts'], ('4 / 9',))

    def test_toggled_category_tab_with_hidden_tooltip_falls_back_to_icon(self) -> None:
        layout = _n(0x30, 'layout')
        tip = _n(0x31, 'tabToolTip', vis=False)
        tab = _n(0x32, 'limpetsTab')
        nodes = {n['address']: n for n in (layout, tip, tab)}
        objs = {
            0x30: _o(0x30, 'stationservices.components::AdvancedMaintenanceLayout', refs={'tabToolTip': {'display': 0x31, 'owner_slot': 0, 'own_visible': False}}),
            0x31: _o(0x31, 'stationservices.components::ButtonToolTip', vis=False),
            0x32: _o(0x32, 'stationservices.components.ItemRenderers::CategoryTabButton', values={'_isFocused': True, '_toggled': True, '_icon': 'RestockLimpetsIcon_26px'}),
        }
        g = _FakeGraph(nodes, objs, {0x30: [tip, tab], 0x32: []})
        hit = focus_extract._extract_focused_node_hit(
            g, tab, objs[0x32], objs[0x32]['cls'],
            root_class='StationContactApp',
            section_name='AdvancedMaintenanceLayout',
            section_label='Advanced Maintenance',
            ancestors=((layout, 'stationservices.components::AdvancedMaintenanceLayout'),),
        )
        self.assertEqual(hit['texts'], ('Restock Limpets',))
        self.assertNotIn('No items', hit['texts'])
        self.assertNotIn('항목 없음', hit['texts'])

    def test_walk_focus_tree_forwards_locked_scope_to_companion_resolver(self) -> None:
        from native.scaleform.focus_walk import _walk_focus_tree

        scope = _n(0x40, 'lockedModal')
        stepper = _n(0x41, 'qty')
        btn = _n(0x42, 'confirmBtn')
        lbl = _n(0x43, 'labelField', kind='text')
        nodes = {n['address']: n for n in (scope, stepper, btn, lbl)}
        objs = {
            0x40: _o(0x40, 'custom::LockedModal', values={'_isChildFocused': True}),
            0x41: _o(0x41, 'core.components::NumericStepper', values={'_currValue': 2.0, '_maxValue': 8.0}),
            0x42: _o(0x42, 'core.components::Button', values={'_isFocused': True}),
        }
        g = _FakeGraph(nodes, objs, {0x40: [stepper, btn], 0x42: [lbl]}, {0x43: 'Confirm'})
        hit = _walk_focus_tree(
            g, scope, root_class='UnknownApp',
            focus_locked=True, focus_locked_above=scope['address'],
        )
        self.assertIsNotNone(hit)
        self.assertTrue(hit['focus_locked'])
        self.assertEqual(hit['companion_texts'], ('2 / 8',))

    def test_companion_tick_speaks_enabled_availability_transition_ko_and_en(self) -> None:
        import os
        from unittest.mock import patch

        base_kw = dict(
            screen_kind='station_service', root_class='StationContactApp',
            screen_label='Station Facilities', section_name='AdvancedMaintenanceLayout',
            section_label='Advanced Maintenance', popup_label=None,
            control_name='confirmButton', control_class='core.components::Button',
            texts=('Confirm',), focus_locked=True,
        )
        s0 = UIFocusSnapshot(**base_kw, companion_texts=('0 / 16',), enabled=False)
        s1 = UIFocusSnapshot(**base_kw, companion_texts=('1 / 16 (+1)', '101 Cr'), enabled=True)
        s2 = UIFocusSnapshot(**base_kw, companion_texts=('17 / 16 (+17)', '1,717 Cr'), enabled=False)

        with patch.dict(os.environ, {'ELITE_ACCESS_LANG': 'en'}):
            txt_en_enable = focus_format.format_ui_focus(s1, prev_obs=s0)
            txt_en_disable = focus_format.format_ui_focus(s2, prev_obs=s1)
        self.assertIn('Confirm', txt_en_enable)
        self.assertIn('1 / 16 (+1)', txt_en_enable)
        self.assertNotIn('unavailable', txt_en_enable)
        self.assertIn('Confirm', txt_en_disable)
        self.assertIn('unavailable', txt_en_disable)

        with patch.dict(os.environ, {'ELITE_ACCESS_LANG': 'ko'}):
            txt_ko_disable = focus_format.format_ui_focus(s2, prev_obs=s1)
        self.assertIn('Confirm', txt_ko_disable)
        self.assertIn('사용할 수 없음', txt_ko_disable)

    def test_direct_limpet_confirmation_button_reads_label_and_description(self) -> None:
        btn = _n(0x50, 'limpetConfirm')
        lbl = _n(0x51, 'labelField', kind='text')
        desc = _n(0x52, 'descriptionField', kind='text')
        nodes = {0x50: btn, 0x51: lbl, 0x52: desc}
        objs = {
            0x50: _o(0x50, 'stationservices.components.ItemRenderers::LimpetConfirmationButton', values={'_isFocused': True}, refs={
                'labelField': {'display': 0x51, 'owner_slot': 0, 'text': 'Restock Limpets'},
                'descriptionField': {'display': 0x52, 'owner_slot': 0, 'text': '101 Cr per drone'},
            }),
        }
        g = _FakeGraph(nodes, objs, {0x50: []})
        hit = focus_extract._extract_focused_node_hit(
            g, btn, objs[0x50], objs[0x50]['cls'],
            root_class='StationContactApp',
        )
        self.assertEqual(hit['texts'], ('Restock Limpets',))
        self.assertIn('101 Cr per drone', hit['description'])

    def test_non_stepper_additional_item_does_not_hijack_companion_discovery(self) -> None:
        from native.scaleform import companion

        conf = _n(0x60, 'confirmationDisplay')
        lbl_widget = _n(0x61, 'additionalItemAsComp')
        real_stepper = _n(0x62, 'stepper')
        btn = _n(0x63, 'cancelButton')
        lbl_txt = _n(0x64, 'infoText', kind='text')
        nodes = {n['address']: n for n in (conf, lbl_widget, real_stepper, btn, lbl_txt)}
        objs = {
            0x60: _o(0x60, 'stationservices.components::ConfirmationDataDisplay', refs={
                'additionalItemAsComp': {'display': 0x61, 'owner_slot': 0, 'own_visible': True},
            }),
            0x61: _o(0x61, 'core.components::Label'),
            0x62: _o(0x62, 'core.components::NumericStepper', values={'_currValue': 5.0, '_maxValue': 12.0}),
            0x63: _o(0x63, 'core.components::Button', values={'_isFocused': True}),
        }
        g_with_stepper = _FakeGraph(nodes, objs, {0x60: [lbl_widget, real_stepper, btn], 0x61: [lbl_txt]}, {0x64: 'Static note'})
        _d, comp = companion.resolve_companion_input_context(
            g_with_stepper, btn, 'Button',
            ((conf, 'stationservices.components::ConfirmationDataDisplay'),), None,
        )
        self.assertEqual(comp, ('5 / 12',))

        # Without a real stepper, non-stepper additionalItemAsComp must yield empty companion_texts.
        g_no_stepper = _FakeGraph(nodes, objs, {0x60: [lbl_widget, btn], 0x61: [lbl_txt]}, {0x64: 'Static note'})
        _d2, comp2 = companion.resolve_companion_input_context(
            g_no_stepper, btn, 'Button',
            ((conf, 'stationservices.components::ConfirmationDataDisplay'),), None,
        )
        self.assertEqual(comp2, ())

    def test_check_hud_popup_focus_forwards_lock_scope(self) -> None:
        from unittest.mock import patch
        from native.scaleform import focus_popups

        popup = _n(0x70, 'popup')
        btn = _n(0x71, 'confirmButton')
        lbl = _n(0x72, 'labelField', kind='text')
        nodes = {0x70: popup, 0x71: btn, 0x72: lbl}
        objs = {
            0x70: _o(0x70, 'core.components::PopUp'),
            0x71: _o(0x71, 'core.components::Button', values={'_isFocused': True}),
        }
        g = _FakeGraph(nodes, objs, {0x70: [btn], 0x71: [lbl]}, {0x72: 'OK'})
        seen_kwargs = {}

        def _fake_extract(*_a, **kw):
            seen_kwargs.update(kw)
            return {'texts': ('OK',), 'toggled': None, 'is_text_input': False}

        with patch.object(focus_popups, '_read_hud_popup_focused_ref', return_value=(0x71, None)), \
             patch.object(focus_popups, '_extract_focused_node_hit', side_effect=_fake_extract):
            focus_popups._check_hud_popup_focus(
                g, popup, objs[0x70], cache=None,
                section_name=None, section_label=None, popup_label='Confirm',
                short_cls='PopUp', root_class='UnknownApp',
                focus_locked=True, focus_locked_above=0x70,
            )
        self.assertTrue(seen_kwargs.get('focus_locked'))
        self.assertEqual(seen_kwargs.get('focus_locked_above'), 0x70)

    def test_companion_tick_bypasses_fast_path_on_toggled_or_expanded_change(self) -> None:
        import os
        from unittest.mock import patch

        base_kw = dict(
            screen_kind='station_service', root_class='StationContactApp',
            screen_label='Station Facilities', section_name='AdvancedMaintenanceLayout',
            section_label='Advanced Maintenance', popup_label=None,
            control_name='confirmButton', control_class='core.components::Button',
            texts=('Options',), enabled=True, focus_locked=True,
        )
        s0 = UIFocusSnapshot(**base_kw, companion_texts=('1 / 8',), toggled=False, expanded=False)
        s_tog = UIFocusSnapshot(**base_kw, companion_texts=('2 / 8',), toggled=True, expanded=False)
        s_exp = UIFocusSnapshot(**base_kw, companion_texts=('3 / 8',), toggled=True, expanded=True)
        with patch.dict(os.environ, {'ELITE_ACCESS_LANG': 'en'}):
            t_tog = focus_format.format_ui_focus(s_tog, prev_obs=s0)
            t_exp = focus_format.format_ui_focus(s_exp, prev_obs=s_tog)
        self.assertIn('Options', t_tog)
        self.assertIn('selected', t_tog)
        self.assertIn('Options', t_exp)
        self.assertIn('expanded', t_exp)

    def test_limpet_stepper_suppresses_bare_denominator_label_and_attaches_delta_to_value(self) -> None:
        st_node = _n(0x80, 'limpetStepper')
        lbl_node = _n(0x81, 'labelField', kind='text')
        nodes = {0x80: st_node, 0x81: lbl_node}
        objs_delta = {
            0x80: _o(
                0x80,
                'stationservices.components.ItemRenderers::LimpetStepper',
                values={'_currValue': 19.0, '_maxValue': 96.0, '_startValue': 20.0},
                refs={'labelField': {'display': 0x81, 'owner_slot': 0, 'own_visible': True, 'text': '/96'}},
            ),
        }
        g_delta = _FakeGraph(nodes, objs_delta, {0x80: [lbl_node]}, {0x81: '/96'})
        self.assertEqual(
            companion._read_stepper_with_delta(g_delta, st_node, objs_delta[0x80], 'LimpetStepper', (), None),
            ('19 / 96 (-1)',),
        )

        objs_same = {
            0x80: _o(
                0x80,
                'stationservices.components.ItemRenderers::LimpetStepper',
                values={'_currValue': 20.0, '_maxValue': 96.0, '_startValue': 20.0},
                refs={'labelField': {'display': 0x81, 'owner_slot': 0, 'own_visible': True, 'text': '/96'}},
            ),
        }
        g_same = _FakeGraph(nodes, objs_same, {0x80: [lbl_node]}, {0x81: '/96'})
        self.assertEqual(
            companion._read_stepper_with_delta(g_same, st_node, objs_same[0x80], 'LimpetStepper', (), None),
            ('20 / 96',),
        )

        objs_titled = {
            0x80: _o(
                0x80,
                'stationservices.components.ItemRenderers::LimpetStepper',
                values={'_currValue': 19.0, '_maxValue': 96.0, '_startValue': 20.0, '_label': 'Limpets'},
            ),
        }
        g_titled = _FakeGraph({0x80: st_node}, objs_titled, {0x80: []})
        self.assertEqual(
            companion._read_stepper_with_delta(g_titled, st_node, objs_titled[0x80], 'LimpetStepper', (), None),
            ('Limpets', '19 / 96 (-1)'),
        )


if __name__ == '__main__':
    unittest.main()
