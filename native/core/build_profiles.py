"""Versioned, checksum-verified BuildProfile schema and fail-closed JSON loader.

Provides a single declarative data contract for verified per-build memory
offsets keyed strictly by exact 64-character lowercase ``EliteDangerous64.exe``
SHA-256 build IDs. Unknown builds, malformed JSON, unsupported schema versions,
invalid hex values, oversized files, and checksum mismatches fail closed.
"""
from __future__ import annotations

from dataclasses import dataclass
import functools
import hashlib
import json
import logging
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Mapping

SCHEMA_VERSION = 1
MAX_PROFILE_BYTES = 256 * 1024
BUNDLED_PROFILES_DIR = Path(__file__).resolve().parent / 'profiles'

_BUILD_ID_RE = re.compile(r'[0-9a-f]{64}')
_HEX_INT_RE = re.compile(r'0x[0-9a-fA-F]{1,16}')
_MAX_NESTING_DEPTH = 16
_REQUIRED_SECTIONS = (
    'singletons',
    'pools',
    'scalars',
    'bridges',
    'scaleform_vtables',
    'scaleform_profile',
    'struct_offsets',
)
_SCALEFORM_VT_KEYS: tuple[str, ...] = (
    'activity',
    'activity_80',
    'activity_a8',
    'wrapper',
    'handle',
    'resource',
    'holder',
    'movie',
    'script_root',
    'container',
    'text',
    'movieclip_bridge',
)
_SCALEFORM_FOCUS_DOMAIN_VT_KEYS: tuple[str, ...] = (
    'file',
    'abc',
    'namespace',
    'domain',
    'class_descriptor',
    'instance_traits',
    'class',
    'class_object_traits',
)
_SCALEFORM_SCALAR_KEYS: tuple[str, ...] = (
    'vt_class',
    'vt_global',
    'vt_global_traits',
    'vt_class_traits',
    'resource_vtable_rva',
    'manager_vtable_rva',
    'button_group_vtable_rva',
    'text_instance_vtable',
    'text_bridge_vtable',
    'vector_object_vtable',
    'vector_storage_vtable',
    'input_callback_interface_vtable',
    'input_callback_registry_vtable',
    'as3_traits_vtable',
    'registry_rva',
    'descriptor_rva',
    'descriptor_vtable_rva',
    'callback_rva',
)
_SCALEFORM_PROFILE_KEYS: frozenset[str] = frozenset({
    'image_size',
    'vt',
    'focus_domain_vt',
    'component_vtable_rvas',
    'display_as3_vtables',
    *_SCALEFORM_SCALAR_KEYS,
})
_ALLOWED_TOP_LEVEL_KEYS = frozenset({
    'schema_version',
    'build_id',
    'game_version',
    'content_sha256',
    *_REQUIRED_SECTIONS,
})
_ALLOWED_POOL_ENTRY_KEYS = frozenset({
    'name',
    'pool_rva',
    'vtable_rva',
    'slab_offset',
    'instance_offset',
})
_REQUIRED_POOL_GROUPS = (
    'route',
    'mission',
    'loadout',
    'data_flow',
    'ship_component',
    'ui_component',
)
_LOGGER = logging.getLogger(__name__)


class BuildProfileError(ValueError):
    """Raised when a BuildProfile payload fails schema or integrity checks."""


@dataclass(frozen=True)
class PoolEntry:
    """Validated JSON representation of a Cobra component pool descriptor."""

    name: str
    pool_rva: int
    vtable_rva: int | None
    slab_offset: int
    instance_offset: int

    def to_dict(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'pool_rva': hex(self.pool_rva),
            'vtable_rva': hex(self.vtable_rva) if self.vtable_rva is not None else None,
            'slab_offset': hex(self.slab_offset),
            'instance_offset': hex(self.instance_offset),
        }


@dataclass(frozen=True)
class BuildProfile:
    """Validated, immutable memory-offset profile for one exact game build."""

    schema_version: int
    build_id: str
    game_version: str | None
    content_sha256: str
    singletons: dict[str, int]
    pools: dict[str, tuple[PoolEntry, ...]]
    scalars: dict[str, int]
    bridges: dict[str, Any]
    scaleform_vtables: dict[str, int | tuple[int, ...]]
    scaleform_profile: dict[str, Any]
    struct_offsets: dict[str, int | dict[str, int]]

    def to_body_dict(self) -> dict[str, Any]:
        """Return canonical JSON-serializable body excluding ``content_sha256``."""
        return {
            'schema_version': self.schema_version,
            'build_id': self.build_id,
            'game_version': self.game_version,
            'singletons': {k: hex(v) for k, v in sorted(self.singletons.items())},
            'pools': {
                grp: [entry.to_dict() for entry in entries]
                for grp, entries in sorted(self.pools.items())
            },
            'scalars': {k: hex(v) for k, v in sorted(self.scalars.items())},
            'bridges': _encode_nested_hex(self.bridges),
            'scaleform_vtables': {
                k: ([hex(x) for x in v] if isinstance(v, tuple) else hex(v))
                for k, v in sorted(self.scaleform_vtables.items())
            },
            'scaleform_profile': _encode_scaleform_profile(self.scaleform_profile),
            'struct_offsets': _encode_nested_hex(self.struct_offsets),
        }

    def to_dict(self) -> dict[str, Any]:
        """Return full profile dictionary including verified ``content_sha256``."""
        body = self.to_body_dict()
        body['content_sha256'] = compute_content_sha256(body)
        return body

    def to_canonical_json(self) -> str:
        """Serialize deterministically for storage and diffing."""
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + '\n'


def is_valid_build_id(build_id: Any) -> bool:
    """Return True iff ``build_id`` is a 64-character lowercase hex SHA-256."""
    return isinstance(build_id, str) and bool(_BUILD_ID_RE.fullmatch(build_id))


def parse_hex_int(value: Any, *, field: str) -> int:
    """Parse a non-negative 64-bit ``0x...`` hexadecimal offset/RVA string strictly."""
    if not isinstance(value, str) or not _HEX_INT_RE.fullmatch(value):
        raise BuildProfileError(f'invalid_hex:{field}')
    return int(value, 16)


def _reject_json_constant(token: str) -> Any:
    raise BuildProfileError(f'invalid_json_constant:{token}')


def compute_content_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over ``payload`` excluding ``content_sha256``."""
    body = {k: v for k, v in payload.items() if k != 'content_sha256'}
    try:
        canonical = json.dumps(
            body,
            sort_keys=True,
            separators=(',', ':'),
            allow_nan=False,
        ).encode('utf-8')
    except (TypeError, ValueError, RecursionError) as exc:
        raise BuildProfileError(f'unhashable_profile_payload:{exc}') from exc
    return hashlib.sha256(canonical).hexdigest()


_LEGACY_BUILD_ED5A = 'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63'
_LEGACY_BUILD_337337 = 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'
_LEGACY_BUILD_AB68 = 'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e'
_SUB_OBJECT_OFFSET = 0x58


@dataclass(frozen=True)
class CargoBayOffsets:
    """Resolved per-build struct offsets for CargoBuckets / CargoBayComponent."""

    cap_off: int
    used_off: int
    mass_off: int
    read_size: int
    vec_count_off: int
    vec_data_off: int
    entry_stride: int
    name_ptr_off: int
    stolen_off: int | None


@dataclass(frozen=True)
class LocationTargetingOffsets:
    """Resolved per-build struct offsets for LocationTargetingSystem."""

    map_count_off: int
    map_cap_off: int
    map_buf_off: int
    locked_id_off: int
    read_size: int
    lt_type_off: int = 0x188


@dataclass(frozen=True)
class CockpitHudOffsets:
    """Resolved per-build struct offsets for CockpitHUD sub-object."""

    lts_ptr_off: int
    target_name_off: int
    target_system_off: int
    target_dist_str_off: int
    target_type_token_off: int
    compass_mode_off: int
    cruise_dist_min_off: int
    cruise_dist_max_off: int
    cruise_speed_max_off: int
    cruise_dist_off: int
    cruise_speed_off: int
    safe_disengage_off: int
    cruise_approach_off: int
    read_size: int

    @property
    def subspans(self) -> tuple[tuple[int, int], ...]:
        return (
            (0x00, 8),
            (self.lts_ptr_off, 8),
            (self.target_name_off, self.target_type_token_off - self.target_name_off + 0x10),
            (self.compass_mode_off, 4),
            (self.cruise_dist_min_off, self.cruise_speed_max_off - self.cruise_dist_min_off + 0x08),
            (self.cruise_dist_off, self.cruise_speed_off - self.cruise_dist_off + 0x08),
            (self.safe_disengage_off, 2),
            (self.cruise_approach_off, 2),
        )


_LEGACY_CARGO_BAY_OFFSETS_BY_BUILD: dict[str, CargoBayOffsets] = {
    _LEGACY_BUILD_ED5A: CargoBayOffsets(
        cap_off=_SUB_OBJECT_OFFSET + 0x288,
        used_off=_SUB_OBJECT_OFFSET + 0x28C,
        mass_off=_SUB_OBJECT_OFFSET + 0x298,
        read_size=0x300,
        vec_count_off=0x3D8,
        vec_data_off=0x3E0,
        entry_stride=0x60,
        name_ptr_off=0x18,
        stolen_off=0x38,
    ),
}

_LEGACY_LOCATION_TARGETING_OFFSETS_BY_BUILD: dict[str, LocationTargetingOffsets] = {
    _LEGACY_BUILD_ED5A: LocationTargetingOffsets(
        map_count_off=_SUB_OBJECT_OFFSET + 0x2C0,
        map_cap_off=_SUB_OBJECT_OFFSET + 0x2C8,
        map_buf_off=_SUB_OBJECT_OFFSET + 0x2D0,
        locked_id_off=_SUB_OBJECT_OFFSET + 0x38C,
        read_size=0x420,
        lt_type_off=0x184,
    ),
}

_LEGACY_COCKPIT_HUD_OFFSETS = CockpitHudOffsets(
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
)

_LEGACY_COCKPIT_HUD_OFFSETS_BY_BUILD: dict[str, CockpitHudOffsets] = {
    _LEGACY_BUILD_ED5A: _LEGACY_COCKPIT_HUD_OFFSETS,
    _LEGACY_BUILD_337337: _LEGACY_COCKPIT_HUD_OFFSETS,
    _LEGACY_BUILD_AB68: _LEGACY_COCKPIT_HUD_OFFSETS,
}


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    return value


def _encode_scaleform_profile(sf: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        'image_size': int(sf['image_size']),
        'vt': {k: hex(v) for k, v in sorted(sf['vt'].items())},
        'focus_domain_vt': {k: hex(v) for k, v in sorted(sf['focus_domain_vt'].items())},
        'component_vtable_rvas': [[hex(off), hex(vt)] for off, vt in sf['component_vtable_rvas']],
        'display_as3_vtables': [hex(x) for x in sf['display_as3_vtables']],
    }
    for k in _SCALEFORM_SCALAR_KEYS:
        out[k] = hex(sf[k])
    return out


def _encode_nested_hex(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return hex(value)
    if isinstance(value, Mapping):
        return {k: _encode_nested_hex(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_encode_nested_hex(v) for v in value]
    raise BuildProfileError(f'unsupported_value_type:{type(value).__name__}')


def _parse_hex_map(raw: Any, *, section: str) -> dict[str, int]:
    if not isinstance(raw, Mapping) or not raw:
        raise BuildProfileError(f'invalid_section:{section}')
    out: dict[str, int] = {}
    for k, v in sorted(raw.items()):
        if not isinstance(k, str) or not k:
            raise BuildProfileError(f'invalid_key:{section}')
        out[k] = parse_hex_int(v, field=f'{section}.{k}')
    return out


def _parse_nested_hex(raw: Any, *, field: str, depth: int = 0) -> Any:
    if depth > _MAX_NESTING_DEPTH:
        raise BuildProfileError(f'nesting_too_deep:{field}')
    if isinstance(raw, Mapping):
        if not raw:
            raise BuildProfileError(f'empty_map:{field}')
        out: dict[str, Any] = {}
        for k, v in sorted(raw.items()):
            if not isinstance(k, str) or not k:
                raise BuildProfileError(f'invalid_key:{field}')
            out[k] = _parse_nested_hex(v, field=f'{field}.{k}', depth=depth + 1)
        return out
    if isinstance(raw, list):
        if not raw:
            raise BuildProfileError(f'empty_list:{field}')
        return tuple(_parse_nested_hex(v, field=f'{field}[]', depth=depth + 1) for v in raw)
    return parse_hex_int(raw, field=field)


def _parse_pools(raw: Any) -> dict[str, tuple[PoolEntry, ...]]:
    if not isinstance(raw, Mapping):
        raise BuildProfileError('invalid_section:pools')
    missing = [g for g in _REQUIRED_POOL_GROUPS if g not in raw]
    if missing:
        raise BuildProfileError(f'missing_pool_group:{missing[0]}')
    out: dict[str, tuple[PoolEntry, ...]] = {}
    for grp, items in sorted(raw.items()):
        if not isinstance(grp, str) or not grp or not isinstance(items, list) or not items:
            raise BuildProfileError(f'invalid_pool_group:{grp}')
        entries: list[PoolEntry] = []
        seen_names: set[str] = set()
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                raise BuildProfileError(f'invalid_pool_entry:{grp}[{idx}]')
            for k in sorted(item.keys()):
                if k not in _ALLOWED_POOL_ENTRY_KEYS:
                    raise BuildProfileError(f'unexpected_pool_entry_key:{grp}[{idx}].{k}')
            name = item.get('name')
            if not isinstance(name, str) or not name:
                raise BuildProfileError(f'invalid_pool_name:{grp}[{idx}]')
            if name in seen_names:
                raise BuildProfileError(f'duplicate_pool_name:{grp}:{name}')
            seen_names.add(name)
            if 'vtable_rva' not in item:
                raise BuildProfileError(f'missing_pool_vtable_rva:{grp}[{idx}]')
            vt_raw = item.get('vtable_rva')
            vtable_rva = (
                None if vt_raw is None
                else parse_hex_int(vt_raw, field=f'pools.{grp}[{idx}].vtable_rva')
            )
            entries.append(PoolEntry(
                name=name,
                pool_rva=parse_hex_int(item.get('pool_rva'), field=f'pools.{grp}[{idx}].pool_rva'),
                vtable_rva=vtable_rva,
                slab_offset=parse_hex_int(item.get('slab_offset'), field=f'pools.{grp}[{idx}].slab_offset'),
                instance_offset=parse_hex_int(
                    item.get('instance_offset'),
                    field=f'pools.{grp}[{idx}].instance_offset',
                ),
            ))
        out[grp] = tuple(entries)
    return out


def _parse_scaleform_vtables(raw: Any) -> dict[str, int | tuple[int, ...]]:
    if not isinstance(raw, Mapping) or not raw:
        raise BuildProfileError('invalid_section:scaleform_vtables')
    out: dict[str, int | tuple[int, ...]] = {}
    for k, v in sorted(raw.items()):
        if not isinstance(k, str) or not k:
            raise BuildProfileError('invalid_key:scaleform_vtables')
        if isinstance(v, list):
            if not v:
                raise BuildProfileError(f'empty_list:scaleform_vtables.{k}')
            out[k] = tuple(parse_hex_int(item, field=f'scaleform_vtables.{k}[]') for item in v)
        else:
            out[k] = parse_hex_int(v, field=f'scaleform_vtables.{k}')
    return out


def _parse_scaleform_profile(
    raw: Any,
    scaleform_vtables: Mapping[str, int | tuple[int, ...]],
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise BuildProfileError('invalid_section:scaleform_profile')
    for k in sorted(raw.keys()):
        if not isinstance(k, str) or k not in _SCALEFORM_PROFILE_KEYS:
            raise BuildProfileError(f'unexpected_scaleform_profile_key:{k}')
    for k in sorted(_SCALEFORM_PROFILE_KEYS):
        if k not in raw:
            raise BuildProfileError(f'missing_scaleform_profile_field:{k}')

    image_size = raw.get('image_size')
    if type(image_size) is not int or image_size <= 0:
        raise BuildProfileError('invalid_scaleform_profile:image_size')

    vt_raw = raw.get('vt')
    if not isinstance(vt_raw, Mapping):
        raise BuildProfileError('invalid_scaleform_profile:vt')
    for k in sorted(vt_raw.keys()):
        if k not in _SCALEFORM_VT_KEYS:
            raise BuildProfileError(f'unexpected_scaleform_profile_vt:{k}')
    vt: dict[str, int] = {}
    for k in _SCALEFORM_VT_KEYS:
        if k not in vt_raw:
            raise BuildProfileError(f'missing_scaleform_profile_vt:{k}')
        vt[k] = parse_hex_int(vt_raw[k], field=f'scaleform_profile.vt.{k}')

    fd_raw = raw.get('focus_domain_vt')
    if not isinstance(fd_raw, Mapping):
        raise BuildProfileError('invalid_scaleform_profile:focus_domain_vt')
    for k in sorted(fd_raw.keys()):
        if k not in _SCALEFORM_FOCUS_DOMAIN_VT_KEYS:
            raise BuildProfileError(f'unexpected_scaleform_profile_focus_domain_vt:{k}')
    focus_domain_vt: dict[str, int] = {}
    for k in _SCALEFORM_FOCUS_DOMAIN_VT_KEYS:
        if k not in fd_raw:
            raise BuildProfileError(f'missing_scaleform_profile_focus_domain_vt:{k}')
        focus_domain_vt[k] = parse_hex_int(fd_raw[k], field=f'scaleform_profile.focus_domain_vt.{k}')

    comp_raw = raw.get('component_vtable_rvas')
    if not isinstance(comp_raw, (list, tuple)) or not comp_raw:
        raise BuildProfileError('invalid_scaleform_profile:component_vtable_rvas')
    comp_pairs: list[tuple[int, int]] = []
    for idx, pair in enumerate(comp_raw):
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise BuildProfileError(f'invalid_component_vtable_pair:{idx}')
        off_i = parse_hex_int(pair[0], field=f'scaleform_profile.component_vtable_rvas[{idx}][0]')
        vt_i = parse_hex_int(pair[1], field=f'scaleform_profile.component_vtable_rvas[{idx}][1]')
        comp_pairs.append((off_i, vt_i))

    disp_raw = raw.get('display_as3_vtables')
    if not isinstance(disp_raw, (list, tuple)) or not disp_raw:
        raise BuildProfileError('invalid_scaleform_profile:display_as3_vtables')
    display_as3_vtables = tuple(
        parse_hex_int(item, field=f'scaleform_profile.display_as3_vtables[{idx}]')
        for idx, item in enumerate(disp_raw)
    )

    out: dict[str, Any] = {
        'image_size': image_size,
        'vt': vt,
        'focus_domain_vt': focus_domain_vt,
        'component_vtable_rvas': tuple(comp_pairs),
        'display_as3_vtables': display_as3_vtables,
    }
    for k in _SCALEFORM_SCALAR_KEYS:
        out[k] = parse_hex_int(raw[k], field=f'scaleform_profile.{k}')

    if vt['resource'] != out['resource_vtable_rva']:
        raise BuildProfileError('inconsistent_scaleform_profile:resource_vtable_rva')

    parity_map = {
        'UIResource': vt['resource'],
        'ScaleformContainer': vt['container'],
        'ScaleformTextField': vt['text'],
        'ScaleformMovieClipBridge': vt['movieclip_bridge'],
        'ScaleformTextBridge': out['text_bridge_vtable'],
        'UIManager': out['manager_vtable_rva'],
        'UIButtonGroup': out['button_group_vtable_rva'],
        'UIInputInterface': out['input_callback_interface_vtable'],
        'UIInputRegistry': out['input_callback_registry_vtable'],
        'as3_traits_vtable': out['as3_traits_vtable'],
    }
    for vt_name, expected_val in parity_map.items():
        if vt_name in scaleform_vtables and scaleform_vtables[vt_name] != expected_val:
            raise BuildProfileError(f'inconsistent_scaleform_profile:{vt_name}')
    if 'display_as3_vtables' in scaleform_vtables:
        if scaleform_vtables['display_as3_vtables'] != display_as3_vtables:
            raise BuildProfileError('inconsistent_scaleform_profile:display_as3_vtables')
    return out


def validate_profile_dict(
    raw: Any,
    *,
    expected_build_id: str | None = None,
) -> BuildProfile:
    """Validate a decoded JSON dictionary into an immutable ``BuildProfile``."""
    if not isinstance(raw, Mapping):
        raise BuildProfileError('profile_not_object')
    for key in sorted(raw.keys()):
        if key not in _ALLOWED_TOP_LEVEL_KEYS:
            raise BuildProfileError(f'unexpected_top_level_key:{key}')
    schema_version = raw.get('schema_version')
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        raise BuildProfileError(f'unsupported_schema_version:{schema_version!r}')
    build_id = raw.get('build_id')
    if not is_valid_build_id(build_id):
        raise BuildProfileError('invalid_build_id')
    if expected_build_id is not None and build_id != expected_build_id:
        raise BuildProfileError('build_id_mismatch')

    game_version = raw.get('game_version')
    if game_version is not None and (not isinstance(game_version, str) or not game_version.strip()):
        raise BuildProfileError('invalid_game_version')

    checksum = raw.get('content_sha256')
    if not is_valid_build_id(checksum):
        raise BuildProfileError('invalid_content_sha256')
    computed = compute_content_sha256(raw)
    if checksum != computed:
        raise BuildProfileError('content_sha256_mismatch')

    for sec in _REQUIRED_SECTIONS:
        if sec not in raw:
            raise BuildProfileError(f'missing_section:{sec}')

    singletons = _parse_hex_map(raw['singletons'], section='singletons')
    pools = _parse_pools(raw['pools'])
    scalars = _parse_hex_map(raw['scalars'], section='scalars')
    bridges = _parse_nested_hex(raw['bridges'], field='bridges')
    if not isinstance(bridges, dict):
        raise BuildProfileError('invalid_section:bridges')
    scaleform_vtables = _parse_scaleform_vtables(raw['scaleform_vtables'])
    scaleform_profile = _parse_scaleform_profile(raw['scaleform_profile'], scaleform_vtables)
    struct_offsets = _parse_nested_hex(raw['struct_offsets'], field='struct_offsets')
    if not isinstance(struct_offsets, dict):
        raise BuildProfileError('invalid_section:struct_offsets')
    if (
        'radar_visible_offset' in scalars
        and 'radar_visible_offset' in struct_offsets
        and scalars['radar_visible_offset'] != struct_offsets['radar_visible_offset']
    ):
        raise BuildProfileError('inconsistent_radar_visible_offset')

    return BuildProfile(
        schema_version=schema_version,
        build_id=build_id,
        game_version=game_version,
        content_sha256=checksum,
        singletons=_freeze_value(singletons),
        pools=_freeze_value(pools),
        scalars=_freeze_value(scalars),
        bridges=_freeze_value(bridges),
        scaleform_vtables=_freeze_value(scaleform_vtables),
        scaleform_profile=_freeze_value(scaleform_profile),
        struct_offsets=_freeze_value(struct_offsets),
    )


def load_build_profile_from_file(
    path: Path,
    *,
    expected_build_id: str | None = None,
) -> BuildProfile:
    """Read, size-check, parse, and validate one ``BuildProfile`` JSON file."""
    try:
        if not path.is_file():
            raise BuildProfileError('profile_not_regular_file')
        with path.open('rb') as fh:
            raw_bytes = fh.read(MAX_PROFILE_BYTES + 1)
    except BuildProfileError:
        raise
    except OSError as exc:
        raise BuildProfileError(f'unreadable_profile:{exc}') from exc
    if len(raw_bytes) <= 0 or len(raw_bytes) > MAX_PROFILE_BYTES:
        raise BuildProfileError(f'invalid_profile_size:{len(raw_bytes)}')
    try:
        text = raw_bytes.decode('utf-8')
        raw = json.loads(text, parse_constant=_reject_json_constant)
    except BuildProfileError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise BuildProfileError(f'malformed_profile_json:{exc}') from exc
    return validate_profile_dict(raw, expected_build_id=expected_build_id)


def load_build_profile(
    build_id: str | None,
    *,
    overlay_dir: Path | None = None,
    bundled_dir: Path | None = None,
) -> BuildProfile | None:
    """Load a verified ``BuildProfile`` for ``build_id``, failing closed on errors.

    Checks ``overlay_dir`` first (if supplied). An invalid or tampered overlay
    file is rejected with a warning and falls back to the verified bundled
    profile (or ``None`` if absent). Unknown builds always return ``None``.
    """
    if not is_valid_build_id(build_id):
        return None
    filename = f'{build_id}.json'
    candidates: list[tuple[str, Path]] = []
    if overlay_dir is not None:
        candidates.append(('overlay', Path(overlay_dir) / filename))
    bdir = BUNDLED_PROFILES_DIR if bundled_dir is None else Path(bundled_dir)
    candidates.append(('bundled', bdir / filename))

    for source, path in candidates:
        try:
            if not path.is_file():
                continue
            return load_build_profile_from_file(path, expected_build_id=build_id)
        except (BuildProfileError, OSError) as exc:
            _LOGGER.warning(
                'Rejected %s BuildProfile (build=%s reason=%s)',
                source,
                build_id[:12],
                exc,
            )
    return None


@functools.lru_cache(maxsize=8)
def _load_bundled_profile_cached(build_id: str) -> BuildProfile | None:
    return load_build_profile(build_id)


def get_cached_build_profile(build_id: str | None) -> BuildProfile | None:
    """Return a cached, deeply immutable bundled ``BuildProfile`` for ``build_id``."""
    if not is_valid_build_id(build_id):
        return None
    return _load_bundled_profile_cached(build_id)


def clear_build_profile_cache() -> None:
    """Clear cached bundled ``BuildProfile`` lookups."""
    _load_bundled_profile_cached.cache_clear()


def _opt_nonneg_int(mapping: Mapping[str, Any], key: str) -> int | None:
    val = mapping.get(key)
    if type(val) is int and val >= 0:
        return val
    return None


def resolve_cargo_bay_offsets(
    build_id: str | None,
    *,
    profile: BuildProfile | None = None,
) -> CargoBayOffsets | None:
    """Resolve verified CargoBuckets/CargoBayComponent offsets for ``build_id``.

    Uses ``profile`` (or cached bundled profile) when present, falls back to the
    explicit legacy ``ed5a8f8c...`` table when no profile exists, and fails closed
    (``None``) on unverified, partial, or unknown builds.
    """
    if profile is None:
        if not is_valid_build_id(build_id):
            return None
        profile = get_cached_build_profile(build_id)
    if profile is not None:
        cb = profile.struct_offsets.get('cargo_bay')
        if not isinstance(cb, Mapping):
            return None
        cap_rel = _opt_nonneg_int(cb, 'cap_rel_58')
        used_rel = _opt_nonneg_int(cb, 'used_rel_58')
        mass_rel = _opt_nonneg_int(cb, 'mass_rel_58')
        vec_count = _opt_nonneg_int(cb, 'vec_count')
        vec_data = _opt_nonneg_int(cb, 'vec_data')
        entry_stride = _opt_nonneg_int(cb, 'entry_stride')
        name_ptr = _opt_nonneg_int(cb, 'name_ptr')
        if None in (cap_rel, used_rel, mass_rel, vec_count, vec_data, entry_stride, name_ptr):
            return None
        assert cap_rel is not None and used_rel is not None and mass_rel is not None
        assert vec_count is not None and vec_data is not None
        assert entry_stride is not None and name_ptr is not None
        if 'stolen' in cb:
            stolen = _opt_nonneg_int(cb, 'stolen')
            if stolen is None or stolen >= entry_stride:
                return None
        else:
            stolen = None
        if vec_data != vec_count + 8 or entry_stride < 0x40 or name_ptr + 8 > entry_stride:
            return None
        cap_off = _SUB_OBJECT_OFFSET + cap_rel
        used_off = _SUB_OBJECT_OFFSET + used_rel
        mass_off = _SUB_OBJECT_OFFSET + mass_rel
        read_size = max(0x300, (max(cap_off, used_off, mass_off) + 4 + 0x1F) & ~0x1F)
        return CargoBayOffsets(
            cap_off=cap_off,
            used_off=used_off,
            mass_off=mass_off,
            read_size=read_size,
            vec_count_off=vec_count,
            vec_data_off=vec_data,
            entry_stride=entry_stride,
            name_ptr_off=name_ptr,
            stolen_off=stolen,
        )
    return _LEGACY_CARGO_BAY_OFFSETS_BY_BUILD.get(build_id) if isinstance(build_id, str) else None


def resolve_location_targeting_offsets(
    build_id: str | None,
    *,
    profile: BuildProfile | None = None,
) -> LocationTargetingOffsets | None:
    """Resolve verified LocationTargetingSystem offsets for ``build_id``.

    Uses ``profile`` (or cached bundled profile) when present, falls back to the
    explicit legacy ``ed5a8f8c...`` table when no profile exists, and fails closed
    (``None``) on unverified, partial, or unknown builds.
    """
    if profile is None:
        if not is_valid_build_id(build_id):
            return None
        profile = get_cached_build_profile(build_id)
    if profile is not None:
        lts = profile.struct_offsets.get('location_targeting')
        if not isinstance(lts, Mapping):
            return None
        cnt_rel = _opt_nonneg_int(lts, 'map_count_rel_58')
        cap_rel = _opt_nonneg_int(lts, 'map_cap_rel_58')
        buf_rel = _opt_nonneg_int(lts, 'map_buf_rel_58')
        lock_rel = _opt_nonneg_int(lts, 'locked_id_rel_58')
        if None in (cnt_rel, cap_rel, buf_rel, lock_rel):
            return None
        assert cnt_rel is not None and cap_rel is not None and buf_rel is not None and lock_rel is not None
        if cap_rel != cnt_rel + 8 or buf_rel != cnt_rel + 16:
            return None
        if 'lt_type_off' in lts:
            lt_type_off = _opt_nonneg_int(lts, 'lt_type_off')
            if lt_type_off is None or lt_type_off <= 0 or lt_type_off + 4 > 0x240:
                return None
        else:
            lt_type_off = 0x188
        cnt_off = _SUB_OBJECT_OFFSET + cnt_rel
        cap_off = _SUB_OBJECT_OFFSET + cap_rel
        buf_off = _SUB_OBJECT_OFFSET + buf_rel
        lock_off = _SUB_OBJECT_OFFSET + lock_rel
        read_size = max(0x420, (max(buf_off + 8, lock_off + 4) + 0x3F) & ~0x1F)
        return LocationTargetingOffsets(
            map_count_off=cnt_off,
            map_cap_off=cap_off,
            map_buf_off=buf_off,
            locked_id_off=lock_off,
            read_size=read_size,
            lt_type_off=lt_type_off,
        )
    return _LEGACY_LOCATION_TARGETING_OFFSETS_BY_BUILD.get(build_id) if isinstance(build_id, str) else None


def resolve_cockpit_hud_offsets(
    build_id: str | None,
    *,
    profile: BuildProfile | None = None,
) -> CockpitHudOffsets | None:
    """Resolve verified CockpitHUD sub-object offsets for ``build_id``.

    Uses ``profile`` (or cached bundled profile) when present, falls back to the
    verified legacy table for ``ed5a8f8c``, ``acfbf3b2``, and ``ab682e9a`` when
    no profile exists, and fails closed (``None``) on partial, out-of-bounds,
    non-monotonic, or unknown builds.
    """
    if profile is None:
        if not is_valid_build_id(build_id):
            return None
        profile = get_cached_build_profile(build_id)
    if profile is not None:
        ch = profile.struct_offsets.get('cockpit_hud')
        if not isinstance(ch, Mapping):
            return None
        lts_ptr_off = _opt_nonneg_int(ch, 'lts_ptr_off')
        target_name_off = _opt_nonneg_int(ch, 'target_name_off')
        target_system_off = _opt_nonneg_int(ch, 'target_system_off')
        target_dist_str_off = _opt_nonneg_int(ch, 'target_dist_str_off')
        target_type_token_off = _opt_nonneg_int(ch, 'target_type_token_off')
        compass_mode_off = _opt_nonneg_int(ch, 'compass_mode_off')
        cruise_dist_min_off = _opt_nonneg_int(ch, 'cruise_dist_min_off')
        cruise_dist_max_off = _opt_nonneg_int(ch, 'cruise_dist_max_off')
        cruise_speed_max_off = _opt_nonneg_int(ch, 'cruise_speed_max_off')
        cruise_dist_off = _opt_nonneg_int(ch, 'cruise_dist_off')
        cruise_speed_off = _opt_nonneg_int(ch, 'cruise_speed_off')
        safe_disengage_off = _opt_nonneg_int(ch, 'safe_disengage_off')
        cruise_approach_off = _opt_nonneg_int(ch, 'cruise_approach_off')
        read_size = _opt_nonneg_int(ch, 'read_size')
        if None in (
            lts_ptr_off,
            target_name_off,
            target_system_off,
            target_dist_str_off,
            target_type_token_off,
            compass_mode_off,
            cruise_dist_min_off,
            cruise_dist_max_off,
            cruise_speed_max_off,
            cruise_dist_off,
            cruise_speed_off,
            safe_disengage_off,
            cruise_approach_off,
            read_size,
        ):
            return None
        assert lts_ptr_off is not None
        assert target_name_off is not None and target_system_off is not None
        assert target_dist_str_off is not None and target_type_token_off is not None
        assert compass_mode_off is not None
        assert cruise_dist_min_off is not None and cruise_dist_max_off is not None and cruise_speed_max_off is not None
        assert cruise_dist_off is not None and cruise_speed_off is not None
        assert safe_disengage_off is not None and cruise_approach_off is not None
        assert read_size is not None
        if read_size < 0x100:
            return None
        if lts_ptr_off < 0x08 or compass_mode_off < 0x08 or safe_disengage_off < 0x08 or cruise_approach_off < 0x08:
            return None
        if not (0x08 <= target_name_off <= target_system_off <= target_dist_str_off <= target_type_token_off):
            return None
        if not (0x08 <= cruise_dist_min_off <= cruise_dist_max_off <= cruise_speed_max_off):
            return None
        if not (0x08 <= cruise_dist_off <= cruise_speed_off):
            return None
        if (
            lts_ptr_off + 8 > read_size
            or target_type_token_off + 0x10 > read_size
            or compass_mode_off + 4 > read_size
            or cruise_speed_max_off + 8 > read_size
            or cruise_speed_off + 8 > read_size
            or safe_disengage_off + 2 > read_size
            or cruise_approach_off + 2 > read_size
        ):
            return None
        return CockpitHudOffsets(
            lts_ptr_off=lts_ptr_off,
            target_name_off=target_name_off,
            target_system_off=target_system_off,
            target_dist_str_off=target_dist_str_off,
            target_type_token_off=target_type_token_off,
            compass_mode_off=compass_mode_off,
            cruise_dist_min_off=cruise_dist_min_off,
            cruise_dist_max_off=cruise_dist_max_off,
            cruise_speed_max_off=cruise_speed_max_off,
            cruise_dist_off=cruise_dist_off,
            cruise_speed_off=cruise_speed_off,
            safe_disengage_off=safe_disengage_off,
            cruise_approach_off=cruise_approach_off,
            read_size=read_size,
        )
    return _LEGACY_COCKPIT_HUD_OFFSETS_BY_BUILD.get(build_id) if isinstance(build_id, str) else None


__all__ = [
    'BUNDLED_PROFILES_DIR',
    'BuildProfile',
    'BuildProfileError',
    'CargoBayOffsets',
    'CockpitHudOffsets',
    'LocationTargetingOffsets',
    'MAX_PROFILE_BYTES',
    'PoolEntry',
    'SCHEMA_VERSION',
    'clear_build_profile_cache',
    'compute_content_sha256',
    'get_cached_build_profile',
    'is_valid_build_id',
    'load_build_profile',
    'load_build_profile_from_file',
    'parse_hex_int',
    'resolve_cargo_bay_offsets',
    'resolve_cockpit_hud_offsets',
    'resolve_location_targeting_offsets',
    'validate_profile_dict',
]
