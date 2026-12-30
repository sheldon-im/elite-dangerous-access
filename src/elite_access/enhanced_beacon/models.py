"""Core constants, geometry/physics helpers, and dataclasses for Enhanced 3D Beacon."""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from pathlib import Path
import re
from typing import Any

from native.core.compass_geometry import COMPASS_ALIGN_ENTER_DEG

ASSETS_DIR = Path(__file__).resolve().parents[1] / 'assets' / 'soundscape'
MAX_COLLIDER_EMITTERS = 4
SOUNDSCAPE_RADIUS = 1.0
COLLIDER_MAX_GAIN = 0.72
IMPACT_MAX_GAIN = 1.0
PATH_CLEAR_CHIME_GAIN = 0.96
DETOUR_WARNING_CHIME_GAIN = 0.88
DETOUR_WARNING_COOLDOWN_S = 2.5
MIN_BEACON_DUCK_SCALE = 0.58
STALE_COLLIDER_TIMEOUT_NS = 2_500_000_000
IMPACT_COOLDOWN_S = 0.9

_SPEED_UNIT_RE = re.compile(
    r'^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(c|mm/s|km/s|m/s)?\s*$',
    re.IGNORECASE,
)


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)


def _norm3(v: tuple[float, float, float]) -> tuple[float, float, float]:
    if not (len(v) == 3 and all(_is_finite_number(c) for c in v)):
        return (0.0, 1.0, 0.0)
    vx, vy, vz = float(v[0]), float(v[1]), float(v[2])
    mag = math.sqrt(vx * vx + vy * vy + vz * vz)
    if not math.isfinite(mag) or mag < 1e-6:
        return (0.0, 1.0, 0.0)
    return (vx / mag, vy / mag, vz / mag)


def _dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross3(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _angles_from_unit_vec(
    vec: tuple[float, float, float],
    *,
    align_deg: float = COMPASS_ALIGN_ENTER_DEG,
) -> tuple[float, float, float, bool, bool]:
    vx, vy, vz = _norm3(vec)
    in_front = vy >= 0.0
    az = round(math.degrees(math.atan2(vx, vy)), 2)
    el = round(math.degrees(math.asin(max(-1.0, min(1.0, vz)))), 2)
    off = round(math.degrees(math.acos(max(-1.0, min(1.0, vy)))), 2)
    aligned = bool(in_front and off <= align_deg)
    return az, el, off, in_front, aligned


def parse_speed_lookahead_scale(
    speed_text: str | None,
    *,
    supercruise: bool = False,
    speed_ms_fallback: float | None = None,
    speed_ms_native: float | None = None,
    sco_active: bool = False,
) -> tuple[float, float | None]:
    """Parse live speed into ``(lookahead_scale, parsed_speed_mps)``.

    Prefers verified 1-hop native RAM speed (``speed_ms_native`` from ``ShipStateHub``
    ``EngineSystem`` / ``ShipPhysicsComponent``) when provided, falling back to Scaleform
    HUD ``speed_text`` and ``speed_ms_fallback``.

    Returns a continuous predictive-braking lookahead multiplier in ``[1.0, 2.4]``:
    - Supercruise: scales smoothly from ``1.0`` at 30 km/s up to ``2.4`` at >= 20c.
    - Normal space: scales smoothly from ``1.0`` at <= 60 m/s up to ``2.1`` at >= 450 m/s.
    """
    parsed_mps: float | None = None
    if _is_finite_number(speed_ms_native) and float(speed_ms_native) >= 0.0:
        # In low-speed Supercruise (<0.01c), EngineSystem+0x648 can report normal-space thruster
        # speed (~200 m/s) while HUD/CockpitHUD holds the true 30..3000 km/s Supercruise speed.
        if not (supercruise and float(speed_ms_native) < 2_000.0):
            parsed_mps = float(speed_ms_native)
    if parsed_mps is None and isinstance(speed_text, str) and speed_text.strip():
        m = _SPEED_UNIT_RE.match(speed_text.strip())
        if m:
            try:
                val = float(m.group(1).replace(',', ''))
            except ValueError:
                val = -1.0
            unit = (m.group(2) or '').lower()
            if math.isfinite(val) and val >= 0.0:
                if unit == 'c':
                    parsed_mps = val * 299_792_458.0
                elif unit == 'mm/s':
                    parsed_mps = val * 1_000_000.0
                elif unit == 'km/s':
                    parsed_mps = val * 1_000.0
                elif unit == 'm/s' or not supercruise:
                    parsed_mps = val
    if parsed_mps is None and _is_finite_number(speed_ms_fallback) and float(speed_ms_fallback) >= 0.0:
        parsed_mps = float(speed_ms_fallback)

    if parsed_mps is None:
        return (1.15 if supercruise else 1.0), None

    if supercruise:
        # 30 km/s (3e4 m/s) -> 1.0x; 0.1c (3e7 m/s) -> ~1.6x; 20c+ (6e9 m/s) -> 2.4x (capped at 2.0x under SCO)
        ratio = max(1.0, parsed_mps / 30_000.0)
        log_norm = min(1.0, math.log10(ratio) / 5.3)
        max_sc = 2.0 if sco_active else 2.4
        scale = 1.0 + 1.40 * log_norm
        return round(max(1.0, min(max_sc, scale)), 3), parsed_mps

    # Normal space: <= 60 m/s -> 1.0x, 250 m/s -> ~1.55x, 450+ m/s -> 2.1x
    if parsed_mps <= 60.0:
        return 1.0, parsed_mps
    frac = min(1.0, (parsed_mps - 60.0) / 390.0)
    scale = 1.0 + 1.10 * (frac ** 0.85)
    return round(max(1.0, min(2.1, scale)), 3), parsed_mps


def ship_local_linear_velocity(ship_physics: Any | None) -> tuple[float, float, float] | None:
    """Project 1-hop ``ShipPhysicsView.linear_velocity`` into Synthizer local ``(right, fwd, up)`` m/s."""
    if ship_physics is None:
        return None
    vel = getattr(ship_physics, 'linear_velocity', None)
    right = getattr(ship_physics, 'ship_right', None)
    up = getattr(ship_physics, 'ship_up', None)
    fwd = getattr(ship_physics, 'ship_forward', None)
    if not (
        isinstance(vel, tuple) and len(vel) == 3
        and isinstance(right, tuple) and len(right) == 3
        and isinstance(up, tuple) and len(up) == 3
        and isinstance(fwd, tuple) and len(fwd) == 3
    ):
        return None
    if not all(_is_finite_number(x) for x in (*vel, *right, *up, *fwd)):
        return None
    return (_dot3(vel, right), _dot3(vel, fwd), _dot3(vel, up))


def ship_angular_speed_deg_s(ship_physics: Any | None) -> float | None:
    """Return 1-hop ``ShipPhysicsView.angular_velocity`` magnitude in deg/s."""
    if ship_physics is None:
        return None
    ang = getattr(ship_physics, 'angular_velocity', None)
    if not (isinstance(ang, tuple) and len(ang) == 3 and all(_is_finite_number(x) for x in ang)):
        return None
    rad_s = math.sqrt(ang[0] * ang[0] + ang[1] * ang[1] + ang[2] * ang[2])
    if not math.isfinite(rad_s):
        return None
    deg_s = math.degrees(rad_s)
    # Guard against hyperspace/FSD transition physics spikes (observed up to 13,398 deg/s)
    if not math.isfinite(deg_s) or deg_s > 360.0:
        return None
    return deg_s


@dataclass(frozen=True)
class ColliderPoint:
    """One active 3D collider placed at its actual ship-local position (Synthizer Z-up)."""

    collider_id: str
    kind: str  # 'hazard_star' | 'planet_body' | 'normal_obstacle'
    position_unit: tuple[float, float, float]  # (+X right, +Y forward, +Z up)
    gain: float  # 0.0 .. 1.0 relative intensity
    pitch_bend: float  # subtle distance/threat modulation
    threat: float  # 0.0 .. 1.0
    angular_radius_deg: float
    off_axis_deg: float
    distance_metric: float  # radar distance_norm (SC) or meters (normal space)
    escape_hint_unit: tuple[float, float, float] | None = None
    is_hazard: bool = False

    def to_record(self) -> dict[str, Any]:
        return {
            'id': self.collider_id,
            'kind': self.kind,
            'pos': [round(c, 3) for c in self.position_unit],
            'gain': round(self.gain, 3),
            'threat': round(self.threat, 3),
            'ang_rad_deg': round(self.angular_radius_deg, 1),
            'off_axis_deg': round(self.off_axis_deg, 1),
        }


@dataclass(frozen=True)
class GuidedBeaconSolution:
    """Output of one EnhancedBeaconRouter evaluation tick."""

    colliders: tuple[ColliderPoint, ...] = ()
    guided_vector: tuple[float, float, float] = (0.0, 1.0, 0.0)
    guided_azimuth_deg: float = 0.0
    guided_elevation_deg: float = 0.0
    guided_off_axis_deg: float = 0.0
    guided_in_front: bool = True
    guided_aligned: bool = False
    guided_snapshot: Any = None
    detour_active: bool = False
    detour_kind: str | None = None
    detour_entered: bool = False
    path_just_cleared: bool = False
    beacon_duck_scale: float = 1.0
    lookahead_scale: float = 1.0
    primary_collider_position: tuple[float, float, float] | None = None
    safe_disengage_ready: bool = False
    speed_too_fast: bool = False
    nav_distance_m: float | None = None
    nav_eta_s: float | None = None
    telemetry_source: str = 'hud'
    intentional_body_approach: bool = False
    detour_reason: str | None = None
    detour_alert_chime: bool = False
    detour_slew_converged: bool = True
    safety_tier: int = 0
    safety_reason: str | None = None
    ring_stage: str | None = None
    ring_name: str | None = None
    slant_approach: bool = False

    def to_record(self) -> dict[str, Any]:
        return {
            'detour_active': self.detour_active,
            'detour_kind': self.detour_kind,
            'path_just_cleared': self.path_just_cleared,
            'beacon_duck_scale': round(self.beacon_duck_scale, 3),
            'lookahead_scale': round(self.lookahead_scale, 3),
            'collider_count': len(self.colliders),
            'colliders': [c.to_record() for c in self.colliders],
            'guided_az': round(self.guided_azimuth_deg, 1),
            'guided_el': round(self.guided_elevation_deg, 1),
            'guided_off': round(self.guided_off_axis_deg, 1),
            'safe_disengage_ready': self.safe_disengage_ready,
            'speed_too_fast': self.speed_too_fast,
            'nav_distance_m': round(self.nav_distance_m, 1) if self.nav_distance_m is not None else None,
            'nav_eta_s': round(self.nav_eta_s, 1) if self.nav_eta_s is not None else None,
            'telemetry_source': self.telemetry_source,
            'intentional_body_approach': self.intentional_body_approach,
            'detour_reason': self.detour_reason,
            'ring_stage': self.ring_stage,
            'ring_name': self.ring_name,
            'slant_approach': self.slant_approach,
        }


def _clone_compass_snapshot(
    base_snap: Any,
    vec: tuple[float, float, float],
    *,
    align_deg: float = COMPASS_ALIGN_ENTER_DEG,
) -> Any:
    """Return a CompassSnapshot-compatible copy updated with a guided 3D vector."""
    az, el, off, in_front, aligned = _angles_from_unit_vec(vec, align_deg=align_deg)
    if base_snap is not None and hasattr(base_snap, '__dataclass_fields__'):
        return replace(
            base_snap,
            active=True,
            in_front=in_front,
            prev_dir=(1 if in_front else 3),
            vector=(round(vec[0], 4), round(vec[1], 4), round(vec[2], 4)),
            azimuth_deg=az,
            elevation_deg=el,
            off_axis_deg=off,
            aligned=aligned,
            scoop_path_error=None,
        )
    from native.hubs.scaleform.models import CompassSnapshot
    return CompassSnapshot(
        active=True,
        in_front=in_front,
        prev_dir=(1 if in_front else 3),
        vector=(round(vec[0], 4), round(vec[1], 4), round(vec[2], 4)),
        azimuth_deg=az,
        elevation_deg=el,
        off_axis_deg=off,
        aligned=aligned,
        validated=True,
        source='enhanced_beacon',
    )
