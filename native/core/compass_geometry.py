"""Zero-dependency shared 3D compass alignment constants and lateral-arc geometry.

Kept in Layer 1 (``native/core/``) so both ``native/hubs/scaleform/hud/compass_math.py`` and
runtime modules under ``src/elite_access/`` share one single source of truth without eagerly
importing the Scaleform package during cold startup.
"""
from __future__ import annotations

import math

COMPASS_ALIGN_ENTER_DEG = 6.5


def _finite_float_pair(azimuth_deg: float, elevation_deg: float) -> tuple[float, float] | None:
    if isinstance(azimuth_deg, bool) or isinstance(elevation_deg, bool):
        return None
    try:
        az = float(azimuth_deg)
        el = float(elevation_deg)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(az) and math.isfinite(el)):
        return None
    return az, el


def compass_lateral_arc_deg(azimuth_deg: float, elevation_deg: float) -> float:
    """True signed lateral angle from the ship's vertical pitch plane (-90..+90 deg).

    Algebraically identical to ``arcsin(vx) = arcsin(cos(el) * sin(az))`` for any unit vector,
    eliminating the ``atan2(vx, vy)`` polar singularity as ``|elevation_deg| -> 90 deg`` while
    working identically on both live twip vectors and synthetic angle-only snapshots.
    """
    pair = _finite_float_pair(azimuth_deg, elevation_deg)
    if pair is None:
        return 0.0
    az, el = pair
    el_rad = math.radians(max(-90.0, min(90.0, el)))
    az_rad = math.radians(az)
    vx = max(-1.0, min(1.0, math.cos(el_rad) * math.sin(az_rad)))
    return math.degrees(math.asin(vx))


def compass_display_horizontal_deg(
    azimuth_deg: float,
    elevation_deg: float,
    *,
    high_el_deg: float = 45.0,
    band_half_width_deg: float = 10.0,
) -> tuple[float, float]:
    """Return ``(lateral_arc_deg, display_horizontal_deg)`` for speech & steering cues.

    Preserves planar ``azimuth_deg`` at low elevation (``|el| <= high_el_deg - band_half_width_deg``),
    blends smoothly via a C1 cubic Hermite smoothstep across the transition band (default
    35..55 deg), and switches to the true spherical lateral arc at high elevation so
    near-zenith/nadir targets never report phantom 90-degree turns or jump at 45 deg.
    """
    pair = _finite_float_pair(azimuth_deg, elevation_deg)
    if pair is None:
        return 0.0, 0.0
    az, el = pair
    lat_deg = compass_lateral_arc_deg(az, el)
    if isinstance(high_el_deg, bool) or isinstance(band_half_width_deg, bool):
        return lat_deg, lat_deg
    center = float(high_el_deg)
    half_w = float(band_half_width_deg)
    if not (math.isfinite(center) and math.isfinite(half_w)):
        return lat_deg, lat_deg
    abs_el = abs(el)
    lo = max(0.0, center - max(0.0, half_w))
    hi = min(90.0, center + max(0.0, half_w))
    if hi <= lo:
        w = 1.0 if abs_el >= hi else 0.0
    elif abs_el <= lo:
        w = 0.0
    elif abs_el >= hi:
        w = 1.0
    else:
        t = (abs_el - lo) / (hi - lo)
        w = t * t * (3.0 - 2.0 * t)
    display_h_deg = (1.0 - w) * az + w * lat_deg
    return lat_deg, display_h_deg
