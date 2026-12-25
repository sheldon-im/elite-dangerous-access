"""Native read-only DataFlowHub package for all non-ship Elite Dangerous game data."""
from __future__ import annotations

from native.status_bridge import KNOWN_STATUS_PROFILES_BY_BUILD

from .entity_readers import (
    KNOWN_DATA_FLOW_POOLS_BY_BUILD,
    NativeEntityContext,
    NativeEntityContextReader,
)
from .galaxy_map_reader import (
    KNOWN_GALAXY_MAP_POOLS_BY_BUILD,
    NativeGalaxyMapReader,
    decode_system_address_coords,
    format_boxel_suffix,
    generate_sector_name_4d50e40,
    generate_word_4d51360,
    is_galaxy_map_build_supported,
    resolve_procedural_system_name,
    unpack_star_record_pos,
    wang_hash_u64,
)
from .hub import DataFlowHub
from .loadout_readers import (
    KNOWN_LOADOUT_POOLS_BY_BUILD,
    NativeLoadoutCargoReader,
    aggregate_cargo_canisters,
    is_gameplay_module_slot,
)
from .mining_reader import (
    KNOWN_MINING_DATA_POOLS_BY_BUILD,
    NativeMiningDataReader,
)
from .mission_reader import (
    KNOWN_MISSION_POOLS_BY_BUILD,
    NativeActiveMissionsReader,
    build_mission_item_from_params,
    parse_mission_param_blob,
)
from .models import (
    CargoItemView,
    CommanderView,
    CommsNotificationsView,
    DataFlowEvent,
    DataFlowSnapshot,
    GalaxyMapCameraView,
    GalaxyMapSnapshot,
    GalaxyMapStarView,
    GameSessionView,
    InventoryModulesView,
    LocationRouteView,
    MissionItemView,
    MissionsView,
    ModuleItemView,
    RefineryBinView,
    RefineryView,
    ResourceIgnoreListView,
    RouteHop,
)
from .route_reader import (
    KNOWN_ROUTE_POOLS_BY_BUILD,
    STAR_CLASS_BY_ENUM,
    NativeRouteReader,
    build_route_hops_from_raw,
    decode_route_star_pos,
    decode_star_class,
)

def is_native_data_flow_build_supported(build_id: str | None) -> bool:
    """Return True only when build_id is verified across Status and all DataFlowHub native tables."""
    if not isinstance(build_id, str) or not build_id:
        return False
    return (
        build_id in KNOWN_STATUS_PROFILES_BY_BUILD
        and build_id in KNOWN_DATA_FLOW_POOLS_BY_BUILD
        and build_id in KNOWN_LOADOUT_POOLS_BY_BUILD
        and build_id in KNOWN_MISSION_POOLS_BY_BUILD
        and build_id in KNOWN_ROUTE_POOLS_BY_BUILD
    )


__all__ = [
    'CargoItemView',
    'CommanderView',
    'CommsNotificationsView',
    'DataFlowEvent',
    'DataFlowHub',
    'DataFlowSnapshot',
    'GalaxyMapCameraView',
    'GalaxyMapSnapshot',
    'GalaxyMapStarView',
    'GameSessionView',
    'InventoryModulesView',
    'KNOWN_DATA_FLOW_POOLS_BY_BUILD',
    'KNOWN_GALAXY_MAP_POOLS_BY_BUILD',
    'KNOWN_LOADOUT_POOLS_BY_BUILD',
    'KNOWN_MINING_DATA_POOLS_BY_BUILD',
    'KNOWN_MISSION_POOLS_BY_BUILD',
    'KNOWN_ROUTE_POOLS_BY_BUILD',
    'KNOWN_STATUS_PROFILES_BY_BUILD',
    'LocationRouteView',
    'MissionItemView',
    'MissionsView',
    'ModuleItemView',
    'NativeActiveMissionsReader',
    'NativeEntityContext',
    'NativeEntityContextReader',
    'NativeGalaxyMapReader',
    'NativeLoadoutCargoReader',
    'NativeMiningDataReader',
    'NativeRouteReader',
    'RefineryBinView',
    'RefineryView',
    'ResourceIgnoreListView',
    'RouteHop',
    'STAR_CLASS_BY_ENUM',
    'aggregate_cargo_canisters',
    'build_mission_item_from_params',
    'build_route_hops_from_raw',
    'decode_route_star_pos',
    'decode_star_class',
    'decode_system_address_coords',
    'format_boxel_suffix',
    'generate_sector_name_4d50e40',
    'generate_word_4d51360',
    'is_galaxy_map_build_supported',
    'is_gameplay_module_slot',
    'is_native_data_flow_build_supported',
    'parse_mission_param_blob',
    'resolve_procedural_system_name',
    'unpack_star_record_pos',
    'wang_hash_u64',
]
