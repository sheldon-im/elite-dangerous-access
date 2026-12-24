"""Offline unit tests for MapUIApp focus zone, group, and boundary extraction."""
from __future__ import annotations

import os
import unittest

from native.scaleform.focus_format import format_ui_focus
from native.scaleform.models import UIFocusSnapshot
from native.scaleform.screens.map_focus_zones import (
    compute_map_boundary_flags,
    extract_map_canvas_context,
    extract_map_focus_context,
)


class _FakeMenu:
    def __init__(self, children_map: dict[int, list[dict]]) -> None:
        self._children = children_map

    def children(self, node: dict) -> list[dict]:
        return list(self._children.get(node['address'], ()))


class _FakeGraph:
    def __init__(
        self,
        nodes: dict[int, dict],
        objs: dict[int, dict],
        children_map: dict[int, list[dict]],
        *,
        sprite_addrs: set[int] | None = None,
    ) -> None:
        self.nodes = nodes
        self._objs = objs
        self.menu = _FakeMenu(children_map)
        self._sprite_addrs = sprite_addrs or set()

    def from_display(self, addr: int, _owner_slot: int) -> dict:
        if addr not in self._objs:
            raise KeyError(addr)
        return self._objs[addr]

    def class_name(self, obj: dict) -> str:
        if obj['display'] in self._sprite_addrs:
            raise ValueError('classname_traits_type_unverified')
        return obj['class']

    def value(self, obj: dict, name: str, kind: str):
        if kind not in {'boolean', 'int32', 'uint32', 'number', 'string_node', 'reference_wrapper'}:
            raise KeyError(kind)
        if name not in obj.get('values', {}):
            raise ValueError('missing')
        return obj['values'][name]


def _node(addr: int, name: str | None = None, *, visible: bool = True, kind: str = 'container') -> dict:
    return {'address': addr, 'owner_slot': addr, 'name': name, 'kind': kind, 'own_visible': visible}


def _obj(addr: int, cls: str, *, visible: bool = True, **values) -> dict:
    return {'as3': addr + 0x1000, 'traits': addr + 0x2000, 'owner_slot': addr, 'display': addr, 'class': cls, 'own_visible': visible, 'values': values}


class MapFocusZonesTest(unittest.TestCase):
    def test_all_zones_groups_and_boundary_flags(self) -> None:
        root = _node(1, 'content')
        search = _node(2, 'gmNameSearchComponent')
        sf = _node(3, 'searchField')
        sr = _node(4, 'searchResultsList')
        lhp = _node(10, 'leftHandPanel')
        lvl0 = _node(11, 'menuBtnsLevel0')
        sprite_wrap = _node(12, None)
        grp0 = _node(13, None)
        grp1 = _node(14, None)
        bl0 = _node(15, 'buttonsList')
        btn0 = _node(16, None)
        btn1 = _node(17, None)
        bl1 = _node(18, 'buttonsList')
        btn2 = _node(19, None)
        back = _node(20, 'backButton')
        rhp = _node(30, 'rightHandPanel', visible=False)
        mbpl = _node(40, None)
        bml = _node(41, 'bookmarkList')
        bm0 = _node(42, None)
        bm1 = _node(43, None)

        nodes = {n['address']: n for n in (
            root, search, sf, sr, lhp, lvl0, sprite_wrap, grp0, grp1,
            bl0, btn0, btn1, bl1, btn2, back, rhp, mbpl, bml, bm0, bm1,
        )}
        objs = {
            1: _obj(1, 'components::Content'),
            2: _obj(2, 'components::GMNameSearchComponent', visible=True, _hasResults=False),
            3: _obj(3, 'core.components::InputField'),
            4: _obj(4, 'core.components::VList'),
            10: _obj(10, 'components::LeftHandPanel'),
            11: _obj(11, 'core.components::VDataPane'),
            12: _obj(12, 'flash.display::Sprite'),
            13: _obj(13, 'components::MenuButtonListComponent'),
            14: _obj(14, 'components::MenuButtonListComponent'),
            15: _obj(15, 'core.components::VList', _currScrollPos=0.0, _maxScrollPos=0.0),
            16: _obj(16, 'components.itemRenderers::LHSMenuButton'),
            17: _obj(17, 'components.itemRenderers::LHSMenuButton'),
            18: _obj(18, 'core.components::VList', _currScrollPos=0.0, _maxScrollPos=0.0),
            19: _obj(19, 'components.itemRenderers::LHSMenuButton'),
            20: _obj(20, 'components.itemRenderers::LHSMenuButton'),
            30: _obj(30, 'components::RightHandPanel', visible=False),
            40: _obj(40, 'components::MenuButtonsAndPanelListComponent'),
            41: _obj(41, 'core.components::VMenu', _currScrollPos=0.0, _maxScrollPos=0.0),
            42: _obj(42, 'components.itemRenderers::BookmarkButton'),
            43: _obj(43, 'components.itemRenderers::BookmarkButton'),
        }
        cmap = {
            1: [search, lhp, rhp],
            2: [sf, sr],
            10: [lvl0, back],
            11: [sprite_wrap],
            12: [grp0, grp1],
            13: [bl0],
            14: [bl1],
            15: [btn0, btn1],
            18: [btn2],
            40: [bml],
            41: [bm0, bm1],
        }
        g = _FakeGraph(nodes, objs, cmap, sprite_addrs={12})

        # 1. Empty top searchField blocks Up and Down.
        m_sf = extract_map_focus_context(
            g, root, sf, objs[3], 'InputField',
            ((root, objs[1]['class']), (search, objs[2]['class'])),
            'gmNameSearchComponent', None, 'searchField', None, None, None,
        )
        self.assertEqual(m_sf['zone'], 'top_search')
        self.assertEqual(m_sf['subzone'], 'search_field')
        self.assertEqual(compute_map_boundary_flags(m_sf), (True, True, False))

        # 2. Level-0 top group item 0 (through Flash Sprite wrapper) blocks Up & Right (no RHS), allows Down.
        m_l0_top = extract_map_focus_context(
            g, root, btn0, objs[16], 'LHSMenuButton',
            ((root, objs[1]['class']), (lhp, objs[10]['class']), (lvl0, objs[11]['class']),
             (grp0, objs[13]['class']), (bl0, objs[15]['class'])),
            'leftHandPanel', None, None, 0, False, None,
        )
        self.assertEqual((m_l0_top['zone'], m_l0_top['subzone']), ('left_menu', 'left_level0'))
        self.assertEqual((m_l0_top['group_index'], m_l0_top['group_count']), (0, 2))
        self.assertEqual(compute_map_boundary_flags(m_l0_top), (True, False, True))

        # 3. Level-0 bottom group item allows Down (steps naturally onto Back).
        m_l0_bot = extract_map_focus_context(
            g, root, btn2, objs[19], 'LHSMenuButton',
            ((root, objs[1]['class']), (lhp, objs[10]['class']), (lvl0, objs[11]['class']),
             (grp1, objs[14]['class']), (bl1, objs[18]['class'])),
            'leftHandPanel', None, None, 0, False, None,
        )
        self.assertEqual((m_l0_bot['group_index'], m_l0_bot['group_count']), (1, 2))
        self.assertEqual(compute_map_boundary_flags(m_l0_bot), (False, False, True))

        # 4. Left Back blocks Down only (Up climbs back to Level-0).
        m_back = extract_map_focus_context(
            g, root, back, objs[20], 'LHSMenuButton',
            ((root, objs[1]['class']), (lhp, objs[10]['class'])),
            'leftHandPanel', None, 'backButton', None, None, None,
        )
        self.assertEqual(m_back['zone'], 'left_back')
        self.assertEqual(compute_map_boundary_flags(m_back), (False, True, False))

        # 5. Bookmark subpanel bottom blocks Down & Right (RHS hidden).
        m_bm = extract_map_focus_context(
            g, root, bm1, objs[43], 'BookmarkButton',
            ((root, objs[1]['class']), (lhp, objs[10]['class']), (mbpl, objs[40]['class']), (bml, objs[41]['class'])),
            'leftHandPanel', None, None, 1, None, None,
        )
        self.assertEqual(m_bm['subzone'], 'left_subpanel')
        self.assertEqual(compute_map_boundary_flags(m_bm), (False, True, True))

        # 6. Canvas context reflects panel visibility.
        m_cv = extract_map_canvas_context(g, root, None)
        self.assertEqual(m_cv['zone'], 'map_canvas')
        self.assertTrue(m_cv['top_search_visible'])
        self.assertFalse(m_cv['right_panel_visible'])
        self.assertEqual(compute_map_boundary_flags(m_cv), (False, False, False))

    def test_scroll_down_and_horizontal_widget_and_popup_fail_open(self) -> None:
        root = _node(1, 'content')
        lhp = _node(10, 'leftHandPanel')
        rhp = _node(30, 'rightHandPanel', visible=False)
        bm_list = _node(41, 'bookmarkList')
        bm0 = _node(42, None)
        bm1 = _node(43, None)
        slider = _node(50, 'rangeSlider')
        nodes = {n['address']: n for n in (root, lhp, rhp, bm_list, bm0, bm1, slider)}
        objs = {
            1: _obj(1, 'components::Content'),
            10: _obj(10, 'components::LeftHandPanel'),
            30: _obj(30, 'components::RightHandPanel', visible=False),
            41: _obj(41, 'core.components::VMenu', _currScrollPos=0.0, _maxScrollPos=120.0),
            42: _obj(42, 'components.itemRenderers::BookmarkButton'),
            43: _obj(43, 'components.itemRenderers::BookmarkButton'),
            50: _obj(50, 'core.components::HSlider'),
        }
        cmap = {1: [lhp, rhp], 10: [bm_list, slider], 41: [bm0, bm1]}
        g = _FakeGraph(nodes, objs, cmap)

        # Scrollable list fails open on Down even at visible index == item_count - 1.
        m_scroll = extract_map_focus_context(
            g, root, bm1, objs[43], 'BookmarkButton',
            ((root, objs[1]['class']), (lhp, objs[10]['class']), (bm_list, objs[41]['class'])),
            'leftHandPanel', None, None, 1, None, None,
        )
        self.assertFalse(m_scroll['at_bottom'])
        self.assertEqual(compute_map_boundary_flags(m_scroll), (False, False, True))

        # Horizontal slider never blocks Right.
        m_sl = extract_map_focus_context(
            g, root, slider, objs[50], 'HSlider',
            ((root, objs[1]['class']), (lhp, objs[10]['class'])),
            'leftHandPanel', None, 'rangeSlider', None, None, None,
        )
        self.assertTrue(m_sl['is_horizontal_control'])
        self.assertEqual(compute_map_boundary_flags(m_sl), (False, False, False))

        # Popup never clamps arrows.
        m_pop = extract_map_focus_context(
            g, root, bm0, objs[42], 'BookmarkButton',
            ((root, objs[1]['class']), (lhp, objs[10]['class'])),
            'leftHandPanel', 'Manage Bookmarks', None, 0, None, None,
        )
        self.assertEqual(m_pop['zone'], 'popup')
        self.assertEqual(compute_map_boundary_flags(m_pop), (False, False, False))

    def test_level0_group_transition_formatting_ko_en(self) -> None:
        is_ko = os.environ.get('ELITE_ACCESS_LANG', 'ko').lower().startswith('ko')
        prev = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Left panel', popup_label=None,
            control_name=None, control_class='components.itemRenderers::LHSMenuButton',
            texts=('Bookmarks',), focused_index=0,
            map_focus_meta={'zone': 'left_menu', 'subzone': 'left_level0', 'group_index': 0, 'group_count': 3},
        )
        cur = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Left panel', popup_label=None,
            control_name=None, control_class='components.itemRenderers::LHSMenuButton',
            texts=('Route Settings',), focused_index=0,
            map_focus_meta={'zone': 'left_menu', 'subzone': 'left_level0', 'group_index': 1, 'group_count': 3},
        )
        out = format_ui_focus(cur, prev_obs=prev)
        self.assertIn('그룹 2/3' if is_ko else 'Group 2 of 3', out)

    def test_focus_manager_slots_deep_groups_and_vlist_item_count_regressions(self) -> None:
        # 1. FocusManager path (start_node=None) reads rightHandPanel/gmNameSearchComponent AS3 slots.
        # 2. 4-level deep menuBtnsLevel0 resolves group_index/group_count/is_top_group.
        # 3. MapUIVList with 2 internal wrapper children (instance123/instance124) around 4 buttons
        #    counts 4 live siblings from ancestors[-1], not 2 wrapper nodes.
        content = _node(100, 'content')
        search = _node(101, 'gmNameSearchComponent')
        rhp = _node(102, 'rightHandPanel', visible=True)
        lhp = _node(110, 'leftHandPanel')
        dlp = _node(109, 'defaultLeftPanel')
        lvl0 = _node(111, 'menuBtnsLevel0')
        d_content = _node(112, 'instance101')
        d_mask = _node(113, 'instance102')
        d_rc = _node(114, 'instance103')
        grp0 = _node(115, None)
        grp1 = _node(116, None)
        bl0 = _node(120, 'buttonsList')
        v_wrap1 = _node(121, 'instance123')
        v_wrap2 = _node(122, 'instance124')
        v_rc = _node(123, 'instance125')
        b0, b1, b2, b3 = (_node(130 + i, None) for i in range(4))

        nodes = {n['address']: n for n in (
            content, search, rhp, lhp, dlp, lvl0, d_content, d_mask, d_rc,
            grp0, grp1, bl0, v_wrap1, v_wrap2, v_rc, b0, b1, b2, b3,
        )}
        search_obj = _obj(101, 'components::GMNameSearchComponent', visible=True, _hasResults=False)
        rhp_obj = _obj(102, 'components::RightHandPanel', visible=True)
        d_rc_obj = _obj(114, 'flash.display::Sprite')
        v_rc_obj = _obj(123, 'flash.display::Sprite')
        objs = {
            100: _obj(100, 'components::Content', gmNameSearchComponent=search_obj, rightHandPanel=rhp_obj),
            101: search_obj,
            102: rhp_obj,
            109: _obj(109, 'core.components::HBox'),
            110: _obj(110, 'components::LeftHandPanel'),
            111: _obj(111, 'core.components::VDataPane', _rendererContainer=d_rc_obj),
            112: _obj(112, 'flash.display::Sprite'),
            113: _obj(113, 'flash.display::Sprite'),
            114: d_rc_obj,
            115: _obj(115, 'components::MenuButtonListComponent'),
            116: _obj(116, 'components::MenuButtonListComponent'),
            120: _obj(120, 'components::MapUIVList', _itemRendererContainer=v_rc_obj, _currScrollPos=0.0, _maxScrollPos=0.0),
            121: _obj(121, 'flash.display::Sprite'),
            122: _obj(122, 'flash.display::Sprite'),
            123: v_rc_obj,
            130: _obj(130, 'components.itemRenderers::LHSMenuButton'),
            131: _obj(131, 'components.itemRenderers::LHSMenuButton'),
            132: _obj(132, 'components.itemRenderers::LHSMenuButton'),
            133: _obj(133, 'components.itemRenderers::LHSMenuButton'),
        }
        cmap = {
            100: [search, lhp, rhp],
            109: [lvl0],
            110: [dlp],
            111: [d_content],
            112: [d_mask],
            113: [d_rc],
            114: [grp0, grp1],
            115: [bl0],
            120: [v_wrap1, v_wrap2],
            121: [v_rc],
            123: [b0, b1, b2, b3],
        }
        g = _FakeGraph(nodes, objs, cmap, sprite_addrs={112, 113, 114, 121, 122, 123})
        ancestors = (
            (content, objs[100]['class']),
            (lhp, objs[110]['class']),
            (dlp, objs[109]['class']),
            (lvl0, objs[111]['class']),
            (d_rc, None),
            (grp0, objs[115]['class']),
            (bl0, objs[120]['class']),
            (v_rc, None),
        )
        m0 = extract_map_focus_context(
            g, None, b0, objs[130], 'LHSMenuButton', ancestors,
            'leftHandPanel', None, None, 0, False, None,
        )
        self.assertTrue(m0['top_search_visible'])
        self.assertTrue(m0['right_panel_visible'])
        self.assertFalse(m0['is_horizontal_control'])
        self.assertEqual((m0['group_index'], m0['group_count']), (0, 2))
        self.assertTrue(m0['is_top_group'])
        self.assertEqual((m0['item_index'], m0['item_count']), (0, 4))
        self.assertEqual((m0['at_top'], m0['at_bottom']), (True, False))
        # Top group item 0 with RHS visible blocks Up only (not Right).
        self.assertEqual(compute_map_boundary_flags(m0), (True, False, False))

        # Index 1 and 2 are NOT at_bottom when item_count == 4; index 3 IS at_bottom.
        for idx, exp_bot in ((1, False), (2, False), (3, True)):
            mi = extract_map_focus_context(
                g, None, nodes[130 + idx], objs[130 + idx], 'LHSMenuButton', ancestors,
                'leftHandPanel', None, None, idx, False, None,
            )
            self.assertEqual(mi['item_count'], 4)
            self.assertEqual(mi['at_bottom'], exp_bot)

        # Fail-open sanity guard: item_index >= item_count clears bogus count and at_bottom.
        m_oob = extract_map_focus_context(
            g, None, b0, objs[130], 'LHSMenuButton', ancestors,
            'leftHandPanel', None, None, 4, False, None,
        )
        self.assertIsNone(m_oob['item_count'])
        self.assertFalse(m_oob['at_bottom'])

        # RightHandPanel inherits HBox — buttons inside it must NOT be classified as horizontal.
        rhs_btn = _node(200, None)
        objs[200] = _obj(200, 'components.itemRenderers::RHSMenuButton')
        nodes[200] = rhs_btn
        m_rhs = extract_map_focus_context(
            g, None, rhs_btn, objs[200], 'RHSMenuButton',
            ((content, objs[100]['class']), (rhp, 'components::RightHandPanel')),
            'rightHandPanel', None, None, 0, False, None,
        )
        self.assertFalse(m_rhs['is_horizontal_control'])

        # Inner VBox -> HBox -> Button inside a subpanel MUST still be horizontal.
        sub_vbox = _node(210, 'subVBox')
        sub_hbox = _node(211, 'subHBox')
        sub_btn = _node(212, 'subBtn')
        for n, cls in ((sub_vbox, 'core.components::VBox'), (sub_hbox, 'core.components::HBox'), (sub_btn, 'components::Button')):
            nodes[n['address']] = n
            objs[n['address']] = _obj(n['address'], cls)
        m_inner_h = extract_map_focus_context(
            g, None, sub_btn, objs[212], 'Button',
            ((content, objs[100]['class']), (lhp, objs[110]['class']), (sub_vbox, 'core.components::VBox'), (sub_hbox, 'core.components::HBox')),
            'leftHandPanel', None, 'subBtn', None, None, None,
        )
        self.assertTrue(m_inner_h['is_horizontal_control'])

    def test_map_canvas_return_prepends_3d_map_prefix_ko_en(self) -> None:
        is_ko = os.environ.get('ELITE_ACCESS_LANG', 'ko').lower().startswith('ko')
        prev = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='leftHandPanel', section_label='Left panel', popup_label=None,
            control_name=None, control_class='components.itemRenderers::LHSMenuButton',
            texts=('Bookmarks',), focused_index=0,
        )
        cur = UIFocusSnapshot(
            screen_kind='map_ui', root_class='MapUIApp', screen_label='Galaxy Map',
            section_name='galaxyMapOverlay', section_label=None, popup_label=None,
            control_name='map_selection', control_class='MapUIApp',
            texts=('Inner Orion Spur', 'Star Class View'),
        )
        out = format_ui_focus(cur, prev_obs=prev)
        self.assertTrue(out.startswith('3D 지도, Inner Orion Spur' if is_ko else '3D map, Inner Orion Spur'), out)


if __name__ == '__main__':
    unittest.main()
