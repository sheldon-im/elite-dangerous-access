"""Offline regression tests for build-resolved CargoBay (+0x50) and LTS (+0x20) offsets."""
from __future__ import annotations

import copy
from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from elite_access.i18n import use_language
from native.core.build_profiles import (
    CargoBayOffsets,
    LocationTargetingOffsets,
    compute_content_sha256,
    load_build_profile,
    resolve_cargo_bay_offsets,
    resolve_cockpit_hud_offsets,
    resolve_location_targeting_offsets,
    validate_profile_dict,
)
from native.hubs.data_flow.loadout_readers import KNOWN_LOADOUT_POOLS_BY_BUILD, NativeLoadoutCargoReader
from native.hubs.ship_state import ShipStateHub
from native.hubs.ship_state.constants import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD, _COCKPIT_HUD_VT_BY_BUILD
from native.tests.test_ship_state_hub import _encode_cobra_ref_string, _encode_cobra_xor_float

BUILD_ED5A = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
BUILD_ACF = 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'
BUILD_AB6 = 'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e'
BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
UNKNOWN_BUILD = '0' * 64

MOD_BASE = 0x140000000
SHIP_ENTITY = 0x20EB0001000
INST_OFFSET = 0x80


class _MemorySession:
    """Minimal synthetic collector session supporting both single-read and read_batch paths."""

    def __init__(self, build_id: str, *, supports_read_batch: bool = False) -> None:
        self.build_id = build_id
        self.module_base = MOD_BASE
        self.game = {'pid': 1001, 'creation': '134409790599029478', 'build_id': build_id}
        self.identity = {'module_base': hex(MOD_BASE)}
        self.supports_vtable_scan = True
        self.supports_fast_packet = True
        self.supports_read_batch = supports_read_batch
        self.closed = False
        self.connection_failed = False
        self.packet_id: int | None = None
        self._next_pid = 1
        self._mod_mem: dict[int, bytes] = {}
        self._heap: dict[int, bytearray] = {}

    def begin(self, _max_cmds: int, _max_ms: int, fast: bool = False) -> int:
        _ = fast
        self.packet_id = self._next_pid
        self._next_pid += 1
        return self.packet_id

    def end(self) -> dict:
        self.packet_id = None
        return {'validated': True}

    def put_module(self, rva: int, data: bytes) -> None:
        self._mod_mem[rva] = bytes(data)

    def put_heap(self, addr: int, data: bytes | bytearray) -> None:
        self._heap[addr] = bytearray(data)

    def module_batch(self, reqs: list[tuple[int, int]]) -> list[bytes]:
        return [self._mod_mem.get(rva, b'\x00' * sz)[:sz] for rva, sz in reqs]

    def read(self, addr: int, size: int, *_args) -> bytes:
        for base, buf in self._heap.items():
            end = base + len(buf)
            if base <= addr and addr + size <= end:
                rel = addr - base
                return bytes(buf[rel:rel + size])
        return b''

    def read_batch(self, reqs: list[tuple[int, int, int, int, int]]) -> list[bytes]:
        return [self.read(r[0], r[1]) for r in reqs]


def _build_ship_session(
    build_id: str,
    *,
    cb_cap_rel: int,
    cb_used_rel: int,
    cb_mass_rel: int,
    lts_cnt_rel: int,
    lts_lock_rel: int,
    poison_cb_rels: tuple[int, int, int] | None = None,
    poison_lts_rels: tuple[int, int] | None = None,
    supports_read_batch: bool = False,
) -> _MemorySession:
    sess = _MemorySession(build_id, supports_read_batch=supports_read_batch)
    specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[build_id]}
    sub = 0x58

    # FuelManager anchors SHIP_ENTITY
    fm_sp = specs['FuelManager']
    fm_slab = 0x20EB1000000
    fm_buf = bytearray(0x400)
    struct.pack_into('<Q', fm_buf, 0x48, 0x400)
    struct.pack_into('<Q', fm_buf, INST_OFFSET, MOD_BASE + (fm_sp.vtable_rva or 0))
    struct.pack_into('<Q', fm_buf, INST_OFFSET + 0x38, SHIP_ENTITY)
    struct.pack_into('<Q', fm_buf, INST_OFFSET + 0x110, _encode_cobra_xor_float(16.0))
    struct.pack_into('<Q', fm_buf, INST_OFFSET + 0x130, _encode_cobra_xor_float(12.5))
    struct.pack_into('<Q', fm_buf, INST_OFFSET + 0x150, _encode_cobra_xor_float(0.63))
    struct.pack_into('<Q', fm_buf, INST_OFFSET + 0x170, _encode_cobra_xor_float(0.5))
    struct.pack_into('<d', fm_buf, INST_OFFSET + 0x1E8, 0.0005)
    sess.put_module(fm_sp.pool_rva + fm_sp.slab_offset, struct.pack('<Q', fm_slab))
    sess.put_heap(fm_slab, fm_buf)

    # CargoBuckets
    cb_sp = specs['CargoBuckets']
    cb_slab = 0x20EB2000000
    cb_buf = bytearray(0x500)
    struct.pack_into('<Q', cb_buf, 0x48, 0x500)
    struct.pack_into('<Q', cb_buf, INST_OFFSET, MOD_BASE + (cb_sp.vtable_rva or 0))
    struct.pack_into('<Q', cb_buf, INST_OFFSET + 0x38, SHIP_ENTITY)
    if poison_cb_rels is not None:
        p_cap, p_used, p_mass = poison_cb_rels
        struct.pack_into('<i', cb_buf, INST_OFFSET + sub + p_cap, 999)
        struct.pack_into('<i', cb_buf, INST_OFFSET + sub + p_used, 777)
        struct.pack_into('<f', cb_buf, INST_OFFSET + sub + p_mass, 777.0)
    struct.pack_into('<i', cb_buf, INST_OFFSET + sub + cb_cap_rel, 64)
    struct.pack_into('<i', cb_buf, INST_OFFSET + sub + cb_used_rel, 12)
    struct.pack_into('<f', cb_buf, INST_OFFSET + sub + cb_mass_rel, 12.0)
    sess.put_module(cb_sp.pool_rva + cb_sp.slab_offset, struct.pack('<Q', cb_slab))
    sess.put_heap(cb_slab, cb_buf)

    # LocationTargetingSystem + hash map + LocationTarget
    lts_sp = specs['LocationTargetingSystem']
    lts_slab = 0x20EB3000000
    lts_buf = bytearray(0x600)
    struct.pack_into('<Q', lts_buf, 0x48, 0x600)
    struct.pack_into('<Q', lts_buf, INST_OFFSET, MOD_BASE + (lts_sp.vtable_rva or 0))
    struct.pack_into('<Q', lts_buf, INST_OFFSET + 0x38, SHIP_ENTITY)
    lts_sub = lts_slab + INST_OFFSET + sub
    map_buf_addr = 0x210251F6000
    lt_addr = 0x20EE4900000
    if poison_lts_rels is not None:
        p_cnt, p_lock = poison_lts_rels
        struct.pack_into('<Q', lts_buf, INST_OFFSET + sub + p_cnt, 3)
        struct.pack_into('<Q', lts_buf, INST_OFFSET + sub + p_cnt + 8, 16)
        struct.pack_into('<Q', lts_buf, INST_OFFSET + sub + p_cnt + 16, 0xDEAD0000)
        struct.pack_into('<i', lts_buf, INST_OFFSET + sub + p_lock, 99999)
    struct.pack_into('<Q', lts_buf, INST_OFFSET + sub + lts_cnt_rel, 1)
    struct.pack_into('<Q', lts_buf, INST_OFFSET + sub + lts_cnt_rel + 8, 16)
    struct.pack_into('<Q', lts_buf, INST_OFFSET + sub + lts_cnt_rel + 16, map_buf_addr)
    struct.pack_into('<i', lts_buf, INST_OFFSET + sub + lts_lock_rel, 4242)
    sess.put_module(lts_sp.pool_rva + lts_sp.slab_offset, struct.pack('<Q', lts_slab))
    sess.put_heap(lts_slab, lts_buf)

    map_raw = bytearray(8 + 16 * 16)
    struct.pack_into('<Q', map_raw, 0, 1 << 2)
    struct.pack_into('<QQ', map_raw, 8 + 2 * 16, 4242, lt_addr)
    sess.put_heap(map_buf_addr, map_raw)

    lt_raw = bytearray(0x200)
    struct.pack_into('<Q', lt_raw, 0x20, 0x0D0014E25FFE4B78)
    struct.pack_into('<d', lt_raw, 0xD0, 12345.0)
    struct.pack_into('<i', lt_raw, 0x17C, 4242)
    lts_off = resolve_location_targeting_offsets(build_id)
    lt_type_off = lts_off.lt_type_off if lts_off is not None else 0x188
    if lt_type_off != 0x184:
        struct.pack_into('<I', lt_raw, 0x184, 1)  # poison stale 4.4.2.1 slot
    if lt_type_off != 0x188:
        struct.pack_into('<I', lt_raw, 0x188, 1)  # poison stale 4.5.0.2 slot
    struct.pack_into('<I', lt_raw, lt_type_off, 8)
    sess.put_heap(lt_addr, lt_raw)

    # Minimal CockpitHUD matching lts_sub
    cd_sp = specs['CockpitDataComponent']
    cd_slab = 0x20EB4000000
    cd_buf = bytearray(0x2000)
    struct.pack_into('<Q', cd_buf, 0x48, 0x2000)
    hud_off = 0x100
    hud_offsets = resolve_cockpit_hud_offsets(build_id)
    lts_ptr_off = hud_offsets.lts_ptr_off if hud_offsets is not None else 0x270
    compass_mode_off = hud_offsets.compass_mode_off if hud_offsets is not None else 0x1084
    struct.pack_into('<Q', cd_buf, hud_off, MOD_BASE + _COCKPIT_HUD_VT_BY_BUILD[build_id])
    if lts_ptr_off != 0x270:
        struct.pack_into('<Q', cd_buf, hud_off + 0x270, 0xFFFFFFFF)  # poison stale 4.4.2.1 slot
        struct.pack_into('<i', cd_buf, hud_off + 0x1084, 1)
    struct.pack_into('<Q', cd_buf, hud_off + lts_ptr_off, lts_sub)
    struct.pack_into('<i', cd_buf, hud_off + compass_mode_off, 8)
    sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
    sess.put_heap(cd_slab, cd_buf)
    return sess


def _build_cargo_items_session(
    build_id: str,
    *,
    vec_count_off: int,
    poison_vec_count_off: int | None = None,
) -> _MemorySession:
    sess = _MemorySession(build_id)
    specs = {sp.name: sp for sp in KNOWN_LOADOUT_POOLS_BY_BUILD[build_id]}
    cb_sp = specs['CargoBayComponent']
    cb_slab = 0x20EC1000000
    cb_buf = bytearray(0x600)
    struct.pack_into('<Q', cb_buf, 0x48, 0x600)
    struct.pack_into('<Q', cb_buf, INST_OFFSET, MOD_BASE + (cb_sp.vtable_rva or 0))
    struct.pack_into('<Q', cb_buf, INST_OFFSET + 0x38, SHIP_ENTITY)

    items_addr = 0x20EC2000000
    gold_ptr = 0x20EC3000100
    water_ptr = 0x20EC3000200
    sess.put_heap(gold_ptr, _encode_cobra_ref_string('gold'))
    sess.put_heap(water_ptr, _encode_cobra_ref_string('water'))
    items_raw = bytearray(3 * 0x60)
    for idx, (nptr, stolen) in enumerate(((gold_ptr, 0), (gold_ptr, 1), (water_ptr, 0))):
        base = idx * 0x60
        struct.pack_into('<Q', items_raw, base + 0x18, nptr)
        items_raw[base + 0x38] = stolen
    sess.put_heap(items_addr, items_raw)

    if poison_vec_count_off is not None:
        struct.pack_into('<QQ', cb_buf, INST_OFFSET + poison_vec_count_off, 99, 0xDEAD0000)
    struct.pack_into('<QQ', cb_buf, INST_OFFSET + vec_count_off, 3, items_addr)
    sess.put_module(cb_sp.pool_rva + cb_sp.slab_offset, struct.pack('<Q', cb_slab))
    sess.put_heap(cb_slab, cb_buf)
    return sess


class CargoAndLtsOffsetTests(unittest.TestCase):
    def test_resolved_offsets_for_4502_legacy_and_unverified_builds(self) -> None:
        cb_4502 = resolve_cargo_bay_offsets(BUILD_4502)
        self.assertEqual(
            cb_4502,
            CargoBayOffsets(
                cap_off=0x58 + 0x2D8,
                used_off=0x58 + 0x2DC,
                mass_off=0x58 + 0x2E8,
                read_size=0x360,
                vec_count_off=0x428,
                vec_data_off=0x430,
                entry_stride=0x60,
                name_ptr_off=0x18,
                stolen_off=None,
            ),
        )
        lts_4502 = resolve_location_targeting_offsets(BUILD_4502)
        self.assertEqual(
            lts_4502,
            LocationTargetingOffsets(
                map_count_off=0x58 + 0x2E0,
                map_cap_off=0x58 + 0x2E8,
                map_buf_off=0x58 + 0x2F0,
                locked_id_off=0x58 + 0x3AC,
                read_size=0x440,
                lt_type_off=0x188,
            ),
        )
        cb_leg = resolve_cargo_bay_offsets(BUILD_ED5A)
        lts_leg = resolve_location_targeting_offsets(BUILD_ED5A)
        assert cb_leg is not None and lts_leg is not None
        self.assertEqual(cb_leg.cap_off, 0x58 + 0x288)
        self.assertEqual(cb_leg.vec_count_off, 0x3D8)
        self.assertEqual(lts_leg.map_count_off, 0x58 + 0x2C0)
        self.assertEqual(lts_leg.locked_id_off, 0x58 + 0x38C)
        self.assertEqual(lts_leg.lt_type_off, 0x184)

        for unverified in (BUILD_ACF, BUILD_AB6, UNKNOWN_BUILD, '', None):
            with self.subTest(build=unverified):
                self.assertIsNone(resolve_cargo_bay_offsets(unverified))
                self.assertIsNone(resolve_location_targeting_offsets(unverified))

    def test_4502_ship_state_and_cargo_items_read_shifted_offsets_ko_en(self) -> None:
        for lang in ('ko', 'en'):
            for use_batch in (False, True):
                with self.subTest(lang=lang, batch=use_batch), use_language(lang):
                    sess = _build_ship_session(
                        BUILD_4502,
                        cb_cap_rel=0x2D8,
                        cb_used_rel=0x2DC,
                        cb_mass_rel=0x2E8,
                        lts_cnt_rel=0x2E0,
                        lts_lock_rel=0x3AC,
                        poison_cb_rels=(0x288, 0x28C, 0x298),
                        poison_lts_rels=(0x2C0, 0x38C),
                        supports_read_batch=use_batch,
                    )
                    hub = ShipStateHub()
                    snap = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                    self.assertIsNotNone(snap)
                    assert snap is not None
                    self.assertIsNotNone(snap.cargo)
                    assert snap.cargo is not None
                    self.assertEqual((snap.cargo.used, snap.cargo.capacity, snap.cargo.mass_tonnes), (12, 64, 12.0))
                    self.assertIsNotNone(snap.nav_target)
                    assert snap.nav_target is not None
                    self.assertEqual(snap.nav_target.system_target_count, 1)
                    self.assertEqual(snap.nav_target.locked_target_id, 4242)
                    self.assertEqual(snap.nav_target.body_address, 0x0D0014E25FFE4B78)
                    self.assertEqual(snap.nav_target.target_radius_m, 12345.0)
                    self.assertEqual(snap.nav_target.target_type_name, 'starport')

                    csess = _build_cargo_items_session(
                        BUILD_4502,
                        vec_count_off=0x428,
                        poison_vec_count_off=0x3D8,
                    )
                    reader = NativeLoadoutCargoReader()
                    items = reader.read_cargo_items_in_packet(
                        csess, csess.game, build_id=BUILD_4502, player_ship_entity=SHIP_ENTITY,
                    )
                    self.assertIsNotNone(items)
                    assert items is not None
                    self.assertEqual([(it.name, it.count, it.stolen) for it in items], [('gold', 2, 0), ('water', 1, 0)])

    def test_legacy_ed5a8f8c_reads_legacy_offsets_with_poisoned_4502_slots(self) -> None:
        sess = _build_ship_session(
            BUILD_ED5A,
            cb_cap_rel=0x288,
            cb_used_rel=0x28C,
            cb_mass_rel=0x298,
            lts_cnt_rel=0x2C0,
            lts_lock_rel=0x38C,
            poison_cb_rels=(0x2D8, 0x2DC, 0x2E8),
            poison_lts_rels=(0x2E0, 0x3AC),
            supports_read_batch=True,
        )
        hub = ShipStateHub()
        snap = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
        assert snap is not None and snap.cargo is not None and snap.nav_target is not None
        self.assertEqual((snap.cargo.used, snap.cargo.capacity, snap.cargo.mass_tonnes), (12, 64, 12.0))
        self.assertEqual(snap.nav_target.locked_target_id, 4242)
        self.assertEqual(snap.nav_target.body_address, 0x0D0014E25FFE4B78)

        csess = _build_cargo_items_session(BUILD_ED5A, vec_count_off=0x3D8, poison_vec_count_off=0x428)
        items = NativeLoadoutCargoReader().read_cargo_items_in_packet(
            csess, csess.game, build_id=BUILD_ED5A, player_ship_entity=SHIP_ENTITY,
        )
        assert items is not None
        self.assertEqual([(it.name, it.count, it.stolen) for it in items], [('gold', 2, 1), ('water', 1, 0)])

    def test_unverified_intermediate_builds_fail_closed_and_log_once(self) -> None:
        for bid in (BUILD_ACF, BUILD_AB6):
            with self.subTest(build=bid[:8]):
                sess = _build_ship_session(
                    bid,
                    cb_cap_rel=0x2D8,
                    cb_used_rel=0x2DC,
                    cb_mass_rel=0x2E8,
                    lts_cnt_rel=0x2E0,
                    lts_lock_rel=0x3AC,
                    supports_read_batch=True,
                )
                snap = ShipStateHub().read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertIsNone(snap.cargo)
                if snap.nav_target is not None:
                    self.assertEqual(snap.nav_target.locked_target_id, -1)
                    self.assertEqual(snap.nav_target.system_target_count, 0)
                    self.assertEqual(snap.nav_target.body_address, 0)
                    self.assertIsNone(snap.nav_target.target_radius_m)
                    self.assertIsNone(snap.nav_target.target_type_code)

                csess = _build_cargo_items_session(bid, vec_count_off=0x428)
                reader = NativeLoadoutCargoReader()
                with self.assertLogs('native.hubs.data_flow.loadout_readers', level='WARNING') as cm:
                    self.assertIsNone(reader.read_cargo_items_in_packet(csess, csess.game, build_id=bid))
                    reader.invalidate()
                    self.assertIsNone(reader.read_cargo_items_in_packet(csess, csess.game, build_id=bid))
                self.assertEqual(len(cm.output), 1)

    def test_custom_profile_override_and_missing_section_fail_closed(self) -> None:
        base = load_build_profile(BUILD_4502)
        assert base is not None
        raw = copy.deepcopy(base.to_dict())
        raw['struct_offsets']['cargo_bay']['cap_rel_58'] = '0x300'
        raw['struct_offsets']['cargo_bay']['used_rel_58'] = '0x304'
        raw['struct_offsets']['cargo_bay']['mass_rel_58'] = '0x310'
        raw['struct_offsets']['location_targeting']['locked_id_rel_58'] = '0x3d0'
        raw['content_sha256'] = compute_content_sha256(raw)
        custom = validate_profile_dict(raw)

        cb = resolve_cargo_bay_offsets(BUILD_4502, profile=custom)
        lts = resolve_location_targeting_offsets(BUILD_4502, profile=custom)
        assert cb is not None and lts is not None
        self.assertEqual(cb.cap_off, 0x58 + 0x300)
        self.assertEqual(lts.locked_id_off, 0x58 + 0x3D0)

        missing = copy.deepcopy(base.to_dict())
        del missing['struct_offsets']['cargo_bay']
        del missing['struct_offsets']['location_targeting']
        missing['content_sha256'] = compute_content_sha256(missing)
        missing_prof = validate_profile_dict(missing)
        self.assertIsNone(resolve_cargo_bay_offsets(BUILD_4502, profile=missing_prof))
        self.assertIsNone(resolve_location_targeting_offsets(BUILD_4502, profile=missing_prof))


if __name__ == '__main__':
    unittest.main()
