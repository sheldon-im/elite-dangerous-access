"""Offline unit tests for MapUIApp focus zone, group, and boundary extraction."""
from __future__ import annotations

import os
import unittest

from native.hubs.scaleform.focus_format import format_ui_focus
from native.hubs.scaleform.models import UIFocusSnapshot
from native.hubs.scaleform.screens.map_focus_zones import (
    compute_map_boundary_flags,
    extract_map_canvas_context,
    extract_map_focus_context,
)


class _FakeMenu:
    def __init__(
        self,
        children_map: dict[int, list[dict]],
        texts_map: dict[int, str] | None = None,
    ) -> None:
        self._children = children_map
        self._texts = texts_map or {}

    def children(self, node: dict) -> list[dict]:
        return list(self._children.get(node['address'], ()))

    def text(self, node: dict) -> str:
        return self._texts.get(node['address'], '')


class _FakeGraph:
    def __init__(
        self,
        nodes: dict[int, dict],
        objs: dict[int, dict],
        children_map: dict[int, list[dict]],
        *,
        sprite_addrs: set[int] | None = None,
        texts_map: dict[int, str] | None = None,
    ) -> None:
        self.nodes = nodes
        self._objs = objs
        self.menu = _FakeMenu(children_map, texts_map)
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

    def reference(self, obj: dict, name: str, text: bool = False):
        del text
        val = obj.get('values', {}).get(name)
        if isinstance(val, dict):
            return val
        raise ValueError('missing')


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

    def test_star_type_composite_vbox_and_int32_scroll_never_clip_controls(self) -> None:
        from native.hubs.scaleform.container_nav import read_container_scroll_and_wrap

        class _TypedFakeGraph(_FakeGraph):
            def value(self, obj: dict, name: str, kind: str):
                val = super().value(obj, name, kind)
                if kind == 'int32' and not (isinstance(val, int) and not isinstance(val, bool)):
                    raise TypeError(f'expected int32 for {name}')
                if kind == 'number' and not isinstance(val, float):
                    raise TypeError(f'expected number for {name}')
                return val

        content = _node(1, 'content')
        lhp = _node(10, 'leftHandPanel')
        dlp = _node(11, 'defaultLeftPanel')
        lvl1 = _node(12, 'menuBtnsLevel1')
        mbpl = _node(13, None)
        vs = _node(14, 'panelsViewStack')
        panel = _node(15, 'gmCheckboxButtonsPanel')
        hdr = _node(16, 'lhsHeader')
        toggle_all = _node(17, 'toggleAllButton')
        cb_list = _node(18, 'checkboxBtnList')
        irc = _node(19, None)
        rows = [_node(100 + i, None) for i in range(15)]

        nodes = {n['address']: n for n in (
            content, lhp, dlp, lvl1, mbpl, vs, panel, hdr, toggle_all, cb_list, irc, *rows,
        )}
        objs = {
            1: _obj(1, 'components::Content'),
            10: _obj(10, 'components::LeftHandPanel'),
            11: _obj(11, 'core.components::HBox'),
            12: _obj(12, 'core.components::VDataPane'),
            13: _obj(13, 'components::MenuButtonsAndPanelListComponent'),
            14: _obj(14, 'core.components::ViewStack'),
            15: _obj(15, 'components.leftHandPanels::GMCheckboxButtonListComponent'),
            16: _obj(16, 'components::LHSHeaderDetails'),
            17: _obj(17, 'core.components::Button', _enabled=True, _focusable=True),
            18: _obj(18, 'core.components::VMenu', _currScrollPos=0, _maxScrollPos=1),
            19: _obj(19, 'flash.display::Sprite'),
            **{100 + i: _obj(100 + i, 'components.itemRenderers::CheckboxButton') for i in range(15)},
        }
        cmap = {
            1: [lhp],
            10: [dlp],
            11: [lvl1],
            12: [mbpl],
            13: [vs],
            14: [panel],
            15: [hdr, toggle_all, cb_list],
            18: [irc],
            19: rows,
        }
        g = _TypedFakeGraph(nodes, objs, cmap, sprite_addrs={19})
        anc_base = (
            (content, objs[1]['class']),
            (lhp, objs[10]['class']),
            (dlp, objs[11]['class']),
            (lvl1, objs[12]['class']),
            (mbpl, objs[13]['class']),
            (vs, objs[14]['class']),
            (panel, objs[15]['class']),
        )
        anc_row = anc_base + ((cb_list, objs[18]['class']), (irc, None))

        # int32 scroll slots are read accurately.
        sc0 = read_container_scroll_and_wrap(g, objs[18], None)
        self.assertTrue(sc0['is_scrollable'])
        self.assertFalse(sc0['can_scroll_up'])
        self.assertTrue(sc0['can_scroll_down'])

        # O-type Stars (idx=0/15): Toggle All sits above checkboxBtnList -> MUST NOT block Up!
        m_top = extract_map_focus_context(
            g, content, rows[0], objs[100], 'CheckboxButton', anc_row,
            'leftHandPanel', None, None, 0, None, None,
        )
        self.assertTrue(m_top['at_top'])
        self.assertFalse(m_top['can_escape_up'])
        self.assertEqual(compute_map_boundary_flags(m_top)[0], False)

        # Toggle All button: lhsHeader is chrome, checkboxBtnList sits below -> block Up only, NOT Down!
        m_toggle = extract_map_focus_context(
            g, content, toggle_all, objs[17], 'Button', anc_base,
            'leftHandPanel', None, 'toggleAllButton', None, None, None,
        )
        self.assertTrue(m_toggle['can_escape_up'])
        self.assertFalse(m_toggle['can_escape_down'])
        self.assertEqual(compute_map_boundary_flags(m_toggle)[:2], (True, False))

        # Non Sequence Stars (idx=14/15) with int32 curr=0 < max=1: MUST NOT block Down (Apply Filter to Route)!
        m_mid = extract_map_focus_context(
            g, content, rows[14], objs[114], 'CheckboxButton', anc_row,
            'leftHandPanel', None, None, 14, None, None,
        )
        self.assertFalse(m_mid['at_bottom'])
        self.assertFalse(m_mid['can_escape_down'])
        self.assertEqual(compute_map_boundary_flags(m_mid)[1], False)

        # Scrolled to bottom (curr=1, max=1) on bottom-most row (idx=15): blocks Down cleanly.
        objs[18]['values']['_currScrollPos'] = 1
        m_bot = extract_map_focus_context(
            g, content, rows[14], objs[114], 'CheckboxButton', anc_row,
            'leftHandPanel', None, None, 15, None, None,
        )
        self.assertTrue(m_bot['at_bottom'])
        self.assertTrue(m_bot['can_escape_down'])
        self.assertEqual(compute_map_boundary_flags(m_bot)[1], True)

    def test_opaque_containers_scrollpane_and_generic_direction_fail_open(self) -> None:
        content = _node(1, 'content')
        lhp = _node(10, 'leftHandPanel')
        panel = _node(11, 'panel')
        grid = _node(12, 'powersGridList')
        tree = _node(13, 'tradeRouteCommodityTreeMenu')
        sp = _node(14, 'contentScrollPane')
        unknown = _node(15, 'futureWidget')
        dir_box = _node(16, 'customVBox')
        btn_prev = _node(17, 'prevBtn')
        btn_cur = _node(18, 'curBtn')
        btn_next = _node(19, 'nextBtn')

        nodes = {n['address']: n for n in (content, lhp, panel, grid, tree, sp, unknown, dir_box, btn_prev, btn_cur, btn_next)}
        objs = {
            1: _obj(1, 'components::Content'),
            10: _obj(10, 'components::LeftHandPanel'),
            11: _obj(11, 'components.leftHandPanels::GMOptionsComponent'),
            12: _obj(12, 'core.components::VGridList'),
            13: _obj(13, 'core.components::TreeMenu'),
            14: _obj(14, 'core.components::ScrollPane', _vScroll=10.0, _vMaxScroll=100.0),
            15: _obj(15, 'custom::FutureFilterContainer'),
            16: _obj(16, 'custom::DirectedContainer', _direction='vertical'),
            17: _obj(17, 'core.components::Button'),
            18: _obj(18, 'core.components::Button'),
            19: _obj(19, 'core.components::Button'),
        }
        cmap = {1: [lhp], 10: [panel], 16: [btn_prev, btn_cur, btn_next]}
        g = _FakeGraph(nodes, objs, cmap)

        # VGridList -> fails open on Up, Down, Right.
        m_grid = extract_map_focus_context(
            g, content, btn_cur, objs[18], 'Button',
            ((content, objs[1]['class']), (lhp, objs[10]['class']), (panel, objs[11]['class']), (grid, objs[12]['class'])),
            'leftHandPanel', None, None, 0, None, None,
        )
        self.assertEqual(compute_map_boundary_flags(m_grid), (False, False, False))

        # TreeMenu -> fails open on Up, Down.
        m_tree = extract_map_focus_context(
            g, content, btn_cur, objs[18], 'Button',
            ((content, objs[1]['class']), (lhp, objs[10]['class']), (panel, objs[11]['class']), (tree, objs[13]['class'])),
            'leftHandPanel', None, None, 0, None, None,
        )
        self.assertEqual(compute_map_boundary_flags(m_tree)[:2], (False, False))

        # ScrollPane with scroll room both ways -> fails open on Up, Down.
        m_sp = extract_map_focus_context(
            g, content, btn_cur, objs[18], 'Button',
            ((content, objs[1]['class']), (lhp, objs[10]['class']), (panel, objs[11]['class']), (sp, objs[14]['class'])),
            'leftHandPanel', None, None, 0, None, None,
        )
        self.assertEqual(compute_map_boundary_flags(m_sp)[:2], (False, False))

        # Unknown future container -> strict fail-open on Up, Down.
        m_unk = extract_map_focus_context(
            g, content, btn_cur, objs[18], 'Button',
            ((content, objs[1]['class']), (lhp, objs[10]['class']), (panel, objs[11]['class']), (unknown, objs[15]['class'])),
            'leftHandPanel', None, None, 0, None, None,
        )
        self.assertEqual(compute_map_boundary_flags(m_unk)[:2], (False, False))

        # Generic _direction='vertical' container with prev and next siblings -> fails open both ways.
        m_dir = extract_map_focus_context(
            g, content, btn_cur, objs[18], 'Button',
            ((content, objs[1]['class']), (lhp, objs[10]['class']), (dir_box, objs[16]['class'])),
            'leftHandPanel', None, None, 0, None, None,
        )
        self.assertEqual(compute_map_boundary_flags(m_dir)[:2], (False, False))

    def test_lhs_header_live_reads_and_verified_null_focus_manager_skip_walk(self) -> None:
        from unittest import mock
        from native.hubs.scaleform import focus as sf_focus
        from native.hubs.scaleform.models import UISessionCache
        from native.hubs.scaleform.screens.map_panels import _read_lhs_header_texts

        # 1. Reused lhsHeader singleton must reflect in-place category changes immediately (no stale TTL cache).
        cache = UISessionCache(0x1000)
        panel_node = _node(50, 'gmCheckboxButtonsPanel')
        hdr_node = _node(51, 'lhsHeader')
        hdr_obj = _obj(51, 'components::LHSHeaderDetails', headingLabel='Allegiance')
        panel_obj = _obj(50, 'components.leftHandPanels::GMCheckboxButtonListComponent', lhsHeader=hdr_obj)
        g = _FakeGraph({50: panel_node, 51: hdr_node}, {50: panel_obj, 51: hdr_obj}, {50: [hdr_node]})
        with (
            mock.patch('native.hubs.scaleform.screens.map_panels._read_references_fast', return_value={'lhsHeader': hdr_obj}),
            mock.patch('native.hubs.scaleform.screens.map_panels._read_label_container_text', side_effect=['Allegiance', None, 'Star Class', None]) as m_lbl,
        ):
            self.assertEqual(_read_lhs_header_texts(g, panel_obj, panel_node, cache), ('Allegiance',))
            self.assertEqual(_read_lhs_header_texts(g, panel_obj, panel_node, cache), ('Star Class',))
            self.assertEqual(m_lbl.call_count, 4)

        # 2. Verified-null FocusManager on MapUIApp skips _walk_focus_tree completely.
        class _DummySess:
            game = {'pid': 1, 'creation': 1, 'path': r'C:\synthetic\EliteDangerous64.exe'}
            build_id = sf_focus.BUILD_ID
            module_base = 0x1000
            supports_fast_packet = False

            def begin(self, *_a, **_kw):
                return {}

            def end(self):
                return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 2}

        root_node = _node(1, 'content')
        map_graph = _FakeGraph({1: root_node}, {1: _obj(1, 'components::Content')}, {})
        fake_io = mock.Mock()
        fake_io.count = 1
        fake_io._focus_manager_verified_null = False
        map_graph.io = fake_io
        chosen = (2, 'MapUIApp', 'map_ui', 'Galaxy Map', map_graph, {'root': '0x1'}, _obj(1, 'MapUIApp'))

        def fake_fm_null(graph, **_kw):
            graph.io._focus_manager_verified_null = True
            return None

        def fake_fm_unverified(graph, **_kw):
            graph.io._focus_manager_verified_null = False
            return None

        with (
            mock.patch.object(sf_focus, 'ModuleWatchReads', return_value=fake_io),
            mock.patch.object(sf_focus, '_select_active_root', return_value=chosen),
            mock.patch.object(sf_focus, '_read_focus_via_focus_manager', side_effect=fake_fm_null),
            mock.patch.object(sf_focus, '_walk_focus_tree') as m_walk,
            mock.patch.object(sf_focus, '_read_galaxy_map_labels_overlay', return_value=None),
            mock.patch.object(sf_focus, '_read_map_selection_fallback', return_value=('galaxyMapOverlay', None, ('Sol',), None)),
            mock.patch.object(sf_focus, '_finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 2}),
        ):
            snap = sf_focus.read_active_ui_focus(_DummySess(), game=_DummySess.game, gui_focus=6)
            self.assertIsNotNone(snap)
            self.assertEqual(snap.control_name, 'map_selection')
            self.assertEqual(m_walk.call_count, 0)

        with (
            mock.patch.object(sf_focus, 'ModuleWatchReads', return_value=fake_io),
            mock.patch.object(sf_focus, '_select_active_root', return_value=chosen),
            mock.patch.object(sf_focus, '_read_focus_via_focus_manager', side_effect=fake_fm_unverified),
            mock.patch.object(sf_focus, '_walk_focus_tree', return_value=None) as m_walk2,
            mock.patch.object(sf_focus, '_read_galaxy_map_labels_overlay', return_value=None),
            mock.patch.object(sf_focus, '_read_map_selection_fallback', return_value=('galaxyMapOverlay', None, ('Sol',), None)),
            mock.patch.object(sf_focus, '_finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 2}),
        ):
            snap2 = sf_focus.read_active_ui_focus(_DummySess(), game=_DummySess.game, gui_focus=6)
            self.assertIsNotNone(snap2)
            self.assertEqual(m_walk2.call_count, 1)

    def test_scaleform_skin_and_content_wrappers_match_live_hierarchy(self) -> None:
        import struct
        from native.hubs.scaleform.container_nav import is_node_visually_bottom
        from native.hubs.scaleform.screens.map_panels import _find_visible_viewstack_child

        class _LiveTypedGraph(_FakeGraph):
            def value(self, obj: dict, name: str, kind: str):
                val = super().value(obj, name, kind)
                if kind == 'int32' and not (isinstance(val, int) and not isinstance(val, bool)):
                    raise TypeError(f'expected int32 for {name}')
                if kind == 'number' and not isinstance(val, float):
                    raise TypeError(f'expected number for {name}')
                return val

        nodes: dict[int, dict] = {}
        objs: dict[int, dict] = {}
        cmap: dict[int, list[dict]] = {}
        sprites: set[int] = set()
        next_addr = [5000]

        def alloc_sprite(name: str | None = None, *, visible: bool = True) -> dict:
            addr = next_addr[0]
            next_addr[0] += 1
            n = _node(addr, name, visible=visible)
            nodes[addr] = n
            objs[addr] = _obj(addr, 'flash.display::Sprite', visible=visible)
            sprites.add(addr)
            return n

        def add_container(addr: int, name: str | None, cls: str, logical_kids: list[dict], *, visible: bool = True, **vals) -> tuple[dict, dict, dict]:
            skin = alloc_sprite(None, visible=True)
            content_sp = alloc_sprite(None, visible=True)
            n = _node(addr, name, visible=visible)
            o = _obj(addr, cls, visible=visible, _content=objs[content_sp['address']], **vals)
            nodes[addr] = n
            objs[addr] = o
            cmap[addr] = [skin, content_sp]
            cmap[content_sp['address']] = list(logical_kids)
            return n, o, content_sp

        # Leaf nodes.
        bm_btn = _node(1001, None)
        col_btn = _node(1002, None)
        g1_btn = _node(1003, None)
        faction_btn = _node(1101, None)
        star_type_btn = _node(1102, None)
        lhs_hdr = _node(1201, 'lhsHeader')
        toggle_all = _node(1202, 'toggleAllButton')
        cb_irc = alloc_sprite(None)
        cb_rows = [_node(1300 + i, None) for i in range(16)]
        for n in (bm_btn, col_btn, g1_btn, faction_btn, star_type_btn, lhs_hdr, toggle_all, *cb_rows):
            nodes[n['address']] = n

        objs[1001] = _obj(1001, 'components.itemRenderers::LHSMenuButton', _enabled=True, _focusable=True)
        objs[1002] = _obj(1002, 'components.itemRenderers::LHSMenuButton', _enabled=True, _focusable=True)
        objs[1003] = _obj(1003, 'components.itemRenderers::LHSMenuButton', _enabled=True, _focusable=True)
        objs[1101] = _obj(1101, 'components.itemRenderers::LHSMenuButton', _enabled=True, _focusable=True)
        objs[1102] = _obj(1102, 'components.itemRenderers::LHSMenuButton', _enabled=True, _focusable=True)
        objs[1201] = _obj(1201, 'components::LHSHeaderDetails', _focusable=False)
        objs[1202] = _obj(1202, 'core.components::Button', _enabled=True, _focusable=True)
        for i in range(16):
            objs[1300 + i] = _obj(1300 + i, 'components.itemRenderers::CheckboxButton', _enabled=True, _focusable=True)

        # Level-0 lists and groups (each with [_skinContainer, _content]).
        bl0 = _node(1010, 'buttonsList')
        bl0_irc = alloc_sprite(None)
        nodes[1010] = bl0
        objs[1010] = _obj(1010, 'core.components::VList', _itemRendererContainer=objs[bl0_irc['address']], _currScrollPos=0, _maxScrollPos=0, _focusable=True)
        cmap[1010] = [alloc_sprite(), bl0_irc]
        cmap[bl0_irc['address']] = [bm_btn, col_btn]

        bl1 = _node(1011, 'buttonsList')
        bl1_irc = alloc_sprite(None)
        nodes[1011] = bl1
        objs[1011] = _obj(1011, 'core.components::VList', _itemRendererContainer=objs[bl1_irc['address']], _currScrollPos=0, _maxScrollPos=0, _focusable=True)
        cmap[1011] = [alloc_sprite(), bl1_irc]
        cmap[bl1_irc['address']] = [g1_btn]

        div0 = _node(1012, 'divider')
        nodes[1012] = div0
        objs[1012] = _obj(1012, 'core.components::Asset', _focusable=False)
        grp0, _grp0_o, grp0_c = add_container(1020, None, 'components::MenuButtonListComponent', [bl0, div0], _focusable=True)
        grp1, _grp1_o, _grp1_c = add_container(1021, None, 'components::MenuButtonListComponent', [bl1], _focusable=True)

        lvl0_rc, lvl0_rc_o, lvl0_rc_c = add_container(1030, None, 'core.components::VBox', [grp0, grp1], _focusable=True)
        lvl0, _lvl0_o, lvl0_c = add_container(1031, 'menuBtnsLevel0', 'core.components::VDataPane', [lvl0_rc], _rendererContainer=lvl0_rc_o, _focusable=True)

        # Checkbox subpanel inside ViewStack (realistic [_skinContainer, _content] on every container).
        cb_list = _node(1210, 'checkboxBtnList')
        nodes[1210] = cb_list
        objs[1210] = _obj(1210, 'core.components::VMenu', _itemRendererContainer=objs[cb_irc['address']], _currScrollPos=0, _maxScrollPos=1, _focusable=True)
        cmap[1210] = [alloc_sprite(), cb_irc]
        cmap[cb_irc['address']] = list(cb_rows)

        cb_panel, _cb_panel_o, cb_panel_c = add_container(
            1220, 'gmCheckboxButtonsPanel', 'components.leftHandPanels::GMCheckboxButtonListComponent',
            [lhs_hdr, toggle_all, cb_list], _focusable=True,
        )
        vs, vs_o, vs_c = add_container(1230, 'panelsViewStack', 'core.components::ViewStack', [cb_panel], _visibleIndex=0, _focusable=True)

        # Level-1 MenuButtonsAndPanelListComponent inside menuBtnsLevel1.
        mb_list = _node(1110, 'menuButtonsList')
        mb_irc = alloc_sprite(None)
        nodes[1110] = mb_list
        objs[1110] = _obj(1110, 'components::MapUIVList', _itemRendererContainer=objs[mb_irc['address']], _currScrollPos=0, _maxScrollPos=0, _focusable=True)
        cmap[1110] = [alloc_sprite(), mb_irc]
        cmap[mb_irc['address']] = [faction_btn, star_type_btn]

        mbpl, _mbpl_o, mbpl_c = add_container(1120, None, 'components::MenuButtonsAndPanelListComponent', [mb_list, vs], _focusable=True)
        lvl1_rc, lvl1_rc_o, lvl1_rc_c = add_container(1130, None, 'core.components::VBox', [mbpl], _focusable=True)
        lvl1, lvl1_o, lvl1_c = add_container(1131, 'menuBtnsLevel1', 'core.components::VDataPane', [lvl1_rc], _rendererContainer=lvl1_rc_o, visible=False, _focusable=False)

        # Top-level LeftHandPanel, defaultLeftPanel, RightHandPanel, Content.
        dlp, _dlp_o, dlp_c = add_container(1040, 'defaultLeftPanel', 'core.components::HBox', [lvl0, lvl1], _focusable=True)
        lhp, _lhp_o, lhp_c = add_container(1050, 'leftHandPanel', 'components::LeftHandPanel', [dlp], _focusable=True)
        rhp, rhp_o, _rhp_c = add_container(1060, 'rightHandPanel', 'components::RightHandPanel', [], visible=False, _focusable=False)
        content, _content_o, _content_c = add_container(1070, 'content', 'components::Content', [lhp, rhp], rightHandPanel=rhp_o)

        g = _LiveTypedGraph(nodes, objs, cmap, sprite_addrs=sprites)

        # 1. GMCheckboxButtonListComponent: Toggle All blocks Up only, NEVER cuts off checkboxBtnList.
        anc_cb_panel = (
            (content, objs[1070]['class']),
            (lhp, objs[1050]['class']),
            (lhp_c, None),
            (dlp, objs[1040]['class']),
            (dlp_c, None),
            (lvl1, objs[1131]['class']),
            (lvl1_c, None),
            (lvl1_rc, objs[1130]['class']),
            (lvl1_rc_c, None),
            (mbpl, objs[1120]['class']),
            (mbpl_c, None),
            (vs, objs[1230]['class']),
            (vs_c, None),
            (cb_panel, objs[1220]['class']),
            (cb_panel_c, None),
        )
        m_toggle = extract_map_focus_context(
            g, content, toggle_all, objs[1202], 'Button', anc_cb_panel,
            'leftHandPanel', None, 'toggleAllButton', None, None, None,
        )
        self.assertTrue(m_toggle['can_escape_up'])
        self.assertFalse(m_toggle['can_escape_down'])
        self.assertTrue(m_toggle['can_escape_right'])
        self.assertEqual(compute_map_boundary_flags(m_toggle), (True, False, True))

        # O-type Stars (idx=0): Toggle All sits above -> cannot escape Up; B-type below -> cannot escape Down.
        anc_cb_row = anc_cb_panel + ((cb_list, objs[1210]['class']), (cb_irc, None))
        m_cb0 = extract_map_focus_context(
            g, content, cb_rows[0], objs[1300], 'CheckboxButton', anc_cb_row,
            'leftHandPanel', None, None, 0, None, None,
        )
        self.assertFalse(m_cb0['can_escape_up'])
        self.assertFalse(m_cb0['can_escape_down'])

        # Non Sequence Stars (idx=14, curr=0 < max=1): cannot escape Down (reaches Apply Filter to Route).
        m_cb14 = extract_map_focus_context(
            g, content, cb_rows[14], objs[1314], 'CheckboxButton', anc_cb_row,
            'leftHandPanel', None, None, 14, None, None,
        )
        self.assertFalse(m_cb14['at_bottom'])
        self.assertFalse(m_cb14['can_escape_down'])

        # Apply Filter to Route (idx=15, curr=1 == max=1): blocks Down cleanly.
        objs[1210]['values']['_currScrollPos'] = 1
        m_cb15 = extract_map_focus_context(
            g, content, cb_rows[15], objs[1315], 'CheckboxButton', anc_cb_row,
            'leftHandPanel', None, None, 15, None, None,
        )
        self.assertTrue(m_cb15['at_bottom'])
        self.assertTrue(m_cb15['can_escape_down'])
        self.assertEqual(compute_map_boundary_flags(m_cb15)[1], True)

        # 2. left_level0 with hidden/non-focusable menuBtnsLevel1.
        anc_l0 = (
            (content, objs[1070]['class']),
            (lhp, objs[1050]['class']),
            (lhp_c, None),
            (dlp, objs[1040]['class']),
            (dlp_c, None),
            (lvl0, objs[1031]['class']),
            (lvl0_c, None),
            (lvl0_rc, objs[1030]['class']),
            (lvl0_rc_c, None),
            (grp0, objs[1020]['class']),
            (grp0_c, None),
            (bl0, objs[1010]['class']),
            (bl0_irc, None),
        )
        m_bm = extract_map_focus_context(
            g, content, bm_btn, objs[1001], 'LHSMenuButton', anc_l0,
            'leftHandPanel', None, None, 0, False, None,
        )
        self.assertEqual((m_bm['group_index'], m_bm['group_count']), (0, 2))
        self.assertTrue(m_bm['can_escape_up'])
        self.assertFalse(m_bm['can_escape_down'])
        self.assertTrue(m_bm['can_escape_right'])
        self.assertEqual(compute_map_boundary_flags(m_bm), (True, False, True))

        m_col = extract_map_focus_context(
            g, content, col_btn, objs[1002], 'LHSMenuButton', anc_l0,
            'leftHandPanel', None, None, 1, False, None,
        )
        self.assertFalse(m_col['can_escape_up'])
        self.assertFalse(m_col['can_escape_down'])
        self.assertTrue(m_col['can_escape_right'])

        # When menuBtnsLevel1 is visible and focusable, Right can escape into it.
        lvl1['own_visible'] = True
        lvl1_o['own_visible'] = True
        lvl1_o['values']['_focusable'] = True
        m_bm_exp = extract_map_focus_context(
            g, content, bm_btn, objs[1001], 'LHSMenuButton', anc_l0,
            'leftHandPanel', None, None, 0, True, None,
        )
        self.assertFalse(m_bm_exp['can_escape_right'])

        # 3. left_level1 with active panelsViewStack -> Right can enter subpanel.
        anc_l1 = (
            (content, objs[1070]['class']),
            (lhp, objs[1050]['class']),
            (lhp_c, None),
            (dlp, objs[1040]['class']),
            (dlp_c, None),
            (lvl1, objs[1131]['class']),
            (lvl1_c, None),
            (lvl1_rc, objs[1130]['class']),
            (lvl1_rc_c, None),
            (mbpl, objs[1120]['class']),
            (mbpl_c, None),
            (mb_list, objs[1110]['class']),
            (mb_irc, None),
        )
        m_fi = extract_map_focus_context(
            g, content, faction_btn, objs[1101], 'LHSMenuButton', anc_l1,
            'leftHandPanel', None, None, 0, None, None,
        )
        self.assertTrue(m_fi['can_escape_up'])
        self.assertFalse(m_fi['can_escape_down'])
        self.assertFalse(m_fi['can_escape_right'])
        self.assertEqual(compute_map_boundary_flags(m_fi), (True, False, False))

        m_st = extract_map_focus_context(
            g, content, star_type_btn, objs[1102], 'LHSMenuButton', anc_l1,
            'leftHandPanel', None, None, 1, None, None,
        )
        self.assertFalse(m_st['can_escape_up'])
        self.assertTrue(m_st['can_escape_down'])
        self.assertFalse(m_st['can_escape_right'])
        self.assertEqual(compute_map_boundary_flags(m_st), (False, True, False))

        # 4. _find_visible_viewstack_child unwraps ViewStack._content (not _skinContainer).
        active_obj, active_node = _find_visible_viewstack_child(g, vs_o, vs, None)
        self.assertIsNotNone(active_node)
        self.assertEqual(active_node['address'], cb_panel['address'])
        self.assertIsNotNone(active_obj)
        self.assertEqual(active_obj['class'], 'components.leftHandPanels::GMCheckboxButtonListComponent')

        # 5. is_node_visually_bottom handles gp == 0 (identity transform at y=0) and fails open when all gp == 0.
        r0 = {'address': 0x1000, 'owner_slot': 0x10}
        r1 = {'address': 0x2000, 'owner_slot': 0x20}

        class _GeomIO:
            def __init__(self, mem: dict[int, bytes]) -> None:
                self._mem = mem

            def read(self, addr, *_args):
                return self._mem[addr]

            def read_many(self, reqs):
                return [self._mem[r[0]] for r in reqs]

        g_mixed = _FakeGraph({}, {}, {})
        g_mixed.io = _GeomIO({
            0x1050: struct.pack('<Q', 0),
            0x2050: struct.pack('<Q', 0x3000),
            0x3000: struct.pack('<2i', 0, 600),
        })
        self.assertFalse(is_node_visually_bottom(g_mixed, r0, [r0, r1]))
        self.assertTrue(is_node_visually_bottom(g_mixed, r1, [r0, r1]))

        g_zero = _FakeGraph({}, {}, {})
        g_zero.io = _GeomIO({
            0x1050: struct.pack('<Q', 0),
            0x2050: struct.pack('<Q', 0),
        })
        self.assertFalse(is_node_visually_bottom(g_zero, r0, [r0, r1]))
        self.assertFalse(is_node_visually_bottom(g_zero, r1, [r0, r1]))

    def test_map_lhs_button_own_identity_beats_open_viewstack_panel_header(self) -> None:
        from native.hubs.scaleform.screens.map_panels import _peek_map_button_details

        nodes: dict[int, dict] = {}
        objs: dict[int, dict] = {}
        cmap: dict[int, list[dict]] = {}
        sprites: set[int] = set()
        next_addr = [8000]

        def alloc_sprite() -> dict:
            addr = next_addr[0]
            next_addr[0] += 1
            n = _node(addr, None)
            nodes[addr] = n
            objs[addr] = _obj(addr, 'flash.display::Sprite')
            sprites.add(addr)
            return n

        def add_container(addr: int, name: str | None, cls: str, kids: list[dict], **vals) -> tuple[dict, dict, dict]:
            skin = alloc_sprite()
            content_sp = alloc_sprite()
            n = _node(addr, name)
            o = _obj(addr, cls, _content=objs[content_sp['address']], **vals)
            nodes[addr] = n
            objs[addr] = o
            cmap[addr] = [skin, content_sp]
            cmap[content_sp['address']] = list(kids)
            return n, o, content_sp

        # Header nodes on gmCheckboxButtonsPanel ("Map mode" / "Star Class").
        h_sub_lbl = _node(2101, 'headingLabel')
        h_main_lbl = _node(2102, 'mainHeadingLabel')
        h_sub_tf = _node(2103, 'label', kind='text')
        h_main_tf = _node(2104, 'label', kind='text')
        h_sub_obj = _obj(2101, 'core.components::Label')
        h_main_obj = _obj(2102, 'core.components::Label')
        lhs_hdr_node = _node(2105, 'lhsHeader')
        lhs_hdr_obj = _obj(2105, 'components::LHSHeaderDetails', headingLabel=h_sub_obj, mainHeadingLabel=h_main_obj)
        for n, o in ((h_sub_lbl, h_sub_obj), (h_main_lbl, h_main_obj), (lhs_hdr_node, lhs_hdr_obj)):
            nodes[n['address']] = n
            objs[n['address']] = o
        nodes[h_sub_tf['address']] = h_sub_tf
        nodes[h_main_tf['address']] = h_main_tf
        cmap[2101] = [h_sub_tf]
        cmap[2102] = [h_main_tf]
        cmap[2105] = [h_sub_lbl, h_main_lbl]

        cb_panel, _cb_panel_o, _cb_panel_c = add_container(
            2110, 'gmCheckboxButtonsPanel', 'components.leftHandPanels::GMCheckboxButtonListComponent',
            [lhs_hdr_node], lhsHeader=lhs_hdr_obj,
        )
        vs, vs_o, _vs_c = add_container(2120, 'panelsViewStack', 'core.components::ViewStack', [cb_panel], _visibleIndex=0)
        mbpl, _mbpl_o, _mbpl_c = add_container(
            2130, None, 'components::MenuButtonsAndPanelListComponent', [vs], panelsViewStack=vs_o,
        )
        lvl1, lvl1_o, _lvl1_c = add_container(2140, 'menuBtnsLevel1', 'core.components::VDataPane', [mbpl])
        lhp, lhp_o, _lhp_c = add_container(2150, 'leftHandPanel', 'components::LeftHandPanel', [lvl1], menuBtnsLevel1=lvl1_o)
        tip_node = _node(2160, 'lhsButtonDetailsComponent', visible=False)
        tip_obj = _obj(2160, 'components::LHSButtonDetailsComponent', visible=False)
        nodes[2160] = tip_node
        objs[2160] = tip_obj
        content, _content_o, _content_c = add_container(
            2170, 'content', 'components::Content', [lhp, tip_node],
            leftHandPanel=lhp_o, lhsButtonDetailsComponent=tip_obj,
        )

        # LHSMenuButton mocks whose tooltips are hidden and _data.label is empty/missing.
        btn_sec = _obj(2201, 'components.itemRenderers::LHSMenuButton', _data={'iconString': 'GM_Security'})
        btn_star = _obj(2202, 'components.itemRenderers::LHSMenuButton', _data={'iconString': 'GM_StarType'})
        btn_blank = _obj(2203, 'components.itemRenderers::LHSMenuButton', _data={})
        btn_pilot = _obj(2204, 'components.itemRenderers::LHSMenuButton', _data={'iconString': 'GM_PilotFed'})

        g = _FakeGraph(nodes, objs, cmap, sprite_addrs=sprites)
        # Provide text strings for LHSHeaderDetails labels so panel-header fallback WOULD return ('Map mode', 'Star Class').
        hdr_texts = {2103: 'Map mode', 2104: 'Star Class'}
        g.menu.string = lambda *_a: ''
        g.text = lambda node_addr, *_a: hdr_texts.get(node_addr, '')
        orig_value = g.value

        def _with_text(o: dict, nm: str, kd: str):
            if nm == 'text' and o['display'] in hdr_texts:
                return hdr_texts[o['display']]
            return orig_value(o, nm, kd)

        g.value = _with_text
        # Attach a simple _read_label_container_text patch so header lookup returns live text deterministically.
        from unittest import mock

        anc_l1 = (
            (content, objs[2170]['class']),
            (lhp, objs[2150]['class']),
            (lvl1, objs[2140]['class']),
            (mbpl, objs[2130]['class']),
        )
        anc_l0 = (
            (content, objs[2170]['class']),
            (lhp, objs[2150]['class']),
        )

        def _fake_label(_g, ref, fld, _cache):
            if ref is lhs_hdr_obj:
                return 'Map mode' if fld == 'headingLabel' else 'Star Class'
            return None

        with mock.patch('native.hubs.scaleform.screens.map_panels._read_label_container_text', side_effect=_fake_label):
            # 1. Untoggled L1 button with own icon -> 'Security', NOT active panel 'Star Class'.
            self.assertEqual(
                _peek_map_button_details(g, anc_l1, 'LHSMenuButton', False, None, btn_obj=btn_sec),
                (('Security',), None),
            )
            # 2. Toggled L1 button with own icon -> 'Star Type', NOT active panel 'Star Class'.
            self.assertEqual(
                _peek_map_button_details(g, anc_l1, 'LHSMenuButton', True, None, btn_obj=btn_star),
                (('Star Type',), None),
            )
            # 3. Untoggled L1 button with NO _data and NO icon -> empty, NEVER hijacks active panel header.
            self.assertEqual(
                _peek_map_button_details(g, anc_l1, 'LHSMenuButton', False, None, btn_obj=btn_blank),
                ((), None),
            )
            # 4. Expanded L0 button with own icon while Star Class panel is open -> 'Pilot Fed', NOT ('Star Class', 'Map mode').
            self.assertEqual(
                _peek_map_button_details(g, anc_l0, 'LHSMenuButton', True, None, btn_obj=btn_pilot),
                (('Pilot Fed',), None),
            )

    def test_pr1_size_filter_vertical_next_button_empty_level1_and_depth5_panel(self) -> None:
        from native.hubs.scaleform.screens.map_focus_zones import _HORIZONTAL_CLASSES
        from native.hubs.scaleform.screens.map_panels import _find_active_lhs_panel

        # 1. GMSizeFilterComponent is vertical (not in _HORIZONTAL_CLASSES).
        self.assertNotIn('GMSizeFilterComponent', _HORIZONTAL_CLASSES)

        content = _node(1, 'content')
        search = _node(2, 'gmNameSearchComponent')
        next_btn = _node(3, 'nextButton')
        bonus_btn = _node(4, 'bonusResultButton')
        lhp = _node(10, 'leftHandPanel')
        rhp = _node(11, 'rightHandPanel', visible=False)
        dlp = _node(12, 'defaultLeftPanel')
        lvl1 = _node(13, 'menuBtnsLevel1')
        w1 = _node(14, 'w1')
        w2 = _node(15, 'w2')
        w3 = _node(16, 'w3')
        w4 = _node(17, 'w4')
        mbpl = _node(18, None)
        mb_list = _node(19, 'menuButtonsList')
        l1_btn = _node(20, None)
        vs = _node(21, 'panelsViewStack')
        size_panel = _node(22, 'sizeFilterPanel')
        size_cb = _node(23, 'sizeFilterOptionsComboBox')
        other_btn = _node(24, 'otherBtn')

        nodes = {n['address']: n for n in (
            content, search, next_btn, bonus_btn, lhp, rhp, dlp, lvl1,
            w1, w2, w3, w4, mbpl, mb_list, l1_btn, vs, size_panel, size_cb, other_btn,
        )}
        search_obj = _obj(2, 'components::GMNameSearchComponent', visible=True, _hasResults=False)
        rhp_obj = _obj(11, 'components::RightHandPanel', visible=False)
        lvl1_obj = _obj(13, 'core.components::VDataPane')
        dlp_obj = _obj(12, 'core.components::HBox')
        vs_obj = _obj(21, 'core.components::ViewStack', _visibleIndex=-1)
        objs = {
            1: _obj(1, 'components::Content', gmNameSearchComponent=search_obj, rightHandPanel=rhp_obj),
            2: search_obj,
            3: _obj(3, 'core.components::Button', _enabled=True, _focusable=True),
            4: _obj(4, 'components.itemRenderers::SearchResultButton', _enabled=True, _focusable=True),
            10: _obj(10, 'components::LeftHandPanel', menuBtnsLevel1=lvl1_obj, defaultLeftPanel=dlp_obj),
            11: rhp_obj,
            12: dlp_obj,
            13: lvl1_obj,
            14: _obj(14, 'flash.display::Sprite'),
            15: _obj(15, 'flash.display::Sprite'),
            16: _obj(16, 'flash.display::Sprite'),
            17: _obj(17, 'flash.display::Sprite'),
            18: _obj(18, 'components::MenuButtonsAndPanelListComponent', panelsViewStack=vs_obj),
            19: _obj(19, 'components::MapUIVList', _currScrollPos=0, _maxScrollPos=0),
            20: _obj(20, 'components.itemRenderers::LHSMenuButton', _enabled=True, _focusable=True),
            21: vs_obj,
            22: _obj(22, 'components.leftHandPanels::GMSizeFilterComponent'),
            23: _obj(23, 'components::CheckboxButton', _enabled=True, _focusable=True),
            24: _obj(24, 'core.components::Button', _enabled=True, _focusable=True),
        }
        cmap = {
            1: [search, lhp, rhp],
            2: [next_btn, bonus_btn],
            10: [dlp, other_btn],
            12: [lvl1],
            13: [w1],
            14: [w2],
            15: [w3],
            16: [w4],
            17: [mbpl],
            18: [mb_list, vs],
            19: [l1_btn],
            21: [],
        }
        g = _FakeGraph(nodes, objs, cmap, sprite_addrs={14, 15, 16, 17})

        # 2. nextButton & bonusResultButton get top_search subzones with boundary flags.
        m_next = extract_map_focus_context(
            g, content, next_btn, objs[3], 'Button',
            ((content, objs[1]['class']), (search, objs[2]['class'])),
            'gmNameSearchComponent', None, 'nextButton', None, None, None,
        )
        self.assertEqual((m_next['zone'], m_next['subzone']), ('top_search', 'search_field'))
        self.assertEqual(compute_map_boundary_flags(m_next), (True, True, False))

        search_obj['values']['_hasResults'] = True
        m_bonus = extract_map_focus_context(
            g, content, bonus_btn, objs[4], 'SearchResultButton',
            ((content, objs[1]['class']), (search, objs[2]['class'])),
            'gmNameSearchComponent', None, 'bonusResultButton', 0, None, None,
        )
        self.assertEqual((m_bonus['zone'], m_bonus['subzone']), ('top_search', 'search_results'))
        self.assertEqual(compute_map_boundary_flags(m_bonus)[1], False)

        # 3. Checkbox inside GMSizeFilterComponent is NOT flagged horizontal and blocks Right when RHS hidden.
        m_size = extract_map_focus_context(
            g, content, size_cb, objs[23], 'CheckboxButton',
            ((content, objs[1]['class']), (lhp, objs[10]['class']), (size_panel, objs[22]['class'])),
            'leftHandPanel', None, 'sizeFilterOptionsComboBox', None, None, None,
        )
        self.assertFalse(m_size['is_horizontal_control'])
        self.assertEqual(compute_map_boundary_flags(m_size)[2], True)

        # 4. left_level1 with empty panelsViewStack & left_other block Right when RHS hidden.
        m_l1_empty = extract_map_focus_context(
            g, content, l1_btn, objs[20], 'LHSMenuButton',
            ((content, objs[1]['class']), (lhp, objs[10]['class']), (dlp, objs[12]['class']),
             (lvl1, objs[13]['class']), (mbpl, objs[18]['class']), (mb_list, objs[19]['class'])),
            'leftHandPanel', None, None, 0, None, None,
        )
        self.assertEqual(m_l1_empty['subzone'], 'left_level1')
        self.assertEqual(compute_map_boundary_flags(m_l1_empty)[2], True)

        m_other = extract_map_focus_context(
            g, content, other_btn, objs[24], 'Button',
            ((content, objs[1]['class']), (lhp, objs[10]['class'])),
            'leftHandPanel', None, 'otherBtn', None, None, None,
        )
        self.assertEqual(m_other['subzone'], 'left_other')
        self.assertEqual(compute_map_boundary_flags(m_other), (False, False, True))

        # 5. Depth-5 nested panel under menuBtnsLevel1 is discovered by _find_active_lhs_panel (d < 5).
        cmap[21] = [size_panel]
        vs_obj['values']['_visibleIndex'] = 0
        p_obj, p_node = _find_active_lhs_panel(g, objs[10], lhp, None)
        self.assertIsNotNone(p_node)
        self.assertEqual(p_node['address'], size_panel['address'])

    def test_focused_bookmark_container_escape_reentry_and_wait_state(self) -> None:
        content = _node(1, 'content')
        search = _node(2, 'gmNameSearchComponent')
        results_list = _node(3, 'searchResultsList')
        lhp = _node(10, 'leftHandPanel')
        rhp = _node(11, 'rightHandPanel', visible=False)
        dlp = _node(12, 'defaultLeftPanel')
        lvl1 = _node(13, 'menuBtnsLevel1')
        mbpl = _node(14, None)
        vs = _node(15, 'panelsViewStack')
        bm_panel = _node(16, 'bmPanel')
        lhs_hdr = _node(17, 'lhsHeader')
        bm_list = _node(18, 'bookmarkList')
        empty_state = _node(19, 'emptyState', visible=False)
        bm_btn = _node(20, 'row0')

        search_obj = _obj(2, 'components::GMNameSearchComponent', visible=True, _hasResults=False)
        rhp_obj = _obj(11, 'components::RightHandPanel', visible=False)
        bm_list_obj = _obj(
            18, 'core.components::VMenu',
            _focusable=True, _enabled=True, _currScrollPos=1, _maxScrollPos=1,
        )
        bm_panel_obj = _obj(
            16, 'components.leftHandPanels::BookmarkListPanelComponent',
            _mostRecentlyFocusedChild=None,
        )
        vs_obj = _obj(15, 'core.components::ViewStack', _visibleIndex=0)
        nodes = {n['address']: n for n in (
            content, search, results_list, lhp, rhp, dlp, lvl1,
            mbpl, vs, bm_panel, lhs_hdr, bm_list, empty_state, bm_btn,
        )}
        objs = {
            1: _obj(1, 'components::Content', gmNameSearchComponent=search_obj, rightHandPanel=rhp_obj),
            2: search_obj,
            3: _obj(3, 'core.components::VList', _currScrollPos=0, _maxScrollPos=0),
            10: _obj(10, 'components::LeftHandPanel'),
            11: rhp_obj,
            12: _obj(12, 'core.components::HBox'),
            13: _obj(13, 'core.components::VDataPane'),
            14: _obj(14, 'components::MenuButtonsAndPanelListComponent', panelsViewStack=vs_obj),
            15: vs_obj,
            16: bm_panel_obj,
            17: _obj(17, 'components::LHSHeaderDetails'),
            18: bm_list_obj,
            19: _obj(19, 'core.components::VBox'),
            20: _obj(20, 'map.components::BookmarkButton', _enabled=True, _focusable=True),
        }
        cmap = {
            1: [search, lhp, rhp],
            2: [results_list],
            10: [dlp],
            12: [lvl1],
            13: [mbpl],
            14: [vs],
            15: [bm_panel],
            16: [lhs_hdr, bm_list, empty_state],
            18: [bm_btn],
        }
        g = _FakeGraph(nodes, objs, cmap)
        bm_anc = (
            (content, objs[1]['class']),
            (lhp, objs[10]['class']),
            (dlp, objs[12]['class']),
            (lvl1, objs[13]['class']),
            (mbpl, objs[14]['class']),
            (vs, objs[15]['class']),
        )

        # Visit 1: _mostRecentlyFocusedChild is None -> Down enters bookmarkList without re-entry.
        m_v1 = extract_map_focus_context(
            g, content, bm_panel, bm_panel_obj, 'BookmarkListPanelComponent', bm_anc,
            'leftHandPanel', None, 'bmPanel', None, None, None,
        )
        self.assertTrue(m_v1['can_escape_up'])
        self.assertFalse(m_v1['can_escape_down'])
        self.assertFalse(m_v1['container_reentry_needed'])
        self.assertEqual(compute_map_boundary_flags(m_v1)[1], False)

        # Visit 2: _mostRecentlyFocusedChild == bookmarkList -> trapped vertical box signals re-entry.
        bm_panel_obj['values']['_mostRecentlyFocusedChild'] = bm_list_obj
        m_v2 = extract_map_focus_context(
            g, content, bm_panel, bm_panel_obj, 'BookmarkListPanelComponent', bm_anc,
            'leftHandPanel', None, 'bmPanel', None, None, None,
        )
        self.assertTrue(m_v2['can_escape_up'])
        self.assertTrue(m_v2['can_escape_down'])
        self.assertTrue(m_v2['container_reentry_needed'])

        # Genuinely empty panel: bookmarkList hidden, emptyState visible -> no re-entry, Up/Down blocked.
        bm_list['own_visible'] = False
        empty_state['own_visible'] = True
        m_empty = extract_map_focus_context(
            g, content, bm_panel, bm_panel_obj, 'BookmarkListPanelComponent', bm_anc,
            'leftHandPanel', None, 'bmPanel', None, None, None,
        )
        self.assertTrue(m_empty['can_escape_up'])
        self.assertTrue(m_empty['can_escape_down'])
        self.assertFalse(m_empty['container_reentry_needed'])
        self.assertEqual(compute_map_boundary_flags(m_empty)[:2], (True, True))

        # Restore visible bookmarkList for remaining checks.
        bm_list['own_visible'] = True
        empty_state['own_visible'] = False

        # panelsViewStack container focus fails open (consumed_up/down=True -> can_escape=False -> block=False).
        m_vs = extract_map_focus_context(
            g, content, vs, vs_obj, 'ViewStack', bm_anc[:-1],
            'leftHandPanel', None, 'panelsViewStack', None, None, None,
        )
        self.assertFalse(m_vs['can_escape_up'])
        self.assertFalse(m_vs['can_escape_down'])
        self.assertEqual(compute_map_boundary_flags(m_vs)[:2], (False, False))

        # Scrollable bookmarkList focused directly with curr == max and item_index=None stays fail-open.
        m_list = extract_map_focus_context(
            g, content, bm_list, bm_list_obj, 'VMenu', bm_anc + ((bm_panel, bm_panel_obj['class']),),
            'leftHandPanel', None, 'bookmarkList', None, None, None,
        )
        self.assertFalse(m_list['at_bottom'])
        self.assertFalse(m_list['can_escape_down'])
        self.assertEqual(compute_map_boundary_flags(m_list)[1], False)

        # is_wait_state=True clears container_reentry_needed and disables all boundary blocks.
        m_wait = extract_map_focus_context(
            g, content, bm_panel, bm_panel_obj, 'BookmarkListPanelComponent', bm_anc,
            'leftHandPanel', None, 'bmPanel', None, None, None,
            is_wait_state=True,
        )
        self.assertTrue(m_wait['is_wait_state'])
        self.assertFalse(m_wait['container_reentry_needed'])
        self.assertEqual(compute_map_boundary_flags(m_wait), (False, False, False))

        # Regression: empty searchResultsList still blocks Down; leaf BookmarkButton never triggers re-entry.
        m_sr = extract_map_focus_context(
            g, content, results_list, objs[3], 'VList',
            ((content, objs[1]['class']), (search, objs[2]['class'])),
            'gmNameSearchComponent', None, 'searchResultsList', None, None, None,
        )
        self.assertEqual(compute_map_boundary_flags(m_sr)[1], True)

        m_leaf = extract_map_focus_context(
            g, content, bm_btn, objs[20], 'BookmarkButton',
            bm_anc + ((bm_panel, bm_panel_obj['class']), (bm_list, bm_list_obj['class'])),
            'leftHandPanel', None, 'row0', 0, None, None,
        )
        self.assertFalse(m_leaf['container_reentry_needed'])

    def test_bookmark_folder_rows_inside_item_renderer_container_not_wait_ko_en(self) -> None:
        from elite_access.i18n import use_language
        from native.hubs.scaleform.screens.map_ui import (
            _count_visible_bookmark_rows,
            _peek_map_bookmark_panel_state,
        )

        def _build_folder_graph(*, wrap_content: bool, folder_names: tuple[str, ...]):
            content = _node(1, 'content')
            lhp = _node(10, 'leftHandPanel')
            dlp = _node(12, 'defaultLeftPanel')
            lvl1 = _node(13, 'menuBtnsLevel1')
            mbpl = _node(14, None)
            vs = _node(15, 'panelsViewStack')
            bm_panel = _node(16, 'bmPanel')
            bm_list = _node(18, 'bookmarkList')
            empty_state = _node(19, 'emptyState', visible=False)
            content_wrap = _node(20, '_content')
            irc = _node(21, '_itemRendererContainer')

            vs_obj = _obj(15, 'core.components::ViewStack', _visibleIndex=0)
            bm_panel_obj = _obj(16, 'components.leftHandPanels::BookmarkListPanelComponent')
            bm_list_obj = _obj(18, 'core.components::VMenu', _focusable=True, _enabled=True)

            nodes = {n['address']: n for n in (
                content, lhp, dlp, lvl1, mbpl, vs, bm_panel, bm_list, empty_state, irc,
            )}
            objs = {
                1: _obj(1, 'components::Content'),
                10: _obj(10, 'components::LeftHandPanel'),
                12: _obj(12, 'core.components::HBox'),
                13: _obj(13, 'core.components::VDataPane'),
                14: _obj(14, 'components::MenuButtonsAndPanelListComponent', panelsViewStack=vs_obj),
                15: vs_obj,
                16: bm_panel_obj,
                18: bm_list_obj,
                19: _obj(19, 'core.components::VBox'),
                21: _obj(21, 'flash.display::Sprite'),
            }
            cmap = {
                1: [lhp],
                10: [dlp],
                12: [lvl1],
                13: [mbpl],
                14: [vs],
                15: [bm_panel],
                16: [bm_list, empty_state],
            }
            if wrap_content:
                nodes[20] = content_wrap
                objs[20] = _obj(20, 'flash.display::Sprite')
                cmap[18] = [content_wrap]
                cmap[20] = [irc]
            else:
                cmap[18] = [irc]

            row_nodes: list[dict] = []
            texts_map: dict[int, str] = {}
            for idx, title in enumerate(folder_names):
                row_addr = 30 + idx * 2
                txt_addr = row_addr + 1
                row_node = _node(row_addr, f'folderRow{idx}')
                txt_node = _node(txt_addr, 'labelField', kind='text')
                nodes[row_addr] = row_node
                nodes[txt_addr] = txt_node
                objs[row_addr] = _obj(row_addr, 'components.itemRenderers::BookmarkFolderButton')
                cmap[row_addr] = [txt_node]
                texts_map[txt_addr] = title
                row_nodes.append(row_node)
            cmap[21] = row_nodes

            g = _FakeGraph(nodes, objs, cmap, texts_map=texts_map)
            anc = (
                (content, objs[1]['class']),
                (lhp, objs[10]['class']),
                (dlp, objs[12]['class']),
                (lvl1, objs[13]['class']),
                (mbpl, objs[14]['class']),
                (vs, objs[15]['class']),
            )
            return g, bm_panel, bm_panel_obj, bm_list, anc

        cases = (
            (False, ('Systems', 'Stations', 'Planets'), '북마크 3개, 아래 키로 선택', '3 bookmarks, press Down to select'),
            (True, ('Systems', 'Stations'), '북마크 2개, 아래 키로 선택', '2 bookmarks, press Down to select'),
        )
        for wrap_content, folder_names, exp_ko, exp_en in cases:
            g, bm_panel, bm_panel_obj, bm_list, anc = _build_folder_graph(
                wrap_content=wrap_content, folder_names=folder_names,
            )
            row_count, truncated = _count_visible_bookmark_rows(g, bm_list, None)
            self.assertEqual((row_count, truncated), (len(folder_names), False))

            for lang, exp_txt in (('ko', exp_ko), ('en', exp_en)):
                with self.subTest(wrap_content=wrap_content, lang=lang), use_language(lang):
                    _sec, texts, _desc, is_wait = _peek_map_bookmark_panel_state(
                        g, bm_panel, bm_panel_obj, 'BookmarkListPanelComponent',
                        anc, None, (), None, None,
                    )
                    self.assertFalse(is_wait)
                    self.assertEqual(texts, (exp_txt,))

        # Guard against wrapper cycles (_content -> _itemRendererContainer -> _content).
        g_cyc, _bp, _bpo, bm_list_cyc, _anc_cyc = _build_folder_graph(
            wrap_content=True, folder_names=(),
        )
        g_cyc.menu._children[21] = [g_cyc.nodes[20]]
        self.assertEqual(_count_visible_bookmark_rows(g_cyc, bm_list_cyc, None), (0, False))


if __name__ == '__main__':
    unittest.main()
