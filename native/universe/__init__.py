"""Pure in-memory UniverseHub package (external spatial environment)."""
from __future__ import annotations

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
