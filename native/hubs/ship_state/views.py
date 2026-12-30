"""Typed immutable ship telemetry views, snapshot container, and bilingual formatter."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from elite_access.i18n import current_language
from native.hubs.ship_state.bridges.collision import CollisionSpatialSnapshot
from native.hubs.ship_state.bridges.docking import DockingPadSnapshot
from native.hubs.ship_state.bridges.radar import RadarSnapshot
from native.core.location_types import split_body_address
from native.core.status import LiveStatusSnapshot
from .constants import (
    _RE_SC_LEADING_PROMPT,
    _RE_SC_SPACES,
    _SPEED_OF_LIGHT_M_S,
)


@dataclass(frozen=True)
class ShipFuelView:
    """Live 1-hop ``FuelManager`` telemetry (including live burn rate)."""

    main_current: float
    main_capacity: float
    reservoir_current: float
    reservoir_capacity: float
    burn_rate_t_per_s: float | None = None

    @property
    def burn_rate_t_per_hr(self) -> float | None:
        if self.burn_rate_t_per_s is None:
            return None
        return self.burn_rate_t_per_s * 3600.0

    @property
    def main_percent(self) -> float | None:
        if self.main_capacity <= 0.0:
            return None
        return max(0.0, min(100.0, (self.main_current / self.main_capacity) * 100.0))


@dataclass(frozen=True)
class ShipHeatView:
    """Live 1-hop ``VesselHeatComponent`` + ``HeatManager`` HUD-normalized thermal state.

    ``heat_ratio`` is normalized to the Scaleform HUD gauge (``1.0 == 100%`` HUD heat,
    i.e. raw ``thermal_energy / thermal_capacity`` divided by ``1.5``).
    """

    heat_ratio: float
    thermal_energy: float | None = None
    thermal_capacity: float | None = None

    @property
    def heat_percent(self) -> float:
        return self.heat_ratio * 100.0

    @property
    def overheating(self) -> bool:
        return self.heat_ratio >= 1.0


@dataclass(frozen=True)
class ShipCargoView:
    """Live 1-hop ``CargoBuckets`` capacity and load."""

    used: int
    capacity: int
    mass_tonnes: float = 0.0

    @property
    def is_full(self) -> bool:
        return self.capacity > 0 and self.used >= self.capacity


@dataclass(frozen=True)
class ShipPhysicsView:
    """Live 1-hop ``ShipPhysicsComponent`` 3D attitude, velocity, and mass."""

    ship_pos: tuple[float, float, float]
    ship_right: tuple[float, float, float]
    ship_up: tuple[float, float, float]
    ship_forward: tuple[float, float, float]
    linear_velocity: tuple[float, float, float]
    angular_velocity: tuple[float, float, float]
    speed_m_s: float
    total_mass_t: float | None = None
    pitch_deg: float | None = None
    roll_deg: float | None = None
    yaw_deg: float | None = None
    physics_body_addr: int = 0


@dataclass(frozen=True)
class ShipFsdView:
    """Live 1-hop ``ShipHyperdriveComponent`` state, charge, and cooldown."""

    state_code: int
    state_name: str
    charge_elapsed_s: float = 0.0
    charge_duration_s: float = 0.0
    cooldown_elapsed_s: float = 0.0
    cooldown_duration_s: float = 0.0

    @property
    def charge_ratio(self) -> float:
        if self.charge_duration_s <= 0.0:
            return 0.0
        return max(0.0, min(1.0, self.charge_elapsed_s / self.charge_duration_s))

    @property
    def cooldown_ratio(self) -> float:
        if self.cooldown_duration_s <= 0.0:
            return 0.0
        return max(0.0, min(1.0, self.cooldown_elapsed_s / self.cooldown_duration_s))


@dataclass(frozen=True)
class ShipEngineView:
    """Live 1-hop ``EngineSystem`` speed (normal space & Supercruise) and throttle ratio."""

    speed_m_s: float
    throttle_ratio: float | None = None
    speed_ratio: float | None = None

    @property
    def speed_c(self) -> float | None:
        if self.speed_m_s < 0.01 * _SPEED_OF_LIGHT_M_S:
            return None
        return self.speed_m_s / _SPEED_OF_LIGHT_M_S


@dataclass(frozen=True)
class ShipAssistView:
    """Live 1-hop assist, sensor, scan-warning, and targeting flags."""

    docking_computer_installed: bool = False
    docking_computer_phase: int = 0
    auto_dock_enabled: bool = False
    auto_launch_enabled: bool = False
    supercruise_assist_active: bool = False
    night_vision_enabled: bool = False
    is_being_scanned: bool = False
    has_target: bool = False
    target_resolved: bool = False
    has_subtarget: bool = False
    has_native_altitude: bool = False
    native_altitude_m: float | None = None


@dataclass(frozen=True)
class ShipNavTargetView:
    """Live 1-hop LocationTargetingSystem + CockpitHUD navigation destination & Supercruise approach."""

    locked_target_id: int = -1
    system_target_count: int = 0
    target_name: str = ''
    target_system: str = ''
    target_type_code: int | None = None
    target_type_name: str = ''
    target_type_token: str = ''
    body_address: int = 0
    target_radius_m: float | None = None
    distance_m: float | None = None
    compass_mode: int = 1
    compass_mode_name: str = 'hidden'
    cruise_approach_active: bool = False
    safe_disengage_ready: bool = False
    target_closing_or_aligned: bool = False
    cruise_dist_m: float | None = None
    cruise_dist_min_m: float | None = None
    cruise_dist_max_m: float | None = None
    cruise_speed_m_s: float | None = None
    cruise_speed_max_m_s: float | None = None

    @property
    def has_locked_target(self) -> bool:
        return self.locked_target_id >= 0 or bool(self.target_name)

    @property
    def body_id(self) -> int | None:
        if self.body_address <= 0:
            return None
        _, bid = split_body_address(self.body_address)
        return bid

    @property
    def system_address(self) -> int | None:
        if self.body_address <= 0:
            return None
        sys_addr, _ = split_body_address(self.body_address)
        return sys_addr if sys_addr > 0 else None

    @property
    def best_distance_m(self) -> float | None:
        if self.cruise_approach_active and self.cruise_dist_m is not None and self.cruise_dist_m > 0.0:
            return self.cruise_dist_m
        if self.distance_m is not None and self.distance_m >= 0.0:
            return self.distance_m
        if self.cruise_dist_m is not None and self.cruise_dist_m > 0.0:
            return self.cruise_dist_m
        return None

    @property
    def speed_too_fast(self) -> bool:
        return (
            self.cruise_approach_active
            and self.cruise_speed_m_s is not None
            and self.cruise_speed_max_m_s is not None
            and self.cruise_speed_max_m_s > 0.0
            and self.cruise_speed_m_s > self.cruise_speed_max_m_s
        )

    @property
    def distance_in_range(self) -> bool:
        return (
            self.cruise_approach_active
            and self.cruise_dist_m is not None
            and self.cruise_dist_max_m is not None
            and self.cruise_dist_max_m > 0.0
            and self.cruise_dist_m <= self.cruise_dist_max_m
        )

    @property
    def eta_seconds(self) -> float | None:
        dist = self.best_distance_m
        spd = self.cruise_speed_m_s
        if dist is None or spd is None or spd <= 1.0:
            return None
        eta = dist / spd
        return eta if (math.isfinite(eta) and 0.0 <= eta <= 3600.0 * 24.0) else None


def _clean_ship_computer_msg(raw: str | None) -> str:
    if not isinstance(raw, str) or '\0' in raw:
        return ''
    cleaned = _RE_SC_SPACES.sub(' ', raw.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ')).strip()
    cleaned = _RE_SC_LEADING_PROMPT.sub('', cleaned).strip()
    if not cleaned or cleaned.startswith('$') or cleaned.startswith('&'):
        return ''
    return cleaned


def _format_life_support_mmss(seconds: float | None) -> str | None:
    if seconds is None or not math.isfinite(seconds) or seconds <= 0.0 or seconds > 86400.0:
        return None
    total = int(round(seconds))
    mins, secs = divmod(total, 60)
    return f'{mins}:{secs:02d}'


@dataclass(frozen=True)
class ShipComputerView:
    """Unified 1-hop ``CockpitInfoPanelController`` alerts + ``CockpitInfoPanelApp`` ship computer feed."""

    navigation_alert: int = 0
    proximity_alert: int = 0
    missile_alert: int = 0
    torpedo_alert: int = 0
    limpet_alert: int = 0
    heat_alert_level: int = 0
    flight_alert: int = 0
    life_support_alarm: int = 0
    life_support_failure_s: float | None = None
    leaving_scenario_alert: int = 0
    danger_indicator_visible: bool = False
    info_panel_res_addr: int = 0
    info_panel_res_owner_slot: int = 0
    pending_native_messages: tuple[str, ...] = ()
    recent_messages: tuple[str, ...] = ()
    new_log_entries: tuple[str, ...] = ()
    log_last_index: int | None = None
    log_num_added: int | None = None
    middle_notification: str | None = None
    right_notification: str | None = None
    alarm_text: str | None = None
    flight_alarm_text: str | None = None
    generic_message: str | None = None
    life_support_time: str | None = None
    life_support_label: str | None = None
    objectives: tuple[dict[str, Any], ...] = ()
    headlocked_text: str | None = None
    raw_snapshot: Any = None

    @property
    def life_support_active(self) -> bool:
        return self.life_support_alarm > 0

    @property
    def best_life_support_time(self) -> str | None:
        if self.life_support_time:
            return self.life_support_time
        if self.life_support_alarm > 0:
            return _format_life_support_mmss(self.life_support_failure_s)
        return None

    @property
    def latest_message(self) -> str:
        for candidate in (
            self.middle_notification,
            self.right_notification,
            self.generic_message,
            self.alarm_text,
            self.flight_alarm_text,
        ):
            cleaned = _clean_ship_computer_msg(candidate)
            if cleaned:
                return cleaned
        if self.recent_messages:
            return self.recent_messages[-1]
        if self.pending_native_messages:
            return self.pending_native_messages[-1]
        return ''

    @property
    def has_active_alert(self) -> bool:
        return bool(
            self.navigation_alert > 0
            or self.proximity_alert > 0
            or self.missile_alert > 0
            or self.torpedo_alert > 0
            or self.limpet_alert > 0
            or self.flight_alert > 0
            or self.life_support_alarm > 0
            or self.leaving_scenario_alert > 0
            or self.danger_indicator_visible
        )

    def active_alert_labels(self, *, lang: str | None = None) -> tuple[str, ...]:
        """Return concise KO/EN alert labels derived from 1-hop C++ alert states."""
        use_ko = (lang or current_language()) == 'ko'
        out: list[str] = []
        if self.life_support_alarm > 0:
            rem = self.best_life_support_time
            if rem:
                out.append(f'생명유지장치 비상 산소 {rem}' if use_ko else f'Emergency oxygen {rem}')
            else:
                out.append('생명유지장치 경보' if use_ko else 'Life support alarm')
        if self.missile_alert > 0:
            out.append('미사일 접근 경보' if use_ko else 'Incoming missile')
        if self.torpedo_alert > 0:
            out.append('어뢰 접근 경보' if use_ko else 'Incoming torpedo')
        if self.limpet_alert > 0:
            out.append('림펫 접근 경보' if use_ko else 'Incoming limpet')
        if self.proximity_alert >= 2:
            out.append('충돌 경고' if use_ko else 'Impact warning')
        elif self.proximity_alert == 1:
            out.append('근접 경고' if use_ko else 'Proximity warning')
        if self.navigation_alert > 0:
            out.append('항법 감속 경보' if use_ko else 'Slow down alert')
        if self.leaving_scenario_alert > 0:
            out.append('작전 구역 이탈 경고' if use_ko else 'Leaving scenario area')
        return tuple(out)


@dataclass(frozen=True)
class ShipDefenceView:
    """Live 1-hop ``DefenceSystem`` hull integrity and shield telemetry."""

    hull_ratio: float | None = None
    hull_max: float | None = None
    shield_ratio: float | None = None
    shield_max_mj: float | None = None
    shields_up: bool | None = None

    @property
    def hull_percent(self) -> float | None:
        if self.hull_ratio is None:
            return None
        return round(max(0.0, min(1.0, self.hull_ratio)) * 100.0, 1)

    @property
    def shield_percent(self) -> float | None:
        if self.shield_ratio is None:
            return None
        return round(max(0.0, min(1.0, self.shield_ratio)) * 100.0, 1)


@dataclass(frozen=True)
class ShipIdentityView:
    """Live 1-hop entity-verified ship archetype, custom name, and registration ident."""

    ship_type: str = ''
    ship_type_token: str = ''
    ship_name: str = ''
    ship_ident: str = ''


@dataclass(frozen=True)
class LimpetControllerView:
    """One player-owned ``DroneControlModuleComponent`` limpet controller snapshot."""

    modes: tuple[str, ...] = ()
    active_count: int = 0
    max_active: int = 0
    state_code: int = 0

    @property
    def is_collector(self) -> bool:
        return 'collector' in self.modes

    @property
    def is_prospector(self) -> bool:
        return 'prospector' in self.modes

    @property
    def is_multi_mode(self) -> bool:
        return len(self.modes) > 1


@dataclass(frozen=True)
class ShipMiningView:
    """Live 1-hop ``ShipMiningComponent`` + ``DroneControlModuleComponent`` state."""

    controllers: tuple[LimpetControllerView, ...] = ()
    prospected_ids: tuple[tuple[int, int], ...] = ()
    controllers_observed: bool = True

    @property
    def active_collectors(self) -> int:
        return sum(c.active_count for c in self.controllers if c.is_collector)

    @property
    def max_collectors(self) -> int:
        return sum(c.max_active for c in self.controllers if c.is_collector)

    @property
    def active_prospectors(self) -> int:
        return sum(c.active_count for c in self.controllers if c.is_prospector)

    @property
    def max_prospectors(self) -> int:
        return sum(c.max_active for c in self.controllers if c.is_prospector)

    @property
    def total_active_limpets(self) -> int:
        return sum(c.active_count for c in self.controllers)

    @property
    def total_max_limpets(self) -> int:
        return sum(c.max_active for c in self.controllers)

    @property
    def has_collector(self) -> bool:
        return any(c.is_collector for c in self.controllers)

    @property
    def has_prospector(self) -> bool:
        return any(c.is_prospector for c in self.controllers)


@dataclass(frozen=True)
class ShipBodyPhysicsView:
    """Live 1-hop ``CruiseModeComponent`` + ``SpaceLocationComponent`` near-body physics.

    ``direction_ruf`` is normalized to ship-local ``(right, up, forward)`` (``RUF``)
    matching ``RadarSphere`` / ``CollisionSpatialSnapshot`` conventions.
    """

    captured_mono: float = 0.0
    name: str = ''
    distance_m: float | None = None
    radius_m: float | None = None
    is_planet: bool = False
    is_star: bool = False
    same_place: bool = False
    direction_ruf: tuple[float, float, float] | None = None
    body_id: int | None = None


@dataclass(frozen=True)
class NearbyBodyView:
    """Star, planet, or moon from ``SensorSystem + 0xB40`` in ship-local ``RUF`` coordinates."""

    body_id: int
    name: str
    kind: str
    radius_m: float | None
    distance_m: float
    direction_ruf: tuple[float, float, float]


@dataclass(frozen=True)
class NearbyRingView:
    """Planetary ring from ``SensorSystem + 0xB40`` with ship-local ``RUF`` plane vectors."""

    ring_id: int
    parent_body_id: int
    name: str
    inner_m: float
    outer_m: float
    normal_ruf: tuple[float, float, float]
    axis_ruf: tuple[float, float, float]
    center_distance_m: float
    center_dir_ruf: tuple[float, float, float]


@dataclass(frozen=True)
class ShipStateSnapshot:
    """Unified read-only snapshot of all direct-memory ship & flight telemetry."""

    ship_entity_addr: int = 0
    captured_mono: float = 0.0
    status: LiveStatusSnapshot | None = None
    collision: CollisionSpatialSnapshot | None = None
    docking: DockingPadSnapshot | None = None
    radar: RadarSnapshot | None = None
    physics: ShipPhysicsView | None = None
    engine: ShipEngineView | None = None
    fuel: ShipFuelView | None = None
    heat: ShipHeatView | None = None
    cargo: ShipCargoView | None = None
    fsd: ShipFsdView | None = None
    assist: ShipAssistView | None = None
    defence: ShipDefenceView | None = None
    identity: ShipIdentityView | None = None
    nav_target: ShipNavTargetView | None = None
    ship_computer: ShipComputerView | None = None
    mining: ShipMiningView | None = None
    body_physics: ShipBodyPhysicsView | None = None
    nearby_bodies: tuple[NearbyBodyView, ...] = ()
    nearby_rings: tuple[NearbyRingView, ...] = ()
    active_components: tuple[str, ...] = ()

    @property
    def best_attitude_axes(
        self,
    ) -> tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]] | None:
        if self.collision is not None:
            return (self.collision.ship_right, self.collision.ship_up, self.collision.ship_forward)
        if self.physics is not None:
            return (self.physics.ship_right, self.physics.ship_up, self.physics.ship_forward)
        return None

    @property
    def best_heat_percent(self) -> float | None:
        return self.heat.heat_percent if self.heat is not None else None

    @property
    def best_speed_m_s(self) -> float | None:
        base_speed: float | None = None
        if self.engine is not None and self.engine.speed_m_s > 0.0:
            if self.engine.speed_c is not None or self.physics is None or self.physics.speed_m_s <= 0.5:
                base_speed = self.engine.speed_m_s
        if base_speed is None and self.physics is not None:
            base_speed = self.physics.speed_m_s
        if base_speed is None and self.engine is not None:
            base_speed = self.engine.speed_m_s
        if (
            self.nav_target is not None
            and self.nav_target.cruise_approach_active
            and self.nav_target.cruise_speed_m_s is not None
            and self.nav_target.cruise_speed_m_s > 0.0
        ):
            if base_speed is None or self.nav_target.cruise_speed_m_s > base_speed:
                return self.nav_target.cruise_speed_m_s
        return base_speed

    @property
    def best_speed_c(self) -> float | None:
        if self.engine is not None and self.engine.speed_c is not None:
            return self.engine.speed_c
        if (
            self.nav_target is not None
            and self.nav_target.cruise_approach_active
            and self.nav_target.cruise_speed_m_s is not None
            and self.nav_target.cruise_speed_m_s >= 3_000_000.0
        ):
            return self.nav_target.cruise_speed_m_s / 299_792_458.0
        return None

    @property
    def best_cargo_used_and_capacity(self) -> tuple[int, int] | None:
        if self.cargo is not None:
            return (self.cargo.used, self.cargo.capacity)
        return None

    @property
    def best_fuel_main_and_capacity(self) -> tuple[float, float] | None:
        if self.fuel is not None:
            return (self.fuel.main_current, self.fuel.main_capacity)
        return None

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            'ship_entity': hex(self.ship_entity_addr) if self.ship_entity_addr else '0x0',
            'has_status': self.status is not None,
            'has_collision': self.collision is not None,
            'has_docking': self.docking is not None,
            'has_radar': self.radar is not None,
            'heat_percent': round(self.heat.heat_percent, 1) if self.heat is not None else None,
            'fuel_main': round(self.fuel.main_current, 3) if self.fuel is not None else None,
            'fuel_capacity': round(self.fuel.main_capacity, 3) if self.fuel is not None else None,
            'fuel_burn_t_hr': round(self.fuel.burn_rate_t_per_hr, 3) if (self.fuel and self.fuel.burn_rate_t_per_hr is not None) else None,
            'cargo_used': self.cargo.used if self.cargo is not None else None,
            'cargo_capacity': self.cargo.capacity if self.cargo is not None else None,
            'speed_m_s': round(self.best_speed_m_s, 1) if self.best_speed_m_s is not None else None,
            'speed_c': round(self.best_speed_c, 2) if self.best_speed_c is not None else None,
            'total_mass_t': round(self.physics.total_mass_t, 1) if (self.physics and self.physics.total_mass_t is not None) else None,
            'fsd_state': self.fsd.state_name if self.fsd is not None else None,
            'is_being_scanned': self.assist.is_being_scanned if self.assist is not None else None,
            'supercruise_assist': self.assist.supercruise_assist_active if self.assist is not None else None,
            'hull_percent': self.defence.hull_percent if self.defence is not None else None,
            'shield_percent': self.defence.shield_percent if self.defence is not None else None,
            'ship_type': self.identity.ship_type if (self.identity and self.identity.ship_type) else None,
            'ship_name': self.identity.ship_name if (self.identity and self.identity.ship_name) else None,
            'ship_ident': self.identity.ship_ident if (self.identity and self.identity.ship_ident) else None,
            'nav_target_name': self.nav_target.target_name if (self.nav_target and self.nav_target.target_name) else None,
            'nav_target_distance_m': (
                round(self.nav_target.best_distance_m, 1)
                if (self.nav_target and self.nav_target.best_distance_m is not None)
                else None
            ),
            'nav_compass_mode': self.nav_target.compass_mode_name if self.nav_target is not None else None,
            'safe_disengage_ready': self.nav_target.safe_disengage_ready if self.nav_target is not None else None,
            'ship_computer_latest': (
                self.ship_computer.latest_message
                if (self.ship_computer is not None and self.ship_computer.latest_message)
                else None
            ),
            'ship_computer_alerts': (
                list(self.ship_computer.active_alert_labels(lang='en'))
                if self.ship_computer is not None
                else []
            ),
            'ship_computer_message_count': (
                len(self.ship_computer.recent_messages)
                if self.ship_computer is not None
                else 0
            ),
            'prospected_asteroid_count': (
                len(self.mining.prospected_ids)
                if self.mining is not None
                else 0
            ),
            'limpet_controller_count': (
                len(self.mining.controllers)
                if self.mining is not None
                else 0
            ),
            'active_collectors': self.mining.active_collectors if self.mining is not None else 0,
            'max_collectors': self.mining.max_collectors if self.mining is not None else 0,
            'active_prospectors': self.mining.active_prospectors if self.mining is not None else 0,
            'max_prospectors': self.mining.max_prospectors if self.mining is not None else 0,
            'has_body_physics': bool(
                self.body_physics is not None and (self.body_physics.is_planet or self.body_physics.is_star)
            ),
            'nearby_body_count': len(self.nearby_bodies),
            'nearby_ring_count': len(self.nearby_rings),
            'active_components': list(self.active_components),
        }


def format_ship_telemetry_summary(snapshot: ShipStateSnapshot | None, *, lang: str | None = None) -> str:
    """Format concise KO/EN live ship telemetry (heat, fuel, cargo, speed, warnings)."""
    if snapshot is None:
        return ''
    use_ko = (lang or current_language()) == 'ko'
    parts: list[str] = []
    if snapshot.heat is not None:
        hp = int(round(snapshot.heat.heat_percent))
        parts.append(f'열 {hp}%' if use_ko else f'heat {hp}%')
    if snapshot.fuel is not None:
        if snapshot.fuel.main_capacity > 0.0:
            fuel_str = f'{snapshot.fuel.main_current:.2f}/{snapshot.fuel.main_capacity:.2f}t'
        else:
            fuel_str = f'{snapshot.fuel.main_current:.2f}t'
        if snapshot.fuel.burn_rate_t_per_hr is not None and snapshot.fuel.burn_rate_t_per_hr > 0.01:
            burn_str = f' ({snapshot.fuel.burn_rate_t_per_hr:.2f}t/h)'
        else:
            burn_str = ''
        parts.append((f'연료 {fuel_str}{burn_str}') if use_ko else (f'fuel {fuel_str}{burn_str}'))
    if snapshot.cargo is not None and snapshot.cargo.capacity > 0:
        parts.append(
            f'화물 {snapshot.cargo.used}/{snapshot.cargo.capacity}t'
            if use_ko
            else f'cargo {snapshot.cargo.used}/{snapshot.cargo.capacity}t'
        )
    if snapshot.best_speed_c is not None:
        c_str = f'{snapshot.best_speed_c:.1f}c' if snapshot.best_speed_c >= 1.0 else f'{snapshot.best_speed_c:.2f}c'
        parts.append(f'속도 {c_str}' if use_ko else f'speed {c_str}')
    elif snapshot.best_speed_m_s is not None and snapshot.best_speed_m_s >= 1.0:
        spd_val = snapshot.best_speed_m_s
        if spd_val >= 1_000_000.0:
            s_str = f'{spd_val / 1_000_000.0:.2f}Mm/s'
        elif spd_val >= 1_000.0:
            s_str = f'{spd_val / 1_000.0:.1f}km/s'
        else:
            s_str = f'{int(round(spd_val))}m/s' if use_ko else f'{int(round(spd_val))} m/s'
        parts.append(f'속도 {s_str}' if use_ko else f'speed {s_str}')
    if snapshot.assist is not None:
        if snapshot.assist.is_being_scanned:
            parts.append('스캔 감지됨' if use_ko else 'scan detected')
        if snapshot.assist.supercruise_assist_active:
            parts.append('슈퍼크루즈 어시스트' if use_ko else 'supercruise assist')
    if snapshot.ship_computer is not None:
        for lbl in snapshot.ship_computer.active_alert_labels(lang=lang):
            if lbl not in parts:
                parts.append(lbl)
    return ', '.join(parts)
