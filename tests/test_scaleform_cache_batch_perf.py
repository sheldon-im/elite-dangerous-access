"""Offline regression & performance tests for PR 1 (Scaleform cache & batch core)."""
from __future__ import annotations

import struct
import unittest

from elite_access.native_client import NativeReadError
from native.hubs.scaleform.as3_catalog import catalog_slots
from native.collector.packet_session import Limits
from native.hubs.scaleform.constants import AS3_DYNAMIC_OBJECT_VTABLE_RVA as _AS3_DYNAMIC_OBJECT_VTABLE_RVA, BUILD_ID, VT
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.scaleform.memory import (
    _bulk_cache_catalog,
    _cached_class_name,
    _from_displays_batch,
    _read_dynamic_object_strings,
    _read_references_fast,
    _resolve_slot_offset,
)
from native.hubs.scaleform.models import UIReadAborted, UISessionCache


class _CatalogBatchFixture:
    """Synthetic AS3 slot-catalog memory fixture supporting bounded read and read_many."""

    def __init__(self, slot_count: int = 80) -> None:
        self.data = bytearray(0x40000)
        self.instance = 0x1000
        self.traits = 0x2000
        self.owner = 0x800
        self.rows_addr = 0x10000
        self.slot_count = slot_count
        self.serial_reads: list[tuple[int, int, int, int, int]] = []
        self.batch_calls: list[tuple[tuple[int, int, int, int, int], ...]] = []
        self.on_read = None

        self.pack(self.owner, '<Q', self.instance)
        self.pack(self.instance + 0x28, '<Q', self.traits)
        self.pack(self.traits + 0x28, '<4Q', 0, 0, self.rows_addr, slot_count)
        for idx in range(slot_count):
            row_addr = self.rows_addr + idx * 64
            node_addr = 0x20000 + idx * 64
            text_addr = 0x30000 + idx * 64
            name = f'field_{idx:03d}'
            encoded = name.encode('utf-8')
            self.pack(row_addr, '<QqIi', node_addr, -1, 5 << 6, 0x100 + idx)
            self.pack(node_addr, '<Q', text_addr)
            self.pack(node_addr + 32, '<I', len(encoded))
            self.data[text_addr:text_addr + len(encoded)] = encoded

    def pack(self, address: int, fmt: str, *values) -> None:
        struct.pack_into(fmt, self.data, address, *values)

    def read(self, address: int, size: int, slot: int, owner: int, span: int) -> bytes:
        req = (address, size, slot, owner, span)
        self.serial_reads.append(req)
        if callable(self.on_read):
            self.on_read(req)
        if struct.unpack_from('<Q', self.data, slot)[0] != owner:
            raise RuntimeError('owner_anchor_mismatch')
        if not 0 < size <= 4096 or address < owner or address + size > owner + span:
            raise AssertionError(f'unbounded read: {req}')
        return bytes(self.data[address:address + size])

    def read_many(self, keys) -> tuple[bytes, ...]:
        keys = tuple(keys)
        self.batch_calls.append(keys)
        out = []
        for req in keys:
            address, size, slot, owner, span = req
            if callable(self.on_read):
                self.on_read(req)
            if struct.unpack_from('<Q', self.data, slot)[0] != owner:
                raise RuntimeError('owner_anchor_mismatch')
            if not 0 < size <= 4096 or address < owner or address + size > owner + span:
                raise AssertionError(f'unbounded batch read: {req}')
            out.append(bytes(self.data[address:address + size]))
        return tuple(out)


class _ScaleformMemoryFixture:
    """Synthetic Scaleform DisplayObject + AS3 dynamic object fixture."""

    def __init__(self) -> None:
        self.base = 0x140000000
        self.session = type('_Sess', (), {'build_id': BUILD_ID})()
        self.limits = Limits()
        self.data = bytearray(0x40000)
        self.serial_reads: list[tuple[int, int, int, int, int]] = []
        self.batch_calls: list[tuple[tuple[int, int, int, int, int], ...]] = []
        self.abort_flag = False

    def pack(self, address: int, fmt: str, *values) -> None:
        struct.pack_into(fmt, self.data, address, *values)

    def put_bytes(self, address: int, raw: bytes) -> None:
        self.data[address:address + len(raw)] = raw

    def put_string_node(self, node_addr: int, text_addr: int, text: str) -> None:
        raw = text.encode('utf-8')
        self.pack(node_addr, '<Q', text_addr)
        self.pack(node_addr + 32, '<I', len(raw))
        self.put_bytes(text_addr, raw)

    def make_display_container(
        self,
        disp_addr: int,
        owner_slot: int,
        *,
        parent: int,
        as3_addr: int,
        traits_addr: int,
        visible: bool = True,
        bridge_index: int = 0x40,
        vtable_rva: int | None = None,
    ) -> None:
        self.pack(owner_slot, '<Q', disp_addr)
        self.pack(disp_addr, '<Q', self.base + (VT['container'] if vtable_rva is None else vtable_rva))
        self.pack(disp_addr + 0x38, '<Q', parent)
        flags = (0x4000 if visible else 0) | (bridge_index << 24)
        self.pack(disp_addr + 0x6a, '<I', flags)
        if bridge_index:
            iface = disp_addr + bridge_index * 4
            self.pack(iface, '<Q', self.base + VT['movieclip_bridge'])
            self.pack(iface + 16, '<Q', as3_addr)
            self.pack(iface + 24, '<Q', disp_addr)
        if as3_addr:
            self.pack(as3_addr, '<Q', self.base + 0x04ec3fe0)
            self.pack(as3_addr + 0x28, '<Q', traits_addr)
            self.pack(as3_addr + 0x88, '<Q', disp_addr)

    def read(self, address: int, size: int, slot: int, owner: int, span: int) -> bytes:
        req = (address, size, slot, owner, span)
        self.serial_reads.append(req)
        if struct.unpack_from('<Q', self.data, slot)[0] != owner:
            raise ValueError('owner_anchor_mismatch')
        if not 0 < size <= 4096 or address < owner or address + size > owner + span:
            raise AssertionError(f'unbounded read: {req}')
        return bytes(self.data[address:address + size])

    def read_many(self, keys) -> tuple[bytes, ...]:
        keys = tuple(keys)
        self.batch_calls.append(keys)
        out = []
        for req in keys:
            address, size, slot, owner, span = req
            if struct.unpack_from('<Q', self.data, slot)[0] != owner:
                raise ValueError('owner_anchor_mismatch')
            if not 0 < size <= 4096 or address < owner or address + size > owner + span:
                raise AssertionError(f'unbounded batch read: {req}')
            out.append(bytes(self.data[address:address + size]))
        return tuple(out)

    def _check_abort(self) -> None:
        if self.abort_flag:
            raise UIReadAborted()


class ScaleformCacheAndBatchPerfTests(unittest.TestCase):
    def test_h3_scoped_trait_invalidation_keeps_unaffected_holders_warm(self):
        cache = UISessionCache(0x140000000)

        # Simulate root discovery order: root _cached_class_name runs BEFORE set_resource_class.
        class _FakeGraph:
            def __init__(self) -> None:
                self.nodes = {
                    0x10000: {'address': 0x10000, 'parent': 0x9000},  # menu root (stage 0x9000)
                    0x10100: {'address': 0x10100, 'parent': 0x10000},  # menu child
                    0x20000: {'address': 0x20000, 'parent': 0x9100},  # spinner root
                }
                self.names = {
                    0xA001: 'StationMenu2App',
                    0xA002: 'StationButton',
                    0xB001: 'LoadingSpinnerApp',
                }
                self.catalogs = {
                    0xA001: {'containers': [{'slots': [{'name': 'isOpen', 'storage': 'boolean', 'offset_or_index': 0x90}]}]},
                    0xA002: {'containers': [{'slots': [{'name': '_isFocused', 'storage': 'boolean', 'offset_or_index': 0x98}]}]},
                    0xB001: {'containers': [{'slots': [{'name': 'isOpen', 'storage': 'boolean', 'offset_or_index': 0x90}]}]},
                }

            def class_name(self, item: dict) -> str:
                tr = item['traits']
                if tr == 0xB002:
                    raise ValueError('classname_traits_type_unverified')
                if tr == 0xA003:
                    raise ValueError('classname_traits_type_unverified')
                return self.names[tr]

            def ensure_catalog(self, traits: int, _as3: int) -> dict:
                return self.catalogs[traits]

        g = _FakeGraph()
        menu_root_item = {'as3': 0x1001, 'traits': 0xA001, 'display': 0x10000}
        menu_child_item = {'as3': 0x1002, 'traits': 0xA002, 'display': 0x10100}
        menu_unqual_item = {'as3': 0x1003, 'traits': 0xA003, 'display': 0x10100}
        spinner_root_item = {'as3': 0x2001, 'traits': 0xB001, 'display': 0x20000}
        spinner_unqual_item = {'as3': 0x2002, 'traits': 0xB002, 'display': 0x20000}

        # Menu root classified first, then registered with holder 0xH1 = 0x5000.
        self.assertEqual(_cached_class_name(g, menu_root_item, cache), 'StationMenu2App')
        cache.set_resource_class(0x100, 'StationMenu2App', 0x10000, holder_addr=0x5000)
        self.assertEqual(_resolve_slot_offset(g, menu_root_item, 'isOpen', 'boolean', cache), 0x90)
        self.assertEqual(_cached_class_name(g, menu_child_item, cache), 'StationButton')
        self.assertEqual(_resolve_slot_offset(g, menu_child_item, '_isFocused', 'boolean', cache), 0x98)
        with self.assertRaisesRegex(ValueError, 'classname_traits_type_unverified'):
            _cached_class_name(g, menu_unqual_item, cache)

        # Spinner root classified and registered with holder 0xH2 = 0x6000.
        self.assertEqual(_cached_class_name(g, spinner_root_item, cache), 'LoadingSpinnerApp')
        cache.set_resource_class(0x200, 'LoadingSpinnerApp', 0x20000, holder_addr=0x6000)
        self.assertEqual(_resolve_slot_offset(g, spinner_root_item, 'isOpen', 'boolean', cache), 0x90)
        with self.assertRaisesRegex(ValueError, 'classname_traits_type_unverified'):
            _cached_class_name(g, spinner_unqual_item, cache)

        # Populate FocusManager, ancestor_chains, active_root_fast, and an untagged trait.
        cache.focus_managers[0x5000] = {'fm_cls': 0x5555}
        cache.focus_managers[0x6000] = {'fm_cls': 0x6666}
        cache.ancestor_chains[(0x5000, 0x10100)] = {'entries': []}
        cache.ancestor_chains[(0x6000, 0x20000)] = {'entries': []}
        cache.active_root_fast = {'chosen': {'cls': 'StationMenu2App'}}
        cache.class_names[0xDEAD] = 'UntaggedTempApp'
        _bulk_cache_catalog(0xDEAD, {'containers': [{'slots': [{'name': 'x', 'storage': 'boolean', 'offset_or_index': 0x90}]}]}, cache)

        # Unload LoadingSpinnerApp -> prune_resources + invalidate_traits() scopes eviction to 0x6000 + untagged.
        self.assertTrue(cache.prune_resources({0x100}))
        cache.invalidate_traits()

        self.assertIsNone(cache.active_root_fast)
        self.assertIn(0xA001, cache.class_names)
        self.assertIn(0xA002, cache.class_names)
        self.assertIn(0xA003, cache.unqualified_traits)
        self.assertIn((0xA001, 'isOpen', 'boolean'), cache.field_offsets)
        self.assertIn((0xA002, '_isFocused', 'boolean'), cache.field_offsets)
        self.assertIn(0xA001, cache.cataloged_traits)
        self.assertIn(0xA002, cache.cataloged_traits)
        self.assertIn(0x5000, cache.focus_managers)
        self.assertIn((0x5000, 0x10100), cache.ancestor_chains)

        # Evicted holder and untagged entries must be cleared.
        self.assertNotIn(0xB001, cache.class_names)
        self.assertNotIn(0xB002, cache.unqualified_traits)
        self.assertNotIn((0xB001, 'isOpen', 'boolean'), cache.field_offsets)
        self.assertNotIn(0xB001, cache.cataloged_traits)
        self.assertNotIn(0x6000, cache.focus_managers)
        self.assertNotIn((0x6000, 0x20000), cache.ancestor_chains)
        self.assertNotIn(0xDEAD, cache.class_names)
        self.assertNotIn((0xDEAD, 'x', 'boolean'), cache.field_offsets)
        self.assertNotIn(0xDEAD, cache.cataloged_traits)

        # Direct invalidate_traits() with no pending scoped set must still fail closed and clear all.
        cache.invalidate_traits()
        self.assertEqual(cache.class_names, {})
        self.assertEqual(cache.unqualified_traits, set())
        self.assertEqual(cache.field_offsets, {})
        self.assertEqual(cache.cataloged_traits, set())
        self.assertEqual(cache.focus_managers, {})
        self.assertEqual(cache.ancestor_chains, {})

        # Unscoped resource (holder_addr=None) must also fail closed to full clear when evicted.
        cache.set_resource_class(0x100, 'StationMenu2App', 0x10000, holder_addr=0x5000)
        cache.set_resource_class(0x300, 'LegacyApp', 0x30000, holder_addr=None)
        self.assertEqual(_cached_class_name(g, menu_root_item, cache), 'StationMenu2App')
        self.assertTrue(cache.prune_resources({0x100}))
        cache.invalidate_traits()
        self.assertEqual(cache.class_names, {})

    def test_h5_catalog_slots_batches_respects_wire_limit_and_8b_4b_recheck(self):
        mem = _CatalogBatchFixture(slot_count=80)
        cat = catalog_slots(
            mem.read,
            build_id=BUILD_ID,
            instance=mem.instance,
            instance_owner_slot=mem.owner,
            traits=mem.traits,
            _slot_name_full_header_nodes=frozenset(),
            read_many=mem.read_many,
        )
        self.assertEqual(cat['total_slots'], 80)
        self.assertEqual(cat['containers'][0]['slots'][0]['name'], 'field_000')
        self.assertEqual(cat['containers'][0]['slots'][-1]['name'], 'field_079')
        # Serial reads are only for instance+0x28, container header, and final checks (<= 4).
        self.assertLessEqual(len(mem.serial_reads), 4)
        self.assertGreaterEqual(len(mem.batch_calls), 4)

        # Enforce <= 64 items, <= 262144 bytes, and <= 3960 wire line chars on every batch.
        seen_header_keys: list[tuple[int, int, int, int, int]] = []
        for batch in mem.batch_calls:
            self.assertLessEqual(len(batch), 64)
            self.assertLessEqual(sum(k[1] for k in batch), 262144)
            wire = 'read_batch ' + ' '.join(f'{k[0]:#x}:{k[1]}:{k[2]:#x}:{k[3]:#x}:{k[4]:#x}' for k in batch)
            self.assertLessEqual(len(wire), 3960)
            seen_header_keys.extend(batch)

        # Preserved 8B+4B contract for name_fields_only=True (never contiguous 40B span across +0x18).
        self.assertEqual(seen_header_keys.count((0x20000, 8, mem.rows_addr, 0x20000, 40)), 2)
        self.assertEqual(seen_header_keys.count((0x20020, 4, mem.rows_addr, 0x20000, 40)), 2)
        self.assertFalse(any(addr == 0x20000 and size == 40 for addr, size, *_ in seen_header_keys))

        # Unconsumed byte at +0x18 changing mid-catalog must NOT raise when name_fields_only=True.
        mem_ok = _CatalogBatchFixture(slot_count=4)
        def _mutate_unused(req):
            if req[:2] == (0x30000, len('field_000')):
                mem_ok.data[0x20018] ^= 1
        mem_ok.on_read = _mutate_unused
        ok_cat = catalog_slots(
            mem_ok.read, build_id=BUILD_ID, instance=mem_ok.instance,
            instance_owner_slot=mem_ok.owner, traits=mem_ok.traits,
            _slot_name_full_header_nodes=frozenset(), read_many=mem_ok.read_many,
        )
        self.assertEqual(ok_cat['containers'][0]['slots'][0]['name'], 'field_000')

        # Consumed +0x20 length changing mid-catalog MUST raise catalog_string_header_changed.
        mem_bad_hdr = _CatalogBatchFixture(slot_count=4)
        def _mutate_len(req):
            if req[:2] == (0x30000, len('field_000')):
                mem_bad_hdr.data[0x20020] ^= 1
        mem_bad_hdr.on_read = _mutate_len
        with self.assertRaisesRegex(ValueError, 'catalog_string_header_changed'):
            catalog_slots(
                mem_bad_hdr.read, build_id=BUILD_ID, instance=mem_bad_hdr.instance,
                instance_owner_slot=mem_bad_hdr.owner, traits=mem_bad_hdr.traits,
                _slot_name_full_header_nodes=frozenset(), read_many=mem_bad_hdr.read_many,
            )

        # Row bytes changing before post-payload recheck MUST raise slot_array_changed.
        mem_bad_rows = _CatalogBatchFixture(slot_count=80)
        def _mutate_row(req):
            if req[:2] == (0x30000, len('field_000')):
                mem_bad_rows.data[mem_bad_rows.rows_addr + 0x1010] ^= 1
        mem_bad_rows.on_read = _mutate_row
        with self.assertRaisesRegex(ValueError, 'slot_array_changed'):
            catalog_slots(
                mem_bad_rows.read, build_id=BUILD_ID, instance=mem_bad_rows.instance,
                instance_owner_slot=mem_bad_rows.owner, traits=mem_bad_rows.traits,
                read_many=mem_bad_rows.read_many,
            )

    def test_h5_discovery_packet_ensure_catalog_wires_read_many_and_abort(self):
        mem = _ScaleformMemoryFixture()
        item_s = 0x3000
        traits = 0x4000
        rows_addr = 0x5000
        mem.make_display_container(0x2000, 0x1000, parent=0x900, as3_addr=item_s, traits_addr=traits)
        mem.pack(traits + 0x28, '<4Q', 0, 0, rows_addr, 2)
        for i, name in enumerate(('alpha', 'beta')):
            mem.pack(rows_addr + i * 64, '<QqIi', 0x6000 + i * 64, -1, 5 << 6, 0x100 + i)
            mem.put_string_node(0x6000 + i * 64, 0x7000 + i * 64, name)

        class _FakeMenu:
            def check_slot_chain(self, _t, _slot):
                return 4

        pkt = DiscoveryPacket(mem, mem.base)
        pkt.menu = _FakeMenu()
        pkt.instances[item_s] = {'as3': item_s, 'owner_slot': 0x2110, 'traits': traits, 'display': 0x2000}
        cat = pkt.ensure_catalog(traits, item_s)
        self.assertEqual([s['name'] for s in cat['containers'][0]['slots']], ['alpha', 'beta'])
        self.assertTrue(mem.batch_calls, 'ensure_catalog must pass io.read_many into catalog_slots')

        pkt2 = DiscoveryPacket(mem, mem.base)
        pkt2.menu = _FakeMenu()
        pkt2.instances[item_s] = {'as3': item_s, 'owner_slot': 0x2110, 'traits': traits, 'display': 0x2000}
        mem.abort_flag = True
        with self.assertRaises(UIReadAborted):
            pkt2.ensure_catalog(traits, item_s)

    def test_h21_read_references_fast_batches_pointers_in_one_ipc(self):
        mem = _ScaleformMemoryFixture()
        parent_s, parent_traits, parent_slot = 0x3000, 0x4000, 0x1000
        mem.pack(parent_slot, '<Q', parent_s)
        mem.pack(parent_s + 0x100, '<Q', 0x3100)
        mem.pack(parent_s + 0x108, '<Q', 0x3200)
        mem.pack(parent_s + 0x110, '<Q', 0)  # null ref

        class _FakeGraph:
            def __init__(self) -> None:
                self.io = mem
                self.base = mem.base
                self.nodes = {}
                self.instance_calls: list[tuple[int, int, bool]] = []

            def ensure_catalog(self, traits: int, _as3: int) -> dict:
                self.assert_traits = traits
                return {
                    'containers': [{
                        'slots': [
                            {'name': 'refA', 'storage': 'reference_wrapper', 'offset_or_index': 0x100},
                            {'name': 'refB', 'storage': 'reference_wrapper', 'offset_or_index': 0x108},
                            {'name': 'nullRef', 'storage': 'reference_wrapper', 'offset_or_index': 0x110},
                        ],
                    }],
                }

            def instance(self, child: int, slot: int, *, text: bool = False) -> dict:
                self.instance_calls.append((child, slot, text))
                return {'as3': child, 'owner_slot': slot, 'text': text}

        g = _FakeGraph()
        cache = UISessionCache(mem.base)
        parent_item = {'as3': parent_s, 'owner_slot': parent_slot, 'traits': parent_traits}
        res = _read_references_fast(g, parent_item, ('refA', 'refB', 'nullRef', 'missingRef'), cache)
        self.assertEqual(res['refA']['as3'], 0x3100)
        self.assertEqual(res['refB']['as3'], 0x3200)
        self.assertIsNone(res['nullRef'])
        self.assertIsNone(res['missingRef'])
        self.assertEqual(len(mem.serial_reads), 0)
        self.assertEqual(len(mem.batch_calls), 1)
        self.assertEqual(len(mem.batch_calls[0]), 3)
        self.assertEqual(g.instance_calls, [(0x3100, parent_s + 0x100, False), (0x3200, parent_s + 0x108, False)])

    def test_h21_dynamic_object_strings_prefilters_non_strings_before_asstring_reads(self):
        mem = _ScaleformMemoryFixture()
        item_s, item_traits, item_slot = 0x3000, 0x4000, 0x1000
        dyn_obj, table = 0x8000, 0x9000
        capacity = 12
        bitmap_end = table + 0x48
        keys_ptr = 0xA000
        vals_ptr = 0xB000
        mem.pack(item_slot, '<Q', item_s)
        mem.pack(item_s + 0x100, '<Q', dyn_obj)
        mem.pack(dyn_obj, '<Q', mem.base + _AS3_DYNAMIC_OBJECT_VTABLE_RVA)
        mem.pack(dyn_obj + 0x30, '<Q', table)
        mem.pack(table, '<QIIQQQQ', 0x5000, capacity, capacity, bitmap_end, capacity, keys_ptr, vals_ptr)
        mem.pack(table + 0x40, '<Q', (1 << capacity) - 1)

        # Entries 0..9: non-string (int/bool/object) or weak string (0x200) -> MUST NOT trigger ASStringNode reads.
        for idx in range(capacity):
            k_node = 0x10000 + idx * 0x80
            v_node = 0x18000 + idx * 0x80
            mem.pack(keys_ptr + idx * 16 + 8, '<Q', k_node)
            mem.put_string_node(k_node, 0x20000 + idx * 0x80, f'key_{idx}')
            if idx < 8:
                v_flags = 2  # int32
            elif idx < 10:
                v_flags = 0x205  # weak string (bit 0x200)
            else:
                v_flags = 5  # strong string
            mem.pack(vals_ptr + idx * 32, '<I', v_flags)
            mem.pack(vals_ptr + idx * 32 + 16, '<Q', v_node)
        mem.put_string_node(0x10000 + 10 * 0x80, 0x20000 + 10 * 0x80, 'debugNote')
        mem.put_string_node(0x18000 + 10 * 0x80, 0x28000 + 10 * 0x80, 'ignore me')
        mem.put_string_node(0x10000 + 11 * 0x80, 0x20000 + 11 * 0x80, 'title')
        mem.put_string_node(0x18000 + 11 * 0x80, 0x28000 + 11 * 0x80, 'Station Services')

        class _FakeGraph:
            io = mem
            base = mem.base
            nodes = {}

            def ensure_catalog(self, _traits: int, _as3: int) -> dict:
                return {'containers': [{'slots': [{'name': '_data', 'storage': 'object_pointer', 'offset_or_index': 0x100}]}]}

        out = _read_dynamic_object_strings(
            _FakeGraph(),
            {'as3': item_s, 'owner_slot': item_slot, 'traits': item_traits},
            '_data',
            ('title',),
            UISessionCache(mem.base),
        )
        self.assertEqual(out, {'title': 'Station Services'})
        all_batch_addrs = {req[0] for batch in mem.batch_calls for req in batch}
        # Entries 0..9 key/value ASStringNodes were never read at all.
        for idx in range(10):
            self.assertNotIn(0x10000 + idx * 0x80, all_batch_addrs)
            self.assertNotIn(0x18000 + idx * 0x80, all_batch_addrs)
        # Unwanted string entry 10 ('debugNote') value ASStringNode was also never read.
        self.assertNotIn(0x18000 + 10 * 0x80, all_batch_addrs)

    def test_m24_from_displays_batch_and_deterministic_fallback(self):
        mem = _ScaleformMemoryFixture()
        items = []
        for idx in range(4):
            disp = 0x2000 + idx * 0x200
            slot = 0x1000 + idx * 0x10
            as3 = 0x3000 + idx * 0x200
            traits = 0x4000 + idx * 0x100
            mem.make_display_container(disp, slot, parent=0x900, as3_addr=as3, traits_addr=traits)
            items.append({'address': disp, 'owner_slot': slot})

        # Add one invalid node (wrong vtable) in the middle.
        bad_disp, bad_slot = 0x2A00, 0x1050
        mem.make_display_container(bad_disp, bad_slot, parent=0x900, as3_addr=0x3A00, traits_addr=0x4A00, vtable_rva=VT['text'])
        items.insert(2, {'address': bad_disp, 'owner_slot': bad_slot})

        pkt = DiscoveryPacket(mem, mem.base)
        batched = _from_displays_batch(pkt, items)
        self.assertEqual(len(batched), 5)
        self.assertIsNone(batched[2])
        self.assertEqual([b['as3'] for b in batched if b is not None], [0x3000, 0x3200, 0x3400, 0x3600])
        self.assertEqual(len(mem.batch_calls), 5)  # 5 waves instead of ~35 serial reads
        self.assertEqual(len(mem.serial_reads), 0)

        # Verify exact parity with HelpPacket.from_display and deterministic fallback when batch raises ValueError.
        pkt_serial = DiscoveryPacket(mem, mem.base)
        serial_expected = [
            None if idx == 2 else pkt_serial.from_display(it['address'], it['owner_slot'])
            for idx, it in enumerate(items)
        ]
        self.assertEqual(batched, serial_expected)

        orig_read_many = mem.read_many
        def _boom_read_many(_keys):
            raise ValueError('simulated_batch_failure')
        mem.read_many = _boom_read_many
        pkt_fb = DiscoveryPacket(mem, mem.base)
        fb_res = _from_displays_batch(pkt_fb, items)
        self.assertEqual(fb_res, serial_expected)

        # NativeReadError / UIReadAborted / PacketAnchorChanged must propagate.
        mem.read_many = orig_read_many
        for exc_factory in (
            lambda _k: (_ for _ in ()).throw(UIReadAborted()),
            lambda _k: (_ for _ in ()).throw(NativeReadError('read_failed')),
            lambda _k: (_ for _ in ()).throw(PacketAnchorChanged(1)),
        ):
            mem.read_many = exc_factory
            with self.assertRaises((UIReadAborted, NativeReadError, PacketAnchorChanged)):
                _from_displays_batch(DiscoveryPacket(mem, mem.base), items)

    def test_from_displays_batch_without_io_falls_back_to_one_at_a_time(self):
        class _GraphWithoutIo:
            def __init__(self) -> None:
                self.calls: list[tuple[int, int]] = []

            def from_display(self, addr: int, slot: int) -> dict:
                self.calls.append((addr, slot))
                return {'address': addr, 'owner_slot': slot}

        graph = _GraphWithoutIo()
        items = [{'address': 0x2000, 'owner_slot': 0x1000}, (0x2200, 0x1010)]
        self.assertEqual(
            _from_displays_batch(graph, items),
            [{'address': 0x2000, 'owner_slot': 0x1000}, {'address': 0x2200, 'owner_slot': 0x1010}],
        )
        self.assertEqual(graph.calls, [(0x2000, 0x1000), (0x2200, 0x1010)])

    def test_h3_shared_pending_traits_explicit_holders_and_holder_swap(self):
        cache = UISessionCache(0x140000000)

        class _SharedTraitGraph:
            def __init__(self) -> None:
                self.nodes = {
                    0x10000: {'address': 0x10000, 'parent': 0x9000},
                    0x10100: {'address': 0x10100, 'parent': 0x10000},
                    0x20000: {'address': 0x20000, 'parent': 0x9100},
                    0x20100: {'address': 0x20100, 'parent': 0x20000},
                    0x30000: {'address': 0x30000, 'parent': 0x9200},
                }

            def class_name(self, item: dict) -> str:
                return 'SharedWidget' if item['traits'] == 0x5100 else 'PanelApp'

            def ensure_catalog(self, _traits: int, _as3: int) -> dict:
                return {'containers': [{'slots': [{'name': 'text', 'storage': 'string_node', 'offset_or_index': 0x90}]}]}

        g = _SharedTraitGraph()
        # 1a. Two unregistered roots sharing trait 0x5100 must both survive in _pending_trait_roots,
        # and an already-bound trait must ALSO bind a second registered holder via memory.py.
        cache.set_resource_class(0x100, 'MenuA', 0x10000, holder_addr=0xA000)
        self.assertEqual(_cached_class_name(g, {'as3': 1, 'traits': 0x5100, 'display': 0x10100}, cache), 'SharedWidget')
        self.assertEqual(_cached_class_name(g, {'as3': 2, 'traits': 0x5100, 'display': 0x20000}, cache), 'SharedWidget')
        self.assertEqual(_cached_class_name(g, {'as3': 3, 'traits': 0x5100, 'display': 0x30000}, cache), 'SharedWidget')
        self.assertEqual(cache._pending_trait_roots[0x5100], {0x20000, 0x30000})

        # Already-cached trait 0x5100 encountered on registered root 0x40000 -> holder 0xB000 must bind 0xB000 too.
        cache.set_resource_class(0x400, 'MenuD', 0x40000, holder_addr=0xB000)
        self.assertEqual(_cached_class_name(g, {'as3': 4, 'traits': 0x5100, 'display': 0x40000}, cache), 'SharedWidget')
        self.assertEqual(cache._trait_holders[0x5100], {0xA000, 0xB000})
        self.assertEqual(_resolve_slot_offset(g, {'as3': 4, 'traits': 0x5100, 'display': 0x40000}, 'text', 'string_node', cache), 0x90)

        # Registering 0x20000 and 0x30000 resolves BOTH pending roots cleanly.
        cache.set_resource_class(0x200, 'MenuB', 0x20000, holder_addr=0xC000)
        cache.set_resource_class(0x300, 'MenuC', 0x30000, holder_addr=0xD000)
        self.assertEqual(cache._trait_holders[0x5100], {0xA000, 0xB000, 0xC000, 0xD000})
        self.assertNotIn(0x5100, cache._pending_trait_roots)

        # 1b. Explicit invalidate_traits(holders={...}) must NOT discard queued _pending_invalidated_holders.
        cache.class_names[0x5200] = 'KeepMe'
        cache.bind_trait_owner(0x5200, holder_addr=0xD000)
        cache.class_names[0x5300] = 'DropOnPrune'
        cache.bind_trait_owner(0x5300, holder_addr=0xC000)
        self.assertTrue(cache.prune_resources({0x100, 0x300, 0x400}))  # queues 0xC000
        cache.invalidate_traits(holders={0xB000})  # explicit flush of 0xB000 only
        self.assertIn(0x5300, cache.class_names)
        self.assertIn(0xC000, cache._pending_invalidated_holders)
        cache.invalidate_traits()  # auto flush must still evict 0xC000!
        self.assertNotIn(0x5300, cache.class_names)
        self.assertIn(0x5200, cache.class_names)

        # 1c. set_resource_class replacing holder_addr without prior invalidate_resource evicts old holder caches.
        cache.focus_managers[0xD000] = {'fm_cls': 0x1111}
        cache.ancestor_chains[(0xD000, 0x30000)] = {'entries': []}
        cache.active_root_fast = {'chosen': {'cls': 'MenuC'}}
        cache.set_resource_class(0x300, 'MenuC', 0x30000, holder_addr=0xE000)
        self.assertIsNone(cache.active_root_fast)
        self.assertNotIn(0xD000, cache.focus_managers)
        self.assertNotIn((0xD000, 0x30000), cache.ancestor_chains)
        self.assertIn(0xD000, cache._pending_invalidated_holders)
        cache.invalidate_traits()
        self.assertNotIn(0x5200, cache.class_names)

    def test_h5_catalog_slots_600_slots_respects_32768_batch_cap(self):
        mem = _CatalogBatchFixture(slot_count=600)

        class _CappedSession:
            effective_max_batch_bytes = 32768
            max_read_batch_bytes = 32768

            def read_batch(self, keys):
                if sum(k[1] for k in keys) > self.effective_max_batch_bytes:
                    raise ValueError('watch_read_batch_bytes_invalid')
                return mem.read_many(keys)

        sess = _CappedSession()
        cat = catalog_slots(
            mem.read,
            build_id=BUILD_ID,
            instance=mem.instance,
            instance_owner_slot=mem.owner,
            traits=mem.traits,
            read_many=sess.read_batch,
        )
        self.assertEqual(cat['total_slots'], 600)
        self.assertEqual(cat['containers'][0]['slots'][-1]['name'], 'field_599')
        self.assertTrue(mem.batch_calls)
        for batch in mem.batch_calls:
            self.assertLessEqual(sum(k[1] for k in batch), 32768)


if __name__ == '__main__':
    unittest.main()
