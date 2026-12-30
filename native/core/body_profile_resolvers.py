"""Fail-closed BuildProfile resolvers for body physics and SensorSystem ring offsets."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from native.core.build_profiles import (
    BuildProfile,
    get_cached_build_profile,
    is_valid_build_id,
)


@dataclass(frozen=True)
class BodyPhysicsOffsets:
    """Resolved per-build struct offsets for CruiseMode, SpaceLocation, and body radii."""

    cruise_body_off: int
    cruise_body_name_off: int
    cruise_body_distance_off: int
    cruise_read_size: int
    place_body_id_off: int
    place_axes_off: int
    place_read_size: int
    body_id_off: int
    body_id_shift: int
    planet_body_vt_rva: int
    planet_radius_off: int
    star_body_vt_rva: int
    star_radius_off: int


@dataclass(frozen=True)
class SystemRingOffsets:
    """Resolved per-build struct offsets for SensorSystem (+0xB40) live system model."""

    sensor_vtable_rva: int
    own_xform_off: int
    model_ptr_off: int
    model_system_addr_off: int
    model_body_count_off: int
    places_off: int
    places_stride: int
    place_axes_off: int
    place_normal_off: int
    place_axes_size: int
    place_pos_off: int
    descriptions_count_off: int
    descriptions_off: int
    desc_entry_size: int
    desc_entry_ptr_off: int
    desc_read_size: int
    desc_body_id_off: int
    desc_kind_off: int
    desc_name_off: int
    ring_kind_code: int
    ring_inner_off: int
    ring_outer_off: int
    ring_read_limit: int


def _opt_nonneg_int(mapping: Mapping[str, Any], key: str) -> int | None:
    val = mapping.get(key)
    if type(val) is int and val >= 0:
        return val
    return None


def _resolve_profile(build_id: str | None, profile: BuildProfile | None) -> BuildProfile | None:
    if profile is not None:
        return profile
    if not is_valid_build_id(build_id):
        return None
    return get_cached_build_profile(build_id)


def _extract_required_ints(
    section: Mapping[str, Any],
    keys: tuple[str, ...],
) -> dict[str, int] | None:
    out: dict[str, int] = {}
    for key in keys:
        val = _opt_nonneg_int(section, key)
        if val is None:
            return None
        out[key] = val
    return out


_BODY_PHYSICS_KEYS: tuple[str, ...] = (
    'cruise_body_off',
    'cruise_body_name_off',
    'cruise_body_distance_off',
    'cruise_read_size',
    'place_body_id_off',
    'place_axes_off',
    'place_read_size',
    'body_id_off',
    'body_id_shift',
    'planet_body_vt_rva',
    'planet_radius_off',
    'star_body_vt_rva',
    'star_radius_off',
)

_SYSTEM_RING_KEYS: tuple[str, ...] = (
    'sensor_vtable_rva',
    'own_xform_off',
    'model_ptr_off',
    'model_system_addr_off',
    'model_body_count_off',
    'places_off',
    'places_stride',
    'place_axes_off',
    'place_normal_off',
    'place_axes_size',
    'place_pos_off',
    'descriptions_count_off',
    'descriptions_off',
    'desc_entry_size',
    'desc_entry_ptr_off',
    'desc_read_size',
    'desc_body_id_off',
    'desc_kind_off',
    'desc_name_off',
    'ring_kind_code',
    'ring_inner_off',
    'ring_outer_off',
    'ring_read_limit',
)


def resolve_body_physics_offsets(
    build_id: str | None,
    *,
    profile: BuildProfile | None = None,
) -> BodyPhysicsOffsets | None:
    """Resolve verified CruiseMode / SpaceLocation / body radius offsets for ``build_id``.

    Fails closed (returns ``None``) on unknown, legacy-without-profile, tampered,
    partial, or out-of-bounds profiles.
    """
    prof = _resolve_profile(build_id, profile)
    if prof is None:
        return None
    raw = prof.struct_offsets.get('body_physics')
    if not isinstance(raw, Mapping):
        return None
    vals = _extract_required_ints(raw, _BODY_PHYSICS_KEYS)
    if vals is None:
        return None
    if vals['cruise_read_size'] < 0x100 or vals['place_read_size'] < 0x100:
        return None
    if not (0x40 <= vals['cruise_body_off'] < vals['cruise_body_name_off'] < vals['cruise_body_distance_off']):
        return None
    if vals['cruise_body_distance_off'] + 8 > vals['cruise_read_size']:
        return None
    if vals['place_body_id_off'] < 0x40 or vals['place_body_id_off'] + 8 > vals['place_axes_off']:
        return None
    if vals['place_axes_off'] + 0x78 > vals['place_read_size']:
        return None
    if not (0 < vals['body_id_shift'] < 64) or vals['body_id_off'] < 0x08:
        return None
    if vals['planet_body_vt_rva'] <= 0 or vals['star_body_vt_rva'] <= 0:
        return None
    if vals['planet_radius_off'] < 0x20 or vals['star_radius_off'] < 0x20:
        return None
    return BodyPhysicsOffsets(**vals)


def resolve_system_ring_offsets(
    build_id: str | None,
    *,
    profile: BuildProfile | None = None,
) -> SystemRingOffsets | None:
    """Resolve verified ``SensorSystem + 0xB40`` live system & ring offsets for ``build_id``.

    Fails closed (returns ``None``) on unknown, legacy-without-profile, tampered,
    partial, or out-of-bounds profiles.
    """
    prof = _resolve_profile(build_id, profile)
    if prof is None:
        return None
    raw = prof.struct_offsets.get('system_rings')
    if not isinstance(raw, Mapping):
        return None
    vals = _extract_required_ints(raw, _SYSTEM_RING_KEYS)
    if vals is None:
        return None
    if vals['sensor_vtable_rva'] <= 0 or vals['own_xform_off'] < 0x08 or vals['model_ptr_off'] < 0x08:
        return None
    if not (
        0x08
        <= vals['model_system_addr_off']
        < vals['model_body_count_off']
        < vals['places_off']
        < vals['descriptions_count_off']
        < vals['descriptions_off']
    ):
        return None
    if vals['places_stride'] < 0x100 or vals['place_pos_off'] + 24 > vals['places_stride']:
        return None
    if vals['place_axes_size'] < 0x38 or vals['place_axes_off'] > vals['place_normal_off']:
        return None
    if vals['place_axes_off'] + vals['place_axes_size'] > vals['places_stride']:
        return None
    if vals['place_normal_off'] + 24 > vals['place_axes_off'] + vals['place_axes_size']:
        return None
    if vals['desc_entry_size'] < 0x10 or vals['desc_entry_ptr_off'] + 8 > vals['desc_entry_size']:
        return None
    if vals['desc_read_size'] < 0x30:
        return None
    if not (0x08 <= vals['desc_body_id_off'] < vals['desc_kind_off'] < vals['desc_name_off']):
        return None
    if vals['desc_name_off'] + 8 > vals['desc_read_size']:
        return None
    if vals['ring_kind_code'] <= 0:
        return None
    if not (0x08 <= vals['ring_inner_off'] < vals['ring_outer_off']):
        return None
    if vals['ring_outer_off'] + 8 > vals['ring_read_limit']:
        return None
    return SystemRingOffsets(**vals)


__all__ = [
    'BodyPhysicsOffsets',
    'SystemRingOffsets',
    'resolve_body_physics_offsets',
    'resolve_system_ring_offsets',
]
