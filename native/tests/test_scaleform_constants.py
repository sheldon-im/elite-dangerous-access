"""Offline invariants for native.hubs.scaleform.constants and multi-build profiles."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import struct
import tempfile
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
        self.assertEqual(sc.BUILD_ID, as3_catalog.BUILD_ID)
        self.assertEqual(sc.REGISTRY_RVA, ui_scheduler_registry.REGISTRY_RVA)
        self.assertEqual(sc.IMAGE_SIZE, as3_catalog.IMAGE_SIZE)

    def test_vtable_tables_and_aliases_are_consistent(self):
        for key in ('activity', 'wrapper', 'handle', 'resource', 'holder', 'movie',
                    'script_root', 'container', 'text', 'movieclip_bridge'):
            self.assertIn(key, sc.VT)
            self.assertGreater(sc.VT[key], 0)
        self.assertEqual(sc.VT['resource'], sc.RESOURCE_VTABLE_RVA)
        self.assertEqual(sc.VT_ABC, sc.FOCUS_DOMAIN_VT['abc'])
        self.assertEqual(sc.VT_FILE, sc.FOCUS_DOMAIN_VT['file'])
        self.assertEqual(sc.MANAGER_VTABLE_RVA, ui_scheduler_registry.MANAGER_VTABLE_RVA)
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
        self.assertEqual(sc.KNOWN_SCALEFORM_PROFILES_BY_BUILD, {})
        profile = sc.resolve_scaleform_profile(sc.BUILD_ID)
        self.assertIsNotNone(profile)
        disk_profile = build_profiles.load_build_profile(sc.BUILD_ID)
        self.assertIsNotNone(disk_profile)
        expected = disk_profile.scaleform_vtables
        sf_json = disk_profile.scaleform_profile
        self.assertEqual(profile.image_size, sf_json['image_size'])
        self.assertEqual(dict(profile.vt), dict(sf_json['vt']))
        self.assertEqual(dict(profile.focus_domain_vt), dict(sf_json['focus_domain_vt']))
        self.assertEqual(profile.component_vtable_rvas, sf_json['component_vtable_rvas'])
        self.assertEqual(profile.display_as3_vtables, sf_json['display_as3_vtables'])
        self.assertEqual(profile.registry_rva, sf_json['registry_rva'])
        self.assertEqual(profile.descriptor_rva, sf_json['descriptor_rva'])
        self.assertEqual(profile.descriptor_vtable_rva, sf_json['descriptor_vtable_rva'])
        self.assertEqual(profile.callback_rva, sf_json['callback_rva'])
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

    def test_json_only_scaleform_profile_activates_and_fails_closed_when_tampered(self):
        base_disk = build_profiles.load_build_profile(sc.BUILD_ID)
        self.assertIsNotNone(base_disk)
        assert base_disk is not None
        json_bid = 'e' * 64
        doc = base_disk.to_dict()
        doc['build_id'] = json_bid
        doc['scaleform_profile']['registry_rva'] = '0x5fc9990'
        doc['content_sha256'] = build_profiles.compute_content_sha256(doc)

        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            pfile = pdir / f'{json_bid}.json'
            pfile.write_text(json.dumps(doc), encoding='utf-8')
            with patch.object(build_profiles, 'BUNDLED_PROFILES_DIR', pdir):
                build_profiles.clear_build_profile_cache()
                try:
                    resolved = sc.resolve_scaleform_profile(json_bid)
                    self.assertIsNotNone(resolved)
                    assert resolved is not None
                    self.assertEqual(resolved.registry_rva, 0x5FC9990)
                    self.assertTrue(sc.is_scaleform_build_supported(json_bid))

                    # Tamper checksum -> fail closed
                    doc['scaleform_profile']['registry_rva'] = '0x5fc1110'
                    pfile.write_text(json.dumps(doc), encoding='utf-8')
                    build_profiles.clear_build_profile_cache()
                    with self.assertLogs('native.core.build_profiles', level='WARNING'):
                        self.assertIsNone(sc.resolve_scaleform_profile(json_bid))
                    self.assertFalse(sc.is_scaleform_build_supported(json_bid))
                finally:
                    build_profiles.clear_build_profile_cache()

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


if __name__ == '__main__':
    unittest.main()
