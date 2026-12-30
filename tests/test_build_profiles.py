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
    BodyPhysicsOffsets,
    BuildProfileError,
    MAX_PROFILE_BYTES,
    SystemRingOffsets,
    clear_build_profile_cache,
    compute_content_sha256,
    get_cached_build_profile,
    is_valid_build_id,
    load_build_profile,
    load_build_profile_from_file,
    parse_hex_int,
    resolve_body_physics_offsets,
    resolve_cargo_bay_offsets,
    resolve_cockpit_hud_offsets,
    resolve_location_targeting_offsets,
    resolve_system_ring_offsets,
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
            'gui_focus_i32': 0xE0,
            'heading_i32': 0x138,
            'health_f32': 0x12C,
            'latitude_f32': 0x108,
            'legal_state_i32': 0x13C,
            'longitude_f32': 0x10C,
            'oxygen_f32': 0x128,
            'pips_i32': 0xD4,
            'planet_radius_f32': 0x114,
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
        clear_build_profile_cache()
        self.assertIsNone(resolve_cargo_bay_offsets('0' * 64))
        self.assertIsNone(resolve_location_targeting_offsets('0' * 64))

        # Inconsistent duplicated radar_visible_offset
        inconsistent = copy.deepcopy(base_dict)
        inconsistent['struct_offsets']['radar_visible_offset'] = '0x2d0'
        inconsistent['content_sha256'] = compute_content_sha256(inconsistent)
        with self.assertRaisesRegex(BuildProfileError, 'inconsistent_radar_visible_offset'):
            validate_profile_dict(inconsistent)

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
                    feats = build_support.supported_features(json_only_bid)
                    self.assertEqual(
                        feats,
                        frozenset({'radar', 'contacts', 'docking', 'collision', 'ship_readouts', 'live_data'}),
                    )
                    # Unknown build still fails closed completely
                    self.assertEqual(build_support.supported_features('0' * 64), frozenset())
                    self.assertFalse(build_support.is_native_data_flow_build_supported('0' * 64))
                    self.assertIsNone(resolve_cockpit_hud_offsets('0' * 64))

                    # Tampering the JSON fails closed across all resolvers
                    doc['scalars']['radar_visible_offset'] = '0x2e0'
                    pfile.write_text(json.dumps(doc), encoding='utf-8')
                    clear_build_profile_cache()
                    with self.assertLogs('native.core.build_profiles', level='WARNING'):
                        self.assertIsNone(radar_visible_offset(json_only_bid))
                    self.assertIsNone(resolve_cockpit_hud_offsets(json_only_bid))
                    self.assertIsNone(resolve_location_targeting_offsets(json_only_bid))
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

    def test_body_physics_and_system_ring_offsets_resolve_4502_and_fail_closed(self) -> None:
        from native.core import build_profiles
        from native.hubs.ship_state.constants import _COMPONENT_SUBSPANS

        bp = resolve_body_physics_offsets(BUILD_4502)
        self.assertEqual(
            bp,
            BodyPhysicsOffsets(
                cruise_body_off=0x4E0,
                cruise_body_name_off=0x4E8,
                cruise_body_distance_off=0x4F0,
                cruise_read_size=0x500,
                place_body_id_off=0x140,
                place_axes_off=0x150,
                place_read_size=0x1C8,
                body_id_off=0x18,
                body_id_shift=0x37,
                planet_body_vt_rva=0x55F77B8,
                planet_radius_off=0x710,
                star_body_vt_rva=0x55F7738,
                star_radius_off=0x428,
            ),
        )

        sr = resolve_system_ring_offsets(BUILD_4502)
        self.assertEqual(
            sr,
            SystemRingOffsets(
                sensor_vtable_rva=0x55C8C00,
                own_xform_off=0x3F0,
                model_ptr_off=0xB40,
                model_system_addr_off=0x258,
                model_body_count_off=0x380,
                places_off=0x388,
                places_stride=0x180,
                place_axes_off=0x100,
                place_normal_off=0x120,
                place_axes_size=0x38,
                place_pos_off=0x160,
                descriptions_count_off=0x3A0,
                descriptions_off=0x3A8,
                desc_entry_size=0x10,
                desc_entry_ptr_off=0x8,
                desc_read_size=0x30,
                desc_body_id_off=0x18,
                desc_kind_off=0x20,
                desc_name_off=0x28,
                ring_kind_code=0x3,
                ring_inner_off=0x450,
                ring_outer_off=0x470,
                ring_read_limit=0x800,
            ),
        )

        # Component subspan bounds match resolver contract
        self.assertEqual(_COMPONENT_SUBSPANS['CruiseModeComponent'], (0x500, ((0x00, 0x40), (0x4E0, 0x18))))
        self.assertEqual(_COMPONENT_SUBSPANS['SpaceLocationComponent'], (0x1C8, ((0x00, 0x40), (0x140, 0x88))))

        # Legacy ed5a8f8c, unknown, and invalid build IDs fail closed
        legacy_ed5a = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
        for bad_bid in (legacy_ed5a, '0' * 64, '', None, BUILD_4502.upper()):
            with self.subTest(bad_build=bad_bid):
                self.assertIsNone(resolve_body_physics_offsets(bad_bid))  # type: ignore[arg-type]
                self.assertIsNone(resolve_system_ring_offsets(bad_bid))  # type: ignore[arg-type]

        # Tampered content_sha256 on disk fails closed across both resolvers
        base = load_build_profile(BUILD_4502)
        assert base is not None
        base_dict = base.to_dict()
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            tampered_bid = '3' * 64
            tampered_doc = copy.deepcopy(base_dict)
            tampered_doc['build_id'] = tampered_bid
            tampered_doc['content_sha256'] = compute_content_sha256(tampered_doc)
            tampered_doc['struct_offsets']['body_physics']['planet_radius_off'] = '0x720'
            (pdir / f'{tampered_bid}.json').write_text(json.dumps(tampered_doc), encoding='utf-8')
            with patch.object(build_profiles, 'BUNDLED_PROFILES_DIR', pdir):
                clear_build_profile_cache()
                try:
                    with self.assertLogs('native.core.build_profiles', level='WARNING'):
                        self.assertIsNone(resolve_body_physics_offsets(tampered_bid))
                    self.assertIsNone(resolve_system_ring_offsets(tampered_bid))
                finally:
                    clear_build_profile_cache()

        # Non-hex leaves in body_physics / system_rings rejected by validate_profile_dict
        for bad_val in ('<d', 0x710, True, None):
            doc_bad_hex = copy.deepcopy(base_dict)
            doc_bad_hex['struct_offsets']['body_physics']['planet_radius_off'] = bad_val
            doc_bad_hex['content_sha256'] = compute_content_sha256(doc_bad_hex)
            with self.assertRaisesRegex(BuildProfileError, 'invalid_hex'):
                validate_profile_dict(doc_bad_hex, expected_build_id=BUILD_4502)

        # Partial or out-of-bounds body_physics / system_rings fail closed
        doc_no_bp = copy.deepcopy(base_dict)
        del doc_no_bp['struct_offsets']['body_physics']
        doc_no_bp['content_sha256'] = compute_content_sha256(doc_no_bp)
        self.assertIsNone(resolve_body_physics_offsets(BUILD_4502, profile=validate_profile_dict(doc_no_bp)))

        doc_oob_bp = copy.deepcopy(base_dict)
        doc_oob_bp['struct_offsets']['body_physics']['cruise_body_distance_off'] = '0x4fc'
        doc_oob_bp['content_sha256'] = compute_content_sha256(doc_oob_bp)
        self.assertIsNone(resolve_body_physics_offsets(BUILD_4502, profile=validate_profile_dict(doc_oob_bp)))

        doc_oob_place = copy.deepcopy(base_dict)
        doc_oob_place['struct_offsets']['body_physics']['place_read_size'] = '0x1a0'
        doc_oob_place['content_sha256'] = compute_content_sha256(doc_oob_place)
        self.assertIsNone(resolve_body_physics_offsets(BUILD_4502, profile=validate_profile_dict(doc_oob_place)))

        doc_no_sr = copy.deepcopy(base_dict)
        del doc_no_sr['struct_offsets']['system_rings']
        doc_no_sr['content_sha256'] = compute_content_sha256(doc_no_sr)
        self.assertIsNone(resolve_system_ring_offsets(BUILD_4502, profile=validate_profile_dict(doc_no_sr)))

        doc_oob_sr = copy.deepcopy(base_dict)
        doc_oob_sr['struct_offsets']['system_rings']['ring_outer_off'] = '0x7fc'
        doc_oob_sr['content_sha256'] = compute_content_sha256(doc_oob_sr)
        self.assertIsNone(resolve_system_ring_offsets(BUILD_4502, profile=validate_profile_dict(doc_oob_sr)))


if __name__ == '__main__':
    unittest.main()
