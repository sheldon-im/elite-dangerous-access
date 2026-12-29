"""Zero-dependency shared 3D compass alignment constants and lateral-arc geometry.

Kept in Layer 1 (``native/core/``) so both ``native/hubs/scaleform/hud/compass_math.py`` and
runtime modules under ``src/elite_access/`` share one single source of truth without eagerly
importing the Scaleform package during cold startup.
"""
from __future__ import annotations

import math

COMPASS_ALIGN_ENTER_DEG = 6.5


def compass_lateral_arc_deg(azimuth_deg: float, elevation_deg: float) -> float:
    """True signed lateral angle from the ship's vertical pitch plane (-90..+90 deg).

    Algebraically identical to ``arcsin(vx) = arcsin(cos(el) * sin(az))`` for any unit vector,
    eliminating the ``atan2(vx, vy)`` polar singularity as ``|elevation_deg| -> 90 deg`` while
    working identically on both live twip vectors and synthetic angle-only snapshots.
    """
    if not (math.isfinite(azimuth_deg) and math.isfinite(elevation_deg)):
        return 0.0
    el_rad = math.radians(max(-90.0, min(90.0, float(elevation_deg))))
    az_rad = math.radians(float(azimuth_deg))
    vx = max(-1.0, min(1.0, math.cos(el_rad) * math.sin(az_rad)))
    return math.degrees(math.asin(vx))


def compass_display_horizontal_deg(
    azimuth_deg: float,
    elevation_deg: float,
    *,
    high_el_deg: float = 45.0,
) -> tuple[float, float]:
    """Return ``(lateral_arc_deg, display_horizontal_deg)`` for speech & steering cues.

    Preserves planar ``azimuth_deg`` below ``high_el_deg`` and switches smoothly to the true
    spherical lateral arc at high elevation so near-zenith/nadir targets never report phantom
    90-degree left/right turns.
    """
    lat_deg = compass_lateral_arc_deg(azimuth_deg, elevation_deg)
    display_h_deg = lat_deg if abs(float(elevation_deg)) >= float(high_el_deg) else float(azimuth_deg)
    return lat_deg, display_h_deg
