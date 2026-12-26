"""Typed immutable data models for the pure in-memory UniverseHub."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any


@dataclass(frozen=True)
class ReferenceFrame:
    """Transient observer pose passed into UniverseHub for ship-local 3D projection.

    Passing pose as an immutable value object keeps UniverseHub 100% decoupled
    from ShipStateHub (zero cross-hub imports or bidirectional calls).
    """

    origin: tuple[float, float, float]
    right: tuple[float, float, float]
    up: tuple[float, float, float]
    forward: tuple[float, float, float]

    def is_valid(self) -> bool:
        for vec in (self.origin, self.right, self.up, self.forward):
            if len(vec) != 3 or not all(math.isfinite(float(c)) for c in vec):
                return False
        for axis in (self.right, self.up, self.forward):
            mag2 = axis[0] * axis[0] + axis[1] * axis[1] + axis[2] * axis[2]
            if mag2 < 1e-6:
                return False
        return True

    def project_point(self, wx: float, wy: float, wz: float) -> tuple[float, float, float]:
        """Project world point ``(wx, wy, wz)`` into observer-local ``(fwd_m, right_m, up_m)``."""
        dx = float(wx) - self.origin[0]
        dy = float(wy) - self.origin[1]
        dz = float(wz) - self.origin[2]
        fwd_m = dx * self.forward[0] + dy * self.forward[1] + dz * self.forward[2]
        right_m = dx * self.right[0] + dy * self.right[1] + dz * self.right[2]
        up_m = dx * self.up[0] + dy * self.up[1] + dz * self.up[2]
        return (fwd_m, right_m, up_m)


@dataclass(frozen=True)
class AsteroidMaterialView:
    """One mineral constituent of a prospected asteroid (fair-play gated)."""

    resource_id: int
    name: str
    proportion_pct: float


@dataclass(frozen=True)
class RingAsteroidView:
    """One planetary-ring asteroid read purely from native RingCell slabs.

    Fair-play invariant: ``materials``, ``content_level``, and ``motherlode``
    are populated ONLY when ``is_prospected`` is True (verified via caller-supplied
    ``prospected_ids`` from an attached Prospector Limpet). Unprospected rocks
    expose geometry and ``persist_id`` only.
    """

    persist_id: tuple[int, int]
    world_pos: tuple[float, float, float]
    scale: float
    radius_m: float
    distance_m: float
    surface_m: float
    fwd_m: float = 0.0
    right_m: float = 0.0
    up_m: float = 0.0
    azimuth_deg: float = 0.0
    elevation_deg: float = 0.0
    in_forward_cone: bool = False
    is_prospected: bool = False
    is_depleted: bool = False
    content_level: str = ''
    materials: tuple[AsteroidMaterialView, ...] = ()
    motherlode: str = ''
    cell_addr: int = 0

    @property
    def persist_key(self) -> str:
        return f'{self.persist_id[0]:016x}:{self.persist_id[1]:08x}'


@dataclass(frozen=True)
class LocalEnvironmentView:
    """High-frequency local space snapshot (planetary ring cells and nearby asteroids)."""

    in_planetary_ring: bool = False
    active_ring_cell_count: int = 0
    total_asteroids_scanned: int = 0
    asteroids: tuple[RingAsteroidView, ...] = ()
    nearest_surface_m: float | None = None
    has_reference_frame: bool = False
    ring_addr: int = 0


@dataclass(frozen=True)
class CelestialBodyView:
    """One star, planet, moon, or comet in the current star system."""

    target_id: int
    body_id: int
    system_address: int
    name: str
    body_kind: str
    type_code: int
    radius_m: float = 0.0
    position_m: tuple[float, float, float] | None = None
    distance_ls: float | None = None


@dataclass(frozen=True)
class RingBeltView:
    """One planetary ring, asteroid belt, or belt cluster in the current star system."""

    target_id: int
    body_id: int
    system_address: int
    name: str
    kind: str
    type_code: int
    radius_m: float = 0.0
    position_m: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class SpaceLocationView:
    """One starport, outpost, fleet carrier, megaship, construction site, or surface port."""

    target_id: int
    body_id: int
    system_address: int
    name: str
    location_kind: str
    type_code: int
    radius_m: float = 0.0
    position_m: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class SignalSourceView:
    """One USS, Nav Beacon, or Resource Extraction Site in the current star system."""

    target_id: int
    parent_body_id: int
    system_address: int
    name: str
    signal_kind: str
    subtype_token: str = ''
    type_code: int = 0
    radius_m: float = 0.0
    position_m: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class NearbySystemView:
    """One jumpable neighboring star system listed in LocationTargetingSystem."""

    target_id: int
    system_address: int
    name: str


@dataclass(frozen=True)
class MacroSystemView:
    """Low-frequency macro snapshot of the current star system topology and space zone."""

    star_system: str = ''
    system_address: int = 0
    star_pos: tuple[float, float, float] | None = None
    population: int | None = None
    allegiance: str = ''
    government: str = ''
    economy: str = ''
    space_zone: str = 'unknown'
    bodies: tuple[CelestialBodyView, ...] = ()
    rings_and_belts: tuple[RingBeltView, ...] = ()
    stations_and_ports: tuple[SpaceLocationView, ...] = ()
    signals_and_sites: tuple[SignalSourceView, ...] = ()
    nearby_systems: tuple[NearbySystemView, ...] = ()
    total_targets: int = 0


@dataclass(frozen=True)
class UniverseEvent:
    """One semantic delta emitted by UniverseHub (system/zone/ring transitions)."""

    kind: str
    domain: str
    payload: dict[str, Any]
    observed_mono: float


@dataclass(frozen=True)
class UniverseSnapshot:
    """Combined 2-tier (macro + local) pure in-memory spatial environment snapshot."""

    captured_mono: float = 0.0
    macro_captured_mono: float = 0.0
    local_captured_mono: float = 0.0
    generation: int = 0
    macro: MacroSystemView = field(default_factory=MacroSystemView)
    local: LocalEnvironmentView = field(default_factory=LocalEnvironmentView)

    def query(self, domain: str) -> Any:
        key = (domain or '').strip().lower()
        if key == 'macro':
            return self.macro
        if key == 'local':
            return self.local
        if key == 'bodies':
            return self.macro.bodies
        if key in ('rings', 'rings_and_belts'):
            return self.macro.rings_and_belts
        if key in ('stations', 'stations_and_ports'):
            return self.macro.stations_and_ports
        if key in ('signals', 'signals_and_sites'):
            return self.macro.signals_and_sites
        if key == 'nearby_systems':
            return self.macro.nearby_systems
        if key == 'asteroids':
            return self.local.asteroids
        if key == 'zone':
            return self.macro.space_zone
        if key in ('all', ''):
            return self
        raise KeyError(f'unknown_universe_domain:{domain}')
