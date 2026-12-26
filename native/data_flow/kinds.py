"""Which data-flow kinds have verified native tables for a game build.

Each kind lists only the per-build tables its own reader path checks, so a
build with some tables ported uses game memory for those kinds and the official
Journal-directory files for the rest.
"""
from __future__ import annotations

from native.build_profiles import resolve_cargo_bay_offsets
from native.ship_state.constants import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD
from native.status_bridge import KNOWN_STATUS_PROFILES_BY_BUILD, resolve_status_manager_offsets

from .entity_readers import KNOWN_DATA_FLOW_POOLS_BY_BUILD
from .loadout_readers import _MM_IF_VT_BY_BUILD, KNOWN_LOADOUT_POOLS_BY_BUILD
from .mission_reader import KNOWN_MISSION_POOLS_BY_BUILD
from .route_reader import KNOWN_ROUTE_POOLS_BY_BUILD, route_sentinel_offset

# 'status' replaces Status.json. 'cargo', 'nav_route' and 'modules_info' replace
# the companion JSON files. 'loadout', 'missions' and 'location' are the RAM
# snapshot events that DataFlowHub adds to the Journal stream.
DATA_FLOW_KINDS: frozenset[str] = frozenset({
    'status', 'cargo', 'nav_route', 'modules_info', 'loadout', 'missions', 'location',
})
HUB_BACKED_KINDS: frozenset[str] = DATA_FLOW_KINDS - {'status'}


def native_data_flow_kinds(build_id: str | None) -> frozenset[str]:
    """Return the data-flow kinds whose own native tables contain ``build_id``."""
    if not isinstance(build_id, str) or not build_id:
        return frozenset()
    # Same check as NativeStatusBridge._resolve (native/status_bridge.py): needs both a
    # non-None profile and verified StatusManager field offsets.
    status_profile = (
        KNOWN_STATUS_PROFILES_BY_BUILD.get(build_id) is not None
        and resolve_status_manager_offsets(build_id) is not None
    )
    ship_pools = bool(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD.get(build_id))
    entity = bool(KNOWN_DATA_FLOW_POOLS_BY_BUILD.get(build_id))
    # The loadout table holds one pool spec per component. Each reader looks up its own.
    loadout_pools = {spec.name for spec in KNOWN_LOADOUT_POOLS_BY_BUILD.get(build_id) or ()}
    modules = (
        'CockpitDataComponent' in loadout_pools and _MM_IF_VT_BY_BUILD.get(build_id) is not None
    )
    # The provider reads live status through ShipStateHub, which needs the ship pools.
    status = status_profile and ship_pools
    checks = {
        'status': status,
        # The cargo pool slab also holds NPC ships. Only the ship state snapshot names the
        # player's ship entity, and the reader needs the verified cargo bay offsets.
        'cargo': (
            'CargoBayComponent' in loadout_pools
            and ship_pools
            and resolve_cargo_bay_offsets(build_id) is not None
        ),
        # NativeRouteReader also needs the verified PlayerRouteManager sentinel offset.
        'nav_route': (
            bool(KNOWN_ROUTE_POOLS_BY_BUILD.get(build_id))
            and route_sentinel_offset(build_id) is not None
        ),
        'modules_info': modules,
        # Ship name and fuel capacity come from the ship state snapshot.
        'loadout': modules and entity and ship_pools,
        'missions': bool(KNOWN_MISSION_POOLS_BY_BUILD.get(build_id)),
        # The star system comes from the entity pools and Docked from live status. The RAM
        # Location is used only with native status (src/elite_access/runtime/official_readers.py).
        'location': entity and status,
    }
    return frozenset(kind for kind, ok in checks.items() if ok)


def is_native_data_flow_build_supported(build_id: str | None) -> bool:
    """Return True only when every data-flow kind is native on ``build_id``."""
    return native_data_flow_kinds(build_id) == DATA_FLOW_KINDS


__all__ = [
    'DATA_FLOW_KINDS',
    'HUB_BACKED_KINDS',
    'is_native_data_flow_build_supported',
    'native_data_flow_kinds',
]
