"""Versioned, checksum-verified BuildProfile schema and fail-closed JSON loader.

Provides a single declarative data contract for verified per-build memory
offsets keyed strictly by exact 64-character lowercase ``EliteDangerous64.exe``
SHA-256 build IDs. Unknown builds, malformed JSON, unsupported schema versions,
invalid hex values, oversized files, and checksum mismatches fail closed.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import re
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
    'struct_offsets',
)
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
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                raise BuildProfileError(f'invalid_pool_entry:{grp}[{idx}]')
            for k in sorted(item.keys()):
                if k not in _ALLOWED_POOL_ENTRY_KEYS:
                    raise BuildProfileError(f'unexpected_pool_entry_key:{grp}[{idx}].{k}')
            name = item.get('name')
            if not isinstance(name, str) or not name:
                raise BuildProfileError(f'invalid_pool_name:{grp}[{idx}]')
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
        singletons=singletons,
        pools=pools,
        scalars=scalars,
        bridges=bridges,
        scaleform_vtables=scaleform_vtables,
        struct_offsets=struct_offsets,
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


__all__ = [
    'BUNDLED_PROFILES_DIR',
    'BuildProfile',
    'BuildProfileError',
    'MAX_PROFILE_BYTES',
    'PoolEntry',
    'SCHEMA_VERSION',
    'compute_content_sha256',
    'is_valid_build_id',
    'load_build_profile',
    'load_build_profile_from_file',
    'parse_hex_int',
    'validate_profile_dict',
]
