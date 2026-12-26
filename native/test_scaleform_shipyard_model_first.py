"""Offline KO/EN regression tests for Wave 3 Data-First Shipyard and hidden-tooltip _data fallbacks."""
from __future__ import annotations

import unittest

from native.scaleform import focus_extract
from native.scaleform.screens import missions_and_codex, outfitting_helpers, shipyard, station_services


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


class TestShipyardModelFirst(unittest.TestCase):
    def test_reexport_preserved_on_station_services(self) -> None:
        self.assertIs(station_services._peek_ship_shop_context, shipyard._peek_ship_shop_context)

    def test_stored_ship_menu_item_with_45_bg_children_reads_data_model(self) -> None:
        bgs = [_n(0x100 + i, 'remoteShipBG' if i % 2 == 0 else 'inTransitBG') for i in range(45)]
        card = _n(0x01, 'storedShip')
        ship_name = _n(0x02, 'shipName', kind='text')
        nodes = {card['address']: card, ship_name['address']: ship_name, **{b['address']: b for b in bgs}}
        objs = {
            0x01: _o(0x01, 'itemRenderers::StoredShipMenuItem', values={
                '_isFocused': True,
                '_data': {
                    'category': 2,
                    'shipName': 'Deep Runner',
                    'shipModelName': 'Krait Phantom',
                    'marketName': 'Jameson Memorial',
                    'systemName': 'Shinrarta Dezhra',
                    'shipTransferData': {'transferTime': 420, 'transferCost': 125000},
                    'shipLegalData': {'legalStatus': 4, 'releaseCost': 50000},
                },
            }),
        }
        g = _FakeGraph(nodes, objs, {0x01: tuple(bgs) + (ship_name,)}, {0x02: 'Deep Runner'})
        hit = focus_extract._extract_focused_node_hit(
            g, card, objs[0x01], objs[0x01]['cls'],
            root_class='ShipShop2App',
        )
        self.assertIsNotNone(hit)
        self.assertIn('Deep Runner', hit['texts'])
        self.assertIn('Krait Phantom', hit['texts'])
        self.assertIn('Jameson Memorial', hit['description'])
        self.assertIn('Shinrarta Dezhra', hit['description'])
        self.assertIn('125,000 Cr', hit['description'])
        self.assertIn('50,000 Cr', hit['description'])

    def test_home_screen_stored_ship_skin_reads_full_location_fields(self) -> None:
        hs = _n(0x10, 'homeScreen')
        btn = _n(0x11, 'storedShipBtn')
        t_model = _n(0x12, 'shipModelName', kind='text')
        t_loc = _n(0x13, 'locationThisStation', kind='text')
        t_sys = _n(0x14, 'systemLabel', kind='text')
        t_mkt = _n(0x15, 'locationLabel', kind='text')
        t_eta = _n(0x16, 'transferTimeLabel', kind='text')
        nodes = {n['address']: n for n in (hs, btn, t_model, t_loc, t_sys, t_mkt, t_eta)}
        objs = {
            0x10: _o(0x10, 'screens::HomeScreen'),
            0x11: _o(0x11, 'itemRenderers::HomeScreenStoredShipButton', values={'_isFocused': True}, refs={
                'shipModelName': {'display': 0x12, 'owner_slot': 0, 'text': 'Sidewinder'},
                'locationThisStation': {'display': 0x13, 'owner_slot': 0, 'text': 'This station'},
                'systemLabel': {'display': 0x14, 'owner_slot': 0, 'text': 'Sol'},
                'locationLabel': {'display': 0x15, 'owner_slot': 0, 'text': 'Abraham Lincoln'},
                'transferTimeLabel': {'display': 0x16, 'owner_slot': 0, 'text': '5m'},
            }),
        }
        g = _FakeGraph(nodes, objs, {0x10: [btn], 0x11: [t_model]})
        hit = focus_extract._extract_focused_node_hit(
            g, btn, objs[0x11], objs[0x11]['cls'],
            root_class='ShipShop2App',
            ancestors=((hs, 'screens::HomeScreen'),),
        )
        self.assertIn('Sidewinder', hit['texts'])
        self.assertIn('This station', hit['description'])
        self.assertIn('Sol', hit['description'])
        self.assertIn('Abraham Lincoln', hit['description'])
        self.assertIn('5m', hit['description'])

    def test_ship_browser_panels_and_empty_card_promotion(self) -> None:
        sbs = _n(0x20, 'shipBrowserScreen')
        card = _n(0x21, 'emptyCard')
        p_stored = _n(0x22, 'storedShipText')
        p_transit = _n(0x23, 'inTransitShipPanel')
        p_rel = _n(0x24, 'releaseImpoundedPanel')
        p_sell = _n(0x25, 'sellImpoundedPanel')
        nodes = {n['address']: n for n in (sbs, card, p_stored, p_transit, p_rel, p_sell)}
        objs = {
            0x20: _o(0x20, 'screens::ShipBrowserScreen', refs={
                'storedShipText': {'display': 0x22, 'owner_slot': 0},
                'inTransitShipPanel': {'display': 0x23, 'owner_slot': 0},
                'releaseImpoundedPanel': {'display': 0x24, 'owner_slot': 0},
                'sellImpoundedPanel': {'display': 0x25, 'owner_slot': 0},
            }),
            0x21: _o(0x21, 'itemRenderers::StoredShipMenuItem', values={'_isFocused': True}),
            0x22: _o(0x22, 'components::StoredShipText', refs={
                'shipName': {'display': 0x30, 'owner_slot': 0, 'text': 'Starlight'},
                'shipModelName': {'display': 0x31, 'owner_slot': 0, 'text': 'Asp Explorer'},
                'locationThisStation': {'display': 0x32, 'owner_slot': 0, 'text': 'Deciat'},
            }),
            0x23: _o(0x23, 'components::InTransitShipPanel', refs={
                'transferTimeLabel': {'display': 0x33, 'owner_slot': 0, 'text': '12m remaining'},
            }),
            0x24: _o(0x24, 'components::ReleaseImpoundedPanel', refs={
                'releaseCostLabel': {'display': 0x34, 'owner_slot': 0, 'text': 'Fee 40,000 Cr'},
            }),
            0x25: _o(0x25, 'components::SellImpoundedPanel', refs={
                'sellValueLabel': {'display': 0x35, 'owner_slot': 0, 'text': 'Net 6,000,000 Cr'},
            }),
        }
        g = _FakeGraph(nodes, objs, {0x20: [card], 0x21: []})
        texts, desc = shipyard._peek_ship_shop_context(
            g, card, 'StoredShipMenuItem',
            ((sbs, 'screens::ShipBrowserScreen'),),
            (), None, None, obj=objs[0x21],
        )
        self.assertEqual(texts, ('Starlight', 'Asp Explorer'))
        self.assertIn('Deciat', desc)
        self.assertIn('12m remaining', desc)
        self.assertIn('Fee 40,000 Cr', desc)
        self.assertIn('Net 6,000,000 Cr', desc)

    def test_hidden_tooltip_falls_back_to_data_context(self) -> None:
        mbs = _n(0x40, 'boardSelection')
        filt = _n(0x41, 'filterBtn')
        nodes = {0x40: mbs, 0x41: filt}
        objs = {
            0x40: _o(0x40, 'screens::MissionBoardSelection'),
            0x41: _o(0x41, 'components::MissionContactFilter', values={'_data': {'tooltip': 'Combat Missions'}}),
        }
        g = _FakeGraph(nodes, objs, {0x40: [filt], 0x41: []})
        txts, _ = missions_and_codex._peek_mission_board_context(
            g, filt, 'MissionContactFilter', ((mbs, 'screens::MissionBoardSelection'),), (), None, None,
        )
        self.assertEqual(txts, ('Combat Missions',))

        outf_btn = _o(0x42, 'components::ItemSlotGroupButton', values={'_data': {'label': 'Hardpoints'}})
        self.assertEqual(outfitting_helpers._peek_outfitting_group_label(g, (), None, btn_obj=outf_btn), ('Hardpoints',))

    def test_zero_module_counts_suppressed_and_bilingual_labels_and_fees(self) -> None:
        import os
        from unittest.mock import patch

        card = _n(0x60, 'storedShip')
        obj = _o(0x60, 'itemRenderers::StoredShipMenuItem', values={'_isFocused': True}, refs={
            'shipName': {'display': 0x61, 'owner_slot': 0, 'text': 'Courier'},
            'modifiedModuleCount': {'display': 0x62, 'owner_slot': 0, 'text': '0'},
            'guardianModuleCount': {'display': 0x63, 'owner_slot': 0, 'text': '0'},
        })
        g = _FakeGraph({0x60: card}, {0x60: obj}, {0x60: []})
        _pri, det = shipyard._read_card_explicit_refs(g, card, obj, 'StoredShipMenuItem', None)
        self.assertEqual(det, [])

        data_obj = _o(0x64, 'itemRenderers::StoredShipMenuItem', values={
            '_data': {
                'category': 2,
                'shipName': 'Nomad',
                'shipModelName': 'Anaconda',
                'shipTransferData': {'transferTime': 420, 'transferCost': 125000},
                'shipLegalData': {'legalStatus': 4, 'releaseCost': 50000, 'fineAmount': 1200, 'bountyAmount': 800},
            },
        })
        with patch.dict(os.environ, {'ELITE_ACCESS_LANG': 'en'}):
            _p_en, d_en = shipyard._read_ship_card_from_data(g, data_obj, None)
        self.assertIn('Stored elsewhere', d_en)
        self.assertIn('7m', d_en)
        self.assertIn('Transfer cost 125,000 Cr', d_en)
        self.assertIn('Impounded', d_en)
        self.assertIn('Release fee 50,000 Cr', d_en)
        self.assertIn('Fine 1,200 Cr', d_en)
        self.assertIn('Bounty 800 Cr', d_en)

        with patch.dict(os.environ, {'ELITE_ACCESS_LANG': 'ko'}):
            _p_ko, d_ko = shipyard._read_ship_card_from_data(g, data_obj, None)
        self.assertIn('다른 스테이션 보관', d_ko)
        self.assertIn('7분', d_ko)
        self.assertIn('이송 비용 125,000 Cr', d_ko)
        self.assertIn('압류됨', d_ko)
        self.assertIn('압류 해제 비용 50,000 Cr', d_ko)
        self.assertIn('벌금 1,200 Cr', d_ko)
        self.assertIn('현상금 800 Cr', d_ko)

    def test_float_enums_non_finite_time_plain_textfield_and_name_precedence(self) -> None:
        import math
        import os
        from unittest.mock import patch

        self.assertIsNone(shipyard._format_transfer_time_seconds(math.nan))
        self.assertIsNone(shipyard._format_transfer_time_seconds(math.inf))

        card = _n(0x70, 'storedShip')
        card_obj = _o(0x70, 'itemRenderers::StoredShipMenuItem', values={
            '_data': {
                'category': 2.0,
                'shipName': 'Wayfarer',
                'shipModelName': 'Krait Phantom',
                'shipLegalData': {'legalStatus': 4.0},
            },
        })
        g = _FakeGraph({0x70: card}, {0x70: card_obj}, {0x70: []})
        with patch.dict(os.environ, {'ELITE_ACCESS_LANG': 'en'}):
            texts, desc = shipyard._peek_ship_shop_context(
                g, card, 'StoredShipMenuItem', (), ('Krait Phantom',), None, None, obj=card_obj,
            )
        self.assertEqual(texts[:2], ('Wayfarer', 'Krait Phantom'))
        self.assertIn('Stored elsewhere', desc)
        self.assertIn('Impounded', desc)

        plain_node = _n(0x71, 'storedShipText', kind='text')
        plain_obj = _o(0x71, 'flash.text::TextField', values={})
        plain_obj['text'] = 'Current ship: Asp Explorer'
        self.assertEqual(
            shipyard._read_panel_fields(g, (plain_obj, plain_node), ('shipName',), None),
            ['Current ship: Asp Explorer'],
        )

    def test_plain_textfield_panel_slot_reads_menu_text_and_propagates_read_errors(self) -> None:
        from elite_access.native_client import NativeReadError
        from native.menu_watch_probe import PacketAnchorChanged
        from native.scaleform.models import UIReadAborted

        plain_node = _n(0x80, 'storedShipText', kind='text')
        sbs = _n(0x81, 'shipBrowserScreen')
        card = _n(0x82, 'emptyCard')
        objs = {
            0x81: _o(0x81, 'screens::ShipBrowserScreen', refs={
                'storedShipText': {'display': 0x80, 'owner_slot': 0},
            }),
            0x82: _o(0x82, 'itemRenderers::StoredShipMenuItem', values={'_isFocused': True}),
        }
        g = _FakeGraph(
            {0x80: plain_node, 0x81: sbs, 0x82: card},
            objs,
            {0x81: [card, plain_node], 0x82: []},
            {0x80: 'Stored at Jameson Memorial'},
        )
        self.assertEqual(
            shipyard._read_panel_fields(g, (None, plain_node), ('shipName',), None),
            ['Stored at Jameson Memorial'],
        )
        texts, _desc = shipyard._peek_ship_shop_context(
            g, card, 'StoredShipMenuItem',
            ((sbs, 'screens::ShipBrowserScreen'),),
            (), None, None, obj=objs[0x82],
        )
        self.assertIn('Stored at Jameson Memorial', texts)

        for exc in (PacketAnchorChanged('anchor moved'), UIReadAborted('aborted'), NativeReadError('vm read failed')):
            def _boom(_node, _exc=exc):
                raise _exc

            g.menu.text = _boom
            with self.assertRaises(type(exc)):
                shipyard._read_panel_fields(g, (None, plain_node), ('shipName',), None)

    def test_remote_ship_hides_location_this_station_and_skips_duplicate_eta(self) -> None:
        import os
        from unittest.mock import patch

        sbs = _n(0x90, 'shipBrowserScreen')
        btn = _n(0x91, 'button')
        p_stored = _n(0x92, 'storedShipText')
        loc_box_hidden = _n(0x93, 'locationThisStation', vis=False)
        loc_txt_child = _n(0x94, 'locationText', kind='text', vis=True)
        p_remote = _n(0x95, 'remoteShipPanel')
        nodes = {n['address']: n for n in (sbs, btn, p_stored, loc_box_hidden, loc_txt_child, p_remote)}
        objs = {
            0x90: _o(0x90, 'screens::ShipBrowserScreen', refs={
                'storedShipText': {'display': 0x92, 'owner_slot': 0},
                'remoteShipPanel': {'display': 0x95, 'owner_slot': 0},
            }),
            0x91: _o(0x91, 'core.components::Button', values={'_isFocused': True}),
            0x92: _o(0x92, 'components::StoredShipText', refs={
                'shipModelName': {'display': 0x96, 'owner_slot': 0, 'text': 'Type-9 Heavy'},
                'locationThisStation': {'display': 0x93, 'owner_slot': 0, 'own_visible': False},
                'locationText': {'display': 0x94, 'owner_slot': 0, 'own_visible': True, 'text': 'Stored here'},
            }),
            0x95: _o(0x95, 'components::RemoteShipPanel', refs={
                'locationLabel': {'display': 0x97, 'owner_slot': 0, 'text': 'Starbase 1'},
                'transferTimeLabel': {'display': 0x98, 'owner_slot': 0, 'text': '6 min'},
            }),
        }
        g_hidden = _FakeGraph(nodes, objs, {0x90: [btn, p_stored, p_remote], 0x92: [loc_box_hidden], 0x93: [loc_txt_child]}, {0x94: 'Stored here'})
        _texts, desc = shipyard._peek_ship_shop_context(
            g_hidden, btn, 'Button', ((sbs, 'screens::ShipBrowserScreen'),),
            ('Transfer ship to this location',), None, None, obj=objs[0x91],
        )
        self.assertIn('Type-9 Heavy', desc)
        self.assertIn('Starbase 1', desc)
        self.assertNotIn('Stored here', desc)

        loc_box_vis = _n(0x93, 'locationThisStation', vis=True)
        objs_vis = dict(objs)
        objs_vis[0x92] = _o(0x92, 'components::StoredShipText', refs={
            'shipModelName': {'display': 0x96, 'owner_slot': 0, 'text': 'Type-9 Heavy'},
            'locationThisStation': {'display': 0x93, 'owner_slot': 0, 'own_visible': True},
            'locationText': {'display': 0x94, 'owner_slot': 0, 'own_visible': True, 'text': 'Stored here'},
        })
        nodes_vis = dict(nodes)
        nodes_vis[0x93] = loc_box_vis
        g_vis = _FakeGraph(nodes_vis, objs_vis, {0x90: [btn, p_stored], 0x92: [loc_box_vis], 0x93: [loc_txt_child]}, {0x94: 'Stored here'})
        _t_vis, desc_vis = shipyard._peek_ship_shop_context(
            g_vis, btn, 'Button', ((sbs, 'screens::ShipBrowserScreen'),),
            ('Store ship',), None, None, obj=objs_vis[0x91],
        )
        self.assertIn('Stored here', desc_vis)

        card = _n(0x99, 'storedShipBtn')
        card_obj = _o(0x99, 'itemRenderers::HomeScreenStoredShipButton', values={
            '_data': {
                'category': 2,
                'shipModelName': 'Type-9 Heavy',
                'marketName': 'Starbase 1',
                'shipTransferData': {'transferTime': 360},
            },
        }, refs={
            'transferTimeLabel': {'display': 0x9a, 'owner_slot': 0, 'text': '6 min'},
        })
        g_card = _FakeGraph({0x99: card}, {0x99: card_obj}, {0x99: []})
        with patch.dict(os.environ, {'ELITE_ACCESS_LANG': 'ko'}):
            c_txts, c_desc = shipyard._peek_ship_shop_context(
                g_card, card, 'HomeScreenStoredShipButton', (),
                ('Type-9 Heavy', '6 min'), None, None, obj=card_obj,
            )
        self.assertIn('6 min', c_txts)
        self.assertNotIn('6분', c_desc or '')
        self.assertNotIn('6m', c_desc or '')


if __name__ == '__main__':
    unittest.main()
