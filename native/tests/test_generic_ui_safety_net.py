"""Offline regression tests for Clue 3 generic_ui safety net & Hypothesis C bounded reflection."""
from __future__ import annotations

import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from elite_access.i18n import use_language
from native.collector.packet_session import Limits
from native.hubs.scaleform.constants import BUILD_ID, resolve_scaleform_profile
from native.hubs.scaleform.discovery_packet import DiscoveryPacket
from native.hubs.scaleform.focus_extract import _extract_focused_node_hit
from native.hubs.scaleform.labels import (
    CONTROL_FALLBACK_LABELS,
    GUI_FOCUS_TO_ROOT,
    NON_UI_HUD_APPS,
    POPUP_LABELS,
    ROOT_PRIORITY,
)
from native.hubs.scaleform.models import UISessionCache
from native.hubs.scaleform.root_select import _select_active_root
from native.hubs.scaleform.slot_reflection import (
    MAX_NEW_TRAITS_PER_TICK,
    MAX_REFLECTED_SLOTS,
    _build_abortable_read_many,
    reflect_fallback_control_fields,
    reflect_traits_schema,
)
from native.hubs.scaleform.watch_reads import ModuleWatchReads


_NEW_NON_UI_HUD_APPS: tuple[str, ...] = (
    'SaaHUDApp',
    'BasicLoadingScreenApp',
    'MenuBackgroundApp',
    'MouseCursorApp',
    'AnimationSandboxApp',
    'TutorialIntroApp',
    'GunnerHUDApp',
    'TurretHUDApp',
    'CockpitMiningRigApp',
    'HumanoidsTerminalStandByScreenApp',
    'ProvingGroundsIntroApp',
    'ProvingGroundsLoadingScreenApp',
    'ProvingGroundsSplashApp',
    'HumanoidMarkersApp',
    'HumanoidARApp',
    'HumanoidSubtitlesApp',
    'HumanoidWarningBoxApp',
)


class _SyntheticReflectionMemory:
    """In-memory AS3 instance + slot container fixture for Hypothesis C tests."""

    def __init__(self, *, total_slots: int, base_addr: int = 0x10000000, build_id: str = BUILD_ID) -> None:
        self.build_id = build_id
        self.module_base = 0x140000000
        self.module_size = 105_758_720
        self._regions: list[tuple[int, bytearray]] = []
        self.owner_slot = base_addr
        self.instance = base_addr + 0x1000
        self.display = base_addr + 0x2000
        self.traits = base_addr + 0x3000
        self.instance_span = 0x4000

        profile = resolve_scaleform_profile(build_id)
        assert profile is not None

        self._alloc(self.owner_slot, 0x100)
        self._alloc(self.instance, self.instance_span + 0x100)
        self._alloc(self.display, 0x200)
        self._alloc(self.traits, 0x100)
        self._alloc(base_addr + 0x10000, total_slots * 0x40 + 0x200)
        self._alloc(base_addr + 0x40000, total_slots * 0x40 + 0x200)
        self._alloc(base_addr + 0x80000, total_slots * 0x100 + 0x200)

        self.pack(self.owner_slot, '<Q', self.instance)
        self.pack(self.instance, '<Q', self.module_base + profile.display_as3_vtables[0])
        self.pack(self.instance + 0x28, '<Q', self.traits)
        self.pack(self.instance + 0x88, '<Q', self.display)
        self.pack(self.traits, '<Q', self.module_base + profile.as3_traits_vtable)

        rows_addr = base_addr + 0x10000
        self.pack(self.traits + 0x28, '<4Q', 0, 0, rows_addr, total_slots)

        self._str_cursor = base_addr + 0x80000
        self._node_cursor = base_addr + 0x40000
        self._slot_idx = 0
        self._data_off = 0x90
        self.total_slots = total_slots
        self.rows_addr = rows_addr

    def _alloc(self, addr: int, size: int) -> None:
        self._regions.append((addr, bytearray(size)))

    def _loc(self, addr: int, size: int) -> tuple[bytearray, int]:
        for base, buf in self._regions:
            if base <= addr and addr + size <= base + len(buf):
                return buf, addr - base
        raise ValueError(f'unmapped:{addr:#x}+{size}')

    def pack(self, addr: int, fmt: str, *vals) -> None:
        buf, off = self._loc(addr, struct.calcsize(fmt))
        struct.pack_into(fmt, buf, off, *vals)

    def write(self, addr: int, data: bytes) -> None:
        buf, off = self._loc(addr, len(data))
        buf[off:off + len(data)] = data

    def read_slice(self, addr: int, size: int) -> bytes:
        buf, off = self._loc(addr, size)
        return bytes(buf[off:off + size])

    def _alloc_string(self, text: str) -> int:
        raw = text.encode('utf-8')
        s_addr = self._str_cursor
        self._str_cursor += max(0x40, ((len(raw) + 0x3f) & ~0x3f))
        n_addr = self._node_cursor
        self._node_cursor += 0x40
        self.write(s_addr, raw)
        self.pack(n_addr, '<Q', s_addr)
        self.pack(n_addr + 32, '<I', len(raw))
        return n_addr

    def add_string_slot(self, name: str, value: str) -> None:
        assert self._slot_idx < self.total_slots
        row = self.rows_addr + self._slot_idx * 64
        name_node = self._alloc_string(name)
        val_node = self._alloc_string(value)
        off = self._data_off
        self._data_off += 8
        self.pack(self.instance + off, '<Q', val_node)
        self.pack(row, '<QqIi', name_node, -1, 9 << 6, off)
        self._slot_idx += 1

    def add_bool_slot(self, name: str, value: bool) -> None:
        assert self._slot_idx < self.total_slots
        row = self.rows_addr + self._slot_idx * 64
        name_node = self._alloc_string(name)
        off = self._data_off
        self._data_off += 8
        self.pack(self.instance + off, '<B', 1 if value else 0)
        self.pack(row, '<QqIi', name_node, -1, 5 << 6, off)
        self._slot_idx += 1

    def fill_padding_slots(self) -> None:
        while self._slot_idx < self.total_slots:
            row = self.rows_addr + self._slot_idx * 64
            name_node = self._alloc_string(f'pad_{self._slot_idx}')
            off = self._data_off
            self._data_off += 8
            self.pack(self.instance + off, '<i', self._slot_idx)
            self.pack(row, '<QqIi', name_node, -1, 6 << 6, off)
            self._slot_idx += 1


class _SyntheticSession:
    def __init__(self, mems: list[_SyntheticReflectionMemory], *, supports_read_batch: bool, packet_id: int = 1) -> None:
        self._mems = mems
        self.build_id = mems[0].build_id
        self.module_base = mems[0].module_base
        self.module_size = mems[0].module_size
        self.supports_read_batch = supports_read_batch
        self.max_read_batch_items = 64
        self.max_read_batch_bytes = 32768
        self.max_read_batch_line_chars = 3960
        self.effective_max_read_size = 65536
        self.effective_max_owner_span = 1_048_576
        self.packet_id = packet_id
        self.single_reads = 0
        self.batch_reads = 0

    def _read_one(self, key: tuple[int, int, int, int, int]) -> bytes:
        addr, size, slot, expected_owner, _span = key
        for m in self._mems:
            try:
                observed = struct.unpack('<Q', m.read_slice(slot, 8))[0]
                if observed != expected_owner:
                    raise ValueError('owner_anchor_mismatch')
                return m.read_slice(addr, size)
            except ValueError as exc:
                if str(exc) == 'owner_anchor_mismatch':
                    raise
                continue
        raise ValueError(f'unmapped:{addr:#x}')

    def read(self, address: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
        self.single_reads += 1
        return self._read_one((address, size, owner_slot, expected_owner, span))

    def read_batch(self, requests: tuple[tuple[int, int, int, int, int], ...]) -> tuple[bytes, ...]:
        if not self.supports_read_batch:
            raise RuntimeError('batch_disabled')
        self.batch_reads += 1
        return tuple(self._read_one(req) for req in requests)


def _make_item(mem: _SyntheticReflectionMemory) -> dict:
    return {
        'as3': mem.instance,
        'owner_slot': mem.owner_slot,
        'traits': mem.traits,
        'display': mem.display,
        'own_visible': True,
    }


def _make_graph(sess: _SyntheticSession) -> DiscoveryPacket:
    io = ModuleWatchReads(sess, Limits(max_requests=3200, max_seconds=30))
    graph = DiscoveryPacket(io, sess.module_base)
    for m in sess._mems:
        graph.instances[m.instance] = _make_item(m)
    return graph


class TestLabelsNonUiHudAppsAndLegacyContracts(unittest.TestCase):
    def test_17_new_non_ui_hud_apps_added_and_legacy_maps_preserved(self) -> None:
        self.assertGreaterEqual(len(NON_UI_HUD_APPS), 39)
        for cls in _NEW_NON_UI_HUD_APPS:
            with self.subTest(cls=cls):
                self.assertIn(cls, NON_UI_HUD_APPS)
                self.assertNotIn(cls, ROOT_PRIORITY)

        self.assertEqual(ROOT_PRIORITY['HumanoidHUDApp'], (4, 'humanoid_hud_overlay', 'Insight Hub'))
        self.assertNotIn('HumanoidHUDApp', NON_UI_HUD_APPS)

        self.assertEqual(set(GUI_FOCUS_TO_ROOT.keys()), {1, 2, 3, 4, 5, 6, 7, 8, 11})
        self.assertNotIn(9, GUI_FOCUS_TO_ROOT)
        self.assertNotIn(10, GUI_FOCUS_TO_ROOT)
        self.assertEqual(POPUP_LABELS['bookmarkMangementPopup'], 'Manage Bookmarks')
        self.assertEqual(POPUP_LABELS['bookmarkManagementPopup'], 'Manage Bookmarks')
        self.assertEqual(CONTROL_FALLBACK_LABELS['clearbtn'], 'Clear filters')
        self.assertEqual(CONTROL_FALLBACK_LABELS['clearBtn'], 'Clear playlist')
        for legacy in (
            'AccountLinkingApp',
            'NewCommanderScreen2App',
            'NewCommanderApp',
            'NewCommander2App',
            'AvatarEditorScreenApp',
            'CommanderCreatorApp',
            'HumanoidEditorApp',
            'InitialInteractiveScreenApp',
            'Elite4CockpitServicesPanelApp',
        ):
            self.assertIn(legacy, ROOT_PRIORITY)


class TestConditionalGenericUiRootSelect(unittest.TestCase):
    def _run_root_select(
        self,
        res_info: dict[int, tuple[str, bool | None, bool, bool]],
        *,
        gui_focus: int | None,
        live_focus_by_cls: dict[str, dict | None],
        cache: UISessionCache | None = None,
        batched: bool = False,
        secondary_ids: set[int] | None = None,
        holders_override: dict[int, int] | None = None,
    ):
        module_base = 0x140000000
        holders = {res: 0xA000 + res for res in res_info}
        if holders_override:
            holders.update(holders_override)
        secondary_set = secondary_ids or set()
        probed_chains: list[int] = []

        class _FakeIO:
            phase = 'discovery'
            module_read = None
            session = SimpleNamespace(supports_read_batch=batched, build_id=BUILD_ID)

            def read(self, addr, size, slot, owner, span):
                if addr == owner + 0x3a8 and size == 8:
                    return struct.pack('<Q', holders[owner])
                raise AssertionError(f'unexpected read {addr:#x}')

            def read_many(self, keys):
                return tuple(self.read(*k) for k in keys)

        def _fake_registry(*_a, **_k):
            return {
                'group_count': 1,
                'groups': [{'row_address': '0x9000'}],
                'records': [{
                    'record': '0x9100',
                    'record_owner_slot': '0x9008',
                    'vectors': {
                        'pending': {'capacity': 4, 'count': 0, 'address': '0x9200'},
                        'dispatch': {'capacity': 4, 'count': 0, 'address': '0x9300'},
                    },
                }],
                'components': [{'manager': '0x50000', 'manager_owner_slot': '0x50010', 'component': '0x50100'}],
            }

        def _fake_resources(io_arg, _base, _comp):
            io_arg._button_group_meta = {
                0x50000: {
                    'manager': 0x50000, 'manager_slot': 0x50010, 'component': 0x50100,
                    'first': 0x60000, 'last': 0x60000, 'stored_target_count': len(res_info),
                    'list_nodes': (), 'list_node_tmasks': (),
                },
            }
            return {
                'manager': '0x50000',
                'settled': True,
                'resources': [
                    {
                        'resource': hex(r),
                        'node': hex(0x60000 + i * 0x20),
                        'target_mask_set': (r not in secondary_set),
                    }
                    for i, r in enumerate(res_info)
                ],
            }

        def _fake_chain(_io, _base, res, slot, mgr):
            probed_chains.append(res)
            return {
                'resource': hex(res),
                'resource_owner_slot': hex(slot),
                'manager': hex(mgr),
                'holder': hex(holders[res]),
                'movie': hex(res + 0x10),
                'script_root': hex(res + 0x20),
                'stage': hex(res + 0x30),
                'root': hex(res + 0x100),
                'root_owner_slot': hex(res + 0x110),
            }

        class _FakeDP:
            def __init__(self, _io, _base):
                self.nodes = {}

            def from_display(self, root_addr, slot):
                res = root_addr - 0x100
                cls, is_open, is_closing, own_vis = res_info[res]
                self.nodes[root_addr] = {
                    'address': root_addr, 'owner_slot': slot, 'bridge_index': 0,
                    'own_visible': own_vis, 'kind': 'container',
                }
                return {
                    'as3': res + 0x200, 'traits': res, 'owner_slot': slot,
                    'display': root_addr, 'instance_vtable_rva': 0x1234,
                    'own_visible': own_vis, 'class': cls,
                    'values': {'isOpen': is_open, 'isClosing': is_closing},
                }

            def class_name(self, item):
                return item['class']

            def value(self, item, name, _kind):
                val = item['values'][name]
                if val is None:
                    raise ValueError('missing')
                return val

        def _fake_fm(graph, *, chain, root, root_class, cache=None):
            return live_focus_by_cls.get(root_class)

        def _fake_slot_off(_g, _item, name, _kind, _c):
            return 0x40 if name == 'isOpen' else (0x41 if name == 'isClosing' else None)

        io = _FakeIO()
        with patch('native.hubs.scaleform.root_select.read_ui_scheduler_components', side_effect=_fake_registry), \
             patch('native.hubs.scaleform.root_select._read_registered_resources_fast', side_effect=_fake_resources), \
             patch('native.hubs.scaleform.root_select._read_resource_chain_fast', side_effect=_fake_chain), \
             patch('native.hubs.scaleform.root_select.DiscoveryPacket', _FakeDP), \
             patch('native.hubs.scaleform.root_select._read_focus_via_focus_manager', side_effect=_fake_fm), \
             patch('native.hubs.scaleform.root_select._walk_focus_tree', return_value=None), \
             patch('native.hubs.scaleform.root_select._resolve_slot_offset', side_effect=_fake_slot_off):
            chosen = _select_active_root(io, module_base, gui_focus=gui_focus, cache=cache)
        return chosen, io, probed_chains

    def test_generic_ui_conditional_on_none_0_5_and_fail_closed_on_1_to_4_and_6_to_11(self) -> None:
        hit = {'control_class': 'core.components::Button', 'texts': ('Apply',)}
        for gf in (None, 0, 5):
            with self.subTest(allowed_gui_focus=gf):
                chosen, io, _probed = self._run_root_select(
                    {0x1000: ('CustomOperationsPanelApp', True, False, True)},
                    gui_focus=gf,
                    live_focus_by_cls={'CustomOperationsPanelApp': hit},
                )
                self.assertIsNotNone(chosen)
                self.assertEqual(chosen[1], 'CustomOperationsPanelApp')
                self.assertEqual(chosen[2], 'generic_ui')
                self.assertEqual(getattr(io, '_pre_extracted_focus_hit', None), hit)

                # Without live focus, generic_ui stays fail-closed (None).
                chosen_no_focus, _io2, _p2 = self._run_root_select(
                    {0x1000: ('CustomOperationsPanelApp', True, False, True)},
                    gui_focus=gf,
                    live_focus_by_cls={'CustomOperationsPanelApp': None},
                )
                self.assertIsNone(chosen_no_focus)

        # Cockpit panels (1..4), maps (6..8), FSS/SAA (9..10), and Codex (11) stay strictly fail-closed.
        for gf in (1, 2, 3, 4, 6, 7, 8, 9, 10, 11):
            with self.subTest(blocked_gui_focus=gf):
                chosen_blocked, _io3, _p3 = self._run_root_select(
                    {0x1000: ('CustomOperationsPanelApp', True, False, True)},
                    gui_focus=gf,
                    live_focus_by_cls={'CustomOperationsPanelApp': hit},
                )
                self.assertIsNone(chosen_blocked)

    def test_map_ui_and_cockpit_codex_never_displaced_and_unfocused_backdrop_falls_through(self) -> None:
        hit = {'control_class': 'core.components::Button', 'texts': ('Claim',)}
        for gf in (6, 7, 8):
            with self.subTest(gui_focus=gf):
                chosen, _io, _p = self._run_root_select(
                    {
                        0x1000: ('MapUIApp', True, False, True),
                        0x2000: ('CustomModalApp', True, False, True),
                    },
                    gui_focus=gf,
                    live_focus_by_cls={'MapUIApp': None, 'CustomModalApp': hit},
                )
                self.assertIsNotNone(chosen)
                self.assertEqual(chosen[1], 'MapUIApp')
                self.assertEqual(chosen[2], 'map_ui')

        for gf, reg_cls in (
            (1, 'CockpitInternalPanelApp'),
            (2, 'CockpitExternalPanelApp'),
            (3, 'ChatWindowApp'),
            (4, 'RolePanel3App'),
            (11, 'CodexApp'),
        ):
            with self.subTest(gui_focus=gf, reg_cls=reg_cls):
                chosen, _io, _p = self._run_root_select(
                    {
                        0x1000: (reg_cls, True, False, True),
                        0x2000: ('CustomModalApp', True, False, True),
                    },
                    gui_focus=gf,
                    live_focus_by_cls={reg_cls: None, 'CustomModalApp': hit},
                )
                self.assertIsNotNone(chosen)
                self.assertEqual(chosen[1], reg_cls)

        # In GuiFocus in (None, 0, 5), unfocused backdrop (MainMenuApp / Elite4CockpitServicesPanelApp)
        # yields to a focused generic_ui overlay, and falls back to first_registered if none has focus.
        for gf, backdrop_cls in (
            (None, 'MainMenuApp'),
            (0, 'MainMenuApp'),
            (5, 'Elite4CockpitServicesPanelApp'),
        ):
            with self.subTest(fallthrough_gf=gf, backdrop_cls=backdrop_cls):
                chosen_ft, io_ft, _p = self._run_root_select(
                    {
                        0x1000: (backdrop_cls, True, False, True),
                        0x2000: ('StarportRosterLoungeApp', True, False, True),
                    },
                    gui_focus=gf,
                    live_focus_by_cls={backdrop_cls: None, 'StarportRosterLoungeApp': hit},
                )
                self.assertIsNotNone(chosen_ft)
                self.assertEqual(chosen_ft[1], 'StarportRosterLoungeApp')
                self.assertEqual(chosen_ft[2], 'generic_ui')
                self.assertEqual(getattr(io_ft, '_pre_extracted_focus_hit', None), hit)

                chosen_reg, _io_reg, _p2 = self._run_root_select(
                    {
                        0x1000: (backdrop_cls, True, False, True),
                        0x2000: ('StarportRosterLoungeApp', True, False, True),
                    },
                    gui_focus=gf,
                    live_focus_by_cls={backdrop_cls: None, 'StarportRosterLoungeApp': None},
                )
                self.assertIsNotNone(chosen_reg)
                self.assertEqual(chosen_reg[1], backdrop_cls)

    def test_non_ui_hud_apps_blocked_across_fss_saa_map_and_all_new_overlays(self) -> None:
        hit = {'control_class': 'core.components::Button', 'texts': ('ShouldNotSpeak',)}
        for gf, hud_cls in (
            (9, 'FssHUDApp'),
            (10, 'SaaHUDApp'),
            (6, 'GalaxyMapLabelsApp'),
            (7, 'MapUILoadingApp'),
        ):
            with self.subTest(gui_focus=gf, hud_cls=hud_cls):
                chosen, _io, _p = self._run_root_select(
                    {0x1000: (hud_cls, True, False, True)},
                    gui_focus=gf,
                    live_focus_by_cls={hud_cls: hit},
                )
                self.assertIsNone(chosen)

        for hud_cls in _NEW_NON_UI_HUD_APPS:
            for gf in (None, 0, 5):
                with self.subTest(hud_cls=hud_cls, gui_focus=gf):
                    chosen, _io, _p = self._run_root_select(
                        {0x1000: (hud_cls, True, False, True)},
                        gui_focus=gf,
                        live_focus_by_cls={hud_cls: hit},
                    )
                    self.assertIsNone(chosen)

        # HumanoidHUDApp with no visible wheel fails closed across all gui_focus values.
        with patch('native.hubs.scaleform.root_select.extract_humanoid_wheel_focus', return_value=None):
            for gf in (None, 0, 1, 2, 5, 6, 9, 10, 11):
                with self.subTest(humanoid_hud_closed_gf=gf):
                    chosen, _io, _p = self._run_root_select(
                        {0x1000: ('HumanoidHUDApp', True, False, True)},
                        gui_focus=gf,
                        live_focus_by_cls={'HumanoidHUDApp': hit},
                    )
                    self.assertIsNone(chosen)

        # Cached NON_UI_HUD_APPS at GuiFocus=2 must be pre-skipped without chain probing,
        # and at GuiFocus=5 behind an open StationMenu2App must break without chain probing.
        cache_cockpit = UISessionCache(0x140000000)
        cache_cockpit.set_resource_class(0x1000, 'FssHUDApp', 0x1100, holder_addr=0xB000)
        chosen_c, _io_c, probed_c = self._run_root_select(
            {0x1000: ('FssHUDApp', True, False, True)},
            gui_focus=2,
            live_focus_by_cls={'FssHUDApp': hit},
            cache=cache_cockpit,
        )
        self.assertIsNone(chosen_c)
        self.assertEqual(probed_c, [])

        cache_saa = UISessionCache(0x140000000)
        cache_saa.set_resource_class(0x1000, 'SaaHUDApp', 0x1100, holder_addr=0xB000)
        cache_saa.set_resource_class(0x2000, 'StationMenu2App', 0x1200, holder_addr=0xC000)
        chosen_s, _io_s, probed_s = self._run_root_select(
            {
                0x1000: ('SaaHUDApp', True, False, True),
                0x2000: ('StationMenu2App', True, False, True),
            },
            gui_focus=5,
            live_focus_by_cls={'SaaHUDApp': hit, 'StationMenu2App': hit},
            cache=cache_saa,
        )
        self.assertIsNotNone(chosen_s)
        self.assertEqual(chosen_s[1], 'StationMenu2App')
        self.assertNotIn(0x1000, probed_s)

    def test_higher_checks_tracks_closed_generic_peer_in_none_0_5(self) -> None:
        hit = {'control_class': 'core.components::Button', 'texts': ('Continue',)}
        for gf, reg_cls in ((0, 'MainMenuApp'), (5, 'StationMenu2App')):
            with self.subTest(gui_focus=gf, reg_cls=reg_cls):
                cache = UISessionCache(0x140000000)
                chosen, _io, _p = self._run_root_select(
                    {
                        0x1000: (reg_cls, True, False, True),
                        0x2000: ('CustomRouteModalApp', False, False, True),
                    },
                    gui_focus=gf,
                    live_focus_by_cls={reg_cls: hit, 'CustomRouteModalApp': None},
                    cache=cache,
                    batched=True,
                )
                self.assertIsNotNone(chosen)
                self.assertEqual(chosen[1], reg_cls)
                self.assertIsNotNone(cache.active_root_fast)
                self.assertEqual(
                    [hc['resource'] for hc in cache.active_root_fast['higher_prio_checks']],
                    [0x2000],
                )

    def test_cached_non_ui_and_disallowed_generic_preskipped_across_all_gui_focus(self) -> None:
        hit = {'control_class': 'core.components::Button', 'texts': ('ShouldNotProbe',)}
        for gf in (None, 0, 5, 6, 7, 8, 9, 10, 11):
            with self.subTest(non_ui_gf=gf):
                cache = UISessionCache(0x140000000)
                cache.set_resource_class(0x1000, 'FssHUDApp', 0x1100, holder_addr=0xB000)
                chosen, _io, probed = self._run_root_select(
                    {0x1000: ('FssHUDApp', True, False, True)},
                    gui_focus=gf,
                    live_focus_by_cls={'FssHUDApp': hit},
                    cache=cache,
                )
                self.assertIsNone(chosen)
                self.assertEqual(probed, [])

        for gf in (1, 2, 3, 4, 6, 7, 8, 9, 10, 11):
            with self.subTest(disallowed_generic_gf=gf):
                cache = UISessionCache(0x140000000)
                cache.set_resource_class(0x1000, 'CustomModalApp', 0x1100, holder_addr=0xB000)
                chosen, _io, probed = self._run_root_select(
                    {0x1000: ('CustomModalApp', True, False, True)},
                    gui_focus=gf,
                    live_focus_by_cls={'CustomModalApp': hit},
                    cache=cache,
                )
                self.assertIsNone(chosen)
                self.assertEqual(probed, [])

    def test_recycled_secondary_holder_invalidated_before_fallback_frontend(self) -> None:
        hit = {'control_class': 'core.components::Button', 'texts': ('Accept',)}
        # Unchanged holder cached as NON_UI_HUD_APPS stays pre-skipped without chain probing.
        cache_same = UISessionCache(0x140000000)
        cache_same.set_resource_class(0x3000, 'CockpitGaugePanelApp', 0x3100, holder_addr=0xD000)
        chosen_same, _io_same, probed_same = self._run_root_select(
            {0x3000: ('CustomFrontendOverlayApp', True, False, True)},
            gui_focus=0,
            live_focus_by_cls={'CustomFrontendOverlayApp': hit},
            cache=cache_same,
            secondary_ids={0x3000},
        )
        self.assertIsNone(chosen_same)
        self.assertEqual(probed_same, [])

        # Recycled holder (0xD000 -> 0xE300) invalidates stale cache and reaches fallback_frontend generic_ui.
        cache_recycled = UISessionCache(0x140000000)
        cache_recycled.set_resource_class(0x3000, 'Outfitting3App', 0x3100, holder_addr=0xD000)
        chosen_rec, _io_rec, probed_rec = self._run_root_select(
            {0x3000: ('CustomFrontendOverlayApp', True, False, True)},
            gui_focus=0,
            live_focus_by_cls={'CustomFrontendOverlayApp': hit},
            cache=cache_recycled,
            batched=True,
            secondary_ids={0x3000},
            holders_override={0x3000: 0xE300},
        )
        self.assertIsNotNone(chosen_rec)
        self.assertEqual(chosen_rec[1], 'CustomFrontendOverlayApp')
        self.assertEqual(chosen_rec[2], 'generic_ui')
        self.assertIn(0x3000, probed_rec)
        self.assertIsNone(cache_recycled.active_root_fast)


class TestHypothesisCBoundedReflection(unittest.TestCase):
    def test_batch_only_gate_performs_zero_cold_reflections_on_sequential(self) -> None:
        mem = _SyntheticReflectionMemory(total_slots=8)
        mem.add_string_slot('_label', 'Deploy SRV')
        mem.fill_padding_slots()

        sess = _SyntheticSession([mem], supports_read_batch=False)
        graph = _make_graph(sess)
        cache = UISessionCache(mem.module_base)

        schema = reflect_traits_schema(graph, _make_item(mem), cache)
        self.assertIsNone(schema)
        self.assertEqual(sess.single_reads, 0)
        self.assertEqual(sess.batch_reads, 0)
        self.assertEqual(cache.reflected_slot_schemas, {})

        res = reflect_fallback_control_fields(graph, _make_item(mem), 'custom::ActionButton', cache)
        self.assertIsNone(res)
        self.assertEqual(sess.single_reads, 0)

    def test_max_slots_256_enforced_and_warm_cache_zero_catalog_ipcs(self) -> None:
        mem_ok = _SyntheticReflectionMemory(total_slots=MAX_REFLECTED_SLOTS, base_addr=0x10000000)
        mem_ok.add_string_slot('_label', 'Cargo Hatch')
        mem_ok.fill_padding_slots()

        sess_ok = _SyntheticSession([mem_ok], supports_read_batch=True, packet_id=1)
        graph_ok = _make_graph(sess_ok)
        cache = UISessionCache(mem_ok.module_base)

        schema = reflect_traits_schema(graph_ok, _make_item(mem_ok), cache)
        self.assertIsNotNone(schema)
        self.assertIn('_label', schema)
        self.assertIn(mem_ok.traits, cache.reflected_slot_schemas)
        self.assertGreater(sess_ok.batch_reads, 0)

        # Warm lookup in a new packet performs ZERO catalog IPCs.
        sess_warm = _SyntheticSession([mem_ok], supports_read_batch=True, packet_id=2)
        graph_warm = _make_graph(sess_warm)
        with patch('native.hubs.scaleform.slot_reflection.catalog_slots', side_effect=AssertionError('must_not_call')):
            warm_schema = reflect_traits_schema(graph_warm, _make_item(mem_ok), cache)
        self.assertEqual(warm_schema, schema)
        self.assertEqual(sess_warm.single_reads, 0)
        self.assertEqual(sess_warm.batch_reads, 0)

        # > 256 slots fails closed cleanly.
        mem_big = _SyntheticReflectionMemory(total_slots=MAX_REFLECTED_SLOTS + 4, base_addr=0x20000000)
        mem_big.add_string_slot('_label', 'TooBig')
        mem_big.fill_padding_slots()
        sess_big = _SyntheticSession([mem_big], supports_read_batch=True, packet_id=3)
        graph_big = _make_graph(sess_big)
        self.assertIsNone(reflect_traits_schema(graph_big, _make_item(mem_big), cache))
        self.assertNotIn(mem_big.traits, cache.reflected_slot_schemas)

    def test_per_tick_cap_of_two_new_traits_and_begin_tick_reset(self) -> None:
        self.assertEqual(MAX_NEW_TRAITS_PER_TICK, 2)
        m1 = _SyntheticReflectionMemory(total_slots=4, base_addr=0x10000000)
        m1.add_string_slot('_label', 'First')
        m1.fill_padding_slots()
        m2 = _SyntheticReflectionMemory(total_slots=4, base_addr=0x20000000)
        m2.add_string_slot('_label', 'Second')
        m2.fill_padding_slots()
        m3 = _SyntheticReflectionMemory(total_slots=4, base_addr=0x30000000)
        m3.add_string_slot('_label', 'Third')
        m3.fill_padding_slots()

        sess = _SyntheticSession([m1, m2, m3], supports_read_batch=True, packet_id=10)
        graph = _make_graph(sess)
        cache = UISessionCache(m1.module_base)

        self.assertIn('_label', reflect_traits_schema(graph, _make_item(m1), cache))
        self.assertIn('_label', reflect_traits_schema(graph, _make_item(m2), cache))
        calls_before_3rd = (sess.single_reads, sess.batch_reads)
        self.assertIsNone(reflect_traits_schema(graph, _make_item(m3), cache))
        self.assertEqual((sess.single_reads, sess.batch_reads), calls_before_3rd)

        # New tick allows reflecting the 3rd traits_ptr.
        cache.begin_tick()
        self.assertIn('_label', reflect_traits_schema(graph, _make_item(m3), cache))

    def test_cache_eviction_on_invalidate_traits_and_clear(self) -> None:
        m1 = _SyntheticReflectionMemory(total_slots=4, base_addr=0x10000000)
        m1.add_string_slot('_label', 'HolderA')
        m1.fill_padding_slots()
        m2 = _SyntheticReflectionMemory(total_slots=4, base_addr=0x20000000)
        m2.add_string_slot('_label', 'HolderB')
        m2.fill_padding_slots()

        sess = _SyntheticSession([m1, m2], supports_read_batch=True, packet_id=20)
        graph = _make_graph(sess)
        cache = UISessionCache(m1.module_base)
        cache.set_resource_class(0x1, 'AppA', m1.display, holder_addr=0xA100)
        cache.set_resource_class(0x2, 'AppB', m2.display, holder_addr=0xA200)

        self.assertIsNotNone(reflect_traits_schema(graph, _make_item(m1), cache))
        self.assertIsNotNone(reflect_traits_schema(graph, _make_item(m2), cache))
        self.assertEqual(set(cache.reflected_slot_schemas), {m1.traits, m2.traits})

        # Scoped invalidation evicts only holder 0xA100's schema.
        cache.invalidate_traits(holders={0xA100})
        self.assertNotIn(m1.traits, cache.reflected_slot_schemas)
        self.assertIn(m2.traits, cache.reflected_slot_schemas)

        # clear() evicts everything cleanly.
        cache.clear(m1.module_base)
        self.assertEqual(cache.reflected_slot_schemas, {})
        self.assertEqual(cache._tick_reflected_traits, set())

    def test_token_rejection_and_focus_extract_hook_in_ko_and_en(self) -> None:
        mem = _SyntheticReflectionMemory(total_slots=12)
        mem.add_string_slot('_label', '$MissionUtil_Money;#value=500;')
        mem.add_string_slot('title', 'unknown')
        mem.add_string_slot('name', 'instance42')
        mem.add_string_slot('_caption', '<b>Deploy Fighter</b>')
        mem.add_string_slot('_description', '$UNRESOLVED_DESC;')
        mem.add_string_slot('subtitle', 'Launch bay ready')
        mem.add_bool_slot('selected', True)
        mem.add_bool_slot('_enabled', False)
        mem.fill_padding_slots()

        sess = _SyntheticSession([mem], supports_read_batch=True, packet_id=30)
        io = ModuleWatchReads(sess, Limits(max_requests=3200, max_seconds=30))
        graph = DiscoveryPacket(io, mem.module_base)
        item = _make_item(mem)
        graph.instances[mem.instance] = item
        node = {
            'address': mem.display,
            'owner_slot': mem.owner_slot,
            'name': None,
            'kind': 'container',
            'own_visible': True,
        }
        graph.nodes[mem.display] = node
        graph.menu.children = lambda _n: ()  # type: ignore[method-assign]

        for lang in ('ko', 'en'):
            with self.subTest(lang=lang), use_language(lang):
                cache = UISessionCache(mem.module_base)
                hit = _extract_focused_node_hit(
                    graph, node, item, 'custom.ui::FighterLaunchButton',
                    cache=cache, root_class='CustomCarrierBayApp',
                )
                self.assertIsNotNone(hit)
                self.assertEqual(hit['texts'], ('Deploy Fighter',))
                self.assertEqual(hit['description'], 'Launch bay ready')
                self.assertFalse(any('$' in t for t in hit['texts']))
                self.assertFalse(any('unknown' in t.lower() for t in hit['texts']))
                self.assertIs(hit['toggled'], True)
                self.assertIs(hit['enabled'], False)

    def test_abortable_read_many_resolves_batch_limits_and_caps(self) -> None:
        import sys
        import types

        def _make_io(*, rm_cap=None, eff_cap=None, legacy_cap=None):
            def _rm(keys):
                return ()
            if rm_cap is not None:
                _rm.max_batch_bytes = rm_cap
            sess = SimpleNamespace()
            if eff_cap is not None:
                sess.effective_max_batch_bytes = eff_cap
            if legacy_cap is not None:
                sess.max_read_batch_bytes = legacy_cap
            return SimpleNamespace(read_many=_rm, _check_abort=lambda: None, session=sess)

        # 1. Pre-collector fallback (effective_max_batch_bytes=262144 and legacy 32768).
        with patch.dict(sys.modules, {'native.collector.batching': None}):
            wrapped_256k = _build_abortable_read_many(_make_io(eff_cap=262144, legacy_cap=32768))
            self.assertEqual(getattr(wrapped_256k, 'max_batch_bytes', None), 262144)

            wrapped_32k = _build_abortable_read_many(_make_io(legacy_cap=32768))
            self.assertEqual(getattr(wrapped_32k, 'max_batch_bytes', None), 32768)

            # Out-of-range caps (<=0, >262144, bool) must not be attached.
            for bad in (0, -1, 262145, 524288, True):
                wrapped_bad = _build_abortable_read_many(_make_io(eff_cap=bad, legacy_cap=bad))
                self.assertFalse(hasattr(wrapped_bad, 'max_batch_bytes'))

        # 2. Explicit read_many.max_batch_bytes up to 262144 is respected; >262144 rejected.
        wrapped_explicit = _build_abortable_read_many(_make_io(rm_cap=131072, legacy_cap=32768))
        self.assertEqual(getattr(wrapped_explicit, 'max_batch_bytes', None), 131072)
        wrapped_explicit_bad = _build_abortable_read_many(_make_io(rm_cap=300000, legacy_cap=32768))
        self.assertFalse(hasattr(wrapped_explicit_bad, 'max_batch_bytes'))

        # 3. With native.collector.batching.resolve_batch_limits present, uses its limit.
        fake_batching = types.ModuleType('native.collector.batching')
        fake_batching.resolve_batch_limits = lambda sess: (64, min(getattr(sess, 'effective_max_batch_bytes', 32768), 262144), 3960)
        with patch.dict(sys.modules, {'native.collector.batching': fake_batching}):
            wrapped_mod = _build_abortable_read_many(_make_io(eff_cap=262144, legacy_cap=32768))
            self.assertEqual(getattr(wrapped_mod, 'max_batch_bytes', None), 262144)


if __name__ == '__main__':
    unittest.main()
