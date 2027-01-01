"""Offline performance & invariant regression tests for PR 7 (H20, M22, M25)."""
from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from native.hubs.scaleform.constants import BUILD_ID
from native.collector.packet_session import Limits
from native.hubs.scaleform.watch_reads import ModuleWatchReads
from native.hubs.scaleform.hud._fast_root import capture_hud_fast_entry, validate_hud_roots_fast
from native.hubs.scaleform.models import UISessionCache
from native.hubs.scaleform.resources import _read_resource_chain_fast
from native.tests.fixtures_scaleform import RegisteredOptionsMemory
from native.hubs.scaleform.constants import BUTTON_GROUP_VTABLE_RVA
from native.hubs.scaleform.constants import REGISTRY_RVA as _SCHEDULER_REGISTRY_RVA


class _BatchMemoryGraph:
    """Synthetic DiscoveryPacket + read_many IO backing real _read_fields_fast/_read_references_fast."""

    def __init__(self, *, module_base: int = 0x140000000) -> None:
        self.base = module_base
        self._mem: dict[tuple[int, int], bytes] = {}
        self._catalogs: dict[int, dict] = {}
        self._instances: dict[tuple[int, int], dict] = {}
        self.nodes: dict[int, dict] = {}
        self.instances: dict[int, dict] = {}
        self.class_names_map: dict[int, str] = {}
        self.children_map: dict[int, list[dict]] = {}
        self.texts_map: dict[int, str] = {}
        self.read_calls: list[tuple[int, int]] = []
        self.batch_calls: list[tuple[tuple[int, int], ...]] = []
        self.ref_requests: list[tuple[int, str]] = []
        self.menu = self
        self.io = self

    def alloc_slots(self, traits: int, slots: list[tuple[str, str, int]]) -> None:
        self._catalogs[traits] = {
            'containers': [{
                'slots': [
                    {'name': name, 'storage': kind, 'offset_or_index': off}
                    for name, kind, off in slots
                ],
            }],
        }

    def put_field(self, as3: int, off: int, kind: str, value) -> None:
        if kind == 'boolean':
            self._mem[(as3 + off, 1)] = b'\x01' if value else b'\x00'
        elif kind == 'int32':
            self._mem[(as3 + off, 4)] = struct.pack('<i', int(value))
        elif kind == 'uint32':
            self._mem[(as3 + off, 4)] = struct.pack('<I', int(value))
        elif kind == 'number':
            self._mem[(as3 + off, 8)] = struct.pack('<d', float(value))

    def put_ref(self, as3: int, off: int, child_ptr: int, child_item: dict | None = None, *, text: bool = False) -> None:
        self._mem[(as3 + off, 8)] = struct.pack('<Q', child_ptr)
        if child_ptr and child_item is not None:
            self._instances[(child_ptr, 1 if text else 0)] = child_item

    def ensure_catalog(self, traits: int, _as3: int) -> dict:
        return self._catalogs.get(traits, {'containers': []})

    def instance(self, child: int, _slot: int, *, text: bool = False) -> dict | None:
        return self._instances.get((child, 1 if text else 0)) or self._instances.get((child, 0))

    def from_display(self, addr: int, _slot: int) -> dict:
        return self._instances.get((addr, 0)) or {'as3': addr, 'display': addr, 'owner_slot': addr, 'traits': addr, 'own_visible': True}

    def class_name(self, item: dict) -> str:
        return self.class_names_map.get(item['traits'], '')

    def children(self, node: dict) -> list[dict]:
        return self.children_map.get(node['address'], [])

    def text(self, node: dict) -> str:
        return self.texts_map.get(node['address'], '')

    def read(self, addr: int, size: int, _slot: int, _owner: int, _span: int) -> bytes:
        self.read_calls.append((addr, size))
        return self._mem.get((addr, size), b'\x00' * size)

    def read_many(self, keys) -> tuple[bytes, ...]:
        k_tuple = tuple((k[0], k[1]) for k in keys)
        self.batch_calls.append(k_tuple)
        return tuple(self._mem.get((k[0], k[1]), b'\x00' * k[1]) for k in keys)


class _SchedulerHudMemory:
    """Minimal byte-backed scheduler + RegisteredOptionsMemory harness for H20 tests."""

    def __init__(self, *, app_cls: str = 'CockpitGaugePanelApp', count: int = 2) -> None:
        self.rom = RegisteredOptionsMemory(count=count)
        self.module_base = self.rom.module_base
        self.game = {'pid': 9191, 'creation': 134000000000000000, 'path': r'C:\Games\EliteDangerous64.exe'}
        self.app_cls = app_cls
        self.record_addr = 0x9100000
        self.record_slot = 0x9000008
        self.group_row_addr = 0x9000000
        self.pending_vec = 0x9200000
        self.dispatch_vec = 0x9300000
        self.mod_mem: dict[tuple[int, int], bytes] = {
            (_SCHEDULER_REGISTRY_RVA + 0x30, 16): struct.pack('<2Q', 1, self.group_row_addr),
        }
        self.heap_mem: dict[tuple[int, int], bytes] = {
            (self.record_addr + 0x18, 0x30): struct.pack(
                '<6Q', 4, 0, self.pending_vec, 4, 1, self.dispatch_vec,
            ),
        }
        self.read_history: list[tuple[int, int]] = []
        self.batch_history: list[tuple[tuple[int, int], ...]] = []
        self.scheduler_calls = 0

    def registry_dict(self) -> dict:
        self.scheduler_calls += 1
        return {
            'group_count': 1,
            'groups': [{'group_id': 0, 'row_address': hex(self.group_row_addr), 'pair_count': 1, 'pair_array': '0x9400000'}],
            'records': [{
                'group_id': 0,
                'record': hex(self.record_addr),
                'record_owner_slot': hex(self.record_slot),
                'vectors': {
                    'pending': {'capacity': 4, 'count': 0, 'address': hex(self.pending_vec)},
                    'dispatch': {'capacity': 4, 'count': 1, 'address': hex(self.dispatch_vec)},
                },
            }],
            'components': [{
                'manager': hex(self.rom.manager),
                'manager_owner_slot': hex(self.rom.component + 0x150),
                'component': hex(self.rom.component),
            }],
        }

    def module_read(self, rva: int, size: int) -> bytes:
        return self.mod_mem[(rva, size)]

    def read(self, addr: int, size: int, slot: int, owner: int, span: int) -> bytes:
        self.read_history.append((addr, size))
        if (addr, size) in self.heap_mem:
            return self.heap_mem[(addr, size)]
        return self.rom.read(addr, size, slot, owner, span)

    def read_batch(self, reqs) -> tuple[bytes, ...]:
        self.batch_history.append(tuple((r[0], r[1]) for r in reqs))
        out = []
        for addr, size, slot, owner, span in reqs:
            if (addr, size) in self.heap_mem:
                out.append(self.heap_mem[(addr, size)])
            else:
                out.append(self.rom.read(addr, size, slot, owner, span))
        return tuple(out)

    def make_session(self, *, supports_read_batch: bool = True):
        outer = self

        class _Sess:
            module_base = outer.module_base
            module_size = 0x10000000
            build_id = BUILD_ID
            closed = False
            connection_failed = False
            max_read_batch_items = 64
            max_read_batch_bytes = 32768
            max_read_batch_line_chars = 3960
            supports_fast_packet = True

            def __init__(self) -> None:
                self.game = dict(outer.game)
                self.supports_read_batch = supports_read_batch
                self.packet_id = None
                self.command_id = 0

            def begin(self, *_a, **_k) -> None:
                self.packet_id = 1

            def end_retry(self) -> dict:
                self.packet_id = None
                return {'validated': True, 'identity_and_file_verified_at_end': True, 'elapsed_ms': 1.0}

            def discard(self) -> None:
                self.packet_id = None

            def module_read(self, rva: int, size: int) -> bytes:
                return outer.module_read(rva, size)

            def read(self, *req) -> bytes:
                return outer.read(*req)

            def read_batch(self, reqs) -> tuple[bytes, ...]:
                return outer.read_batch(reqs)

        return _Sess()


class ScaleformRootHudPerfTests(unittest.TestCase):
    def test_uisessioncache_hud_roots_fast_invalidation_lifecycle(self) -> None:
        cache = UISessionCache(0x140000000)
        cache.set_resource_class(0x100, 'CockpitGaugePanelApp', 0x1000, holder_addr=0xA1)
        cache.set_resource_class(0x200, 'OrbitalHudApp', 0x2000, holder_addr=0xA2)
        cache.hud_roots_fast['telemetry'] = {
            'resources': frozenset({0x100}),
            'holders': frozenset({0xA1}),
        }
        cache.hud_roots_fast['orbital'] = {
            'resources': frozenset({0x200}),
            'holders': frozenset({0xA2}),
        }

        # Scoped trait invalidation for holder 0xA1 drops only telemetry, keeps orbital warm.
        cache.invalidate_traits(holders={0xA1})
        self.assertNotIn('telemetry', cache.hud_roots_fast)
        self.assertIn('orbital', cache.hud_roots_fast)

        # invalidate_resource(0x200) drops orbital.
        cache.invalidate_resource(0x200)
        self.assertNotIn('orbital', cache.hud_roots_fast)

        # prune_resources clears hud_roots_fast when any stale resource is removed.
        cache.hud_roots_fast['combat_all'] = {'resources': frozenset({0x300}), 'holders': frozenset({0xA3})}
        self.assertTrue(cache.prune_resources(set()))
        self.assertEqual(cache.hud_roots_fast, {})
        cache.invalidate_traits()  # consume pending invalidated holders from prune/evict

        # Unscoped invalidate_traits() and clear() clear everything.
        cache.hud_roots_fast['survival'] = {'resources': frozenset({0x400}), 'holders': frozenset({0xA4})}
        cache.invalidate_traits()
        self.assertEqual(cache.hud_roots_fast, {})
        cache.hud_roots_fast['compass'] = {'resources': frozenset({0x500}), 'holders': frozenset({0xA5})}
        cache.clear(0x150000000)
        self.assertEqual(cache.hud_roots_fast, {})

        # Same-holder root_addr swap (LFH reuse at identical holder address) drops focus_managers & hud_roots_fast.
        cache.set_resource_class(0x600, 'CockpitGaugePanelApp', 0x6000, holder_addr=0xA6)
        cache.focus_managers[0xA6] = None
        cache.hud_roots_fast['telemetry'] = {'resources': frozenset({0x600}), 'holders': frozenset({0xA6})}
        cache.set_resource_class(0x600, 'StationMenu2App', 0x6999, holder_addr=0xA6)
        self.assertNotIn(0xA6, cache.focus_managers)
        self.assertNotIn('telemetry', cache.hud_roots_fast)

    def test_h20_fast_root_validation_preserves_vtable_separation_and_falls_back_fail_closed(self) -> None:
        mem = _SchedulerHudMemory()
        sess = mem.make_session(supports_read_batch=True)
        sess.begin()
        io = ModuleWatchReads(sess, Limits(max_requests=2000, max_seconds=5.0), emit=None)
        cache = UISessionCache(mem.module_base)

        # Cold group scan populates io._button_group_meta.
        from native.hubs.scaleform.resources import _read_registered_resources_fast
        reg = mem.registry_dict()
        grp = _read_registered_resources_fast(io, mem.module_base, reg['components'][0])
        self.assertTrue(grp['settled'])

        res0 = mem.rom.resources[0]
        node0 = mem.rom.button_nodes[0]
        chain = _read_resource_chain_fast(io, mem.module_base, res0, node0 + 16, mem.rom.manager)
        root0 = int(chain['root'], 0)
        holder0 = int(chain['holder'], 0)

        entry = capture_hud_fast_entry(
            io,
            mem.module_base,
            reg,
            [{
                'comp_idx': 0,
                'res': res0,
                'node_addr': node0,
                'mgr': mem.rom.manager,
                'expected_root': root0,
                'expected_holder': holder0,
                'expected_cls': 'CockpitGaugePanelApp',
            }],
            all_settled=True,
        )
        self.assertIsNotNone(entry)
        cache.hud_roots_fast['telemetry'] = entry

        # Warm validate_hud_roots_fast (new packet io2) succeeds AND preserves separate vtable vs deep-offset reads!
        mem.read_history.clear()
        mem.batch_history.clear()
        io2 = ModuleWatchReads(sess, Limits(max_requests=2000, max_seconds=5.0), emit=None)

        class _FakeDP:
            def __init__(self, _io, _base) -> None:
                self.nodes = {}

            def from_display(self, addr: int, slot: int) -> dict:
                self.nodes[addr] = {'address': addr, 'owner_slot': slot, 'own_visible': True, 'kind': 'container'}
                return {'as3': addr + 0x100, 'traits': 0x777, 'display': addr, 'owner_slot': slot, 'own_visible': True}

        cur_cls = 'CockpitGaugePanelApp'
        hit = validate_hud_roots_fast(
            io2, mem.module_base, cache, 'telemetry',
            read_chain_fn=_read_resource_chain_fast,
            class_name_fn=lambda _g, _r, _c: cur_cls,
            packet_cls=_FakeDP,
        )
        self.assertIsNotNone(hit)
        self.assertEqual(len(hit['targets']), 1)
        # Vtable reads (size=8 at res0, holder0, movie, sr, stage, root0) must NEVER be merged with deep offsets!
        self.assertIn((res0, 8), mem.read_history)
        self.assertIn((holder0, 8), mem.read_history)
        for req_group in mem.batch_history:
            self.assertNotIn((res0, 0x3b0), req_group)
            self.assertNotIn((holder0, 0x20), req_group)

        # 1. Fail-closed on unsettled button group (group+0x38 != 0)
        cache.hud_roots_fast['telemetry'] = dict(entry)
        group_addr = mem.rom.group
        orig_grp_bytes = mem.rom.read(group_addr, 0x60, mem.rom.component + 0x150, mem.rom.manager, 0x798)
        unsettled_bytes = bytearray(orig_grp_bytes)
        unsettled_bytes[0x38] = 1
        mem.heap_mem[(group_addr, 0x60)] = bytes(unsettled_bytes)
        io_u = ModuleWatchReads(sess, Limits(max_requests=2000, max_seconds=5.0), emit=None)
        self.assertIsNone(validate_hud_roots_fast(
            io_u, mem.module_base, cache, 'telemetry',
            class_name_fn=lambda _g, _r, _c: cur_cls, packet_cls=_FakeDP,
        ))
        self.assertNotIn('telemetry', cache.hud_roots_fast)
        del mem.heap_mem[(group_addr, 0x60)]

        # 2. Fail-closed on scheduler record vector change
        cache.hud_roots_fast['telemetry'] = dict(entry)
        orig_vec = mem.heap_mem[(mem.record_addr + 0x18, 0x30)]
        mem.heap_mem[(mem.record_addr + 0x18, 0x30)] = struct.pack(
            '<6Q', 4, 1, mem.pending_vec, 4, 1, mem.dispatch_vec,
        )
        io_r = ModuleWatchReads(sess, Limits(max_requests=2000, max_seconds=5.0), emit=None)
        self.assertIsNone(validate_hud_roots_fast(
            io_r, mem.module_base, cache, 'telemetry',
            class_name_fn=lambda _g, _r, _c: cur_cls, packet_cls=_FakeDP,
        ))
        self.assertNotIn('telemetry', cache.hud_roots_fast)
        mem.heap_mem[(mem.record_addr + 0x18, 0x30)] = orig_vec

        # 3. Fail-closed on holder change (LFH reuse): invalidates resource + clears traits!
        cache.hud_roots_fast['telemetry'] = dict(entry)
        cache.class_names[0x999] = 'StaleTrait'
        cache.set_resource_class(res0, 'CockpitGaugePanelApp', root0, holder_addr=holder0)
        fake_recycled_chain = dict(chain, holder=hex(holder0 + 0x1000))
        io_h = ModuleWatchReads(sess, Limits(max_requests=2000, max_seconds=5.0), emit=None)
        self.assertIsNone(validate_hud_roots_fast(
            io_h, mem.module_base, cache, 'telemetry',
            read_chain_fn=lambda *_a: fake_recycled_chain,
            class_name_fn=lambda _g, _r, _c: cur_cls, packet_cls=_FakeDP,
        ))
        self.assertNotIn('telemetry', cache.hud_roots_fast)
        self.assertNotIn(0x999, cache.class_names)

        # 4. Fail-closed on class change
        cache.hud_roots_fast['telemetry'] = dict(entry)
        cur_cls = 'MainMenuApp'
        io_c = ModuleWatchReads(sess, Limits(max_requests=2000, max_seconds=5.0), emit=None)
        self.assertIsNone(validate_hud_roots_fast(
            io_c, mem.module_base, cache, 'telemetry',
            read_chain_fn=_read_resource_chain_fast,
            class_name_fn=lambda _g, _r, _c: cur_cls, packet_cls=_FakeDP,
        ))
        self.assertNotIn('telemetry', cache.hud_roots_fast)
        self.assertEqual(cache.resource_classes.get(res0), 'MainMenuApp')

    def test_h20_hud_readers_warm_hit_skips_scheduler_scan(self) -> None:
        from native.hubs.scaleform.hud.combat import read_combat_hud
        from native.hubs.scaleform.hud.compass import read_compass_state
        from native.hubs.scaleform.hud.orbital import read_orbital_hud
        from native.hubs.scaleform.hud.ship_computer import read_ship_computer_hud
        from native.hubs.scaleform.hud.survival import read_survival_hud
        from native.hubs.scaleform.hud.telemetry import read_hud_telemetry
        from native.hubs.scaleform.screens.map_ui import _read_galaxy_map_labels_overlay

        cases = [
            ('telemetry', 'CockpitGaugePanelApp', 'native.hubs.scaleform.hud.telemetry',
             lambda s, c, m: read_hud_telemetry(s, game=m.game, topic='speed', cache=c)),
            ('orbital', 'OrbitalHudApp', 'native.hubs.scaleform.hud.orbital',
             lambda s, c, m: read_orbital_hud(s, game=m.game, cache=c, fast_attitude=True)),
            ('combat_ring', 'CockpitHUDRingApp', 'native.hubs.scaleform.hud.combat',
             lambda s, c, m: read_combat_hud(s, game=m.game, cache=c, include_target_sights=False)),
            ('survival', 'InterdictionApp', 'native.hubs.scaleform.hud.survival',
             lambda s, c, m: read_survival_hud(s, game=m.game, cache=c)),
            ('ship_computer_info', 'CockpitInfoPanelApp', 'native.hubs.scaleform.hud.ship_computer',
             lambda s, c, m: read_ship_computer_hud(s, game=m.game, cache=c, skip_overlay_scan=True)),
        ]

        for hud_key, cls_name, mod_path, caller in cases:
            with self.subTest(hud_key=hud_key):
                mem = _SchedulerHudMemory(app_cls=cls_name, count=1)
                sess = mem.make_session(supports_read_batch=True)
                cache = UISessionCache(mem.module_base)

                def _fake_from_display(self_g, addr: int, slot: int) -> dict:
                    self_g.nodes[addr] = {'address': addr, 'owner_slot': slot, 'own_visible': False, 'kind': 'container'}
                    return {'as3': addr + 0x100, 'traits': 0x777, 'display': addr, 'owner_slot': slot, 'own_visible': False}

                with patch(f'{mod_path}.read_ui_scheduler_components', side_effect=lambda *_a, **_k: mem.registry_dict()), \
                     patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _fake_from_display), \
                     patch(f'{mod_path}._cached_class_name', return_value=cls_name), \
                     patch(f'{mod_path}._read_field_fast', return_value=False), \
                     patch(f'{mod_path}._read_reference_fast', return_value=None):
                    snap_cold = caller(sess, cache, mem)
                    self.assertIsNotNone(snap_cold)
                    self.assertEqual(mem.scheduler_calls, 1)
                    self.assertIn(hud_key, cache.hud_roots_fast)

                    # Warm call must NOT touch read_ui_scheduler_components!
                    snap_warm = caller(sess, cache, mem)
                    self.assertIsNotNone(snap_warm)
                    self.assertEqual(mem.scheduler_calls, 1)

        # Also verify compass (CockpitGaugePanelApp + TargetSightsApp) & galaxy_map_labels
        def _call_map_overlay(s, c, _m):
            s.begin()
            return _read_galaxy_map_labels_overlay(
                ModuleWatchReads(s, Limits(max_requests=2000, max_seconds=5.0), emit=None),
                mem.module_base, c,
            )

        for hud_key, cls_name, mod_path, fn_call in (
            ('compass', 'CockpitGaugePanelApp', 'native.hubs.scaleform.hud.compass',
             lambda s, c, m: read_compass_state(s, game=m.game, cache=c)),
            ('galaxy_map_labels', 'GalaxyMapLabelsApp', 'native.hubs.scaleform.screens.map_ui',
             _call_map_overlay),
        ):
            with self.subTest(hud_key=hud_key):
                mem = _SchedulerHudMemory(app_cls=cls_name, count=2)
                sess = mem.make_session(supports_read_batch=True)
                cache = UISessionCache(mem.module_base)
                res0 = mem.rom.resources[0]
                res1 = mem.rom.resources[1]

                # For compass, let res1 be TargetSightsApp so missing_optional=False; for map_ui, res0 only.
                def _cls_map(_g, obj, _c):
                    if obj['display'] == mem.rom.root:
                        return cls_name
                    return 'TargetSightsApp' if hud_key == 'compass' else 'OtherApp'

                # Link res1 to a distinct root if needed for compass
                chain_calls = 0

                def _fake_chain(io_a, mb_a, res_a, slot_a, mgr_a):
                    nonlocal chain_calls
                    chain_calls += 1
                    if res_a == res0:
                        return _read_resource_chain_fast(io_a, mb_a, res_a, slot_a, mgr_a)
                    return {
                        'resource': hex(res_a), 'resource_owner_slot': hex(slot_a), 'manager': hex(mgr_a),
                        'holder': hex(mem.rom.holder + 0x100), 'root': hex(mem.rom.root + 0x1000),
                        'root_owner_slot': hex(mem.rom.stage + 0x110),
                    }

                def _fake_from_display2(self_g, addr: int, slot: int) -> dict:
                    self_g.nodes[addr] = {'address': addr, 'owner_slot': slot, 'own_visible': False, 'kind': 'container'}
                    return {'as3': addr + 0x100, 'traits': addr, 'display': addr, 'owner_slot': slot, 'own_visible': False}

                with patch(f'{mod_path}.read_ui_scheduler_components', side_effect=lambda *_a, **_k: mem.registry_dict()), \
                     patch(f'{mod_path}._read_resource_chain_fast', side_effect=_fake_chain), \
                     patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _fake_from_display2), \
                     patch(f'{mod_path}._cached_class_name', side_effect=_cls_map), \
                     patch(f'{mod_path}._read_field_fast', return_value=False), \
                     patch(f'{mod_path}._read_reference_fast', return_value=None):
                    fn_call(sess, cache, mem)
                    self.assertEqual(mem.scheduler_calls, 1)
                    self.assertIn(hud_key, cache.hud_roots_fast)
                    fn_call(sess, cache, mem)
                    self.assertEqual(mem.scheduler_calls, 1)

    def test_m22_batched_fields_and_refs_across_hud_widgets_and_root_select(self) -> None:
        from native.hubs.scaleform.hud.combat import _read_cockpit_hud_ring, _read_target_sights, _read_weapon_slot_item
        from native.hubs.scaleform.hud.ship_computer import _is_check_item_completed, _read_objectives_panel
        from native.hubs.scaleform.hud.survival import _read_interdiction_app
        from native.hubs.scaleform.hud.telemetry import _read_target_shields_state
        from native.hubs.scaleform.root_select import _is_chat_overlay_active
        from native.hubs.scaleform.screens.widgets import (
            _peek_active_panel_tab_title,
            _read_numeric_stepper_texts,
            _read_slider_texts,
        )

        # 1. survival._read_interdiction_app batches (_progress0, _progress1) in 1 read_many.
        g = _BatchMemoryGraph()
        cache = UISessionCache(g.base)
        g.alloc_slots(0x10, [('interdictionRing', 'reference_wrapper', 0x20)])
        g.alloc_slots(0x11, [('_progress0', 'number', 0x30), ('_progress1', 'number', 0x38)])
        root = {'as3': 0x1000, 'owner_slot': 0x100, 'traits': 0x10, 'own_visible': True}
        ring = {'as3': 0x2000, 'owner_slot': 0x1020, 'traits': 0x11, 'own_visible': True}
        g.put_ref(0x1000, 0x20, 0x2000, ring)
        g.put_field(0x2000, 0x30, 'number', 0.65)
        g.put_field(0x2000, 0x38, 'number', 0.25)
        act, esc, teth = _read_interdiction_app(g, root, cache)
        self.assertTrue(act)
        self.assertAlmostEqual(esc, 0.65)
        self.assertAlmostEqual(teth, 0.25)
        self.assertEqual(len(g.batch_calls), 1)
        self.assertEqual(len(g.batch_calls[0]), 2)

        # 2. telemetry._read_target_shields_state batches shield clip & scalar fallbacks.
        g2 = _BatchMemoryGraph()
        c2 = UISessionCache(g2.base)
        g2.alloc_slots(0x20, [('targetShields', 'reference_wrapper', 0x20)])
        g2.alloc_slots(0x21, [
            ('shields', 'reference_wrapper', 0x20),
            ('shields1', 'reference_wrapper', 0x28),
            ('shields2', 'reference_wrapper', 0x30),
            ('shields4', 'reference_wrapper', 0x38),
            ('shields6', 'reference_wrapper', 0x40),
            ('currShieldState', 'int32', 0x48),
            ('currShieldValue', 'number', 0x50),
        ])
        g2.alloc_slots(0x22, [
            ('overcharge', 'reference_wrapper', 0x20),
            ('active', 'reference_wrapper', 0x28),
            ('recharging', 'reference_wrapper', 0x30),
            ('off', 'reference_wrapper', 0x38),
        ])
        ts_obj = {'as3': 0x3000, 'owner_slot': 0x300, 'traits': 0x21, 'own_visible': True}
        clip_obj = {'as3': 0x4000, 'owner_slot': 0x400, 'traits': 0x22, 'own_visible': True}
        recharging_obj = {'as3': 0x4500, 'owner_slot': 0x450, 'traits': 0x23, 'own_visible': True}
        g2.put_ref(0x1000, 0x20, 0x3000, ts_obj)
        g2.put_ref(0x3000, 0x28, 0x4000, clip_obj)
        g2.put_ref(0x4000, 0x30, 0x4500, recharging_obj)
        g2.put_field(0x3000, 0x50, 'number', 0.42)
        st, pct = _read_target_shields_state(g2, {'as3': 0x1000, 'owner_slot': 0x100, 'traits': 0x20}, c2)
        self.assertEqual((st, pct), ('recharging', 42))
        self.assertTrue(any(len(b) == 4 for b in g2.batch_calls))

        # 3. combat: _read_weapon_slot_item & _read_target_sights & _read_cockpit_hud_ring batch.
        g3 = _BatchMemoryGraph()
        c3 = UISessionCache(g3.base)
        g3.alloc_slots(0x30, [
            ('_hiding', 'boolean', 0x10),
            ('_activeSide', 'int32', 0x14),
            ('_currentStatus', 'int32', 0x18),
            ('_blockedByUIMode', 'boolean', 0x1c),
            ('_analysisMode', 'boolean', 0x1d),
            ('lhs', 'reference_wrapper', 0x20),
            ('rhs', 'reference_wrapper', 0x28),
        ])
        slot_obj = {'as3': 0x5000, 'owner_slot': 0x500, 'traits': 0x30, 'own_visible': True}
        g3.put_field(0x5000, 0x10, 'boolean', False)
        g3.put_field(0x5000, 0x14, 'int32', 0)
        g3.put_field(0x5000, 0x18, 'int32', 3)
        g3.put_field(0x5000, 0x1c, 'boolean', False)
        g3.put_field(0x5000, 0x1d, 'boolean', False)
        ws = _read_weapon_slot_item(
            g3, slot_obj, 'Hardpoint', is_utility=False,
            root_analysis_mode=False, root_firegroup_warning=False, cache=c3,
        )
        self.assertIsNotNone(ws)
        self.assertEqual(ws.side, 'left')
        self.assertEqual(ws.status_code, 3)
        # Scalar batch + lhs/rhs ref batch both executed via read_many.
        self.assertGreaterEqual(len(g3.batch_calls), 2)

        g3b = _BatchMemoryGraph()
        c3b = UISessionCache(g3b.base)
        g3b.alloc_slots(0x31, [
            ('_analysisMode', 'boolean', 0x10),
            ('_showFiregroupWarning', 'boolean', 0x11),
            ('_arc', 'reference_wrapper', 0x20),
            ('_utilityContainer', 'reference_wrapper', 0x28),
        ])
        _read_cockpit_hud_ring(g3b, {'as3': 0x6000, 'owner_slot': 0x600, 'traits': 0x31}, c3b)
        self.assertGreaterEqual(len(g3b.batch_calls), 2)

        g3c = _BatchMemoryGraph()
        c3c = UISessionCache(g3c.base)
        g3c.alloc_slots(0x32, [
            ('_largeIndicators', 'reference_wrapper', 0x20),
            ('_mediumIndicators', 'reference_wrapper', 0x28),
            ('_smallIndicators', 'reference_wrapper', 0x30),
        ])
        _read_target_sights(g3c, {'as3': 0x7000, 'owner_slot': 0x700, 'traits': 0x32}, c3c)
        self.assertEqual(len(g3c.batch_calls), 1)
        self.assertEqual(len(g3c.batch_calls[0]), 3)

        # 4. ship_computer._is_check_item_completed & _read_objectives_panel batch.
        g4 = _BatchMemoryGraph()
        c4 = UISessionCache(g4.base)
        g4.alloc_slots(0x40, [('_checked', 'boolean', 0x10), ('_completed', 'boolean', 0x11)])
        g4.put_field(0x8000, 0x10, 'boolean', True)
        self.assertTrue(_is_check_item_completed(
            g4, {'address': 0x800}, {'as3': 0x8000, 'owner_slot': 0x800, 'traits': 0x40}, c4,
        ))
        self.assertEqual(len(g4.batch_calls), 1)

        # 5. widgets: _peek_active_panel_tab_title, _read_numeric_stepper_texts, _read_slider_texts batch.
        g5 = _BatchMemoryGraph()
        c5 = UISessionCache(g5.base)
        g5.alloc_slots(0x50, [
            ('_highlighted', 'boolean', 0x10),
            ('_inFocus', 'boolean', 0x11),
            ('_toggled', 'boolean', 0x12),
            ('label', 'reference_wrapper', 0x20),
        ])
        tab_node = {'address': 0x9100, 'owner_slot': 0x910, 'kind': 'container', 'own_visible': True}
        tab_obj = {'as3': 0x9200, 'owner_slot': 0x910, 'traits': 0x50, 'display': 0x9100, 'own_visible': True}
        lbl_obj = {'as3': 0x9300, 'owner_slot': 0x920, 'text': 'NAVIGATION', 'own_visible': True}
        g5._instances[(0x9100, 0)] = tab_obj
        g5.class_names_map[0x50] = 'components::PanelTab'
        g5.put_field(0x9200, 0x11, 'boolean', True)
        g5.put_ref(0x9200, 0x20, 0x9300, lbl_obj, text=True)
        anc_node = {'address': 0x9000, 'owner_slot': 0x900, 'kind': 'container', 'own_visible': True}
        g5.children_map[0x9000] = [tab_node]
        title = _peek_active_panel_tab_title(
            g5, {'address': 0x9050}, None, ((anc_node, 'components::HUDPanel'),), c5,
            root_class='CockpitExternalPanelApp',
        )
        self.assertEqual(title, 'NAVIGATION')
        self.assertEqual(len(g5.batch_calls), 1)
        self.assertEqual(len(g5.batch_calls[0]), 3)

        g6 = _BatchMemoryGraph()
        c6 = UISessionCache(g6.base)
        g6.alloc_slots(0x51, [
            ('_currValue', 'number', 0x10),
            ('_newValue', 'number', 0x18),
            ('_maxValue', 'number', 0x20),
        ])
        st_obj = {'as3': 0xA000, 'owner_slot': 0xA00, 'traits': 0x51}
        g6.put_field(0xA000, 0x10, 'number', 3.0)
        g6.put_field(0xA000, 0x20, 'number', 10.0)
        st_texts = _read_numeric_stepper_texts(g6, {'address': 0xA00, 'owner_slot': 0xA00, 'kind': 'container'}, st_obj, c6)
        self.assertEqual(st_texts, ('3 / 10',))
        self.assertEqual(len(g6.batch_calls), 1)
        self.assertEqual(len(g6.batch_calls[0]), 3)

        # Synthetic graph.value returning NaN falls back cleanly to int32 / _newValue just like _read_number_field.
        g6_nan = SimpleNamespace(
            nodes={},
            value=lambda _item, fld, kind: (
                float('nan') if (fld == '_currValue' and kind == 'number')
                else (7 if (fld == '_currValue' and kind == 'int32') else None)
            ),
        )
        self.assertEqual(
            _read_numeric_stepper_texts(g6_nan, {'address': 0xA00, 'owner_slot': 0xA00, 'kind': 'container'}, st_obj, None),
            ('7',),
        )

        g7 = _BatchMemoryGraph()
        c7 = UISessionCache(g7.base)
        g7.alloc_slots(0x52, [
            ('_currValue', 'int32', 0x10),
            ('_value', 'int32', 0x14),
            ('_minValue', 'number', 0x18),
            ('_maxValue', 'number', 0x20),
        ])
        sl_obj = {'as3': 0xB000, 'owner_slot': 0xB00, 'traits': 0x52}
        g7.put_field(0xB000, 0x10, 'int32', 50)
        g7.put_field(0xB000, 0x18, 'number', 0.0)
        g7.put_field(0xB000, 0x20, 'number', 100.0)
        sl_texts = _read_slider_texts(g7, {'address': 0xB00, 'owner_slot': 0xB00, 'kind': 'container'}, sl_obj, (), c7)
        self.assertEqual(sl_texts, ('50%',))
        self.assertGreaterEqual(len(g7.batch_calls), 2)

        # 6. root_select._is_chat_overlay_active batches _content/content & focus flags.
        g8 = _BatchMemoryGraph()
        c8 = UISessionCache(g8.base)
        g8.alloc_slots(0x60, [('_content', 'reference_wrapper', 0x10), ('content', 'reference_wrapper', 0x18)])
        g8.alloc_slots(0x61, [
            ('_isChildFocused', 'boolean', 0x10),
            ('_isFocused', 'boolean', 0x11),
            ('textChatPanel', 'reference_wrapper', 0x20),
        ])
        g8.alloc_slots(0x62, [
            ('_isExpanded', 'boolean', 0x10),
            ('_inFocus', 'boolean', 0x11),
            ('_isChildFocused', 'boolean', 0x12),
            ('_isFocused', 'boolean', 0x13),
        ])
        c_obj = {'as3': 0xC100, 'owner_slot': 0xC010, 'traits': 0x61, 'own_visible': True}
        tcp_obj = {'as3': 0xC200, 'owner_slot': 0xC120, 'traits': 0x62, 'own_visible': True}
        g8.put_ref(0xC000, 0x10, 0xC100, c_obj)
        g8.put_ref(0xC100, 0x20, 0xC200, tcp_obj)
        g8.put_field(0xC200, 0x10, 'boolean', True)
        self.assertTrue(_is_chat_overlay_active(g8, {'as3': 0xC000, 'owner_slot': 0xC00, 'traits': 0x60}, c8))
        self.assertTrue(any(len(b) == 4 for b in g8.batch_calls))

        # 7. root_select._try_select_active_root_fast preserves hud_roots_fast on isOpen change,
        #    and clears hud_roots_fast on structural scheduler/group mismatch.
        from native.hubs.scaleform.root_select import _try_select_active_root_fast
        mem_rs = _SchedulerHudMemory()
        sess_rs = mem_rs.make_session(supports_read_batch=True)
        sess_rs.begin()
        io_rs = ModuleWatchReads(sess_rs, Limits(max_requests=2000, max_seconds=5.0), emit=None)
        cache_rs = UISessionCache(mem_rs.module_base)
        cache_rs.hud_roots_fast['telemetry'] = {'resources': frozenset({0x100}), 'holders': frozenset({0xA1})}
        cache_rs.active_root_fast = {
            'gui_focus': 0,
            'module_base': mem_rs.module_base,
            'group_count': 999,  # mismatch!
            'group_array': mem_rs.group_row_addr,
        }
        self.assertIsNone(_try_select_active_root_fast(io_rs, mem_rs.module_base, gui_focus=0, cache=cache_rs))
        self.assertEqual(cache_rs.hud_roots_fast, {})

    def test_m25_map_ui_removes_unused_current_item_details_read(self) -> None:
        from unittest.mock import Mock
        from native.hubs.scaleform.screens.map_ui import _read_galaxy_map_labels_overlay

        fake_io = Mock()
        module_base = 0x2000
        seen_flds: list[str] = []

        refs = {
            (0x320, '_itemUI'): {'as3': 0x420, 'display': 0x420, 'own_visible': True},
            (0x420, 'focusedItemDetails'): {'as3': 0x421, 'display': 0x421, 'own_visible': True},
            (0x420, 'currentItemDetails'): {'as3': 0x422, 'display': 0x422, 'own_visible': True},
        }
        fields = {
            (0x320, '_isOpen'): True,
            (0x421, '_desiredVisiblity'): True,
            (0x422, '_desiredVisiblity'): True,
        }
        strings = {
            (0x421, '_label'): 'SOL',
            (0x422, '_label'): 'UNUSED_CURRENT',
        }

        def _fake_ref(_g, obj, fld, _c, **_kw):
            seen_flds.append(fld)
            return refs.get((obj['as3'], fld))

        fake_graph = Mock()
        fake_graph.nodes = {}
        fake_graph.from_display.return_value = {'as3': 0x320, 'own_visible': True}

        with patch('native.hubs.scaleform.screens.map_ui.read_ui_scheduler_components',
                   return_value={'components': [0]}), \
             patch('native.hubs.scaleform.screens.map_ui._read_registered_resources_fast',
                   return_value={'settled': True, 'manager': '0x10', 'resources': [{'resource': '0x100', 'node': '0x200'}]}), \
             patch('native.hubs.scaleform.screens.map_ui._read_resource_chain_fast',
                   return_value={'root': '0x320', 'root_owner_slot': '0x321', 'holder': '0x520'}), \
             patch('native.hubs.scaleform.screens.map_ui.DiscoveryPacket', return_value=fake_graph), \
             patch('native.hubs.scaleform.screens.map_ui._cached_class_name', return_value='GalaxyMapLabelsApp'), \
             patch('native.hubs.scaleform.screens.map_ui._read_field_fast',
                   side_effect=lambda _g, obj, fld, _k, _c: fields.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.screens.map_ui._read_string_field_fast',
                   side_effect=lambda _g, obj, fld, _c: strings.get((obj['as3'], fld))), \
             patch('native.hubs.scaleform.screens.map_ui._read_reference_fast', side_effect=_fake_ref):
            res = _read_galaxy_map_labels_overlay(fake_io, module_base, UISessionCache(module_base))
            self.assertIsNotNone(res)
            self.assertEqual(res['focused']['label'], 'SOL')
            self.assertIsNone(res['selected'])
            self.assertIsNone(res['current'])
            self.assertNotIn('currentItemDetails', seen_flds)

            # When focused and selected are absent, overlay returns None even if currentItemDetails existed.
            refs.pop((0x420, 'focusedItemDetails'))
            seen_flds.clear()
            res_empty = _read_galaxy_map_labels_overlay(fake_io, module_base, UISessionCache(module_base))
            self.assertIsNone(res_empty)
            self.assertNotIn('currentItemDetails', seen_flds)

    def test_h20_compass_early_break_does_not_poison_warm_location_pointer(self) -> None:
        from native.hubs.scaleform.hud.compass import read_compass_state
        from native.hubs.scaleform.hud.compass_math import _DISPLAY_GEOM_PTR_OFFSET

        mem = _SchedulerHudMemory(app_cls='CockpitGaugePanelApp')
        sess = mem.make_session(supports_read_batch=True)
        cache = UISessionCache(mem.module_base)
        res0 = mem.rom.resources[0]
        cmp_visible = True

        def _fake_chain(io_a, mb_a, res_a, slot_a, mgr_a):
            if res_a == res0:
                return _read_resource_chain_fast(io_a, mb_a, res_a, slot_a, mgr_a)
            return {
                'resource': hex(res_a),
                'resource_owner_slot': hex(slot_a),
                'manager': hex(mgr_a),
                'holder': hex(mem.rom.holder + 0x100),
                'root': hex(mem.rom.root + 0x1000),
                'root_owner_slot': hex(mem.rom.stage + 0x110),
            }

        def _fake_from_display(self_g, addr: int, slot: int) -> dict:
            self_g.nodes[addr] = {'address': addr, 'owner_slot': slot, 'own_visible': True, 'kind': 'container'}
            return {'as3': addr + 0x100, 'traits': addr, 'display': addr, 'owner_slot': slot, 'own_visible': True}

        def _fake_cls(_g, obj: dict, _c) -> str:
            return 'CockpitGaugePanelApp' if obj['display'] == mem.rom.root else 'TargetSightsApp'

        def _fake_ref(_g, obj: dict, fld: str, _c, **_kw):
            if obj['as3'] == mem.rom.root + 0x100 and fld in ('_content', 'content'):
                return {'as3': 0xA0001, 'display': 0xB0001, 'traits': 0xC0001, 'own_visible': True}
            if obj['as3'] == 0xA0001 and fld == 'compass':
                return {'as3': 0xA0002, 'display': 0xB0002, 'traits': 0xC0002, 'own_visible': cmp_visible}
            if obj['as3'] == 0xA0002 and fld == 'pointer':
                return {'as3': 0xA0003, 'display': 0xB0003, 'traits': 0xC0003, 'own_visible': True}
            return None

        def _fake_field(_g, obj: dict, fld: str, _kind: str, _c):
            if obj['as3'] == 0xA0002 and fld == '_prevDir':
                return 1 if cmp_visible else 0
            return None

        mem.heap_mem[(0xB0003 + _DISPLAY_GEOM_PTR_OFFSET, 8)] = struct.pack('<Q', 0xD0000)
        mem.heap_mem[(0xD0000, 8)] = struct.pack('<2i', 0, 0)

        with patch('native.hubs.scaleform.hud.compass.read_ui_scheduler_components',
                   side_effect=lambda *_a, **_k: mem.registry_dict()), \
             patch('native.hubs.scaleform.hud.compass._read_resource_chain_fast', side_effect=_fake_chain), \
             patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _fake_from_display), \
             patch('native.hubs.scaleform.hud.compass._cached_class_name', side_effect=_fake_cls), \
             patch('native.hubs.scaleform.hud.compass._read_field_fast', side_effect=_fake_field), \
             patch('native.hubs.scaleform.hud.compass._read_reference_fast', side_effect=_fake_ref), \
             patch('native.hubs.scaleform.hud.compass._read_location_pointer', return_value=('Target', 45.0, True)):
            snap_cold = read_compass_state(sess, game=mem.game, cache=cache)
            self.assertIsNotNone(snap_cold)
            self.assertTrue(snap_cold.active)
            self.assertEqual(snap_cold.source, 'compass')

            # Compass turns off while TargetSightsApp has an active LocationPointer.
            # Warm path must not have cached a compass-only fast entry that omits TargetSightsApp.
            cmp_visible = False
            snap_warm = read_compass_state(sess, game=mem.game, cache=cache)
            self.assertIsNotNone(snap_warm)
            self.assertTrue(snap_warm.active)
            self.assertEqual(snap_warm.source, 'location_pointer')
            self.assertEqual(snap_warm.target_name, 'Target')

    def test_h20_transient_resource_failure_does_not_poison_hud_roots_fast(self) -> None:
        from native.hubs.scaleform.hud.combat import read_combat_hud
        from native.hubs.scaleform.hud.ship_computer import _read_notification_queue_text, _read_objectives_panel
        from native.hubs.scaleform.hud.survival import read_survival_hud

        # 1. survival: if an optional HUD resource (res1 = InterdictionApp) transiently fails
        #    during cold discovery, cache.hud_roots_fast['survival'] MUST NOT be poisoned.
        mem_sv = _SchedulerHudMemory(app_cls='NotificationsApp')
        sess_sv = mem_sv.make_session(supports_read_batch=True)
        cache_sv = UISessionCache(mem_sv.module_base)
        res0, res1 = mem_sv.rom.resources[0], mem_sv.rom.resources[1]
        res1_ready = False

        def _sv_chain(io_a, mb_a, res_a, slot_a, mgr_a):
            if res_a == res0:
                return _read_resource_chain_fast(io_a, mb_a, res_a, slot_a, mgr_a)
            if not res1_ready:
                raise ValueError('mid_initialization_vtable_mismatch')
            return {
                'resource': hex(res_a), 'resource_owner_slot': hex(slot_a), 'manager': hex(mgr_a),
                'holder': hex(mem_sv.rom.holder + 0x200), 'root': hex(mem_sv.rom.root + 0x2000),
                'root_owner_slot': hex(mem_sv.rom.stage + 0x110),
            }

        def _from_disp(self_g, addr: int, slot: int) -> dict:
            self_g.nodes[addr] = {'address': addr, 'owner_slot': slot, 'own_visible': False, 'kind': 'container'}
            return {'as3': addr + 0x100, 'traits': addr, 'display': addr, 'owner_slot': slot, 'own_visible': False}

        def _sv_cls(_g, obj: dict, _c) -> str:
            return 'NotificationsApp' if obj['display'] == mem_sv.rom.root else 'InterdictionApp'

        with patch('native.hubs.scaleform.hud.survival.read_ui_scheduler_components',
                   side_effect=lambda *_a, **_k: mem_sv.registry_dict()), \
             patch('native.hubs.scaleform.hud.survival._read_resource_chain_fast', side_effect=_sv_chain), \
             patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _from_disp), \
             patch('native.hubs.scaleform.hud.survival._cached_class_name', side_effect=_sv_cls), \
             patch('native.hubs.scaleform.hud.survival._read_field_fast', return_value=False), \
             patch('native.hubs.scaleform.hud.survival._read_reference_fast', return_value=None):
            snap1 = read_survival_hud(sess_sv, game=mem_sv.game, cache=cache_sv)
            self.assertIsNotNone(snap1)
            self.assertNotIn('survival', cache_sv.hud_roots_fast)

            # Once res1 initializes cleanly, cold scan succeeds and caches both targets.
            res1_ready = True
            snap2 = read_survival_hud(sess_sv, game=mem_sv.game, cache=cache_sv)
            self.assertIsNotNone(snap2)
            self.assertIn('survival', cache_sv.hud_roots_fast)
            self.assertEqual(len(cache_sv.hud_roots_fast['survival']['targets']), 2)

        # 2. combat: transient failure on res1 (TargetSightsApp) must not poison combat_all.
        mem_cb = _SchedulerHudMemory(app_cls='CockpitHUDRingApp')
        sess_cb = mem_cb.make_session(supports_read_batch=True)
        cache_cb = UISessionCache(mem_cb.module_base)
        c_res0, c_res1 = mem_cb.rom.resources[0], mem_cb.rom.resources[1]
        c_res1_ready = False

        def _cb_chain(io_a, mb_a, res_a, slot_a, mgr_a):
            if res_a == c_res0:
                return _read_resource_chain_fast(io_a, mb_a, res_a, slot_a, mgr_a)
            if not c_res1_ready:
                raise ValueError('mid_initialization_vtable_mismatch')
            return {
                'resource': hex(res_a), 'resource_owner_slot': hex(slot_a), 'manager': hex(mgr_a),
                'holder': hex(mem_cb.rom.holder + 0x300), 'root': hex(mem_cb.rom.root + 0x3000),
                'root_owner_slot': hex(mem_cb.rom.stage + 0x110),
            }

        def _cb_cls(_g, obj: dict, _c) -> str:
            return 'CockpitHUDRingApp' if obj['display'] == mem_cb.rom.root else 'TargetSightsApp'

        with patch('native.hubs.scaleform.hud.combat.read_ui_scheduler_components',
                   side_effect=lambda *_a, **_k: mem_cb.registry_dict()), \
             patch('native.hubs.scaleform.hud.combat._read_resource_chain_fast', side_effect=_cb_chain), \
             patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _from_disp), \
             patch('native.hubs.scaleform.hud.combat._cached_class_name', side_effect=_cb_cls), \
             patch('native.hubs.scaleform.hud.combat._read_field_fast', return_value=False), \
             patch('native.hubs.scaleform.hud.combat._read_reference_fast', return_value=None):
            snap_cb1 = read_combat_hud(sess_cb, game=mem_cb.game, cache=cache_cb, include_target_sights=True)
            self.assertIsNotNone(snap_cb1)
            self.assertNotIn('combat_all', cache_cb.hud_roots_fast)

            c_res1_ready = True
            snap_cb2 = read_combat_hud(sess_cb, game=mem_cb.game, cache=cache_cb, include_target_sights=True)
            self.assertIsNotNone(snap_cb2)
            self.assertIn('combat_all', cache_cb.hud_roots_fast)
            self.assertEqual(len(cache_cb.hud_roots_fast['combat_all']['targets']), 2)

        # 3. _UNSET sentinel parity: explicit q_ref=None / nps_ref=None must not trigger duplicate ref reads.
        ref_calls: list[str] = []
        fake_g = SimpleNamespace(nodes={}, menu=SimpleNamespace(children=lambda _n: []))
        with patch('native.hubs.scaleform.hud.ship_computer._read_reference_fast',
                   side_effect=lambda _g, _o, fld, _c, **_kw: ref_calls.append(fld) or None):
            self.assertIsNone(_read_notification_queue_text(fake_g, {}, 'middleNotification', None, q_ref=None))
            self.assertEqual(_read_objectives_panel(fake_g, {}, None, nps_ref=None), ())
            self.assertEqual(ref_calls, [])

    def test_h20_ship_computer_overlay_only_does_not_poison_info_or_all_cache(self) -> None:
        from native.hubs.scaleform.hud.ship_computer import read_ship_computer_hud

        mem = _SchedulerHudMemory(app_cls='HeadlockedTextApp', count=2)
        sess = mem.make_session(supports_read_batch=True)
        res0, res1 = mem.rom.resources[0], mem.rom.resources[1]

        def _sc_chain(io_a, mb_a, res_a, slot_a, mgr_a):
            if res_a == res0:
                return _read_resource_chain_fast(io_a, mb_a, res_a, slot_a, mgr_a)
            return {
                'resource': hex(res_a), 'resource_owner_slot': hex(slot_a), 'manager': hex(mgr_a),
                'holder': hex(mem.rom.holder + 0x400), 'root': hex(mem.rom.root + 0x4000),
                'root_owner_slot': hex(mem.rom.stage + 0x110),
            }

        def _from_disp(self_g, addr: int, slot: int) -> dict:
            self_g.nodes[addr] = {'address': addr, 'owner_slot': slot, 'own_visible': True, 'kind': 'container'}
            return {'as3': addr + 0x100, 'traits': addr, 'display': addr, 'owner_slot': slot, 'own_visible': True}

        def _sc_cls(_g, obj: dict, _c) -> str:
            return 'HeadlockedTextApp' if obj['display'] == mem.rom.root else 'TutorialApp'

        def _sc_ref(_g, obj: dict, fld: str, _c, **_kw):
            if obj.get('display') == mem.rom.root:
                return {
                    'content': {'as3': 0xD001, 'own_visible': True},
                }.get(fld)
            if obj['as3'] == 0xD001 and fld == 'displayBox':
                return {'as3': 0xD002, 'own_visible': True}
            if obj['as3'] == 0xD002 and fld == 'interior':
                return {'as3': 0xD003, 'own_visible': True}
            return None

        def _sc_text(_g, obj: dict, fld: str, _c):
            if obj['as3'] == 0xD003 and fld == 'textField':
                return 'HOLD TO LAUNCH'
            return None

        with patch('native.hubs.scaleform.hud.ship_computer.read_ui_scheduler_components',
                   side_effect=lambda *_a, **_k: mem.registry_dict()), \
             patch('native.hubs.scaleform.hud.ship_computer._read_resource_chain_fast', side_effect=_sc_chain), \
             patch('native.hubs.scaleform.discovery_packet.DiscoveryPacket.from_display', _from_disp), \
             patch('native.hubs.scaleform.hud.ship_computer._cached_class_name', side_effect=_sc_cls), \
             patch('native.hubs.scaleform.hud.ship_computer._read_field_fast', return_value=False), \
             patch('native.hubs.scaleform.hud.ship_computer._read_reference_fast', side_effect=_sc_ref), \
             patch('native.hubs.scaleform.hud.ship_computer._read_text_ref', side_effect=_sc_text):
            # 1. skip_overlay_scan=True with CockpitInfoPanelApp absent must NOT cache ship_computer_info.
            cache_info = UISessionCache(mem.module_base)
            snap_info = read_ship_computer_hud(sess, game=mem.game, cache=cache_info, skip_overlay_scan=True)
            self.assertIsNotNone(snap_info)
            self.assertEqual(snap_info.headlocked_text, 'HOLD TO LAUNCH')
            self.assertNotIn('ship_computer_info', cache_info.hud_roots_fast)

            # 2. skip_overlay_scan=False with both overlays present and CockpitInfoPanelApp absent
            #    must mark missing_optional=True (monitoring all components), not False.
            cache_all = UISessionCache(mem.module_base)
            snap_all = read_ship_computer_hud(sess, game=mem.game, cache=cache_all, skip_overlay_scan=False)
            self.assertIsNotNone(snap_all)
            self.assertIn('ship_computer_all', cache_all.hud_roots_fast)
            self.assertTrue(cache_all.hud_roots_fast['ship_computer_all']['missing_optional'])


if __name__ == '__main__':
    unittest.main()
