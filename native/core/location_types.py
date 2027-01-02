"""Shared Stellar Forge body-address unpacking and LocationTarget type classification.

Pure constants and stateless predicates shared across ``native.hubs.ship_state``,
``native.hubs.universe``, and ``src.elite_access`` without cross-hub imports.
"""
from __future__ import annotations

# 64-bit Stellar Forge BodyAddress bit masks
STELLAR_SYSTEM_ADDR_MASK = (1 << 55) - 1
STELLAR_BODY_ID_SHIFT = 55
STELLAR_BODY_ID_MASK = 0x1FF

# Live-verified LocationTarget type codes (u32 at +0x188 on 337337 / 4.5.0.2;
# +0x184 on legacy 4.4.2.1 ed5a8f8c...)
LT_TYPE_NEARBY_SYSTEM = 0
LT_TYPE_STAR = 1
LT_TYPE_LANDABLE_PLANET = 2
LT_TYPE_PLANET = 3
LT_TYPE_COMET = 4
LT_TYPE_RING_OR_BELT = 5
LT_TYPE_CORIOLIS_STARPORT = 6
LT_TYPE_ORBIS_OCELLUS_STARPORT = 7
LT_TYPE_STARPORT_GENERIC = 8
LT_TYPE_OUTPOST = 12
LT_TYPE_FLEET_CARRIER = 14
LT_TYPE_CONSTRUCTION_SITE = 17
LT_TYPE_INSTALLATION_OR_OUTPOST = 18
LT_TYPE_BELT_CLUSTER = 19
LT_TYPE_CONFLICT_ZONE = 21
LT_TYPE_USS_SIGNAL = 22
LT_TYPE_NAV_BEACON = 23
LT_TYPE_RES_SITE = 25
LT_TYPE_MEGASHIP = 28
LT_TYPE_SURFACE_PORT = 33
LT_TYPE_SURFACE_SETTLEMENT = 36

# Backward-compatible human-readable names preserving existing unit-test & runtime strings
LOCATION_TARGET_TYPE_NAMES: dict[int, str] = {
    0: 'star_system',
    1: 'star',
    2: 'planet',
    3: 'planet_non_landable',
    4: 'comet',
    5: 'ring_or_belt',
    6: 'outpost_or_port',
    7: 'orbis_ocellus_starport',
    8: 'starport',
    12: 'outpost',
    14: 'fleet_carrier',
    17: 'orbital_construction_site',
    18: 'installation_or_outpost',
    19: 'belt_cluster',
    21: 'conflict_zone',
    22: 'uss_signal',
    23: 'nav_beacon',
    25: 'surface_or_signal',
    28: 'megaship',
    33: 'surface_port',
    36: 'surface_settlement',
}

SURFACE_LANDING_TARGET_TYPES: frozenset[int] = frozenset({
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_SURFACE_PORT,
    LT_TYPE_SURFACE_SETTLEMENT,
})
SURFACE_PORT_OR_SETTLEMENT_TYPES: frozenset[int] = frozenset({
    LT_TYPE_SURFACE_PORT,
    LT_TYPE_SURFACE_SETTLEMENT,
})
RING_OR_RES_TARGET_TYPES: frozenset[int] = frozenset({
    LT_TYPE_RING_OR_BELT,
    LT_TYPE_BELT_CLUSTER,
    LT_TYPE_RES_SITE,
})
ORBITAL_STATION_TARGET_TYPES: frozenset[int] = frozenset({
    LT_TYPE_CORIOLIS_STARPORT,
    LT_TYPE_ORBIS_OCELLUS_STARPORT,
    LT_TYPE_STARPORT_GENERIC,
    LT_TYPE_OUTPOST,
    LT_TYPE_FLEET_CARRIER,
    LT_TYPE_CONSTRUCTION_SITE,
    LT_TYPE_INSTALLATION_OR_OUTPOST,
    LT_TYPE_MEGASHIP,
})
STAR_OR_JUMP_TARGET_TYPES: frozenset[int] = frozenset({
    LT_TYPE_NEARBY_SYSTEM,
    LT_TYPE_STAR,
})
PLANETARY_BODY_TARGET_TYPES: frozenset[int] = frozenset({
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_PLANET,
})


def split_body_address(body_addr: int) -> tuple[int, int]:
    """Split 64-bit Stellar Forge address into ``(system_address, body_id)``."""
    if body_addr <= 0:
        return 0, 0
    return (
        int(body_addr & STELLAR_SYSTEM_ADDR_MASK),
        int((body_addr >> STELLAR_BODY_ID_SHIFT) & STELLAR_BODY_ID_MASK),
    )


def is_surface_target_type(lt_type: int | None) -> bool:
    """Return True if ``lt_type`` is a landable planet, surface port, or settlement."""
    return lt_type in SURFACE_LANDING_TARGET_TYPES


def is_surface_settlement_or_port(lt_type: int | None) -> bool:
    """Return True if ``lt_type`` is a surface port or surface settlement."""
    return lt_type in SURFACE_PORT_OR_SETTLEMENT_TYPES


def is_ring_or_res_target_type(lt_type: int | None) -> bool:
    """Return True if ``lt_type`` is a ring, belt, cluster, or RES site."""
    return lt_type in RING_OR_RES_TARGET_TYPES


def is_orbital_station_target_type(lt_type: int | None) -> bool:
    """Return True if ``lt_type`` is an orbital station, outpost, carrier, or megaship."""
    return lt_type in ORBITAL_STATION_TARGET_TYPES


def is_star_or_jump_target_type(lt_type: int | None) -> bool:
    """Return True if ``lt_type`` is a star or nearby jump system."""
    return lt_type in STAR_OR_JUMP_TARGET_TYPES


def is_planetary_body_target_type(lt_type: int | None) -> bool:
    """Return True if ``lt_type`` is a landable or non-landable planet."""
    return lt_type in PLANETARY_BODY_TARGET_TYPES


__all__ = [
    'LOCATION_TARGET_TYPE_NAMES',
    'LT_TYPE_BELT_CLUSTER',
    'LT_TYPE_COMET',
    'LT_TYPE_CONFLICT_ZONE',
    'LT_TYPE_CONSTRUCTION_SITE',
    'LT_TYPE_CORIOLIS_STARPORT',
    'LT_TYPE_FLEET_CARRIER',
    'LT_TYPE_INSTALLATION_OR_OUTPOST',
    'LT_TYPE_LANDABLE_PLANET',
    'LT_TYPE_MEGASHIP',
    'LT_TYPE_NAV_BEACON',
    'LT_TYPE_NEARBY_SYSTEM',
    'LT_TYPE_ORBIS_OCELLUS_STARPORT',
    'LT_TYPE_OUTPOST',
    'LT_TYPE_PLANET',
    'LT_TYPE_RES_SITE',
    'LT_TYPE_RING_OR_BELT',
    'LT_TYPE_STAR',
    'LT_TYPE_STARPORT_GENERIC',
    'LT_TYPE_SURFACE_PORT',
    'LT_TYPE_SURFACE_SETTLEMENT',
    'LT_TYPE_USS_SIGNAL',
    'ORBITAL_STATION_TARGET_TYPES',
    'PLANETARY_BODY_TARGET_TYPES',
    'RING_OR_RES_TARGET_TYPES',
    'STAR_OR_JUMP_TARGET_TYPES',
    'STELLAR_BODY_ID_MASK',
    'STELLAR_BODY_ID_SHIFT',
    'STELLAR_SYSTEM_ADDR_MASK',
    'SURFACE_LANDING_TARGET_TYPES',
    'SURFACE_PORT_OR_SETTLEMENT_TYPES',
    'is_orbital_station_target_type',
    'is_planetary_body_target_type',
    'is_ring_or_res_target_type',
    'is_star_or_jump_target_type',
    'is_surface_settlement_or_port',
    'is_surface_target_type',
    'split_body_address',
]
