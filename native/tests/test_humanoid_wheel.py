"""Offline bilingual (KO/EN) tests for HumanoidHUDApp wheel extraction and root selection."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from elite_access.i18n import use_language
from native.hubs.scaleform.focus import _read_active_ui_focus_once
from native.hubs.scaleform.focus_format import format_ui_focus
from native.hubs.scaleform.labels import NON_UI_HUD_APPS, ROOT_PRIORITY
from native.hubs.scaleform.models import UIFocusSnapshot, UISessionCache
from native.hubs.scaleform.root_select import _select_active_root
from native.hubs.scaleform.screens.humanoid_wheel import (
    _find_active_humanoid_wheel,
    extract_humanoid_wheel_focus,
)
from native.collector.packet_session import Limits


class _FakeMenu:
    def __init__(self, children: dict[int, list[dict]] | None = None, texts: dict[int, str] | None = None) -> None:
        self._children = children or {}
        self._texts = texts or {}
        self.children_calls: list[int] = []

    def children(self, node: dict) -> list[dict]:
        addr = node['address']
        self.children_calls.append(addr)
        return list(self._children.get(addr, ()))

    def text(self, node: dict) -> str:
        return self._texts.get(node['address'], '')


class _FakeGraph:
    def __init__(
        self,
        *,
        objects: dict[int, dict],
        children: dict[int, list[dict]] | None = None,
        texts: dict[int, str] | None = None,
        refs: dict[tuple[int, str], dict] | None = None,
        fields: dict[tuple[int, str], object] | None = None,
        strings: dict[tuple[int, str], str] | None = None,
    ) -> None:
        self.objects = objects
        self.menu = _FakeMenu(children, texts)
        self.refs = refs or {}
        self.fields = fields or {}
        self.strings = strings or {}

    def from_display(self, addr: int, _owner_slot: int = 0) -> dict | None:
        return self.objects.get(addr)


def _node(addr: int, *, kind: str = 'container', vis: bool = True, name: str = '') -> dict:
    return {'address': addr, 'owner_slot': addr + 0x10, 'kind': kind, 'own_visible': vis, 'name': name}


def _obj(addr: int, cls: str, *, vis: bool = True, kind: str = 'container', name: str = '') -> tuple[dict, dict]:
    n = _node(addr, kind=kind, vis=vis, name=name)
    o = {'as3': addr + 0x10000, 'display': addr, 'owner_slot': addr + 0x10, 'own_visible': vis, 'class_name': cls, '_node': n}
    return o, n


def _wheel_patches(graph: _FakeGraph):
    def _ref(_g, obj, fld, _c=None, **_kw):
        return graph.refs.get((obj['as3'], fld))

    def _refs(_g, obj, flds, _c=None, **_kw):
        return {f: graph.refs.get((obj['as3'], f)) for f in flds}

    def _field(_g, obj, fld, _kind, _c=None):
        return graph.fields.get((obj['as3'], fld))

    def _fields(_g, obj, specs, _c=None, **_kw):
        return {f: graph.fields.get((obj['as3'], f)) for f, _k in specs}

    def _str(_g, obj, fld, _c=None):
        return graph.strings.get((obj['as3'], fld))

    def _disp(_g, ref_obj):
        if ref_obj is None:
            return None
        return ref_obj.get('_node') or graph.objects.get(ref_obj.get('display'), {}).get('_node')

    def _cls(_g, obj, _c=None):
        return str(obj.get('class_name', '')).rsplit('::', 1)[-1]

    return (
        patch('native.hubs.scaleform.screens.humanoid_wheel._read_reference_fast', side_effect=_ref),
        patch('native.hubs.scaleform.screens.humanoid_wheel._batch_refs', side_effect=_refs),
        patch('native.hubs.scaleform.screens.humanoid_wheel._read_field_fast', side_effect=_field),
        patch('native.hubs.scaleform.screens.humanoid_wheel._read_fields_fast', side_effect=_fields),
        patch('native.hubs.scaleform.screens.humanoid_wheel._batch_fields', side_effect=_fields),
        patch('native.hubs.scaleform.screens.humanoid_wheel._read_string_field_fast', side_effect=_str),
        patch('native.hubs.scaleform.screens.humanoid_wheel._display_node_for_ref', side_effect=_disp),
        patch('native.hubs.scaleform.screens.humanoid_wheel._safe_short_class_name', side_effect=_cls),
        patch('native.hubs.scaleform.screens.humanoid_wheel._batch_from_display', side_effect=lambda g, ns: [g.from_display(n['address']) for n in ns]),
    )


def _apply_patches(stack, patches):
    for p in patches:
        stack.enter_context(p)


def _to_snap(hit: dict, *, gui_focus: int | None = None) -> UIFocusSnapshot:
    return UIFocusSnapshot(
        screen_kind='humanoid_hud_overlay',
        root_class='HumanoidHUDApp',
        screen_label=hit['screen_label'],
        section_name=hit['section_name'],
        section_label=hit['section_label'],
        popup_label=hit['popup_label'],
        control_name=hit['control_name'],
        control_class=hit['control_class'],
        texts=hit['texts'],
        description=hit['description'],
        focused_index=hit['focused_index'],
        list_count=hit['list_count'],
        enabled=hit['enabled'],
        toggled=hit['toggled'],
        expanded=hit['expanded'],
        gui_focus=gui_focus,
    )


class _ExitStackHelper:
    def __init__(self, patches):
        self._patches = patches

    def __enter__(self):
        for p in self._patches:
            p.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        for p in reversed(self._patches):
            p.__exit__(exc_type, exc, tb)


class HumanoidWheelExtractionTests(unittest.TestCase):
    def _build_hud_with_wheel(
        self,
        *,
        root_vis: bool = True,
        container_vis: bool = True,
        access_wrap_vis: bool = False,
        access_vis: bool = False,
        item_wrap_vis: bool = False,
        item_vis: bool = False,
    ):
        root_o, root_n = _obj(0x100, 'HumanoidHUDApp', vis=root_vis)
        cnt_o, cnt_n = _obj(0x200, 'hud::HUDPartContainer', vis=container_vis)
        aw_wrap_o, aw_wrap_n = _obj(0x300, 'flash.display::MovieClip', vis=access_wrap_vis)
        aw_o, aw_n = _obj(0x310, 'components::AccessWheel', vis=access_vis)
        other_wrap_o, other_wrap_n = _obj(0x400, 'flash.display::MovieClip', vis=True)
        other_o, other_n = _obj(0x410, 'components::Vitals', vis=True)
        iw_wrap_o, iw_wrap_n = _obj(0x500, 'flash.display::MovieClip', vis=item_wrap_vis)
        iw_o, iw_n = _obj(0x510, 'components::ItemWheel', vis=item_vis)

        objects = {
            0x100: root_o, 0x200: cnt_o,
            0x300: aw_wrap_o, 0x310: aw_o,
            0x400: other_wrap_o, 0x410: other_o,
            0x500: iw_wrap_o, 0x510: iw_o,
        }
        children = {
            0x200: [aw_wrap_n, other_wrap_n, iw_wrap_n],
            0x300: [aw_n],
            0x400: [other_n],
            0x500: [iw_n],
        }
        refs = {(root_o['as3'], 'container'): cnt_o}
        graph = _FakeGraph(objects=objects, children=children, refs=refs)
        return graph, root_o, aw_o, iw_o, other_wrap_n

    def test_hidden_root_container_wrapper_or_wheel_fails_closed_and_warm_cache_skips_siblings(self) -> None:
        cases = (
            dict(root_vis=False, access_wrap_vis=True, access_vis=True),
            dict(container_vis=False, access_wrap_vis=True, access_vis=True),
            dict(access_wrap_vis=False, access_vis=True),
            dict(access_wrap_vis=True, access_vis=False),
            dict(item_wrap_vis=False, item_vis=True),
            dict(item_wrap_vis=True, item_vis=False),
        )
        for kw in cases:
            with self.subTest(**kw):
                graph, root_o, _aw, _iw, _other = self._build_hud_with_wheel(**kw)
                with _ExitStackHelper(_wheel_patches(graph)):
                    self.assertIsNone(extract_humanoid_wheel_focus(graph, root_o, UISessionCache()))

        # Warm cache skips unrelated sibling wrappers (0x400) on subsequent closed polls.
        graph, root_o, _aw, _iw, _other = self._build_hud_with_wheel()
        cache = UISessionCache()
        with _ExitStackHelper(_wheel_patches(graph)):
            self.assertIsNone(_find_active_humanoid_wheel(graph, root_o, cache))
            self.assertIn(0x100, cache.humanoid_wheel_parts)
            graph.menu.children_calls.clear()
            self.assertIsNone(_find_active_humanoid_wheel(graph, root_o, cache))
            self.assertEqual(graph.menu.children_calls, [0x200])

        # Wrapper address change invalidates cache cleanly and re-discovers.
        alt_o, alt_n = _obj(0x900, 'components::AccessWheel', vis=True)
        alt_wrap_o, alt_wrap_n = _obj(0x880, 'flash.display::MovieClip', vis=True)
        graph.objects[0x880] = alt_wrap_o
        graph.objects[0x900] = alt_o
        graph.menu._children[0x200] = [alt_wrap_n]
        graph.menu._children[0x880] = [alt_n]
        with _ExitStackHelper(_wheel_patches(graph)):
            found = _find_active_humanoid_wheel(graph, root_o, cache)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found[0], 'access_wheel')
            self.assertIs(found[1], alt_o)

    def test_partial_cache_discovers_appended_or_lazy_item_wheel_child_idx_and_stale_class(self) -> None:
        # 1. Partial cache (only AccessWheel) + lazily appended ItemWheel wrapper -> rediscovers immediately.
        root_o, _root_n = _obj(0x100, 'HumanoidHUDApp', vis=True)
        cnt_o, _cnt_n = _obj(0x200, 'hud::HUDPartContainer', vis=True)
        aw_wrap_o, aw_wrap_n = _obj(0x300, 'flash.display::MovieClip', vis=False)
        aw_o, aw_n = _obj(0x310, 'components::AccessWheel', vis=False)
        other_wrap_o, other_wrap_n = _obj(0x400, 'flash.display::MovieClip', vis=False)
        other_o, other_n = _obj(0x410, 'components::Vitals', vis=False)
        graph = _FakeGraph(
            objects={
                0x100: root_o, 0x200: cnt_o,
                0x300: aw_wrap_o, 0x310: aw_o,
                0x400: other_wrap_o, 0x410: other_o,
            },
            children={0x200: [aw_wrap_n, other_wrap_n], 0x300: [aw_n], 0x400: [other_n]},
            refs={(root_o['as3'], 'container'): cnt_o},
        )
        cache = UISessionCache()
        with _ExitStackHelper(_wheel_patches(graph)):
            self.assertIsNone(_find_active_humanoid_wheel(graph, root_o, cache))
            self.assertEqual(set(cache.humanoid_wheel_parts[0x100]['parts']), {'access_wheel'})

            # Append ItemWheel wrapper to container -> wrapper_addrs changes -> discovers ItemWheel.
            iw_wrap_o, iw_wrap_n = _obj(0x500, 'flash.display::MovieClip', vis=True)
            iw_o, iw_n = _obj(0x510, 'components::ItemWheel', vis=True)
            graph.objects.update({0x500: iw_wrap_o, 0x510: iw_o})
            graph.menu._children[0x200] = [aw_wrap_n, other_wrap_n, iw_wrap_n]
            graph.menu._children[0x500] = [iw_n]
            found = _find_active_humanoid_wheel(graph, root_o, cache)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found[0], 'item_wheel')
            self.assertIs(found[1], iw_o)
            self.assertEqual(set(cache.humanoid_wheel_parts[0x100]['parts']), {'access_wheel', 'item_wheel'})

        # 2. Partial cache + lazily populated ItemWheel inside existing placeholder wrapper (same wrapper_addrs).
        ph_wrap_o, ph_wrap_n = _obj(0x600, 'flash.display::MovieClip', vis=False)
        lazy_iw_o, lazy_iw_n = _obj(0x610, 'components::ItemWheel', vis=True)
        graph2 = _FakeGraph(
            objects={
                0x100: root_o, 0x200: cnt_o,
                0x300: aw_wrap_o, 0x310: aw_o,
                0x400: other_wrap_o, 0x410: other_o,
                0x600: ph_wrap_o,
            },
            children={0x200: [aw_wrap_n, other_wrap_n, ph_wrap_n], 0x300: [aw_n], 0x400: [other_n], 0x600: []},
            refs={(root_o['as3'], 'container'): cnt_o},
        )
        cache2 = UISessionCache()
        with _ExitStackHelper(_wheel_patches(graph2)):
            self.assertIsNone(_find_active_humanoid_wheel(graph2, root_o, cache2))
            self.assertEqual(set(cache2.humanoid_wheel_parts[0x100]['parts']), {'access_wheel'})
            # Attach ItemWheel into wrapper index 2 and make it visible without changing wrapper_addrs.
            graph2.objects[0x610] = lazy_iw_o
            graph2.menu._children[0x600] = [lazy_iw_n]
            ph_wrap_o['own_visible'] = True
            ph_wrap_n['own_visible'] = True
            found2 = _find_active_humanoid_wheel(graph2, root_o, cache2)
            self.assertIsNotNone(found2)
            assert found2 is not None
            self.assertEqual(found2[0], 'item_wheel')
            self.assertIs(found2[1], lazy_iw_o)
            self.assertEqual(set(cache2.humanoid_wheel_parts[0x100]['parts']), {'access_wheel', 'item_wheel'})
            # Once both wheels are cached, subsequent closed polls skip sibling traversal.
            ph_wrap_o['own_visible'] = False
            ph_wrap_n['own_visible'] = False
            graph2.menu.children_calls.clear()
            self.assertIsNone(_find_active_humanoid_wheel(graph2, root_o, cache2))
            self.assertEqual(graph2.menu.children_calls, [0x200])

        # 3. ItemWheel as second child (kids[1]) behind hidden non-wheel container (kids[0]).
        wrap_c_o, wrap_c_n = _obj(0x700, 'flash.display::MovieClip', vis=True)
        bg_o, bg_n = _obj(0x710, 'components::Backdrop', vis=False)
        iw2_o, iw2_n = _obj(0x720, 'components::ItemWheel', vis=True)
        graph3 = _FakeGraph(
            objects={0x100: root_o, 0x200: cnt_o, 0x700: wrap_c_o, 0x710: bg_o, 0x720: iw2_o},
            children={0x200: [wrap_c_n], 0x700: [bg_n, iw2_n]},
            refs={(root_o['as3'], 'container'): cnt_o},
        )
        cache3 = UISessionCache()
        with _ExitStackHelper(_wheel_patches(graph3)):
            found3 = _find_active_humanoid_wheel(graph3, root_o, cache3)
            self.assertIsNotNone(found3)
            assert found3 is not None
            self.assertEqual(found3[0], 'item_wheel')
            self.assertIs(found3[1], iw2_o)
            self.assertEqual(cache3.humanoid_wheel_parts[0x100]['parts']['item_wheel'][3], 1)
            # Warm cache still resolves kids[1] directly.
            found3_warm = _find_active_humanoid_wheel(graph3, root_o, cache3)
            self.assertIsNotNone(found3_warm)
            assert found3_warm is not None
            self.assertIs(found3_warm[1], iw2_o)

        # 4. Stale cached class invalidation rediscovers ItemWheel at a new wrapper.
        w_old_o, w_old_n = _obj(0x800, 'flash.display::MovieClip', vis=True)
        c_old_o, c_old_n = _obj(0x810, 'components::AccessWheel', vis=True)
        w_new_o, w_new_n = _obj(0x820, 'flash.display::MovieClip', vis=True)
        c_new_o, c_new_n = _obj(0x830, 'components::ItemWheel', vis=True)
        graph4 = _FakeGraph(
            objects={0x100: root_o, 0x200: cnt_o, 0x800: w_old_o, 0x810: c_old_o, 0x820: w_new_o, 0x830: c_new_o},
            children={0x200: [w_old_n, w_new_n], 0x800: [c_old_n], 0x820: [c_new_n]},
            refs={(root_o['as3'], 'container'): cnt_o},
        )
        cache4 = UISessionCache()
        with _ExitStackHelper(_wheel_patches(graph4)):
            # Seed cache with AccessWheel at 0x800 and ItemWheel at 0x820.
            self.assertEqual(_find_active_humanoid_wheel(graph4, root_o, cache4)[0], 'access_wheel')
            # Mutate cached AccessWheel slot class to a non-wheel class while ItemWheel stays visible.
            c_old_o['class_name'] = 'components::Banner'
            found4 = _find_active_humanoid_wheel(graph4, root_o, cache4)
            self.assertIsNotNone(found4)
            assert found4 is not None
            self.assertEqual(found4[0], 'item_wheel')
            self.assertIs(found4[1], c_new_o)
            self.assertNotIn('access_wheel', cache4.humanoid_wheel_parts[0x100]['parts'])

    def test_access_wheel_regions_and_disabled_states_ko_en(self) -> None:
        for lang, center_exp, left_sec, right_sec in (
            ('ko', 'Insight Hub, 중앙', '왼쪽 메뉴', '오른쪽 메뉴'),
            ('en', 'Insight Hub, Center', 'Left menu', 'Right menu'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                graph, root_o, aw_o, _iw, _other = self._build_hud_with_wheel(
                    access_wrap_vis=True, access_vis=True,
                )
                sel_o, sel_n = _obj(0x600, 'flash.text::TextField', vis=True, kind='text')
                dis_o, dis_n = _obj(0x610, 'flash.text::TextField', vis=True, kind='text')
                cen_o, _cen_n = _obj(0x620, 'components::CentralFocusElement', vis=True)
                top_o, _top_n = _obj(0x630, 'components::AccessWheelButton', vis=True)
                bot_o, _bot_n = _obj(0x640, 'components::AccessWheelButton', vis=True)
                left_o, _left_n = _obj(0x650, 'components::CarouselMenu', vis=True)
                right_o, _right_n = _obj(0x660, 'components::CarouselMenu', vis=True)
                ca_o, _ca_n = _obj(0x670, 'MovieClip', vis=True)
                fi_o, _fi_n = _obj(0x680, 'MovieClip', vis=False)
                graph.objects.update({
                    0x600: sel_o, 0x610: dis_o, 0x620: cen_o, 0x630: top_o,
                    0x640: bot_o, 0x650: left_o, 0x660: right_o, 0x670: ca_o, 0x680: fi_o,
                })
                graph.refs.update({
                    (aw_o['as3'], 'selectionTitle'): sel_o,
                    (aw_o['as3'], 'selectionDisabledText'): dis_o,
                    (aw_o['as3'], '_centralFocus'): cen_o,
                    (aw_o['as3'], '_topButton'): top_o,
                    (aw_o['as3'], '_bottomButton'): bot_o,
                    (aw_o['as3'], '_leftCarouselMenu'): left_o,
                    (aw_o['as3'], '_rightCarouselMenu'): right_o,
                    (aw_o['as3'], 'centralAnimation'): ca_o,
                    (aw_o['as3'], 'focusIndicator'): fi_o,
                })

                with _ExitStackHelper(_wheel_patches(graph)):
                    # Center
                    graph.fields[(cen_o['as3'], '_isFocused')] = True
                    h_center = extract_humanoid_wheel_focus(graph, root_o, UISessionCache())
                    assert h_center is not None
                    s_center = _to_snap(h_center)
                    self.assertEqual(format_ui_focus(s_center), center_exp)

                    # Top button (Comms)
                    graph.fields[(cen_o['as3'], '_isFocused')] = False
                    graph.fields[(top_o['as3'], '_isFocused')] = True
                    graph.fields[(top_o['as3'], '_selectable')] = True
                    graph.menu._texts[sel_n['address']] = 'Comms'
                    h_top = extract_humanoid_wheel_focus(graph, root_o, UISessionCache())
                    assert h_top is not None
                    s_top = _to_snap(h_top)
                    self.assertEqual(s_top.texts, ('Comms',))
                    self.assertTrue(s_top.enabled)

                    # Bottom button disabled (selectionTitle cleared by AS3)
                    graph.fields[(top_o['as3'], '_isFocused')] = False
                    graph.fields[(bot_o['as3'], '_isFocused')] = True
                    graph.fields[(bot_o['as3'], '_selectable')] = False
                    graph.strings[(bot_o['as3'], '_label')] = 'Backpack'
                    graph.menu._texts[sel_n['address']] = ''
                    graph.menu._texts[dis_n['address']] = 'Inventory unavailable here'
                    h_bot = extract_humanoid_wheel_focus(graph, root_o, UISessionCache())
                    assert h_bot is not None
                    s_bot = _to_snap(h_bot)
                    self.assertEqual(s_bot.texts, ('Backpack',))
                    self.assertEqual(s_bot.description, 'Inventory unavailable here')
                    self.assertFalse(s_bot.enabled)

                    # Left carousel (inverted _focusedIndex must NOT be exposed as focused_index)
                    graph.fields[(bot_o['as3'], '_isFocused')] = False
                    graph.fields[(left_o['as3'], '_isFocused')] = True
                    graph.fields[(left_o['as3'], '_focusedIndex')] = 3
                    graph.menu._texts[sel_n['address']] = 'Contacts'
                    graph.menu._texts[dis_n['address']] = ''
                    h_left = extract_humanoid_wheel_focus(graph, root_o, UISessionCache())
                    assert h_left is not None
                    s_left = _to_snap(h_left)
                    self.assertEqual(s_left.section_label, left_sec)
                    self.assertIsNone(s_left.focused_index)
                    self.assertIn(left_sec, format_ui_focus(s_left, prev_obs=s_bot))
                    self.assertIn('Contacts', format_ui_focus(s_left, prev_obs=s_bot))

                    # Right carousel disabled item with _panelName fallback
                    graph.fields[(left_o['as3'], '_isFocused')] = False
                    graph.fields[(right_o['as3'], '_isFocused')] = True
                    graph.fields[(right_o['as3'], '_focusedIndex')] = 2
                    graph.strings[(aw_o['as3'], '_panelName')] = 'Recall Ship'
                    graph.menu._texts[sel_n['address']] = ''
                    graph.menu._texts[dis_n['address']] = 'Not in concourse'
                    h_right = extract_humanoid_wheel_focus(graph, root_o, UISessionCache())
                    assert h_right is not None
                    s_right = _to_snap(h_right)
                    self.assertEqual(s_right.section_label, right_sec)
                    self.assertEqual(s_right.texts, ('Recall Ship',))
                    self.assertEqual(s_right.description, 'Not in concourse')
                    self.assertFalse(s_right.enabled)
                    self.assertIsNone(s_right.focused_index)

    def test_item_and_emote_wheel_slots_quantities_hidden_leak_and_empty_ko_en(self) -> None:
        for lang, center_exp, empty_exp, pos3_exp, pos6_exp in (
            ('ko', 'Emote Wheel, 중앙', '빈 슬롯', '8개 중 3', '8개 중 6'),
            ('en', 'Emote Wheel, Center', 'Empty slot', '3 of 8', '6 of 8'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                graph, root_o, _aw, iw_o, _other = self._build_hud_with_wheel(
                    item_wrap_vis=True, item_vis=True,
                )
                blue_o, _ = _obj(0x700, 'MovieClip', vis=False)
                orange_o, _ = _obj(0x708, 'MovieClip', vis=True)
                det_o, _ = _obj(0x710, 'components::ItemWheelDetails', vis=True)
                name_o, name_n = _obj(0x720, 'TextField', vis=True, kind='text')
                qty_o, qty_n = _obj(0x728, 'TextField', vis=True, kind='text')
                qmax_o, qmax_n = _obj(0x730, 'TextField', vis=True, kind='text')
                act_o, act_n = _obj(0x738, 'TextField', vis=True, kind='text')
                tip_o, tip_n = _obj(0x740, 'TextField', vis=True, kind='text')
                dl0_o, _ = _obj(0x750, 'ItemWheelDetailsProperty', vis=True)
                dl0_d, dl0_dn = _obj(0x754, 'TextField', vis=True, kind='text')
                dl0_v, dl0_vn = _obj(0x758, 'TextField', vis=True, kind='text')
                slot2_o, _ = _obj(0x760, 'components::ItemWheelSlot', vis=True)
                slot5_o, _ = _obj(0x768, 'components::ItemWheelSlot', vis=True)

                for obj in (blue_o, orange_o, det_o, name_o, qty_o, qmax_o, act_o, tip_o, dl0_o, dl0_d, dl0_v, slot2_o, slot5_o):
                    graph.objects[obj['display']] = obj
                graph.refs.update({
                    (iw_o['as3'], 'blueAnim'): blue_o,
                    (iw_o['as3'], 'orangeAnim'): orange_o,
                    (iw_o['as3'], 'selectedItemDetails'): det_o,
                    (iw_o['as3'], 'itemSlot2'): slot2_o,
                    (iw_o['as3'], 'itemSlot5'): slot5_o,
                    (det_o['as3'], 'itemNameTF'): name_o,
                    (det_o['as3'], 'itemQuantityTF'): qty_o,
                    (det_o['as3'], 'itemQuantityMaxTF'): qmax_o,
                    (det_o['as3'], 'itemActionLabel'): act_o,
                    (det_o['as3'], 'tooltipLabel'): tip_o,
                    (det_o['as3'], 'itemDetailLine0'): dl0_o,
                    (dl0_o['as3'], 'descriptionTF'): dl0_d,
                    (dl0_o['as3'], 'valueTF'): dl0_v,
                })
                graph.menu._texts.update({
                    name_n['address']: 'Emote Wheel',
                    tip_n['address']: 'Choose an emote',
                    qty_n['address']: '2',
                    qmax_n['address']: '/4',
                    act_n['address']: 'Use',
                    dl0_dn['address']: 'Restore',
                    dl0_vn['address']: '100%',
                })

                with _ExitStackHelper(_wheel_patches(graph)):
                    # Emote wheel center
                    graph.fields[(iw_o['as3'], '_currentSelectedItemIndex')] = -1
                    h_cen = extract_humanoid_wheel_focus(graph, root_o, UISessionCache())
                    assert h_cen is not None
                    self.assertEqual(h_cen['screen_label'], 'Emote Wheel')
                    self.assertEqual(format_ui_focus(_to_snap(h_cen)), center_exp + ', ' + ('설명: Choose an emote' if lang == 'ko' else 'Description: Choose an emote'))

                    # Switch to Item Wheel, populated slot 2
                    blue_o['own_visible'] = True
                    blue_o['_node']['own_visible'] = True
                    orange_o['own_visible'] = False
                    orange_o['_node']['own_visible'] = False
                    graph.fields[(iw_o['as3'], '_currentSelectedItemIndex')] = 2
                    graph.fields[(slot2_o['as3'], '_isItemSelectable')] = True
                    graph.menu._texts[name_n['address']] = 'Medkit'
                    graph.menu._texts[tip_n['address']] = 'Heals commander'
                    h_s2 = extract_humanoid_wheel_focus(graph, root_o, UISessionCache())
                    assert h_s2 is not None
                    self.assertEqual(h_s2['screen_label'], 'Item Wheel')
                    self.assertEqual(h_s2['texts'], ('Medkit', '2/4', 'Use'))
                    self.assertIn('Restore: 100%', h_s2['description'] or '')
                    self.assertIn(pos3_exp, format_ui_focus(_to_snap(h_s2)))

                    # Hidden quantityTF with stale text '9' must NOT leak
                    qty_o['own_visible'] = False
                    qty_o['_node']['own_visible'] = False
                    qmax_o['own_visible'] = False
                    qmax_o['_node']['own_visible'] = False
                    graph.menu._texts[qty_n['address']] = '9'
                    graph.fields[(slot2_o['as3'], '_isItemSelectable')] = False
                    h_noleak = extract_humanoid_wheel_focus(graph, root_o, UISessionCache())
                    assert h_noleak is not None
                    self.assertNotIn('9', h_noleak['texts'])
                    self.assertFalse(h_noleak['enabled'])

                    # Empty slot 5 (selectedItemDetails hidden)
                    det_o['own_visible'] = False
                    det_o['_node']['own_visible'] = False
                    graph.fields[(iw_o['as3'], '_currentSelectedItemIndex')] = 5
                    h_empty = extract_humanoid_wheel_focus(graph, root_o, UISessionCache())
                    assert h_empty is not None
                    self.assertEqual(h_empty['texts'], (empty_exp,))
                    self.assertIn(pos6_exp, format_ui_focus(_to_snap(h_empty)))


class HumanoidWheelRootSelectTests(unittest.TestCase):
    def _run_select(self, res_info, *, gui_focus=None, wheel_hits=None, batched=False):
        wheel_hits = wheel_hits or {}

        class _IO:
            def __init__(self):
                self.phase = 'discovery'
                self.read = None
                self.module_read = None
                self.session = type('S', (), {'supports_read_batch': batched, 'build_id': 'synthetic'})()
                self._pre_extracted_focus_hit = None
                self._button_group_meta = {0x5000: {'manager': 0x5000, 'manager_slot': 0x5010, 'first': 0, 'last': 0, 'stored_target_count': 0, 'list_nodes': ()}}

            def read_many(self, keys):
                return [b'' for _ in keys]

        io = _IO()
        cache = UISessionCache(0x140000000)

        class _FakeDP:
            def __init__(self, _io, _base):
                self.nodes = {}

            def from_display(self, addr, slot):
                res = addr - 0x100
                cls, is_open, is_closing, vis = res_info[res]
                self.nodes[addr] = {'address': addr, 'own_visible': vis, 'bridge_index': 0}
                return {
                    'as3': res + 0x200,
                    'display': addr,
                    'owner_slot': slot,
                    'own_visible': vis,
                    'traits': res + 0x300,
                    'instance_vtable_rva': 1,
                    'class_name': cls,
                    'is_open': is_open,
                    'is_closing': is_closing,
                }

        def _fake_fields(_g, item, specs, _c):
            return {'isOpen': item['is_open'], 'isClosing': item['is_closing']}

        def _fake_wheel(_g, item, _c):
            return wheel_hits.get(item['class_name'])

        with patch('native.hubs.scaleform.root_select.read_ui_scheduler_components', return_value={
            'components': [{'manager': '0x5000', 'manager_owner_slot': '0x5010', 'component': '0x5100'}],
            'groups': [{'row_address': '0x5200'}],
            'group_count': 1,
            'records': [],
        }), patch('native.hubs.scaleform.root_select._read_registered_resources_fast', return_value={
            'manager': '0x5000',
            'settled': True,
            'resources': [
                {'resource': hex(r), 'node': hex(0x6000 + i * 0x20), 'target_mask_set': True}
                for i, r in enumerate(res_info)
            ],
        }), patch('native.hubs.scaleform.root_select._read_resource_chain_fast', side_effect=lambda _io, _b, r, slot, mgr: {
            'resource': hex(r), 'resource_owner_slot': hex(slot), 'manager': hex(mgr),
            'holder': hex(r + 0x50), 'movie': hex(r + 0x60), 'script_root': hex(r + 0x70),
            'stage': hex(r + 0x80), 'root': hex(r + 0x100), 'root_owner_slot': hex(r + 0x110),
        }), patch('native.hubs.scaleform.root_select._cached_class_name', side_effect=lambda _g, item, _c: item['class_name']), \
            patch('native.hubs.scaleform.root_select._read_fields_fast', side_effect=_fake_fields), \
            patch('native.hubs.scaleform.root_select._resolve_slot_offset', return_value=0x40), \
            patch('native.hubs.scaleform.root_select._validate_cached_resource_holders'), \
            patch('native.hubs.scaleform.root_select.extract_humanoid_wheel_focus', side_effect=_fake_wheel), \
            patch('native.hubs.scaleform.root_select.DiscoveryPacket', _FakeDP):
            chosen = _select_active_root(io, 0x140000000, gui_focus=gui_focus, cache=cache)
        return chosen, io, cache

    def test_gui_focus_gating_priority_and_no_pre_extracted_leak(self) -> None:
        self.assertIn('HumanoidHUDApp', ROOT_PRIORITY)
        self.assertEqual(ROOT_PRIORITY['HumanoidHUDApp'], (4, 'humanoid_hud_overlay', 'Insight Hub'))
        self.assertNotIn('HumanoidHUDApp', NON_UI_HUD_APPS)

        wheel_hit = {
            'screen_label': 'Insight Hub', 'section_name': None, 'section_label': None,
            'popup_label': None, 'control_name': 'access_wheel_center',
            'control_class': 'components::CentralFocusElement', 'texts': ('Center',),
            'description': None, 'focused_index': None, 'list_count': None,
            'enabled': True, 'toggled': None, 'expanded': None,
            'is_text_input': False, 'input_value': None,
        }

        # Selected when gui_focus in (None, 0) and wheel open; never cached in active_root_fast.
        for gf in (None, 0):
            chosen, io, cache = self._run_select(
                {0x1000: ('HumanoidHUDApp', None, False, True)},
                gui_focus=gf,
                wheel_hits={'HumanoidHUDApp': wheel_hit},
                batched=True,
            )
            self.assertIsNotNone(chosen)
            self.assertEqual(chosen[1], 'HumanoidHUDApp')
            self.assertEqual(io._pre_extracted_focus_hit, wheel_hit)
            self.assertIsNone(cache.active_root_fast)

        # Ignored in cockpit/station/map/FSS/SAA/codex gui_focus values.
        for gf in (1, 2, 5, 6, 9, 10, 11):
            chosen, io, _cache = self._run_select(
                {0x1000: ('HumanoidHUDApp', True, False, True)},
                gui_focus=gf,
                wheel_hits={'HumanoidHUDApp': wheel_hit},
            )
            self.assertIsNone(chosen)
            self.assertIsNone(io._pre_extracted_focus_hit)

        # Higher-priority DialogBoxApp / HumanoidBoardingPanelApp / HumanoidAccessApp wins
        # without leaking HumanoidHUDApp's pre-extracted wheel hit.
        for winner_cls in ('DialogBoxApp', 'HumanoidBoardingPanelApp', 'HumanoidAccessApp'):
            chosen, io, _cache = self._run_select(
                {
                    0x1000: ('HumanoidHUDApp', True, False, True),
                    0x2000: (winner_cls, True, False, True),
                },
                gui_focus=None,
                wheel_hits={'HumanoidHUDApp': wheel_hit},
            )
            self.assertIsNotNone(chosen)
            self.assertEqual(chosen[1], winner_cls)
            self.assertIsNone(io._pre_extracted_focus_hit)

    def test_focus_once_skips_focus_manager_and_tree_walk_for_humanoid_hud_app(self) -> None:
        class _FakeSession:
            module_base = 0x140000000
            build_id = 'test-build'
            game = {'id': 'g'}
            supports_fast_packet = False

            def begin(self, *_a, **_kw):
                return None

        root = {'as3': 0x1200, 'display': 0x1100, 'owner_slot': 0x1110, 'own_visible': True}
        graph = type('G', (), {'nodes': {0x1100: {'address': 0x1100, 'own_visible': True}}})()
        chosen = (4, 'HumanoidHUDApp', 'humanoid_hud_overlay', 'Insight Hub', graph, {'root': '0x1100'}, root)
        fm_called = [False]
        walk_called = [False]

        with patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen), \
             patch('native.hubs.scaleform.focus.extract_humanoid_wheel_focus', return_value=None), \
             patch('native.hubs.scaleform.focus._read_focus_via_focus_manager', side_effect=lambda *_a, **_k: fm_called.__setitem__(0, True)), \
             patch('native.hubs.scaleform.focus._walk_focus_tree', side_effect=lambda *_a, **_k: walk_called.__setitem__(0, True)), \
             patch('native.hubs.scaleform.focus._finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 1}):
            snap, raced = _read_active_ui_focus_once(
                _FakeSession(), game={'id': 'g'}, gui_focus=None, cache=UISessionCache(),
                limits=Limits(max_requests=100, max_seconds=1.0), should_abort=None,
            )
        self.assertFalse(raced)
        self.assertIsNone(snap)
        self.assertFalse(fm_called[0])
        self.assertFalse(walk_called[0])


if __name__ == '__main__':
    unittest.main()
