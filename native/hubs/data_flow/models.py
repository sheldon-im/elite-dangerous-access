"""Typed read-only data models for the native DataFlowHub."""
from __future__ import annotations

from collections.abc import Mapping
import copy
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any


@dataclass(frozen=True)
class GameSessionView:
    """Live session and vehicle-context flags from DataStore /gameState."""

    is_online: bool = False
    is_supercruise: bool = False
    is_hyperspace: bool = False
    is_charging_fsd: bool = False
    is_fss: bool = False
    is_srv: bool = False
    is_fighter: bool = False
    is_shuttle: bool = False
    is_multicrew: bool = False
    is_training: bool = False
    is_tutorial_flow: bool = False
    is_cqc: bool = False
    has_carrier_access: bool = False
    is_carrier_owner: bool = False
    platform: str = ''


@dataclass(frozen=True)
class CommanderView:
    """Live commander identity, credits, ARX, merits, and legal status."""

    commander_name: str = ''
    credits: int | None = None
    arx: int | None = None
    merits: int | None = None
    legal_state: str | None = None
    avatar_icon: str = ''


@dataclass(frozen=True)
class RouteHop:
    """One star system hop along the plotted galaxy route."""

    star_system: str
    star_class: str = ''
    distance_ly: float | None = None
    system_address: int | None = None
    star_pos: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class LocationRouteView:
    """Live location, station, nav-target destination, and plotted route hops."""

    star_system: str = ''
    body_name: str = ''
    station_name: str = ''
    station_type: str = ''
    station_faction: str = ''
    station_government: str = ''
    station_economy: str = ''
    station_market_id: int | None = None
    destination_name: str = ''
    destination_system: str = ''
    destination_body_id: int | None = None
    route_hops: tuple[RouteHop, ...] = ()
    route_remaining_jumps: int = 0

    @property
    def route_destination(self) -> str:
        if self.route_hops:
            return self.route_hops[-1].star_system
        return ''


@dataclass(frozen=True)
class CargoItemView:
    """One commodity entry in the commander's live cargo hold."""

    name: str
    localised_name: str = ''
    count: int = 0
    stolen: int = 0

    @property
    def display_name(self) -> str:
        return self.localised_name or self.name


@dataclass(frozen=True)
class ModuleItemView:
    """One fitted module entry from DataStore /Spaceship/Modules."""

    slot: str
    item: str
    localised_name: str = ''
    health_pct: float | None = None
    power: float | None = None
    priority: int | None = None
    on: bool = True

    @property
    def display_name(self) -> str:
        return self.localised_name or self.item


@dataclass(frozen=True)
class InventoryModulesView:
    """Live cargo inventory, cargo bay summary, and fitted ship modules."""

    cargo_items: tuple[CargoItemView, ...] = ()
    cargo_used: int = 0
    cargo_capacity: int | None = None
    cargo_mass_t: float = 0.0
    modules: tuple[ModuleItemView, ...] = ()
    ship_type: str = ''
    ship_name: str = ''
    ship_ident: str = ''


@dataclass(frozen=True)
class MissionItemView:
    """One mission entry from DataStore /MissionBoard."""

    mission_id: str
    name: str
    faction: str = ''
    destination_system: str = ''
    destination_station: str = ''
    reward: int | None = None
    completed: bool = False


@dataclass(frozen=True)
class MissionsView:
    """Live active and completed mission lists."""

    active: tuple[MissionItemView, ...] = ()
    completed: tuple[MissionItemView, ...] = ()

    @property
    def active_count(self) -> int:
        return len(self.active)

    @property
    def completed_count(self) -> int:
        return len(self.completed)


@dataclass(frozen=True)
class CommsNotificationsView:
    """Live ship-computer messages, starport news, and server notices."""

    recent_messages: tuple[str, ...] = ()
    new_messages: tuple[str, ...] = ()
    server_status_message: str = ''
    starport_news: tuple[str, ...] = ()


@dataclass(frozen=True)
class GalaxyMapCameraView:
    """Live 3D Galaxy Map camera orientation, position, and cursor selection state."""

    pitch_deg: float = 0.0
    yaw_deg: float = 0.0
    zoom: float = 0.0
    pivot_pos: tuple[float, float, float] = (0.0, 0.0, 0.0)
    eye_pos: tuple[float, float, float] = (0.0, 0.0, 0.0)
    right_vec: tuple[float, float, float] = (1.0, 0.0, 0.0)
    up_vec: tuple[float, float, float] = (0.0, 1.0, 0.0)
    forward_vec: tuple[float, float, float] = (0.0, 0.0, 1.0)
    forward_xz: tuple[float, float, float] = (0.0, 0.0, 1.0)
    hovered_system_address: int | None = None
    selected_system_address: int | None = None
    camera_sector: str = ''


@dataclass(frozen=True)
class GalaxyMapStarView:
    """One star system rendered in the Galaxy Map with 3-tier native name resolution."""

    system_address: int
    star_system: str
    star_class: str = ''
    star_pos: tuple[float, float, float] = (0.0, 0.0, 0.0)
    is_selected: bool = False
    name_source: str = 'unknown'


@dataclass(frozen=True)
class GalaxyMapSnapshot:
    """Read-only native Galaxy Map snapshot combining camera basis and emitted stars."""

    captured_mono: float = 0.0
    build_id: str = ''
    camera: GalaxyMapCameraView = GalaxyMapCameraView()
    stars: tuple[GalaxyMapStarView, ...] = ()
    active_render_count: int = 0
    hovered_star: GalaxyMapStarView | None = None
    selected_star: GalaxyMapStarView | None = None
    max_stars: int | None = None


@dataclass(frozen=True)
class RefineryBinView:
    """One refinery bin, hopper, or unallocated slot entry from ``RefineryModule``."""

    name: str = ''
    fill_pct: int = 0

    @property
    def is_empty(self) -> bool:
        return not self.name and self.fill_pct <= 0


@dataclass(frozen=True)
class RefineryView:
    """Live 1-hop ``RefineryModule`` state (bins, hopper, unallocated, jam status)."""

    installed: bool = False
    capacity: int = 0
    bins: tuple[RefineryBinView, ...] = ()
    hopper: tuple[RefineryBinView, ...] = ()
    unallocated: tuple[RefineryBinView, ...] = ()

    @property
    def occupied_bins(self) -> int:
        return sum(1 for b in self.bins if not b.is_empty)

    @property
    def empty_bins(self) -> int:
        total = self.capacity if self.capacity > 0 else len(self.bins)
        return max(0, total - self.occupied_bins)

    @property
    def is_jammed(self) -> bool:
        return self.installed and bool(self.unallocated) and self.empty_bins == 0


@dataclass(frozen=True)
class ResourceIgnoreListView:
    """Live 1-hop ``PlayerResourceIgnoreListComponent`` ignored commodity/mineral list."""

    ignored_resources: tuple[str, ...] = ()


@dataclass(frozen=True)
class DataFlowEvent:
    """Deterministic native state-delta event emitted by DataFlowHub without Journal files."""

    kind: str
    domain: str
    payload: dict[str, Any]
    observed_mono: float


@dataclass(frozen=True)
class DataFlowSnapshot:
    """Unified read-only snapshot of all non-ship game data domains."""

    captured_mono: float = 0.0
    generation: int = 0
    build_id: str = ''
    source_roots: tuple[str, ...] = ()
    entity_pools: tuple[str, ...] = ()
    etds_subsystem_count: int = 0
    session: GameSessionView = GameSessionView()
    commander: CommanderView = CommanderView()
    location_route: LocationRouteView = LocationRouteView()
    inventory_modules: InventoryModulesView = InventoryModulesView()
    missions: MissionsView = MissionsView()
    comms: CommsNotificationsView = CommsNotificationsView()
    refinery: RefineryView | None = None
    ignore_list: ResourceIgnoreListView | None = None
    extra_contexts: Mapping[str, Mapping[str, Any]] | None = None

    def __post_init__(self) -> None:
        if self.extra_contexts is not None:
            def _freeze(val: Any) -> Any:
                if isinstance(val, Mapping):
                    return MappingProxyType({str(k): _freeze(v) for k, v in val.items()})
                if isinstance(val, list):
                    return [_freeze(item) for item in val]
                return copy.deepcopy(val)

            frozen = {
                str(root_name): _freeze(dict(tree)) if isinstance(tree, Mapping) else MappingProxyType({'value': _freeze(tree)})
                for root_name, tree in self.extra_contexts.items()
            }
            object.__setattr__(self, 'extra_contexts', MappingProxyType(frozen))

    def query(self, domain: str) -> Any:
        """Query a single data domain view (or ``'all'`` for the full snapshot)."""
        key = str(domain or '').strip().lower()
        mapping: dict[str, Any] = {
            'all': self,
            'session': self.session,
            'commander': self.commander,
            'location_route': self.location_route,
            'location': self.location_route,
            'route': self.location_route,
            'inventory_modules': self.inventory_modules,
            'cargo': self.inventory_modules,
            'modules': self.inventory_modules,
            'missions': self.missions,
            'comms': self.comms,
            'refinery': self.refinery,
            'ignore_list': self.ignore_list,
            'mining': {'refinery': self.refinery, 'ignore_list': self.ignore_list},
            'extra_contexts': self.extra_contexts,
        }
        return mapping.get(key)

    def to_cargo_dict(self) -> dict[str, Any]:
        """Project live cargo into the companion-compatible dict schema (zero disk reads)."""
        inv = self.inventory_modules
        items = [
            {
                'Name': item.name,
                'Name_Localised': item.display_name,
                'Count': item.count,
                'Stolen': item.stolen,
            }
            for item in inv.cargo_items
            if item.count > 0
        ]
        count = inv.cargo_used if inv.cargo_used > 0 else sum(item.count for item in inv.cargo_items)
        return {
            'event': 'Cargo',
            'Vessel': 'Ship',
            'Count': int(count),
            'Inventory': items,
        }

    def to_nav_route_dict(self) -> dict[str, Any]:
        """Project live plotted route into the companion-compatible dict schema (zero disk reads)."""
        hops = []
        for hop in self.location_route.route_hops:
            entry: dict[str, Any] = {'StarSystem': hop.star_system}
            if hop.system_address is not None:
                entry['SystemAddress'] = hop.system_address
            if hop.star_pos is not None:
                entry['StarPos'] = [hop.star_pos[0], hop.star_pos[1], hop.star_pos[2]]
            if hop.star_class:
                entry['StarClass'] = hop.star_class
            if hop.distance_ly is not None:
                entry['Distance'] = hop.distance_ly
            hops.append(entry)
        return {
            'event': 'NavRoute',
            'Route': hops,
        }

    def to_modules_info_dict(self) -> dict[str, Any]:
        """Project live fitted modules into the companion-compatible dict schema (zero disk reads)."""
        mods = []
        for mod in self.inventory_modules.modules:
            entry: dict[str, Any] = {
                'Slot': mod.slot,
                'Item': mod.item,
                'Item_Localised': mod.display_name,
                'On': mod.on,
            }
            if mod.power is not None:
                entry['Power'] = mod.power
            if mod.priority is not None:
                entry['Priority'] = mod.priority
            if mod.health_pct is not None:
                entry['Health'] = round(max(0.0, min(100.0, mod.health_pct)) / 100.0, 4)
            mods.append(entry)
        return {
            'event': 'ModuleInfo',
            'Modules': mods,
        }
