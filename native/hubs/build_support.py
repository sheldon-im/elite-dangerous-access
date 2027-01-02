"""Per-build feature and data-flow support registry across all native hubs.

Each feature and data-flow kind is answered strictly from the per-build tables
its own reader already uses (BuildProfile-first with historical fallback), so
this registry can never turn on a feature its reader would refuse.
"""
from __future__ import annotations

from collections.abc import Mapping

from native.core.build_profiles import resolve_cargo_bay_offsets
from native.core.profile_resolvers import (
    _MM_IF_VT_BASELINE,
    _MM_IF_VT_BY_BUILD,
    resolve_humanoid_recipes,
    resolve_pool_specs,
    resolve_scalar,
    resolve_singleton_vtables,
)
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD
from native.core.status import resolve_status_manager_offsets, resolve_status_profile_for_build
from native.hubs.data_flow.entity_readers import KNOWN_DATA_FLOW_POOLS_BY_BUILD, _DATA_FLOW_POOLS_BASELINE
from native.hubs.data_flow.loadout_readers import KNOWN_LOADOUT_POOLS_BY_BUILD, _LOADOUT_POOLS_BASELINE
from native.hubs.data_flow.mission_reader import KNOWN_MISSION_POOLS_BY_BUILD, _MISSION_POOLS_BASELINE
from native.hubs.data_flow.route_reader import (
    KNOWN_ROUTE_POOLS_BY_BUILD,
    _ROUTE_POOLS_BASELINE,
    route_sentinel_offset,
)
from native.hubs.ship_state.bridges.radar_models import radar_visible_offset
from native.hubs.ship_state.bridges.sensor_recipes import resolve_sensor_recipe_for_build
from native.hubs.ship_state.constants import _spec_map_for_build

# Spoken order. 'live_data' is last because the Journal and Status files cover it.
FEATURES: tuple[str, ...] = (
    'menus', 'radar', 'contacts', 'docking', 'collision', 'ship_readouts', 'live_data',
)

DATA_FLOW_KINDS: frozenset[str] = frozenset({
    'status', 'cargo', 'nav_route', 'modules_info', 'loadout', 'missions', 'location',
})
HUB_BACKED_KINDS: frozenset[str] = DATA_FLOW_KINDS - {'status'}


def native_data_flow_kinds(build_id: str | None) -> frozenset[str]:
    """Return the data-flow kinds whose own native tables contain ``build_id``."""
    if not isinstance(build_id, str) or not build_id:
        return frozenset()
    status_profile = (
        resolve_status_profile_for_build(build_id) is not None
        and resolve_status_manager_offsets(build_id) is not None
    )
    ship_pools = bool(_spec_map_for_build(build_id))
    entity = bool(resolve_pool_specs(
        build_id, 'data_flow', legacy_map=KNOWN_DATA_FLOW_POOLS_BY_BUILD, baseline_map=_DATA_FLOW_POOLS_BASELINE,
    ))
    loadout_specs = resolve_pool_specs(
        build_id, 'loadout', legacy_map=KNOWN_LOADOUT_POOLS_BY_BUILD, baseline_map=_LOADOUT_POOLS_BASELINE,
    ) or ()
    loadout_pools = {spec.name for spec in loadout_specs}
    mm_vt = resolve_scalar(
        build_id, 'mm_if_vt', legacy_map=_MM_IF_VT_BY_BUILD, baseline_map=_MM_IF_VT_BASELINE,
    )
    modules = 'CockpitDataComponent' in loadout_pools and mm_vt is not None
    status = status_profile and ship_pools
    # Cargo and Loadout find the player's ship by matching StatusManager fuel. Without
    # native status a docked ship shares its slab with NPC ships and cannot be told apart.
    route_pools = resolve_pool_specs(
        build_id, 'route', legacy_map=KNOWN_ROUTE_POOLS_BY_BUILD, baseline_map=_ROUTE_POOLS_BASELINE,
    )
    mission_pools = resolve_pool_specs(
        build_id, 'mission', legacy_map=KNOWN_MISSION_POOLS_BY_BUILD, baseline_map=_MISSION_POOLS_BASELINE,
    )
    checks = {
        'status': status,
        'cargo': (
            'CargoBayComponent' in loadout_pools
            and status
            and resolve_cargo_bay_offsets(build_id) is not None
        ),
        'nav_route': bool(route_pools) and route_sentinel_offset(build_id) is not None,
        'modules_info': modules,
        'loadout': modules and entity and status,
        'missions': bool(mission_pools),
        'location': entity and status,
    }
    return frozenset(kind for kind, ok in checks.items() if ok)


def is_native_data_flow_build_supported(build_id: str | None) -> bool:
    """Return True only when every data-flow kind is native on ``build_id``."""
    return native_data_flow_kinds(build_id) == DATA_FLOW_KINDS


def _has_vtables(build_id: str, *names: str) -> bool:
    vtables = resolve_singleton_vtables(build_id, legacy_map=KNOWN_SINGLETON_VTABLES_BY_BUILD)
    if not isinstance(vtables, Mapping):
        return False
    # Same check as the readers (docking bridge): bool is not a vtable.
    return all(type(vtables.get(name)) is int and vtables[name] > 0 for name in names)


def supported_features(build_id: str | None) -> frozenset[str]:
    """Return the features whose own per-build tables contain ``build_id``."""
    if not isinstance(build_id, str) or not build_id:
        return frozenset()
    from native.hubs.scaleform.constants import is_scaleform_build_supported
    menus = is_scaleform_build_supported(build_id)
    live_status = (
        resolve_status_profile_for_build(build_id) is not None
        and bool(_spec_map_for_build(build_id))
    )
    cockpit_known = menus or live_status
    radar = (
        cockpit_known
        and _has_vtables(build_id, 'RadarRenderSystem')
        and radar_visible_offset(build_id) is not None
    )
    checks = {
        'menus': menus,
        'radar': radar,
        'contacts': radar and bool(resolve_sensor_recipe_for_build(build_id)),
        'docking': _has_vtables(build_id, 'DockingHudCtrl', 'ShipDockingComponent'),
        'collision': cockpit_known and _has_vtables(build_id, 'CollisionWarning'),
        'ship_readouts': live_status,
        'live_data': is_native_data_flow_build_supported(build_id),
    }
    return frozenset(name for name in FEATURES if checks[name])


def humanoid_capabilities(build_id: str | None) -> frozenset[str]:
    """Return Odyssey on-foot capabilities strictly backed by ``BuildProfile.bridges['humanoid_recipes']``."""
    recipe = resolve_humanoid_recipes(build_id)
    if not isinstance(recipe, Mapping) or 'core' not in recipe:
        return frozenset()
    if 'xform_dyn_layout' not in recipe:
        return frozenset()
    caps = {'pose', 'targets'}
    if 'navmesh_layout' in recipe:
        caps.add('navmesh')
    if 'physics_layout' in recipe:
        caps.add('physics')
    return frozenset(caps)


def is_humanoid_build_supported(build_id: str | None) -> bool:
    """Return True only when ``build_id`` has verified Tier 3 humanoid pose/target support."""
    return bool(humanoid_capabilities(build_id))


__all__ = [
    'DATA_FLOW_KINDS',
    'FEATURES',
    'HUB_BACKED_KINDS',
    'humanoid_capabilities',
    'is_humanoid_build_supported',
    'is_native_data_flow_build_supported',
    'native_data_flow_kinds',
    'supported_features',
]
