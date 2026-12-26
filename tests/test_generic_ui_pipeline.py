"""Offline regression tests for the generic Scaleform UI pipeline (multi-app
root selection, fast-cache safety, DOM pre-filtering & adaptive structured text
fallback, FocusManager generic focus slots / fail-closed fallback, UIProvider
GuiFocus matching, and generic_ui entry hydration settle) in KO and EN.
"""
from __future__ import annotations

from pathlib import Path
import struct
import threading
import time
import unittest
from unittest.mock import Mock, patch

from elite_access.i18n import use_language
from elite_access.menu_acquisition import HostContextProof
from elite_access.product_provider import ProductContext, ProviderStopProof
from elite_access.ui import UIProvider
from elite_access.ui.transitions import TransitionsMixin
from native.current_menu_probe import BUILD_ID
from native.scaleform.dom import _collect_named_texts
from native.scaleform.focus import read_active_ui_focus
from native.scaleform.focus_extract import _extract_focused_node_hit
from native.scaleform.focus_format import format_ui_focus
from native.scaleform.focus_manager import _read_focus_via_focus_manager
from native.scaleform.focus_walk import _walk_focus_tree
from native.scaleform.models import UIFocusSnapshot, UISessionCache
from native.scaleform.root_select import _select_active_root

_CONTEXT = ProductContext('a' * 64, 'generic-ui-test', 1, 25, 123456, 'C:/synthetic/Game.exe')
_CLOSED = ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='closed')


class _FakeMenu:
    def __init__(self, children_map: dict[int, list[dict]], texts_map: dict[int, str]):
        self._children = children_map
        self._texts = texts_map

    def children(self, node: dict):
        return self._children.get(node['address'], ())

    def text(self, node: dict):
        return self._texts[node['address']]


class _FakeGraph:
    def __init__(
        self,
        nodes: dict[int, dict],
        as3_map: dict[int, dict],
        children_map: dict[int, list[dict]],
        texts_map: dict[int, str],
        refs_map: dict | None = None,
        io=None,
    ):
        self.nodes = nodes
        self._as3 = as3_map
        self._as3_by_ptr = {obj['as3']: obj for obj in as3_map.values()}
        self._refs = refs_map or {}
        self.menu = _FakeMenu(children_map, texts_map)
        self.io = io
        self.base = 0x140000000

    def from_display(self, addr: int, slot: int):
        if addr not in self._as3:
            raise ValueError('no_as3')
        return self._as3[addr]

    def instance(self, ptr: int, slot: int):
        if ptr not in self._as3_by_ptr:
            raise ValueError('no_inst')
        return self._as3_by_ptr[ptr]

    def class_name(self, obj: dict):
        return obj['class']

    def value(self, obj: dict, name: str, kind: str):
        if name not in obj.get('values', {}):
            raise ValueError('missing')
        return obj['values'][name]

    def reference(self, obj: dict, name: str, *, text: bool = False):
        ref = self._refs.get((obj['as3'], name))
        if ref is None:
            raise ValueError('missing_ref')
        return ref


def _n(
    addr: int,
    name: str | None = None,
    *,
    kind: str = 'container',
    visible: bool = True,
    parent: int = 0,
) -> dict:
    return {
        'address': addr,
        'owner_slot': addr,
        'name': name,
        'kind': kind,
        'own_visible': visible,
        'parent': parent,
        'bridge_index': 1,
    }


def _o(addr: int, cls: str, *, values: dict | None = None, visible: bool = True) -> dict:
    return {
        'as3': addr + 0x10000,
        'traits': addr + 0x20000,
        'owner_slot': addr,
        'display': addr,
        'instance_vtable_rva': 0x04ec3fe0,
        'class': cls,
        'own_visible': visible,
        'values': dict(values or {}),
    }


class _StubSession:
    def __init__(self, *, supports_read_batch: bool = False):
        self.game = {'pid': 1, 'creation': 1, 'path': 'C:/synthetic/Game.exe'}
        self.build_id = BUILD_ID
        self.module_base = 0x140000000
        self.supports_fast_packet = False
        self.supports_read_batch = supports_read_batch
        self.packet_id = None
        self.connection_failed = False
        self.closed = False

    def begin(self, max_requests, max_ms, fast=False):
        self.packet_id = 1

    def end_retry(self):
        self.packet_id = None
        return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 3}

    def discard(self):
        self.packet_id = None


def _make_focused_app_graph(res_addr: int, app_cls: str, item_cls: str, label_text: str) -> _FakeGraph:
    root = res_addr + 0x200
    btn = root + 1
    txt = root + 2
    nodes = {
        root: _n(root, 'root'),
        btn: _n(btn, 'slot0', parent=root),
        txt: _n(txt, 'titleText', kind='text', parent=btn),
    }
    objs = {
        root: _o(root, app_cls, values={'isOpen': True, 'isClosing': False, '_isChildFocused': True}),
        btn: _o(btn, item_cls, values={'_isFocused': True, '_enabled': True}),
    }
    return _FakeGraph(nodes, objs, {root: [nodes[btn]], btn: [nodes[txt]]}, {txt: label_text})


def _make_unfocused_app_graph(res_addr: int, app_cls: str, *, is_open: bool = True) -> _FakeGraph:
    root = res_addr + 0x200
    nodes = {root: _n(root, 'root')}
    objs = {root: _o(root, app_cls, values={'isOpen': is_open, 'isClosing': False})}
    return _FakeGraph(nodes, objs, {}, {})


def _run_select_with_specs(
    io,
    rows: list[dict],
    res_specs: dict[int, dict],
    *,
    gui_focus: int | None,
    cache: UISessionCache | None = None,
    with_fast_registry: bool = False,
):
    registry: dict = {'components': [{'manager': '0x1000', 'component': '0x2000', 'manager_owner_slot': '0x3000'}]}
    if with_fast_registry:
        registry['group_count'] = 1
        registry['groups'] = [{'row_address': '0x4000'}]
        registry['records'] = [{
            'record': '0x4100',
            'record_owner_slot': '0x4108',
            'vectors': {
                'pending': {'capacity': 4, 'count': 0, 'address': '0x4200'},
                'dispatch': {'capacity': 4, 'count': 0, 'address': '0x4300'},
            },
        }]
    group = {'manager': '0x1000', 'settled': True, 'resources': rows}

    def _fake_chain(_io, _base, res, res_slot, mgr):
        return {
            'resource': hex(res),
            'resource_owner_slot': hex(res_slot),
            'manager': hex(mgr),
            'holder': hex(res + 0x100),
            'movie': hex(res + 0x120),
            'script_root': hex(res + 0x140),
            'stage': hex(res + 0x160),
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
            self.io = _io
            self.base = _base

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
            if (obj['as3'], name) not in self._refs:
                raise ValueError('missing')
            return self._refs[(obj['as3'], name)]

    def _fake_read_registered(_io, _base, _comp):
        if with_fast_registry:
            _io._button_group_meta = {0x1000: {'manager': 0x1000}}
        return group

    with patch('native.scaleform.root_select.read_ui_scheduler_components', return_value=registry), \
         patch('native.scaleform.root_select._read_registered_resources_fast', side_effect=_fake_read_registered), \
         patch('native.scaleform.root_select._read_resource_chain_fast', side_effect=_fake_chain), \
         patch('native.scaleform.root_select.DiscoveryPacket', _GraphShim):
        return _select_active_root(io, 0x140000000, gui_focus=gui_focus, cache=cache)


class GenericMultiAppRootSelectionTests(unittest.TestCase):
    def test_gui_focus_5_unfocused_backdrop_falls_through_and_reuses_pre_extracted_hit_ko_and_en(self):
        res_backdrop = 0x10000
        res_generic = 0x20000
        backdrop_graph = _make_unfocused_app_graph(res_backdrop, 'Elite4CockpitServicesPanelApp', is_open=True)
        generic_graph = _make_focused_app_graph(
            res_generic, 'StarportRosterLoungeApp', 'components::RosterSlotRenderer', 'Active Slot',
        )
        rows = [
            {'resource': hex(res_backdrop), 'node': hex(0x50100), 'target_mask_set': True},
            {'resource': hex(res_generic), 'node': hex(0x50200), 'target_mask_set': True},
        ]
        res_specs = {
            res_backdrop: {'cls': 'Elite4CockpitServicesPanelApp', 'open': True, 'graph': backdrop_graph},
            res_generic: {'cls': 'StarportRosterLoungeApp', 'open': True, 'graph': generic_graph},
        }
        io = Mock()
        io.phase = None

        chosen = _run_select_with_specs(io, rows, res_specs, gui_focus=5)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen[1], 'StarportRosterLoungeApp')
        self.assertEqual(chosen[2], 'generic_ui')
        self.assertEqual(chosen[3], 'Starport Roster Lounge')
        self.assertIsInstance(io._pre_extracted_focus_hit, dict)
        self.assertEqual(io._pre_extracted_focus_hit['texts'], ('Active Slot',))

        # Full read_active_ui_focus reuses io._pre_extracted_focus_hit without a duplicate walk
        # and preserves gui_focus=5 on the snapshot.
        session = _StubSession()
        for lang, expected in (
            ('ko', 'Starport Roster Lounge, Active Slot'),
            ('en', 'Starport Roster Lounge, Active Slot'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                def _fake_select(read_io, _base, *, gui_focus, cache):
                    read_io._pre_extracted_focus_hit = dict(io._pre_extracted_focus_hit)
                    read_io._active_root_fast_hit = False
                    return chosen

                with patch('native.scaleform.focus._select_active_root', side_effect=_fake_select), \
                     patch('native.scaleform.focus._read_focus_via_focus_manager') as fm_spy, \
                     patch('native.scaleform.focus._walk_focus_tree') as walk_spy:
                    snap = read_active_ui_focus(session, game=session.game, gui_focus=5, cache=UISessionCache())
                self.assertIsNotNone(snap)
                self.assertEqual(snap.screen_kind, 'generic_ui')
                self.assertEqual(snap.root_class, 'StarportRosterLoungeApp')
                self.assertEqual(snap.gui_focus, 5)
                self.assertEqual(snap.texts, ('Active Slot',))
                self.assertEqual(format_ui_focus(snap), expected)
                fm_spy.assert_not_called()
                walk_spy.assert_not_called()

    def test_modal_dialog_and_main_menu_always_preempt_generic_ui(self):
        res_modal = 0x10000
        res_generic = 0x20000
        generic_graph = _make_focused_app_graph(
            res_generic, 'StarportRosterLoungeApp', 'core.components::Button', 'Hire',
        )
        rows = [
            {'resource': hex(res_generic), 'node': hex(0x50100), 'target_mask_set': True},
            {'resource': hex(res_modal), 'node': hex(0x50200), 'target_mask_set': True},
        ]

        # 1. DialogBoxApp (prio=0) unconditionally preempts generic_ui without probing.
        io_dlg = Mock()
        io_dlg.phase = None
        chosen_dlg = _run_select_with_specs(
            io_dlg, rows,
            {
                res_generic: {'cls': 'StarportRosterLoungeApp', 'open': True, 'graph': generic_graph},
                res_modal: {'cls': 'DialogBoxApp', 'open': True},
            },
            gui_focus=5,
        )
        self.assertIsNotNone(chosen_dlg)
        self.assertEqual(chosen_dlg[1], 'DialogBoxApp')
        self.assertIsNone(io_dlg._pre_extracted_focus_hit)

        # 2. Unfocused MainMenuApp (prio=1) behind a focused unregistered frontend overlay yields to the overlay.
        mm_unfocused = _make_unfocused_app_graph(res_modal, 'MainMenuApp', is_open=True)
        io_yield = Mock()
        io_yield.phase = None
        chosen_yield = _run_select_with_specs(
            io_yield, rows,
            {
                res_generic: {'cls': 'StarportRosterLoungeApp', 'open': True, 'graph': generic_graph},
                res_modal: {'cls': 'MainMenuApp', 'open': True, 'graph': mm_unfocused},
            },
            gui_focus=None,
        )
        self.assertIsNotNone(chosen_yield)
        self.assertEqual(chosen_yield[1], 'StarportRosterLoungeApp')
        self.assertEqual(io_yield._pre_extracted_focus_hit['texts'], ('Hire',))

        # 3. Focused MainMenuApp (prio=1) wins over a focused unregistered overlay and reuses the probed hit.
        mm_focused = _make_focused_app_graph(
            res_modal, 'MainMenuApp', 'core.components::Button', 'Continue',
        )
        io_mm = Mock()
        io_mm.phase = None
        chosen_mm = _run_select_with_specs(
            io_mm, rows,
            {
                res_generic: {'cls': 'StarportRosterLoungeApp', 'open': True, 'graph': generic_graph},
                res_modal: {'cls': 'MainMenuApp', 'open': True, 'graph': mm_focused},
            },
            gui_focus=None,
        )
        self.assertIsNotNone(chosen_mm)
        self.assertEqual(chosen_mm[1], 'MainMenuApp')
        self.assertEqual(io_mm._pre_extracted_focus_hit['texts'], ('Continue',))

        # 4. Both MainMenuApp and unregistered root unfocused -> keeps registered MainMenuApp.
        passive_graph = _make_unfocused_app_graph(res_generic, 'StarportRosterLoungeApp', is_open=True)
        io_fb = Mock()
        io_fb.phase = None
        chosen_fb = _run_select_with_specs(
            io_fb, rows,
            {
                res_generic: {'cls': 'StarportRosterLoungeApp', 'open': True, 'graph': passive_graph},
                res_modal: {'cls': 'MainMenuApp', 'open': True, 'graph': mm_unfocused},
            },
            gui_focus=None,
        )
        self.assertIsNotNone(chosen_fb)
        self.assertEqual(chosen_fb[1], 'MainMenuApp')
        self.assertIsNone(io_fb._pre_extracted_focus_hit)

    def test_active_root_fast_main_menu_monitors_closed_unregistered_apps(self):
        res_mm = 0x10000
        res_generic = 0x20000
        res_hud = 0x30000
        cache = UISessionCache()
        mm_open = _make_focused_app_graph(res_mm, 'MainMenuApp', 'core.components::Button', 'Continue')
        generic_closed = _make_unfocused_app_graph(res_generic, 'FrontendNoticeOverlayApp', is_open=False)
        hud_closed = _make_unfocused_app_graph(res_hud, 'LoadingScreenHintsApp', is_open=False)
        io = Mock()
        io.phase = None
        io.session = _StubSession(supports_read_batch=True)
        io.read_many = Mock(return_value=[])
        io._button_group_meta = {0x1000: {'manager': 0x1000}}
        rows = [
            {'resource': hex(res_mm), 'node': hex(0x50100), 'target_mask_set': True},
            {'resource': hex(res_generic), 'node': hex(0x50200), 'target_mask_set': True},
            {'resource': hex(res_hud), 'node': hex(0x50300), 'target_mask_set': True},
        ]
        specs = {
            res_mm: {'cls': 'MainMenuApp', 'open': True, 'graph': mm_open},
            res_generic: {'cls': 'FrontendNoticeOverlayApp', 'open': False, 'graph': generic_closed},
            res_hud: {'cls': 'LoadingScreenHintsApp', 'open': False, 'graph': hud_closed},
        }
        with patch('native.scaleform.root_select._resolve_slot_offset', return_value=0x60):
            chosen = _run_select_with_specs(
                io, rows, specs, gui_focus=None, cache=cache, with_fast_registry=True,
            )
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen[1], 'MainMenuApp')
        self.assertIsNotNone(cache.active_root_fast)
        monitored = [hc['resource'] for hc in cache.active_root_fast['higher_prio_checks']]
        self.assertIn(res_generic, monitored)
        self.assertNotIn(res_hud, monitored)

    def test_cockpit_and_map_isolation_plus_passive_generic_fail_closed(self):
        res_backdrop = 0x10000
        res_passive = 0x20000
        res_focused = 0x30000
        backdrop_graph = _make_unfocused_app_graph(res_backdrop, 'Elite4CockpitServicesPanelApp', is_open=True)
        passive_graph = _make_unfocused_app_graph(res_passive, 'PassiveAmbientWidgetApp', is_open=True)
        focused_graph = _make_focused_app_graph(
            res_focused, 'StarportRosterLoungeApp', 'core.components::Button', 'Hire',
        )

        # Focused unregistered app MUST NEVER trigger under cockpit panels (1..4), maps (6..8), or codex (11).
        for gf in (1, 2, 3, 4, 6, 7, 8, 11):
            with self.subTest(gui_focus=gf):
                io = Mock()
                io.phase = None
                chosen = _run_select_with_specs(
                    io,
                    [{'resource': hex(res_focused), 'node': hex(0x50300), 'target_mask_set': True}],
                    {res_focused: {'cls': 'StarportRosterLoungeApp', 'open': True, 'graph': focused_graph}},
                    gui_focus=gf,
                )
                self.assertIsNone(chosen)

        # Passive unfocused unregistered app alone at gui_focus=5 -> fail-closed None.
        io = Mock()
        io.phase = None
        chosen_passive = _run_select_with_specs(
            io,
            [{'resource': hex(res_passive), 'node': hex(0x50200), 'target_mask_set': True}],
            {res_passive: {'cls': 'PassiveAmbientWidgetApp', 'open': True, 'graph': passive_graph}},
            gui_focus=5,
        )
        self.assertIsNone(chosen_passive)

        # Passive unfocused unregistered app alongside unfocused registered backdrop -> keeps registered root.
        io2 = Mock()
        io2.phase = None
        chosen_reg = _run_select_with_specs(
            io2,
            [
                {'resource': hex(res_backdrop), 'node': hex(0x50100), 'target_mask_set': True},
                {'resource': hex(res_passive), 'node': hex(0x50200), 'target_mask_set': True},
            ],
            {
                res_backdrop: {'cls': 'Elite4CockpitServicesPanelApp', 'open': True, 'graph': backdrop_graph},
                res_passive: {'cls': 'PassiveAmbientWidgetApp', 'open': True, 'graph': passive_graph},
            },
            gui_focus=5,
        )
        self.assertIsNotNone(chosen_reg)
        self.assertEqual(chosen_reg[1], 'Elite4CockpitServicesPanelApp')

    def test_active_root_fast_caches_generic_ui_monitors_closed_generic_and_invalidates_on_miss(self):
        res_backdrop = 0x10000
        res_station = 0x20000
        res_generic = 0x30000
        res_hud = 0x40000
        backdrop_graph = _make_unfocused_app_graph(res_backdrop, 'Elite4CockpitServicesPanelApp', is_open=True)
        station_closed = _make_unfocused_app_graph(res_station, 'StationMenu2App', is_open=False)
        generic_open = _make_focused_app_graph(
            res_generic, 'StarportRosterLoungeApp', 'core.components::Button', 'Slot 1',
        )

        # 1. Generic app active at gui_focus=5 -> caches in active_root_fast;
        #    open station_menu backdrop is exempted; closed StationMenu2App IS monitored.
        cache = UISessionCache()
        io = Mock()
        io.phase = None
        io.session = _StubSession(supports_read_batch=True)
        io.read_many = Mock(return_value=[])
        io._button_group_meta = {0x1000: {'manager': 0x1000}}
        rows = [
            {'resource': hex(res_backdrop), 'node': hex(0x50100), 'target_mask_set': True},
            {'resource': hex(res_station), 'node': hex(0x50200), 'target_mask_set': True},
            {'resource': hex(res_generic), 'node': hex(0x50300), 'target_mask_set': True},
        ]
        specs = {
            res_backdrop: {'cls': 'Elite4CockpitServicesPanelApp', 'open': True, 'graph': backdrop_graph},
            res_station: {'cls': 'StationMenu2App', 'open': False, 'graph': station_closed},
            res_generic: {'cls': 'StarportRosterLoungeApp', 'open': True, 'graph': generic_open},
        }
        with patch('native.scaleform.root_select._resolve_slot_offset', return_value=0x60):
            chosen = _run_select_with_specs(
                io, rows, specs, gui_focus=5, cache=cache, with_fast_registry=True,
            )
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen[1], 'StarportRosterLoungeApp')
        self.assertIsNotNone(cache.active_root_fast)
        self.assertEqual(cache.active_root_fast['chosen']['cls'], 'StarportRosterLoungeApp')
        monitored_res = [hc['resource'] for hc in cache.active_root_fast['higher_prio_checks']]
        self.assertIn(res_station, monitored_res)
        self.assertNotIn(res_backdrop, monitored_res)

        # 2. When StationMenu2App (prio=2) is active at gui_focus=5 and an unregistered non-HUD app
        #    is resident & closed, StationMenu2App does NOT skip it and monitors it in higher_prio_checks
        #    while NON_UI_HUD_APPS stays excluded.
        cache2 = UISessionCache()
        cache2.set_resource_class(res_station, 'StationMenu2App', res_station + 0x200)
        cache2.set_resource_class(res_generic, 'StarportRosterLoungeApp', res_generic + 0x200)
        cache2.set_resource_class(res_hud, 'CockpitGaugePanelApp', res_hud + 0x200)
        cache2.last_active_root_class = 'StationMenu2App'
        station_open = _make_focused_app_graph(
            res_station, 'StationMenu2App', 'core.components::Button', 'Starport Services',
        )
        generic_closed = _make_unfocused_app_graph(res_generic, 'StarportRosterLoungeApp', is_open=False)
        hud_closed = _make_unfocused_app_graph(res_hud, 'CockpitGaugePanelApp', is_open=False)
        io2 = Mock()
        io2.phase = None
        io2.session = _StubSession(supports_read_batch=True)
        io2.read_many = Mock(return_value=[])
        io2._button_group_meta = {0x1000: {'manager': 0x1000}}
        rows2 = [
            {'resource': hex(res_station), 'node': hex(0x50200), 'target_mask_set': True},
            {'resource': hex(res_generic), 'node': hex(0x50300), 'target_mask_set': True},
            {'resource': hex(res_hud), 'node': hex(0x50400), 'target_mask_set': True},
        ]
        specs2 = {
            res_station: {'cls': 'StationMenu2App', 'open': True, 'graph': station_open},
            res_generic: {'cls': 'StarportRosterLoungeApp', 'open': False, 'graph': generic_closed},
            res_hud: {'cls': 'CockpitGaugePanelApp', 'open': False, 'graph': hud_closed},
        }
        with patch('native.scaleform.root_select._resolve_slot_offset', return_value=0x60):
            chosen2 = _run_select_with_specs(
                io2, rows2, specs2, gui_focus=5, cache=cache2, with_fast_registry=True,
            )
        self.assertIsNotNone(chosen2)
        self.assertEqual(chosen2[1], 'StationMenu2App')
        self.assertIsNotNone(cache2.active_root_fast)
        monitored_res2 = [hc['resource'] for hc in cache2.active_root_fast['higher_prio_checks']]
        self.assertIn(res_generic, monitored_res2)
        self.assertNotIn(res_hud, monitored_res2)

        # 3. Fast-cache safety: if a fast-cached root loses focus (hit is None), active_root_fast is cleared.
        cache3 = UISessionCache()
        cache3.active_root_fast = {'dummy': True}
        unfocused_graph = _make_unfocused_app_graph(res_generic, 'StarportRosterLoungeApp', is_open=True)
        unfocused_chain = {'root': hex(res_generic + 0x200), 'holder': hex(res_generic + 0x100)}
        unfocused_root = unfocused_graph.from_display(res_generic + 0x200, res_generic + 0x200)

        def _fake_fast_select(read_io, _base, *, gui_focus, cache):
            read_io._pre_extracted_focus_hit = None
            read_io._active_root_fast_hit = True
            return (
                5, 'StarportRosterLoungeApp', 'generic_ui', 'Starport Roster Lounge',
                unfocused_graph, unfocused_chain, unfocused_root,
            )

        miss_session = _StubSession()
        with patch('native.scaleform.focus._select_active_root', side_effect=_fake_fast_select), \
             patch('native.scaleform.focus._read_focus_via_focus_manager', return_value=None):
            snap_miss = read_active_ui_focus(miss_session, game=miss_session.game, gui_focus=5, cache=cache3)
        self.assertIsNone(snap_miss)
        self.assertIsNone(cache3.active_root_fast)


class GenericDomAndStructuredTextFallbackTests(unittest.TestCase):
    def test_collect_named_texts_pre_filters_invisible_and_non_text_leaves(self):
        root = _n(0x100, 'card')
        nodes = {0x100: root}
        children: list[dict] = []
        # 40 decorative shape nodes + 20 hidden containers BEFORE the real text node.
        for i in range(40):
            addr = 0x200 + i
            nd = _n(addr, f'deco{i}', kind='shape', visible=True, parent=0x100)
            nodes[addr] = nd
            children.append(nd)
        for i in range(20):
            addr = 0x300 + i
            nd = _n(addr, f'hidden{i}', kind='container', visible=False, parent=0x100)
            nodes[addr] = nd
            children.append(nd)
        txt = _n(0x400, 'titleText', kind='text', visible=True, parent=0x100)
        nodes[0x400] = txt
        children.append(txt)
        graph = _FakeGraph(nodes, {}, {0x100: children}, {0x400: 'Pilot Candidate'})

        trunc: list[bool] = []
        found = _collect_named_texts(graph, root, max_nodes=48, truncated_out=trunc)
        self.assertEqual(found, [('titleText', 'Pilot Candidate')])
        self.assertEqual(trunc, [])

    def test_extract_focused_node_adaptive_structured_fallback_only_when_truncated(self):
        # Case A: wide + nested rich card (>48 visible containers before text, within DFS depth<=14)
        # -> BFS max_nodes=48 truncates empty and triggers 160-node structured fallback.
        root_addr = 0x1000
        nodes: dict[int, dict] = {root_addr: _n(root_addr, 'rosterCard', kind='container', visible=True)}
        children_map: dict[int, list[dict]] = {root_addr: []}
        next_addr = 0x1100
        for g in range(8):
            grp_addr = next_addr
            next_addr += 1
            grp_node = _n(grp_addr, f'group{g}', kind='container', visible=True, parent=root_addr)
            nodes[grp_addr] = grp_node
            children_map[root_addr].append(grp_node)
            grp_kids: list[dict] = []
            for k in range(7):
                c_addr = next_addr
                next_addr += 1
                c_node = _n(c_addr, f'cell{g}_{k}', kind='container', visible=True, parent=grp_addr)
                nodes[c_addr] = c_node
                grp_kids.append(c_node)
            children_map[grp_addr] = grp_kids
        tail_grp = children_map[root_addr][-1]['address']
        tail_cell = children_map[tail_grp][-1]['address']
        txt_addr = 0x2000
        nodes[txt_addr] = _n(txt_addr, 'pilotName', kind='text', visible=True, parent=tail_cell)
        children_map[tail_cell] = [nodes[txt_addr]]
        root_obj = _o(root_addr, 'components::RichRosterCard', values={'_enabled': True})
        graph_deep = _FakeGraph(nodes, {root_addr: root_obj}, children_map, {txt_addr: 'CMDR Vega'})

        hit_deep = _extract_focused_node_hit(
            graph_deep, nodes[root_addr], root_obj, 'components::RichRosterCard',
            cache=None, root_class='StarportRosterLoungeApp',
            section_name=None, section_label=None, popup_label=None, focused_index=0,
        )
        self.assertIsNotNone(hit_deep)
        self.assertEqual(hit_deep['texts'], ('CMDR Vega',))

        # Case B: small icon-only button (not truncated) -> does NOT invoke _collect_structured_texts.
        small_root = _n(0x3000, 'iconBtn', kind='container', visible=True)
        small_child = _n(0x3001, 'iconBg', kind='container', visible=True)
        small_obj = _o(0x3000, 'core.components::IconButton', values={'_enabled': True})
        graph_small = _FakeGraph(
            {0x3000: small_root, 0x3001: small_child},
            {0x3000: small_obj},
            {0x3000: [small_child]},
            {},
        )
        with patch('native.scaleform.focus_extract._collect_structured_texts') as struct_spy:
            hit_small = _extract_focused_node_hit(
                graph_small, small_root, small_obj, 'core.components::IconButton',
                cache=None, root_class='StarportRosterLoungeApp',
                section_name=None, section_label=None, popup_label=None, focused_index=None,
            )
        self.assertIsNotNone(hit_small)
        struct_spy.assert_not_called()


class FocusManagerGenericSlotAndFallbackTests(unittest.TestCase):
    def test_inFocus_camel_case_slot_recognized_in_walk_for_any_control_class(self):
        root = _n(0x10, 'root')
        item = _n(0x11, 'candidateRow', parent=0x10)
        txt = _n(0x12, 'nameText', kind='text', parent=0x11)
        objs = {
            0x10: _o(0x10, 'StarportRosterLoungeApp', values={'_isChildFocused': True}),
            0x11: _o(0x11, 'components::CandidateItemRenderer', values={'_inFocus': True, '_enabled': True}),
        }
        graph = _FakeGraph(
            {0x10: root, 0x11: item, 0x12: txt},
            objs,
            {0x10: [item], 0x11: [txt]},
            {0x12: 'Harmless Pilot'},
        )
        hit = _walk_focus_tree(graph, root, root_class='StarportRosterLoungeApp')
        self.assertIsNotNone(hit)
        self.assertEqual(hit['control_class'], 'components::CandidateItemRenderer')
        self.assertEqual(hit['texts'], ('Harmless Pilot',))

    def _invoke_fm_with_target(self, target_cls: str, target_values: dict, label_text: str):
        root_addr = 0x100
        foc_addr = 0x200
        txt_addr = 0x201
        holder = 0x9000
        fm_it = 0x7777
        fm_inst = 0x8000
        cf_off = 0x58

        root_node = _n(root_addr, 'root')
        foc_node = _n(foc_addr, 'slotItem', parent=root_addr)
        txt_node = _n(txt_addr, 'label', kind='text', parent=foc_addr)
        root_obj = _o(root_addr, 'StarportRosterLoungeApp', values={'isOpen': True, 'isClosing': False})
        foc_obj = _o(foc_addr, target_cls, values=target_values)

        io = Mock()
        io.session = _StubSession(supports_read_batch=True)
        io.read_many = Mock(return_value=[
            struct.pack('<Q', fm_inst),
            struct.pack('<Q', fm_it),
            struct.pack('<Q', foc_obj['as3']),
        ])
        graph = _FakeGraph(
            {root_addr: root_node, foc_addr: foc_node, txt_addr: txt_node},
            {root_addr: root_obj, foc_addr: foc_obj},
            {root_addr: [foc_node], foc_addr: [txt_node]},
            {txt_addr: label_text},
            io=io,
        )
        cache = UISessionCache()
        fm_entry = {
            'fm_cls': 0x7000,
            'fm_cls_slot': 0x7008,
            'inst_offset': 0x10,
            'fm_inst': fm_inst,
            'fm_inst_slot': 0x7010,
            'fm_it': fm_it,
            'cf_offset': cf_off,
            'root_display': root_addr,
        }
        chain = {'root': hex(root_addr), 'holder': hex(holder)}
        with patch('native.scaleform.focus_manager._resolve_focus_manager_for_root', return_value=fm_entry), \
             patch('native.scaleform.focus_manager._resolve_ancestors_fast', return_value=([], None, None, None, 0)):
            return _read_focus_via_focus_manager(
                graph, chain=chain, root=root_obj, root_class='StarportRosterLoungeApp', cache=cache,
            )

    def test_focus_manager_inFocus_and_fail_closed_slotless_interactive_fallback(self):
        # 1. Generic _inFocus=True works for arbitrary non-RefineryButton control.
        hit_infocus = self._invoke_fm_with_target(
            'components::CandidateItemRenderer', {'_inFocus': True, '_enabled': True}, 'Expert Pilot',
        )
        self.assertIsNotNone(hit_infocus)
        self.assertEqual(hit_infocus['texts'], ('Expert Pilot',))

        # 2. Interactive control with NO boolean focus slots (f_self is None) -> extracted via fail-closed fallback.
        hit_slotless = self._invoke_fm_with_target(
            'components::CrewSlotRenderer', {'_enabled': True}, 'Empty Slot',
        )
        self.assertIsNotNone(hit_slotless)
        self.assertEqual(hit_slotless['texts'], ('Empty Slot',))

        # 3. Explicit _isFocused=False (f_self is False) -> strictly rejected (None).
        hit_false = self._invoke_fm_with_target(
            'components::CrewSlotRenderer', {'_isFocused': False, '_enabled': True}, 'Unfocused Slot',
        )
        self.assertIsNone(hit_false)

        # 4. Outer layout wrapper (VBox) with f_self is None -> strictly rejected (None).
        hit_wrapper = self._invoke_fm_with_target(
            'components::VBox', {'_enabled': True}, 'Wrapper Text',
        )
        self.assertIsNone(hit_wrapper)


class UIProviderAndTransitionGenericUiTests(unittest.TestCase):
    def test_snapshot_matches_gui_focus_generic_ui_boundaries(self):
        snap_station = UIFocusSnapshot(
            screen_kind='generic_ui', root_class='StarportRosterLoungeApp',
            screen_label='Starport Roster Lounge', section_name=None, section_label=None,
            popup_label=None, control_name='slot0', control_class='components::RosterSlotRenderer',
            texts=('Active Slot',), gui_focus=5,
        )
        snap_frontend = UIFocusSnapshot(
            screen_kind='generic_ui', root_class='OdysseyOnboardingWizardApp',
            screen_label='Odyssey Onboarding Wizard', section_name=None, section_label=None,
            popup_label=None, control_name='continueBtn', control_class='core.components::Button',
            texts=('Continue',), gui_focus=None,
        )
        self.assertTrue(UIProvider._snapshot_matches_gui_focus(snap_station, 5))
        self.assertFalse(UIProvider._snapshot_matches_gui_focus(snap_station, None))
        self.assertFalse(UIProvider._snapshot_matches_gui_focus(snap_station, 1))
        self.assertTrue(UIProvider._snapshot_matches_gui_focus(snap_frontend, None))
        self.assertFalse(UIProvider._snapshot_matches_gui_focus(snap_frontend, 5))
        self.assertFalse(UIProvider._snapshot_matches_gui_focus(snap_frontend, 1))

    def test_ui_provider_publishes_generic_ui_at_gui_focus_5_in_ko_and_en(self):
        class _SeqReader:
            def __init__(self, items):
                self.items = list(items)
                self.idx = 0

            def read_focus(self, context, *, gui_focus):
                cur = self.items[min(self.idx, len(self.items) - 1)]
                if self.idx < len(self.items) - 1:
                    self.idx += 1
                return None if cur is None else (cur, time.monotonic_ns())

            def close(self):
                return _CLOSED

        s0 = UIFocusSnapshot(
            screen_kind='generic_ui', root_class='StarportRosterLoungeApp',
            screen_label='Starport Roster Lounge', section_name=None, section_label=None,
            popup_label=None, control_name='slot0', control_class='components::RosterSlotRenderer',
            texts=('Active Slot',), focused_index=0, gui_focus=5,
        )
        s1 = UIFocusSnapshot(
            screen_kind='generic_ui', root_class='StarportRosterLoungeApp',
            screen_label='Starport Roster Lounge', section_name=None, section_label=None,
            popup_label=None, control_name='slot1', control_class='components::RosterSlotRenderer',
            texts=('Hire Crew',), focused_index=1, gui_focus=5,
        )

        for lang, first_expected, second_expected in (
            ('ko', 'Starport Roster Lounge, Active Slot, 1번째', 'Hire Crew, 2번째'),
            ('en', 'Starport Roster Lounge, Active Slot, item 1', 'Hire Crew, item 2'),
        ):
            with self.subTest(lang=lang), use_language(lang):
                provider = UIProvider(
                    Path('C:/synthetic'),
                    host_check=lambda ctx, _h: HostContextProof(ctx, 'tok', True, True),
                    _reader_factory=lambda _proj: _SeqReader([s0, s1]),
                )
                provider.IDLE_POLL_SECONDS = 0.02
                provider.set_gui_focus(5)
                stop = threading.Event()
                provider.start(_CONTEXT, owned_handle=object(), stop=stop)
                try:
                    self.assertTrue(provider.publication_ready.wait(2.0))
                    m0 = provider.poll_messages(verified_only=True)
                    self.assertEqual([m.text for m in m0], [first_expected])
                    provider.message_started(m0[0])
                    provider.message_finished(m0[0], {'outcome': 'completed', 'status_code': 0}, True)

                    provider.publication_ready.clear()
                    self.assertTrue(provider.publication_ready.wait(2.0))
                    m1 = provider.poll_messages(verified_only=True)
                    self.assertEqual([m.text for m in m1], [second_expected])
                    self.assertTrue(provider.message_is_current(m1[0]))

                    # Leaving Starport Services (gui_focus 5 -> None) invalidates the generic_ui station speech.
                    provider.set_gui_focus(None)
                    self.assertFalse(provider.message_is_current(m1[0]))
                finally:
                    stop.set()
                    self.assertTrue(provider.stop().complete)

    def test_async_hydration_settle_applies_to_generic_ui_entry_unnamed_containers(self):
        entry_unnamed = UIFocusSnapshot(
            screen_kind='generic_ui', root_class='StarportRosterLoungeApp',
            screen_label='Starport Roster Lounge', section_name=None, section_label=None,
            popup_label=None, control_name='instance42', control_class='components::VBox',
            texts=('Loading',), gui_focus=5,
        )
        entry_named_item = UIFocusSnapshot(
            screen_kind='generic_ui', root_class='StarportRosterLoungeApp',
            screen_label='Starport Roster Lounge', section_name=None, section_label=None,
            popup_label=None, control_name='slot0', control_class='components::RosterSlotRenderer',
            texts=('Active Slot',), gui_focus=5,
        )
        self.assertEqual(TransitionsMixin._needs_async_hydration_settle(None, entry_unnamed), 0.35)
        self.assertIsNone(TransitionsMixin._needs_async_hydration_settle(entry_unnamed, entry_unnamed))
        self.assertIsNone(TransitionsMixin._needs_async_hydration_settle(None, entry_named_item))


class GeneralPipelineWhitelistRemovalTests(unittest.TestCase):
    def test_non_ui_hud_blocklist_includes_loading_hints_and_fss_hud(self):
        from native.scaleform.labels import NON_UI_HUD_APPS

        self.assertIn('LoadingScreenHintsApp', NON_UI_HUD_APPS)
        self.assertIn('FssHUDApp', NON_UI_HUD_APPS)

    def test_widget_and_list_class_predicates_accept_novel_and_reject_wrappers(self):
        from native.scaleform.labels import (
            _is_list_container_class,
            _is_slider_class,
            _is_stepper_class,
        )

        self.assertTrue(_is_stepper_class('CreditTransferStepper'))
        self.assertTrue(_is_stepper_class('NumericStepper'))
        self.assertFalse(_is_stepper_class('ConfirmationStepperButton'))
        self.assertFalse(_is_stepper_class('StepperSkin'))

        self.assertTrue(_is_slider_class('CarrierTariffSlider'))
        self.assertTrue(_is_slider_class('NavSlider'))
        self.assertFalse(_is_slider_class('SliderSkin'))
        self.assertFalse(_is_slider_class('SliderButton'))

        self.assertTrue(_is_list_container_class('CrewTileList'))
        self.assertTrue(_is_list_container_class('VMenu'))
        self.assertFalse(_is_list_container_class('TargetListPanel'))
        self.assertFalse(_is_list_container_class('MissionListButton'))
        self.assertFalse(_is_list_container_class('ListItemRenderer'))

    def test_slot_driven_linear_focus_handler_walks_and_fails_closed(self):
        # Unregistered popup/list container NOT in _LINEAR_FOCUS_HANDLER_FIELDS
        root = _n(0x100, 'root')
        cont = _n(0x200, 'customList', parent=0x100)
        item0 = _n(0x300, 'item0', parent=0x200)
        txt0 = _n(0x310, 'labelField', kind='text', parent=0x300)
        item1 = _n(0x400, 'item1', parent=0x200)
        txt1 = _n(0x410, 'labelField', kind='text', parent=0x400)

        root_o = _o(0x100, 'UnregisteredCustomApp', values={'isOpen': True, 'isClosing': False})
        cont_o = _o(0x200, 'components::CustomActionChooser', values={'_enabled': True})
        item0_o = _o(0x300, 'components::CustomOption', values={'_enabled': True})
        item1_o = _o(0x400, 'components::CustomOption', values={'_enabled': True})
        handler_obj = {'as3': 0x99000, 'traits': 0x99001}

        nodes = {n['address']: n for n in (root, cont, item0, txt0, item1, txt1)}
        as3_map = {0x100: root_o, 0x200: cont_o, 0x300: item0_o, 0x400: item1_o}
        children = {0x100: [cont], 0x200: [item0, item1], 0x300: [txt0], 0x400: [txt1]}
        texts = {0x310: 'First Choice', 0x410: 'Second Choice'}

        # 1. With _focusInputHandler._focusedItem pointing to item1 -> resolves item1 via _walk_focus_tree
        refs = {
            (cont_o['as3'], '_focusInputHandler'): handler_obj,
            (handler_obj['as3'], '_focusedItem'): item1_o,
        }
        g = _FakeGraph(nodes, as3_map, children, texts, refs_map=refs)
        seen_hp: list[dict] = []
        hit_walk = _walk_focus_tree(
            g, root, cache=UISessionCache(), root_class='UnregisteredCustomApp', hud_popup_seen=seen_hp,
        )
        self.assertIsNotNone(hit_walk)
        self.assertEqual(hit_walk['texts'], ('Second Choice',))
        self.assertEqual(seen_hp, [])

        # 2. Same unregistered container via _read_focus_via_focus_manager
        fm_it, fm_inst = 0x7777, 0x8000
        io = Mock()
        io.session = Mock(supports_read_batch=True, build_id=BUILD_ID)
        io.read_many = Mock(side_effect=[
            [
                struct.pack('<Q', fm_inst),
                struct.pack('<Q', fm_it),
                struct.pack('<Q', cont_o['as3']),
            ],
            RuntimeError('synthetic_no_raw_batch'),
        ])
        g_fm = _FakeGraph(nodes, as3_map, children, texts, refs_map=refs, io=io)
        fm_entry = {
            'fm_cls': 0x7000, 'fm_cls_slot': 0x7008, 'inst_offset': 0x10,
            'fm_inst': fm_inst, 'fm_inst_slot': 0x7010, 'fm_it': fm_it,
            'cf_offset': 0x58, 'root_display': 0x100,
        }
        with patch('native.scaleform.focus_manager._resolve_focus_manager_for_root', return_value=fm_entry), \
             patch('native.scaleform.focus_manager._resolve_ancestors_fast', return_value=(((root, 'UnregisteredCustomApp'),), None, None, None, None)):
            hit_fm = _read_focus_via_focus_manager(
                g_fm, chain={'root': hex(0x100), 'holder': hex(0x9000)},
                root=root_o, root_class='UnregisteredCustomApp', cache=UISessionCache(),
            )
        self.assertIsNotNone(hit_fm)
        self.assertEqual(hit_fm['texts'], ('Second Choice',))

        # 3. Missing _focusedItem on unregistered handler -> fail-closed None and NO hud_popup_seen fallback
        refs_empty = {(cont_o['as3'], '_focusInputHandler'): handler_obj}
        g_empty = _FakeGraph(nodes, as3_map, children, texts, refs_map=refs_empty)
        seen_empty: list[dict] = []
        hit_empty = _walk_focus_tree(
            g_empty, root, cache=UISessionCache(), root_class='UnregisteredCustomApp', hud_popup_seen=seen_empty,
        )
        self.assertIsNone(hit_empty)
        self.assertEqual(seen_empty, [])

    def test_broadened_as3_data_context_keys_extract_name_and_subtitle(self):
        root = _n(0x100, 'root')
        btn = _n(0x200, 'btn0', parent=0x100)
        root_o = _o(0x100, 'UnregisteredDataApp')
        btn_o = _o(0x200, 'components::CustomActionButton', values={'_isFocused': True, '_enabled': True})
        g = _FakeGraph(
            {0x100: root, 0x200: btn},
            {0x100: root_o, 0x200: btn_o},
            {0x100: [btn], 0x200: []},
            {},
        )
        for key, label, desc_key, desc_val in (
            ('name', 'Deploy Drone', 'subtitle', 'Launches repair drone.'),
            ('displayName', 'Recall Fleet', 'subTitle', 'Orders all ships to return.'),
            ('header', 'Carrier Jump', 'description', 'Plot carrier jump sequence.'),
        ):
            with self.subTest(key=key):
                with patch(
                    'native.scaleform.focus_extract.read_control_data_context',
                    return_value={key: label, desc_key: desc_val},
                ):
                    hit = _extract_focused_node_hit(
                        g, btn, btn_o, 'components::CustomActionButton',
                        cache=UISessionCache(), root_class='UnregisteredDataApp',
                        ancestors=((root, 'UnregisteredDataApp'),),
                    )
                self.assertIsNotNone(hit)
                self.assertEqual(hit['texts'], (label,))
                self.assertEqual(hit['description'], desc_val)


if __name__ == '__main__':
    unittest.main()
