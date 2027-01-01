"""Offline invariants for native.hubs.scaleform.constants and multi-build profiles."""
from __future__ import annotations

from dataclasses import fields, replace
import struct
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import patch

from native.core import build_profiles
from native.hubs import build_support
from native.hubs.scaleform import (
    as3_catalog,
    constants as sc,
    scheduler_discovery as ui_scheduler_discovery,
    scheduler_registry as ui_scheduler_registry,
)

_SYNTH_BUILD_ID = 'f' * 64
_SYNTH_SHIFT = 0x1000


def _shifted_profile() -> sc.ScaleformBuildProfile:
    """A second build whose every vtable and RVA is moved by ``_SYNTH_SHIFT``."""
    base, changes = sc.resolve_scaleform_profile(sc.BUILD_ID), {}
    for field in fields(base):
        value = getattr(base, field.name)
        if field.name == 'component_vtable_rvas':
            changes[field.name] = tuple((offset, rva + _SYNTH_SHIFT) for offset, rva in value)
        elif isinstance(value, tuple):
            changes[field.name] = tuple(rva + _SYNTH_SHIFT for rva in value)
        elif isinstance(value, int) and field.name != 'image_size':
            changes[field.name] = value + _SYNTH_SHIFT
        elif not isinstance(value, (int, str)):
            changes[field.name] = MappingProxyType({k: rva + _SYNTH_SHIFT for k, rva in value.items()})
    return replace(base, build_id=_SYNTH_BUILD_ID, **changes)


def _profile_rvas(profile: sc.ScaleformBuildProfile) -> set[int]:
    rvas: set[int] = set()
    for field in fields(profile):
        value = getattr(profile, field.name)
        if field.name == 'component_vtable_rvas':
            rvas.update(rva for _offset, rva in value)
        elif isinstance(value, tuple):
            rvas.update(value)
        elif isinstance(value, int) and field.name != 'image_size':
            rvas.add(value)
        elif not isinstance(value, (int, str)):
            rvas.update(value.values())
    return rvas


def _relocate_to_shifted_build(memory, module_base: int) -> int:
    """Rewrite every 4.5.0.2 vtable pointer in a fixture's memory to the shifted build's address."""
    rvas = _profile_rvas(sc.resolve_scaleform_profile(sc.BUILD_ID))
    data, moved = memory.data, 0
    addresses = range(0, len(data) - 7, 8) if isinstance(data, bytearray) else [a for a in list(data) if not a & 7]
    for address in addresses:
        if isinstance(data, bytearray):
            raw = bytes(data[address:address + 8])
        elif all(address + i in data for i in range(8)):
            raw = bytes(data[address + i] for i in range(8))
        else:
            continue
        if struct.unpack('<Q', raw)[0] - module_base in rvas:
            new = struct.pack('<Q', struct.unpack('<Q', raw)[0] + _SYNTH_SHIFT)
            if isinstance(data, bytearray):
                data[address:address + 8] = new
            else:
                data.update({address + i: byte for i, byte in enumerate(new)})
            moved += 1
    return moved


def _session(memory, module_base: int, build_id: str):
    return SimpleNamespace(
        build_id=build_id, module_base=module_base, command_id=0, supports_read_batch=True,
        max_read_batch_items=64, max_read_batch_bytes=32768, max_read_batch_line_chars=3960,
        read=memory.read, read_batch=lambda requests: tuple(memory.read(*request) for request in requests),
    )


class _SchedulerFixture:
    def __init__(self, base: int, profile: sc.ScaleformBuildProfile):
        self.base = base
        self.profile = profile
        self.mem: dict[int, int] = {}
        self.mod: dict[int, int] = {}

        self.component = 0x2000_0000
        self.component_slot = 0x2000_1000
        self.manager = 0x2000_2000
        self.handle_addr = self.component + 0x80
        self.group_array = 0x2000_3000
        self.pair_array = 0x2000_4000
        self.record = 0x2000_5000
        self.dispatch_vec = 0x2000_6000

        # Component vtables and backlinks
        for off, vt in profile.component_vtables.items():
            self.pack_mem(self.component + off, '<Q', base + vt)
        self.pack_mem(self.component + 0x150, '<Q', self.manager)
        self.pack_mem(self.manager, '<Q', base + profile.manager_vtable_rva)
        self.pack_mem(self.manager + 0x760, '<Q', self.component)
        self.pack_mem(self.manager + 0x790, '<Q', self.component + 0x58)
        self.pack_mem(self.manager + 0xd0, '<Q', 0)

        # Dispatch handle: group_id=1, index=0, state=1 (dispatch), lock=0
        handle_val = (1 << 32) | (0 << 4) | (1 << 1)
        self.pack_mem(self.handle_addr, '<Q', handle_val)
        self.pack_mem(self.handle_addr + 0xd0, '<Q', self.manager)

        # Module descriptor & registry
        self.pack_mod(profile.descriptor_rva - 8, '<Q', base + profile.descriptor_vtable_rva)
        self.pack_mod(profile.descriptor_vtable_rva, '<Q', base + profile.callback_rva)
        self.pack_mod(profile.registry_rva + 0x30, '<2Q', 1, self.group_array)
        self.pack_mod(profile.registry_rva + 0x60, '<2I', 0, 0)

        # Group row (40 bytes)
        self.pack_mem(self.group_array, '<i', 1)
        self.pack_mem(self.group_array + 0x18, '<2Q', 1, self.pair_array)

        # Pair row (16 bytes)
        descriptor = base + profile.descriptor_rva
        self.pack_mem(self.pair_array, '<2Q', descriptor, self.record)

        # Record (+4..+0x50)
        self.pack_mem(self.record + 4, '<i', 1)
        self.pack_mem(self.record + 8, '<Q', descriptor)
        self.pack_mem(self.record + 16, '<Q', base + profile.registry_rva + 0x68)
        # Pending vector empty
        self.pack_mem(self.record + 0x18, '<3Q', 0, 0, 0)
        # Dispatch vector (1 slot -> handle_addr)
        self.pack_mem(self.record + 0x30, '<3Q', 1, 1, self.dispatch_vec)
        self.pack_mem(self.record + 0x48, '<2I', 0, 0)
        self.pack_mem(self.dispatch_vec, '<Q', self.handle_addr)

    def pack_mem(self, addr: int, fmt: str, *vals: int) -> None:
        raw = struct.pack(fmt, *vals)
        for i, b in enumerate(raw):
            self.mem[addr + i] = b

    def pack_mod(self, rva: int, fmt: str, *vals: int) -> None:
        raw = struct.pack(fmt, *vals)
        for i, b in enumerate(raw):
            self.mod[rva + i] = b

    def read(self, addr: int, size: int, _slot: int, _owner: int, _span: int) -> bytes:
        return bytes(self.mem.get(addr + i, 0) for i in range(size))

    def module_read(self, rva: int, size: int) -> bytes:
        return bytes(self.mod.get(rva + i, 0) for i in range(size))


class ScaleformConstantsTests(unittest.TestCase):
    def test_build_id_and_registry_rva_match_canonical_modules(self):
        profile = sc.resolve_scaleform_profile(sc.BUILD_ID)
        self.assertEqual(sc.BUILD_ID, profile.build_id)
        self.assertEqual(sc.REGISTRY_RVA, profile.registry_rva)
        self.assertEqual(sc.IMAGE_SIZE, profile.image_size)
        self.assertEqual(sc.REGISTRY_LOCKS_REQUEST[1], ui_scheduler_registry.REGISTRY_LOCKS_SIZE)

    def test_vtable_tables_and_aliases_are_consistent(self):
        for key in ('activity', 'wrapper', 'handle', 'resource', 'holder', 'movie',
                    'script_root', 'container', 'text', 'movieclip_bridge'):
            self.assertIn(key, sc.VT)
            self.assertGreater(sc.VT[key], 0)
        self.assertEqual(sc.VT['resource'], sc.RESOURCE_VTABLE_RVA)
        self.assertEqual(sc.VT_ABC, sc.FOCUS_DOMAIN_VT['abc'])
        self.assertEqual(sc.VT_FILE, sc.FOCUS_DOMAIN_VT['file'])
        self.assertEqual(sc.MANAGER_VTABLE_RVA, sc.resolve_scaleform_profile(sc.BUILD_ID).manager_vtable_rva)
        self.assertEqual(len(sc.COMPONENT_VTABLE_RVAS), 3)
        self.assertGreater(sc.BUTTON_GROUP_VTABLE_RVA, 0)
        self.assertGreater(sc.TEXT_BRIDGE_VTABLE, 0)
        self.assertGreater(sc.TEXT_INSTANCE_VTABLE, 0)
        self.assertGreater(sc.VECTOR_OBJECT_VTABLE, 0)
        self.assertGreater(sc.VECTOR_STORAGE_VTABLE, 0)
        self.assertGreater(sc.INPUT_CALLBACK_INTERFACE_VTABLE, 0)
        self.assertGreater(sc.INPUT_CALLBACK_REGISTRY_VTABLE, 0)
        self.assertGreater(sc.MAX_NODES, 0)

    def test_profile_lookup_fails_closed_for_unknown_or_invalid_builds(self):
        for bad in (None, '', 'not-a-sha', 'a' * 64, 123):
            with self.subTest(bad=bad):
                self.assertIsNone(sc.resolve_scaleform_profile(bad))  # type: ignore[arg-type]
                self.assertFalse(sc.is_scaleform_build_supported(bad))  # type: ignore[arg-type]
        self.assertTrue(sc.is_scaleform_build_supported(sc.BUILD_ID))

    def test_default_profile_matches_build_profile_json_scaleform_vtables(self):
        profile = sc.resolve_scaleform_profile(sc.BUILD_ID)
        self.assertIsNotNone(profile)
        disk_profile = build_profiles.load_build_profile(sc.BUILD_ID)
        self.assertIsNotNone(disk_profile)
        expected = disk_profile.scaleform_vtables
        self.assertEqual(profile.vt['container'], expected['ScaleformContainer'])
        self.assertEqual(profile.vt['movieclip_bridge'], expected['ScaleformMovieClipBridge'])
        self.assertEqual(profile.text_bridge_vtable, expected['ScaleformTextBridge'])
        self.assertEqual(profile.vt['text'], expected['ScaleformTextField'])
        self.assertEqual(profile.button_group_vtable_rva, expected['UIButtonGroup'])
        self.assertEqual(profile.input_callback_interface_vtable, expected['UIInputInterface'])
        self.assertEqual(profile.input_callback_registry_vtable, expected['UIInputRegistry'])
        self.assertEqual(profile.manager_vtable_rva, expected['UIManager'])
        self.assertEqual(profile.resource_vtable_rva, expected['UIResource'])
        self.assertEqual(profile.as3_traits_vtable, expected['as3_traits_vtable'])
        self.assertEqual(profile.display_as3_vtables, tuple(expected['display_as3_vtables']))

    def test_synthetic_second_build_enables_menus_as3_and_scheduler_readers(self):
        base_profile = sc.resolve_scaleform_profile(sc.BUILD_ID)
        self.assertIsNotNone(base_profile)
        synth = replace(
            base_profile,
            build_id=_SYNTH_BUILD_ID,
            as3_traits_vtable=base_profile.as3_traits_vtable + 0x100,
            registry_rva=base_profile.registry_rva + 0x1000,
            descriptor_rva=base_profile.descriptor_rva + 0x1000,
            descriptor_vtable_rva=base_profile.descriptor_vtable_rva + 0x1000,
            callback_rva=base_profile.callback_rva + 0x1000,
            manager_vtable_rva=base_profile.manager_vtable_rva + 0x1000,
            component_vtable_rvas=tuple((off, vt + 0x1000) for off, vt in base_profile.component_vtable_rvas),
        )
        with patch.dict(sc.KNOWN_SCALEFORM_PROFILES_BY_BUILD, {_SYNTH_BUILD_ID: synth}):
            self.assertIn('menus', build_support.supported_features(_SYNTH_BUILD_ID))

            # Verify qualified_class_name uses synthetic profile's as3_traits_vtable
            module_base = 0x1_4000_0000
            data = bytearray(0x4000)
            traits, ns, name_node, ns_uri_node = 0x1000, 0x1200, 0x1300, 0x1400
            struct.pack_into('<Q', data, traits, module_base + synth.as3_traits_vtable)
            struct.pack_into('<2Q', data, traits + 0xd8, ns, name_node)
            name_bytes = b'FakeWidget'
            struct.pack_into('<Q', data, name_node, 0x1600)
            struct.pack_into('<I', data, name_node + 32, len(name_bytes))
            data[0x1600:0x1600 + len(name_bytes)] = name_bytes
            struct.pack_into('<Q', data, ns + 0x38, ns_uri_node)
            struct.pack_into('<Q', data, ns_uri_node, 0x1700)
            struct.pack_into('<I', data, ns_uri_node + 32, 0)

            def _read_as3(addr: int, size: int, _slot: int, _owner: int, _span: int) -> bytes:
                return bytes(data[addr:addr + size])

            qname = as3_catalog.qualified_class_name(
                _read_as3, build_id=_SYNTH_BUILD_ID, module_base=module_base,
                traits=traits, traits_owner_slot=0x800,
            )
            self.assertEqual(qname['qualified_name'], 'FakeWidget')
            self.assertEqual(qname['build_id'], _SYNTH_BUILD_ID)

            # Verify scheduler registry & discovery accept synthetic build with distinct RVAs
            fix = _SchedulerFixture(module_base, synth)
            reg_out = ui_scheduler_registry.read_ui_scheduler_registry(
                fix.read, fix.module_read, build_id=_SYNTH_BUILD_ID,
                module_base=module_base, component=fix.component,
                component_owner_slot=fix.component_slot,
            )
            self.assertEqual(reg_out['build_id'], _SYNTH_BUILD_ID)
            self.assertEqual(reg_out['registry_rva'], hex(synth.registry_rva))

            disc_out = ui_scheduler_discovery.read_ui_scheduler_components(
                fix.read, fix.module_read, build_id=_SYNTH_BUILD_ID,
                module_base=module_base,
            )
            self.assertEqual(disc_out['build_id'], _SYNTH_BUILD_ID)
            self.assertEqual(disc_out['registry_rva'], hex(synth.registry_rva))
            self.assertEqual(disc_out['component_count'], 1)

    def test_scaleform_helpers_fail_closed_without_build_id_fallback(self):
        from types import SimpleNamespace
        from native.hubs.scaleform import hud as _hud_pkg  # noqa: F401
        from native.hubs.scaleform.hud._fast_root import validate_hud_roots_fast
        from native.hubs.scaleform.menu_packet import MenuPacket
        from native.hubs.scaleform.models import UISessionCache
        from native.hubs.scaleform.root_select import _try_select_active_root_fast

        for bad_bid in (None, '', '0' * 64):
            with self.subTest(bad_bid=bad_bid):
                sess = SimpleNamespace(build_id=bad_bid, supports_read_batch=True)
                io = SimpleNamespace(
                    session=sess,
                    module_read=lambda *_a: (_ for _ in ()).throw(AssertionError('must not read module')),
                    read_many=lambda *_a: (_ for _ in ()).throw(AssertionError('must not read_many')),
                    read=lambda *_a: (_ for _ in ()).throw(AssertionError('must not read')),
                    phase='',
                )
                cache = UISessionCache()
                cache.active_root_fast = {'gui_focus': 0, 'module_base': 0x100000}
                cache.hud_roots_fast['h'] = {'module_base': 0x100000}
                self.assertIsNone(_try_select_active_root_fast(io, 0x100000, gui_focus=0, cache=cache))
                self.assertIsNone(validate_hud_roots_fast(
                    io, 0x100000, cache, 'h',
                    read_chain_fn=lambda *_a: None,
                    class_name_fn=lambda *_a: None,
                    packet_cls=object,
                ))
                pkt = MenuPacket.__new__(MenuPacket)
                pkt.base = 0x100000
                pkt.classes = {}
                pkt.catalogs = {}
                pkt.check_slot_chain = lambda *_a: 1
                addr, slot, inst, traits = 0x200000, 0x200008, 0x300000, 0x400000
                iface = addr + 4 * 4
                bridge_bytes = (
                    (pkt.base + sc.VT['movieclip_bridge']).to_bytes(8, 'little')
                    + inst.to_bytes(8, 'little')
                    + (0).to_bytes(8, 'little')
                    + addr.to_bytes(8, 'little')
                )
                mem = {
                    (addr + 0x6d, 1): bytes([4]),
                    (iface, 32): bridge_bytes,
                    (inst, 8): (pkt.base + 0x04ec3fe0).to_bytes(8, 'little'),
                    (inst + 0x28, 8): traits.to_bytes(8, 'little'),
                    (inst + 0x88, 8): addr.to_bytes(8, 'little'),
                    (traits, 8): (pkt.base + 0x04EAA590).to_bytes(8, 'little'),
                }
                pkt.io = SimpleNamespace(
                    session=sess,
                    read=lambda a, sz, *_rest, _m=mem: _m[(a, sz)],
                )
                with self.assertRaisesRegex(ValueError, 'unsupported_build'):
                    pkt.bridge({'kind': 'container', 'address': addr, 'owner_slot': slot})


class ShiftedBuildReaderTests(unittest.TestCase):
    """Menu readers find their objects only with the vtables of the session's own build."""

    def setUp(self):
        patcher = patch.dict(sc.KNOWN_SCALEFORM_PROFILES_BY_BUILD, {_SYNTH_BUILD_ID: _shifted_profile()})
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _found(read):
        try:
            return read()
        except ValueError:
            return None

    def test_menu_packet_reads_children_only_with_the_session_build_vtables(self):
        from native.collector.packet_session import Limits, PacketReads
        from native.hubs.scaleform.menu_packet import MenuPacket
        from native.tests.fixtures_scaleform import MemoryFixture

        def children(build_id, *, shifted):
            memory = MemoryFixture()
            parent = memory.node('bigList')
            memory.set_children(parent, [memory.node(f'item{i}') for i in range(3)])
            memory.pack(memory.stage + 0x110, '<Q', parent)
            if shifted:
                self.assertGreater(_relocate_to_shifted_build(memory, memory.module_base), 0)
            limits = Limits(max_requests=4000, max_seconds=5.0, max_nodes=256, max_depth=16, max_children=256)
            packet = MenuPacket(PacketReads(_session(memory, memory.module_base, build_id), limits, emit=None),
                                memory.module_base, [])
            node = {'address': parent, 'owner_slot': memory.stage + 0x110, 'parent': memory.stage,
                    'path': [], 'kind': 'container', 'name': 'bigList', 'own_visible': True}
            packet.typed(memory.resource, memory.wrapper + 0x28, 0x3b0, 'resource')
            return [child['name'] for child in packet.children(node)]

        names = ['item0', 'item1', 'item2']
        self.assertEqual(children(_SYNTH_BUILD_ID, shifted=True), names)
        self.assertEqual(children(sc.BUILD_ID, shifted=False), names)
        self.assertIsNone(self._found(lambda: children(sc.BUILD_ID, shifted=True)))
        self.assertIsNone(self._found(lambda: children(_SYNTH_BUILD_ID, shifted=False)))
        self.assertIsNone(self._found(lambda: children('e' * 64, shifted=False)))

    def test_resource_readers_find_resources_only_with_the_session_build_vtables(self):
        from native.collector.packet_session import Limits, WatchReads
        from native.hubs.scaleform.resources import _read_registered_resources_fast, _read_resource_chain_fast
        from native.tests.fixtures_scaleform import GroupMemory, RegisteredOptionsMemory

        def reads(memory, build_id):
            session = _session(memory, memory.module_base, build_id)
            return WatchReads(session, Limits(max_requests=2000, max_seconds=5.0), emit=None)

        def registered(build_id, *, shifted):
            memory = GroupMemory(4)
            if shifted:
                self.assertGreater(_relocate_to_shifted_build(memory, memory.base), 0)
            found = _read_registered_resources_fast(reads(memory, build_id), memory.base, memory.descriptor)
            if not found.get('settled'):
                return None
            return [int(row['resource'], 0) for row in found['resources']] == memory.resources

        def chain(build_id, *, shifted):
            memory = RegisteredOptionsMemory()
            if shifted:
                self.assertGreater(_relocate_to_shifted_build(memory, memory.module_base), 0)
            found = _read_resource_chain_fast(
                reads(memory, build_id), memory.module_base, memory.resource, memory.button_nodes[0] + 16,
                memory.manager)
            return int(found['root'], 0) == memory.root

        for reader in (registered, chain):
            with self.subTest(reader=reader.__name__):
                self.assertTrue(reader(_SYNTH_BUILD_ID, shifted=True))
                self.assertTrue(reader(sc.BUILD_ID, shifted=False))
                self.assertIsNone(self._found(lambda: reader(sc.BUILD_ID, shifted=True)))
                self.assertIsNone(self._found(lambda: reader(_SYNTH_BUILD_ID, shifted=False)))
                self.assertIsNone(self._found(lambda: reader('e' * 64, shifted=False)))

    def test_root_manager_domain_walk_only_with_the_session_build_vtables(self):
        from native.hubs.scaleform.root_managers import _collect_domains

        base = 0x140000000
        as3, traits, global_obj, global_traits, abc_file, domain, table = (
            0x10000, 0x20000, 0x30000, 0x40000, 0x50000, 0x60000, 0x70000)

        def domains(build_id, memory_build_id):
            profile = sc.resolve_scaleform_profile(memory_build_id)
            memory = {
                as3 + 0x28: traits, traits + 0xe8: global_obj,
                global_obj: base + profile.vt_global, global_obj + 0x28: global_traits,
                global_traits: base + profile.vt_global_traits, global_traits + 0x100: abc_file,
                abc_file: base + profile.focus_domain_vt['file'], abc_file + 0x30: domain,
                domain: base + profile.focus_domain_vt['domain'], domain + 0x28: 0, domain + 0x30: table,
            }

            def read(address, size, slot, owner, span):
                self.assertEqual(memory[slot], owner)
                return b''.join(struct.pack('<Q', memory.get(address + i, 0)) for i in range(0, size, 8))

            io = SimpleNamespace(session=SimpleNamespace(build_id=build_id), read=read)
            return _collect_domains(io, base, {'traits': traits, 'as3': as3})

        self.assertEqual(domains(_SYNTH_BUILD_ID, _SYNTH_BUILD_ID), ([(domain, table)], True))
        self.assertEqual(domains(sc.BUILD_ID, sc.BUILD_ID), ([(domain, table)], True))
        self.assertIsNone(domains(sc.BUILD_ID, _SYNTH_BUILD_ID))
        self.assertIsNone(domains(_SYNTH_BUILD_ID, sc.BUILD_ID))
        self.assertIsNone(domains('e' * 64, sc.BUILD_ID))

    def test_root_manager_singleton_lookup_only_with_the_session_build_vtables(self):
        from native.hubs.scaleform import root_managers

        base = 0x140000000
        domain, table, key1, name, key2, uri_node, uri = (
            0x60000, 0x70000, 0x80000, 0x81000, 0x90000, 0x91000, 0x92000)
        desc, it_ptr, cls_ptr, inst_ptr = 0xa0000, 0xb0000, 0xc0000, 0xd0000
        class_name, namespace_uri = 'FocusManager', 'scaleform.gfx'

        def manager(build_id, memory_build_id):
            profile = sc.resolve_scaleform_profile(memory_build_id)
            memory: dict[int, int] = {}

            def put(address, fmt, *values):
                data = values[0] if fmt == 'raw' else struct.pack(fmt, *values)
                memory.update(zip(range(address, address + len(data)), data))

            put(table, '<2Q', 1, 0)
            put(table + 16, '<q4Q', -1, 0, key1, key2, desc)
            put(key1, '<Q', name)
            put(key1 + 0x20, '<I', len(class_name))
            put(name, 'raw', class_name.encode('ascii'))
            put(key2, '<Q', base + profile.focus_domain_vt['namespace'])
            put(key2 + 0x38, '<Q', uri_node)
            put(uri_node, '<Q', uri)
            put(uri_node + 0x20, '<I', len(namespace_uri))
            put(uri, 'raw', namespace_uri.encode('ascii'))
            put(desc, '<Q', base + profile.focus_domain_vt['class_descriptor'])
            put(desc + 0xd8, '<Q', it_ptr)
            put(it_ptr, '<Q', base + profile.focus_domain_vt['instance_traits'])
            put(it_ptr + 0xa8, '<Q', cls_ptr)
            put(cls_ptr, '<Q', base + profile.vt_class)
            put(cls_ptr + 0x28, '<Q', desc)
            put(cls_ptr + 0x40, '<Q', inst_ptr)

            def read(address, size, *_owner):
                return bytes(memory.get(address + i, 0) for i in range(size))

            def slots(_read, *, instance, **_kwargs):
                slot, offset = ('instance', 0x40) if instance == cls_ptr else ('focus', 0x48)
                return {'containers': [{'slots': [{'name': slot, 'storage_kind': 3, 'offset_or_index': offset}]}]}

            io = SimpleNamespace(session=SimpleNamespace(build_id=build_id), read=read)
            qualified = {'qualified_name': f'{namespace_uri}::{class_name}'}
            with patch.object(root_managers, '_qualified_class_name', return_value=qualified), \
                    patch.object(root_managers, '_catalog_slots', side_effect=slots):
                found, _ = root_managers._resolve_singleton_manager(
                    io, base, [(domain, table)], class_name=class_name, namespace_uri=namespace_uri,
                    dom_hash=0, inst_slots={'focus': (3, 4)}, required_inst_slots=('focus',))
            return found['inst'] if found else None

        self.assertEqual(manager(_SYNTH_BUILD_ID, _SYNTH_BUILD_ID), inst_ptr)
        self.assertEqual(manager(sc.BUILD_ID, sc.BUILD_ID), inst_ptr)
        self.assertIsNone(manager(sc.BUILD_ID, _SYNTH_BUILD_ID))
        self.assertIsNone(manager(_SYNTH_BUILD_ID, sc.BUILD_ID))
        self.assertIsNone(manager('e' * 64, sc.BUILD_ID))


if __name__ == '__main__':
    unittest.main()
