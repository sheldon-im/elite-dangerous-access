"""Data contracts, enums, and configuration models for CelestialSafetyGuard."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, IntEnum
import math
from typing import Any

VALID_GUARD_MODES: tuple[str, ...] = ('off', 'alert_only', 'balanced', 'assisted')
VALID_DETOUR_POLICIES: tuple[str, ...] = ('never', 'emergency_only', 'auto')
VALID_AUDIO_MODES: tuple[str, ...] = ('off', 'emergency_only', 'auto')


class FlightPhase(Enum):
    """Ten mutually exclusive flight phases derived from Status.Flags/Flags2 + Journal."""

    DOCKED_OR_LANDED = 'docked_or_landed'
    HYPERSPACE = 'hyperspace'
    POST_JUMP_ARRIVAL = 'post_jump_arrival'
    SUPERCRUISE_SCOOPING = 'supercruise_scooping'
    SUPERCRUISE_SCA = 'supercruise_sca'
    SUPERCRUISE_FSD_CHARGING = 'supercruise_fsd_charging'
    SUPERCRUISE_CRUISE = 'supercruise_cruise'
    ORBITAL_CRUISE = 'orbital_cruise'
    GLIDE_AND_SURFACE = 'glide_and_surface'
    NORMAL_SPACE_FLIGHT = 'normal_space_flight'


class TargetIntent(Enum):
    """Player navigation target intent classified from LocationTargetingSystem types."""

    SURFACE_LANDING = 'surface_landing'
    RING_OR_RES_DROP = 'ring_or_res_drop'
    ORBITAL_STATION_APPROACH = 'orbital_station_approach'
    STAR_OR_JUMP = 'star_or_jump'
    NONE_OR_OTHER = 'none_or_other'


class SafetyTier(IntEnum):
    """Four-tier non-coercive celestial safety escalation levels."""

    CLEAR = 0
    AWARENESS = 1
    ADVISORY_DETOUR = 2
    EMERGENCY = 3


def phase_group_for_phase(phase: FlightPhase) -> str:
    """Map a ``FlightPhase`` into a bypass-compatibility phase group."""
    if phase in (FlightPhase.DOCKED_OR_LANDED, FlightPhase.HYPERSPACE):
        return 'reset'
    if phase in (FlightPhase.ORBITAL_CRUISE, FlightPhase.GLIDE_AND_SURFACE):
        return 'orbital_surface'
    if phase == FlightPhase.NORMAL_SPACE_FLIGHT:
        return 'normal_space'
    return 'supercruise'


def normalize_locked_target_id(value: Any) -> int | None:
    """Normalize numeric ``locked_target_id``; return ``None`` when ``< 0`` or invalid."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _normalize_choice(value: Any, allowed: tuple[str, ...], default: str) -> str:
    if isinstance(value, str):
        cleaned = value.strip().casefold()
        if cleaned in allowed:
            return cleaned
    return default


@dataclass(frozen=True)
class GuardConfig:
    """Orthogonal configuration axes for CelestialSafetyGuard."""

    celestial_guard_mode: str = 'balanced'
    beacon_detour_policy: str = 'auto'
    celestial_audio_mode: str = 'auto'

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            'celestial_guard_mode',
            _normalize_choice(self.celestial_guard_mode, VALID_GUARD_MODES, 'balanced'),
        )
        object.__setattr__(
            self,
            'beacon_detour_policy',
            _normalize_choice(self.beacon_detour_policy, VALID_DETOUR_POLICIES, 'auto'),
        )
        object.__setattr__(
            self,
            'celestial_audio_mode',
            _normalize_choice(self.celestial_audio_mode, VALID_AUDIO_MODES, 'auto'),
        )


@dataclass(frozen=True)
class BypassScope:
    """Target/body-scoped 1-shot bypass identity for ``Left Alt + X``."""

    system_address: int = 0
    locked_target_id: int | None = None
    body_name: str = ''
    phase_group: str = 'supercruise'

    def __post_init__(self) -> None:
        sys_addr = (
            self.system_address
            if (not isinstance(self.system_address, bool) and isinstance(self.system_address, int) and self.system_address > 0)
            else 0
        )
        object.__setattr__(self, 'system_address', sys_addr)
        object.__setattr__(self, 'locked_target_id', normalize_locked_target_id(self.locked_target_id))
        body = self.body_name.strip() if isinstance(self.body_name, str) else ''
        object.__setattr__(self, 'body_name', body)
        pg = self.phase_group.strip() if isinstance(self.phase_group, str) and self.phase_group.strip() else 'supercruise'
        object.__setattr__(self, 'phase_group', pg)

    def matches(self, current: BypassScope) -> bool:
        """Return True while ``current`` remains within the same target/body/phase scope."""
        if self.phase_group == 'reset' or current.phase_group == 'reset':
            return False
        if self.phase_group != current.phase_group:
            return False
        if self.system_address > 0 and current.system_address > 0 and self.system_address != current.system_address:
            return False
        if self.locked_target_id is not None:
            return current.locked_target_id == self.locked_target_id
        if current.locked_target_id is not None:
            return False
        self_body = self.body_name.casefold()
        cur_body = current.body_name.casefold()
        if bool(self_body) != bool(cur_body):
            return False
        return self_body == cur_body


@dataclass(frozen=True)
class SafetySituationInput:
    """Raw per-tick inputs for ``CelestialSituationBuilder.build``."""

    now_mono: float = 0.0
    docked: bool = False
    landed: bool = False
    hyperspace: bool = False
    supercruise: bool = False
    glide_mode: bool = False
    has_lat_long: bool = False
    orbital_cruise_active: bool = False
    fsd_charging: bool = False
    sca_active: bool = False
    fuel_scooping: bool = False
    fuel_scoop_rate_active: bool | None = None
    fuel_pct: float | None = None
    heat_pct: float | None = None
    overheating: bool = False
    impact_warning: bool = False
    sco_active: bool = False
    post_jump_arrival_active: bool = False
    docking_granted: bool = False
    system_address: int = 0
    location_body: str = ''
    location_body_id: int | None = None
    nav_target: Any = None
    radar_snap: Any = None
    compass_snap: Any = None
    beacon_active: bool = False
    lookahead_scale: float = 1.0
    target_obscured: bool = False
    manual_steering_toward_threat: bool = False
    gui_focus: int | None = 0
    window_focused: bool = True
    dashboard_open: bool = False
    docking_computer_active: bool = False
    compass_mode: int | None = None
    body_physics: Any = None
    nearby_bodies: tuple[Any, ...] = ()


@dataclass(frozen=True)
class CelestialSituation:
    """Normalized flight phase, target intent, thermal rate, and 3D celestial threat state.

    All 3D local vectors (``target_local_ruf``, ``threat_local_ruf``) use ship-local
    ``(Right, Up, Forward)`` unit coordinates matching ``RadarSphere`` and ``CollisionSpatialSnapshot``.
    """

    now_mono: float = 0.0
    phase: FlightPhase = FlightPhase.NORMAL_SPACE_FLIGHT
    target_intent: TargetIntent = TargetIntent.NONE_OR_OTHER
    scoop_grace_active: bool = False
    docking_released: bool = False
    heat_pct: float | None = None
    heat_rate_pct_per_s: float = 0.0
    overheating: bool = False
    impact_warning: bool = False
    sco_active: bool = False
    lookahead_scale: float = 1.0
    beacon_active: bool = False
    system_address: int = 0
    location_body: str = ''
    locked_target_id: int | None = None
    target_name: str = ''
    target_type_code: int | None = None
    target_local_ruf: tuple[float, float, float] | None = None
    threat_present: bool = False
    threat_body: str = ''
    threat_body_class: str = 'unknown'
    threat_is_danger_rgba: bool = False
    threat_is_hazard: bool = False
    threat_in_front: bool = False
    threat_uz: float = 0.0
    threat_local_ruf: tuple[float, float, float] | None = None
    threat_off_axis_deg: float = 180.0
    threat_angular_radius_deg: float = 0.0
    threat_clearance_deg: float = 180.0
    threat_distance_norm: float = 0.0
    is_intended_body: bool = False
    target_obscured: bool = False
    target_angular_sep_deg: float | None = None
    manual_steering_toward_threat: bool = False
    gui_focus: int | None = 0
    window_focused: bool = True
    dashboard_open: bool = False
    docking_computer_active: bool = False

    def to_bypass_scope(self) -> BypassScope:
        """Build the matching ``BypassScope`` for this situation."""
        body = self.threat_body or self.location_body or self.target_name
        return BypassScope(
            system_address=self.system_address,
            locked_target_id=self.locked_target_id,
            body_name=body,
            phase_group=phase_group_for_phase(self.phase),
        )


@dataclass(frozen=True)
class SafetyDecision:
    """Layer 2 arbitration & presentation output for one evaluation tick."""

    tier: SafetyTier = SafetyTier.CLEAR
    reason: str = 'clear'
    phase: FlightPhase = FlightPhase.NORMAL_SPACE_FLIGHT
    target_intent: TargetIntent = TargetIntent.NONE_OR_OTHER
    bypass_active: bool = False
    detour_active: bool = False
    detour_entered: bool = False
    detour_exited: bool = False
    detour_cleared_geometrically: bool = False
    detour_local_ruf: tuple[float, float, float] | None = None
    detour_direction_code: str | None = None
    detour_slew_converged: bool = False
    slew_error_deg: float | None = None
    override_beacon_target: bool = False
    suppress_target_beacon: bool = False
    speech_event: str | None = None
    speech_ko: str | None = None
    speech_en: str | None = None
    speech_priority: int = 0
    audio_cue_active: bool = False
    audio_level: int = 0
    audio_pan: float = 0.0
    audio_pitch_bend: float = 1.0
    planetary_monitor_owns_presentation: bool = False
    lookahead_scale: float = 1.0
    manual_steering_yielded: bool = False

    @property
    def detour_compass_vector(self) -> tuple[float, float, float] | None:
        """Convert ``detour_local_ruf`` ``(Right, Up, Forward)`` to compass ``(Right, Forward, Up)``."""
        v = self.detour_local_ruf
        if v is None or len(v) != 3 or not all(math.isfinite(c) for c in v):
            return None
        return (v[0], v[2], v[1])

    def speech_text(self, lang: str | None = None) -> str | None:
        """Return localized speech string for ``lang`` (or active mod language)."""
        from ..i18n import is_korean

        use_ko = is_korean(lang)
        return self.speech_ko if use_ko else self.speech_en


__all__ = [
    'BypassScope',
    'CelestialSituation',
    'FlightPhase',
    'GuardConfig',
    'SafetyDecision',
    'SafetySituationInput',
    'SafetyTier',
    'TargetIntent',
    'VALID_AUDIO_MODES',
    'VALID_DETOUR_POLICIES',
    'VALID_GUARD_MODES',
    'normalize_locked_target_id',
    'phase_group_for_phase',
]
