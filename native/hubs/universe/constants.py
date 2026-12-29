"""Build-SHA-256-bound native recipes, struct offsets, and type maps for UniverseHub.

All offsets and pool RVAs below are verified directly against live game memory
and PE64 static disassembly. Unknown game builds fail closed (no guessing).
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re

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
    STELLAR_BODY_ID_MASK,
    STELLAR_BODY_ID_SHIFT,
    STELLAR_SYSTEM_ADDR_MASK,
    split_body_address,
)
from native.core.pools import CobraComponentPoolSpec


BUILD_337337 = 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'
BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'

SPEED_OF_LIGHT_M_S = 299_792_458.0

# ProspectedAsteroid content thresholds (verified from EliteDangerous64.exe 0x13263e0)
ASTEROID_CONTENT_HIGH_THRESHOLD = 0.1600
ASTEROID_CONTENT_MEDIUM_THRESHOLD = 0.0800


@dataclass(frozen=True)
class UniverseBuildRecipe:
    """Verified build-specific native addresses and struct offsets for UniverseHub."""

    build_id: str
    # Local planetary-ring RingCell fixed-block slab pool
    ring_cell_pool_rva: int
    ring_cell_vt_rva: int
    planetary_ring_vt_rva: int
    ring_asteroid_sub_vt_rva: int
    # Global Resource StringTable pointer RVA (mineral / commodity IDs -> native UTF-8)
    resource_string_table_ptr_rva: int
    # Macro star-system pools
    lts_pool: CobraComponentPoolSpec
    lts_map_count_off: int
    lts_map_cap_off: int
    lts_map_buf_off: int
    lt_type_off: int
    ssdc_pool: CobraComponentPoolSpec
    ssdc_map_count_off: int
    ssdc_map_cap_off: int
    ssdc_map_buf_off: int
    star_system_vt_rva: int


KNOWN_UNIVERSE_RECIPES_BY_BUILD: dict[str, UniverseBuildRecipe] = {
    BUILD_337337: UniverseBuildRecipe(
        build_id=BUILD_337337,
        ring_cell_pool_rva=0x5F638A0,
        ring_cell_vt_rva=0x55F3610,
        planetary_ring_vt_rva=0x55F33D0,
        ring_asteroid_sub_vt_rva=0x55F34E8,
        resource_string_table_ptr_rva=0x5FEF0A8,
        lts_pool=CobraComponentPoolSpec('LocationTargetingSystem', 0x606ED90, vtable_rva=0x53F2E68),
        lts_map_count_off=0x338,
        lts_map_cap_off=0x340,
        lts_map_buf_off=0x348,
        lt_type_off=0x188,
        ssdc_pool=CobraComponentPoolSpec('StarSystemDataCache', 0x6043940, vtable_rva=0x52DB718),
        ssdc_map_count_off=0x178,
        ssdc_map_cap_off=0x180,
        ssdc_map_buf_off=0x188,
        star_system_vt_rva=0x543A238,
    ),
    # Patch 4.5.0.2 — statically verified against EliteDangerous64.exe PE64 disassembly
    BUILD_4502: UniverseBuildRecipe(
        build_id=BUILD_4502,
        ring_cell_pool_rva=0x5F638A0,
        ring_cell_vt_rva=0x55F3950,
        planetary_ring_vt_rva=0x55F3710,
        ring_asteroid_sub_vt_rva=0x55F3828,
        resource_string_table_ptr_rva=0x5FEF0A8,
        lts_pool=CobraComponentPoolSpec('LocationTargetingSystem', 0x606EDA0, vtable_rva=0x53F3158),
        lts_map_count_off=0x338,
        lts_map_cap_off=0x340,
        lts_map_buf_off=0x348,
        lt_type_off=0x188,
        ssdc_pool=CobraComponentPoolSpec('StarSystemDataCache', 0x6043950, vtable_rva=0x52DB898),
        ssdc_map_count_off=0x178,
        ssdc_map_cap_off=0x180,
        ssdc_map_buf_off=0x188,
        star_system_vt_rva=0x543A528,
    ),
}


# ---- RingCell fixed-block slab pool offsets (verified on build 337337) ----
RING_POOL_HDR_SIZE = 0x60
RING_POOL_SLAB_HEAD_OFF = 0x30
RING_POOL_SLAB_COUNT_OFF = 0x38
RING_POOL_ELEM_SIZE_OFF = 0x48
RING_POOL_SLAB_BYTES_OFF = 0x50
RING_SLAB_NEXT_OFF = 0x00
RING_SLAB_DATA_START_OFF = 0x10
RING_CELL_EXPECTED_ELEM_SIZE = 0x460
RING_CELL_MAX_SLAB_BYTES = 0x40000
RING_CELL_RING_PTR_OFF = 0xC0
RING_CELL_ASTEROID_LIST_HEAD_OFF = 0x198

# ---- RingAsteroid node layout (0x2A0 bytes, verified live in planetary ring) ----
RING_ASTEROID_NODE_SIZE = 0x2A0
RING_ASTEROID_NEXT_OFF = 0x00
RING_ASTEROID_SUB_VT_OFF = 0x20
RING_ASTEROID_POS_F32_OFF = 0x70
RING_ASTEROID_SCALE_F32_OFF = 0x94
RING_ASTEROID_PHYS_PTR_OFF = 0xA8
RING_ASTEROID_PHYS_RADIUS_OFF = 0x5C
RING_ASTEROID_PHYS_READ_SIZE = 0x68
RING_ASTEROID_MINERAL_IDS_OFF = 0xB8       # 3x u16 resource IDs
RING_ASTEROID_MINERAL_PROPS_OFF = 0xC0     # 3x f32 proportions (0.0..1.0)
RING_ASTEROID_MOTHERLODE_ID_OFF = 0x13C    # u16 resource ID
RING_ASTEROID_CONTENT_F32_OFF = 0x140      # f32 content ratio
RING_ASTEROID_PERSIST_ID_OFF = 0x288       # u64 pid_lo + u32 pid_hi

# ---- Global Resource StringTable layout (verified from 0x54d5b0 & live decode) ----
RES_TABLE_HDR_SIZE = 0x50
RES_TABLE_STRIDE_OFF = 0x10
RES_TABLE_BUF_START_OFF = 0x18
RES_TABLE_BUF_CAP_OFF = 0x28
RES_TABLE_ST_BASE_OFF = 0x30
RES_TABLE_COUNT_U16_OFF = 0x42
RES_ENTRY_STR_PREFIX_BYTES = 6

# ---- LocationTarget & StarSystemMeta offsets (verified live on build 337337) ----
COMP_ENTITY_OFF = 0x38
SLAB_SIZE_HDR_OFF = 0x48
MIN_SLAB_SCAN_BYTES = 0x1000
MAX_SLAB_SCAN_BYTES = 0x20000
LTS_INST_READ_SIZE = 0x420

LT_READ_SIZE = 0x1A0
LT_BODY_ADDR_OFF = 0x20
LT_POS_F64_OFF = 0x90
LT_RADIUS_F64_OFF = 0xD0
LT_NAME_PTR_OFF = 0x140
LT_SUBTYPE_PTR_OFF = 0x150
LT_ID_OFF = 0x17C

SSDC_READ_SIZE = 0x1A0
SSDC_SLOT_STRIDE = 0x18
SS_META_READ_SIZE = 0x60
SS_META_SYS_ID_OFF = 0x00
SS_META_NAME_PTR_OFF = 0x10
SS_META_POS_F32_OFF = 0x18
SS_META_POPULATION_OFF = 0x28
SS_META_ALLEGIANCE_PTR_OFF = 0x38
SS_META_GOVERNMENT_PTR_OFF = 0x40
SS_META_ECONOMY_PTR_OFF = 0x48

# (STELLAR_* masks, LT_TYPE_* constants, and split_body_address re-exported from native.core.location_types)
_REEXPORTED_LOCATION_TYPES = (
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
    STELLAR_BODY_ID_MASK,
    STELLAR_BODY_ID_SHIFT,
    STELLAR_SYSTEM_ADDR_MASK,
    split_body_address,
)

# Status.json / StatusManager live Flags bit indices (for space_zone classification)
STATUS_FLAG_DOCKED = 1 << 0
STATUS_FLAG_LANDED = 1 << 1
STATUS_FLAG_SUPERCRUISE = 1 << 4
STATUS_FLAG_FSD_JUMP = 1 << 30

# Strip Frontier inline UI formatting control bytes (e.g., \x0eDARK PULSAR\x0f N4Z-6HB)
_RE_CTRL_BYTES = re.compile(r'[\x00-\x1f\x7f]')


def sanitize_native_label(raw: str) -> str:
    """Remove Frontier UI control characters while keeping exact native text."""
    if not raw:
        return ''
    cleaned = _RE_CTRL_BYTES.sub('', raw).strip()
    return ' '.join(cleaned.split())


def classify_asteroid_content(content_value: float) -> str:
    """Classify Frontier's raw asteroid content float using verified thresholds."""
    if not math.isfinite(content_value) or content_value <= 0.0:
        return ''
    if content_value > ASTEROID_CONTENT_HIGH_THRESHOLD:
        return 'High'
    if content_value > ASTEROID_CONTENT_MEDIUM_THRESHOLD:
        return 'Medium'
    return 'Low'


def classify_space_zone(
    *,
    in_planetary_ring: bool = False,
    status_flags: int | None = None,
    fsd_state: str = '',
) -> str:
    """Classify the current macro space zone without guessing unknown states."""
    fsd_l = (fsd_state or '').strip().lower()
    if fsd_l == 'hyperspace' or (status_flags is not None and (status_flags & STATUS_FLAG_FSD_JUMP)):
        return 'hyperspace'
    if status_flags is not None:
        if status_flags & STATUS_FLAG_DOCKED:
            return 'docked'
        if status_flags & STATUS_FLAG_LANDED:
            return 'landed'
        if status_flags & STATUS_FLAG_SUPERCRUISE:
            return 'supercruise'
    if fsd_l == 'supercruise':
        return 'supercruise'
    if in_planetary_ring:
        return 'planetary_ring'
    if status_flags is not None or fsd_l in ('normal_space', 'cooldown', 'charging', 'dropping'):
        return 'normal_space'
    return 'unknown'
