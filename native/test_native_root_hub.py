"""Offline synthetic unit tests for DataStoreBridge, NativeLocalisationBridge, NativeStatusBridge, and UIRootHub.

Runs with zero game process, zero memory dumps, and passes under both
``ELITE_ACCESS_LANG=ko`` and ``ELITE_ACCESS_LANG=en``.
"""
from __future__ import annotations

import os
import struct
import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))
if str(_REPO / 'src') not in sys.path:
    sys.path.insert(0, str(_REPO / 'src'))

from native.datastore_bridge import DataStoreBridge, KNOWN_DATASTORE_PROFILES_BY_BUILD
from native.localisation_bridge import (
    KNOWN_LOCALISATION_PROFILES_BY_BUILD,
    NativeLocalisationBridge,
    djb2_lower,
)
from native.status_bridge import KNOWN_STATUS_PROFILES_BY_BUILD, NativeStatusBridge
from native.ui_root import (
    ScaleformRootGate,
    UIRootHub,
    format_outfitting_group,
    format_outfitting_header,
    format_outfitting_item,
)

BUILD_ID = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
MODULE_BASE = 0x7FF600000000


class FakeMemorySession:
    """In-memory ReadProcessMemory simulator honoring owner-anchor & 64KB/64MB bounds."""

    supports_read_batch = True
    effective_max_read_size = 65536
    effective_max_owner_span = 67108864
    effective_max_batch_bytes = 262144
    max_read_batch_items = 64

    def __init__(self, build_id: str = BUILD_ID, module_base: int = MODULE_BASE) -> None:
        self.build_id = build_id
        self.module_base = module_base
        self._mem: dict[int, bytearray] = {}
        self._next_alloc = 0x26A00000000

    def alloc(self, size: int, *, align: int = 0x1000) -> int:
        addr = (self._next_alloc + align - 1) & ~(align - 1)
        self._next_alloc = addr + max(size, align)
        self._mem[addr] = bytearray(size)
        return addr

    def write(self, addr: int, data: bytes) -> None:
        for base, buf in self._mem.items():
            if base <= addr and addr + len(data) <= base + len(buf):
                off = addr - base
                buf[off:off + len(data)] = data
                return
        # Auto-allocate static module slice if inside module image
        if self.module_base <= addr < self.module_base + 0x8000000:
            self._mem[addr] = bytearray(data)
            return
        raise AssertionError(f'Unallocated fake address {hex(addr)} size={len(data)}')

    def _raw_read(self, addr: int, size: int) -> bytes:
        for base, buf in self._mem.items():
            if base <= addr and addr + size <= base + len(buf):
                off = addr - base
                return bytes(buf[off:off + size])
        raise ValueError(f'Unmapped fake read {hex(addr)}+{size}')

    def module_batch(self, requests):
        return tuple(self._raw_read(self.module_base + rva, sz) for rva, sz in requests)

    def read(self, address: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
        assert 1 <= size <= self.effective_max_read_size
        assert 1 <= span <= self.effective_max_owner_span
        assert expected_owner <= address and address + size <= expected_owner + span
        stored = struct.unpack('<Q', self._raw_read(owner_slot, 8))[0]
        assert stored == expected_owner, f'owner mismatch at {hex(owner_slot)}: {hex(stored)} != {hex(expected_owner)}'
        return self._raw_read(address, size)

    def read_batch(self, requests):
        return tuple(self.read(*req) for req in requests)


def _build_synthetic_game_memory(
    *,
    loadout_override: dict | None = None,
    items_override: dict | None = None,
    nodes_cap: int = 128,
) -> tuple[FakeMemorySession, dict[str, object]]:
    """Construct realistic binary DataStore + Localisation OVL + StatusManager in FakeMemorySession."""
    s = FakeMemorySession()
    ds_prof = KNOWN_DATASTORE_PROFILES_BY_BUILD[BUILD_ID]
    loc_prof = KNOWN_LOCALISATION_PROFILES_BY_BUILD[BUILD_ID]
    st_prof = KNOWN_STATUS_PROFILES_BY_BUILD[BUILD_ID]

    # --- 1. Synthetic C++ DataStore ---
    slab = s.alloc(0x1000)
    real_ds = slab + ds_prof.slab_instance_offset
    s.write(MODULE_BASE + ds_prof.pool_slab_rva, struct.pack('<Q', slab))

    nodes_ptr = s.alloc(nodes_cap * 48)

    # Reverse-growing StringTable (stride 16)
    st_cap = 0x4000
    st_start = s.alloc(st_cap)
    st_base = st_start + st_cap - 16
    sym_to_id: dict[str, int] = {'': 0}

    def intern_sym(name: str) -> int:
        if name in sym_to_id:
            return sym_to_id[name]
        sid = len(sym_to_id)
        sym_to_id[name] = sid
        sbuf = s.alloc(0x80, align=16)
        raw = name.encode('utf-8') + b'\x00'
        s.write(sbuf + 6, raw)
        slot_addr = st_base - sid * 16
        s.write(slot_addr, struct.pack('<Q', sbuf))
        return sid

    def alloc_value(val) -> int:
        vobj = s.alloc(0x40, align=16)
        if isinstance(val, bool):
            s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_bool, 1, 1 if val else 0))
        elif isinstance(val, int):
            if val > 0xFFFFFFFF:
                s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_u64, 1, val))
            else:
                s.write(vobj, struct.pack('<QQq', MODULE_BASE + ds_prof.vt_i32, 1, val))
        elif isinstance(val, float):
            bits = struct.unpack('<I', struct.pack('<f', val))[0]
            s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_f32, 1, bits))
        elif isinstance(val, str):
            raw = val.encode('utf-8') + b'\x00'
            fstr = s.alloc(max(0x200, 0x20 + len(raw)), align=16)
            s.write(fstr, struct.pack('<QQI', len(val.encode('utf-8')), len(val.encode('utf-8')) + 1, 1) + raw)
            s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_str, 1, fstr))
        else:
            raise TypeError(val)
        return vobj

    node_records: list[list[int]] = []  # [parent, first_child, next_sib, prev_sib, sym_id, node_type, gen, val_ptr, has_val]

    def add_node(parent: int, name: str, node_type: int, val=None) -> int:
        idx = len(node_records)
        sid = intern_sym(name)
        vp = alloc_value(val) if (node_type == 1 and val is not None) else 0
        hv = 1 if (node_type == 1 and val is not None) else 0
        rec = [parent, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, sid, node_type, 1, vp, hv]
        node_records.append(rec)
        if parent != 0xFFFFFFFF:
            old_first = node_records[parent][1]
            rec[2] = old_first
            if old_first != 0xFFFFFFFF:
                node_records[old_first][3] = idx
            node_records[parent][1] = idx
        return idx

    def populate_dict(parent: int, mapping: dict) -> None:
        for k, v in mapping.items():
            if isinstance(v, dict):
                c = add_node(parent, k, 0)
                populate_dict(c, v)
            else:
                add_node(parent, k, 1, v)

    root = add_node(0xFFFFFFFF, '', 0)
    populate_dict(root, {
        'gameState': {
            'isSupercruise': False,
            'isOnline': True,
            'platform': 'PC',
        },
        'outfitting': {
            'loadoutClass': '$sidewinder_name;',
            'creditsBalance': 619786,
            'insuranceCost': 3368,
            'storedModulesCount': 2,
            'maxStoredModules': 600,
            'shipIsHot': False,
            'loadout': loadout_override if loadout_override is not None else {
                'subSlotsInvalidReason1': '$OUTFITTINGSTORE_reason_no_compatible_slots;',
            },
            'groups': {
                '8': {
                    'groupId': 8,
                    'displayIndex': 4,
                    'label': '$Outfitting2_Optional_Internal;',
                    'description': '$Outfitting2_Optional_Internal;',
                    'storedModulesCount': 1,
                    'balanceAvailableCount': 14,
                    'mercCoinsAvailableCount': 4,
                    'enabled': True,
                    'visible': True,
                },
            },
            'items': items_override if items_override is not None else {
                '53': {
                    '592': {
                        'itemId': 592,
                        'categoryID': 53,
                        'groupId': 4,
                        'longName': '$int_lifesupport_size4_class2_longname;',
                        'moduleSize': 4,
                        'moduleClass': '$OutfittingBand_3;',
                        'basePrice': 28373,
                        'mass': 4.0,
                        'availableItemSlotCount': 0,
                        'emptyItemSlotCount': 0,
                        'isEquipped': False,
                        'isStored': False,
                        'isHot': False,
                        'isModified': False,
                        'purchaseDisallowedText': '$OUTFITTINGSTORE_reason_no_compatible_slots;',
                    },
                    '101': {
                        'itemId': 101,
                        'categoryID': 53,
                        'groupId': 4,
                        'longName': '$int_lifesupport_size4_class2_longname;',
                        'moduleSize': 1,
                        'moduleClass': '$OutfittingBand_4;',
                        'basePrice': 11349,
                        'mass': 1.3,
                        'availableItemSlotCount': 1,
                        'emptyItemSlotCount': 0,
                        'isEquipped': True,
                        'isStored': False,
                        'isHot': False,
                        'isModified': True,
                    },
                },
            },
        },
    })

    for idx, (p, fc, ns, ps, sid, nt, gen, vp, hv) in enumerate(node_records):
        s.write(nodes_ptr + idx * 48, struct.pack('<4IHBB4xQQQ', p, fc, ns, ps, sid, nt, gen, vp, hv, 0))

    # Write DataStore header
    s.write(real_ds + 0x00, struct.pack('<Q', MODULE_BASE + ds_prof.vtable_rva))
    s.write(real_ds + 0x18, struct.pack('<QQQI', nodes_cap, len(node_records), nodes_ptr, root))
    s.write(real_ds + 0x108 + 0x10, struct.pack('<QQQQQ', 16, st_start, st_start + st_cap, st_cap, st_base))
    s.write(real_ds + 0x108 + 0x42, struct.pack('<H', len(sym_to_id)))

    # --- 2. Synthetic Localisation OVL Table ---
    loc_strings = {
        'sidewinder_name': 'Sidewinder',
        'Outfitting2_Optional_Internal': 'Optional Internal',
        'OUTFITTINGSTORE_reason_no_compatible_slots': 'No compatible slots',
        'OutfittingBand_3': 'D',
        'OutfittingBand_4': 'E',
        'int_lifesupport_size4_class2_longname': '$Int_LifeSupport_Size1_Class1_LongName;',
        'Int_LifeSupport_Size1_Class1_LongName': 'Life Support',
        'PRICE': '$#value:currency:decimalPlaces=0;',
        'PERCENT_DIFF': '$#value:number:decimalPlaces=1:showSign;%',
        'Mission_Courier_Test': 'Deliver data to $#DestinationStationname:style:name=keyword; in $#DestinationStationSystemname:style:name=keyword; for $#ContactTitle;.',
        'Title_Admin': 'Administrator',
    }
    sorted_items = sorted(((djb2_lower(k), k, v) for k, v in loc_strings.items()), key=lambda x: x[0])

    # Set up vtables in module image for collection & OVL
    col_vt_rva = 0x510C728
    ovl_vt_rva = 0x510C800
    s.write(MODULE_BASE + col_vt_rva, struct.pack('<QQ', MODULE_BASE + 0x1000, MODULE_BASE + loc_prof.collection_slot1_rva))
    s.write(MODULE_BASE + ovl_vt_rva, struct.pack('<QQ', MODULE_BASE + 0x1000, MODULE_BASE + loc_prof.ovl_slot1_rva))

    lm_ptr = s.alloc(0x100)
    col_ptr = s.alloc(0x300)
    ovl_ptr = s.alloc(0x300)
    col_arr = s.alloc(0x100)
    s.write(MODULE_BASE + loc_prof.manager_ptr_rva, struct.pack('<Q', lm_ptr))
    s.write(lm_ptr + loc_prof.root_table_offset, struct.pack('<Q', col_ptr))

    s.write(col_ptr + 0x00, struct.pack('<Q', MODULE_BASE + col_vt_rva))
    s.write(col_ptr + 0x88, struct.pack('<I', 1))
    s.write(col_ptr + 0x90, struct.pack('<Q', col_arr))
    s.write(col_arr + 0x00, struct.pack('<Q', ovl_ptr))

    n_loc = len(sorted_items)
    idx_ptr = s.alloc((n_loc + 1) * 12)
    entries_ptr = s.alloc((n_loc + 1) * 40)
    buckets_ptr = s.alloc(24)
    th_ptr = s.alloc(4)
    s.write(th_ptr, struct.pack('<I', djb2_lower('txt')))
    s.write(buckets_ptr, struct.pack('<QQII', 0, 0, 1, n_loc))

    for i, (h, _k, text_val) in enumerate(sorted_items):
        eidx = 1 + i
        s.write(idx_ptr + eidx * 12, struct.pack('<3I', 0, h, 0x10001))
        raw_utf8 = text_val.encode('utf-8') + b'\x00'
        sbuf = s.alloc(max(0x200, 16 + len(raw_utf8)), align=16)
        s.write(sbuf, struct.pack('<I', len(text_val.encode('utf-8'))) + raw_utf8)
        s.write(entries_ptr + eidx * 40, struct.pack('<5Q', 0, sbuf, 0, 0, 0))

    s.write(ovl_ptr + 0x00, struct.pack('<Q', MODULE_BASE + ovl_vt_rva))
    s.write(ovl_ptr + 0x18, struct.pack('<I', 4))
    s.write(ovl_ptr + 0xE0, struct.pack('<I', 1))
    s.write(ovl_ptr + 0xE8, struct.pack('<I', n_loc + 1))
    s.write(ovl_ptr + 0x138, struct.pack('<Q', entries_ptr))
    s.write(ovl_ptr + 0x1C0, struct.pack('<Q', idx_ptr))
    s.write(ovl_ptr + 0x218, struct.pack('<Q', buckets_ptr))
    s.write(ovl_ptr + 0x2B8, struct.pack('<Q', th_ptr))

    # --- 3. Synthetic StatusManager ---
    sm_slab = s.alloc(0x1000)
    sm_addr = sm_slab + st_prof.slab_instance_offset
    s.write(MODULE_BASE + st_prof.pool_slab_rva, struct.pack('<Q', sm_slab))
    s.write(sm_addr + 0x00, struct.pack('<Q', MODULE_BASE + st_prof.vtable_rva))
    s.write(sm_addr + 0x88, struct.pack('<fB', 0.42, 1))
    # Flags = Docked(bit0) + LandingGear(bit2) + ShieldsUp(bit3) = 13; Flags2 = 0
    flags_val = (1 << 0) | (1 << 2) | (1 << 3)
    fb = bytes([(flags_val >> i) & 1 for i in range(32)] + [0] * 24)
    s.write(sm_addr + 0x98, fb)
    s.write(sm_addr + 0xD0, struct.pack('<4i', 0, 2, 8, 2))  # FireGroup=0, Pips=[2,8,2]
    s.write(sm_addr + 0xE0, struct.pack('<i', 5))            # GuiFocus=5 (Starport Services)
    s.write(sm_addr + 0x100, struct.pack('<q', 619786))      # Balance
    s.write(sm_addr + 0x118, struct.pack('<3f', 2.0, 0.25, 0.0))  # FuelMain, FuelRes, Cargo
    s.write(sm_addr + 0x13C, struct.pack('<i', 0))           # LegalState=Clean

    game = {'pid': 46132, 'creation': '134000000000000000', 'build_id': BUILD_ID}
    return s, game


class NativeRootHubTests(unittest.TestCase):
    def test_datastore_bridge_paths_and_subtree(self) -> None:
        s, game = _build_synthetic_game_memory()
        ds = DataStoreBridge()
        roots = ds.list_root_contexts(s, game)
        self.assertIsNotNone(roots)
        self.assertEqual(set(roots or []), {'gameState', 'outfitting'})

        found, plat = ds.read_path(s, game, '/gameState/platform')
        self.assertTrue(found)
        self.assertEqual(plat, 'PC')

        found, bal = ds.read_path(s, game, '/outfitting/creditsBalance')
        self.assertTrue(found)
        self.assertEqual(bal, 619786)

        gs = ds.read_subtree(s, game, '/gameState')
        self.assertEqual(gs, {'isSupercruise': False, 'isOnline': True, 'platform': 'PC'})

    def test_datastore_fail_closed_on_unknown_build(self) -> None:
        s, game = _build_synthetic_game_memory()
        s.build_id = '0' * 64
        game['build_id'] = '0' * 64
        ds = DataStoreBridge()
        self.assertIsNone(ds.list_root_contexts(s, game))
        self.assertEqual(ds.read_path(s, game, '/gameState/platform'), (False, None))

    def test_localisation_bridge_recursive_and_formatted_tokens(self) -> None:
        s, game = _build_synthetic_game_memory()
        loc = NativeLocalisationBridge()
        self.assertEqual(loc.resolve_text(s, game, '$Outfitting2_Optional_Internal;'), 'Optional Internal')
        self.assertEqual(loc.resolve_text(s, game, '$int_lifesupport_size4_class2_longname;'), 'Life Support')
        self.assertEqual(loc.resolve_text(s, game, '$PRICE:#value=619786;'), '619,786 CR')
        self.assertEqual(loc.resolve_text(s, game, '$PERCENT_DIFF:#value=-20.000004;'), '-20.0%')
        # Multi-param colon-hash, nested token inside param, & case-insensitive placeholder substitution
        self.assertEqual(
            loc.resolve_text(
                s,
                game,
                '$Mission_Courier_Test:#destinationStationName=Coelho Station:#destinationStationSystemName=Matet:#contactTitle=$Title_Admin;:#commanderName=SHELDON IM;',
            ),
            'Deliver data to Coelho Station in Matet for Administrator.',
        )
        self.assertEqual(
            loc.resolve_text(s, game, '$$PRICE:#value=28720:#unused=1;:#commanderName=SHELDON IM;'),
            '28,720 CR',
        )
        # Unknown tokens fail gracefully without guessing
        self.assertEqual(loc.resolve_text(s, game, '$Unknown_Future_Token;'), '$Unknown_Future_Token;')

    def test_status_bridge_exact_fields_and_fail_closed(self) -> None:
        s, game = _build_synthetic_game_memory()
        sb = NativeStatusBridge()
        snap = sb.read_snapshot(s, game)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.flags, 13)
        self.assertEqual(snap.flags2, 0)
        self.assertEqual(snap.pips, (2, 8, 2))
        self.assertEqual(snap.gui_focus, 5)
        self.assertEqual(snap.balance, 619786)
        self.assertAlmostEqual(snap.fuel_main, 2.0, places=4)
        self.assertAlmostEqual(snap.fuel_reservoir, 0.25, places=4)
        self.assertEqual(snap.legal_state, 'Clean')
        self.assertTrue(snap.dirty)
        as_dict = snap.to_status_dict()
        self.assertEqual(as_dict['Flags'], 13)
        self.assertEqual(as_dict['Balance'], 619786)
        # In ship (Flags2 bit0 == 0), suit Oxygen/Health must NOT be fabricated.
        self.assertNotIn('Oxygen', as_dict)
        self.assertNotIn('Health', as_dict)

        # On-foot (Flags2 bit0 == 1): Oxygen (+0x128) and Health (+0x12C) are emitted.
        sm_addr = snap.status_mgr_addr
        fb_foot = bytes([0] * 32 + [1] + [0] * 23)
        s.write(sm_addr + 0x98, fb_foot)
        s.write(sm_addr + 0x128, struct.pack('<2f', 0.82, 0.95))
        s.write(sm_addr + 0x13C, struct.pack('<i', 99))  # Unknown LegalState enum
        snap_foot = sb.read_snapshot(s, game)
        self.assertIsNotNone(snap_foot)
        assert snap_foot is not None
        self.assertEqual(snap_foot.flags2, 1)
        self.assertAlmostEqual(snap_foot.oxygen or 0.0, 0.82, places=4)
        self.assertAlmostEqual(snap_foot.health or 0.0, 0.95, places=4)
        self.assertIsNone(snap_foot.legal_state)
        foot_dict = snap_foot.to_status_dict()
        self.assertAlmostEqual(foot_dict['Oxygen'], 0.82, places=4)
        self.assertAlmostEqual(foot_dict['Health'], 0.95, places=4)
        self.assertNotIn('LegalState', foot_dict)

        # Out-of-range / NaN Oxygen and Health fail closed (omitted rather than fabricated).
        s.write(sm_addr + 0x128, struct.pack('<2f', float('nan'), 1.5))
        snap_bad_suit = sb.read_snapshot(s, game)
        self.assertIsNotNone(snap_bad_suit)
        assert snap_bad_suit is not None
        self.assertIsNone(snap_bad_suit.oxygen)
        self.assertIsNone(snap_bad_suit.health)
        bad_dict = snap_bad_suit.to_status_dict()
        self.assertNotIn('Oxygen', bad_dict)
        self.assertNotIn('Health', bad_dict)

        # Legacy build without a bundled BuildProfile fails closed on Altitude
        # instead of reading prev_heading (+0x134).
        fb_latlon = bytearray(56)
        fb_latlon[21] = 1  # HasLatLong
        fb_latlon[24] = 1  # InMainShip
        s.write(sm_addr + 0x98, bytes(fb_latlon))
        s.write(sm_addr + 0x108, struct.pack('<2f', 12.5, -45.25))
        s.write(sm_addr + 0x110, struct.pack('<2f', 85000.0, 1250000.0))
        s.write(sm_addr + 0x134, struct.pack('<2i', 306, 191))
        snap_legacy_pos = sb.read_snapshot(s, game)
        self.assertIsNotNone(snap_legacy_pos)
        assert snap_legacy_pos is not None
        self.assertEqual(snap_legacy_pos.heading, 191)
        self.assertIsNone(snap_legacy_pos.altitude)
        legacy_pos_dict = snap_legacy_pos.to_status_dict()
        self.assertEqual(legacy_pos_dict['Heading'], 191)
        self.assertNotIn('Altitude', legacy_pos_dict)

        s.build_id = 'f' * 64
        game['build_id'] = 'f' * 64
        self.assertIsNone(sb.read_snapshot(s, game))

    def test_ui_root_hub_outfitting_bilingual_ko_and_en(self) -> None:
        s, game = _build_synthetic_game_memory()
        hub = UIRootHub()
        gate = ScaleformRootGate(num_invalid_components=0, is_validating=False, focus_locked_globally=False)
        self.assertTrue(gate.is_settled)
        self.assertFalse(gate.is_modal_locked)

        snap = hub.read_snapshot(s, game, gate=gate)
        self.assertIsNotNone(snap.outfitting)
        assert snap.outfitting is not None
        outf = snap.outfitting

        self.assertEqual(outf.ship_name, 'Sidewinder')
        self.assertEqual(outf.credits_balance, 619786)
        self.assertEqual(outf.insurance_cost, 3368)
        self.assertEqual(outf.stored_modules_count, 2)
        self.assertEqual(outf.max_stored_modules, 600)
        self.assertEqual(outf.invalid_slot_reason, 'No compatible slots')
        self.assertEqual(len(outf.groups), 1)
        g = outf.groups[0]
        self.assertEqual((g.label, g.stored_count, g.credits_available_count, g.arx_available_count),
                         ('Optional Internal', 1, 14, 4))

        # Check KO formatting (explicit semantic labels, no reversed unlabeled counts)
        self.assertEqual(
            format_outfitting_header(outf, lang='ko'),
            'Sidewinder, 잔고 619,786 크레딧, 보험료 3,368 크레딧, 보관 모듈 2/600',
        )
        self.assertEqual(
            format_outfitting_group(g, lang='ko'),
            'Optional Internal, 보관 1개, 구매 가능 14개, 특수 장비 4개',
        )

        # Check EN formatting
        self.assertEqual(
            format_outfitting_header(outf, lang='en'),
            'Sidewinder, Balance 619,786 CR, Rebuy 3,368 CR, Stored modules 2/600',
        )
        self.assertEqual(
            format_outfitting_group(g, lang='en'),
            'Optional Internal, 1 stored, 14 available, 4 special',
        )

        # Check item compatibility & equipped state formatting in both locales
        items = outf.items_by_category[53]
        self.assertEqual(len(items), 2)
        equipped_item, incompat_item = items[0], items[1]
        self.assertTrue(equipped_item.compatible)
        self.assertFalse(incompat_item.compatible)
        self.assertIn('No compatible slots', format_outfitting_item(incompat_item, lang='en'))
        self.assertIn('No compatible slots', format_outfitting_item(incompat_item, lang='ko'))
        self.assertIn('장착됨', format_outfitting_item(equipped_item, lang='ko'))
        self.assertIn('Equipped', format_outfitting_item(equipped_item, lang='en'))
        self.assertIn('엔지니어링됨', format_outfitting_item(equipped_item, lang='ko'))
        self.assertIn('Engineered', format_outfitting_item(equipped_item, lang='en'))

    def test_respects_env_locale_default(self) -> None:
        s, game = _build_synthetic_game_memory()
        hub = UIRootHub()
        snap = hub.read_snapshot(s, game)
        assert snap.outfitting is not None
        hdr = format_outfitting_header(snap.outfitting)
        if os.environ.get('ELITE_ACCESS_LANG', 'ko').lower().startswith('en'):
            self.assertIn('Balance 619,786 CR', hdr)
        else:
            self.assertIn('잔고 619,786 크레딧', hdr)

    def test_status_reader_native_fast_path_and_disk_fallback(self) -> None:
        import json
        import tempfile
        import time
        from datetime import datetime, timezone
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.assistive_controls import AssistiveController
        from elite_access.official_data import OfficialClockSync, StatusReader
        from elite_access.official_ingress import ordered_official_batch

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / 'Status.json'
            now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            disk_payload = {
                'timestamp': now_iso,
                'event': 'Status',
                'Flags': 13,
                'Flags2': 0,
                'Pips': [2, 8, 2],
                'FireGroup': 0,
                'GuiFocus': 0,
                'Fuel': {'FuelMain': 2.0, 'FuelReservoir': 0.25},
                'Cargo': 0.0,
                'LegalState': 'Clean',
                'Balance': 619786,
                'Destination': {'System': 123, 'Body': 12, 'Name': 'Coelho Station'},
            }
            sp.write_text(json.dumps(disk_payload), encoding='utf-8')
            reader = StatusReader(sp, skip_existing=False)
            clock_sync = OfficialClockSync()
            reader.set_clock_sync(clock_sync)
            engine = AccessibilityEngine(live=True, expected_build_id=BUILD_ID, expected_session_id='s1')
            engine.bind_official_reader('status', reader.reader_run_id)
            controller = AssistiveController(engine, mode='product')

            in_ship = 1 << 24
            state = {'flags': in_ship | 13, 'enabled': True}

            def native_provider():
                if not state['enabled']:
                    return None
                return ({
                    'event': 'Status',
                    'Flags': state['flags'],
                    'Flags2': 0,
                    'Pips': [2, 8, 2],
                    'FireGroup': 0,
                    'GuiFocus': 5,
                    'Fuel': {'FuelMain': 2.0, 'FuelReservoir': 0.25},
                    'Cargo': 0.0,
                    'LegalState': 'Clean',
                    'Balance': 619786,
                }, time.monotonic_ns())

            reader.set_native_status_provider(native_provider)
            first = reader.poll_samples()
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0].payload['Flags'], in_ship | 13)
            self.assertEqual(first[0].payload['GuiFocus'], 5)
            # Destination merged seamlessly from disk Status.json
            self.assertEqual(first[0].payload['Destination']['Name'], 'Coelho Station')
            batch1 = ordered_official_batch(first, reader.drain_diagnostics(), source='status', reader_run_id=reader.reader_run_id)
            self.assertEqual(len(batch1), 1)
            self.assertEqual(batch1[0][0], 'sample')
            from elite_access.protocol import Observation
            ev1 = Observation(
                build_id=BUILD_ID, session_id='s1', seq=1,
                observed_at=first[0].origin.read_completed_at, source='status',
                kind='Status', payload=first[0].payload,
            )
            controller.consume_official(ev1, first[0])
            self.assertEqual(engine.read_state('navigation.gui_focus').value, 5)
            self.assertTrue(engine.read_state('controls.landing_gear').value)

            # Unchanged tick deduplicates to []
            self.assertEqual(reader.poll_samples(), [])

            # Instant flag toggle (bit 2 LandingGear off -> Flags=in_ship|9) emits immediately with zero throttle
            state['flags'] = in_ship | 9
            second = reader.poll_samples()
            self.assertEqual(len(second), 1)
            self.assertEqual(second[0].payload['Flags'], in_ship | 9)
            ev2 = Observation(
                build_id=BUILD_ID, session_id='s1', seq=2,
                observed_at=second[0].origin.read_completed_at, source='status',
                kind='Status', payload=second[0].payload,
            )
            msgs2 = controller.consume_official(ev2, second[0])
            self.assertFalse(engine.read_state('controls.landing_gear').value)
            self.assertTrue(any('landing' in m.text.lower() or '착륙' in m.text or '기어' in m.text for m in msgs2))

            # Fallback to older disk Status.json (e.g. during a brief cold scan) must NOT trigger status_timestamp_regressed
            state['enabled'] = False
            from datetime import timedelta
            older_iso = (datetime.now(timezone.utc) - timedelta(seconds=3)).strftime('%Y-%m-%dT%H:%M:%SZ')
            disk_payload['Flags'] = in_ship | 13
            disk_payload['timestamp'] = older_iso
            sp.write_text(json.dumps(disk_payload), encoding='utf-8')
            self.assertEqual(reader.poll_samples(), [])
            self.assertEqual(reader.drain_diagnostics(), [])

            # Newer disk Status.json resumes cleanly after fallback
            disk_payload['Flags'] = in_ship | 25
            disk_payload['timestamp'] = (datetime.now(timezone.utc) + timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
            sp.write_text(json.dumps(disk_payload), encoding='utf-8')
            third = reader.poll_samples()
            self.assertEqual(len(third), 1)
            self.assertEqual(third[0].payload['Flags'], in_ship | 25)

    def test_transient_index_drop_and_mission_category_settle(self) -> None:
        from elite_access.ui import UIProvider
        from native.scaleform.models import UIFocusSnapshot

        def _snap(texts, idx):
            return UIFocusSnapshot(
                screen_kind='cockpit_panel',
                root_class='CockpitLeftPanelApp',
                screen_label='외부 패널',
                section_name='missionPanel',
                section_label='거래',
                popup_label=None,
                control_name=None,
                control_class='MissionCategoryItem',
                texts=texts,
                description=None,
                focused_index=idx,
                enabled=True,
                toggled=None,
                expanded=None,
                gui_focus=1,
                validated=True,
                elapsed_ms=10,
                request_count=50,
            )

        settled_p = _snap(('Passengers', 'No outstanding passenger missions'), 1)
        dropped_p = _snap(('Passengers', 'No outstanding passenger missions'), None)
        title_only_p = _snap(('Passengers',), 1)
        mixed_m = _snap(('Missions', '2', 'No outstanding missions'), 0)
        settled_m = _snap(('Missions', '2'), 0)

        self.assertTrue(UIProvider._is_transient_index_drop(settled_p, dropped_p))
        self.assertFalse(UIProvider._is_transient_index_drop(dropped_p, settled_p))
        self.assertFalse(UIProvider._is_transient_index_drop(settled_p, settled_m))
        self.assertTrue(UIProvider._needs_mission_category_settle(title_only_p))
        self.assertTrue(UIProvider._needs_mission_category_settle(mixed_m))
        self.assertFalse(UIProvider._needs_mission_category_settle(settled_p))
        self.assertFalse(UIProvider._needs_mission_category_settle(settled_m))

    def test_centralized_ui_root_views_and_dashboard_integration(self) -> None:
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.dashboard import ShipDashboard
        from native.ui_root import (
            CobraPoolRegistry,
            KNOWN_UI_COMPONENT_POOLS_BY_BUILD,
            MissionBoardRootView,
            MissionCategoryCountView,
            PlayerDataRootView,
            RolePanelRootView,
            UIRootSnapshot,
            format_mission_board_summary,
            format_role_panel_summary,
            format_ui_root_context_summary,
        )

        # 1. Verify CobraPoolRegistry resolves synthetic 1-hop pool slab and fails closed on unknown build
        s, game = _build_synthetic_game_memory()
        pool_reg = CobraPoolRegistry()
        active = pool_reg.resolve_active_components(s, game, names=('ExternalToolsDataStore',))
        self.assertIn('ExternalToolsDataStore', active)
        bad_game = {**game, 'build_id': '0' * 64}
        s.build_id = '0' * 64
        self.assertEqual(pool_reg.resolve_active_components(s, bad_game), {})

        # 2. Verify MissionBoard + RolePanel bilingual formatters and ShipDashboard centralized fallback
        mb = MissionBoardRootView(
            commander_name='SHELDON IM',
            credits_text='619,739 CR',
            missions_progress='2/20',
            cargo_capacity='6/6',
            jump_range_text='17.28/17.80 LY',
            status='DigestRecieved',
            depot_available=0,
            complete_available=1,
            categories=(
                MissionCategoryCountView(2, 2, 'All', 52, 52, True),
                MissionCategoryCountView(4, 4, 'Delivery', 40, 40, True),
            ),
        )
        rp = RolePanelRootView(
            ship_model='Sidewinder',
            ship_manufacturer='Faulcon DeLacy',
            ship_name='',
            hull_pct=100,
            shield_pct=85,
            shield_status=1,
            commander_name='SHELDON IM',
            suit_name='Flight Suit',
            loadout_name='Default loadout',
            crew_count=1,
            has_fighter=False,
            has_srv=True,
            gunner_status='Idle',
            multicrew=False,
        )
        snap = UIRootSnapshot(
            status=None,
            active_contexts=('gameState', 'PlayerData', 'MissionBoard', 'RolePanelDataStore'),
            game_state={'isOnline': True, 'platform': 'PC'},
            gate=ScaleformRootGate(),
            player_data=PlayerDataRootView(commander_name='SHELDON IM', balance_text='619,739 CR', arx_value=200),
            mission_board=mb,
            role_panel=rp,
            active_components=('ExternalToolsDataStore', 'CockpitPanelVisibilityManager'),
        )
        self.assertEqual(snap.best_ship_model, 'Sidewinder')
        self.assertEqual(snap.best_commander_name, 'SHELDON IM')
        self.assertIn('진행 임무 2/20', format_mission_board_summary(mb, lang='ko'))
        self.assertIn('Active missions 2/20', format_mission_board_summary(mb, lang='en'))
        self.assertIn('선체 100%', format_role_panel_summary(rp, lang='ko'))
        self.assertIn('Hull 100%', format_role_panel_summary(rp, lang='en'))
        self.assertIn('2/20', format_ui_root_context_summary(snap, active_root_class='MissionBoardApp', lang='en') or '')
        self.assertIn('Sidewinder', format_ui_root_context_summary(snap, active_root_class='CockpitRolePanelApp', lang='ko') or '')

        # ShipDashboard without LoadGame must surface RAM ship model + hull/shield and MissionBoard progress
        engine = AccessibilityEngine(live=True, expected_build_id=BUILD_ID, expected_session_id='s-dash')
        dash = ShipDashboard(engine, ui_root_snapshot_getter=lambda: snap)
        sum_items = {it.id: it.value_text for it in dash._build_category_items('summary')}
        self.assertIn('Sidewinder', sum_items['sum.ship'])
        self.assertIn('100%', sum_items['sum.ship'])
        cm_items = {it.id: it.value_text for it in dash._build_category_items('cargo_missions')}
        self.assertIn('2/20', cm_items['cm.missions'])
        self.assertIn('6/6', cm_items['cm.cargo'])

    def test_ui_provider_reads_focus_before_cockpit_monitors_and_normalizes_gui_focus_zero(self) -> None:
        import threading
        import time
        from types import SimpleNamespace
        from elite_access.input_observation import InputEpochGate
        from elite_access.menu_acquisition import HostContextProof
        from elite_access.product_provider import ProductContext, ProviderStopProof
        from elite_access.ui import UIProvider
        from native.scaleform.models import UIFocusSnapshot

        ctx = ProductContext(
            build_id=BUILD_ID,
            session_id='test-ui-startup',
            generation=1,
            pid=46132,
            creation=134000000000000000,
            executable=r'C:\Game\EliteDangerous64.exe',
        )
        owned = object()
        stop = threading.Event()
        gate = InputEpochGate(ctx, owned)
        gate.bind()
        gate.foreground(True, neutral=True)

        calls = {'focus': 0, 'radar': 0, 'collision': 0}
        mode = {'in_cockpit': False, 'gui_focus': 0}

        class FakeReader:
            def read_live_status(self, context):
                if not mode['in_cockpit']:
                    return None
                snap = SimpleNamespace(
                    gui_focus=mode['gui_focus'],
                    to_status_dict=lambda: {'event': 'Status', 'Flags': 0, 'GuiFocus': mode['gui_focus']},
                )
                return snap, time.monotonic_ns()

            def read_radar_snapshot(self, context):
                calls['radar'] += 1
                return SimpleNamespace(visible=False), time.monotonic_ns()

            def read_collision_spatial(self, context):
                calls['collision'] += 1
                return None

            def read_focus(self, context, *, gui_focus=None, should_abort=None):
                calls['focus'] += 1
                if mode['in_cockpit']:
                    return None
                return UIFocusSnapshot(
                    screen_kind='main_menu',
                    root_class='MainMenuApp',
                    screen_label='메인 메뉴',
                    section_name=None,
                    section_label=None,
                    popup_label=None,
                    control_name=None,
                    control_class='components::GlowingHomeButtonLarge',
                    texts=('Continue',),
                    description=None,
                    focused_index=None,
                    enabled=True,
                    toggled=None,
                    expanded=None,
                    gui_focus=None,
                    validated=True,
                    elapsed_ms=5,
                    request_count=10,
                ), time.monotonic_ns()

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='ok')

        prov = UIProvider(
            Path(__file__).resolve().parent.parent,
            host_check=lambda c, h: HostContextProof(c, 'tok', True, True),
            _reader_factory=lambda _proj: FakeReader(),
        )
        prov.bind_input_gate(gate)
        prov.set_radar_monitoring(True, interval_s=0.05)
        prov.set_collision_monitoring(True, interval_s=0.05)
        prov.start(ctx, owned_handle=owned, stop=stop)
        try:
            deadline = time.monotonic() + 1.5
            msgs = []
            while time.monotonic() < deadline and not msgs:
                msgs = prov.poll_messages(verified_only=True)
                if not msgs:
                    time.sleep(0.02)
            self.assertEqual(len(msgs), 1)
            self.assertIn('Continue', msgs[0].text)
            # Cockpit monitors must NOT block or run while MainMenuApp is active
            self.assertEqual(calls['radar'], 0)
            self.assertEqual(calls['collision'], 0)

            # Transition to cockpit (no active UI + StatusManager gui_focus == 0)
            mode['in_cockpit'] = True
            mode['gui_focus'] = 0
            # Trigger fresh foreground epoch so focus confirms no_active_ui
            gate.foreground(False)
            gate.foreground(True, neutral=True)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and (calls['radar'] == 0 or prov.latest_native_status_dict() is None):
                time.sleep(0.03)
            # gui_focus == 0 must normalize to None so cockpit monitors stay enabled
            self.assertIsNone(prov._gui_focus)
            self.assertGreater(calls['radar'], 0)
            self.assertIsNotNone(prov.latest_native_status_dict())
        finally:
            stop.set()
            prov.stop()

    def test_datastore_single_shot_subtrees_vt_list_vt_reactive_and_multislot_pools(self) -> None:
        from native.ui_root import CobraPoolRegistry, KNOWN_UI_COMPONENT_POOLS_BY_BUILD

        s, game = _build_synthetic_game_memory()
        ds_prof = KNOWN_DATASTORE_PROFILES_BY_BUILD[BUILD_ID]

        # Build a dedicated synthetic DataStore containing vt_list, vt_reactive (with nested list & reactive), and 3 roots
        slab = s.alloc(0x1000)
        real_ds = slab + ds_prof.slab_instance_offset
        s.write(MODULE_BASE + ds_prof.pool_slab_rva, struct.pack('<Q', slab))

        nodes_cap = 128
        nodes_ptr = s.alloc(nodes_cap * 48)
        st_cap = 0x4000
        st_start = s.alloc(st_cap)
        st_base = st_start + st_cap - 16
        sym_to_id: dict[str, int] = {'': 0}

        def intern_sym(name: str) -> int:
            if name in sym_to_id:
                return sym_to_id[name]
            sid = len(sym_to_id)
            sym_to_id[name] = sid
            sbuf = s.alloc(0x80, align=16)
            s.write(sbuf + 6, name.encode('utf-8') + b'\x00')
            s.write(st_base - sid * 16, struct.pack('<Q', sbuf))
            return sid

        def alloc_val(val) -> int:
            if isinstance(val, list):
                vobj = s.alloc(0x100, align=16)
                s.write(vobj + 0x00, struct.pack('<QQ', MODULE_BASE + ds_prof.vt_list, 1))
                elem_ptrs = [alloc_val(x) for x in val]
                if len(elem_ptrs) <= 8:
                    arr_ptr = vobj + 0x30
                else:
                    arr_ptr = s.alloc(len(elem_ptrs) * 8 + 0x20, align=16)
                for ei, ep in enumerate(elem_ptrs):
                    s.write(arr_ptr + ei * 8, struct.pack('<Q', ep))
                s.write(vobj + 0x10, struct.pack('<QQQ', arr_ptr, 0x40, 0x40))
                s.write(vobj + 0x80, struct.pack('<QQ', len(elem_ptrs), arr_ptr))
                return vobj
            if isinstance(val, tuple) and len(val) == 2 and val[0] == '__reactive__':
                mapping = val[1]
                vobj = s.alloc(0x80, align=16)
                nbkts = 17
                bkt_arr = s.alloc(nbkts * 8 + 0x20, align=16)
                # Initialize empty intrusive bucket heads pointing to themselves
                for bi in range(nbkts):
                    s.write(bkt_arr + bi * 8, struct.pack('<Q', bkt_arr + bi * 8))
                for idx_k, (rk, rv) in enumerate(mapping.items()):
                    bi = (idx_k * 5 + 1) % nbkts
                    head = bkt_arr + bi * 8
                    old_first = struct.unpack('<Q', s._raw_read(head, 8))[0]
                    node = s.alloc(0x40, align=16)
                    sid = intern_sym(rk)
                    vp_child = alloc_val(rv)
                    s.write(node + 0x00, struct.pack('<Q', old_first))
                    s.write(node + 0x08, struct.pack('<H6x', sid))
                    s.write(node + 0x10, struct.pack('<Q', vp_child))
                    s.write(head, struct.pack('<Q', node))
                s.write(vobj + 0x00, struct.pack('<QQ', MODULE_BASE + ds_prof.vt_reactive, 1))
                s.write(vobj + 0x10, struct.pack('<QQQQ', bkt_arr, nbkts, 0, len(mapping)))
                return vobj
            vobj = s.alloc(0x40, align=16)
            if isinstance(val, bool):
                s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_bool, 1, 1 if val else 0))
            elif isinstance(val, int):
                s.write(vobj, struct.pack('<QQq', MODULE_BASE + ds_prof.vt_i32, 1, val))
            elif isinstance(val, float):
                bits = struct.unpack('<I', struct.pack('<f', val))[0]
                s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_f32, 1, bits))
            elif isinstance(val, str):
                raw = val.encode('utf-8') + b'\x00'
                fstr = s.alloc(max(0x200, 0x20 + len(raw)), align=16)
                s.write(fstr, struct.pack('<QQI', len(val.encode('utf-8')), len(val.encode('utf-8')) + 1, 1) + raw)
                s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_str, 1, fstr))
            return vobj

        node_records: list[list[int]] = []

        def add_node(parent: int, name: str, node_type: int, val=None) -> int:
            idx = len(node_records)
            sid = intern_sym(name)
            vp = alloc_val(val) if (node_type == 1 and val is not None) else 0
            hv = 1 if (node_type == 1 and val is not None) else 0
            rec = [parent, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, sid, node_type, 1, vp, hv]
            node_records.append(rec)
            if parent != 0xFFFFFFFF:
                old_first = node_records[parent][1]
                rec[2] = old_first
                if old_first != 0xFFFFFFFF:
                    node_records[old_first][3] = idx
                node_records[parent][1] = idx
            return idx

        def populate(parent: int, mapping: dict) -> None:
            for k, v in mapping.items():
                if isinstance(v, dict):
                    c = add_node(parent, k, 0)
                    populate(c, v)
                else:
                    add_node(parent, k, 1, v)

        root = add_node(0xFFFFFFFF, '', 0)
        populate(root, {
            'gameState': {'isOnline': True, 'hasCarrierAccess': True, 'platform': 'PC'},
            'MissionBoard': {
                'MissionInformation': {
                    'Objectives': {
                        'objectives': ['Deliver data to Coelho Station', 'Collect payment'],
                    },
                },
                'CompleteMission': {
                    'rewardSummary': ('__reactive__', {
                        'credits': 28720,
                        'items': ['Credits 28,720', 'Rep ++'],
                    }),
                },
                'Aftermath': {
                    'contactData': ('__reactive__', {
                        'giver': ('__reactive__', {'name': 'Elden Henry', 'rep': 2}),
                    }),
                },
            },
            'Powerplay': {
                'PowerList': {
                    'Jerome Archer': {'colour': [0.6196, 0.0039, 0.9882]},
                },
            },
        })
        for idx, (p, fc, ns, ps, sid, nt, gen, vp, hv) in enumerate(node_records):
            s.write(nodes_ptr + idx * 48, struct.pack('<4IHBB4xQQQ', p, fc, ns, ps, sid, nt, gen, vp, hv, 0))
        s.write(real_ds + 0x00, struct.pack('<Q', MODULE_BASE + ds_prof.vtable_rva))
        s.write(real_ds + 0x18, struct.pack('<QQQI', nodes_cap, len(node_records), nodes_ptr, root))
        s.write(real_ds + 0x108 + 0x10, struct.pack('<QQQQQ', 16, st_start, st_start + st_cap, st_cap, st_base))
        s.write(real_ds + 0x108 + 0x42, struct.pack('<H', len(sym_to_id)))

        # Wrap session.read to verify node table is read ONCE across all 3 subtrees!
        node_table_reads = [0]
        orig_read = s.read

        def counting_read(address, size, owner_slot, expected_owner, span):
            if owner_slot == real_ds + 0x28 and expected_owner == nodes_ptr:
                node_table_reads[0] += 1
            return orig_read(address, size, owner_slot, expected_owner, span)

        s.read = counting_read  # type: ignore[method-assign]
        ds = DataStoreBridge()
        res = ds.read_subtrees(
            s,
            game,
            [('/gameState', 2, 64), ('/MissionBoard', 5, 512), ('/Powerplay', 4, 256)],
        )
        self.assertIsNotNone(res)
        roots, trees = res
        self.assertEqual(node_table_reads[0], 1)
        self.assertEqual(set(roots), {'gameState', 'MissionBoard', 'Powerplay'})
        self.assertEqual(
            trees['/MissionBoard']['MissionInformation']['Objectives']['objectives'],
            ['Deliver data to Coelho Station', 'Collect payment'],
        )
        self.assertEqual(
            trees['/MissionBoard']['CompleteMission']['rewardSummary'],
            {'credits': 28720, 'items': ['Credits 28,720', 'Rep ++']},
        )
        self.assertEqual(
            trees['/MissionBoard']['Aftermath']['contactData'],
            {'giver': {'name': 'Elden Henry', 'rep': 2}},
        )
        self.assertEqual(
            trees['/Powerplay']['PowerList']['Jerome Archer']['colour'],
            [0.6196, 0.0039, 0.9882],
        )

        # Verify CobraPoolRegistry multi-slot recovery when slot 0 (+0x80) is freelist & live instance is at +0xa40!
        specs = {sp.name: sp for sp in KNOWN_UI_COMPONENT_POOLS_BY_BUILD[BUILD_ID]}
        vis_sp = specs['CockpitPanelVisibilityManager']
        vis_slab = s.alloc(0x2000)
        s.write(MODULE_BASE + vis_sp.pool_rva + vis_sp.slab_offset, struct.pack('<Q', vis_slab))
        s.write(vis_slab + 0x48, struct.pack('<Q', 0x2000))
        # Slot 0 has freelist heap pointer (NOT vtable), while slot +0xa40 has real vtable & player cockpit entity
        s.write(vis_slab + 0x80, struct.pack('<Q', vis_slab + 0x200))
        s.write(vis_slab + 0xA40, struct.pack('<Q', MODULE_BASE + vis_sp.vtable_rva))
        s.write(vis_slab + 0xA40 + 0x38, struct.pack('<Q', 0x21016568D90))

        reg = CobraPoolRegistry()
        found = reg.resolve_active_components(
            s, game, names=('CockpitPanelVisibilityManager',), preferred_entity=0x21016568D90,
        )
        self.assertEqual(found.get('CockpitPanelVisibilityManager'), vis_slab + 0xA40)
        # Second call hits O(1) slot cache cleanly
        found2 = reg.resolve_active_components(
            s, game, names=('CockpitPanelVisibilityManager',), preferred_entity=0x21016568D90,
        )
        self.assertEqual(found2.get('CockpitPanelVisibilityManager'), vis_slab + 0xA40)

    def test_ui_root_hub_depth2_to_6_views_lazy_powerplay_and_extra_contexts(self) -> None:
        from native.ui_root import (
            format_external_panel_summary,
            format_map_ui_summary,
            format_mission_detail_summary,
            format_outfitting_comparison,
            format_powerplay_summary,
            format_station_menu_summary,
            format_ui_root_context_summary,
        )

        s, game = _build_synthetic_game_memory()
        ds_prof = KNOWN_DATASTORE_PROFILES_BY_BUILD[BUILD_ID]

        slab = s.alloc(0x1000)
        real_ds = slab + ds_prof.slab_instance_offset
        s.write(MODULE_BASE + ds_prof.pool_slab_rva, struct.pack('<Q', slab))

        nodes_cap = 512
        nodes_ptr = s.alloc(nodes_cap * 48)
        st_cap = 0x8000
        st_start = s.alloc(st_cap)
        st_base = st_start + st_cap - 16
        sym_to_id: dict[str, int] = {'': 0}

        def intern_sym(name: str) -> int:
            if name in sym_to_id:
                return sym_to_id[name]
            sid = len(sym_to_id)
            sym_to_id[name] = sid
            sbuf = s.alloc(0x80, align=16)
            s.write(sbuf + 6, name.encode('utf-8') + b'\x00')
            s.write(st_base - sid * 16, struct.pack('<Q', sbuf))
            return sid

        def alloc_val(val) -> int:
            if isinstance(val, list):
                vobj = s.alloc(0x100, align=16)
                s.write(vobj + 0x00, struct.pack('<QQ', MODULE_BASE + ds_prof.vt_list, 1))
                elem_ptrs = [alloc_val(x) for x in val]
                arr_ptr = vobj + 0x30 if len(elem_ptrs) <= 8 else s.alloc(len(elem_ptrs) * 8 + 0x20, align=16)
                for ei, ep in enumerate(elem_ptrs):
                    s.write(arr_ptr + ei * 8, struct.pack('<Q', ep))
                s.write(vobj + 0x10, struct.pack('<QQQ', arr_ptr, 0x40, 0x40))
                s.write(vobj + 0x80, struct.pack('<QQ', len(elem_ptrs), arr_ptr))
                return vobj
            if isinstance(val, tuple) and len(val) == 2 and val[0] == '__reactive__':
                mapping = val[1]
                vobj = s.alloc(0x80, align=16)
                nbkts = 17
                bkt_arr = s.alloc(nbkts * 8 + 0x20, align=16)
                for bi in range(nbkts):
                    s.write(bkt_arr + bi * 8, struct.pack('<Q', bkt_arr + bi * 8))
                for idx_k, (rk, rv) in enumerate(mapping.items()):
                    bi = (idx_k * 3 + 2) % nbkts
                    head = bkt_arr + bi * 8
                    old_first = struct.unpack('<Q', s._raw_read(head, 8))[0]
                    node = s.alloc(0x40, align=16)
                    sid = intern_sym(rk)
                    vp_child = alloc_val(rv)
                    s.write(node + 0x00, struct.pack('<Q', old_first))
                    s.write(node + 0x08, struct.pack('<H6x', sid))
                    s.write(node + 0x10, struct.pack('<Q', vp_child))
                    s.write(head, struct.pack('<Q', node))
                s.write(vobj + 0x00, struct.pack('<QQ', MODULE_BASE + ds_prof.vt_reactive, 1))
                s.write(vobj + 0x10, struct.pack('<QQQQ', bkt_arr, nbkts, 0, len(mapping)))
                return vobj
            vobj = s.alloc(0x40, align=16)
            if isinstance(val, bool):
                s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_bool, 1, 1 if val else 0))
            elif isinstance(val, int):
                s.write(vobj, struct.pack('<QQq', MODULE_BASE + ds_prof.vt_i32, 1, val))
            elif isinstance(val, float):
                bits = struct.unpack('<I', struct.pack('<f', val))[0]
                s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_f32, 1, bits))
            elif isinstance(val, str):
                raw = val.encode('utf-8') + b'\x00'
                fstr = s.alloc(max(0x200, 0x20 + len(raw)), align=16)
                s.write(fstr, struct.pack('<QQI', len(val.encode('utf-8')), len(val.encode('utf-8')) + 1, 1) + raw)
                s.write(vobj, struct.pack('<QQQ', MODULE_BASE + ds_prof.vt_str, 1, fstr))
            return vobj

        node_records: list[list[int]] = []

        def add_node(parent: int, name: str, node_type: int, val=None) -> int:
            idx = len(node_records)
            sid = intern_sym(name)
            vp = alloc_val(val) if (node_type == 1 and val is not None) else 0
            hv = 1 if (node_type == 1 and val is not None) else 0
            rec = [parent, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, sid, node_type, 1, vp, hv]
            node_records.append(rec)
            if parent != 0xFFFFFFFF:
                old_first = node_records[parent][1]
                rec[2] = old_first
                if old_first != 0xFFFFFFFF:
                    node_records[old_first][3] = idx
                node_records[parent][1] = idx
            return idx

        def populate(parent: int, mapping: dict) -> None:
            for k, v in mapping.items():
                if isinstance(v, dict):
                    c = add_node(parent, k, 0)
                    populate(c, v)
                else:
                    add_node(parent, k, 1, v)

        root = add_node(0xFFFFFFFF, '', 0)
        populate(root, {
            'gameState': {
                'isOnline': True,
                'hasCarrierAccess': True,
                'isCarrierOwner': False,
                'hasSquadronCarrierAccess': True,
                'isTutorialFlow': False,
                'isOperationDisabled': True,
                'hasOperationsAccess': True,
                'toggledBinding': True,
                'platform': 'PC',
            },
            'MissionBoard': {
                'PlayerInfo': {'commanderName': 'SHELDON IM', 'missions': '3/20'},
                'MissionList': {
                    '1': {
                        'id': 1,
                        'missionTitle': 'Courier Job to Dromi',
                        'destinationString': 'Mawson Dock',
                        'factionName': 'Pilots Federation Local Branch',
                        'rewardLabel': '25,000 CR',
                        'selectable': True,
                        'isIllegal': False,
                    },
                },
                'MissionInformation': {
                    'Objectives': {
                        'missionTitle': 'Courier Job to Dromi',
                        'missionType': 'Courier',
                        'objectives': ['Deliver data to Mawson Dock', 'Return for payment'],
                    },
                    'Rewards': {
                        '0': {'id': 0, 'rewardLabel': '25,000 CR', 'rewardAmount': '25000', 'rewardType': 1},
                        '1': {'id': 1, 'rewardLabel': 'Rep ++', 'rewardType': 2, 'reputation': 2},
                    },
                    'Location': {'system': 'Dromi', 'station': 'Mawson Dock'},
                    'Requirements': {'rank': 'Harmless'},
                },
                'CompleteMission': {
                    'missionTitle': 'Courier Job to Dromi',
                    'selectable': True,
                    'completed': True,
                    'rewardSummary': ('__reactive__', {'credits': '25,000 CR', 'rep': 'Rep ++'}),
                },
                'Aftermath': {
                    'factionRelationship': 2,
                    'contactData': ('__reactive__', {'giver': ('__reactive__', {'name': 'Elden Henry'})}),
                },
                'CommunityGoalInformation': {
                    'title': 'Galactic Relief Drive',
                    'Location': {'system': 'Sol'},
                    'Progress': {'tier': 'Tier 3'},
                    'Objectives': ['Deliver Medical Supplies'],
                },
            },
            'outfitting': {
                'loadoutClass': '$sidewinder_name;',
                'creditsBalance': 500000,
                'categories': {
                    '53': {'categoryID': 53, 'groupId': 4, 'label': 'Life Support', 'balanceAvailableCount': 3},
                },
                'itemSlots': {
                    'LifeSupport': {'slotId': 'LifeSupport', 'slotLabel': 'Life Support', 'longName': '1E Life Support', 'moduleSize': 1, 'moduleClass': 'E'},
                },
                'loadoutStats': {
                    'JumpRange': {'label': 'Jump Range', 'valueStr': '17.80', 'unit': 'LY'},
                },
                'itemComparisonStats': {
                    'JumpRange': {'label': 'Jump Range', 'currentValueStr': '17.80 LY', 'newValueStr': '19.10 LY', 'diffStr': '+1.30 LY', 'isBetter': True},
                    'Mass': {'label': 'Mass', 'currentValueStr': '2.0 T', 'newValueStr': '1.3 T', 'diffStr': '-0.7 T', 'isBetter': True},
                },
            },
            'StationMenu': {
                'Header': {'stationName': 'Coelho Station', 'factionName': 'Pilots Federation', 'allegiance': 'Independent'},
                'Status': {'state': 'Boom'},
                'Navigation': {
                    'Market': {'label': 'Commodities Market', 'enabled': True},
                    'Shipyard': {'label': 'Shipyard', 'enabled': False},
                },
                'News': {'0': 'Local trade surging'},
                'MaterialTransfer': {'Materials': {'0': 'Iron', '1': 'Carbon'}},
            },
            'CockpitExternal': {
                'Transactions': {
                    'Missions': {'0': {'missionTitle': 'Data Delivery to Dromi'}},
                    'MissionDetails': {
                        'missionTitle': 'Data Delivery to Dromi',
                        'Objectives': ['Dock at Mawson Dock'],
                        'Rewards': ['25,000 CR'],
                        'DepotData': {'remaining': '0T'},
                    },
                    'VoucherDetails': {'bounty': '4,500 CR'},
                },
                'MotherlodeDetonationTime': 10.5,
            },
            'GalaxyMap': {
                'SelectedSystemDetails': {
                    'systemName': 'Dromi',
                    'PoliticalDetails': {'allegiance': 'Federation'},
                    'AstronomicalDetails': {'starClass': 'K-Class'},
                    'MarketList': {'0': {'name': 'Mawson Dock'}},
                    'StoredShips': {'0': {'name': 'Cobra Mk III'}},
                    'Missions': {'0': {'title': 'Courier'}},
                },
                'RouteTracker': {'destinationName': 'Dromi', 'remainingJumps': 2},
            },
            'RolePanelDataStore': {
                'MothershipData': {'shipModel': 'Sidewinder', 'Stats': {'hull': 1.0, 'shieldValue': 0.9}},
                'SRVListData': {'0': {'name': 'Scarab'}},
                'FighterListData': {'0': {'name': 'Taipan'}},
                'CrewListData': {'0': {'name': 'A. Vance'}},
                'CommanderLoadoutInfoData': {'suit': 'Maverick Suit'},
            },
            'audioPlayer': {
                'currentlyPlayingTitle': 'GalNet Digest',
                'state': 1,
                'playlist': {'0': {'title': 'GalNet Digest'}, '1': {'title': 'Codex Entry 1'}},
            },
            'Codex': {
                'activeSection': 'Knowledge Base',
                'KnowledgeBase': {'Article': {'title': 'The Pilots Federation', 'summary': 'Independent pilots guild'}},
                'Commander': {'Stats': {'systemsVisited': '12'}},
                'GalacticRegions': {'0': 'Inner Orion Spur', '1': 'Formidine Rift'},
            },
            'MainMenu': {
                'ServerBroadcast': 'Server maintenance at 07:00 UTC',
                'Continue': {
                    'Open': {'title': 'Open Play'},
                    'Solo': {'title': 'Solo'},
                    'PrivateList': {'0': 'Group A'},
                    'TrainingChallengesList': {'0': 'Basic Flight'},
                },
            },
            'Powerplay': {
                'PlayerData': {'pledgedPower': 'Jerome Archer', 'rank': '3', 'merits': '1,500'},
                'PowerList': {'Jerome Archer': {'colour': [0.6, 0.0, 0.9]}, 'Aisling Duval': {'colour': [0.2, 0.6, 1.0]}},
                'Assignments': {'0': {'title': 'Deliver Data'}},
            },
            'Squadrons': {'name': 'Test Squadron', 'memberCount': 5},
        })

        for idx, (p, fc, ns, ps, sid, nt, gen, vp, hv) in enumerate(node_records):
            s.write(nodes_ptr + idx * 48, struct.pack('<4IHBB4xQQQ', p, fc, ns, ps, sid, nt, gen, vp, hv, 0))
        s.write(real_ds + 0x00, struct.pack('<Q', MODULE_BASE + ds_prof.vtable_rva))
        s.write(real_ds + 0x18, struct.pack('<QQQI', nodes_cap, len(node_records), nodes_ptr, root))
        s.write(real_ds + 0x108 + 0x10, struct.pack('<QQQQQ', 16, st_start, st_start + st_cap, st_cap, st_base))
        s.write(real_ds + 0x108 + 0x42, struct.pack('<H', len(sym_to_id)))

        hub = UIRootHub()
        # Default call: include_powerplay=False must skip Powerplay completely while capturing extra_contexts
        snap = hub.read_snapshot(s, game)
        self.assertIsNone(snap.powerplay)
        self.assertIsNotNone(snap.extra_contexts)
        assert snap.extra_contexts is not None
        self.assertIn('Squadrons', snap.extra_contexts)
        self.assertNotIn('Powerplay', snap.extra_contexts)

        # Expanded GameState flags
        assert snap.game_state_view is not None
        self.assertTrue(snap.game_state_view.has_carrier_access)
        self.assertTrue(snap.game_state_view.has_squadron_carrier_access)
        self.assertTrue(snap.game_state_view.is_operation_disabled)
        self.assertTrue(snap.game_state_view.toggled_binding)

        # MissionBoard Depth 3-5
        assert snap.mission_board is not None
        self.assertEqual(len(snap.mission_board.mission_list), 1)
        self.assertEqual(snap.mission_board.mission_list[0].title, 'Courier Job to Dromi')
        assert snap.mission_board.selected_detail is not None
        self.assertEqual(
            snap.mission_board.selected_detail.objectives,
            ('Deliver data to Mawson Dock', 'Return for payment'),
        )
        self.assertEqual(len(snap.mission_board.selected_detail.rewards), 2)
        self.assertIn('Deliver data to Mawson Dock', format_mission_detail_summary(snap.mission_board.selected_detail, lang='en'))
        self.assertIn('목표:', format_mission_detail_summary(snap.mission_board.selected_detail, lang='ko'))
        assert snap.mission_board.complete_mission is not None
        self.assertIn('25,000 CR', snap.mission_board.complete_mission.reward_summary)
        assert snap.mission_board.aftermath is not None
        self.assertIn('Elden Henry', snap.mission_board.aftermath.contact_summary)
        self.assertEqual(len(snap.mission_board.community_goals), 1)

        # Outfitting Depth 2-3
        assert snap.outfitting is not None
        self.assertEqual(len(snap.outfitting.categories), 1)
        self.assertEqual(len(snap.outfitting.item_slots), 1)
        self.assertEqual(len(snap.outfitting.loadout_stats), 1)
        self.assertEqual(len(snap.outfitting.comparison_stats), 2)
        self.assertIn('Jump Range +1.30 LY (향상)', format_outfitting_comparison(snap.outfitting, lang='ko'))
        self.assertIn('Jump Range +1.30 LY (better)', format_outfitting_comparison(snap.outfitting, lang='en'))

        # StationMenu, ExternalPanel, MapUI, RolePanel, AudioPlayer, Codex, MainMenu
        assert snap.station_menu is not None
        self.assertEqual(snap.station_menu.station_name, 'Coelho Station')
        self.assertEqual(snap.station_menu.services_available, ('Commodities Market',))
        self.assertEqual(snap.station_menu.services_unavailable, ('Shipyard',))
        self.assertEqual(snap.station_menu.material_transfer_count, 2)
        self.assertIn('Coelho Station', format_station_menu_summary(snap.station_menu, lang='en'))
        self.assertIn('이용 가능 서비스 1개', format_station_menu_summary(snap.station_menu, lang='ko'))

        assert snap.external_panel is not None
        self.assertEqual(snap.external_panel.active_mission_count, 1)
        self.assertEqual(snap.external_panel.selected_objectives, ('Dock at Mawson Dock',))
        self.assertAlmostEqual(snap.external_panel.motherlode_detonation_s or 0.0, 10.5, places=2)
        self.assertIn('진행 임무 1건', format_external_panel_summary(snap.external_panel, lang='ko'))
        self.assertIn('1 active missions', format_external_panel_summary(snap.external_panel, lang='en'))

        assert snap.map_ui is not None
        self.assertEqual(snap.map_ui.selected_system_name, 'Dromi')
        self.assertEqual(snap.map_ui.route_jumps, 2)
        self.assertEqual(snap.map_ui.stored_ships_count, 1)
        self.assertIn('항로 Dromi (2회 도약)', format_map_ui_summary(snap.map_ui, lang='ko'))
        self.assertIn('Route Dromi (2 jumps)', format_map_ui_summary(snap.map_ui, lang='en'))

        assert snap.role_panel is not None
        self.assertEqual(snap.role_panel.srv_names, ('Scarab',))
        self.assertEqual(snap.role_panel.fighter_names, ('Taipan',))
        self.assertEqual(snap.role_panel.crew_names, ('A. Vance',))
        self.assertIn('Maverick Suit', snap.role_panel.loadout_info)

        assert snap.audio_player is not None
        self.assertEqual(snap.audio_player.playlist_count, 2)

        assert snap.codex is not None
        self.assertEqual(snap.codex.article_title, 'The Pilots Federation')
        self.assertEqual(snap.codex.regions_count, 2)

        assert snap.main_menu is not None
        self.assertIn('Server maintenance', snap.main_menu.server_broadcast)
        self.assertEqual(snap.main_menu.private_groups_count, 1)
        self.assertEqual(snap.main_menu.training_count, 1)

        # Explicit include_powerplay=True decodes Powerplay lazily on demand
        snap_pp = hub.read_snapshot(s, game, include_powerplay=True)
        assert snap_pp.powerplay is not None
        self.assertEqual(snap_pp.powerplay.player_power, 'Jerome Archer')
        self.assertEqual(snap_pp.powerplay.power_count, 2)
        self.assertEqual(snap_pp.powerplay.assignments_count, 1)
        self.assertIn('소속 세력 Jerome Archer', format_powerplay_summary(snap_pp.powerplay, lang='ko'))
        self.assertIn('Pledged to Jerome Archer', format_powerplay_summary(snap_pp.powerplay, lang='en'))
        self.assertIn('Jerome Archer', format_ui_root_context_summary(snap_pp, active_root_class='PowerplayPledgeApp', lang='en') or '')

    def test_enrich_focus_text_from_ui_root_bilingual_and_dedupe(self) -> None:
        from types import SimpleNamespace
        from native.ui_root import (
            CodexRootView,
            CompleteMissionView,
            ExternalPanelRootView,
            MapUIRootView,
            MissionBoardRootView,
            MissionDetailView,
            MissionRewardView,
            OutfittingComparisonStatView,
            OutfittingRootView,
            PowerplayRootView,
            StationMenuRootView,
            UIRootSnapshot,
            enrich_focus_text_from_ui_root,
        )

        ui_root = UIRootSnapshot(
            status=None,
            active_contexts=('outfitting', 'MissionBoard', 'StationMenu', 'CockpitExternal', 'GalaxyMap', 'Powerplay', 'Codex'),
            game_state={},
            gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='Sidewinder',
                credits_balance=500000,
                insurance_cost=3000,
                stored_modules_count=1,
                max_stored_modules=600,
                ship_is_hot=False,
                invalid_slot_reason='',
                groups=(),
                items_by_category={},
                comparison_stats=(
                    OutfittingComparisonStatView('Jump Range', '17.8 LY', '19.1 LY', '+1.3 LY', True),
                ),
            ),
            mission_board=MissionBoardRootView(
                commander_name='SHELDON IM',
                credits_text='500,000 CR',
                missions_progress='2/20',
                cargo_capacity='4/4',
                jump_range_text='17.8 LY',
                status='OK',
                depot_available=0,
                complete_available=1,
                categories=(),
                selected_detail=MissionDetailView(
                    title='Courier Job',
                    mission_type='Courier',
                    objectives=('Deliver data to Dromi',),
                    rewards=(MissionRewardView(0, '25,000 CR', '25000', 1),),
                ),
                complete_mission=CompleteMissionView(
                    title='Courier Job',
                    selectable=True,
                    completed=True,
                    reward_summary=('25,000 CR', 'Rep ++'),
                ),
            ),
            station_menu=StationMenuRootView(
                station_name='Coelho Station',
                faction_name='Pilots Federation',
                services_available=('Market', 'Outfitting'),
            ),
            external_panel=ExternalPanelRootView(
                active_mission_count=1,
                selected_objectives=('Dock at Mawson Dock',),
                selected_rewards=('25,000 CR',),
            ),
            map_ui=MapUIRootView(
                is_system_map=False,
                selected_system_name='Dromi',
                route_jumps=2,
                route_destination='Dromi',
            ),
            codex=CodexRootView(article_title='The Pilots Federation'),
            powerplay=PowerplayRootView(player_power='Jerome Archer', player_rank='3', assignments_count=1),
        )

        # Outfitting comparison enrichment (KO & EN) — intra-screen vs screen entry
        outf_focus = SimpleNamespace(root_class='Outfitting3App', control_class='ModuleItem', section_name='shop', control_name=None)
        ko_outf = enrich_focus_text_from_ui_root(outf_focus, ui_root, '2A FSD', prev_obs=outf_focus, lang='ko')
        en_outf = enrich_focus_text_from_ui_root(outf_focus, ui_root, '2A FSD', prev_obs=outf_focus, lang='en')
        self.assertIn('비교: Jump Range +1.3 LY (향상)', ko_outf)
        self.assertIn('Compare: Jump Range +1.3 LY (better)', en_outf)
        self.assertNotIn('보험료', ko_outf)
        ko_entry = enrich_focus_text_from_ui_root(outf_focus, ui_root, '2A FSD', prev_obs=None, lang='ko')
        self.assertIn('Sidewinder', ko_entry)
        self.assertIn('보험료 3,000 크레딧', ko_entry)
        self.assertIn('비교: Jump Range +1.3 LY (향상)', ko_entry)

        # Duplicate suppression when base_text already contains the phrase
        deduped = enrich_focus_text_from_ui_root(outf_focus, ui_root, '2A FSD, Compare: Jump Range +1.3 LY (better)', prev_obs=outf_focus, lang='en')
        self.assertEqual(deduped, '2A FSD, Compare: Jump Range +1.3 LY (better)')

        # Render-vs-State Boundary (#137): MissionBoard detail/accept/reward controls already
        # have game-rendered Scaleform text — do NOT overlay DataStore objective/reward sentences,
        # while screen entry still enriches structured Mission Board counts.
        mb_det = SimpleNamespace(root_class='MissionBoardApp', control_class='MissionDetailAcceptButton', section_name='detail', control_name=None)
        self.assertEqual(
            enrich_focus_text_from_ui_root(mb_det, ui_root, 'Accept Mission', prev_obs=mb_det, lang='en'),
            'Accept Mission',
        )
        self.assertEqual(
            enrich_focus_text_from_ui_root(mb_det, ui_root, 'Accept Mission', prev_obs=mb_det, lang='ko'),
            'Accept Mission',
        )
        mb_entry_en = enrich_focus_text_from_ui_root(mb_det, ui_root, 'Accept Mission', prev_obs=None, lang='en')
        self.assertIn('Active missions 2/20', mb_entry_en)
        self.assertIn('1 ready to complete', mb_entry_en)
        self.assertNotIn('Deliver data to Dromi', mb_entry_en)

        # StationMenu on screen entry vs intra-screen move
        sm_focus = SimpleNamespace(root_class='StationMenu2App', control_class='Button', section_name='main', control_name=None)
        self.assertIn('Coelho Station', enrich_focus_text_from_ui_root(sm_focus, ui_root, 'Mission Board', prev_obs=None, lang='en'))
        self.assertEqual(
            enrich_focus_text_from_ui_root(sm_focus, ui_root, 'Mission Board', prev_obs=sm_focus, lang='en'),
            'Mission Board',
        )

        # Render-vs-State Boundary (#137): External panel Transactions renders mission details
        # natively via Scaleform — do not overlay DataStore objective/reward sentences onto focus.
        ep_focus = SimpleNamespace(root_class='CockpitExternalPanelApp', control_class='MissionItem', section_name='transactions', control_name=None)
        self.assertEqual(
            enrich_focus_text_from_ui_root(ep_focus, ui_root, 'Courier Job', prev_obs=ep_focus, lang='en'),
            'Courier Job',
        )
        self.assertEqual(
            enrich_focus_text_from_ui_root(ep_focus, ui_root, 'Courier Job', prev_obs=ep_focus, lang='ko'),
            'Courier Job',
        )

        # MapUI map_selection enrichment
        map_focus = SimpleNamespace(root_class='MapUIApp', control_class='MapCursor', section_name='map', control_name='map_selection')
        self.assertIn('항로 Dromi (2회 도약)', enrich_focus_text_from_ui_root(map_focus, ui_root, 'Dromi', prev_obs=map_focus, lang='ko'))

        # Powerplay & Codex on screen entry
        pp_focus = SimpleNamespace(root_class='PowerplayPledgeApp', control_class='Button', section_name='main', control_name=None)
        self.assertIn('Jerome Archer', enrich_focus_text_from_ui_root(pp_focus, ui_root, 'Overview', prev_obs=None, lang='en'))
        cx_focus = SimpleNamespace(root_class='CodexApp', control_class='Button', section_name='kb', control_name=None)
        self.assertIn('The Pilots Federation', enrich_focus_text_from_ui_root(cx_focus, ui_root, 'Article', prev_obs=None, lang='en'))

    def test_ui_provider_enriches_focus_and_hud_ship_state_fallback_and_dashboard_views(self) -> None:
        import threading
        import time
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.dashboard import ShipDashboard
        from elite_access.input_observation import InputEpochGate
        from elite_access.menu_acquisition import HostContextProof
        from elite_access.product_provider import ProductContext, ProviderStopProof
        from elite_access.ui import _DefaultScaleformReader
        from elite_access.ui import UIProvider
        from native.scaleform.models import HudTelemetrySnapshot, UIFocusSnapshot
        from native import scaleform as sfh
        from native.ship_state import ShipEngineView, ShipHeatView, ShipNavTargetView, ShipStateSnapshot
        from native.ui_root import (
            ExternalPanelRootView,
            MapUIRootView,
            OutfittingComparisonStatView,
            OutfittingRootView,
            StationMenuRootView,
            UIRootSnapshot,
        )

        # 1. Verify _DefaultScaleformReader._merge_hud_with_ship_state (None & partial preservation)
        ship_snap = ShipStateSnapshot(
            status=None,
            engine=ShipEngineView(speed_m_s=145.4, throttle_ratio=0.5),
            heat=ShipHeatView(heat_ratio=1.08),
            nav_target=ShipNavTargetView(
                locked_target_id=7,
                target_name='Coelho Station',
                distance_m=15400.0,
            ),
        )
        from_none = _DefaultScaleformReader._merge_hud_with_ship_state(None, ship_snap, sfh)
        self.assertIsNotNone(from_none)
        assert from_none is not None
        self.assertEqual(from_none.speed_text, '145')
        self.assertEqual(from_none.heat_text, '108%')
        self.assertTrue(from_none.heat_warning)
        self.assertEqual(from_none.target_name, 'Coelho Station')
        self.assertEqual(from_none.target_distance, '15.4 km')

        partial = HudTelemetrySnapshot(speed_text='210', heat_text=None, target_name='Existing Target', target_distance=None)
        merged = _DefaultScaleformReader._merge_hud_with_ship_state(partial, ship_snap, sfh)
        self.assertEqual(merged.speed_text, '210')
        self.assertEqual(merged.target_name, 'Existing Target')
        self.assertEqual(merged.heat_text, '108%')
        self.assertEqual(merged.target_distance, '15.4 km')

        # 2. Verify UIProvider enriches Outfitting3App focus speech from UIRootHub and passes include_powerplay lazily
        ctx = ProductContext(
            build_id=BUILD_ID,
            session_id='test-enrich',
            generation=1,
            pid=46132,
            creation=134000000000000000,
            executable=r'C:\Game\EliteDangerous64.exe',
        )
        owned = object()
        stop = threading.Event()
        gate = InputEpochGate(ctx, owned)
        gate.bind()
        gate.foreground(True, neutral=True)
        root_calls: list[dict] = []

        ui_root_snap = UIRootSnapshot(
            status=None,
            active_contexts=('outfitting', 'StationMenu', 'CockpitExternal', 'GalaxyMap'),
            game_state={'isOnline': True},
            gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='Sidewinder',
                credits_balance=500000,
                insurance_cost=3000,
                stored_modules_count=1,
                max_stored_modules=600,
                ship_is_hot=False,
                invalid_slot_reason='',
                groups=(),
                items_by_category={},
                comparison_stats=(
                    OutfittingComparisonStatView('Jump Range', '17.8 LY', '19.5 LY', '+1.7 LY', True),
                ),
            ),
            station_menu=StationMenuRootView(
                station_name='Coelho Station',
                faction_name='Pilots Federation',
                services_available=('Market', 'Outfitting'),
            ),
            external_panel=ExternalPanelRootView(
                active_mission_count=2,
                mission_titles=('Courier to Dromi', 'Data Delivery to Orna'),
                selected_objectives=('Deliver to Mawson Dock',),
            ),
            map_ui=MapUIRootView(
                is_system_map=False,
                selected_system_name='Dromi',
                route_jumps=3,
                route_destination='Dromi',
            ),
        )

        class EnrichFakeReader:
            def read_focus(self, context, *, gui_focus=None, should_abort=None):
                return UIFocusSnapshot(
                    screen_kind='station_service',
                    root_class='Outfitting3App',
                    screen_label='아웃피팅',
                    section_name='shop',
                    section_label='모듈 목록',
                    popup_label=None,
                    control_name=None,
                    control_class='ModuleItem',
                    texts=('2A Frame Shift Drive',),
                    description=None,
                    focused_index=0,
                    enabled=True,
                    toggled=None,
                    expanded=None,
                    gui_focus=5,
                    validated=True,
                    elapsed_ms=4,
                    request_count=8,
                ), time.monotonic_ns()

            def read_ui_root_snapshot(self, context, **kwargs):
                root_calls.append(kwargs)
                # Simulate real-world pre-publish UIRootSnapshot finishing ~30 ms AFTER read_focus()
                return ui_root_snap, time.monotonic_ns() + 30_000_000

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='ok')

        prov = UIProvider(
            Path(__file__).resolve().parent.parent,
            host_check=lambda c, h: HostContextProof(c, 'tok', True, True),
            _reader_factory=lambda _proj: EnrichFakeReader(),
        )
        prov.bind_input_gate(gate)
        prov.set_gui_focus(5)
        prov.start(ctx, owned_handle=owned, stop=stop)
        try:
            deadline = time.monotonic() + 1.5
            msgs = []
            while time.monotonic() < deadline and not msgs:
                msgs = prov.poll_messages(verified_only=True)
                if not msgs:
                    time.sleep(0.02)
            self.assertEqual(len(msgs), 1)
            self.assertIn('2A Frame Shift Drive', msgs[0].text)
            self.assertIn('Sidewinder', msgs[0].text)
            self.assertIn('3,000', msgs[0].text)
            self.assertIn('Jump Range +1.7 LY', msgs[0].text)
            self.assertTrue(root_calls)
            self.assertFalse(root_calls[0].get('include_powerplay', True))
        finally:
            stop.set()
            prov.stop()

        # 3. Verify ShipDashboard extended UIRootHub fallbacks (nav.route, cm.missions, quick:missions, sum.panel)
        engine = AccessibilityEngine(live=True, expected_build_id=BUILD_ID, expected_session_id='s-ext')
        dash = ShipDashboard(engine, ui_root_snapshot_getter=lambda: ui_root_snap)
        nav_items = {it.id: it.value_text for it in dash._build_category_items('navigation')}
        self.assertIn('Dromi', nav_items['nav.route'])
        self.assertIn('3', nav_items['nav.route'])
        cm_items = {it.id: it.value_text for it in dash._build_category_items('cargo_missions')}
        self.assertIn('Courier to Dromi', cm_items['cm.missions'])
        self.assertIn('Courier to Dromi', dash._quick_read('missions'))
        sum_items = {it.id: it.value_text for it in dash._build_category_items('summary')}
        self.assertIn('Sidewinder', sum_items['sum.panel'])

    def test_datastore_header_refreshes_after_reallocation_and_async_outfitting_header(self) -> None:
        import threading
        import time
        from elite_access.input_observation import InputEpochGate
        from elite_access.menu_acquisition import HostContextProof
        from elite_access.product_provider import ProductContext, ProviderStopProof
        from elite_access.ui import UIProvider
        from native.scaleform.models import UIFocusSnapshot
        from native.ui_root import OutfittingRootView, UIRootSnapshot

        # 1. DataStoreBridge.ensure_header() must pick up reallocated nodes_ptr and grown st_count on same process
        s, game = _build_synthetic_game_memory()
        ds_prof = KNOWN_DATASTORE_PROFILES_BY_BUILD[BUILD_ID]
        ds = DataStoreBridge()
        hdr1 = ds.ensure_header(s, game)
        self.assertIsNotNone(hdr1)
        assert hdr1 is not None
        old_nodes_ptr = hdr1.nodes_ptr
        old_st_count = hdr1.st_count

        # Simulate C++ DataStore reallocating its node table and interning a new symbol at st_count + 1
        new_cap = 256
        new_nodes_ptr = s.alloc(new_cap * 48)
        old_bytes = s._raw_read(old_nodes_ptr, hdr1.total_nodes_bytes)
        s.write(new_nodes_ptr, old_bytes)
        s.write(hdr1.real_ds + 0x18, struct.pack('<QQQ', new_cap, new_cap, new_nodes_ptr))
        s.write(hdr1.real_ds + 0x108 + 0x42, struct.pack('<H', old_st_count + 10))

        hdr2 = ds.ensure_header(s, game)
        self.assertIsNotNone(hdr2)
        assert hdr2 is not None
        self.assertEqual(hdr2.nodes_ptr, new_nodes_ptr)
        self.assertEqual(hdr2.capacity, new_cap)
        self.assertEqual(hdr2.st_count, old_st_count + 10)
        # Subsequent read_subtrees must succeed cleanly with zero owner mismatch
        res = ds.read_subtrees(s, game, [('/outfitting', 4, 512)])
        self.assertIsNotNone(res)
        assert res is not None
        self.assertIn('/outfitting', res[1])

        # 2. UIProvider emits deferred Outfitting header once when /outfitting arrives asynchronously after entry
        ctx = ProductContext(
            build_id=BUILD_ID,
            session_id='test-async-outf',
            generation=1,
            pid=46132,
            creation=134000000000000000,
            executable=r'C:\Game\EliteDangerous64.exe',
        )
        owned = object()
        stop = threading.Event()
        gate = InputEpochGate(ctx, owned)
        gate.bind()
        gate.foreground(True, neutral=True)
        outf_mounted = {'ready': False}

        class AsyncOutfittingReader:
            def read_focus(self, context, *, gui_focus=None, should_abort=None):
                return UIFocusSnapshot(
                    screen_kind='station_service',
                    root_class='Outfitting3App',
                    screen_label='장비 장착',
                    section_name=None,
                    section_label=None,
                    popup_label=None,
                    control_name=None,
                    control_class='itemRenderers::ItemSlotGroupButton',
                    texts=('Hardpoints',),
                    description=None,
                    focused_index=0,
                    enabled=True,
                    toggled=None,
                    expanded=None,
                    gui_focus=5,
                    validated=True,
                    elapsed_ms=5,
                    request_count=10,
                ), time.monotonic_ns()

            def read_ui_root_snapshot(self, context, **kwargs):
                if not outf_mounted['ready']:
                    return UIRootSnapshot(
                        status=None,
                        active_contexts=('gameState', 'PlayerData'),
                        game_state={'isOnline': True},
                        gate=ScaleformRootGate(),
                        outfitting=None,
                    ), time.monotonic_ns() + 20_000_000
                return UIRootSnapshot(
                    status=None,
                    active_contexts=('gameState', 'PlayerData', 'outfitting'),
                    game_state={'isOnline': True},
                    gate=ScaleformRootGate(),
                    outfitting=OutfittingRootView(
                        ship_name='Sidewinder',
                        credits_balance=619786,
                        insurance_cost=3368,
                        stored_modules_count=2,
                        max_stored_modules=600,
                        ship_is_hot=False,
                        invalid_slot_reason='',
                        groups=(),
                        items_by_category={},
                    ),
                ), time.monotonic_ns() + 20_000_000

            def close(self):
                return ProviderStopProof(no_attach_verified=True, recovery_required=False, detail='ok')

        prov = UIProvider(
            Path(__file__).resolve().parent.parent,
            host_check=lambda c, h: HostContextProof(c, 'tok', True, True),
            _reader_factory=lambda _proj: AsyncOutfittingReader(),
        )
        prov.bind_input_gate(gate)
        prov.set_gui_focus(5)
        prov.start(ctx, owned_handle=owned, stop=stop)
        try:
            # First message: Outfitting entry focus before /outfitting mounts
            deadline = time.monotonic() + 1.5
            msgs1 = []
            while time.monotonic() < deadline and not msgs1:
                msgs1 = prov.poll_messages(verified_only=True)
                if not msgs1:
                    time.sleep(0.02)
            self.assertEqual(len(msgs1), 1)
            self.assertIn('Hardpoints', msgs1[0].text)
            self.assertNotIn('3,368', msgs1[0].text)
            prov.message_started(msgs1[0])
            prov.message_finished(msgs1[0], {'outcome': 'completed'}, True)

            # Now /outfitting finishes async server load while cursor stays on Hardpoints
            outf_mounted['ready'] = True
            deadline = time.monotonic() + 1.5
            msgs2 = []
            while time.monotonic() < deadline and not msgs2:
                msgs2 = prov.poll_messages(verified_only=True)
                if not msgs2:
                    time.sleep(0.02)
            self.assertEqual(len(msgs2), 1)
            self.assertIn('Sidewinder', msgs2[0].text)
            self.assertIn('3,368', msgs2[0].text)
            prov.message_started(msgs2[0])
            prov.message_finished(msgs2[0], {'outcome': 'completed'}, True)

            # Must NOT repeat the header again on subsequent idle polls during the same visit
            time.sleep(0.35)
            self.assertEqual(prov.poll_messages(verified_only=True), [])
        finally:
            stop.set()
            prov.stop()

    def test_mission_board_entry_hydrate_and_lightweight_outfitting_read(self) -> None:
        from types import SimpleNamespace
        from elite_access.ui import UIProvider
        from native.ui_root import (
            MissionBoardRootView,
            UIRootSnapshot,
            enrich_focus_text_from_ui_root,
        )

        # 1. MissionBoardApp entry 'All, 0, /0' placeholder must trigger settle hold & carry summary on hydrate
        st_menu = SimpleNamespace(root_class='StationMenu2App', control_class='BoardSelectButton', texts=('Mission Board',))
        mb_zero = SimpleNamespace(
            root_class='MissionBoardApp',
            control_class='components.NewMissionBoard.components::MissionCategoryButton',
            section_name=None,
            texts=('All', '0', '/0'),
        )
        mb_ready = SimpleNamespace(
            root_class='MissionBoardApp',
            control_class='components.NewMissionBoard.components::MissionCategoryButton',
            section_name=None,
            texts=('All', '54', '/54'),
        )
        self.assertTrue(UIProvider._needs_mission_board_entry_hydrate(st_menu, mb_zero))
        self.assertFalse(UIProvider._needs_mission_board_entry_hydrate(st_menu, mb_ready))
        self.assertFalse(UIProvider._needs_mission_board_entry_hydrate(mb_ready, mb_zero))

        ui_root = UIRootSnapshot(
            status=None,
            active_contexts=('MissionBoard',),
            game_state={},
            gate=ScaleformRootGate(),
            mission_board=MissionBoardRootView(
                commander_name='SHELDON IM',
                credits_text='733,825 CR',
                missions_progress='0/20',
                cargo_capacity='6/6',
                jump_range_text='17.24/17.80Ly',
                status='DigestRecieved',
                depot_available=0,
                complete_available=0,
                categories=(),
            ),
        )
        hydrated_ko = enrich_focus_text_from_ui_root(mb_ready, ui_root, 'All, 54, /54', prev_obs=mb_zero, lang='ko')
        self.assertIn('진행 임무 0/20', hydrated_ko)
        self.assertIn('화물칸 6/6', hydrated_ko)

        # 2. Lightweight Outfitting read (include_outfitting_items=False) reads header & groups while skipping items
        s, game = _build_synthetic_game_memory()
        hub = UIRootHub()
        snap_lite = hub.read_snapshot(s, game, include_outfitting=True, include_outfitting_items=False)
        assert snap_lite.outfitting is not None
        self.assertEqual(snap_lite.outfitting.ship_name, 'Sidewinder')
        self.assertEqual(snap_lite.outfitting.insurance_cost, 3368)
        self.assertEqual(len(snap_lite.outfitting.groups), 1)
        self.assertEqual(snap_lite.outfitting.items_by_category, {})

        # 3. Recycled StringTable sym_id across dynamic context unmount/remount must never stay poisoned
        ds = DataStoreBridge()
        hdr = ds.ensure_header(s, game)
        assert hdr is not None
        first_res = ds.read_subtrees(s, game, [('/outfitting', 2, 64)])
        self.assertIsNotNone(first_res)
        assert first_res is not None
        self.assertIn('/outfitting', first_res[1])
        # Find the sym_id of 'outfitting' and simulate Frontier recycling that slot to 'streamedIcon' then back to 'outfitting'
        outf_sid = next(sid for sid, nm in ds._sym_cache.items() if nm == 'outfitting')
        slot_addr = hdr.st_base - outf_sid * hdr.st_stride
        orig_ptr = struct.unpack('<Q', s._raw_read(slot_addr, 8))[0]
        recycled_buf = s.alloc(0x80, align=16)
        s.write(recycled_buf + 6, b'streamedIcon\x00')
        s.write(slot_addr, struct.pack('<Q', recycled_buf))
        mid_res = ds.read_subtrees(s, game, [('/outfitting', 2, 64)])
        self.assertIsNotNone(mid_res)
        assert mid_res is not None
        self.assertIn('streamedIcon', mid_res[0])
        self.assertNotIn('/outfitting', mid_res[1])
        # Now Frontier remounts /outfitting reusing the exact same sym_id
        s.write(slot_addr, struct.pack('<Q', orig_ptr))
        final_res = ds.read_subtrees(s, game, [('/outfitting', 2, 64)])
        self.assertIsNotNone(final_res)
        assert final_res is not None
        self.assertIn('outfitting', final_res[0])
        self.assertIn('/outfitting', final_res[1])
        self.assertEqual(final_res[1]['/outfitting'].get('creditsBalance'), 619786)

        # 4. ProductWorker suppresses duplicate status:gui_focus for Starport Services (GuiFocus=5) when UIProvider is alive
        pr_src = (Path(__file__).resolve().parents[1] / 'src' / 'elite_access' / 'runtime' / 'poll_loop.py').read_text(encoding='utf-8')
        self.assertIn('ev_gui in (1, 2, 3, 4, 5)', pr_src)

    def test_outfitting_live_loadout_slot_schema_and_item_slot_enrichment_ko_en(self) -> None:
        from types import SimpleNamespace
        from native.ui_root import (
            OutfittingRootView,
            OutfittingSlotView,
            UIRootSnapshot,
            enrich_focus_text_from_ui_root,
        )

        # Build a synthetic Outfitting DataStore matching live /outfitting/loadout keyed by moduleSlotId
        # (no /outfitting/itemSlots subkey; items stored under /outfitting/items/{cat}/{itemId}).
        hub = UIRootHub()
        raw_outf = {
            'loadoutClass': 'Cobra Mk III',
            'creditsBalance': 88781,
            'insuranceCost': 28220,
            'storedModulesCount': 2,
            'maxStoredModules': 600,
            'loadout': {
                '3900': {
                    'moduleSlotId': 3900, 'index': 0, 'moduleSlotName': '$Slot01_Size4;',
                    'moduleSlotSize': 4, 'hasInstalled': True, 'enabled': True,
                    'itemCategoryId': 34, 'itemId': 31201, 'groupId': 8,
                },
                '4300': {
                    'moduleSlotId': 4300, 'index': 4, 'moduleSlotName': '$Slot05_Size2;',
                    'moduleSlotSize': 2, 'hasInstalled': False, 'enabled': True,
                    'itemCategoryId': -1, 'itemId': 4294967295, 'groupId': 8,
                },
                '4500': {
                    'moduleSlotId': 4500, 'index': 6, 'moduleSlotName': '$Slot07_Size1;',
                    'moduleSlotSize': 1, 'hasInstalled': True, 'enabled': False,
                    'itemCategoryId': 72, 'itemId': 36001, 'groupId': 8,
                },
                'subSlotsInvalidReason1': None,
            },
        }
        slot_lookup = {
            (34, 31201): {'longName': 'Cargo Rack (CAP: 8)', 'moduleSize': 3, 'moduleClass': 'E'},
            (72, 36001): {'longName': 'Supercruise Assist', 'moduleSize': 1, 'moduleClass': 'E'},
        }
        view = hub.build_outfitting_view(None, {}, raw_outf, slot_items_lookup=slot_lookup)
        self.assertEqual(view.items_by_category, {})
        self.assertEqual([s.slot_id for s in view.item_slots], ['3900', '4300', '4500'])
        s0, s4, s6 = view.item_slots
        self.assertFalse(s0.is_empty)
        self.assertEqual(s0.slot_size, 4)
        self.assertEqual(s0.module_display, '3E Cargo Rack (CAP: 8)')
        self.assertTrue(s4.is_empty)
        self.assertEqual(s4.module_name, '')
        self.assertEqual(s4.slot_size, 2)
        self.assertFalse(s6.is_empty)
        self.assertFalse(s6.enabled)
        self.assertEqual(s6.module_display, '1E Supercruise Assist')

        # Verify enrich_focus_text_from_ui_root replaces Occupied placeholder on disabled ItemSlot via slot_id.
        ui_root = UIRootSnapshot(
            status=None, active_contexts=('outfitting',), game_state={}, gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='Cobra Mk III', credits_balance=88781, insurance_cost=28220,
                stored_modules_count=2, max_stored_modules=600, ship_is_hot=False,
                invalid_slot_reason='', groups=(), items_by_category={},
                item_slots=(
                    OutfittingSlotView('4500', 'Slot 7', 'Supercruise Assist', module_size=1, module_class='E', is_empty=False, slot_size=1, enabled=False),
                    OutfittingSlotView('4300', 'Slot 5', '', module_size=0, module_class='', is_empty=True, slot_size=2, enabled=True),
                ),
            ),
        )
        prev_slot = SimpleNamespace(root_class='Outfitting3App', control_class='itemRenderers::ItemSlot', slot_id=4300)
        foc_disabled = SimpleNamespace(root_class='Outfitting3App', control_class='itemRenderers::ItemSlot', slot_id=4500)
        ko = enrich_focus_text_from_ui_root(foc_disabled, ui_root, 'Class 1, 점유됨, 장착 불가, 7번째', prev_obs=prev_slot, lang='ko')
        en = enrich_focus_text_from_ui_root(foc_disabled, ui_root, 'Class 1, Occupied, Incompatible, 7th', prev_obs=prev_slot, lang='en')
        self.assertEqual(ko, 'Class 1, 현재 1E Supercruise Assist, 장착 불가, 7번째')
        self.assertEqual(en, 'Class 1, Current 1E Supercruise Assist, Incompatible, 7th')

        # Truncated all-None loadout slot dicts must be skipped (never turned into fake is_empty=True entries).
        raw_outf_trunc = dict(raw_outf)
        raw_outf_trunc['loadout'] = dict(raw_outf['loadout'])
        raw_outf_trunc['loadout']['4999'] = {
            'moduleSlotId': None, 'moduleSlotName': None, 'hasInstalled': None,
            'moduleSlotSize': None, 'itemCategoryId': None, 'itemId': None,
        }
        view_trunc = hub.build_outfitting_view(None, {}, raw_outf_trunc, slot_items_lookup=slot_lookup)
        self.assertNotIn('4999', [s.slot_id for s in view_trunc.item_slots])

        # Stale/empty OutfittingSlotView must NEVER overwrite Scaleform's verified Occupied/점유됨 placeholder with Empty/비어 있음.
        foc_stale = SimpleNamespace(root_class='Outfitting3App', control_class='itemRenderers::ItemSlot', slot_id=4300)
        ko_stale = enrich_focus_text_from_ui_root(foc_stale, ui_root, 'Class 2, 점유됨, 장착 불가, 5번째', prev_obs=prev_slot, lang='ko')
        en_stale = enrich_focus_text_from_ui_root(foc_stale, ui_root, 'Class 2, Occupied, Incompatible, 5th', prev_obs=prev_slot, lang='en')
        self.assertEqual(ko_stale, 'Class 2, 점유됨, 장착 불가, 5번째')
        self.assertEqual(en_stale, 'Class 2, Occupied, Incompatible, 5th')

        # Non-ItemSlot controls whose class name contains 'itemslot' (e.g. ItemSlotGroupButton) must not be rewritten.
        foc_grp = SimpleNamespace(root_class='Outfitting3App', control_class='itemRenderers::ItemSlotGroupButton', slot_id=4500)
        en_grp = enrich_focus_text_from_ui_root(foc_grp, ui_root, 'Optional Internal, Occupied', prev_obs=prev_slot, lang='en')
        self.assertEqual(en_grp, 'Optional Internal, Occupied')

    def test_lightweight_outfitting_large_ship_loadout_and_nested_item_stats_survive_budget(self) -> None:
        from unittest.mock import patch

        # Build a 36-slot loadout (>256 loadout properties AND >32 distinct items) where each
        # /outfitting/items/{cat}/{id} leaf also has a 36-property nested 'stats' child container
        # inserted last (visited first in reverse-linked DFS). Depth-1 item reads and 1024 loadout
        # budget must keep all 36 slots and every installed module display name intact in one capture.
        loadout_big: dict[str, dict[str, object]] = {}
        items_big: dict[str, dict[str, dict[str, object]]] = {'34': {}}
        for idx in range(36):
            sid = 5000 + idx
            iid = 9000 + idx
            loadout_big[str(sid)] = {
                'moduleSlotId': sid,
                'index': idx,
                'moduleSlotName': f'Slot {idx + 1}',
                'moduleSlotSize': 2,
                'hasInstalled': True,
                'enabled': (idx < 34),
                'itemCategoryId': 34,
                'itemId': iid,
                'groupId': 8,
            }
            items_big['34'][str(iid)] = {
                'longName': f'Module {idx + 1}',
                'moduleSize': 2,
                'moduleClass': 'E',
                'isModified': False,
                'isHot': False,
                'stats': {f'stat_{k}': k for k in range(36)},
            }

        s, game = _build_synthetic_game_memory(
            loadout_override=loadout_big,
            items_override=items_big,
            nodes_cap=2400,
        )
        hub = UIRootHub()
        capture_calls = 0
        orig_capture = hub.datastore._capture_node_table

        def _counting_capture(session, hdr):
            nonlocal capture_calls
            capture_calls += 1
            return orig_capture(session, hdr)

        with patch.object(hub.datastore, '_capture_node_table', side_effect=_counting_capture):
            snap = hub.read_snapshot(s, game, include_outfitting=True, include_outfitting_items=False)
        self.assertIsNotNone(snap.outfitting)
        assert snap.outfitting is not None
        self.assertEqual(capture_calls, 1)
        self.assertEqual(snap.outfitting.items_by_category, {})
        self.assertEqual(len(snap.outfitting.item_slots), 36)
        by_sid = {sl.slot_id: sl for sl in snap.outfitting.item_slots}
        self.assertFalse(by_sid['5035'].is_empty)
        self.assertEqual(by_sid['5035'].module_display, '2E Module 36')
        self.assertFalse(by_sid['5000'].is_empty)
        self.assertEqual(by_sid['5000'].module_display, '2E Module 1')

    def test_lightweight_outfitting_single_node_table_capture_and_packet_anchor_propagation(self) -> None:
        from unittest.mock import patch
        from native.menu_watch_probe import PacketAnchorChanged

        # 1. Lightweight Outfitting read (include_outfitting_items=False) must capture the 768KB
        # DataStore node table ONCE even when /outfitting/loadout resolves leaves from /outfitting/items.
        s, game = _build_synthetic_game_memory()
        hub = UIRootHub()
        capture_calls = 0
        orig_capture = hub.datastore._capture_node_table

        def _counting_capture(session, hdr):
            nonlocal capture_calls
            capture_calls += 1
            return orig_capture(session, hdr)

        with patch.object(hub.datastore, '_capture_node_table', side_effect=_counting_capture):
            snap = hub.read_snapshot(s, game, include_outfitting=True, include_outfitting_items=False)
        self.assertIsNotNone(snap.outfitting)
        self.assertEqual(capture_calls, 1)

        # 2. When a live collector fast-packet is invalidated (packet_id -> None + PacketAnchorChanged),
        # StatusBridge and DataStoreBridge must propagate PacketAnchorChanged instead of swallowing it
        # and crashing later with ValueError('module_packet_read_invalid').
        class _InvalidatingSession:
            build_id = BUILD_ID
            module_base = MODULE_BASE
            supports_read_batch = True
            max_read_batch_items = 64
            effective_max_read_size = 65536
            effective_max_batch_bytes = 262144

            def __init__(self, backing: FakeMemorySession) -> None:
                self._backing = backing
                self.packet_id: int | None = 7
                self._fail_next_read = True

            def module_batch(self, requests):
                if self.packet_id is None:
                    raise ValueError('module_packet_read_invalid')
                return self._backing.module_batch(requests)

            def read(self, *args):
                if self._fail_next_read:
                    self._fail_next_read = False
                    self.packet_id = None
                    raise PacketAnchorChanged(7, 'owner_anchor_mismatch')
                return self._backing.read(*args)

            def read_batch(self, requests):
                return tuple(self.read(*r) for r in requests)

        st_bridge = NativeStatusBridge()
        # First warm the cache on the valid backing session, then simulate fast-packet invalidation.
        self.assertIsNotNone(st_bridge.read_snapshot(s, game))
        inv_s1 = _InvalidatingSession(s)
        with self.assertRaises(PacketAnchorChanged):
            st_bridge.read_snapshot(inv_s1, game)

        ds_bridge = DataStoreBridge()
        self.assertIsNotNone(ds_bridge.ensure_header(s, game))
        inv_s2 = _InvalidatingSession(s)
        with self.assertRaises(PacketAnchorChanged):
            ds_bridge.ensure_header(inv_s2, game)

    def test_gui_focus_dual_writer_race_status_reader_fast_path_and_ui_root_lifecycle(self) -> None:
        from datetime import datetime, timezone
        import tempfile
        import time
        from types import SimpleNamespace
        from elite_access.official_data import StatusReader
        from elite_access.ui import UIProvider
        from native.ui_root import MissionBoardRootView, UIRootSnapshot, ScaleformRootGate

        # 1. set_gui_focus() must NOT overwrite fresh native StatusManager _gui_focus or drop _pending
        prov = UIProvider(Path('.'), host_check=lambda c, h: None)
        prov._last_native_status = SimpleNamespace(gui_focus=5)
        prov._last_native_status_ns = time.monotonic_ns()
        prov._gui_focus = 5
        prov._gui_focus_epoch = 10
        prov._outfitting_header_announced = True
        sentinel_msg = SimpleNamespace(text='Station Services', key='ui_focus:1')
        prov._pending = sentinel_msg
        # Stale Status.json still reports gui_focus=None
        prov.set_gui_focus(None, paused_for_dashboard=False)
        self.assertEqual(prov._gui_focus, 5)
        self.assertEqual(prov._gui_focus_epoch, 10)
        self.assertTrue(prov._outfitting_header_announced)
        self.assertIs(prov._pending, sentinel_msg)
        # Dashboard pause still takes effect even while native status is fresh
        prov.set_gui_focus(None, paused_for_dashboard=True)
        self.assertTrue(prov._paused_for_dashboard)

        # 2. _ui_root_usable_locked allows 30s reuse on the same screen class (static repeat_messages)
        now_ns = time.monotonic_ns()
        prov._last_ui_root_snapshot = UIRootSnapshot(
            status=None, active_contexts=('MissionBoard',), game_state={}, gate=ScaleformRootGate(),
            mission_board=MissionBoardRootView(
                commander_name='', credits_text='', missions_progress='', cargo_capacity='',
                jump_range_text='', status='', depot_available=0, complete_available=0, categories=(),
            ),
        )
        prov._last_ui_root_ns = now_ns - 12_000_000_000  # 12s old
        prov._last_ui_root_class = 'MissionBoardApp'
        self.assertTrue(prov._ui_root_usable_locked('MissionBoardApp', now_ns))
        self.assertFalse(prov._ui_root_usable_locked('Outfitting3App', now_ns))

        # 3. MissionBoardApp triggers refresh when cur_txts is hydrated while cached mission_board is empty
        mb_snap = SimpleNamespace(
            root_class='MissionBoardApp',
            control_class='MissionCategoryButton',
            section_name='',
            control_name='',
            texts=('Transport', '5', '/10'),
        )
        self.assertTrue(
            prov._needs_intra_screen_ui_root_refresh(
                'MissionBoardApp', mb_snap, None, prov._last_ui_root_snapshot, elapsed_since_poll=0.5,
            )
        )

        # 4. _publish_async_ui_root_header defers while _current_message is still speaking
        prov._paused_for_dashboard = False
        prov._pending = None
        prov._current_message = sentinel_msg
        prov._context = SimpleNamespace(build_id=BUILD_ID, session_id='s', generation=1)
        self.assertFalse(prov._publish_async_ui_root_header(mb_snap, now_ns, None, 'Sidewinder'))

        # 5. StatusReader native fast path: observed_ns=0 uses _monotonic_ns(), guards None floats,
        # clamps non-increasing timestamps, and falls back to disk if native raises.
        with tempfile.TemporaryDirectory() as tmpdir:
            status_path = Path(tmpdir) / 'Status.json'
            status_path.write_text(
                '{"timestamp":"2026-12-07T00:00:01Z","event":"Status","Flags":1,"GuiFocus":0}\n',
                encoding='utf-8',
            )
            now_dt = datetime(2026, 12, 7, 0, 0, 2, tzinfo=timezone.utc)
            reader = StatusReader(status_path, skip_existing=False, clock=lambda: now_dt)
            payloads = [
                ({'event': 'Status', 'Flags': 1, 'Fuel': {'FuelMain': None, 'FuelReservoir': None}, 'Cargo': None}, 0),
                ({'event': 'Status', 'Flags': 2, 'Fuel': {'FuelMain': 8.0, 'FuelReservoir': 0.5}, 'Cargo': 0.0}, 100),
            ]
            idx = [0]

            def _prov():
                i = idx[0]
                if i < len(payloads):
                    idx[0] += 1
                    return payloads[i]
                return ({'event': 'Status', 'Flags': 3, 'Cargo': float('nan')}, 200)

            reader.set_native_status_provider(_prov)
            s1 = reader.poll_samples()
            self.assertEqual(len(s1), 1)
            s2 = reader.poll_samples()
            self.assertEqual(len(s2), 1)
            # Clamped strictly above s1's monotonic ns despite observed_ns=100 < s1.completed_ns
            self.assertGreater(s2[0].origin.read_completed_monotonic_ns, s1[0].origin.read_completed_monotonic_ns)
            # NaN native payload fails allow_nan=False and cleanly falls back to disk without raising
            s3 = reader.poll_samples()
            self.assertIsInstance(s3, list)

    def test_bridge_bounds_dashboard_fallbacks_and_ui_root_i18n_hardening(self) -> None:
        from types import SimpleNamespace
        from elite_access.accessibility import AccessibilityEngine
        from elite_access.dashboard import ShipDashboard
        from elite_access.i18n import use_language
        from native.localisation_bridge import _format_number
        from native.status_bridge import LiveStatusSnapshot
        from native.ui_root import (
            CompleteMissionView,
            ExternalPanelRootView,
            MapUIRootView,
            MissionBoardRootView,
            MissionDetailView,
            OutfittingItemView,
            OutfittingRootView,
            RolePanelRootView,
            ScaleformRootGate,
            UIRootSnapshot,
            enrich_focus_text_from_ui_root,
            format_outfitting_item,
        )

        # 1. Localisation _format_number guards NaN/Inf and clamps extreme decimalPlaces
        self.assertEqual(_format_number('nan', decimals=2), 'nan')
        self.assertEqual(_format_number('inf', decimals=2), 'inf')
        self.assertEqual(_format_number('1.5', decimals=999), '1.500000')

        # 2. Localisation lookup_key checks identity before cache & fails closed on unknown build
        s, game = _build_synthetic_game_memory()
        loc = NativeLocalisationBridge()
        self.assertEqual(loc.lookup_key(s, game, 'Outfitting2_Optional_Internal'), 'Optional Internal')
        bad_game = dict(game, build_id='0' * 64)
        bad_sess = SimpleNamespace(build_id='0' * 64, module_base=MODULE_BASE)
        self.assertIsNone(loc.lookup_key(bad_sess, bad_game, 'Outfitting2_Optional_Internal'))

        # 3. LiveStatusSnapshot with legal_state=None omits LegalState from dict
        live_st = LiveStatusSnapshot(
            flags=0, flags2=0, fire_group=0, pips=(4, 4, 4), gui_focus=0,
            balance=100, fuel_main=1.0, fuel_reservoir=0.5, cargo=0.0,
            latitude=None, longitude=None, heading=0, altitude=0,
            planet_radius=0.0, legal_state=None, disk_throttle_elapsed_s=0.0,
            dirty=False, status_mgr_addr=0x1000,
        )
        self.assertNotIn('LegalState', live_st.to_status_dict())

        # 4. OutfittingItem formatting: KO fallback, singular EN slot, no 0-slot text, no dup 2A prefix
        item_unnamed = OutfittingItemView(
            item_id=42, category_id=1, group_id=1, name='', module_size=0, module_class='',
            base_price=0, mass=None, available_slot_count=1, empty_slot_count=0,
            is_equipped=False, is_stored=False, is_hot=False, is_modified=False,
            purchase_disallowed_reason='', compatible=True,
        )
        self.assertIn('모듈 42', format_outfitting_item(item_unnamed, lang='ko'))
        self.assertIn('1 compatible slot', format_outfitting_item(item_unnamed, lang='en'))
        self.assertNotIn('slots', format_outfitting_item(item_unnamed, lang='en'))

        item_prefixed = OutfittingItemView(
            item_id=99, category_id=1, group_id=1, name='2A Frame Shift Drive', module_size=2, module_class='A',
            base_price=160000, mass=2.5, available_slot_count=0, empty_slot_count=0,
            is_equipped=True, is_stored=False, is_hot=False, is_modified=False,
            purchase_disallowed_reason='', compatible=True,
        )
        en_pref = format_outfitting_item(item_prefixed, lang='en')
        self.assertTrue(en_pref.startswith('2A Frame Shift Drive'))
        self.assertNotIn('2A 2A', en_pref)
        self.assertNotIn('0 compatible', en_pref)

        # 5. Render-vs-State Boundary (#137): MissionBoard reward/complete buttons keep Scaleform
        # rendered text cleanly without appending DataStore reward/detail sentence templates.
        mb_root = MissionBoardRootView(
            commander_name='CMDR', credits_text='1000', missions_progress='1/20',
            cargo_capacity='0/4', jump_range_text='10 LY', status='',
            depot_available=0, complete_available=1, categories=(),
            selected_detail=MissionDetailView(title='Other Mission', objectives=('$Mission_DeliverGoods:#CommodityName=Polymers;',)),
            complete_mission=CompleteMissionView(title='Courier Mission', reward_summary=('$MISSIONUTIL_MONEYIFY:#value=28720;',)),
        )
        ui_root_mb = UIRootSnapshot(
            status=None, active_contexts=('MissionBoard',), game_state={}, gate=ScaleformRootGate(),
            mission_board=mb_root,
        )
        foc_ko = SimpleNamespace(root_class='MissionBoardApp', control_class='MissionRewardButton', section_name='missionRewardPanel')
        ko_same = enrich_focus_text_from_ui_root(foc_ko, ui_root_mb, '28,720 Cr, 1번째', prev_obs=foc_ko, lang='ko')
        self.assertEqual(ko_same, '28,720 Cr, 1번째')
        ko_enter = enrich_focus_text_from_ui_root(foc_ko, ui_root_mb, '28,720 Cr, 1번째', prev_obs=None, lang='ko')
        self.assertIn('완료 가능 1건', ko_enter)
        self.assertNotIn('Mission_DeliverGoods', ko_enter)
        self.assertNotIn('MISSIONUTIL_MONEYIFY', ko_enter)

        # 6. build_station_menu_view handles enabled=None & build_map_ui_view keeps SelectedBody.bodyName
        hub = UIRootHub()
        sm_v = hub.build_station_menu_view(s, game, {
            'Navigation': {'a': {'label': 'Market', 'enabled': None, 'selectable': True}},
        })
        self.assertEqual(sm_v.services_available, ('Market',))
        map_v = hub.build_map_ui_view(s, game, {
            'SelectedSystemDetails': {'systemName': 'Sol'},
            'SelectedBody': {'bodyName': 'Earth'},
        })
        self.assertEqual(map_v.selected_system_name, 'Sol')
        self.assertEqual(map_v.selected_body_name, 'Earth')

        # 7. ShipDashboard: gf_val==0 suppresses stale panel; gf_val==2 shows external_panel;
        # Korean shield says '보호막'; explicit empty NavRoute does not fall back; empty missions
        # does not show station mission_board offers.
        ui_root_dash = UIRootSnapshot(
            status=None,
            active_contexts=('outfitting', 'CockpitExternal', 'SystemMap', 'MissionBoard', 'RolePanelDataStore'),
            game_state={},
            gate=ScaleformRootGate(),
            outfitting=OutfittingRootView(
                ship_name='Sidewinder', credits_balance=1000, insurance_cost=50,
                stored_modules_count=0, max_stored_modules=600, ship_is_hot=False,
                invalid_slot_reason='', groups=(), items_by_category={},
            ),
            external_panel=ExternalPanelRootView(
                active_mission_count=0, mission_titles=(), selected_mission_title='Courier',
                selected_objectives=(), selected_rewards=(), selected_depot_text='',
                voucher_summary='10,000 CR', conflict_summary='', motherlode_detonation_s=None,
            ),
            map_ui=MapUIRootView(
                is_system_map=True, selected_system_name='Dromi', selected_body_name='Dromi 1',
                route_jumps=2, route_destination='Matet', political_summary='',
                astronomical_summary='', market_count=0, stored_ships_count=0,
                missions_count=0, powerplay_summary='',
            ),
            mission_board=mb_root,
            role_panel=RolePanelRootView(
                ship_model='Sidewinder', ship_manufacturer='Faulcon', ship_name='Sidewinder',
                hull_pct=95, shield_pct=88, shield_status=1,
                commander_name='CMDR', suit_name='', loadout_name='',
                crew_count=0, has_fighter=False, has_srv=False, gunner_status='', multicrew=False,
            ),
        )
        from datetime import datetime, timezone
        from elite_access.accessibility import Observation
        now_dt = datetime(2026, 12, 7, 0, 0, 10, tzinfo=timezone.utc)
        engine = AccessibilityEngine(now=lambda: now_dt)
        engine.update_companion_snapshot('NavRoute', {'event': 'NavRoute', 'timestamp': now_dt.isoformat(), 'Route': []})
        engine.consume(Observation('b', 's', 1, now_dt.isoformat(), 'status', 'Status', {
            'event': 'Status', 'timestamp': now_dt.isoformat(), 'Flags': 0, 'GuiFocus': 0,
        }))
        dash = ShipDashboard(engine, ui_root_snapshot_getter=lambda: ui_root_dash)
        with use_language('ko'):
            sum0 = {it.id: it.value_text for it in dash._build_category_items('summary')}
            self.assertNotIn('Sidewinder', sum0['sum.panel'])
            self.assertIn('보호막 88%', sum0['sum.ship'])
            self.assertNotIn('실드', sum0['sum.ship'])
            nav0 = {it.id: it.value_text for it in dash._build_category_items('navigation')}
            self.assertEqual(nav0['nav.route'], '설정된 항로 없음')
            cm0 = {it.id: it.value_text for it in dash._build_category_items('cargo_missions')}
            self.assertEqual(cm0['cm.missions'], '진행 중인 임무 기록 없음')
        # gf_val=2 -> external_panel, gf_val=8 -> Orrery map_ui
        engine.consume(Observation('b', 's', 2, now_dt.isoformat(), 'status', 'Status', {
            'event': 'Status', 'timestamp': now_dt.isoformat(), 'Flags': 0, 'GuiFocus': 2,
        }))
        sum2 = {it.id: it.value_text for it in dash._build_category_items('summary')}
        self.assertIn('10,000 CR', sum2['sum.panel'])
        engine.consume(Observation('b', 's', 3, now_dt.isoformat(), 'status', 'Status', {
            'event': 'Status', 'timestamp': now_dt.isoformat(), 'Flags': 0, 'GuiFocus': 8,
        }))
        sum8 = {it.id: it.value_text for it in dash._build_category_items('summary')}
        self.assertIn('Dromi', sum8['sum.panel'])

    def test_ui_root_package_composition_and_legacy_file_removed(self) -> None:
        import importlib.util
        from native.ui_root import (
            CobraPoolRegistry,
            OutfittingViewBuilderMixin,
            UIRootHub,
            UIRootViewBuildersMixin,
            enrich_focus_text_from_ui_root,
            format_ui_root_context_summary,
        )
        self.assertIsNone(importlib.util.find_spec('native.ui_root_hub'))
        self.assertTrue(issubclass(UIRootHub, UIRootViewBuildersMixin))
        self.assertTrue(issubclass(UIRootHub, OutfittingViewBuilderMixin))
        self.assertTrue(callable(getattr(CobraPoolRegistry, 'resolve_active_components', None)))
        self.assertTrue(callable(format_ui_root_context_summary))
        self.assertTrue(callable(enrich_focus_text_from_ui_root))

    def test_unresolved_frontier_tokens_stripped_in_ui_root_hub_and_formatters_ko_en(self) -> None:
        from native.ui_root import (
            RolePanelRootView,
            StationMenuRootView,
            UIRootHub,
            format_role_panel_summary,
            format_station_menu_summary,
        )
        from native.ui_root.views import _clean_ui_text

        # 1. Direct _clean_ui_text strips unresolved $...; tokens without eating currency amounts
        self.assertEqual(_clean_ui_text('$flightsuit_name;'), '')
        self.assertEqual(_clean_ui_text('$sidewinder_name;'), '')
        self.assertEqual(_clean_ui_text('$STATION_controlling_faction;'), '')
        self.assertEqual(_clean_ui_text('Coelho Station, $STATION_status_normal;'), 'Coelho Station')
        self.assertEqual(_clean_ui_text('Reward $500 CR'), 'Reward $500 CR')

        # 2. UIRootHub.translate fail-closes when NativeLocalisationBridge misses OVL key
        class _MissLoc:
            def resolve_text(self, _s, _g, raw):
                return raw

        hub = UIRootHub(localisation=_MissLoc())
        self.assertEqual(hub.translate(None, {}, '$flightsuit_name;'), '')
        self.assertEqual(hub.translate(None, {}, 'Coelho Station, $STATION_status_normal;'), 'Coelho Station')

        # 3. Direct formatter calls never leak raw $...; tokens or orphan prefixes in KO or EN (#106)
        rp = RolePanelRootView(
            ship_model='$sidewinder_name;',
            ship_manufacturer='Faulcon DeLacy',
            ship_name='STARGAZER',
            hull_pct=89,
            shield_pct=100,
            shield_status=1,
            commander_name='TestCmdr',
            suit_name='$flightsuit_name;',
            loadout_name='',
            crew_count=1,
            has_fighter=False,
            has_srv=True,
            gunner_status='',
            multicrew=False,
        )
        sm = StationMenuRootView(
            station_name='Coelho Station',
            faction_name='$STATION_controlling_faction;',
            status_text='$STATION_status_normal;',
        )
        for lang, expected_rp, forbidden_prefix in (
            ('ko', '선체 89%, 실드 100%, 승무원 1명, SRV 탑재', '슈트'),
            ('en', 'Hull 89%, Shield 100%, Crew 1, SRV equipped', 'Suit'),
        ):
            rp_out = format_role_panel_summary(rp, lang=lang)
            sm_out = format_station_menu_summary(sm, lang=lang)
            self.assertEqual(rp_out, expected_rp)
            self.assertNotIn('$', rp_out)
            self.assertNotIn(forbidden_prefix, rp_out)
            self.assertEqual(sm_out, 'Coelho Station')
            self.assertNotIn('$', sm_out)

    def test_localisation_batch_lookup_prefetch_memo_and_error_contracts(self) -> None:
        from types import SimpleNamespace
        from native.menu_watch_probe import PacketAnchorChanged

        class _CountingSession(FakeMemorySession):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.packet_id: int | None = 1
                self.read_calls = 0
                self.batch_calls = 0
                self.batch_sizes: list[int] = []
                self.batch_byte_totals: list[int] = []
                self.batch_line_lens: list[int] = []
                self.fail_once_batch_exc: Exception | None = None
                self.fail_once_invalidate = False
                self.fail_addr: int | None = None
                self.connection_failed = False

            def read(self, address: int, size: int, owner_slot: int, expected_owner: int, span: int) -> bytes:
                self.read_calls += 1
                if self.fail_addr is not None and address == self.fail_addr:
                    raise ValueError('unmapped_single_item')
                return super().read(address, size, owner_slot, expected_owner, span)

            def read_batch(self, requests):
                self.batch_calls += 1
                self.batch_sizes.append(len(requests))
                self.batch_byte_totals.append(sum(r[1] for r in requests))
                line = 'read_batch ' + ' '.join(f'{r[0]:#x}:{r[1]}:{r[2]:#x}:{r[3]:#x}:{r[4]:#x}' for r in requests)
                self.batch_line_lens.append(len(line))
                if self.fail_once_batch_exc is not None:
                    exc = self.fail_once_batch_exc
                    self.fail_once_batch_exc = None
                    if self.fail_once_invalidate:
                        self.packet_id = None
                    raise exc
                # Count batch as 1 IPC instead of N individual read() calls.
                out = []
                for req in requests:
                    if self.fail_addr is not None and req[0] == self.fail_addr:
                        raise ValueError('unmapped_batch_item')
                    out.append(super().read(*req))
                return tuple(out)

        def _make_ovl_session(entries: dict[str, str]):
            s = _CountingSession()
            loc_prof = KNOWN_LOCALISATION_PROFILES_BY_BUILD[BUILD_ID]
            col_vt_rva = 0x510C728
            ovl_vt_rva = 0x510C800
            s.write(MODULE_BASE + col_vt_rva, struct.pack('<QQ', MODULE_BASE + 0x1000, MODULE_BASE + loc_prof.collection_slot1_rva))
            s.write(MODULE_BASE + ovl_vt_rva, struct.pack('<QQ', MODULE_BASE + 0x1000, MODULE_BASE + loc_prof.ovl_slot1_rva))
            lm_ptr = s.alloc(0x100)
            col_ptr = s.alloc(0x300)
            ovl_ptr = s.alloc(0x300)
            col_arr = s.alloc(0x100)
            s.write(MODULE_BASE + loc_prof.manager_ptr_rva, struct.pack('<Q', lm_ptr))
            s.write(lm_ptr + loc_prof.root_table_offset, struct.pack('<Q', col_ptr))
            s.write(col_ptr + 0x00, struct.pack('<Q', MODULE_BASE + col_vt_rva))
            s.write(col_ptr + 0x88, struct.pack('<I', 1))
            s.write(col_ptr + 0x90, struct.pack('<Q', col_arr))
            s.write(col_arr + 0x00, struct.pack('<Q', ovl_ptr))
            sorted_items = sorted(((djb2_lower(k), k, v) for k, v in entries.items()), key=lambda x: x[0])
            n_loc = len(sorted_items)
            idx_ptr = s.alloc((n_loc + 1) * 12)
            entries_ptr = s.alloc((n_loc + 1) * 40)
            buckets_ptr = s.alloc(24)
            th_ptr = s.alloc(4)
            s.write(th_ptr, struct.pack('<I', djb2_lower('txt')))
            s.write(buckets_ptr, struct.pack('<QQII', 0, 0, 1, n_loc))
            sbuf_by_key: dict[str, int] = {}
            for i, (h, k, val) in enumerate(sorted_items):
                eidx = 1 + i
                s.write(idx_ptr + eidx * 12, struct.pack('<3I', 0, h, 0x10001))
                enc = val.encode('utf-8')
                sbuf = s.alloc(max(0x200, 16 + len(enc) + 1), align=16)
                s.write(sbuf, struct.pack('<I', len(enc)) + enc + b'\x00')
                s.write(entries_ptr + eidx * 40, struct.pack('<5Q', 0, sbuf, 0, 0, 0))
                sbuf_by_key[k] = sbuf
            s.write(ovl_ptr + 0x00, struct.pack('<Q', MODULE_BASE + ovl_vt_rva))
            s.write(ovl_ptr + 0x18, struct.pack('<I', 4))
            s.write(ovl_ptr + 0xE0, struct.pack('<I', 1))
            s.write(ovl_ptr + 0xE8, struct.pack('<I', n_loc + 1))
            s.write(ovl_ptr + 0x138, struct.pack('<Q', entries_ptr))
            s.write(ovl_ptr + 0x1C0, struct.pack('<Q', idx_ptr))
            s.write(ovl_ptr + 0x218, struct.pack('<Q', buckets_ptr))
            s.write(ovl_ptr + 0x2B8, struct.pack('<Q', th_ptr))
            game = {'pid': 1001, 'creation': '134000000000000001', 'build_id': BUILD_ID}
            return s, game, sbuf_by_key, ovl_ptr

        long_desc = 'A' * 310 + 'END'
        long_desc_2 = 'B' * 320 + 'FIN'
        strings = {
            'k1': 'Alpha',
            'k2': 'Beta',
            'k3': '$k3_inner;',
            'k3_inner': 'Gamma Nested',
            'k4': long_desc,
            'k5': long_desc_2,
            'k6': 'Delta $#who;',
            'k6_who': 'Commander',
            'k_empty': '',
            'PRICE': '$#value:currency:decimalPlaces=0;',
            'Unclosed_Should_Skip': 'NEVER_LOAD',
        }
        for n in range(10):
            strings[f'extra_{n}'] = f'Extra {n}'

        # 1. Batch prefetch uses far fewer IPCs than serial and matches resolve_text identically
        s_batch, game, _, _ = _make_ovl_session(strings)
        s_serial, _, _, _ = _make_ovl_session(strings)
        loc_batch = NativeLocalisationBridge()
        loc_serial = NativeLocalisationBridge()
        self.assertIsNotNone(loc_batch.ensure_loaded(s_batch, game))
        self.assertIsNotNone(loc_serial.ensure_loaded(s_serial, game))
        s_batch.read_calls = s_batch.batch_calls = 0
        s_serial.read_calls = s_serial.batch_calls = 0

        sample_texts = [
            '$k1; $K1; $k2; $k3; $k4; $k5; $k_empty; $missing_key;',
            '$k6:#who=$k6_who;; $$PRICE:#value=4200;:#unused=1;',
            'plain text with $500 CR and $#bare_placeholder;',
            '$Unclosed_Should_Skip:#part=truncated',
            ' '.join(f'$extra_{n};' for n in range(10)),
        ]
        loc_batch.prefetch_texts(s_batch, game, sample_texts)
        prefetch_ipc = s_batch.read_calls + s_batch.batch_calls
        # 2 batches (sptr + probe) + 1 overflow batch (k4+k5) + 1 nested key (k3_inner) = 5 IPCs total vs ~40+ serial
        self.assertGreaterEqual(s_batch.batch_calls, 3)
        self.assertEqual(s_batch.read_calls, 2)  # k3_inner single-item sptr + probe in wave 2
        self.assertEqual(prefetch_ipc, 5)

        for txt in sample_texts:
            expected = loc_serial.resolve_text(s_serial, game, txt)
            actual = loc_batch.resolve_text(s_batch, game, txt)
            self.assertEqual(actual, expected)
        # All subsequent resolve_text calls after prefetch perform zero extra reads
        self.assertEqual(s_batch.read_calls + s_batch.batch_calls, prefetch_ipc)
        self.assertGreater(s_serial.read_calls, prefetch_ipc * 6)

        # 2. Unclosed truncated token and # placeholder are skipped (never cached)
        self.assertNotIn('unclosed_should_skip', loc_batch._text_cache)
        self.assertNotIn('#bare_placeholder', loc_batch._text_cache)
        self.assertIn('missing_key', loc_batch._text_cache)
        self.assertIsNone(loc_batch._text_cache['missing_key'])
        self.assertEqual(loc_batch._text_cache['k_empty'], '')

        # 3. lookup_keys checks ensure_loaded before _text_cache (identity/build change invalidates)
        cached_res = loc_batch.lookup_keys(s_batch, game, ['  K1  ', 'k2'])
        self.assertEqual(cached_res, {'k1': 'Alpha', 'k2': 'Beta'})
        bad_game = dict(game, build_id='0' * 64)
        bad_sess = SimpleNamespace(build_id='0' * 64, module_base=MODULE_BASE, supports_read_batch=True)
        self.assertEqual(loc_batch.lookup_keys(bad_sess, bad_game, ['k1']), {})
        self.assertEqual(loc_batch._text_cache, {})

        # 4. Chunking honors max_read_batch_items, effective_max_batch_bytes, and max_read_batch_line_chars
        s_chunk, game_c, _, _ = _make_ovl_session(strings)
        s_chunk.max_read_batch_items = 3
        s_chunk.effective_max_batch_bytes = 512
        s_chunk.max_read_batch_line_chars = 160
        loc_chunk = NativeLocalisationBridge()
        self.assertIsNotNone(loc_chunk.ensure_loaded(s_chunk, game_c))
        s_chunk.batch_sizes.clear()
        s_chunk.batch_byte_totals.clear()
        s_chunk.batch_line_lens.clear()
        res_c = loc_chunk.lookup_keys(s_chunk, game_c, [f'extra_{n}' for n in range(10)])
        self.assertEqual(len(res_c), 10)
        self.assertTrue(all(sz <= 3 for sz in s_chunk.batch_sizes))
        self.assertTrue(all(bt <= 512 for bt in s_chunk.batch_byte_totals))
        self.assertTrue(all(ll <= 160 for ll in s_chunk.batch_line_lens))

        # 5. supports_read_batch=False falls back cleanly to lookup_key
        s_nobatch, game_nb, _, _ = _make_ovl_session(strings)
        s_nobatch.supports_read_batch = False
        loc_nb = NativeLocalisationBridge()
        res_nb = loc_nb.lookup_keys(s_nobatch, game_nb, ['k1', 'k2', 'k4'])
        self.assertEqual(res_nb, {'k1': 'Alpha', 'k2': 'Beta', 'k4': long_desc})
        self.assertEqual(s_nobatch.batch_calls, 0)

        # 6. Fatal PacketAnchorChanged propagates without poisoning _text_cache; non-fatal retries siblings
        s_err, game_e, sbuf_by_key, _ = _make_ovl_session(strings)
        loc_err = NativeLocalisationBridge()
        self.assertIsNotNone(loc_err.ensure_loaded(s_err, game_e))
        s_err.fail_once_batch_exc = PacketAnchorChanged(1, 'anchor_moved')
        s_err.fail_once_invalidate = True
        with self.assertRaises(PacketAnchorChanged):
            loc_err.lookup_keys(s_err, game_e, ['k1', 'k2', 'missing_key'])
        self.assertEqual(loc_err._text_cache, {})

        s_err.packet_id = 2
        s_err.fail_once_invalidate = False
        s_err.fail_addr = sbuf_by_key['k2']
        res_partial = loc_err.lookup_keys(s_err, game_e, ['k1', 'k2'])
        self.assertEqual(res_partial, {'k1': 'Alpha', 'k2': None})
        self.assertEqual(loc_err._text_cache.get('k1'), 'Alpha')
        self.assertNotIn('k2', loc_err._text_cache)  # transient read failure is not cached

        # 7. Same-packet empty ensure_loaded memo suppresses repeated OVL walks only when packet_id is not None
        s_empty, game_em, _, ovl_ptr = _make_ovl_session(strings)
        s_empty.write(ovl_ptr + 0x18, struct.pack('<I', 0))  # state != 4 -> candidates empty
        loc_em = NativeLocalisationBridge()
        s_empty.packet_id = 42
        self.assertIsNone(loc_em.ensure_loaded(s_empty, game_em))
        first_reads = s_empty.read_calls
        self.assertGreater(first_reads, 0)
        self.assertEqual(loc_em._failed_load_packet, (id(s_empty), 42))
        self.assertIsNone(loc_em.ensure_loaded(s_empty, game_em))
        self.assertEqual(s_empty.read_calls, first_reads)  # memoized in same packet
        # New packet retries
        s_empty.packet_id = 43
        self.assertIsNone(loc_em.ensure_loaded(s_empty, game_em))
        second_reads = s_empty.read_calls
        self.assertGreater(second_reads, first_reads)
        # invalidate() retries even on same packet_id
        loc_em.invalidate()
        self.assertIsNone(loc_em._failed_load_packet)
        self.assertIsNone(loc_em.ensure_loaded(s_empty, game_em))
        third_reads = s_empty.read_calls
        self.assertGreater(third_reads, second_reads)
        # packet_id=None never suppresses retries
        s_empty.packet_id = None
        self.assertIsNone(loc_em.ensure_loaded(s_empty, game_em))
        fourth_reads = s_empty.read_calls
        self.assertIsNone(loc_em.ensure_loaded(s_empty, game_em))
        self.assertGreater(s_empty.read_calls, fourth_reads)
        # Identity change on same (id(session), packet_id) retries
        s_empty.packet_id = 99
        self.assertIsNone(loc_em.ensure_loaded(s_empty, game_em))
        fifth_reads = s_empty.read_calls
        other_pid_game = dict(game_em, pid=game_em['pid'] + 1)
        self.assertIsNone(loc_em.ensure_loaded(s_empty, other_pid_game))
        self.assertGreater(s_empty.read_calls, fifth_reads)

    def test_ui_root_hub_prefetch_exclusions_and_builder_tr_guards(self) -> None:
        from unittest.mock import patch

        class _NoStatus:
            def read_snapshot(self, _s, _g):
                return None

        class _RecordingLoc:
            def __init__(self) -> None:
                self.prefetch_calls: list[list[str]] = []

            def prefetch_texts(self, _s, _g, texts):
                self.prefetch_calls.append(list(texts))

            def resolve_text(self, _s, _g, raw, **_kwargs):
                return raw

        class _FakeDS:
            def read_subtrees(self, _s, _g, specs, **_kwargs):
                paths = [p for p, _, _ in specs]
                if paths == ['/outfitting/items/53/101']:
                    return ['outfitting'], {'/outfitting/items/53/101': {'longName': '$Installed_Leaf_Token;'}}
                return ['outfitting', 'PlayerData'], {
                    '/PlayerData': {'commanderName': '$Cmdr_Token;'},
                    '/outfitting': {
                        'loadoutClass': '$Ship_Token;',
                        'items': {'99': {'999': {'longName': '$Discarded_Shop_Token;'}}},
                    },
                    '/outfitting/loadout': {
                        '0': {'hasInstalled': True, 'itemCategoryId': 53, 'itemId': 101},
                    },
                }

        # 1. include_outfitting_items=False excludes popped outfitting.items but includes slot_items_lookup & PlayerData
        rec_loc = _RecordingLoc()
        hub = UIRootHub(datastore=_FakeDS(), localisation=rec_loc, status=_NoStatus())
        hub.read_snapshot(None, {}, include_outfitting=True, include_outfitting_items=False)
        self.assertEqual(len(rec_loc.prefetch_calls), 1)
        joined = ' '.join(rec_loc.prefetch_calls[0])
        self.assertIn('$Cmdr_Token;', joined)
        self.assertIn('$Ship_Token;', joined)
        self.assertIn('$Installed_Leaf_Token;', joined)
        self.assertNotIn('$Discarded_Shop_Token;', joined)

        # 2. Minimal fake _MissLoc without prefetch_texts still works cleanly
        class _MissLoc:
            def resolve_text(self, _s, _g, raw):
                return raw

        hub_miss = UIRootHub(datastore=_FakeDS(), localisation=_MissLoc(), status=_NoStatus())
        snap_miss = hub_miss.read_snapshot(None, {}, include_outfitting=True, include_outfitting_items=False)
        self.assertIsNotNone(snap_miss.outfitting)

        # 3. Real batched localisation bridge works end-to-end with UIRootHub.read_snapshot
        s, game = _build_synthetic_game_memory()
        hub_real = UIRootHub()
        snap_real = hub_real.read_snapshot(s, game, include_outfitting=True, include_outfitting_items=False)
        assert snap_real.outfitting is not None
        self.assertEqual(snap_real.outfitting.ship_name, 'Sidewinder')
        self.assertNotIn('int_lifesupport_size4_class2_longname', hub_real.localisation._text_cache)

        # 3b. Empty collected strings skip prefetch_texts; cyclic dicts & localisation=None do not crash
        class _PlainDS:
            def read_subtrees(self, _s, _g, _specs, **_kwargs):
                cyc: dict[str, object] = {'commanderName': 'PlainName'}
                cyc['self'] = cyc
                return ['PlayerData'], {'/PlayerData': cyc}

        rec_plain = _RecordingLoc()
        hub_plain = UIRootHub(datastore=_PlainDS(), localisation=rec_plain, status=_NoStatus())
        hub_plain.read_snapshot(None, {})
        self.assertEqual(rec_plain.prefetch_calls, [])
        hub_none_loc = UIRootHub(datastore=_FakeDS(), status=_NoStatus())
        hub_none_loc.localisation = None
        # With no token strings, read_snapshot completes cleanly even when localisation is None
        hub_none_loc.datastore = _PlainDS()
        hub_none_loc.read_snapshot(None, {})

        # 4. builders.py skips tr() past playlist cap (6), mission cap (12), and nav dicts lacking status keys
        tr_inputs: list[object] = []

        def _rec_tr(_s, _g, val):
            tr_inputs.append(val)
            return '' if val is None else str(val).strip()

        with patch.object(hub_miss, 'translate', side_effect=_rec_tr):
            playlist = {f't{i}': {'title': f'Track {i}'} for i in range(10)}
            playlist_with_empty = {'e0': {'title': ''}, **playlist}
            ap = hub_miss.build_audio_player_view(None, {}, {'playlist': playlist_with_empty, 'currentlyPlayingTitle': 'Now'})
            self.assertEqual(ap.playlist_count, 11)
            self.assertEqual(ap.playlist_titles, tuple(f'Track {i}' for i in range(6)))
            self.assertNotIn('Track 6', tr_inputs)
            self.assertNotIn('Track 9', tr_inputs)

            tr_inputs.clear()
            nav = {
                'label': 'RootWrapperShouldSkip',
                'group': {
                    'title': 'GroupWrapperShouldSkip',
                    'market': {'label': 'Market', 'enabled': True},
                    'outfitting': {'name': 'Outfitting', 'selectable': False},
                    'missions': {'title': 'Missions', 'available': True},
                },
            }
            sm = hub_miss.build_station_menu_view(None, {}, {'Navigation': nav})
            self.assertEqual(sm.services_available, ('Market', 'Missions'))
            self.assertEqual(sm.services_unavailable, ('Outfitting',))
            self.assertNotIn('RootWrapperShouldSkip', tr_inputs)
            self.assertNotIn('GroupWrapperShouldSkip', tr_inputs)

            tr_inputs.clear()
            missions = {f'm{i}': {'missionTitle': f'Mission {i}'} for i in range(18)}
            missions_with_dup = {'dup0': {'missionTitle': 'Mission 0'}, **missions}
            ep = hub_miss.build_external_panel_view(None, {}, {'Transactions': {'Missions': missions_with_dup}})
            self.assertEqual(ep.active_mission_count, 12)
            self.assertEqual(ep.mission_titles, tuple(f'Mission {i}' for i in range(12)))
            self.assertNotIn('Mission 12', tr_inputs)
            self.assertNotIn('Mission 17', tr_inputs)

    def test_map_ui_structured_details_amp_sanitization_and_subpanel_enrichment(self) -> None:
        from types import SimpleNamespace
        from native.ui_root import (
            ScaleformRootGate,
            UIRootHub,
            UIRootSnapshot,
            enrich_focus_text_from_ui_root,
            format_map_ui_detail_lines,
            format_map_ui_summary,
        )

        raw_map = {
            'SelectedSystemDetails': {
                'selectedName': 'Ross 780',
                'distanceLabel': 'Distance: 11.74Ly',
                'description': 'Industrial refining colony.',
                'PoliticalDetails': {
                    'Detail_6': {'id': 'Detail_6', 'sortField': 6, 'label': 'Security Level:', 'detail': 'High Security'},
                    'Detail_2': {'id': 'Detail_2', 'sortField': 2, 'label': 'Population:', 'detail': '&113020'},
                    'Detail_0': {
                        'id': 'Detail_0',
                        'sortField': 0,
                        'label': 'Allegiance:',
                        'detail': 'Federation',
                        'factionState': 'Boom',
                    },
                },
                'AstronomicalDetails': {
                    'Detail_Stars': {'id': 'Detail_Stars', 'sortField': 1, 'label': 'Star type:', 'detail': 'M4 V'},
                },
                'PowerplayInfo': {
                    'powerTitle': 'Jerome Archer',
                    'state': 'Fortified',
                    'lastUpdateLabel': 'Updated 1m ago',
                },
            },
            'RouteTracker': {'destinationName': 'Sol', 'remainingJumps': 1},
        }

        class _SplitGalaxyDS:
            def invalidate(self) -> None:
                return None

            def read_subtrees(self, _s, _g, specs, **_kw):
                return ['/GalaxyMap'], {
                    '/GalaxyMap': {'LeftHandSideButtons': {'0': {'label': 'Bookmarks'}}},
                    '/GalaxyMap/SelectedSystemDetails': raw_map['SelectedSystemDetails'],
                    '/GalaxyMap/RouteTracker': raw_map['RouteTracker'],
                }

        class _PassLoc:
            def invalidate(self) -> None:
                return None

            def resolve_text(self, _s, _g, text: str, **_kw) -> str:
                return text

        class _NullStatus:
            def invalidate(self) -> None:
                return None

            def read_snapshot(self, _s, _g):
                return None

        hub = UIRootHub(datastore=_SplitGalaxyDS(), localisation=_PassLoc(), status=_NullStatus())
        snap = hub.read_snapshot(
            None,
            {},
            include_outfitting=False,
            include_mission_board=False,
            include_role_panel=False,
            include_player_data=False,
            include_audio_player=False,
            include_station_menu=False,
            include_external_panel=False,
            include_map_ui=True,
            include_codex=False,
            include_main_menu=False,
            include_extra_contexts=False,
        )
        assert snap.map_ui is not None
        mv = snap.map_ui
        self.assertEqual(mv.selected_system_name, 'Ross 780')
        self.assertEqual(mv.distance_label, 'Distance: 11.74Ly')
        self.assertEqual(mv.route_destination, 'Sol')
        self.assertEqual(mv.route_jumps, 1)
        self.assertEqual(
            mv.political_details,
            ('Allegiance: Federation (Boom)', 'Population: 113020', 'Security Level: High Security'),
        )
        self.assertEqual(mv.astronomical_details, ('Star type: M4 V',))
        self.assertEqual(mv.powerplay_details, ('Jerome Archer', 'Fortified', 'Updated 1m ago'))

        for lang in ('ko', 'en'):
            summary = format_map_ui_summary(mv, lang=lang)
            self.assertNotIn('&113020', summary)
            self.assertNotIn(', 6,', summary)
            self.assertNotIn(', 1,', summary)
            self.assertIn('Population: 113020', summary)
            self.assertIn('Security Level: High Security', summary)
            self.assertIn('Star type: M4 V', summary)

            lines = format_map_ui_detail_lines(mv, lang=lang)
            self.assertEqual(lines[0], 'Ross 780')
            self.assertEqual(lines[1], 'Distance: 11.74Ly')
            self.assertIn('Star type: M4 V', lines)
            self.assertIn('Population: 113020', lines)
            self.assertIn('Security Level: High Security', lines)

            sys_focus = SimpleNamespace(
                root_class='MapUIApp',
                control_name=None,
                texts=('System Information', 'Ross 780', 'Distance: 11.74Ly', 'Astronomical Information'),
                map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
            )
            base_txt = 'System Information, Ross 780, Distance: 11.74Ly, Astronomical Information'
            enriched = enrich_focus_text_from_ui_root(sys_focus, snap, base_txt, prev_obs=sys_focus, lang=lang)
            self.assertEqual(enriched.count('Ross 780'), 1)
            self.assertIn('Population: 113020', enriched)
            self.assertIn('Security Level: High Security', enriched)
            self.assertIn('Star type: M4 V', enriched)

            unavail_focus = SimpleNamespace(
                root_class='MapUIApp',
                control_name=None,
                texts=('System data unavailable', 'Ross 780'),
                map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
            )
            self.assertEqual(
                enrich_focus_text_from_ui_root(unavail_focus, snap, 'System data unavailable', prev_obs=unavail_focus, lang=lang),
                'System data unavailable',
            )

            other_sys_focus = SimpleNamespace(
                root_class='MapUIApp',
                control_name=None,
                texts=('System Information', 'LHS 2'),
                map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
            )
            self.assertEqual(
                enrich_focus_text_from_ui_root(other_sys_focus, snap, 'System Information, LHS 2', prev_obs=other_sys_focus, lang=lang),
                'System Information, LHS 2',
            )

            pp_focus = SimpleNamespace(
                root_class='MapUIApp',
                control_name=None,
                texts=('Powerplay Information', 'Ross 780'),
                map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
            )
            pp_enriched = enrich_focus_text_from_ui_root(pp_focus, snap, 'Powerplay Information, Ross 780', prev_obs=pp_focus, lang=lang)
            self.assertIn('Jerome Archer', pp_enriched)
            self.assertNotIn('Population: 113020', pp_enriched)

            # Mismatched system must not leak the previous system's Powerplay data.
            pp_other_focus = SimpleNamespace(
                root_class='MapUIApp',
                control_name=None,
                texts=('Powerplay Information', 'Sol'),
                map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
            )
            self.assertEqual(
                enrich_focus_text_from_ui_root(pp_other_focus, snap, 'Powerplay Information, Sol', prev_obs=pp_other_focus, lang=lang),
                'Powerplay Information, Sol',
            )

            # Substring collisions and unrelated right_subpanel headings must fail closed.
            from native.ui_root import MapUIRootView, ScaleformRootGate, UIRootSnapshot, map_ui_panel_match_mode
            for bad_texts in (
                ('Stored Ships', 'Ross 780'),
                ('Bookmarks', 'Ross 780'),
            ):
                bad_focus = SimpleNamespace(
                    root_class='MapUIApp',
                    control_name=None,
                    texts=bad_texts,
                    map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
                )
                self.assertIsNone(map_ui_panel_match_mode(bad_focus, snap.map_ui))
                base = ', '.join(bad_texts)
                self.assertEqual(
                    enrich_focus_text_from_ui_root(bad_focus, snap, base, prev_obs=bad_focus, lang=lang),
                    base,
                )
            for short_name, longer_name in (('Sol', 'Solaris'), ('LHS 2', 'LHS 20')):
                short_view = MapUIRootView(
                    selected_system_name=short_name,
                    political_details=('Population: 99',),
                    powerplay_details=('Power: Test Power',),
                )
                short_snap = UIRootSnapshot(
                    status=None, active_contexts=('GalaxyMap',), game_state={}, gate=ScaleformRootGate(), map_ui=short_view,
                )
                for heading in ('System Information', 'Powerplay Information'):
                    col_focus = SimpleNamespace(
                        root_class='MapUIApp',
                        control_name=None,
                        texts=(heading, longer_name),
                        map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
                    )
                    self.assertIsNone(map_ui_panel_match_mode(col_focus, short_view))
                    base = f'{heading}, {longer_name}'
                    self.assertEqual(
                        enrich_focus_text_from_ui_root(col_focus, short_snap, base, prev_obs=col_focus, lang=lang),
                        base,
                    )

    def test_map_ui_kitchang_mu_faction_state_multiline_distance_and_labeled_powerplay(self) -> None:
        from types import SimpleNamespace
        from native.ui_root import (
            UIRootHub,
            enrich_focus_text_from_ui_root,
            format_map_powerplay_lines,
            format_map_ui_detail_lines,
        )

        ovl_map = {
            '$GALAXY_SYSTEM_security;': 'Security Level:',
            '$SYSTEM_SECURITY_high;': 'High Security',
            '$GALAXY_MAP_INFO_economies;': 'Economies:',
            '$economy_HighTech;': 'High Tech',
            '$economy_Refinery;': 'Refinery',
            '$GALAXY_MAP_INFO_state;': 'State:',
            '$FactionState_Boom;': 'Boom',
            '$GALAXY_SYSTEM_government;': 'Government:',
            '$government_Corporate;': 'Corporate',
            '$GALAXY_SYSTEM_population;': 'Population:',
            '$GALAXY_SYSTEM_allegiance;': 'Allegiance:',
            '$faction_Empire;': 'Empire',
            '$GALAXY_MAP_INFO_star_type;': 'Star type:',
            '$GALAXY_SYSTEM_star_class;': 'Star Class:',
            '$GALAXY_MAP_STARCLASS_SHORT_M;': 'M (red dwarf) star',
            '$GALAXY_MAP_INFO_distance;': 'Distance:',
            '$PP2_Hub_SystemState_Stronghold;': 'Stronghold',
            '$PP2_Hub_SystemState_Stronghold_desc;': 'Stronghold systems maintain nearby Exploited systems.',
            '$PowerWarRoom_DefenceModifer_VeryHigh;': 'Very High',
            '$PowerWarRoom_DefenceModifer_Standard;': 'Standard',
        }

        class _LiveLikeDS:
            def invalidate(self) -> None:
                return None

            def read_subtrees(self, _s, _g, _specs, **_kw):
                return ['/GalaxyMap'], {
                    '/GalaxyMap': {},
                    '/GalaxyMap/SelectedSystemDetails': {
                        'selectedName': 'Kitchang Mu',
                        'distanceLabel': '166.36Ly',
                        'PoliticalDetails': {
                            'Detail_6': {'detail': '$SYSTEM_SECURITY_high;', 'label': '$GALAXY_SYSTEM_security;', 'id': 6, 'sortField': 6},
                            'Detail_5': {'detail': '$economy_HighTech;\n$economy_Refinery;', 'label': '$GALAXY_MAP_INFO_economies;', 'id': 5, 'sortField': 5},
                            'Detail_4': {'states': [1], 'label': '$GALAXY_MAP_INFO_state;', 'id': 4, 'factionState': 1, 'sortField': 4},
                            'Detail_Unknown': {'states': [999], 'label': '$GALAXY_MAP_INFO_state;', 'id': 9, 'factionState': 999, 'sortField': 9},
                            'Detail_3': {'detail': '$government_Corporate;', 'label': '$GALAXY_SYSTEM_government;', 'id': 3, 'sortField': 3},
                            'Detail_2': {'detail': '9.9 million', 'label': '$GALAXY_SYSTEM_population;', 'id': 2, 'sortField': 2},
                            'Detail_1': {'detail': '$faction_Empire;', 'label': '$GALAXY_SYSTEM_allegiance;', 'id': 1, 'sortField': 1},
                        },
                        'AstronomicalDetails': {
                            'Detail_Stars': {'label': '$GALAXY_MAP_INFO_star_type;', 'id': 1, 'detail': 'M3 Va', 'sortField': 1},
                            'Detail_6': {'detail': '166.36Ly', 'label': '$GALAXY_MAP_INFO_distance;', 'id': 6, 'sortField': 6},
                            'Detail_7': {'detail': '$GALAXY_MAP_STARCLASS_SHORT_M;', 'label': '$GALAXY_SYSTEM_star_class;', 'id': 7, 'sortField': 7},
                        },
                        'Powerplay': {
                            'PowerplayInfo': {
                                'powerName': 'Nakato Kaine',
                                'controlPoints': 703,
                                'opposingControlPoints': 24000,
                                'opposingPowerName': None,
                                'state': 6,
                                'stateDescription': '$PP2_Hub_SystemState_Stronghold_desc;',
                                'Occupancy': {
                                    'initialPosition': 0.8406,
                                    'underminingLevel': 3,
                                    'reinforcementLevel': 3,
                                    'fortificationValue': 124,
                                    'underminingValue': 0,
                                    'territoryDefence': '$PowerWarRoom_DefenceModifer_VeryHigh;',
                                    'frontlineDefence': '$PowerWarRoom_DefenceModifer_Standard;',
                                },
                            },
                        },
                    },
                }

        class _MapLoc:
            def invalidate(self) -> None:
                return None

            def resolve_text(self, _s, _g, text: str, **_kw) -> str:
                return ovl_map.get(text, text)

        class _NullStatus:
            def invalidate(self) -> None:
                return None

            def read_snapshot(self, _s, _g):
                return None

        hub = UIRootHub(datastore=_LiveLikeDS(), localisation=_MapLoc(), status=_NullStatus())
        snap = hub.read_snapshot(
            None,
            {},
            include_outfitting=False,
            include_mission_board=False,
            include_role_panel=False,
            include_player_data=False,
            include_audio_player=False,
            include_station_menu=False,
            include_external_panel=False,
            include_map_ui=True,
            include_codex=False,
            include_main_menu=False,
            include_extra_contexts=False,
        )
        assert snap.map_ui is not None
        mv = snap.map_ui
        self.assertIn('State: Boom', mv.political_details)
        self.assertIn('Economies: High Tech, Refinery', mv.political_details)
        self.assertFalse(any('(1)' in r or '[1]' in r or '999' in r for r in mv.political_details))
        self.assertIsNotNone(mv.powerplay_info)

        for lang, brief_pp, ctrl_lbl, opp_lbl, fort_lbl, td_lbl, fd_lbl in (
            ('ko', '파워플레이: Nakato Kaine, Stronghold', '통제 점수: 703', '경쟁 통제 점수: 24,000', '강화 점수: 124', '영역 방어: Very High', '전선 방어: Standard'),
            ('en', 'Powerplay: Nakato Kaine, Stronghold', 'Control Points: 703', 'Opposing Control Points: 24,000', 'Fortification: 124', 'Territory Defence: Very High', 'Frontline Defence: Standard'),
        ):
            lines = format_map_ui_detail_lines(mv, lang=lang)
            self.assertNotIn('166.36Ly', lines)
            self.assertEqual(sum(1 for x in lines if '166.36Ly' in x), 1)
            self.assertIn(brief_pp, lines)
            for leaked in ('24000', '703', '0.8406', '3', '0', 'Very High', 'Standard', 'State: (1)', 'State: ([1])'):
                self.assertNotIn(leaked, lines)

            pp_lines = format_map_powerplay_lines(mv, lang=lang, brief=False)
            self.assertIn(ctrl_lbl, pp_lines)
            self.assertIn(opp_lbl, pp_lines)
            self.assertIn(fort_lbl, pp_lines)
            self.assertIn(td_lbl, pp_lines)
            self.assertIn(fd_lbl, pp_lines)
            self.assertIn('Stronghold systems maintain nearby Exploited systems.', pp_lines)
            self.assertFalse(any('0.8406' in x or x == '3' or x == '0' for x in pp_lines))

            sys_focus = SimpleNamespace(
                root_class='MapUIApp',
                control_name=None,
                texts=('System Information', 'Kitchang Mu', 'Distance: 166.36Ly', 'Astronomical Information'),
                map_focus_meta={'zone': 'right_panel', 'subzone': 'right_subpanel'},
            )
            base_txt = 'System Information, Kitchang Mu, Distance: 166.36Ly, Astronomical Information'
            enriched = enrich_focus_text_from_ui_root(sys_focus, snap, base_txt, prev_obs=sys_focus, lang=lang)
            self.assertEqual(enriched.count('Distance: 166.36Ly'), 1)
            self.assertIn('State: Boom', enriched)
            self.assertNotIn('State: (1)', enriched)

        # Non-finite Powerplay floats must yield None rather than raising ValueError/OverflowError.
        nan_info = hub._build_map_powerplay_info(
            None, {}, {
                'powerName': 'Test Power',
                'controlPoints': float('nan'),
                'opposingControlPoints': float('inf'),
                'Occupancy': {
                    'fortificationValue': float('-inf'),
                    'underminingValue': 12.0,
                },
            },
        )
        self.assertIsNotNone(nan_info)
        self.assertIsNone(nan_info.control_points)
        self.assertIsNone(nan_info.opposing_control_points)
        self.assertIsNone(nan_info.fortification_value)
        self.assertEqual(nan_info.undermining_value, 12)


if __name__ == '__main__':
    unittest.main()
