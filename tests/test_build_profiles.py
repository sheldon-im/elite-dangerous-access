"""Offline parity and fail-closed validation tests for native.core.build_profiles."""
from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]

from native.core.build_profiles import (
    BuildProfileError,
    MAX_PROFILE_BYTES,
    clear_build_profile_cache,
    compute_content_sha256,
    get_cached_build_profile,
    is_valid_build_id,
    load_build_profile,
    load_build_profile_from_file,
    parse_hex_int,
    resolve_cargo_bay_offsets,
    resolve_cockpit_hud_offsets,
    resolve_location_targeting_offsets,
    validate_profile_dict,
)
from native.hubs.ship_state.bridges.collision import KNOWN_COLLISION_WARNING_POOLS_BY_BUILD
from native.hubs.data_flow.entity_readers import KNOWN_DATA_FLOW_POOLS_BY_BUILD
from native.hubs.data_flow.loadout_readers import KNOWN_LOADOUT_POOLS_BY_BUILD, _MM_IF_VT_BY_BUILD
from native.hubs.data_flow.mission_reader import KNOWN_MISSION_POOLS_BY_BUILD
from native.hubs.data_flow.route_reader import KNOWN_ROUTE_POOLS_BY_BUILD
from native.core.datastore import KNOWN_DATASTORE_PROFILES_BY_BUILD
from native.hubs.ship_state.bridges.docking import KNOWN_SHIP_DOCKING_POOLS_BY_BUILD
from native.core.localisation import KNOWN_LOCALISATION_PROFILES_BY_BUILD
from native.hubs.ship_state.bridges.radar_models import RADAR_VISIBLE_OFFSET_BY_BUILD
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD
from native.hubs.scaleform.focus_manager import _DISPLAY_AS3_VTABLES
from native.hubs.scaleform.memory import _CONTAINER_VTABLE_RVA, _MOVIECLIP_BRIDGE_VTABLE_RVA
from native.hubs.ship_state.bridges.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD
from native.hubs.ship_state.constants import (
    KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD,
    _COCKPIT_HUD_VT_BY_BUILD,
    _COCKPIT_INFO_CTRL_VT_BY_BUILD,
    _HEAT_MGR_VT_BY_BUILD,
    _INFO_BRIDGE_VT_BY_BUILD,
)
from native.core.status import KNOWN_STATUS_PROFILES_BY_BUILD
from native.hubs.ui_root.views import KNOWN_UI_COMPONENT_POOLS_BY_BUILD

BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'
ALT_BUILD = '1' * 64


def _dc_ints(obj) -> dict[str, int]:
    return {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}


def _pool_tuples(entries) -> list[tuple[str, int, int | None, int, int]]:
    return [
        (e.name, e.pool_rva, e.vtable_rva, e.slab_offset, e.instance_offset)
        for e in entries
    ]


class BuildProfilesTests(unittest.TestCase):
    def test_bundled_4502_profile_matches_all_runtime_tables(self) -> None:
        profile = load_build_profile(BUILD_4502)
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(profile.schema_version, 1)
        self.assertEqual(profile.build_id, BUILD_4502)
        self.assertEqual(profile.game_version, '4.5.0.2')

        # Canonical round-trip preserves exact checksum and LF-only bytes on disk.
        raw_roundtrip = json.loads(profile.to_canonical_json())
        self.assertEqual(validate_profile_dict(raw_roundtrip, expected_build_id=BUILD_4502), profile)
        disk_path = ROOT / 'native' / 'core' / 'profiles' / f'{BUILD_4502}.json'
        disk_bytes = disk_path.read_bytes()
        self.assertNotIn(b'\r', disk_bytes)
        self.assertEqual(disk_bytes, profile.to_canonical_json().encode('utf-8'))

        # Singletons parity
        self.assertEqual(profile.singletons, KNOWN_SINGLETON_VTABLES_BY_BUILD[BUILD_4502])

        # All 6 pool tables parity (59 total entries on 4.5.0.2)
        expected_pools = {
            'route': KNOWN_ROUTE_POOLS_BY_BUILD[BUILD_4502],
            'mission': KNOWN_MISSION_POOLS_BY_BUILD[BUILD_4502],
            'loadout': KNOWN_LOADOUT_POOLS_BY_BUILD[BUILD_4502],
            'data_flow': KNOWN_DATA_FLOW_POOLS_BY_BUILD[BUILD_4502],
            'ship_component': KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD[BUILD_4502],
            'ui_component': KNOWN_UI_COMPONENT_POOLS_BY_BUILD[BUILD_4502],
        }
        for grp, specs in expected_pools.items():
            with self.subTest(pool_group=grp):
                self.assertEqual(_pool_tuples(profile.pools[grp]), _pool_tuples(specs))

        # Scalars parity
        self.assertEqual(profile.scalars, {
            'radar_visible_offset': RADAR_VISIBLE_OFFSET_BY_BUILD[BUILD_4502],
            'mm_if_vt': _MM_IF_VT_BY_BUILD[BUILD_4502],
            'heat_mgr_vt': _HEAT_MGR_VT_BY_BUILD[BUILD_4502],
            'cockpit_hud_vt': _COCKPIT_HUD_VT_BY_BUILD[BUILD_4502],
            'cockpit_info_ctrl_vt': _COCKPIT_INFO_CTRL_VT_BY_BUILD[BUILD_4502],
            'info_bridge_vt': _INFO_BRIDGE_VT_BY_BUILD[BUILD_4502],
        })

        # Bridges parity
        self.assertEqual(
            profile.bridges['collision_warning_pool'],
            KNOWN_COLLISION_WARNING_POOLS_BY_BUILD[BUILD_4502],
        )
        self.assertEqual(
            profile.bridges['ship_docking_pool'],
            KNOWN_SHIP_DOCKING_POOLS_BY_BUILD[BUILD_4502],
        )
        self.assertEqual(profile.bridges['sensor_recipes'], KNOWN_SENSOR_RECIPES_BY_BUILD[BUILD_4502])
        self.assertEqual(profile.bridges['datastore'], _dc_ints(KNOWN_DATASTORE_PROFILES_BY_BUILD[BUILD_4502]))
        self.assertEqual(profile.bridges['status'], _dc_ints(KNOWN_STATUS_PROFILES_BY_BUILD[BUILD_4502]))
        self.assertEqual(profile.bridges['localisation'], _dc_ints(KNOWN_LOCALISATION_PROFILES_BY_BUILD[BUILD_4502]))

        # Scaleform vtables parity
        self.assertEqual(profile.scaleform_vtables['ScaleformContainer'], _CONTAINER_VTABLE_RVA)
        self.assertEqual(profile.scaleform_vtables['ScaleformMovieClipBridge'], _MOVIECLIP_BRIDGE_VTABLE_RVA)
        self.assertEqual(profile.scaleform_vtables['display_as3_vtables'], _DISPLAY_AS3_VTABLES)
        self.assertEqual(profile.scaleform_vtables['as3_traits_vtable'], 0x04EAA590)

        # Unified scaleform_profile parity
        from native.hubs.scaleform import constants as sc
        sf_resolved = sc.resolve_scaleform_profile(BUILD_4502)
        self.assertIsNotNone(sf_resolved)
        assert sf_resolved is not None
        self.assertEqual(profile.scaleform_profile['image_size'], sc.IMAGE_SIZE)
        self.assertEqual(dict(profile.scaleform_profile['vt']), sc.VT)
        self.assertEqual(dict(profile.scaleform_profile['focus_domain_vt']), sc.FOCUS_DOMAIN_VT)
        self.assertEqual(profile.scaleform_profile['component_vtable_rvas'], sc.COMPONENT_VTABLE_RVAS)
        self.assertEqual(profile.scaleform_profile['display_as3_vtables'], sc.DISPLAY_AS3_VTABLES)
        self.assertEqual(sf_resolved.registry_rva, sc.REGISTRY_RVA)
        self.assertEqual(sf_resolved.callback_rva, sc.CALLBACK_RVA)

        # PE64-verified 4.5.0.2 inner struct offsets
        self.assertEqual(profile.struct_offsets['radar_visible_offset'], 0x2F0)
        self.assertEqual(profile.struct_offsets['route_sentinel_offset'], 0x180)
        self.assertEqual(profile.struct_offsets['cargo_bay'], {
            'cap_rel_58': 0x2D8,
            'entry_stride': 0x60,
            'iface_58_vtable': 0x53BE290,
            'mass_rel_58': 0x2E8,
            'mission_id': 0x28,
            'name_ptr': 0x18,
            'primary_vtable': 0x53BE150,
            'used_rel_58': 0x2DC,
            'vec_count': 0x428,
            'vec_data': 0x430,
        })
        self.assertEqual(profile.struct_offsets['location_targeting'], {
            'iface_58_vtable': 0x53F3298,
            'locked_id_rel_58': 0x3AC,
            'lt_type_off': 0x188,
            'map_buf_rel_58': 0x2F0,
            'map_cap_rel_58': 0x2E8,
            'map_count_rel_58': 0x2E0,
            'primary_vtable': 0x53F3158,
        })
        self.assertEqual(profile.struct_offsets['cockpit_hud'], {
            'compass_mode_off': 0x1294,
            'cruise_approach_off': 0x1440,
            'cruise_dist_max_off': 0x1320,
            'cruise_dist_min_off': 0x1300,
            'cruise_dist_off': 0x1380,
            'cruise_speed_max_off': 0x1340,
            'cruise_speed_off': 0x13A0,
            'lts_ptr_off': 0x278,
            'read_size': 0x1460,
            'safe_disengage_off': 0x1420,
            'target_dist_str_off': 0xEA0,
            'target_name_off': 0xE78,
            'target_system_off': 0xE80,
            'target_type_token_off': 0xEB0,
        })
        sm_offsets = profile.struct_offsets['status_manager']
        self.assertEqual(sm_offsets, {
            'altitude_f32': 0x110,
            'balance_i64': 0x100,
            'cargo_f32': 0x120,
            'dirty_u8': 0x8C,
            'elapsed_f32': 0x88,
            'fire_group_i32': 0xD0,
            'flags_base': 0x98,
            'fuel_main_f32': 0x118,
            'fuel_reservoir_f32': 0x11C,
            'gravity_f32': 0x124,
            'gui_focus_i32': 0xE0,
            'heading_i32': 0x138,
            'health_f32': 0x12C,
            'latitude_f32': 0x108,
            'legal_state_i32': 0x13C,
            'longitude_f32': 0x10C,
            'oxygen_f32': 0x128,
            'pips_i32': 0xD4,
            'planet_radius_f32': 0x114,
            'temperature_f32': 0x130,
        })
        self.assertNotEqual(sm_offsets['altitude_f32'], 0x134)

    def test_helpers_and_invalid_inputs_fail_closed(self) -> None:
        self.assertTrue(is_valid_build_id(BUILD_4502))
        for bad_bid in ('', None, 123, BUILD_4502.upper(), BUILD_4502[:-1], 'g' * 64, BUILD_4502 + '\n'):
            self.assertFalse(is_valid_build_id(bad_bid))
            self.assertIsNone(load_build_profile(bad_bid))  # type: ignore[arg-type]

        self.assertIsNone(load_build_profile('0' * 64))
        self.assertEqual(parse_hex_int('0x2f0', field='x'), 0x2F0)
        for bad_hex in ('2f0', '-0x10', '0xZZ', 0x2F0, True, None, '', '0x2f0\n', '0x' + 'f' * 17):
            with self.subTest(bad_hex=bad_hex):
                with self.assertRaises(BuildProfileError):
                    parse_hex_int(bad_hex, field='x')

    def test_schema_checksum_and_size_validation(self) -> None:
        base_profile = load_build_profile(BUILD_4502)
        assert base_profile is not None
        base_dict = base_profile.to_dict()

        # Tampered value without updating checksum
        tampered = copy.deepcopy(base_dict)
        tampered['scalars']['radar_visible_offset'] = '0x2d0'
        with self.assertRaisesRegex(BuildProfileError, 'content_sha256_mismatch'):
            validate_profile_dict(tampered)

        # Unsupported schema_version
        for bad_ver in (2, 0, True, '1'):
            doc = copy.deepcopy(base_dict)
            doc['schema_version'] = bad_ver
            doc['content_sha256'] = compute_content_sha256(doc)
            with self.assertRaisesRegex(BuildProfileError, 'unsupported_schema_version'):
                validate_profile_dict(doc)

        # Expected build_id mismatch
        with self.assertRaisesRegex(BuildProfileError, 'build_id_mismatch'):
            validate_profile_dict(base_dict, expected_build_id=ALT_BUILD)

        # Missing required section
        missing_sec = copy.deepcopy(base_dict)
        del missing_sec['struct_offsets']
        missing_sec['content_sha256'] = compute_content_sha256(missing_sec)
        with self.assertRaisesRegex(BuildProfileError, 'missing_section'):
            validate_profile_dict(missing_sec)

        # Missing required pool group
        missing_grp = copy.deepcopy(base_dict)
        del missing_grp['pools']['route']
        missing_grp['content_sha256'] = compute_content_sha256(missing_grp)
        with self.assertRaisesRegex(BuildProfileError, 'missing_pool_group'):
            validate_profile_dict(missing_grp)

        # Unexpected top-level key
        extra_top = copy.deepcopy(base_dict)
        extra_top['unexpected'] = 'x'
        extra_top['content_sha256'] = compute_content_sha256(extra_top)
        with self.assertRaisesRegex(BuildProfileError, 'unexpected_top_level_key'):
            validate_profile_dict(extra_top)

        # Unexpected PoolEntry key
        extra_pool = copy.deepcopy(base_dict)
        extra_pool['pools']['route'][0]['extra_field'] = '0x1'
        extra_pool['content_sha256'] = compute_content_sha256(extra_pool)
        with self.assertRaisesRegex(BuildProfileError, 'unexpected_pool_entry_key'):
            validate_profile_dict(extra_pool)

        # Duplicate pool name within the same group
        dup_pool = copy.deepcopy(base_dict)
        dup_pool['pools']['route'].append(copy.deepcopy(dup_pool['pools']['route'][0]))
        dup_pool['content_sha256'] = compute_content_sha256(dup_pool)
        with self.assertRaisesRegex(BuildProfileError, 'duplicate_pool_name'):
            validate_profile_dict(dup_pool)

        # Missing explicit vtable_rva key on PoolEntry
        no_vt_pool = copy.deepcopy(base_dict)
        del no_vt_pool['pools']['route'][0]['vtable_rva']
        no_vt_pool['content_sha256'] = compute_content_sha256(no_vt_pool)
        with self.assertRaisesRegex(BuildProfileError, 'missing_pool_vtable_rva'):
            validate_profile_dict(no_vt_pool)

        # Deep immutability & cache lifecycle
        clear_build_profile_cache()
        cached_a = get_cached_build_profile(BUILD_4502)
        cached_b = get_cached_build_profile(BUILD_4502)
        self.assertIsNotNone(cached_a)
        self.assertIs(cached_a, cached_b)
        assert cached_a is not None
        with self.assertRaises(TypeError):
            cached_a.singletons['X'] = 1  # type: ignore[index]
        with self.assertRaises(TypeError):
            cached_a.struct_offsets['cargo_bay']['cap_rel_58'] = 0  # type: ignore[index]
        with self.assertRaises(TypeError):
            cached_a.scaleform_profile['vt']['container'] = 0  # type: ignore[index]
        clear_build_profile_cache()
        self.assertIsNone(resolve_cargo_bay_offsets('0' * 64))
        self.assertIsNone(resolve_location_targeting_offsets('0' * 64))

        # Inconsistent duplicated radar_visible_offset
        inconsistent = copy.deepcopy(base_dict)
        inconsistent['struct_offsets']['radar_visible_offset'] = '0x2d0'
        inconsistent['content_sha256'] = compute_content_sha256(inconsistent)
        with self.assertRaisesRegex(BuildProfileError, 'inconsistent_radar_visible_offset'):
            validate_profile_dict(inconsistent)

        # Missing or inconsistent scaleform_profile fields fail closed
        missing_sf_field = copy.deepcopy(base_dict)
        del missing_sf_field['scaleform_profile']['registry_rva']
        missing_sf_field['content_sha256'] = compute_content_sha256(missing_sf_field)
        with self.assertRaisesRegex(BuildProfileError, 'missing_scaleform_profile_field'):
            validate_profile_dict(missing_sf_field)

        extra_sf_key = copy.deepcopy(base_dict)
        extra_sf_key['scaleform_profile']['bogus'] = '0x1'
        extra_sf_key['content_sha256'] = compute_content_sha256(extra_sf_key)
        with self.assertRaisesRegex(BuildProfileError, 'unexpected_scaleform_profile_key'):
            validate_profile_dict(extra_sf_key)

        inconsistent_sf = copy.deepcopy(base_dict)
        inconsistent_sf['scaleform_profile']['vt']['container'] = '0x123456'
        inconsistent_sf['content_sha256'] = compute_content_sha256(inconsistent_sf)
        with self.assertRaisesRegex(BuildProfileError, 'inconsistent_scaleform_profile:ScaleformContainer'):
            validate_profile_dict(inconsistent_sf)

        inconsistent_res = copy.deepcopy(base_dict)
        inconsistent_res['scaleform_profile']['resource_vtable_rva'] = '0x123456'
        inconsistent_res['content_sha256'] = compute_content_sha256(inconsistent_res)
        with self.assertRaisesRegex(BuildProfileError, 'inconsistent_scaleform_profile:resource_vtable_rva'):
            validate_profile_dict(inconsistent_res)

        # Deeply nested struct_offsets rejected cleanly instead of RecursionError
        nested: object = '0x1'
        for _ in range(20):
            nested = {'a': nested}
        too_deep = copy.deepcopy(base_dict)
        too_deep['struct_offsets']['deep'] = nested
        too_deep['content_sha256'] = compute_content_sha256(too_deep)
        with self.assertRaisesRegex(BuildProfileError, 'nesting_too_deep'):
            validate_profile_dict(too_deep)

        # Non-standard JSON float constant rejected during hashing
        nan_doc = copy.deepcopy(base_dict)
        nan_doc['game_version'] = float('nan')
        with self.assertRaisesRegex(BuildProfileError, 'unhashable_profile_payload'):
            compute_content_sha256(nan_doc)

        # Malformed JSON, NaN/Infinity constants, extreme nesting, and oversized file
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            bad_json = tdir / f'{BUILD_4502}.json'
            bad_json.write_text('{not json', encoding='utf-8')
            with self.assertRaisesRegex(BuildProfileError, 'malformed_profile_json'):
                load_build_profile_from_file(bad_json, expected_build_id=BUILD_4502)

            nan_json = tdir / f'{BUILD_4502}.json'
            nan_json.write_text('{"schema_version": 1, "bad": NaN}', encoding='utf-8')
            with self.assertRaisesRegex(BuildProfileError, 'invalid_json_constant'):
                load_build_profile_from_file(nan_json, expected_build_id=BUILD_4502)

            inf_json = tdir / f'{BUILD_4502}.json'
            inf_json.write_text('{"schema_version": 1, "bad": Infinity}', encoding='utf-8')
            with self.assertRaisesRegex(BuildProfileError, 'invalid_json_constant'):
                load_build_profile_from_file(inf_json, expected_build_id=BUILD_4502)

            rec_json = tdir / f'{BUILD_4502}.json'
            rec_json.write_text('[' * 2000 + ']' * 2000, encoding='utf-8')
            with self.assertRaisesRegex(BuildProfileError, 'malformed_profile_json'):
                load_build_profile_from_file(rec_json, expected_build_id=BUILD_4502)

            oversized = tdir / f'{ALT_BUILD}.json'
            oversized.write_bytes(b' ' * (MAX_PROFILE_BYTES + 1))
            with self.assertRaisesRegex(BuildProfileError, 'invalid_profile_size'):
                load_build_profile_from_file(oversized, expected_build_id=ALT_BUILD)

    def test_overlay_override_and_corrupt_overlay_fallback(self) -> None:
        base_profile = load_build_profile(BUILD_4502)
        assert base_profile is not None
        with tempfile.TemporaryDirectory() as tmp:
            overlay = Path(tmp)
            ov_path = overlay / f'{BUILD_4502}.json'

            # Valid overlay takes precedence over bundled profile.
            modified = base_profile.to_dict()
            modified['game_version'] = '4.5.0.2-overlay'
            modified['content_sha256'] = compute_content_sha256(modified)
            ov_path.write_text(json.dumps(modified), encoding='utf-8')
            loaded = load_build_profile(BUILD_4502, overlay_dir=overlay)
            assert loaded is not None
            self.assertEqual(loaded.game_version, '4.5.0.2-overlay')

            # Corrupted overlay is rejected with warning and falls back to verified bundled profile.
            modified['scalars']['radar_visible_offset'] = '0x999'
            ov_path.write_text(json.dumps(modified), encoding='utf-8')
            with self.assertLogs('native.core.build_profiles', level='WARNING') as cm:
                fallback = load_build_profile(BUILD_4502, overlay_dir=overlay)
            assert fallback is not None
            self.assertEqual(fallback.game_version, '4.5.0.2')
            self.assertEqual(fallback.scalars['radar_visible_offset'], 0x2F0)
            self.assertEqual(len(cm.output), 1)

            # PermissionError from path.is_file() on overlay fails closed and falls back cleanly.
            real_is_file = Path.is_file

            def _deny_overlay(self_path: Path) -> bool:
                if self_path == ov_path:
                    raise PermissionError('access denied')
                return real_is_file(self_path)

            with patch.object(Path, 'is_file', autospec=True, side_effect=_deny_overlay):
                with self.assertRaisesRegex(BuildProfileError, 'unreadable_profile'):
                    load_build_profile_from_file(ov_path, expected_build_id=BUILD_4502)
                with self.assertLogs('native.core.build_profiles', level='WARNING') as perm_cm:
                    perm_fallback = load_build_profile(BUILD_4502, overlay_dir=overlay)
            assert perm_fallback is not None
            self.assertEqual(perm_fallback.game_version, '4.5.0.2')
            self.assertEqual(len(perm_cm.output), 1)

    def test_json_only_new_build_activates_all_resolvers_and_fails_closed_when_tampered(self) -> None:
        from native.core import build_profiles, profile_resolvers as pr
        from native.hubs import build_support
        from native.hubs.data_flow import route_reader
        from native.core.datastore import DataStoreBuildProfile, KNOWN_DATASTORE_PROFILES_BY_BUILD
        from native.core.localisation import KNOWN_LOCALISATION_PROFILES_BY_BUILD, LocalisationBuildProfile
        from native.hubs.ship_state.bridges.radar_models import radar_visible_offset
        from native.hubs.ship_state.bridges.sensor_recipes import resolve_sensor_recipe_for_build
        from native.hubs.ship_state import constants as ship_consts
        from native.core.status import resolve_status_profile_for_build

        json_only_bid = '2' * 64
        base_profile = load_build_profile(BUILD_4502)
        assert base_profile is not None
        doc = base_profile.to_dict()
        doc['build_id'] = json_only_bid
        doc['game_version'] = '9.9.9.9'
        doc['scalars']['radar_visible_offset'] = '0x2d0'
        doc['struct_offsets']['radar_visible_offset'] = '0x2d0'
        doc['struct_offsets']['route_sentinel_offset'] = '0x190'
        doc['scalars']['mm_if_vt'] = '0x5659999'
        doc['singletons']['RadarRenderSystem'] = '0x55abfff'
        doc['content_sha256'] = compute_content_sha256(doc)

        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            pfile = pdir / f'{json_only_bid}.json'
            pfile.write_text(json.dumps(doc), encoding='utf-8')
            with patch.object(build_profiles, 'BUNDLED_PROFILES_DIR', pdir):
                clear_build_profile_cache()
                try:
                    self.assertEqual(pr.resolve_singleton_vtables(json_only_bid)['RadarRenderSystem'], 0x55ABFFF)
                    self.assertEqual(radar_visible_offset(json_only_bid), 0x2D0)
                    self.assertEqual(route_reader.route_sentinel_offset(json_only_bid), 0x190)
                    self.assertEqual(ship_consts.resolve_mm_if_vt(json_only_bid), 0x5659999)
                    self.assertIsNotNone(pr.resolve_collision_warning_pool(json_only_bid))
                    self.assertIsNotNone(pr.resolve_ship_docking_pool(json_only_bid))
                    self.assertIsNotNone(resolve_sensor_recipe_for_build(json_only_bid))
                    self.assertIsNotNone(pr.resolve_datastore_profile(
                        json_only_bid, cls=DataStoreBuildProfile, legacy_map=KNOWN_DATASTORE_PROFILES_BY_BUILD,
                    ))
                    self.assertIsNotNone(pr.resolve_localisation_profile(
                        json_only_bid, cls=LocalisationBuildProfile, legacy_map=KNOWN_LOCALISATION_PROFILES_BY_BUILD,
                    ))
                    self.assertIsNotNone(resolve_status_profile_for_build(json_only_bid))
                    hud_cloned = resolve_cockpit_hud_offsets(json_only_bid)
                    lts_cloned = resolve_location_targeting_offsets(json_only_bid)
                    assert hud_cloned is not None and lts_cloned is not None
                    self.assertEqual(hud_cloned.lts_ptr_off, 0x278)
                    self.assertEqual(hud_cloned.compass_mode_off, 0x1294)
                    self.assertEqual(hud_cloned.read_size, 0x1460)
                    self.assertEqual(lts_cloned.lt_type_off, 0x188)
                    for grp in ('route', 'mission', 'loadout', 'data_flow', 'ship_component', 'ui_component'):
                        self.assertTrue(pr.resolve_pool_specs(json_only_bid, grp), grp)
                    self.assertTrue(build_support.is_native_data_flow_build_supported(json_only_bid))
                    from native.hubs.scaleform.constants import resolve_scaleform_profile
                    self.assertIsNotNone(resolve_scaleform_profile(json_only_bid))
                    feats = build_support.supported_features(json_only_bid)
                    self.assertEqual(
                        feats,
                        frozenset({'menus', 'radar', 'contacts', 'docking', 'collision', 'ship_readouts', 'live_data'}),
                    )
                    # Unknown build still fails closed completely
                    self.assertEqual(build_support.supported_features('0' * 64), frozenset())
                    self.assertFalse(build_support.is_native_data_flow_build_supported('0' * 64))
                    self.assertIsNone(resolve_cockpit_hud_offsets('0' * 64))
                    self.assertIsNone(resolve_scaleform_profile('0' * 64))

                    # Tampering the JSON fails closed across all resolvers
                    doc['scalars']['radar_visible_offset'] = '0x2e0'
                    pfile.write_text(json.dumps(doc), encoding='utf-8')
                    clear_build_profile_cache()
                    with self.assertLogs('native.core.build_profiles', level='WARNING'):
                        self.assertIsNone(radar_visible_offset(json_only_bid))
                    self.assertIsNone(resolve_cockpit_hud_offsets(json_only_bid))
                    self.assertIsNone(resolve_location_targeting_offsets(json_only_bid))
                    self.assertIsNone(resolve_scaleform_profile(json_only_bid))
                    self.assertEqual(build_support.supported_features(json_only_bid), frozenset())
                finally:
                    clear_build_profile_cache()

    def test_patch_dict_override_still_takes_precedence_over_bundled_profile(self) -> None:
        from native.hubs.ship_state.bridges.radar_models import radar_visible_offset

        with patch.dict(RADAR_VISIBLE_OFFSET_BY_BUILD, {BUILD_4502: 0x2A0}):
            self.assertEqual(radar_visible_offset(BUILD_4502), 0x2A0)
        self.assertEqual(radar_visible_offset(BUILD_4502), 0x2F0)

    def test_cargo_bay_stolen_offset_fails_closed_when_omitted_and_honors_explicit(self) -> None:
        base = load_build_profile(BUILD_4502)
        assert base is not None
        # 4.5.0.2 profile omits stolen -> must NOT extrapolate 0x38.
        cb_4502 = resolve_cargo_bay_offsets(BUILD_4502)
        assert cb_4502 is not None
        self.assertIsNone(cb_4502.stolen_off)

        # Explicit valid stolen offset is honoured.
        doc = copy.deepcopy(base.to_dict())
        doc['struct_offsets']['cargo_bay']['stolen'] = '0x3c'
        doc['content_sha256'] = compute_content_sha256(doc)
        prof_ok = validate_profile_dict(doc, expected_build_id=BUILD_4502)
        cb_ok = resolve_cargo_bay_offsets(BUILD_4502, profile=prof_ok)
        assert cb_ok is not None
        self.assertEqual(cb_ok.stolen_off, 0x3C)

        # Invalid explicit stolen offset (>= entry_stride) fails closed.
        doc_bad = copy.deepcopy(base.to_dict())
        doc_bad['struct_offsets']['cargo_bay']['stolen'] = '0x60'
        doc_bad['content_sha256'] = compute_content_sha256(doc_bad)
        prof_bad = validate_profile_dict(doc_bad, expected_build_id=BUILD_4502)
        self.assertIsNone(resolve_cargo_bay_offsets(BUILD_4502, profile=prof_bad))

        # Partial profile with valid stolen offset and missing entry_stride fails closed (no TypeError).
        doc_partial = copy.deepcopy(base.to_dict())
        doc_partial['struct_offsets']['cargo_bay']['stolen'] = '0x38'
        del doc_partial['struct_offsets']['cargo_bay']['entry_stride']
        doc_partial['content_sha256'] = compute_content_sha256(doc_partial)
        prof_partial = validate_profile_dict(doc_partial, expected_build_id=BUILD_4502)
        self.assertIsNone(resolve_cargo_bay_offsets(BUILD_4502, profile=prof_partial))

    def test_location_targeting_lt_type_off_collector_span_bounds(self) -> None:
        base = load_build_profile(BUILD_4502)
        assert base is not None

        # 0x23C + 4 == 0x240 collector span upper bound -> accepted
        doc_max = copy.deepcopy(base.to_dict())
        doc_max['struct_offsets']['location_targeting']['lt_type_off'] = '0x23c'
        doc_max['content_sha256'] = compute_content_sha256(doc_max)
        prof_max = validate_profile_dict(doc_max, expected_build_id=BUILD_4502)
        lts_max = resolve_location_targeting_offsets(BUILD_4502, profile=prof_max)
        assert lts_max is not None
        self.assertEqual(lts_max.lt_type_off, 0x23C)

        # 0x23D (> 0x23C) and 0x0 (<= 0) -> fail closed (None)
        for bad_off in ('0x23d', '0x0'):
            with self.subTest(lt_type_off=bad_off):
                doc_bad = copy.deepcopy(base.to_dict())
                doc_bad['struct_offsets']['location_targeting']['lt_type_off'] = bad_off
                doc_bad['content_sha256'] = compute_content_sha256(doc_bad)
                prof_bad = validate_profile_dict(doc_bad, expected_build_id=BUILD_4502)
                self.assertIsNone(resolve_location_targeting_offsets(BUILD_4502, profile=prof_bad))

    def test_status_manager_gravity_and_temperature_fail_closed(self) -> None:
        from native.core.status import resolve_status_manager_offsets

        base = load_build_profile(BUILD_4502)
        assert base is not None
        sm_ok = resolve_status_manager_offsets(BUILD_4502, profile=base)
        assert sm_ok is not None
        self.assertEqual(sm_ok.gravity_f32, 0x124)
        self.assertEqual(sm_ok.temperature_f32, 0x130)

        # Omitting optional gravity_f32 / temperature_f32 keeps core fields & returns None for those
        doc_omitted = copy.deepcopy(base.to_dict())
        del doc_omitted['struct_offsets']['status_manager']['gravity_f32']
        del doc_omitted['struct_offsets']['status_manager']['temperature_f32']
        doc_omitted['content_sha256'] = compute_content_sha256(doc_omitted)
        sm_omitted = resolve_status_manager_offsets(BUILD_4502, profile=validate_profile_dict(doc_omitted))
        assert sm_omitted is not None
        self.assertIsNone(sm_omitted.gravity_f32)
        self.assertIsNone(sm_omitted.temperature_f32)

        # Invalid field offset (colliding with heading or < 0x08) fails closed
        for key in ('gravity_f32', 'temperature_f32'):
            doc_bad = copy.deepcopy(base.to_dict())
            doc_bad['struct_offsets']['status_manager'][key] = '0x4'
            doc_bad['content_sha256'] = compute_content_sha256(doc_bad)
            self.assertIsNone(resolve_status_manager_offsets(BUILD_4502, profile=validate_profile_dict(doc_bad)))

    def test_humanoid_recipes_resolver_and_build_support_fail_closed(self) -> None:
        from native.core import build_profiles, profile_resolvers as pr
        from native.hubs import build_support
        from native.hubs.humanoid_state.constants import KNOWN_HUMANOID_RECIPES_BY_BUILD, resolve_humanoid_recipe

        # 4.5.0.2 ships live-verified Tier 3 humanoid_recipes (all 4 capability groups).
        rec_4502 = resolve_humanoid_recipe(BUILD_4502)
        self.assertIsNotNone(pr.resolve_humanoid_recipes(BUILD_4502))
        self.assertIsNotNone(rec_4502)
        assert rec_4502 is not None
        self.assertEqual(rec_4502.entity_vtable_rva, 0x51D9720)
        self.assertEqual(rec_4502.navmesh_owner_vtable_rva, 0x51F6BE0)
        self.assertEqual(
            build_support.humanoid_capabilities(BUILD_4502),
            frozenset({'pose', 'targets', 'navmesh', 'physics'}),
        )
        self.assertTrue(build_support.is_humanoid_build_supported(BUILD_4502))

        # Unknown build remains strictly fail-closed.
        self.assertIsNone(pr.resolve_humanoid_recipes(ALT_BUILD))
        self.assertIsNone(resolve_humanoid_recipe(ALT_BUILD))
        self.assertEqual(build_support.humanoid_capabilities(ALT_BUILD), frozenset())
        self.assertFalse(build_support.is_humanoid_build_supported(ALT_BUILD))

        # Legacy acfbf3b2 continues resolving from KNOWN_HUMANOID_RECIPES_BY_BUILD without claiming BuildProfile support.
        acf_bid = next(iter(KNOWN_HUMANOID_RECIPES_BY_BUILD))
        self.assertIsNotNone(resolve_humanoid_recipe(acf_bid))
        self.assertEqual(build_support.humanoid_capabilities(acf_bid), frozenset())

        base = load_build_profile(BUILD_4502)
        assert base is not None
        synth_bid = '3' * 64
        core_map = {
            'humanoid_pool_rva': '0x6033bb0',
            'humanoid_vtable_rva': '0x52ad000',
            'visor_pool_rva': '0x6037000',
            'visor_vtable_rva': '0x52c0000',
            'eye_pool_rva': '0x60349c0',
            'eye_vtable_rva': '0x52b0000',
            'eye_ecs_type_id_rva': '0x6034a90',
            'identity_pool_rva': '0x6035000',
            'identity_vtable_rva': '0x52b4000',
            'conversation_pool_rva': '0x6035800',
            'conversation_vtable_rva': '0x52b4b00',
            'event_interactable_pool_rva': '0x602a000',
            'event_interactable_vtable_rva': '0x5278000',
            'turbolift_pool_rva': '0x603ee00',
            'turbolift_vtable_rva': '0x52c9000',
            'boardable_vessel_pool_rva': '0x606ca00',
            'boardable_vessel_vtable_rva': '0x53e7000',
            'ai_navmesh_pool_rva': '0x6001f00',
            'ai_navmesh_vtable_rva': '0x51f4000',
            'navmesh_locator_pool_rva': '0x6002200',
            'navmesh_locator_vtable_rva': '0x51f5000',
            'entity_vtable_rva': '0x51d9000',
            'entity_interface_to_base_offset': '0x30',
            'xform_type_id_rva': '0x5fcb000',
            'xform_dynamic_vtable_rva': '0x55f5000',
            'xform_static_vtable_rva': '0x55f5b00',
            'xform_static_pos_offset': '0x178',
            'xform_dyn_vel_offset': '0x2b8',
            'humanoid_local_flag_offset': '0x78',
            'eye_matrix_offset': '0x200',
            'identity_name_offset': '0x250',
            'conversation_vendor_type_offset': '0x134',
            'event_primary_tag_offset': '0x140',
            'event_started_tag_offset': '0x150',
            'turbolift_name_offset': '0x1a8',
            'boardable_vessel_owned_offset': '0x2f8',
            'boardable_vessel_trigger_holder_offset': '0x310',
            'boardable_vessel_trigger_volume_offset': '0x0',
            'boardable_vessel_trigger_entity_offset': '0xc8',
            'navmesh_owner_vtable_rva': '0x51f6000',
        }

        doc = copy.deepcopy(base.to_dict())
        doc['build_id'] = synth_bid
        doc['bridges']['humanoid_recipes'] = {
            'core': copy.deepcopy(core_map),
            'xform_dyn_layout': {'mat_off_primary': '0x188', 'mat_off_alt': '0x278', 'mat_flag_off': '0x410'},
        }
        doc['content_sha256'] = compute_content_sha256(doc)
        prof_pose_only = validate_profile_dict(doc, expected_build_id=synth_bid)

        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            pfile = pdir / f'{synth_bid}.json'
            pfile.write_text(prof_pose_only.to_canonical_json(), encoding='utf-8')
            with patch.object(build_profiles, 'BUNDLED_PROFILES_DIR', pdir):
                clear_build_profile_cache()
                try:
                    rec = resolve_humanoid_recipe(synth_bid)
                    assert rec is not None
                    self.assertEqual(rec.eye_ecs_type_id_rva, 0x6034A90)
                    self.assertIsNotNone(rec.xform_dyn_layout)
                    self.assertIsNone(rec.turbolift_button_layout)
                    self.assertIsNone(rec.navmesh_layout)
                    self.assertIsNone(rec.physics_layout)
                    self.assertEqual(build_support.humanoid_capabilities(synth_bid), frozenset({'pose', 'targets'}))
                    self.assertTrue(build_support.is_humanoid_build_supported(synth_bid))

                    # Core without xform_dyn_layout keeps pose/targets fail-closed.
                    doc_no_xf = copy.deepcopy(doc)
                    del doc_no_xf['bridges']['humanoid_recipes']['xform_dyn_layout']
                    doc_no_xf['content_sha256'] = compute_content_sha256(doc_no_xf)
                    pfile.write_text(
                        validate_profile_dict(doc_no_xf, expected_build_id=synth_bid).to_canonical_json(),
                        encoding='utf-8',
                    )
                    clear_build_profile_cache()
                    rec_no_xf = resolve_humanoid_recipe(synth_bid)
                    assert rec_no_xf is not None
                    self.assertIsNone(rec_no_xf.xform_dyn_layout)
                    self.assertEqual(build_support.humanoid_capabilities(synth_bid), frozenset())
                    self.assertFalse(build_support.is_humanoid_build_supported(synth_bid))

                    # Partial/invalid optional sub-map rejects humanoid_recipes cleanly.
                    doc_bad_opt = copy.deepcopy(doc)
                    doc_bad_opt['bridges']['humanoid_recipes']['navmesh_layout'] = {'dt_mesh_tile_size': '0x68'}
                    doc_bad_opt['content_sha256'] = compute_content_sha256(doc_bad_opt)
                    pfile.write_text(
                        validate_profile_dict(doc_bad_opt, expected_build_id=synth_bid).to_canonical_json(),
                        encoding='utf-8',
                    )
                    clear_build_profile_cache()
                    self.assertIsNone(pr.resolve_humanoid_recipes(synth_bid))
                    self.assertIsNone(resolve_humanoid_recipe(synth_bid))
                    self.assertFalse(build_support.is_humanoid_build_supported(synth_bid))
                finally:
                    clear_build_profile_cache()


if __name__ == '__main__':
    unittest.main()
