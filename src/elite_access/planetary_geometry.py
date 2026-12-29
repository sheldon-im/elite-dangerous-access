"""Universal spherical-geometry helpers for planetary approach & descent guidance.

Computes exact line-of-sight horizon distance, ship-nose dive angle (``alpha``),
and surface-touchdown glide angle (``beta``) from ``Status.json`` ``PlanetRadius``,
``Altitude``, and HUD target slant distance using the law of cosines.

Scale-invariant across all celestial body radii (tiny moons through super-Earths).
Falls back cleanly to flat-tangent approximation when ``planet_radius_m`` is unknown.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

OC_BAND_MAX_RADIUS_RATIO = 0.28
OC_BAND_FALLBACK_MAX_ALT_M = 250_000.0
OC_MIN_DIVE_ALT_M = 26_000.0

DIVE_SLOPE_ENTER_MIN_DEG = 32.0
DIVE_SLOPE_ENTER_MAX_DEG = 48.0
DIVE_SURFACE_ENTER_MIN_DEG = 24.0

DIVE_SLOPE_HOLD_MIN_DEG = 25.0
DIVE_SLOPE_HOLD_MAX_DEG = 52.0
DIVE_SURFACE_HOLD_MIN_DEG = 18.0

DIVE_PREP_SHIP_MIN_DEG = 25.0
DIVE_PREP_SURFACE_MIN_DEG = 16.0
DIVE_PREP_RESET_SHIP_DEG = 18.0
DIVE_PREP_RESET_SURFACE_DEG = 10.0

OCCLUSION_HORIZON_MARGIN = 1.02
MIN_VALID_PLANET_RADIUS_M = 10_000.0


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


@dataclass(frozen=True)
class PlanetaryApproachGeometry:
    """Exact spherical approach geometry between ship, planet center, and surface target."""

    horizon_dist_km: float | None
    ship_dive_deg: float
    surface_glide_deg: float
    target_occluded: bool
    in_oc_band: bool


def max_orbital_cruise_band_alt_m(planet_radius_m: Any = None) -> float:
    """Return upper altitude limit (m) where dive-corridor transitions stay strictly ordered.

    At ``h <= 0.28 * R``, the ship dive angle ``alpha`` when surface glide angle
    ``beta`` reaches 24 deg is always <= 44.5 deg, guaranteeing the 32..48 deg
    descent window can never be skipped on any body size.
    """
    r_m = _finite_number(planet_radius_m)
    if r_m is not None and r_m >= MIN_VALID_PLANET_RADIUS_M:
        return r_m * OC_BAND_MAX_RADIUS_RATIO
    return OC_BAND_FALLBACK_MAX_ALT_M


def is_in_orbital_cruise_band(altitude_m: Any, planet_radius_m: Any = None) -> bool:
    """Return True when ``altitude_m`` is finite, non-negative, and within the OC band."""
    alt_m = _finite_number(altitude_m)
    if alt_m is None or alt_m < 0.0:
        return False
    return alt_m <= max_orbital_cruise_band_alt_m(planet_radius_m)


def compute_planetary_approach_geometry(
    altitude_m: Any,
    target_dist_km: Any,
    planet_radius_m: Any = None,
) -> PlanetaryApproachGeometry | None:
    """Compute spherical horizon, ship dive angle, and surface glide angle for a surface target."""
    alt_m = _finite_number(altitude_m)
    d_km = _finite_number(target_dist_km)
    if alt_m is None or d_km is None:
        return None
    alt_km = alt_m / 1000.0
    if alt_km <= 0.5 or d_km <= 0.5:
        return None

    r_m = _finite_number(planet_radius_m)
    if r_m is not None and r_m >= MIN_VALID_PLANET_RADIUS_M:
        r_km = r_m / 1000.0
        d_hor_sq = alt_km * (2.0 * r_km + alt_km)
        d_hor = math.sqrt(d_hor_sq)
        sin_alpha = max(-1.0, min(1.0, (d_hor_sq + d_km * d_km) / (2.0 * (r_km + alt_km) * d_km)))
        sin_beta = max(-1.0, min(1.0, (d_hor_sq - d_km * d_km) / (2.0 * r_km * d_km)))
        ship_dive_deg = math.degrees(math.asin(sin_alpha))
        surface_glide_deg = math.degrees(math.asin(sin_beta))
        target_occluded = bool(d_km > d_hor * OCCLUSION_HORIZON_MARGIN)
    else:
        d_hor = None
        ship_dive_deg = math.degrees(math.asin(min(1.0, max(0.0, alt_km / d_km))))
        surface_glide_deg = ship_dive_deg
        target_occluded = False

    return PlanetaryApproachGeometry(
        horizon_dist_km=d_hor,
        ship_dive_deg=ship_dive_deg,
        surface_glide_deg=surface_glide_deg,
        target_occluded=target_occluded,
        in_oc_band=is_in_orbital_cruise_band(alt_m, r_m),
    )


def compute_glide_slope_deg(
    altitude_m: Any,
    target_dist_km: Any,
    planet_radius_m: Any = None,
) -> float | None:
    """Return ship-nose dive angle (deg) toward a surface target, or ``None`` if invalid."""
    geom = compute_planetary_approach_geometry(altitude_m, target_dist_km, planet_radius_m)
    return geom.ship_dive_deg if geom is not None else None


__all__ = [
    'DIVE_PREP_RESET_SHIP_DEG',
    'DIVE_PREP_RESET_SURFACE_DEG',
    'DIVE_PREP_SHIP_MIN_DEG',
    'DIVE_PREP_SURFACE_MIN_DEG',
    'DIVE_SLOPE_ENTER_MAX_DEG',
    'DIVE_SLOPE_ENTER_MIN_DEG',
    'DIVE_SLOPE_HOLD_MAX_DEG',
    'DIVE_SLOPE_HOLD_MIN_DEG',
    'DIVE_SURFACE_ENTER_MIN_DEG',
    'DIVE_SURFACE_HOLD_MIN_DEG',
    'MIN_VALID_PLANET_RADIUS_M',
    'OCCLUSION_HORIZON_MARGIN',
    'OC_BAND_FALLBACK_MAX_ALT_M',
    'OC_BAND_MAX_RADIUS_RATIO',
    'OC_MIN_DIVE_ALT_M',
    'PlanetaryApproachGeometry',
    'compute_glide_slope_deg',
    'compute_planetary_approach_geometry',
    'is_in_orbital_cruise_band',
    'max_orbital_cruise_band_alt_m',
]
