"""Which memory-reading features have verified offsets for a game build.

Each feature is answered only from the per-build tables its own reader already
uses, so this registry can never turn on a feature its reader would refuse.
It reports build-level support only: a reader may still return nothing at run
time (for example, when the collector lacks vtable scan support).
"""
from __future__ import annotations

from native.as3_catalog import BUILD_ID as MENU_BUILD_ID
from native.data_flow import is_native_data_flow_build_supported
from native.sensor_recipes import KNOWN_SENSOR_RECIPES_BY_BUILD
from native.ship_state.constants import KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD
from native.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD

# Spoken order. 'live_data' is last because the Journal and Status files cover it.
FEATURES: tuple[str, ...] = (
    'menus', 'radar', 'contacts', 'docking', 'collision', 'ship_readouts', 'live_data',
)


def _has_vtables(build_id: str, *names: str) -> bool:
    vtables = KNOWN_SINGLETON_VTABLES_BY_BUILD.get(build_id) or {}
    return all(isinstance(vtables.get(name), int) and vtables[name] > 0 for name in names)


def supported_features(build_id: str | None) -> frozenset[str]:
    """Return the features whose own per-build tables contain ``build_id``."""
    if not isinstance(build_id, str) or not build_id:
        return frozenset()
    checks = {
        'menus': build_id == MENU_BUILD_ID,
        'radar': _has_vtables(build_id, 'RadarRenderSystem'),
        'contacts': (
            _has_vtables(build_id, 'RadarRenderSystem')
            and bool(KNOWN_SENSOR_RECIPES_BY_BUILD.get(build_id))
        ),
        'docking': _has_vtables(build_id, 'DockingHudCtrl', 'ShipDockingComponent'),
        'collision': _has_vtables(build_id, 'CollisionWarning'),
        'ship_readouts': bool(KNOWN_SHIP_COMPONENT_POOLS_BY_BUILD.get(build_id)),
        'live_data': is_native_data_flow_build_supported(build_id),
    }
    return frozenset(name for name in FEATURES if checks[name])


__all__ = ['FEATURES', 'supported_features']
