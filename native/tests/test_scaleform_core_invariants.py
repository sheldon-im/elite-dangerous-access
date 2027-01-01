"""Offline tests for Wave 1 native root manager gate, AS3 dynamic data reader, and focus invariants."""
from __future__ import annotations

import math
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from native.hubs.scaleform import as3_data, dom, focus, focus_extract, labels, root_managers
from native.hubs.scaleform.models import UIFocusSnapshot, UISessionCache
from native.hubs.scaleform.constants import (
    AS3_DYNAMIC_OBJECT_VTABLE_RVA as _AS3_DYNAMIC_OBJECT_VTABLE_RVA,
    AS3_EMPTY_DYNAMIC_TABLE_RVA as _AS3_EMPTY_DYNAMIC_TABLE_RVA,
    BUILD_ID,
)
from elite_access.ui.reader import _DefaultScaleformReader


class _MemoryIO:
    """Minimal synthetic memory reader backing AS3 dynamic object tests."""

    def __init__(self, base: int = 0x140000000) -> None:
        self.base = base
        self.session = SimpleNamespace(build_id=BUILD_ID)
        self.mem: dict[int, bytes] = {}
        self.calls: list[tuple[int, int]] = []

    def put(self, addr: int, data: bytes) -> int:
        self.mem[addr] = data
        return addr

    def read(self, addr: int, size: int, *_args) -> bytes:
        self.calls.append((addr, size))
        for start, blob in self.mem.items():
            if start <= addr and addr + size <= start + len(blob):
                off = addr - start
                return blob[off:off + size]
        raise KeyError(f'unmapped {addr:#x}+{size}')

    def read_many(self, keys) -> tuple[bytes, ...]:
        return tuple(self.read(*k) for k in keys)


def _alloc_string_node(io: _MemoryIO, node_addr: int, data_addr: int, text: str) -> int:
    raw = text.encode('utf-8')
    io.put(data_addr, raw)
    hdr = bytearray(40)
    struct.pack_into('<Q', hdr, 0, data_addr)
    struct.pack_into('<I', hdr, 32, len(raw))
    io.put(node_addr, bytes(hdr))
    return node_addr


def _build_dynamic_obj(io: _MemoryIO, obj_addr: int, base_alloc: int, entries: list[tuple[str, int, bytes]]) -> int:
    table_addr = base_alloc
    cap = 8
    bitmap_size = ((cap + 64) // 64) * 8
    bitmap_addr = table_addr + 0x40
    keys_addr = bitmap_addr + bitmap_size
    vals_addr = keys_addr + cap * 16
    str_cursor = vals_addr + cap * 32

    key_rows = bytearray(cap * 16)
    val_rows = bytearray(cap * 32)
    bits = 0
    for idx, (k, v_kind, v_payload) in enumerate(entries):
        bits |= (1 << idx)
        k_node = _alloc_string_node(io, str_cursor, str_cursor + 0x40, k)
        str_cursor += 0x100
        struct.pack_into('<Q', key_rows, idx * 16 + 8, k_node)
        struct.pack_into('<I', val_rows, idx * 32, v_kind)
        val_rows[idx * 32 + 16:idx * 32 + 16 + len(v_payload)] = v_payload

    thdr = bytearray(64)
    struct.pack_into('<I', thdr, 8, len(entries))
    struct.pack_into('<Q', thdr, 16, bitmap_addr + bitmap_size)
    struct.pack_into('<I', thdr, 24, cap)
    struct.pack_into('<Q', thdr, 32, keys_addr)
    struct.pack_into('<Q', thdr, 40, vals_addr)
    io.put(table_addr, bytes(thdr))
    io.put(bitmap_addr, bits.to_bytes(bitmap_size, 'little'))
    io.put(keys_addr, bytes(key_rows))
    io.put(vals_addr, bytes(val_rows))

    obj_hdr = bytearray(0x38)
    struct.pack_into('<Q', obj_hdr, 0, io.base + _AS3_DYNAMIC_OBJECT_VTABLE_RVA)
    struct.pack_into('<Q', obj_hdr, 0x30, table_addr)
    io.put(obj_addr, bytes(obj_hdr))
    return obj_addr


class _FakeMenu:
    def __init__(self, children_map=None, text_map=None) -> None:
        self._children = children_map or {}
        self._texts = text_map or {}

    def children(self, node):
        return self._children.get(node['address'], ())

    def text(self, node):
        return self._texts.get(node['address'], '')


class _FakeGraph:
    def __init__(self, menu=None, class_map=None, io=None, base=0) -> None:
        self.menu = menu or _FakeMenu()
        self._class_map = class_map or {}
        self.io = io
        self.base = base
        self.nodes = {}

    def class_name(self, item):
        return self._class_map.get(item.get('traits'), 'core.components::Button')

    def from_display(self, addr, _slot):
        return {'as3': addr, 'traits': addr, 'owner_slot': 0, 'display': addr, 'values': {}}

    def value(self, item, name, kind):
        vals = item.get('values') or {}
        return vals.get(name)


class _MemGraph:
    def __init__(self, io: _MemoryIO, slot_map: dict[tuple[int, str, str], int]) -> None:
        self.io = io
        self.base = io.base
        self._slot_map = slot_map

    def ensure_catalog(self, traits: int, _as3: int) -> dict:
        slots = [
            {'name': name, 'storage': storage, 'offset_or_index': off}
            for (tr, name, storage), off in self._slot_map.items()
            if tr == traits
        ]
        return {'containers': [{'slots': slots}]}


class TestRootManagersGate(unittest.TestCase):
    def test_parse_root_gate_reads_locked_and_unsettled(self) -> None:
        inv_meta = {
            'it': 0xABC0, 'inst': 0x4000, 'inst_slot': 0x4008,
            'offsets': {'_numInvalidComponents': 0x40, '_isValidating': 0x44},
        }
        fm = {'lock_glob_offset': 0x50, 'lock_above_offset': 0x58}
        keys, pos = root_managers.build_root_gate_read_keys(fm, 0x2000, 0x1000, inv_meta)
        self.assertEqual(len(keys), 5)
        raws = (
            b'\x00',
            struct.pack('<Q', 0x3000),
            struct.pack('<Q', 0xABC0),
            struct.pack('<i', 2),
            b'\x01',
        )
        parsed = root_managers.parse_root_gate_reads(raws, pos, inv_meta)
        self.assertTrue(parsed['focus_locked'])
        self.assertEqual(parsed['focus_locked_above'], 0x3000)
        self.assertFalse(parsed['root_settled'])

        raws_settled = (
            b'\x00',
            struct.pack('<Q', 0),
            struct.pack('<Q', 0xABC0),
            struct.pack('<i', 0),
            b'\x00',
        )
        parsed_settled = root_managers.parse_root_gate_reads(raws_settled, pos, inv_meta)
        self.assertFalse(parsed_settled['focus_locked'])
        self.assertIsNone(parsed_settled['focus_locked_above'])
        self.assertTrue(parsed_settled['root_settled'])

    def test_find_slot_offsets_uses_as3_catalog_storage_kinds(self) -> None:
        cat = {
            'containers': [{
                'slots': [
                    {'name': '_focusLockedGlobally', 'storage_kind': 1, 'offset_or_index': 0x40},
                    {'name': '_numInvalidComponents', 'storage_kind': 2, 'offset_or_index': 0x44},
                    {'name': '_isValidating', 'storage_kind': 5, 'offset_or_index': 0x48},
                    {'name': '_currentFocus', 'storage_kind': 3, 'offset_or_index': 0x50},
                    {'name': '_focusLockedAbove', 'storage_kind': 4, 'offset_or_index': 0x58},
                ],
            }],
        }
        offs, kinds = root_managers._find_slot_offsets_with_kinds(cat, {
            '_focusLockedGlobally': root_managers._STORAGE_BOOL,
            '_numInvalidComponents': root_managers._STORAGE_INT,
            '_isValidating': root_managers._STORAGE_BOOL,
            '_currentFocus': root_managers._STORAGE_REF,
            '_focusLockedAbove': root_managers._STORAGE_REF,
        })
        self.assertNotIn('_focusLockedGlobally', offs)
        self.assertNotIn('_numInvalidComponents', offs)
        self.assertEqual(offs['_isValidating'], 0x48)
        self.assertEqual(offs['_currentFocus'], 0x50)
        self.assertEqual(offs['_focusLockedAbove'], 0x58)
        self.assertEqual(kinds['_isValidating'], 5)

        cat_u32 = {'containers': [{'slots': [
            {'name': '_numInvalidComponents', 'storage_kind': 7, 'offset_or_index': 0x44},
        ]}]}
        offs_u, kinds_u = root_managers._find_slot_offsets_with_kinds(cat_u32, {
            '_numInvalidComponents': root_managers._STORAGE_INT,
        })
        self.assertEqual(offs_u['_numInvalidComponents'], 0x44)
        self.assertEqual(kinds_u['_numInvalidComponents'], 7)
        inv_meta = {'it': 0xABC0, 'inst': 0x4000, 'inst_slot': 0x4008, 'offsets': offs_u, 'num_invalid_unsigned': True}
        _keys, pos = root_managers.build_root_gate_read_keys({'lock_glob_offset': 0x50}, 0x2000, 0x1000, inv_meta)
        parsed = root_managers.parse_root_gate_reads(
            (b'\x00', struct.pack('<Q', 0xABC0), struct.pack('<I', 3)), pos, inv_meta,
        )
        self.assertFalse(parsed['root_settled'])

    def test_snapshot_signature_excludes_transient_gate_and_ds_context(self) -> None:
        s1 = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name=None, section_label=None, popup_label=None,
            control_name='btn', control_class='Button', texts=('Sidewinder',),
            root_settled=False, ds_context='/a',
        )
        s2 = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name=None, section_label=None, popup_label=None,
            control_name='btn', control_class='Button', texts=('Sidewinder',),
            root_settled=True, ds_context='/b',
        )
        self.assertEqual(s1.signature, s2.signature)
        s3 = UIFocusSnapshot(
            screen_kind='station_service', root_class='ShipShop2App', screen_label='Shipyard',
            section_name=None, section_label=None, popup_label=None,
            control_name='btn', control_class='Button', texts=('Sidewinder',),
            companion_texts=('Quantity: 3',), focus_locked=True,
        )
        self.assertNotEqual(s1.signature, s3.signature)
        rec = s3.to_record()
        self.assertEqual(rec['companion_texts'], ['Quantity: 3'])
        self.assertTrue(rec['focus_locked'])


class TestAs3DynamicObjectReader(unittest.TestCase):
    def test_reads_typed_scalars_strings_and_nested_object(self) -> None:
        io = _MemoryIO()
        nested_addr = _build_dynamic_obj(io, 0x20000, 0x21000, [
            ('transferTime', 2, struct.pack('<i', 420)),
            ('cost', 4, struct.pack('<d', 12500.5)),
        ])
        s_ctx = _alloc_string_node(io, 0x24000, 0x24100, '/StationServices/Limpet')
        s_lbl = _alloc_string_node(io, 0x24200, 0x24300, '<b>Buy Limpets</b>')
        root_addr = _build_dynamic_obj(io, 0x10000, 0x11000, [
            ('context', 0x0a, struct.pack('<Q', s_ctx)),
            ('label', 0x0a, struct.pack('<Q', s_lbl)),
            ('isBundleShip', 1, b'\x01'),
            ('category', 2, struct.pack('<i', 2)),
            ('id', 3, struct.pack('<I', 99)),
            ('ratio', 4, struct.pack('<d', math.nan)),
            ('shipTransferData', 0x0c, struct.pack('<Q', nested_addr)),
        ])
        owner_as3 = 0x30000
        slot_off = 0x60
        io.put(owner_as3 + slot_off, struct.pack('<Q', root_addr))
        graph = _MemGraph(io, {(0x40000, '_data', 'object_pointer'): slot_off})
        item = {'as3': owner_as3, 'owner_slot': 0x30008, 'traits': 0x40000}

        res = as3_data.read_as3_dynamic_object(
            graph, item, '_data', None, UISessionCache(io.base),
            raw_string_keys=('context',), max_depth=2,
        )
        self.assertEqual(res['context'], '/StationServices/Limpet')
        self.assertEqual(res['label'], 'Buy Limpets')
        self.assertTrue(res['isBundleShip'])
        self.assertEqual(res['category'], 2)
        self.assertEqual(res['id'], 99)
        self.assertNotIn('ratio', res)
        self.assertEqual(res['shipTransferData'], {'transferTime': 420, 'cost': 12500.5})

        ctx = as3_data.read_control_data_context(graph, item, UISessionCache(io.base))
        self.assertEqual(ctx['context'], '/StationServices/Limpet')
        self.assertEqual(ctx['label'], 'Buy Limpets')

    def test_fake_dict_fallback_and_empty_table(self) -> None:
        fake_item = {
            'as3': 1, 'traits': 1, 'owner_slot': 0,
            'values': {'_data': {'context': '/Outfitting/Repair', 'label': 'Repair', 'bad': math.inf}},
        }
        ctx = as3_data.read_control_data_context(_FakeGraph(), fake_item)
        self.assertEqual(ctx, {'context': '/Outfitting/Repair', 'label': 'Repair'})

        io = _MemoryIO()
        obj_hdr = bytearray(0x38)
        struct.pack_into('<Q', obj_hdr, 0, io.base + _AS3_DYNAMIC_OBJECT_VTABLE_RVA)
        struct.pack_into('<Q', obj_hdr, 0x30, io.base + _AS3_EMPTY_DYNAMIC_TABLE_RVA)
        io.put(0x50000, bytes(obj_hdr))
        io.put(0x60060, struct.pack('<Q', 0x50000))
        graph = _MemGraph(io, {(0x70000, '_data', 'object_pointer'): 0x60})
        self.assertEqual(
            as3_data.read_as3_dynamic_object(graph, {'as3': 0x60000, 'owner_slot': 0x60008, 'traits': 0x70000}, '_data'),
            {},
        )


class TestDomAndFocusInvariants(unittest.TestCase):
    def test_named_texts_skips_decorative_bg_before_budget(self) -> None:
        bg_nodes = [
            {'address': 100 + i, 'kind': 'container', 'name': 'remoteShipBG', 'own_visible': True, 'owner_slot': 0}
            for i in range(60)
        ]
        ship_txt = {'address': 500, 'kind': 'text', 'name': 'shipName', 'own_visible': True, 'owner_slot': 0}
        root = {'address': 1, 'kind': 'container', 'name': 'card', 'own_visible': True, 'owner_slot': 0}
        menu = _FakeMenu(
            children_map={1: tuple(bg_nodes) + (ship_txt,)},
            text_map={500: 'Anaconda'},
        )
        res = dom._collect_named_texts(_FakeGraph(menu=menu), root, max_nodes=10)
        self.assertEqual(res, [('shipName', 'Anaconda')])

    def test_icon_normalization_and_back_label(self) -> None:
        self.assertEqual(labels._normalize_icon_label('icons.Exit_26px'), 'Back')
        self.assertEqual(labels._normalize_icon_label('RestockLimpetsIcon_32px'), 'Restock Limpets')
        self.assertEqual(labels.CONTROL_FALLBACK_LABELS['_back'], 'Back')
        item = {'as3': 1, 'traits': 1, 'values': {'_iconFrame': 'icons.Exit_26px'}}
        self.assertEqual(dom._label_from_slot_metadata(_FakeGraph(), item, None), 'Back')

    def test_interactive_button_never_gets_no_items(self) -> None:
        btn = {'address': 10, 'kind': 'container', 'name': 'catTab', 'own_visible': True, 'owner_slot': 0}
        anc = {'address': 20, 'kind': 'container', 'name': 'AdvancedMaintenanceLayout', 'own_visible': True, 'owner_slot': 0}
        graph = _FakeGraph(menu=_FakeMenu(children_map={20: (btn,), 10: ()}))
        hit = focus_extract._extract_focused_node_hit(
            graph, btn, {'as3': 10, 'traits': 10, 'owner_slot': 0, 'values': {}},
            'components::CategoryTabButton',
            root_class='StationContactApp',
            section_name='AdvancedMaintenanceLayout',
            section_label='Advanced Maintenance',
            ancestors=((anc, 'components::AdvancedMaintenanceLayout'),),
        )
        self.assertIsNotNone(hit)
        self.assertNotIn('No items', hit['texts'])
        self.assertNotIn('항목 없음', hit['texts'])

    def test_data_context_hook_populates_ds_context(self) -> None:
        btn = {'address': 11, 'kind': 'container', 'name': 'svcBtn', 'own_visible': True, 'owner_slot': 0}
        obj = {'as3': 11, 'traits': 11, 'owner_slot': 0, 'values': {'_data': {'context': '/Station/Limpets'}}}
        hit = focus_extract._extract_focused_node_hit(
            _FakeGraph(), btn, obj, 'components::CategoryTabButton',
            root_class='StationContactApp',
            section_name='AdvancedMaintenanceLayout',
            section_label='Advanced Maintenance',
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit['ds_context'], '/Station/Limpets')

    def test_focus_never_drops_description_only_snapshot_and_promotes_it(self) -> None:
        class _FakeSession:
            game = {'pid': 1, 'creation': 1, 'path': 'C:\\Games\\EliteDangerous64.exe'}
            build_id = BUILD_ID
            module_base = 0x140000000
            supports_fast_packet = False

            def begin(self, *_a, **_kw):
                pass

        fake_hit = {
            'section_name': None, 'section_label': None, 'popup_label': None,
            'control_name': 'card', 'control_class': 'ShipItem',
            'texts': (), 'description': 'Remote ship at Jameson Memorial',
            'focused_index': None, 'enabled': True, 'toggled': None, 'expanded': None,
            'is_text_input': False, 'input_value': None, 'is_editing': False,
            'slot_id': None, 'is_wait_state': False, 'map_focus_meta': None,
            'companion_texts': (), 'focus_locked': False, 'ds_context': None, 'root_settled': True,
        }
        fake_chosen = (1, 'ShipShop2App', 'station_service', 'Shipyard', _FakeGraph(), {'root': '0x100'}, {'as3': 1})
        with patch.object(focus, '_select_active_root', return_value=fake_chosen), \
             patch.object(focus, '_read_focus_via_focus_manager', return_value=fake_hit), \
             patch.object(focus, '_finish_packet', return_value={'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 1}):
            snap = focus.read_active_ui_focus(_FakeSession(), game=_FakeSession.game, cache=UISessionCache(0x140000000))
        self.assertIsNotNone(snap)
        self.assertEqual(snap.texts, ('Remote ship at Jameson Memorial',))
        self.assertIsNone(snap.description)
        self.assertTrue(snap.root_settled)

    def test_focus_manager_attach_gate_preserves_locked_and_unsettled_over_extract_defaults(self) -> None:
        from native.hubs.scaleform import focus_manager as fm_mod

        base = 0x140000000
        io = _MemoryIO(base)
        holder, root_disp = 0x200000, 0x300000
        fm_cls, fm_it, fm_inst = 0x600000, 0x620000, 0x610000
        inv_it, inv_inst = 0x720000, 0x710000
        foc_as3, foc_disp, lock_above = 0x800000, 0x810000, 0x820000
        io.put(fm_cls + 0x58, struct.pack('<Q', fm_inst))
        io.put(fm_inst + 0x28, struct.pack('<Q', fm_it))
        io.put(fm_inst + 0x188, struct.pack('<Q', foc_as3))
        io.put(fm_inst + 0x190, b'\x01')
        io.put(fm_inst + 0x198, struct.pack('<Q', lock_above))
        io.put(inv_inst + 0x28, struct.pack('<Q', inv_it))
        io.put(inv_inst + 0x40, struct.pack('<i', 2))
        io.put(inv_inst + 0x44, b'\x01')

        class _Session:
            supports_read_batch = True

        io.session = _Session()
        foc_obj = {'as3': foc_as3, 'traits': 0x900000, 'owner_slot': 0, 'display': foc_disp, 'own_visible': True, 'values': {'_isFocused': True}}
        foc_node = {'address': foc_disp, 'owner_slot': 0, 'kind': 'container', 'name': 'cancelButton', 'own_visible': True, 'parent': root_disp, 'path': []}

        class _FMGraph:
            def __init__(self):
                self.io = io
                self.base = base
                self.nodes = {foc_disp: foc_node}

            def instance(self, _ptr, _slot):
                return foc_obj

            def class_name(self, _item):
                return 'core.components::Button'

            def value(self, item, name, _kind):
                return item.get('values', {}).get(name)

        cache = UISessionCache(base)
        cache.focus_managers[holder] = {
            'root_display': root_disp, 'fm_cls': fm_cls, 'fm_cls_slot': 0x600008, 'fm_it': fm_it,
            'inst_offset': 0x58, 'cf_offset': 0x188, 'fm_inst': fm_inst,
            'lock_glob_offset': 0x190, 'lock_above_offset': 0x198,
        }
        cache.root_managers[holder] = {
            'root_display': root_disp, 'focus_manager': cache.focus_managers[holder],
            'invalidation_manager': {
                'it': inv_it, 'inst': inv_inst, 'inst_slot': 0x700008,
                'offsets': {'_numInvalidComponents': 0x40, '_isValidating': 0x44},
            },
        }
        with patch.object(fm_mod, '_resolve_ancestors_fast', return_value=((), None, None, None, None)):
            hit = fm_mod._read_focus_via_focus_manager(
                _FMGraph(), chain={'holder': hex(holder), 'root': hex(root_disp)},
                root={'as3': 0x400000, 'traits': 0x500000, 'display': root_disp},
                root_class='StationContactApp', cache=cache,
            )
        self.assertIsNotNone(hit)
        self.assertTrue(hit['focus_locked'])
        self.assertEqual(hit['focus_locked_above'], lock_above)
        self.assertFalse(hit['root_settled'])


class TestReaderDsContextResolution(unittest.TestCase):
    def test_lazy_ds_context_packet_lifecycle_and_no_negative_cache_on_none(self) -> None:
        from pathlib import Path
        from types import SimpleNamespace

        reader = _DefaultScaleformReader(Path('.'))
        events: list[str] = []
        calls = []
        return_none = [True]

        class _PacketSession:
            supports_fast_packet = True
            packet_id = None

            def begin(self, _req, _ms, *, fast=False):
                self.packet_id = 1
                events.append(f'begin:{fast}')

            def end_retry(self):
                events.append('end')
                self.packet_id = None
                return {'validated': True}

            def discard(self):
                events.append('discard')
                self.packet_id = None

        sess = _PacketSession()

        class _FakeDS:
            def read_subtrees(self, session, _game, specs):
                assert session.packet_id is not None, 'read_subtrees called without active packet'
                calls.append(specs)
                if return_none[0]:
                    return None
                return ['/Station'], {'/Station/Limpets': {'label': '$LimpetTitle;'}}

        class _FakeHub:
            datastore = _FakeDS()

            def translate(self, session, _g, raw):
                assert session.packet_id is not None, 'translate called without active packet'
                return 'Limpet Drones' if raw == '$LimpetTitle;' else ''

        reader._ensure_session = lambda _ctx: (sess, None)
        reader._ensure_root_hub = lambda: _FakeHub()
        ctx = SimpleNamespace(pid=1, creation=1, executable='e', build_id='b')

        self.assertEqual(reader.resolve_ds_context_label(ctx, '/Station/Limpets', root_class='StationContactApp'), ())
        self.assertEqual(events, ['begin:True', 'end'])
        return_none[0] = False
        self.assertEqual(reader.resolve_ds_context_label(ctx, '/Station/Limpets', root_class='StationContactApp'), ('Limpet Drones',))
        self.assertEqual(reader.resolve_ds_context_label(ctx, '/Station/Limpets', root_class='StationContactApp'), ('Limpet Drones',))
        self.assertEqual(len(calls), 2)
        reader.resolve_ds_context_label(ctx, '/Station/Limpets', root_class='ShipShop2App')
        self.assertEqual(len(calls), 3)
        self.assertEqual(reader.resolve_ds_context_label(ctx, 'relative/path', root_class='ShipShop2App'), ())

    def test_lazy_ds_context_empty_validated_miss_expires_after_ttl(self) -> None:
        from pathlib import Path
        from types import SimpleNamespace

        reader = _DefaultScaleformReader(Path('.'))
        calls = []
        clock = [100.0]
        hydrated = [False]

        class _PacketSession:
            supports_fast_packet = False
            packet_id = None

            def begin(self, _req, _ms):
                self.packet_id = 1

            def end_retry(self):
                self.packet_id = None
                return {'validated': True}

            def discard(self):
                self.packet_id = None

        class _FakeDS:
            def read_subtrees(self, _session, _game, specs):
                calls.append(specs)
                if not hydrated[0]:
                    return ['/Station'], {}
                return ['/Station'], {'/Station/Limpets': {'label': 'Limpet Drones'}}

        class _FakeHub:
            datastore = _FakeDS()

            def translate(self, _s, _g, raw):
                return raw

        reader._ensure_session = lambda _ctx: (_PacketSession(), None)
        reader._ensure_root_hub = lambda: _FakeHub()
        ctx = SimpleNamespace(pid=1, creation=1, executable='e', build_id='b')

        with patch('elite_access.ui.reader.time.monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(reader.resolve_ds_context_label(ctx, '/Station/Limpets', root_class='StationContactApp'), ())
            # Within 500ms TTL: cached miss avoids tight-looping DataStore.
            clock[0] = 100.2
            hydrated[0] = True
            self.assertEqual(reader.resolve_ds_context_label(ctx, '/Station/Limpets', root_class='StationContactApp'), ())
            self.assertEqual(len(calls), 1)
            # After 500ms TTL: re-reads and caches the hydrated positive label.
            clock[0] = 100.6
            self.assertEqual(reader.resolve_ds_context_label(ctx, '/Station/Limpets', root_class='StationContactApp'), ('Limpet Drones',))
            self.assertEqual(len(calls), 2)
            self.assertEqual(reader.resolve_ds_context_label(ctx, '/Station/Limpets', root_class='StationContactApp'), ('Limpet Drones',))
            self.assertEqual(len(calls), 2)

    def test_polling_unresolvable_ds_context_promotes_sole_description(self) -> None:
        import threading
        from types import SimpleNamespace
        from elite_access.ui.polling import PollingMixin

        class _FakeProvider(PollingMixin):
            IDLE_POLL_SECONDS = 0.05
            HELD_SCROLL_POLL_SECONDS = 0.05
            ABSENT_POLL_SECONDS = 0.05
            SETTLE_POLL_SECONDS = 0.01
            SUBMENU_TRANSITION_POLL_SECONDS = 0.01
            COMPASS_POLL_SECONDS = 0.02
            EMPTY_SECTION_MAX_DEFERS = 2

            def __init__(self):
                self.project = '.'
                self._lock = threading.Lock()
                self._cancel = threading.Event()
                self._host_stop = None
                self._wake = threading.Event()
                self._input_gate = None
                self._reader_factory = lambda _p: _FakeReader()
                self._reader = None
                self._paused_for_dashboard = False
                self._input_epoch_seen = 0
                self._gui_focus = 5
                self._gui_focus_epoch = 1
                self._compass_streaming = False
                self._compass_callback = None
                self._hud_monitor_enabled = False
                self._hud_monitor_callback = None
                self._hud_monitor_interval_s = 1.0
                self._hud_monitor_topic = 'all'
                self._sc_monitor_enabled = False
                self._sc_monitor_callback = None
                self._sc_monitor_interval_s = 1.0
                self._sc_last_log_index = None
                self._orbital_monitor_enabled = False
                self._orbital_monitor_callback = None
                self._orbital_monitor_interval_s = 1.0
                self._docking_monitor_enabled = False
                self._docking_monitor_callback = None
                self._docking_monitor_interval_s = 1.0
                self._cs_monitor_enabled = False
                self._cs_monitor_callback = None
                self._cs_monitor_interval_s = 1.0
                self._cs_monitor_read_combat = False
                self._collision_monitor_enabled = False
                self._collision_monitor_callback = None
                self._collision_monitor_interval_s = 1.0
                self._radar_monitor_enabled = False
                self._radar_monitor_callback = None
                self._radar_monitor_interval_s = 1.0
                self._cockpit_ui_absent_confirmed = False
                self._context = SimpleNamespace(pid=1, creation=1, executable='e', build_id='b')
                self._owned_handle = None
                self._focus_read_count = 0
                self._focus_poll_seq = 0
                self._focus_refresh_requested = True
                self._focus_refresh_done = threading.Event()
                self._absent_streak = 0
                self._settle_retries = 0
                self._transition_confirm_pending = False
                self._last_ui_root_class = None
                self._outfitting_header_announced = False
                self._last_outfitting_header_text = None
                self._reason = self._last_observed_reason = ''
                self._error_type = None
                self._proof = None
                self.published = []

            def _host(self):
                pass

            def _poll_native_status_and_requests(self, *_a):
                return False

            def _sync_input_locked(self):
                pass

            def _poll_cockpit_monitors(self, *_a):
                return False

            def _clear_live_locked(self, *, keep_history=False):
                pass

            def _publish(self, snapshot, *_a, **_kw):
                self.published.append(snapshot)
                return True

            def _wait_slice(self, _epoch, _delay, **_kw):
                self._cancel.set()

        snap = UIFocusSnapshot(
            screen_kind='station_service', root_class='StationContactApp', screen_label='Station Facilities',
            section_name=None, section_label=None, popup_label=None,
            control_name='limpetBtn', control_class='Button', texts=(),
            description='Restock limpets here', ds_context='/Station/Missing',
        )

        class _FakeReader:
            def read_focus(self, *_a, **_kw):
                return snap, 1

            def resolve_ds_context_label(self, *_a, **_kw):
                return ()

            def close(self):
                return SimpleNamespace(complete=True)

        prov = _FakeProvider()
        prov._run()
        self.assertEqual(len(prov.published), 1)
        self.assertEqual(prov.published[0].texts, ('Restock limpets here',))
        self.assertIsNone(prov.published[0].description)

    def test_polling_unresolvable_ds_context_uses_absent_path_and_sleeps(self) -> None:
        import threading
        from types import SimpleNamespace
        from elite_access.ui.polling import PollingMixin

        class _FakeProvider(PollingMixin):
            ABSENT_POLL_SECONDS = 0.05
            SETTLE_POLL_SECONDS = 0.01
            COMPASS_POLL_SECONDS = 0.02

            def __init__(self):
                self.project = '.'
                self._lock = threading.Lock()
                self._cancel = threading.Event()
                self._host_stop = None
                self._wake = threading.Event()
                self._input_gate = None
                self._reader_factory = lambda _p: _FakeReader()
                self._reader = None
                self._paused_for_dashboard = False
                self._input_epoch_seen = 0
                self._gui_focus = 5
                self._gui_focus_epoch = 1
                self._compass_streaming = False
                self._compass_callback = None
                self._hud_monitor_enabled = False
                self._hud_monitor_callback = None
                self._hud_monitor_interval_s = 1.0
                self._hud_monitor_topic = 'all'
                self._sc_monitor_enabled = False
                self._sc_monitor_callback = None
                self._sc_monitor_interval_s = 1.0
                self._sc_last_log_index = None
                self._orbital_monitor_enabled = False
                self._orbital_monitor_callback = None
                self._orbital_monitor_interval_s = 1.0
                self._docking_monitor_enabled = False
                self._docking_monitor_callback = None
                self._docking_monitor_interval_s = 1.0
                self._cs_monitor_enabled = False
                self._cs_monitor_callback = None
                self._cs_monitor_interval_s = 1.0
                self._cs_monitor_read_combat = False
                self._collision_monitor_enabled = False
                self._collision_monitor_callback = None
                self._collision_monitor_interval_s = 1.0
                self._radar_monitor_enabled = False
                self._radar_monitor_callback = None
                self._radar_monitor_interval_s = 1.0
                self._cockpit_ui_absent_confirmed = False
                self._context = SimpleNamespace(pid=1, creation=1, executable='e', build_id='b')
                self._owned_handle = None
                self._focus_read_count = 0
                self._focus_poll_seq = 0
                self._focus_refresh_requested = True
                self._focus_refresh_done = threading.Event()
                self._absent_streak = 0
                self._settle_retries = 0
                self._last_ui_root_class = None
                self._reason = self._last_observed_reason = ''
                self._error_type = None
                self._proof = None
                self.wait_calls = []

            def _host(self):
                pass

            def _poll_native_status_and_requests(self, *_a):
                return False

            def _sync_input_locked(self):
                pass

            def _poll_cockpit_monitors(self, *_a):
                return False

            def _clear_live_locked(self, *, keep_history=False):
                pass

            def _wait_slice(self, _epoch, delay, **_kw):
                self.wait_calls.append((delay, self._reason, self._focus_refresh_done.is_set(), self._focus_refresh_requested))
                self._cancel.set()

        snap = UIFocusSnapshot(
            screen_kind='station_service', root_class='StationContactApp', screen_label='Station Facilities',
            section_name=None, section_label=None, popup_label=None,
            control_name='mysteryBtn', control_class='Button', texts=(), ds_context='/Station/Missing',
        )

        class _FakeReader:
            def read_focus(self, *_a, **_kw):
                return snap, 1

            def resolve_ds_context_label(self, *_a, **_kw):
                return ()

            def close(self):
                return SimpleNamespace(complete=True)

        prov = _FakeProvider()
        prov._run()
        self.assertTrue(prov.wait_calls)
        delay, reason_at_wait, done_at_wait, req_at_wait = prov.wait_calls[0]
        self.assertGreater(delay, 0)
        self.assertEqual(reason_at_wait, 'no_active_ui')
        self.assertTrue(done_at_wait)
        self.assertFalse(req_at_wait)


if __name__ == '__main__':
    unittest.main()
