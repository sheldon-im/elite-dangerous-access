"""Pure planetary body-physics helpers for orbital approach and horizon guidance.

Adapted with credit from ``@oasis1701`` (``my-build`` ``planet_guide.py``).
Computes spherical line-of-sight horizon distance, port arrival elevation angle,
horizon occlusion, and physical angular radius using verified ``ShipBodyPhysicsView``
and ``ShipNavTargetView`` telemetry. Pure math only: zero Scaleform imports, zero OCR.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from .i18n import t

MIN_VALID_BODY_RADIUS_M = 10_000.0
DEFAULT_HORIZON_MARGIN = 1.02


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _norm3(vec: Any) -> tuple[float, float, float] | None:
    if not isinstance(vec, (tuple, list)) or len(vec) != 3:
        return None
    coords = [_finite_float(c) for c in vec]
    if any(c is None for c in coords):
        return None
    x, y, z = float(coords[0]), float(coords[1]), float(coords[2])
    mag = math.sqrt(x * x + y * y + z * z)
    if not math.isfinite(mag) or mag < 1e-6:
        return None
    return (x / mag, y / mag, z / mag)


def horizon_distance_m(radius_m: float, height_m: float) -> float:
    """Return spherical line-of-sight horizon distance in meters from ``height_m`` above ``radius_m``."""
    r = _finite_float(radius_m)
    h = _finite_float(height_m)
    if r is None or h is None or r <= 0.0 or h <= 0.0:
        return 0.0
    return math.sqrt(max(0.0, (r + h) ** 2 - r ** 2))


def arrival_angle_deg(radius_m: float, height_m: float, distance_m: float) -> float:
    """Return arrival elevation angle (deg) at a surface target from ``distance_m`` slant range.

    Positive angles mean the ship is above the target's local horizon; negative angles
    mean the target lies beyond the planetary horizon.
    """
    r = _finite_float(radius_m)
    h = _finite_float(height_m)
    d = _finite_float(distance_m)
    if r is None or h is None or d is None or r <= 0.0 or h < 0.0 or d <= 0.0:
        return 0.0
    centre = r + h
    sin_val = (centre ** 2 - r ** 2 - d ** 2) / (2.0 * r * d)
    return math.degrees(math.asin(max(-1.0, min(1.0, sin_val))))


def is_target_beyond_horizon(
    radius_m: float,
    height_m: float,
    distance_m: float,
    *,
    margin: float = DEFAULT_HORIZON_MARGIN,
) -> bool:
    """Return True when slant ``distance_m`` exceeds spherical horizon distance times ``margin``."""
    r = _finite_float(radius_m)
    h = _finite_float(height_m)
    d = _finite_float(distance_m)
    m = _finite_float(margin)
    if r is None or h is None or d is None or m is None or r <= 0.0 or h <= 0.0 or d <= 0.0 or m <= 0.0:
        return False
    horizon_m = horizon_distance_m(r, h)
    if horizon_m <= 0.0:
        return False
    return d > horizon_m * m


def physical_angular_radius_deg(radius_m: float, distance_m: float) -> float | None:
    """Return true physical angular radius (deg) for ``0 < radius_m < distance_m``."""
    r = _finite_float(radius_m)
    d = _finite_float(distance_m)
    if r is None or d is None or r <= 0.0 or d <= r:
        return None
    return math.degrees(math.asin(min(1.0, r / d)))


def _format_distance_m(metres: float, *, lang: str | None = None) -> str:
    km = metres / 1000.0
    if km >= 1000.0:
        return t('{val:.2f}메가미터', '{val:.2f} megameters', val=km / 1000.0, lang=lang)
    if km >= 10.0:
        return t('{val}킬로미터', '{val} kilometers', val=int(round(km)), lang=lang)
    if km >= 1.0:
        return t('{val:.1f}킬로미터', '{val:.1f} kilometers', val=km, lang=lang)
    return t('{val}미터', '{val} meters', val=int(round(metres)), lang=lang)


@dataclass(frozen=True)
class PlanetaryBodyPhysicsAssessment:
    """Resolved physical planetary geometry and low-latency approach telemetry."""

    body_name: str = ''
    radius_m: float | None = None
    height_m: float | None = None
    distance_m: float | None = None
    body_distance_m: float | None = None
    horizon_m: float | None = None
    arrival_deg: float | None = None
    beyond_horizon: bool = False
    angular_radius_deg: float | None = None
    cruise_speed_kms: float | None = None
    center_dir_ruf: tuple[float, float, float] | None = None


def _norm_label(raw: Any) -> str:
    if not isinstance(raw, str) or '\0' in raw:
        return ''
    return ' '.join(raw.split()).strip().casefold()


def evaluate_planetary_body_physics(
    *,
    body_physics: Any | None = None,
    nav_target: Any | None = None,
    altitude_m: float | None = None,
    planet_radius_m: float | None = None,
    target_dist_m: float | None = None,
    supercruise: bool = False,
    target_is_body: bool = False,
) -> PlanetaryBodyPhysicsAssessment:
    """Resolve physical radius, horizon, arrival angle, and speed fallback without guessing."""
    raw_name = getattr(body_physics, 'name', '') if body_physics is not None else ''
    body_name = raw_name.strip() if isinstance(raw_name, str) and '\0' not in raw_name else ''
    raw_nt_name = getattr(nav_target, 'target_name', '') if nav_target is not None else ''
    is_body_target = bool(
        target_is_body
        or (
            _norm_label(body_name)
            and _norm_label(raw_nt_name)
            and _norm_label(body_name) == _norm_label(raw_nt_name)
        )
    )

    bp_is_planet = bool(getattr(body_physics, 'is_planet', False)) if body_physics is not None else False
    bp_is_star = bool(getattr(body_physics, 'is_star', False)) if body_physics is not None else False
    bp_rad = _finite_float(getattr(body_physics, 'radius_m', None)) if body_physics is not None else None
    bp_dist = _finite_float(getattr(body_physics, 'distance_m', None)) if body_physics is not None else None
    nt_rad = _finite_float(getattr(nav_target, 'target_radius_m', None)) if nav_target is not None else None

    eff_radius = _finite_float(planet_radius_m)
    if eff_radius is None or eff_radius < MIN_VALID_BODY_RADIUS_M:
        if bp_rad is not None and bp_rad >= MIN_VALID_BODY_RADIUS_M and (bp_is_planet or not bp_is_star):
            eff_radius = bp_rad
        elif nt_rad is not None and nt_rad >= MIN_VALID_BODY_RADIUS_M:
            eff_radius = nt_rad
        else:
            eff_radius = None

    eff_height = _finite_float(altitude_m)
    if eff_height is not None and eff_height < 0.0:
        eff_height = None
    if eff_height is None and eff_radius is not None and bp_dist is not None and bp_dist > eff_radius:
        eff_height = bp_dist - eff_radius

    eff_dist: float | None = None
    if not is_body_target:
        eff_dist = _finite_float(target_dist_m)
        if eff_dist is not None and eff_dist <= 0.0:
            eff_dist = None
        if eff_dist is None and nav_target is not None:
            nt_dist = _finite_float(getattr(nav_target, 'best_distance_m', None))
            if nt_dist is not None and nt_dist > 0.0:
                eff_dist = nt_dist

    horizon_m: float | None = None
    if eff_radius is not None and eff_height is not None and eff_height > 0.0:
        horizon_m = horizon_distance_m(eff_radius, eff_height)

    arrival_deg: float | None = None
    beyond_horizon = False
    if eff_radius is not None and eff_height is not None and eff_dist is not None:
        arrival_deg = arrival_angle_deg(eff_radius, eff_height, eff_dist)
        if eff_height > 0.0:
            beyond_horizon = is_target_beyond_horizon(eff_radius, eff_height, eff_dist)

    ang_rad_deg: float | None = None
    if bp_rad is not None and bp_dist is not None and 0.0 < bp_rad < bp_dist:
        ang_rad_deg = physical_angular_radius_deg(bp_rad, bp_dist)

    cruise_speed_kms: float | None = None
    if supercruise and nav_target is not None and bool(getattr(nav_target, 'cruise_approach_active', False)):
        raw_spd = _finite_float(getattr(nav_target, 'cruise_speed_m_s', None))
        if raw_spd is not None and raw_spd > 0.0:
            cruise_speed_kms = raw_spd / 1000.0

    center_dir_ruf: tuple[float, float, float] | None = None
    if body_physics is not None and bool(getattr(body_physics, 'same_place', False)):
        center_dir_ruf = _norm3(getattr(body_physics, 'direction_ruf', None))

    return PlanetaryBodyPhysicsAssessment(
        body_name=body_name,
        radius_m=eff_radius,
        height_m=eff_height,
        distance_m=eff_dist,
        body_distance_m=(bp_dist if (bp_dist is not None and bp_dist > 0.0) else None),
        horizon_m=horizon_m,
        arrival_deg=arrival_deg,
        beyond_horizon=beyond_horizon,
        angular_radius_deg=ang_rad_deg,
        cruise_speed_kms=cruise_speed_kms,
        center_dir_ruf=center_dir_ruf,
    )


def format_horizon_coaching_cue(
    assessment: PlanetaryBodyPhysicsAssessment | None,
    *,
    lang: str | None = None,
) -> str | None:
    """Format a concise KO/EN horizon / arrival-angle coaching cue when geometry is known."""
    if assessment is None:
        return None
    if assessment.beyond_horizon and assessment.horizon_m is not None:
        hor_txt = _format_distance_m(assessment.horizon_m, lang=lang)
        return t(
            '목표가 수평선 너머에 있습니다, 수평선 거리 {hor}',
            'Target is beyond the horizon, horizon distance {hor}',
            hor=hor_txt,
            lang=lang,
        )
    if assessment.arrival_deg is not None and assessment.horizon_m is not None:
        hor_txt = _format_distance_m(assessment.horizon_m, lang=lang)
        ang_v = round(assessment.arrival_deg, 1)
        return t(
            '진입각 {ang}도, 수평선 거리 {hor}',
            'Arrival angle {ang} degrees, horizon distance {hor}',
            ang=ang_v,
            hor=hor_txt,
            lang=lang,
        )
    if assessment.arrival_deg is not None:
        return t(
            '진입각 {ang}도',
            'Arrival angle {ang} degrees',
            ang=round(assessment.arrival_deg, 1),
            lang=lang,
        )
    return None


__all__ = [
    'DEFAULT_HORIZON_MARGIN',
    'MIN_VALID_BODY_RADIUS_M',
    'PlanetaryBodyPhysicsAssessment',
    'arrival_angle_deg',
    'evaluate_planetary_body_physics',
    'format_horizon_coaching_cue',
    'horizon_distance_m',
    'is_target_beyond_horizon',
    'physical_angular_radius_deg',
]
