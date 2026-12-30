"""Immutable typed views for Odyssey on-foot 3D world telemetry and navigation targets."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from .constants import FLOOR_DELTA_THRESHOLD_M


@dataclass(frozen=True)
class OnFootPlayerPose:
    """Player 3D world position, local orthonormal basis, speed, and gaze pitch."""

    world_pos: tuple[float, float, float]
    right: tuple[float, float, float]
    up: tuple[float, float, float]
    forward: tuple[float, float, float]
    velocity: tuple[float, float, float] = (0.0, 0.0, 0.0)
    speed_m_s: float = 0.0
    heading_deg: float | None = None
    gaze_pitch_deg: float | None = None
    eye_pos: tuple[float, float, float] | None = None
    pose_yaw_source: str = 'eye'  # 'eye' | 'body_fallback'


@dataclass(frozen=True)
class OnFootVitals:
    """Player suit vitals combining live ``StatusManager`` and bounded DataStore views."""

    health: float | None = None
    oxygen: float | None = None
    temperature_k: float | None = None
    gravity_g: float | None = None
    suit_name: str = ''
    suit_type: str = ''
    suit_grade: int | None = None
    loadout_name: str = ''
    low_oxygen: bool = False
    low_health: bool = False
    breathable_atmosphere: bool = False
    tool_progress: float | None = None
    tool_progress_text: str = ''


@dataclass(frozen=True)
class OnFootTarget:
    """A verified 3D (or compass-derived) on-foot navigation target."""

    target_id: str
    category: str  # 'vendor' | 'terminal' | 'elevator' | 'npc' | 'ship' | 'interactable'
    kind: str
    name: str
    role: str = ''
    world_pos: tuple[float, float, float] | None = None
    local_xyz: tuple[float, float, float] | None = None
    distance_m: float = 0.0
    azimuth_deg: float = 0.0
    elevation_deg: float = 0.0
    floor_delta_m: float = 0.0
    vendor_type: int = 0
    entity_addr: int = 0
    has_exact_3d: bool = True

    @property
    def floor_relation(self) -> str:
        """Return ``'upper'``, ``'lower'``, or ``'same'`` relative to player local-up axis."""
        if self.floor_delta_m >= FLOOR_DELTA_THRESHOLD_M:
            return 'upper'
        if self.floor_delta_m <= -FLOOR_DELTA_THRESHOLD_M:
            return 'lower'
        return 'same'

    @property
    def unit_local_xyz(self) -> tuple[float, float, float]:
        """Normalized direction vector in player local frame ``(right, up, forward)``."""
        if self.local_xyz is not None:
            lx, ly, lz = self.local_xyz
            mag = math.sqrt(lx * lx + ly * ly + lz * lz)
            if mag > 1e-4:
                return (lx / mag, ly / mag, lz / mag)
        az_rad = math.radians(self.azimuth_deg)
        el_rad = math.radians(self.elevation_deg)
        cos_el = math.cos(el_rad)
        return (math.sin(az_rad) * cos_el, math.sin(el_rad), math.cos(az_rad) * cos_el)

    def to_record(self) -> dict[str, Any]:
        return {
            'target_id': self.target_id,
            'category': self.category,
            'kind': self.kind,
            'name': self.name,
            'role': self.role,
            'distance_m': round(self.distance_m, 2),
            'azimuth_deg': round(self.azimuth_deg, 1),
            'elevation_deg': round(self.elevation_deg, 1),
            'floor_delta_m': round(self.floor_delta_m, 2),
            'floor_relation': self.floor_relation,
            'has_exact_3d': self.has_exact_3d,
        }


# Re-exported from Layer 1 core models to preserve zero cross-hub and cold-import boundaries.
from native.core.humanoid_models import OnFootInteractionPrompt  # noqa: E402, F401

@dataclass(frozen=True)
class HumanoidStateSnapshot:
    """Unified read-only snapshot of Odyssey on-foot player pose, vitals, and nearby targets."""

    captured_mono: float = 0.0
    on_foot: bool = False
    flags2: int = 0
    zone: str = 'not_on_foot'
    player_entity_addr: int = 0
    pose: OnFootPlayerPose | None = None
    vitals: OnFootVitals | None = None
    targets: tuple[OnFootTarget, ...] = ()
    interaction_prompt: OnFootInteractionPrompt | None = None
    dialogue_subtitle: str = ''
    current_body_name: str = ''
    current_system_name: str = ''
    is_non_combat_environment: bool | None = None
    own_ship_hull_pos: tuple[float, float, float] | None = None
    own_ship_ring_fwd: tuple[float, float, float] | None = None
    dynamic_obstacles: tuple[tuple[float, float, float, float], ...] = ()
    read_duration_ms: float = 0.0

    def targets_by_category(self, category: str) -> tuple[OnFootTarget, ...]:
        return tuple(t for t in self.targets if t.category == category)
