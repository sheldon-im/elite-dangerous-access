"""Offline tests for build-resolved CockpitHudOffsets, ShipNavTargetView, and location_types."""
from __future__ import annotations

import copy
from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from native.core.build_profiles import (
    CockpitHudOffsets,
    compute_content_sha256,
    load_build_profile,
    resolve_cockpit_hud_offsets,
    validate_profile_dict,
)
from native.core.location_types import (
    LOCATION_TARGET_TYPE_NAMES,
    LT_TYPE_BELT_CLUSTER,
    LT_TYPE_COMET,
    LT_TYPE_CONFLICT_ZONE,
    LT_TYPE_CONSTRUCTION_SITE,
    LT_TYPE_CORIOLIS_STARPORT,
    LT_TYPE_FLEET_CARRIER,
    LT_TYPE_INSTALLATION_OR_OUTPOST,
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_MEGASHIP,
    LT_TYPE_NAV_BEACON,
    LT_TYPE_NEARBY_SYSTEM,
    LT_TYPE_ORBIS_OCELLUS_STARPORT,
    LT_TYPE_OUTPOST,
    LT_TYPE_PLANET,
    LT_TYPE_RES_SITE,
    LT_TYPE_RING_OR_BELT,
    LT_TYPE_STAR,
    LT_TYPE_STARPORT_GENERIC,
    LT_TYPE_SURFACE_PORT,
    LT_TYPE_SURFACE_SETTLEMENT,
    LT_TYPE_USS_SIGNAL,
    is_orbital_station_target_type,
    is_planetary_body_target_type,
    is_ring_or_res_target_type,
    is_star_or_jump_target_type,
    is_surface_settlement_or_port,
    is_surface_target_type,
    split_body_address,
)
from native.hubs.ship_state import ShipNavTargetView, ShipStateHub
from native.hubs.ship_state.constants import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD, _COCKPIT_HUD_VT_BY_BUILD
from native.tests.test_ship_state_hub import _encode_cobra_ref_string, _encode_cobra_xor_bool, _encode_cobra_xor_float

BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
BUILD_ED5A = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
BUILD_337337 = 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'
BUILD_AB68 = 'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e'
UNKNOWN_BUILD = '0' * 64

MOD_BASE = 0x140000000
SHIP_ENTITY = 0x20EB0001000
INST_OFFSET = 0x80


class _HudTestSession:
    def __init__(self, build_id: str, *, supports_read_batch: bool = False) -> None:
        self.build_id = build_id
        self.module_base = MOD_BASE
        self.game = {'pid': 4502, 'creation': '134409790599029478', 'build_id': build_id}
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
            if base <= addr and addr + size <= base + len(buf):
                rel = addr - base
                return bytes(buf[rel:rel + size])
        return b''

    def read_batch(self, reqs: list[tuple[int, int, int, int, int]]) -> list[bytes]:
        return [self.read(r[0], r[1]) for r in reqs]


class CockpitHudOffsetsTests(unittest.TestCase):
    def test_resolve_4502_legacy_and_unknown_builds(self) -> None:
        hud_4502 = resolve_cockpit_hud_offsets(BUILD_4502)
        self.assertEqual(
            hud_4502,
            CockpitHudOffsets(
                lts_ptr_off=0x278,
                target_name_off=0xE78,
                target_system_off=0xE80,
                target_dist_str_off=0xEA0,
                target_type_token_off=0xEB0,
                compass_mode_off=0x1294,
                cruise_dist_min_off=0x1300,
                cruise_dist_max_off=0x1320,
                cruise_speed_max_off=0x1340,
                cruise_dist_off=0x1380,
                cruise_speed_off=0x13A0,
                safe_disengage_off=0x1420,
                cruise_approach_off=0x1440,
                read_size=0x1460,
            ),
        )
        assert hud_4502 is not None
        self.assertEqual(
            hud_4502.subspans,
            (
                (0x00, 8),
                (0x278, 8),
                (0xE78, 0xEB0 - 0xE78 + 0x10),
                (0x1294, 4),
                (0x1300, 0x1340 - 0x1300 + 0x08),
                (0x1380, 0x13A0 - 0x1380 + 0x08),
                (0x1420, 2),
                (0x1440, 2),
            ),
        )

        for legacy_bid in (BUILD_ED5A, BUILD_337337, BUILD_AB68):
            with self.subTest(legacy_build=legacy_bid[:8]):
                hud_leg = resolve_cockpit_hud_offsets(legacy_bid)
                self.assertEqual(
                    hud_leg,
                    CockpitHudOffsets(
                        lts_ptr_off=0x270,
                        target_name_off=0xC68,
                        target_system_off=0xC70,
                        target_dist_str_off=0xC90,
                        target_type_token_off=0xCA0,
                        compass_mode_off=0x1084,
                        cruise_dist_min_off=0x10E8,
                        cruise_dist_max_off=0x1108,
                        cruise_speed_max_off=0x1128,
                        cruise_dist_off=0x1168,
                        cruise_speed_off=0x1188,
                        safe_disengage_off=0x1208,
                        cruise_approach_off=0x1228,
                        read_size=0x1240,
                    ),
                )

        for bad_bid in (UNKNOWN_BUILD, '', None, 'not-a-sha', BUILD_4502.upper()):
            with self.subTest(bad_build=bad_bid):
                self.assertIsNone(resolve_cockpit_hud_offsets(bad_bid))  # type: ignore[arg-type]

    def test_bounds_and_monotonic_validation_fails_closed(self) -> None:
        base = load_build_profile(BUILD_4502)
        assert base is not None
        base_dict = base.to_dict()

        def _with_cockpit_hud(mutator) -> CockpitHudOffsets | None:
            doc = copy.deepcopy(base_dict)
            mutator(doc['struct_offsets']['cockpit_hud'])
            doc['content_sha256'] = compute_content_sha256(doc)
            prof = validate_profile_dict(doc, expected_build_id=BUILD_4502)
            return resolve_cockpit_hud_offsets(BUILD_4502, profile=prof)

        # Missing section / non-mapping / missing required key
        doc_no_sec = copy.deepcopy(base_dict)
        del doc_no_sec['struct_offsets']['cockpit_hud']
        doc_no_sec['content_sha256'] = compute_content_sha256(doc_no_sec)
        self.assertIsNone(resolve_cockpit_hud_offsets(BUILD_4502, profile=validate_profile_dict(doc_no_sec)))

        mutations = [
            ('missing_key', lambda ch: ch.pop('compass_mode_off')),
            ('read_size_too_small', lambda ch: ch.__setitem__('read_size', '0x80')),
            ('lts_ptr_below_vtable', lambda ch: ch.__setitem__('lts_ptr_off', '0x04')),
            ('compass_below_vtable', lambda ch: ch.__setitem__('compass_mode_off', '0x00')),
            ('safe_disengage_below_vtable', lambda ch: ch.__setitem__('safe_disengage_off', '0x04')),
            ('cruise_approach_below_vtable', lambda ch: ch.__setitem__('cruise_approach_off', '0x04')),
            ('non_monotonic_target_strs', lambda ch: ch.__setitem__('target_system_off', '0xe70')),
            ('non_monotonic_dist_str', lambda ch: ch.__setitem__('target_dist_str_off', '0xe7c')),
            ('non_monotonic_type_token', lambda ch: ch.__setitem__('target_type_token_off', '0xe90')),
            ('non_monotonic_cruise_limits', lambda ch: ch.__setitem__('cruise_dist_max_off', '0x12f0')),
            ('non_monotonic_cruise_speed_max', lambda ch: ch.__setitem__('cruise_speed_max_off', '0x1310')),
            ('non_monotonic_cruise_live', lambda ch: ch.__setitem__('cruise_speed_off', '0x1370')),
            ('lts_ptr_oob', lambda ch: ch.__setitem__('lts_ptr_off', '0x145c')),
            ('target_token_oob', lambda ch: ch.__setitem__('target_type_token_off', '0x1458')),
            ('compass_oob', lambda ch: ch.__setitem__('compass_mode_off', '0x145e')),
            ('cruise_speed_max_oob', lambda ch: ch.__setitem__('cruise_speed_max_off', '0x145c')),
            ('cruise_speed_oob', lambda ch: ch.__setitem__('cruise_speed_off', '0x145c')),
            ('safe_disengage_oob', lambda ch: ch.__setitem__('safe_disengage_off', '0x145f')),
            ('cruise_approach_oob', lambda ch: ch.__setitem__('cruise_approach_off', '0x145f')),
        ]
        for label, mut in mutations:
            with self.subTest(case=label):
                self.assertIsNone(_with_cockpit_hud(mut))

    def test_ship_nav_target_view_body_id_and_system_address(self) -> None:
        sys_addr = 0x14E25FFE4B78

        # Primary star has valid body_id == 0 (MUST NOT be coerced to None!)
        primary_star_addr = sys_addr  # bits 55..63 are 0
        star_view = ShipNavTargetView(locked_target_id=1, target_name='WISE J004945 A', body_address=primary_star_addr)
        self.assertEqual(star_view.body_id, 0)
        self.assertEqual(star_view.system_address, sys_addr)

        # Planet / surface port share body_id == 9
        body9_addr = (9 << 55) | sys_addr
        surf_view = ShipNavTargetView(locked_target_id=2, target_name='Toro Extraction Exchange', body_address=body9_addr)
        self.assertEqual(surf_view.body_id, 9)
        self.assertEqual(surf_view.system_address, sys_addr)

        # body_address <= 0 -> both None
        for bad_addr in (0, -1):
            empty_view = ShipNavTargetView(body_address=bad_addr)
            self.assertIsNone(empty_view.body_id)
            self.assertIsNone(empty_view.system_address)

        # Low 55 bits zero with body_id set -> system_address is None, body_id preserved
        no_sys_view = ShipNavTargetView(body_address=(4 << 55))
        self.assertEqual(no_sys_view.body_id, 4)
        self.assertIsNone(no_sys_view.system_address)

    def test_location_types_constants_names_and_predicates(self) -> None:
        self.assertEqual(split_body_address(0), (0, 0))
        self.assertEqual(split_body_address(-5), (0, 0))
        sys_addr = 0x14E25FFE4B78
        self.assertEqual(split_body_address((9 << 55) | sys_addr), (sys_addr, 9))
        self.assertEqual(split_body_address(sys_addr), (sys_addr, 0))

        expected_names = {
            LT_TYPE_NEARBY_SYSTEM: 'star_system',
            LT_TYPE_STAR: 'star',
            LT_TYPE_LANDABLE_PLANET: 'planet',
            LT_TYPE_PLANET: 'planet_non_landable',
            LT_TYPE_COMET: 'comet',
            LT_TYPE_RING_OR_BELT: 'ring_or_belt',
            LT_TYPE_CORIOLIS_STARPORT: 'outpost_or_port',
            LT_TYPE_ORBIS_OCELLUS_STARPORT: 'orbis_ocellus_starport',
            LT_TYPE_STARPORT_GENERIC: 'starport',
            LT_TYPE_OUTPOST: 'outpost',
            LT_TYPE_FLEET_CARRIER: 'fleet_carrier',
            LT_TYPE_CONSTRUCTION_SITE: 'orbital_construction_site',
            LT_TYPE_INSTALLATION_OR_OUTPOST: 'installation_or_outpost',
            LT_TYPE_BELT_CLUSTER: 'belt_cluster',
            LT_TYPE_CONFLICT_ZONE: 'conflict_zone',
            LT_TYPE_USS_SIGNAL: 'uss_signal',
            LT_TYPE_NAV_BEACON: 'nav_beacon',
            LT_TYPE_RES_SITE: 'surface_or_signal',
            LT_TYPE_MEGASHIP: 'megaship',
            LT_TYPE_SURFACE_PORT: 'surface_port',
            LT_TYPE_SURFACE_SETTLEMENT: 'surface_settlement',
        }
        self.assertEqual(LOCATION_TARGET_TYPE_NAMES, expected_names)

        for code in (LT_TYPE_LANDABLE_PLANET, LT_TYPE_SURFACE_PORT, LT_TYPE_SURFACE_SETTLEMENT):
            self.assertTrue(is_surface_target_type(code))
        self.assertFalse(is_surface_target_type(LT_TYPE_PLANET))
        self.assertFalse(is_surface_target_type(None))

        self.assertTrue(is_surface_settlement_or_port(LT_TYPE_SURFACE_PORT))
        self.assertTrue(is_surface_settlement_or_port(LT_TYPE_SURFACE_SETTLEMENT))
        self.assertFalse(is_surface_settlement_or_port(LT_TYPE_LANDABLE_PLANET))

        for code in (LT_TYPE_RING_OR_BELT, LT_TYPE_BELT_CLUSTER, LT_TYPE_RES_SITE):
            self.assertTrue(is_ring_or_res_target_type(code))
        self.assertFalse(is_ring_or_res_target_type(LT_TYPE_STAR))

        for code in (
            LT_TYPE_CORIOLIS_STARPORT,
            LT_TYPE_ORBIS_OCELLUS_STARPORT,
            LT_TYPE_STARPORT_GENERIC,
            LT_TYPE_OUTPOST,
            LT_TYPE_FLEET_CARRIER,
            LT_TYPE_CONSTRUCTION_SITE,
            LT_TYPE_INSTALLATION_OR_OUTPOST,
            LT_TYPE_MEGASHIP,
        ):
            self.assertTrue(is_orbital_station_target_type(code))
        self.assertFalse(is_orbital_station_target_type(LT_TYPE_SURFACE_PORT))

        self.assertTrue(is_star_or_jump_target_type(LT_TYPE_NEARBY_SYSTEM))
        self.assertTrue(is_star_or_jump_target_type(LT_TYPE_STAR))
        self.assertFalse(is_star_or_jump_target_type(LT_TYPE_LANDABLE_PLANET))

        self.assertTrue(is_planetary_body_target_type(LT_TYPE_LANDABLE_PLANET))
        self.assertTrue(is_planetary_body_target_type(LT_TYPE_PLANET))
        self.assertFalse(is_planetary_body_target_type(LT_TYPE_SURFACE_PORT))
        self.assertFalse(is_planetary_body_target_type(999))

    def test_4502_cockpit_hud_reader_uses_shifted_offsets_and_ignores_poisoned_legacy(self) -> None:
        specs = {sp.name: sp for sp in KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[BUILD_4502]}
        body_addr = (9 << 55) | 0x14E25FFE4B78

        for use_batch in (False, True):
            with self.subTest(batch=use_batch):
                sess = _HudTestSession(BUILD_4502, supports_read_batch=use_batch)

                fm_sp = specs['FuelManager']
                fm_slab = 0x20EB1000000
                fm_buf = bytearray(0x400)
                struct.pack_into('<Q', fm_buf, 0x48, 0x400)
                struct.pack_into('<Q', fm_buf, INST_OFFSET, MOD_BASE + (fm_sp.vtable_rva or 0))
                struct.pack_into('<Q', fm_buf, INST_OFFSET + 0x38, SHIP_ENTITY)
                struct.pack_into('<Q', fm_buf, INST_OFFSET + 0x58 + 0x110, _encode_cobra_xor_float(16.0))
                struct.pack_into('<Q', fm_buf, INST_OFFSET + 0x58 + 0x130, _encode_cobra_xor_float(12.0))
                sess.put_module(fm_sp.pool_rva + fm_sp.slab_offset, struct.pack('<Q', fm_slab))
                sess.put_heap(fm_slab, fm_buf)

                lts_sp = specs['LocationTargetingSystem']
                lts_slab = 0x20EB3000000
                lts_buf = bytearray(0x600)
                struct.pack_into('<Q', lts_buf, 0x48, 0x600)
                struct.pack_into('<Q', lts_buf, INST_OFFSET, MOD_BASE + (lts_sp.vtable_rva or 0))
                struct.pack_into('<Q', lts_buf, INST_OFFSET + 0x38, SHIP_ENTITY)
                lts_sub = lts_slab + INST_OFFSET + 0x58
                map_buf_addr = 0x210251F6000
                lt_addr = 0x20EE4900000
                struct.pack_into('<Q', lts_buf, INST_OFFSET + 0x58 + 0x2E0, 1)
                struct.pack_into('<Q', lts_buf, INST_OFFSET + 0x58 + 0x2E8, 16)
                struct.pack_into('<Q', lts_buf, INST_OFFSET + 0x58 + 0x2F0, map_buf_addr)
                struct.pack_into('<i', lts_buf, INST_OFFSET + 0x58 + 0x3AC, 77)
                sess.put_module(lts_sp.pool_rva + lts_sp.slab_offset, struct.pack('<Q', lts_slab))
                sess.put_heap(lts_slab, lts_buf)

                map_raw = bytearray(8 + 16 * 16)
                struct.pack_into('<Q', map_raw, 0, 1)
                struct.pack_into('<QQ', map_raw, 8, 77, lt_addr)
                sess.put_heap(map_buf_addr, map_raw)

                lt_raw = bytearray(0x200)
                struct.pack_into('<Q', lt_raw, 0x20, body_addr)
                struct.pack_into('<d', lt_raw, 0xD0, 50000.0)
                struct.pack_into('<i', lt_raw, 0x17C, 77)
                struct.pack_into('<I', lt_raw, 0x184, LT_TYPE_STAR)  # poisoned legacy offset
                struct.pack_into('<I', lt_raw, 0x188, LT_TYPE_SURFACE_PORT)
                sess.put_heap(lt_addr, lt_raw)

                cd_sp = specs['CockpitDataComponent']
                cd_slab = 0x20EB4000000
                cd_buf = bytearray(0x2000)
                struct.pack_into('<Q', cd_buf, 0x48, 0x2000)
                hud_off = 0x100
                name_ptr = 0x20EE5000100
                sys_ptr = 0x20EE5000200
                dist_ptr = 0x20EE5000300
                tok_ptr = 0x20EE5000400
                sess.put_heap(name_ptr, _encode_cobra_ref_string('Toro Extraction Exchange'))
                sess.put_heap(sys_ptr, _encode_cobra_ref_string('WISE J004945'))
                sess.put_heap(dist_ptr, _encode_cobra_ref_string('390KM'))
                sess.put_heap(tok_ptr, _encode_cobra_ref_string('WISE J004945 2'))

                struct.pack_into('<Q', cd_buf, hud_off, MOD_BASE + _COCKPIT_HUD_VT_BY_BUILD[BUILD_4502])
                # Poison legacy 4.4.2.1 CockpitHUD offsets
                struct.pack_into('<Q', cd_buf, hud_off + 0x270, 0xFFFFFFFF)
                struct.pack_into('<i', cd_buf, hud_off + 0x1084, 1)
                # Populate verified 4.5.0.2 CockpitHUD offsets
                struct.pack_into('<Q', cd_buf, hud_off + 0x278, lts_sub)
                struct.pack_into('<Q', cd_buf, hud_off + 0xE78, name_ptr)
                struct.pack_into('<Q', cd_buf, hud_off + 0xE80, sys_ptr)
                struct.pack_into('<Q', cd_buf, hud_off + 0xEA0, dist_ptr)
                struct.pack_into('<Q', cd_buf, hud_off + 0xEB0, tok_ptr)
                struct.pack_into('<i', cd_buf, hud_off + 0x1294, 8)
                struct.pack_into('<Q', cd_buf, hud_off + 0x1300, _encode_cobra_xor_float(1000.0))
                struct.pack_into('<Q', cd_buf, hud_off + 0x1320, _encode_cobra_xor_float(1000000.0))
                struct.pack_into('<Q', cd_buf, hud_off + 0x1340, _encode_cobra_xor_float(200000.0))
                struct.pack_into('<Q', cd_buf, hud_off + 0x1380, _encode_cobra_xor_float(390000.0))
                struct.pack_into('<Q', cd_buf, hud_off + 0x13A0, _encode_cobra_xor_float(50000.0))
                struct.pack_into('<H', cd_buf, hud_off + 0x1420, _encode_cobra_xor_bool(True))
                struct.pack_into('<H', cd_buf, hud_off + 0x1440, _encode_cobra_xor_bool(True))
                sess.put_module(cd_sp.pool_rva + cd_sp.slab_offset, struct.pack('<Q', cd_slab))
                sess.put_heap(cd_slab, cd_buf)

                hub = ShipStateHub()
                for pass_idx in range(2):
                    snap = hub.read_snapshot(sess, sess.game, include_status=False, include_telemetry=True)
                    assert snap is not None and snap.nav_target is not None, f'pass={pass_idx}'
                    nt = snap.nav_target
                    self.assertEqual(nt.target_type_code, LT_TYPE_SURFACE_PORT)
                    self.assertEqual(nt.target_type_name, 'surface_port')
                    self.assertEqual(nt.target_name, 'Toro Extraction Exchange')
                    self.assertEqual(nt.target_system, 'WISE J004945')
                    self.assertEqual(nt.target_type_token, 'WISE J004945 2')
                    self.assertEqual(nt.compass_mode, 8)
                    self.assertEqual(nt.compass_mode_name, 'nav_destination')
                    self.assertEqual(nt.body_id, 9)
                    self.assertEqual(nt.system_address, 0x14E25FFE4B78)
                    self.assertTrue(nt.cruise_approach_active)
                    self.assertTrue(nt.safe_disengage_ready)
                    self.assertAlmostEqual(nt.cruise_dist_m or 0.0, 390000.0, places=1)


if __name__ == '__main__':
    unittest.main()
