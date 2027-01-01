"""Regression and performance-invariant tests for PR 6 (Scaleform focus & screen readers)."""
from __future__ import annotations

import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from elite_access.i18n import use_language
from native.hubs.scaleform.constants import BUILD_ID, VT
from native.collector.packet_session import Limits
from native.hubs.scaleform.menu_packet import MenuPacket
from native.hubs.scaleform.constants import FOCUS_DOMAIN_VT as _FM_DOMAIN_VT
from native.hubs.scaleform.constants import VT_CLASS as _FM_VT_CLASS, VT_GLOBAL as _FM_VT_GLOBAL, VT_GLOBAL_TRAITS as _FM_VT_GLOBAL_TRAITS
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform import (
    focus as _focus,
    focus_extract as _focus_extract,
    focus_list as _focus_list,
    focus_manager as _fm,
    focus_popups as _focus_popups,
    focus_walk as _focus_walk,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache
from native.hubs.scaleform.screens import (
    death_rebuy as _death_rebuy,
    map_panels as _map_panels,
    missions_and_codex as _missions_and_codex,
    outfitting as _outfitting,
    station_services as _station_services,
)


class _BatchMemIO:
    """Minimal read/read_many backing store for synthetic Scaleform memory tests."""

    def __init__(self, base: int) -> None:
        self.base = base
        self.limits = Limits()
        self.mem: dict[tuple[int, int], bytes] = {}
        self.session = SimpleNamespace(supports_read_batch=True, build_id=BUILD_ID)
        self.read_calls: list[tuple[int, int]] = []
        self.read_many_calls: list[tuple[tuple[int, int], ...]] = []

    def put(self, addr: int, data: bytes) -> None:
        self.mem[(addr, len(data))] = data

    def put_u64(self, addr: int, val: int) -> None:
        self.put(addr, struct.pack('<Q', val))

    def put_i32(self, addr: int, val: int) -> None:
        self.put(addr, struct.pack('<i', val))

    def read(self, addr: int, size: int, _slot: int, _owner: int, _span: int) -> bytes:
        self.read_calls.append((addr, size))
        if (addr, size) in self.mem:
            return self.mem[(addr, size)]
        for (maddr, msize), data in self.mem.items():
            if maddr <= addr and addr + size <= maddr + msize:
                off = addr - maddr
                return data[off:off + size]
        raise KeyError((hex(addr), size))

    def read_many(self, keys):
        self.read_many_calls.append(tuple((k[0], k[1]) for k in keys))
        return tuple(self.read(*k) for k in keys)


def _pack_display(io: _BatchMemIO, addr: int, parent: int, *, bidx: int = 0x10, extra: int = 0, vis: bool = True) -> None:
    buf = bytearray(0x78)
    struct.pack_into('<Q', buf, 0, io.base + VT['container'])
    struct.pack_into('<Q', buf, 0x38, parent)
    struct.pack_into('<H', buf, 0x6a, 0x4000 if vis else 0)
    buf[0x6d] = bidx
    struct.pack_into('<Q', buf, 0x70, extra)
    io.put(addr, bytes(buf))


def _pack_bridge_and_as3(io: _BatchMemIO, disp: int, bidx: int, as3: int, traits: int) -> None:
    br = bytearray(32)
    struct.pack_into('<Q', br, 0, io.base + VT['movieclip_bridge'])
    struct.pack_into('<Q', br, 16, as3)
    struct.pack_into('<Q', br, 24, disp)
    io.put(disp + bidx * 4, bytes(br))
    ab = bytearray(0x90)
    struct.pack_into('<Q', ab, 0, io.base + 0x04ec3fe0)
    struct.pack_into('<Q', ab, 0x28, traits)
    struct.pack_into('<Q', ab, 0x88, disp)
    io.put(as3, bytes(ab))


def _pack_as_string(io: _BatchMemIO, node_addr: int, str_addr: int, text: str) -> None:
    raw = text.encode('utf-8')
    hdr = bytearray(40)
    struct.pack_into('<Q', hdr, 0, str_addr)
    struct.pack_into('<I', hdr, 32, len(raw))
    io.put(node_addr, bytes(hdr))
    if raw:
        io.put(str_addr, raw)


class ScaleformFocusScreensPerfTests(unittest.TestCase):
    def test_focus_manager_negative_cache_distinct_from_none_and_fm_inst_cache(self):
        base = 0x140000000
        io = _BatchMemIO(base)
        holder = 0x200000
        root_disp = 0x300000
        root_as3 = 0x400000
        root_traits = 0x500000
        global_obj = 0x510000
        gt = 0x520000
        abc_file = 0x530000
        domain = 0x540000
        table = 0x550000
        # Valid domain chain whose hash table is empty -> confirmed FocusManager absence (found_desc is None).
        io.put_u64(root_traits + 0xe8, global_obj)
        io.put_u64(global_obj, base + _FM_VT_GLOBAL)
        io.put_u64(global_obj + 0x28, gt)
        io.put_u64(gt, base + _FM_VT_GLOBAL_TRAITS)
        io.put_u64(gt + 0x100, abc_file)
        io.put_u64(abc_file, base + _FM_DOMAIN_VT['file'])
        io.put_u64(abc_file + 0x30, domain)
        dom_buf = bytearray(0x38)
        struct.pack_into('<Q', dom_buf, 0, base + _FM_DOMAIN_VT['domain'])
        struct.pack_into('<2Q', dom_buf, 0x28, 0, table)
        io.put(domain, bytes(dom_buf))
        io.put(table, struct.pack('<2Q', 0, 0))
        io.put(table + 16, struct.pack('<q4Q', -2, 0, 0, 0, 0))

        root = {'as3': root_as3, 'traits': root_traits, 'display': root_disp}
        chain = {'holder': hex(holder), 'root': hex(root_disp)}
        graph = SimpleNamespace(io=io, base=base)
        cache = UISessionCache(base)

        res1 = _fm._read_focus_via_focus_manager(
            graph, chain=chain, root=root, root_class='DialogBoxApp', cache=cache,
        )
        self.assertIsNone(res1)
        self.assertEqual(cache.focus_managers[holder], {'absent': True, 'root_display': root_disp})
        first_reads = len(io.read_calls)
        self.assertGreater(first_reads, 0)

        # Second call with same (holder, root_display) hits negative cache with 0 reads!
        io.read_calls.clear()
        io.read_many_calls.clear()
        res2 = _fm._read_focus_via_focus_manager(
            graph, chain=chain, root=root, root_class='DialogBoxApp', cache=cache,
        )
        self.assertIsNone(res2)
        self.assertEqual(io.read_calls, [])
        self.assertEqual(io.read_many_calls, [])

        # Steady-state fm_inst caching: 1 batched read_many for (fm_cls+inst, fm_inst+0x28, fm_inst+cf)
        fm_cls = 0x600000
        fm_cls_slot = 0x601000
        fm_inst = 0x610000
        fm_it = 0x620000
        inst_off = 0x58
        cf_off = 0x188
        io.put_u64(fm_cls + inst_off, fm_inst)
        io.put_u64(fm_inst + 0x28, fm_it)
        io.put_u64(fm_inst + cf_off, 0)  # null _currentFocus -> returns None cleanly after 1 batch
        holder2 = 0x200100
        cache.focus_managers[holder2] = {
            'fm_cls': fm_cls,
            'fm_cls_slot': fm_cls_slot,
            'fm_it': fm_it,
            'inst_offset': inst_off,
            'cf_offset': cf_off,
            'fm_inst': fm_inst,
            'root_display': root_disp,
        }
        io.read_calls.clear()
        io.read_many_calls.clear()
        res3 = _fm._read_focus_via_focus_manager(
            graph, chain={'holder': hex(holder2), 'root': hex(root_disp)},
            root=root, root_class='MainMenuApp', cache=cache,
        )
        self.assertIsNone(res3)
        self.assertEqual(len(io.read_many_calls), 1)
        self.assertEqual(len(io.read_many_calls[0]), 3)

    def test_focus_manager_negative_cache_reprobes_on_root_swap_and_transient_fm_inst_zero(self):
        base = 0x140000000
        io = _BatchMemIO(base)
        holder = 0x200000
        root1, root2 = 0x300000, 0x301000
        root_obj = {'as3': 0x400000, 'traits': 0x500000, 'display': root2}
        graph = SimpleNamespace(io=io, base=base)
        cache = UISessionCache(base)

        # 1. Negative entry for root1 must re-probe when same holder presents root2.
        cache.focus_managers[holder] = {'absent': True, 'root_display': root1}
        valid_fm = {
            'fm_cls': 0x600000, 'fm_cls_slot': 0x601000, 'fm_it': 0x620000,
            'inst_offset': 0x58, 'cf_offset': 0x188, 'fm_inst': 0x610000,
            'root_display': root2,
        }
        io.put_u64(0x600000 + 0x58, 0x610000)
        io.put_u64(0x610000 + 0x28, 0x620000)
        io.put_u64(0x610000 + 0x188, 0)
        with patch('native.hubs.scaleform.focus_manager._resolve_focus_manager_for_root', return_value=valid_fm) as resolve_mock:
            _fm._read_focus_via_focus_manager(
                graph, chain={'holder': hex(holder), 'root': hex(root2)},
                root=root_obj, root_class='MainMenuApp', cache=cache,
            )
        resolve_mock.assert_called_once()
        self.assertEqual(cache.focus_managers[holder]['root_display'], root2)

        # 2. Transient fm_inst == 0 (resolver returns None) must NOT poison cache.focus_managers.
        holder_transient = 0x200200
        with patch('native.hubs.scaleform.focus_manager._resolve_focus_manager_for_root', side_effect=[None, dict(valid_fm)]) as r2:
            res_t1 = _fm._read_focus_via_focus_manager(
                graph, chain={'holder': hex(holder_transient), 'root': hex(root2)},
                root=root_obj, root_class='MainMenuApp', cache=cache,
            )
            self.assertIsNone(res_t1)
            self.assertNotIn(holder_transient, cache.focus_managers)
            res_t2 = _fm._read_focus_via_focus_manager(
                graph, chain={'holder': hex(holder_transient), 'root': hex(root2)},
                root=root_obj, root_class='MainMenuApp', cache=cache,
            )
            self.assertIsNone(res_t2)
            self.assertIn(holder_transient, cache.focus_managers)
            self.assertEqual(r2.call_count, 2)

        # 3. Truncated domain walk or invalid hash mask must return None without storing absent.
        for bad_case in ('truncated_domain', 'invalid_mask'):
            io_bad = _BatchMemIO(base)
            r_tr, g_obj, gt_b, abc_b, dom_b, tbl_b = 0x500000, 0x510000, 0x520000, 0x530000, 0x540000, 0x550000
            io_bad.put_u64(r_tr + 0xe8, g_obj)
            io_bad.put_u64(g_obj, base + _FM_VT_GLOBAL)
            io_bad.put_u64(g_obj + 0x28, gt_b)
            io_bad.put_u64(gt_b, base + _FM_VT_GLOBAL_TRAITS)
            io_bad.put_u64(gt_b + 0x100, abc_b)
            io_bad.put_u64(abc_b, base + _FM_DOMAIN_VT['file'])
            io_bad.put_u64(abc_b + 0x30, dom_b)
            dbuf = bytearray(0x38)
            struct.pack_into('<Q', dbuf, 0, base + _FM_DOMAIN_VT['domain'])
            if bad_case == 'truncated_domain':
                # Unaligned parent (or broken chain) stops domain walk before cur_domain == 0.
                struct.pack_into('<2Q', dbuf, 0x28, 0x123, tbl_b)
                io_bad.put(tbl_b, struct.pack('<2Q', 0, 0))
                io_bad.put(tbl_b + 16, struct.pack('<q4Q', -2, 0, 0, 0, 0))
            else:
                struct.pack_into('<2Q', dbuf, 0x28, 0, tbl_b)
                io_bad.put(tbl_b, struct.pack('<2Q', 0, 0x10000))  # mask >= 8192 invalid
            io_bad.put(dom_b, bytes(dbuf))
            c_bad = UISessionCache(base)
            h_bad = 0x200300
            res_bad = _fm._read_focus_via_focus_manager(
                SimpleNamespace(io=io_bad, base=base),
                chain={'holder': hex(h_bad), 'root': hex(root2)},
                root={'as3': 0x400000, 'traits': r_tr, 'display': root2},
                root_class='MainMenuApp', cache=c_bad,
            )
            self.assertIsNone(res_bad)
            self.assertNotIn(h_bad, c_bad.focus_managers)

    def test_focus_manager_cached_fm_inst_propagates_packet_anchor_changed(self):
        base = 0x140000000
        holder = 0x200000
        root_disp = 0x300000
        fm_cls = 0x600000
        fm_cls_slot = 0x601000
        fm_inst_old = 0x610000
        fm_inst_new = 0x611000
        fm_it = 0x620000
        inst_off = 0x58
        cf_off = 0x188

        io = _BatchMemIO(base)
        io.put_u64(fm_cls + inst_off, fm_inst_new)
        io.put_u64(fm_inst_new + 0x28, fm_it)
        io.put_u64(fm_inst_new + cf_off, 0)

        def _raced_read_many(keys):
            for k in keys:
                if k[3] == fm_inst_old:
                    raise PacketAnchorChanged(1, 'owner_anchor_mismatch')
            return tuple(io.read(*k) for k in keys)

        io.read_many = _raced_read_many
        cache = UISessionCache(base)
        cache.focus_managers[holder] = {
            'fm_cls': fm_cls,
            'fm_cls_slot': fm_cls_slot,
            'fm_it': fm_it,
            'inst_offset': inst_off,
            'cf_offset': cf_off,
            'fm_inst': fm_inst_old,
            'root_display': root_disp,
        }
        root = {'as3': 0x400000, 'traits': 0x500000, 'display': root_disp}
        graph = SimpleNamespace(io=io, base=base)
        with self.assertRaises(PacketAnchorChanged):
            _fm._read_focus_via_focus_manager(
                graph, chain={'holder': hex(holder), 'root': hex(root_disp)},
                root=root, root_class='MainMenuApp', cache=cache,
            )
        self.assertNotIn(holder, cache.focus_managers)

    def test_focus_manager_cold_ancestor_menu_string_batched(self):
        base = 0x140000000
        io = _BatchMemIO(base)
        foc_disp = 0x500000
        a1, a2, root_disp = 0x501000, 0x502000, 0x503000
        e1, e2, e3 = 0x511000, 0x512000, 0x513000
        nn1, nn2, nn3 = 0x521000, 0x522000, 0x523000
        s1, s2, s3 = 0x531000, 0x532000, 0x533000
        _pack_display(io, a1, a2, bidx=0, extra=e1)
        _pack_display(io, a2, root_disp, bidx=0, extra=e2)
        _pack_display(io, root_disp, 0, bidx=0, extra=e3)
        io.put_u64(e1 + 0x10, nn1)
        io.put_u64(e2 + 0x10, nn2)
        io.put_u64(e3 + 0x10, nn3)
        _pack_as_string(io, nn1, s1, 'rowList')
        _pack_as_string(io, nn2, s2, 'inventoryPanel')
        _pack_as_string(io, nn3, s3, 'content')

        menu = MenuPacket(io, base, [])
        graph = SimpleNamespace(io=io, base=base, nodes={}, instances={}, menu=menu)
        cache = UISessionCache(base)

        res = _fm._resolve_ancestors_fast(
            graph, {'address': foc_disp, 'parent': a1},
            root_display=root_disp, holder=0x900000, root_class='MainMenuApp', cache=cache,
        )
        self.assertIsNotNone(res)
        ancestors, *_rest = res
        self.assertEqual([n.get('name') for n, _c in ancestors], ['content', 'inventoryPanel', 'rowList'])
        # Batched: nn pointers (3), string headers (3), string payloads (3) = 3 read_many calls!
        self.assertEqual(len(io.read_many_calls), 3)
        self.assertEqual(len(io.read_many_calls[1]), 3)
        self.assertEqual(len(io.read_many_calls[2]), 3)

    def test_dialog_box_app_runs_before_focus_manager_and_checks_abort(self):
        game = {'pid': 10, 'creation': 1, 'path': 'C:/synthetic/Game.exe'}
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x10, 'name': 'root', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x20, 'name': '_dialogBox', 'kind': 'container', 'own_visible': True},
            0x21: {'address': 0x21, 'owner_slot': 0x21, 'name': 'titleField', 'kind': 'text', 'own_visible': True},
            0x22: {'address': 0x22, 'owner_slot': 0x22, 'name': 'dialogText', 'kind': 'text', 'own_visible': True},
        }
        root_obj = {'as3': 0x10010, 'traits': 0x10, 'owner_slot': 0x10, 'display': 0x10, 'class': 'DialogBoxApp', 'own_visible': True}
        box_obj = {'as3': 0x10020, 'traits': 0x20, 'owner_slot': 0x20, 'display': 0x20, 'class': 'components::DialogBox', 'own_visible': True}

        class _DlgGraph:
            def __init__(self):
                self.nodes = nodes
                self.menu = SimpleNamespace(
                    children=lambda n: [nodes[0x20]] if n['address'] == 0x10 else [nodes[0x21], nodes[0x22]],
                    text=lambda n: {0x21: 'Notice', 0x22: 'Server maintenance'}[n['address']],
                )
            def from_display(self, addr, _slot):
                return {0x10: root_obj, 0x20: box_obj}[addr]
            def reference(self, obj, name, **_kw):
                if (obj['as3'], name) == (0x10010, '_dialogBox'):
                    return box_obj
                raise ValueError('missing_ref')
            def value(self, *_a):
                raise ValueError('missing')

        class _StubSession:
            module_base = 0x140000000
            build_id = BUILD_ID
            game = {'pid': 10, 'creation': 1, 'path': 'C:/synthetic/Game.exe'}
            def begin(self, *_a, **_kw):
                pass
            def end_retry(self):
                return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 2}

        chosen = (0, 'DialogBoxApp', 'dialog', 'Dialog', _DlgGraph(), {'root': '0x10', 'holder': '0x1'}, root_obj)
        with patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen), \
             patch('native.hubs.scaleform.focus._read_focus_via_focus_manager', side_effect=AssertionError('must not run')), \
             use_language('en'):
            snap = _focus.read_active_ui_focus(_StubSession(), game=game, gui_focus=None)
        self.assertIsNotNone(snap)
        self.assertEqual(snap.texts, ('Notice',))
        self.assertEqual(snap.description, 'Server maintenance')

        # Abort responsiveness check
        with patch('native.hubs.scaleform.focus._select_active_root', return_value=chosen):
            with self.assertRaises(UIReadAborted):
                _focus.read_active_ui_focus(_StubSession(), game=game, should_abort=lambda: True)

    def test_popup_o1_jump_skips_sibling_from_display_and_fire_group_batches(self):
        base = 0x140000000
        io = _BatchMemIO(base)
        popup_disp = 0x500000
        btn0_disp, btn1_disp, btn2_disp = 0x500100, 0x500200, 0x500300
        popup_as3, btn0_as3 = 0x600000, 0x600100
        popup_traits, btn_traits = 0x700000, 0x700100
        ih_ptr = 0x800000
        ih_traits = 0x810000
        _pack_display(io, popup_disp, 0, bidx=0x10)
        _pack_display(io, btn0_disp, popup_disp, bidx=0x10)
        _pack_display(io, btn1_disp, popup_disp, bidx=0x10)
        _pack_display(io, btn2_disp, popup_disp, bidx=0x10)
        _pack_bridge_and_as3(io, btn0_disp, 0x10, btn0_as3, btn_traits)
        io.put_u64(popup_as3 + 0x50, ih_ptr)
        io.put_u64(ih_ptr + 0x28, ih_traits)
        io.put_u64(ih_ptr + 0x40, btn0_as3)

        cache = UISessionCache(base)
        cache.class_names[popup_traits] = 'components.popup::ModuleManagementPopup'
        cache.class_names[btn_traits] = 'components.popup::ModulePopUpButton'
        cache.field_offsets[(popup_traits, '_inputHandler', 'reference_wrapper')] = 0x50
        cache.cataloged_traits.add(popup_traits)
        cache.field_offsets[(ih_traits, '_focusedItem', 'reference_wrapper')] = 0x40
        cache.cataloged_traits.add(ih_traits)
        cache.cataloged_traits.add(btn_traits)

        popup_node = {'address': popup_disp, 'owner_slot': popup_disp, 'parent': 0, 'kind': 'container', 'own_visible': True, 'name': 'popup', 'path': []}
        btn0_node = {'address': btn0_disp, 'owner_slot': btn0_disp, 'parent': popup_disp, 'kind': 'container', 'own_visible': True, 'name': 'btn0', 'path': [popup_disp]}
        btn1_node = {'address': btn1_disp, 'owner_slot': btn1_disp, 'parent': popup_disp, 'kind': 'container', 'own_visible': True, 'name': 'btn1', 'path': [popup_disp]}
        btn2_node = {'address': btn2_disp, 'owner_slot': btn2_disp, 'parent': popup_disp, 'kind': 'container', 'own_visible': True, 'name': 'btn2', 'path': [popup_disp]}
        popup_obj = {'as3': popup_as3, 'owner_slot': popup_disp, 'traits': popup_traits, 'display': popup_disp, 'own_visible': True}
        btn0_obj = {'as3': btn0_as3, 'owner_slot': ih_ptr + 0x40, 'traits': btn_traits, 'display': btn0_disp, 'own_visible': True}

        from_display_calls: list[int] = []

        class _PopupGraph:
            def __init__(self):
                self.io = io
                self.base = base
                self.nodes = {popup_disp: popup_node, btn0_disp: btn0_node, btn1_disp: btn1_node, btn2_disp: btn2_node}
                self.instances = {}
                self.menu = SimpleNamespace(
                    children=lambda n: [btn0_node, btn1_node, btn2_node] if n['address'] == popup_disp else [],
                    text=lambda _n: '',
                )
            def ensure_catalog(self, *_a):
                return {'containers': ()}
            def instance(self, s, slot, text=False):
                if s == btn0_as3:
                    return btn0_obj
                raise ValueError('unexpected')
            def from_display(self, addr, _slot):
                from_display_calls.append(addr)
                raise AssertionError('O(1) popup jump must not call from_display on sibling buttons')

        with patch('native.hubs.scaleform.focus_popups._extract_focused_node_hit', return_value={'texts': ('Active',), 'toggled': True}):
            hit = _focus_popups._check_hud_popup_focus(
                _PopupGraph(), popup_node, popup_obj, cache=cache,
                section_name='modules', section_label='Modules', popup_label=None,
                handler_field='_inputHandler', short_cls='ModuleManagementPopup',
            )
        self.assertIsNotNone(hit)
        self.assertEqual(hit['texts'], ('Active',))
        self.assertEqual(from_display_calls, [])

    def test_focus_walk_prunes_inactive_panels_before_peeking_tab_title(self):
        nodes = {
            0x10: {'address': 0x10, 'owner_slot': 0x1, 'name': 'content', 'kind': 'container', 'own_visible': True},
            0x20: {'address': 0x20, 'owner_slot': 0x2, 'name': 'instance1040', 'kind': 'container', 'own_visible': True},
        }
        objs = {
            0x10: {'as3': 0x100, 'traits': 1, 'owner_slot': 1, 'display': 0x10, 'class': 'components::Content', 'values': {'_isFocused': False, '_isChildFocused': False}},
            0x20: {'as3': 0x200, 'traits': 2, 'owner_slot': 2, 'display': 0x20, 'class': 'components.panels::MissionManagementNew', 'values': {'_isFocused': False, '_isChildFocused': False}},
        }

        class _WalkGraph:
            def __init__(self):
                self.nodes = nodes
                self.menu = SimpleNamespace(children=lambda n: [nodes[0x20]] if n['address'] == 0x10 else [])
            def from_display(self, addr, _slot):
                return objs[addr]
            def class_name(self, obj):
                return obj['class']
            def value(self, obj, name, _kind):
                if name in obj['values']:
                    return obj['values'][name]
                raise ValueError('missing')

        section_seen: list[tuple[dict, str, str]] = []
        with patch('native.hubs.scaleform.focus_walk._peek_active_panel_tab_title', side_effect=AssertionError('must not peek pruned tab')):
            hit = _focus_walk._walk_focus_tree(
                _WalkGraph(), nodes[0x10], root_class='CockpitExternalPanelApp', section_seen=section_seen,
            )
        self.assertIsNone(hit)
        self.assertEqual(len(section_seen), 1)
        self.assertEqual(section_seen[0][2], 'Transactions')

    def test_focus_list_uses_from_displays_batch_on_live_graph(self):
        base = 0x140000000
        io = _BatchMemIO(base)
        list_disp = 0x500000
        r0, r1, r2 = 0x501000, 0x502000, 0x503000
        r0_as3, r1_as3, r2_as3 = 0x601000, 0x602000, 0x603000
        row_traits = 0x701000
        for d, a in ((r0, r0_as3), (r1, r1_as3), (r2, r2_as3)):
            _pack_display(io, d, list_disp, bidx=0x10)
            _pack_bridge_and_as3(io, d, 0x10, a, row_traits)

        list_node = {'address': list_disp, 'owner_slot': list_disp, 'kind': 'container', 'own_visible': True, 'name': 'list'}
        rows = [
            {'address': r0, 'owner_slot': r0, 'kind': 'container', 'own_visible': True, 'name': 'r0'},
            {'address': r1, 'owner_slot': r1, 'kind': 'container', 'own_visible': True, 'name': 'r1'},
            {'address': r2, 'owner_slot': r2, 'kind': 'container', 'own_visible': True, 'name': 'r2'},
        ]
        list_obj = {'as3': 0x600000, 'owner_slot': list_disp, 'traits': 0x700000, 'display': list_disp}
        cache = UISessionCache(base)
        cache.class_names[row_traits] = 'MarketItem'
        cache.cataloged_traits.add(0x700000)

        class _ListGraph:
            def __init__(self):
                self.io = io
                self.base = base
                self.nodes = {list_disp: list_node, r0: rows[0], r1: rows[1], r2: rows[2]}
                self.instances = {}
                self.menu = SimpleNamespace(children=lambda n: rows if n['address'] == list_disp else [])
            def ensure_catalog(self, *_a):
                return {'containers': ()}
            def from_display(self, addr, _slot):
                if addr == list_disp:
                    return list_obj
                raise AssertionError('must use _from_displays_batch for sibling rows')

        idx = _focus_list._resolve_scrolling_list_index(
            _ListGraph(), rows[2], 'MarketItem', ((list_node, 'VerticleScrollingList'),), cache,
        )
        self.assertEqual(idx, 2)
        self.assertGreater(len(io.read_many_calls), 0)

    def test_focus_extract_single_combobox_prompt_and_gated_map_ui_and_state_specs(self):
        prompt_reads = {'n': 0}
        nodes = {0x10: {'address': 0x10, 'owner_slot': 0x10, 'name': 'combo', 'kind': 'container', 'own_visible': True}}
        obj = {'as3': 0x10010, 'traits': 0x10, 'owner_slot': 0x10, 'display': 0x10, 'class': 'core.components::ComboBox'}

        class _ComboGraph:
            def __init__(self):
                self.nodes = nodes
                self.menu = SimpleNamespace(children=lambda _n: [])
            def value(self, _o, name, _k):
                if name == '_defaultPrompt':
                    prompt_reads['n'] += 1
                    return None
                if name == '_enabled':
                    return True
                raise ValueError('missing')
            def reference(self, *_a, **_kw):
                raise ValueError('missing')

        with use_language('en'):
            hit = _focus_extract._extract_focused_node_hit(
                _ComboGraph(), nodes[0x10], obj, 'core.components::ComboBox',
            )
        self.assertIsNotNone(hit)
        self.assertEqual(prompt_reads['n'], 1)

        # MapUIApp toolbar LHSMenuButton outside panel/popup must NOT call _peek_map_ui_context
        lhs_node = {'address': 0x20, 'owner_slot': 0x20, 'name': 'navBtn', 'kind': 'container', 'own_visible': True}
        lhs_obj = {'as3': 0x10020, 'traits': 0x20, 'owner_slot': 0x20, 'display': 0x20}
        class _MapGraph:
            nodes = {0x20: lhs_node}
            menu = SimpleNamespace(children=lambda _n: [])
            def value(self, *_a):
                raise ValueError('missing')
            def reference(self, *_a, **_kw):
                raise ValueError('missing')

        with patch('native.hubs.scaleform.focus_extract._peek_map_ui_context', side_effect=AssertionError('must be gated')):
            with patch('native.hubs.scaleform.focus_extract._peek_map_button_details', return_value=(('Bookmark',), None)):
                hit_map = _focus_extract._extract_focused_node_hit(
                    _MapGraph(), lhs_node, lhs_obj, 'components::LHSMenuButton', root_class='MapUIApp',
                )
        self.assertEqual(hit_map['texts'], ('Bookmark',))

        # state_specs gating (traits remain source of truth; gate only on text_input/pre-resolved/StationMenu2App)
        self.assertEqual(
            _focus_extract._build_state_specs('InputField', 'MapUIApp', is_text_input=True, extra_toggled=None, extra_expanded=None),
            (('_enabled', 'boolean'),),
        )
        self.assertEqual(
            _focus_extract._build_state_specs('ComboBox', 'OptionScreen2App', is_text_input=False, extra_toggled=True, extra_expanded=False),
            (('_enabled', 'boolean'),),
        )
        self.assertEqual(
            _focus_extract._build_state_specs('CustomWidget', 'Outfitting3App', is_text_input=False, extra_toggled=None, extra_expanded=None),
            (('_enabled', 'boolean'), ('_toggleable', 'boolean'), ('_toggled', 'boolean'), ('_expanded', 'boolean')),
        )
        self.assertIn(
            ('_selectable', 'boolean'),
            _focus_extract._build_state_specs('StationButton', 'StationMenu2App', is_text_input=False, extra_toggled=None, extra_expanded=None),
        )

    def test_outfitting_bfs_cycle_cap_and_hidden_item_stats_scrollpane_fix(self):
        # Cycle in anchor children + hidden itemStatsScrollPane followed by visible itemStats
        sbs = {'address': 0x10, 'owner_slot': 0x10, 'name': 'shopBrowserScreen', 'kind': 'container', 'own_visible': True}
        ib = {'address': 0x20, 'owner_slot': 0x20, 'name': 'infoBox', 'kind': 'container', 'own_visible': True}
        cyc = {'address': 0x21, 'owner_slot': 0x21, 'name': 'wrap', 'kind': 'container', 'own_visible': True}
        hidden_sp = {'address': 0x30, 'owner_slot': 0x30, 'name': 'itemStatsScrollPane', 'kind': 'container', 'own_visible': False}
        vis_stats = {'address': 0x31, 'owner_slot': 0x31, 'name': 'itemStats', 'kind': 'container', 'own_visible': True}
        stat_row = {'address': 0x32, 'owner_slot': 0x32, 'name': 'row', 'kind': 'container', 'own_visible': True}
        stat_lbl = {'address': 0x33, 'owner_slot': 0x33, 'name': 'label', 'kind': 'text', 'own_visible': True}
        stat_val = {'address': 0x34, 'owner_slot': 0x34, 'name': 'value', 'kind': 'text', 'own_visible': True}

        children_map = {
            0x10: [cyc, ib],
            0x21: [sbs],  # deliberate cycle back to anchor!
            0x20: [hidden_sp, vis_stats],
            0x31: [stat_row],
            0x32: [stat_lbl, stat_val],
        }
        texts_map = {0x33: 'Mass', 0x34: '2.5 T'}

        class _OutGraph:
            nodes = {n['address']: n for n in (sbs, ib, cyc, hidden_sp, vis_stats, stat_row, stat_lbl, stat_val)}
            menu = SimpleNamespace(
                children=lambda n: children_map.get(n['address'], []),
                text=lambda n: texts_map[n['address']],
            )
            def from_display(self, addr, _slot):
                return {'as3': addr + 0x1000, 'owner_slot': addr, 'display': addr, 'traits': addr}
            def reference(self, *_a, **_kw):
                raise ValueError('missing')
            def value(self, *_a):
                raise ValueError('missing')

        res = _outfitting._peek_shop_item_details(
            _OutGraph(), ((sbs, 'ShopBrowserScreen'),), include_slot_info=False,
        )
        self.assertEqual(res['stats'], ('Mass: 2.5 T',))

    def test_screens_gate_dead_reads_and_batch_string_fields(self):
        # 1. map_panels skips _icon/_imageStream when _data.iconString resolves
        btn_node = {'address': 0x10, 'owner_slot': 0x10, 'name': 'btn', 'kind': 'container', 'own_visible': True}
        btn_obj = {'as3': 0x100, 'owner_slot': 0x10, 'traits': 0x10, 'display': 0x10}
        class _MapBtnGraph:
            nodes = {0x10: btn_node}
            def from_display(self, *_a):
                return btn_obj
        with patch('native.hubs.scaleform.screens.map_panels._read_dynamic_object_strings', return_value={'iconString': 'BookmarkIcon'}), \
             patch('native.hubs.scaleform.screens.map_panels._read_string_fields_fast', side_effect=AssertionError('must skip')):
            txts, _desc = _map_panels._peek_map_button_details(
                _MapBtnGraph(), (), 'LHSMenuButton', False, btn_obj=btn_obj,
            )
        self.assertEqual(txts, ('Bookmark',))

        # 2. station_services ConfirmationStepperButton gates confirmDisplayTitle/Stepper on non-confirm button
        csb_node = {'address': 0x20, 'owner_slot': 0x20, 'name': 'csb', 'kind': 'container', 'own_visible': True}
        other_btn = {'address': 0x21, 'owner_slot': 0x21, 'name': 'otherBtn', 'kind': 'container', 'own_visible': True}
        with patch('native.hubs.scaleform.screens.station_services._read_refs_or_child_nodes_batch', side_effect=AssertionError('must gate')):
            _sec, out_t, _d = _station_services._peek_station_contact_context(
                SimpleNamespace(nodes={}), other_btn, 'Button', ((csb_node, 'ConfirmationStepperButton'),),
                None, ('Info',), None, None,
            )
        self.assertEqual(out_t, ('Info',))

        # 3. missions_and_codex CabinItem gates labelField/currValue/maxValue/confirmField
        ci_node = {'address': 0x30, 'owner_slot': 0x30, 'name': 'cabinItem', 'kind': 'container', 'own_visible': True}
        slot_btn = {'address': 0x31, 'owner_slot': 0x31, 'name': 'cabinBtn', 'kind': 'container', 'own_visible': True}
        with patch('native.hubs.scaleform.screens.missions_and_codex._read_refs_or_child_texts_batch', side_effect=AssertionError('must gate')):
            out_t2, _d2 = _missions_and_codex._peek_mission_board_context(
                SimpleNamespace(nodes={}), slot_btn, 'Button', ((ci_node, 'CabinItem'),),
                ('Economy Cabin',), None, None,
            )
        self.assertEqual(out_t2, ('Economy Cabin',))

        # 4. death_rebuy batches 11 ImageOptionButton string slots via _read_string_fields_fast
        base = 0x140000000
        io = _BatchMemIO(base)
        btn_d = 0x500000
        btn_s = 0x600000
        btn_tr = 0x700000
        cache = UISessionCache(base)
        cache.cataloged_traits.add(btn_tr)
        for i, fname in enumerate(('_title', '_price', '_warning')):
            off = 0x100 + i * 8
            cache.field_offsets[(btn_tr, fname, 'string_node')] = off
            nn = 0x800000 + i * 0x100
            sa = 0x810000 + i * 0x100
            io.put_u64(btn_s + off, nn)
            _pack_as_string(io, nn, sa, {'_title': 'Sidewinder', '_price': '0 Cr', '_warning': 'Free Starter Ship'}[fname])

        dnode = {'address': btn_d, 'owner_slot': btn_d, 'name': 'freeShip', 'kind': 'container', 'own_visible': True}
        dobj = {'as3': btn_s, 'owner_slot': btn_d, 'traits': btn_tr, 'display': btn_d}
        dgraph = SimpleNamespace(
            io=io, base=base, nodes={btn_d: dnode},
            from_display=lambda *_a: dobj,
            ensure_catalog=lambda *_a: {'containers': ()},
            value=lambda *_a: (_ for _ in ()).throw(ValueError('missing')),
            reference=lambda *_a, **_kw: (_ for _ in ()).throw(ValueError('missing')),
            menu=SimpleNamespace(children=lambda _n: []),
        )
        with use_language('en'):
            _sl, _pl, d_texts, d_desc = _death_rebuy._peek_death_insurance_context(
                dgraph, dnode, 'ImageOptionButton', (), None, None, (), None, cache,
            )
        self.assertIn('Sidewinder', d_texts)
        self.assertIn('0 Cr', d_desc)
        # All 3 string slots read in 3 batched waves (ptrs, headers, payloads)
        self.assertEqual(len(io.read_many_calls), 3)


if __name__ == '__main__':
    unittest.main()
