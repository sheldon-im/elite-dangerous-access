"""Pure in-memory UniverseHub package (external spatial environment)."""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .constants import (
        ASTEROID_CONTENT_HIGH_THRESHOLD,
        ASTEROID_CONTENT_MEDIUM_THRESHOLD,
        BUILD_337337,
        BUILD_4502,
        KNOWN_UNIVERSE_RECIPES_BY_BUILD,
        UniverseBuildRecipe,
        classify_asteroid_content,
        classify_space_zone,
        sanitize_native_label,
        split_body_address,
    )
    from .dss_reader import (
        DssNativeSnapshot,
        DssPlanetFrame,
        DssProbeImpact,
        DssRecipe,
        DssRingGeometry,
        DssSystemCache,
        KNOWN_DSS_RECIPES_BY_BUILD,
        decode_xor_float,
        hash_star_system_address,
        read_dss_native_state,
    )
    from .fss_reader import (
        FssRecipe,
        FssScreen,
        FssSignal,
        FssSignals,
        FssSnapshot,
        FssText,
        KNOWN_FSS_RECIPES_BY_BUILD,
        parse_signal,
        read_fss_state,
    )
    from .hub import UniverseHub
    from .local_reader import LocalRingAsteroidReader
    from .macro_reader import MacroSystemReader
    from .models import (
        AsteroidMaterialView,
        CelestialBodyView,
        LocalEnvironmentView,
        MacroSystemView,
        NearbySystemView,
        ReferenceFrame,
        RingAsteroidView,
        RingBeltView,
        SignalSourceView,
        SpaceLocationView,
        UniverseEvent,
        UniverseSnapshot,
    )
    from .resource_table import ResourceStringTableReader

_EXPORTS: dict[str, tuple[str, str]] = {
    'ASTEROID_CONTENT_HIGH_THRESHOLD': ('.constants', 'ASTEROID_CONTENT_HIGH_THRESHOLD'),
    'ASTEROID_CONTENT_MEDIUM_THRESHOLD': ('.constants', 'ASTEROID_CONTENT_MEDIUM_THRESHOLD'),
    'BUILD_337337': ('.constants', 'BUILD_337337'),
    'BUILD_4502': ('.constants', 'BUILD_4502'),
    'KNOWN_UNIVERSE_RECIPES_BY_BUILD': ('.constants', 'KNOWN_UNIVERSE_RECIPES_BY_BUILD'),
    'UniverseBuildRecipe': ('.constants', 'UniverseBuildRecipe'),
    'classify_asteroid_content': ('.constants', 'classify_asteroid_content'),
    'classify_space_zone': ('.constants', 'classify_space_zone'),
    'sanitize_native_label': ('.constants', 'sanitize_native_label'),
    'split_body_address': ('.constants', 'split_body_address'),
    'DssNativeSnapshot': ('.dss_reader', 'DssNativeSnapshot'),
    'DssPlanetFrame': ('.dss_reader', 'DssPlanetFrame'),
    'DssProbeImpact': ('.dss_reader', 'DssProbeImpact'),
    'DssRecipe': ('.dss_reader', 'DssRecipe'),
    'DssRingGeometry': ('.dss_reader', 'DssRingGeometry'),
    'DssSystemCache': ('.dss_reader', 'DssSystemCache'),
    'KNOWN_DSS_RECIPES_BY_BUILD': ('.dss_reader', 'KNOWN_DSS_RECIPES_BY_BUILD'),
    'decode_xor_float': ('.dss_reader', 'decode_xor_float'),
    'hash_star_system_address': ('.dss_reader', 'hash_star_system_address'),
    'read_dss_native_state': ('.dss_reader', 'read_dss_native_state'),
    'FssRecipe': ('.fss_reader', 'FssRecipe'),
    'FssScreen': ('.fss_reader', 'FssScreen'),
    'FssSignal': ('.fss_reader', 'FssSignal'),
    'FssSignals': ('.fss_reader', 'FssSignals'),
    'FssSnapshot': ('.fss_reader', 'FssSnapshot'),
    'FssText': ('.fss_reader', 'FssText'),
    'KNOWN_FSS_RECIPES_BY_BUILD': ('.fss_reader', 'KNOWN_FSS_RECIPES_BY_BUILD'),
    'parse_signal': ('.fss_reader', 'parse_signal'),
    'read_fss_state': ('.fss_reader', 'read_fss_state'),
    'UniverseHub': ('.hub', 'UniverseHub'),
    'LocalRingAsteroidReader': ('.local_reader', 'LocalRingAsteroidReader'),
    'MacroSystemReader': ('.macro_reader', 'MacroSystemReader'),
    'AsteroidMaterialView': ('.models', 'AsteroidMaterialView'),
    'CelestialBodyView': ('.models', 'CelestialBodyView'),
    'LocalEnvironmentView': ('.models', 'LocalEnvironmentView'),
    'MacroSystemView': ('.models', 'MacroSystemView'),
    'NearbySystemView': ('.models', 'NearbySystemView'),
    'ReferenceFrame': ('.models', 'ReferenceFrame'),
    'RingAsteroidView': ('.models', 'RingAsteroidView'),
    'RingBeltView': ('.models', 'RingBeltView'),
    'SignalSourceView': ('.models', 'SignalSourceView'),
    'SpaceLocationView': ('.models', 'SpaceLocationView'),
    'UniverseEvent': ('.models', 'UniverseEvent'),
    'UniverseSnapshot': ('.models', 'UniverseSnapshot'),
    'ResourceStringTableReader': ('.resource_table', 'ResourceStringTableReader'),
}

__all__ = [
    'ASTEROID_CONTENT_HIGH_THRESHOLD',
    'ASTEROID_CONTENT_MEDIUM_THRESHOLD',
    'BUILD_337337',
    'BUILD_4502',
    'KNOWN_UNIVERSE_RECIPES_BY_BUILD',
    'UniverseBuildRecipe',
    'classify_asteroid_content',
    'classify_space_zone',
    'sanitize_native_label',
    'split_body_address',
    'UniverseHub',
    'DssNativeSnapshot',
    'DssPlanetFrame',
    'DssProbeImpact',
    'DssRecipe',
    'DssRingGeometry',
    'DssSystemCache',
    'KNOWN_DSS_RECIPES_BY_BUILD',
    'decode_xor_float',
    'hash_star_system_address',
    'read_dss_native_state',
    'FssRecipe',
    'FssScreen',
    'FssSignal',
    'FssSignals',
    'FssSnapshot',
    'FssText',
    'KNOWN_FSS_RECIPES_BY_BUILD',
    'parse_signal',
    'read_fss_state',
    'LocalRingAsteroidReader',
    'MacroSystemReader',
    'ResourceStringTableReader',
    'AsteroidMaterialView',
    'CelestialBodyView',
    'LocalEnvironmentView',
    'MacroSystemView',
    'NearbySystemView',
    'ReferenceFrame',
    'RingAsteroidView',
    'RingBeltView',
    'SignalSourceView',
    'SpaceLocationView',
    'UniverseEvent',
    'UniverseSnapshot',
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    mod_name, attr_name = target
    value = getattr(importlib.import_module(mod_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
