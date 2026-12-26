"""Pure geometry, 20 Hz reprojection, sticky target selection, and hysteresis for Mining Sonar."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Collection, Sequence

from native.universe.models import ReferenceFrame, RingAsteroidView

from .horizon_beacon import HORIZON_CHIME_GAIN


AIM_CONE_ENTER_DEG = 11.0
AIM_CONE_EXIT_DEG = 15.0
SECONDARY_CONE_DEG = 65.0
MAX_SONAR_RANGE_M = 12000.0
MAX_SECONDARY_RANGE_M = 2500.0
MAX_SECONDARY_ROCKS = 3

OPTIMAL_RANGE_MIN_ENTER_M = 180.0
OPTIMAL_RANGE_MAX_ENTER_M = 450.0
OPTIMAL_RANGE_MIN_EXIT_M = 150.0
OPTIMAL_RANGE_MAX_EXIT_M = 500.0
RANGE_CHIME_COOLDOWN_S = 1.8
ACTIVE_MINING_HOLD_MAX_RANGE_M = 600.0

STICKY_SWITCH_MARGIN_M = 120.0
STICKY_SWITCH_RATIO = 0.65

PRIMARY_TONE_MAX_GAIN = 0.56
AIM_CHIME_GAIN = HORIZON_CHIME_GAIN
RANGE_CHIME_GAIN = HORIZON_CHIME_GAIN
SECONDARY_PING_MIN_GAIN = 0.06
SECONDARY_PING_MAX_GAIN = 0.16
SECONDARY_PING_MIN_PERIOD_S = 1.10
SECONDARY_PING_MAX_PERIOD_S = 2.40

STALE_TIMEOUT_NS = 3_500_000_000


@dataclass(frozen=True)
class ProjectedAsteroid:
    """One eligible unprospected asteroid projected into the current ship-local frame."""

    persist_id: tuple[int, int]
    distance_m: float
    surface_m: float
    radius_m: float
    fwd_m: float
    right_m: float
    up_m: float
    azimuth_deg: float
    elevation_deg: float
    off_axis_deg: float
    in_front: bool
    unit_vec: tuple[float, float, float]  # Synthizer (+X right, +Y forward, +Z up)
    is_active_mining: bool = False


@dataclass(frozen=True)
class MiningSonarSelection:
    """Selected primary aim target and up to 3 ambient secondary forward-cone rocks."""

    primary: ProjectedAsteroid | None = None
    secondary: tuple[ProjectedAsteroid, ...] = ()
    eligible_count: int = 0


def compute_asteroid_aim_pan(
    azimuth_deg: float,
    *,
    in_front: bool = True,
    aim_enter_deg: float = AIM_CONE_ENTER_DEG,
) -> float:
    """Map target azimuth (-180..+180 deg) to steer-toward-sound stereo pan (-1 left .. +1 right).

    Positive azimuth (asteroid to RIGHT) pans RIGHT (+pan) so the pilot turns RIGHT toward it.
    Rear-hemisphere targets hold full-strength pan toward the shortest turn direction.
    """
    _ = aim_enter_deg
    if not math.isfinite(azimuth_deg):
        return 0.0
    az = float(azimuth_deg)
    mag = abs(az)
    if in_front and mag < 1.5:
        return 0.0
    direction = 1.0 if az >= 0.0 else -1.0
    if not in_front or mag >= 90.0:
        return direction
    norm = min(1.0, mag / 90.0)
    pan_mag = 0.18 + 0.82 * (norm ** 0.72)
    return round(max(-1.0, min(1.0, direction * pan_mag)), 4)


def compute_asteroid_aim_pitch(elevation_deg: float) -> float:
    """Map target elevation (-90..+90 deg) to smooth 330 Hz sine pitch bend (0.66..1.50)."""
    if not math.isfinite(elevation_deg):
        return 1.0
    el = max(-90.0, min(90.0, float(elevation_deg)))
    if abs(el) < 1.0:
        return 1.0
    mag = (abs(el) / 90.0) ** 0.75
    if el > 0.0:
        return round(min(1.50, 1.0 + mag * 0.50), 4)
    return round(max(0.66, 1.0 - mag * 0.34), 4)


def compute_secondary_ping_params(surface_m: float) -> tuple[float, float, float]:
    """Return ``(period_s, gain, pitch_bend)`` for a calm ambient secondary rock ping."""
    d = max(50.0, min(MAX_SECONDARY_RANGE_M, float(surface_m)))
    frac = (d - 50.0) / max(1.0, MAX_SECONDARY_RANGE_M - 50.0)
    period_s = SECONDARY_PING_MIN_PERIOD_S + frac * (SECONDARY_PING_MAX_PERIOD_S - SECONDARY_PING_MIN_PERIOD_S)
    proximity = 1.0 - frac
    gain = SECONDARY_PING_MIN_GAIN + (SECONDARY_PING_MAX_GAIN - SECONDARY_PING_MIN_GAIN) * (proximity ** 0.85)
    pitch = 0.84 + 0.20 * proximity
    return round(period_s, 3), round(gain, 4), round(pitch, 4)


def is_in_optimal_mining_range(surface_m: float | None, *, was_in_range: bool) -> bool:
    """Evaluate optimal laser-mining surface range with hysteresis (180..450 m / 150..500 m)."""
    if surface_m is None or not math.isfinite(surface_m) or surface_m < 0.0:
        return False
    d = float(surface_m)
    if was_in_range:
        return OPTIMAL_RANGE_MIN_EXIT_M <= d <= OPTIMAL_RANGE_MAX_EXIT_M
    return OPTIMAL_RANGE_MIN_ENTER_M <= d <= OPTIMAL_RANGE_MAX_ENTER_M


def is_aimed_at_asteroid(off_axis_deg: float | None, *, in_front: bool, was_aimed: bool) -> bool:
    """Evaluate forward aim-cone lock with hysteresis (<=11 deg enter, >15 deg exit)."""
    if not in_front or off_axis_deg is None or not math.isfinite(off_axis_deg):
        return False
    threshold = AIM_CONE_EXIT_DEG if was_aimed else AIM_CONE_ENTER_DEG
    return float(off_axis_deg) <= threshold


def project_ring_asteroids(
    asteroids: Sequence[RingAsteroidView],
    *,
    ref_frame: ReferenceFrame | None = None,
    excluded_persist_ids: Collection[tuple[int, int]] = (),
    active_mining_persist_id: tuple[int, int] | None = None,
    max_range_m: float = MAX_SONAR_RANGE_M,
) -> list[ProjectedAsteroid]:
    """Filter eligible unprospected rocks (plus optional active-mining hold <= 600 m) and reproject."""
    if not asteroids:
        return []
    excluded = set(excluded_persist_ids) if excluded_persist_ids else set()
    use_frame = ref_frame is not None and ref_frame.is_valid()
    out: list[ProjectedAsteroid] = []
    for rock in asteroids:
        pid = getattr(rock, 'persist_id', None)
        if pid is None or getattr(rock, 'is_depleted', False):
            continue
        is_held = bool(active_mining_persist_id is not None and pid == active_mining_persist_id)
        if not is_held:
            if getattr(rock, 'is_prospected', False) or pid in excluded:
                continue
        radius_m = max(0.0, float(getattr(rock, 'radius_m', 0.0) or 0.0))
        if use_frame:
            wp = getattr(rock, 'world_pos', None)
            if not (isinstance(wp, tuple) and len(wp) == 3):
                continue
            fwd_m, right_m, up_m = ref_frame.project_point(wp[0], wp[1], wp[2])
            dist_m = math.sqrt(fwd_m * fwd_m + right_m * right_m + up_m * up_m)
            if not math.isfinite(dist_m) or dist_m < 1e-3:
                continue
            surface_m = max(0.0, dist_m - radius_m)
            if surface_m > max_range_m or (is_held and surface_m > ACTIVE_MINING_HOLD_MAX_RANGE_M):
                continue
            in_front = fwd_m >= 0.0
            az_deg = math.degrees(math.atan2(right_m, fwd_m))
            el_deg = math.degrees(math.asin(max(-1.0, min(1.0, up_m / dist_m))))
            off_deg = math.degrees(math.acos(max(-1.0, min(1.0, fwd_m / dist_m))))
            uvec = (right_m / dist_m, fwd_m / dist_m, up_m / dist_m)
        else:
            dist_m = float(getattr(rock, 'distance_m', 0.0) or 0.0)
            surface_m = float(getattr(rock, 'surface_m', dist_m) or 0.0)
            if (
                not math.isfinite(dist_m)
                or dist_m < 1e-3
                or not math.isfinite(surface_m)
                or surface_m > max_range_m
                or (is_held and surface_m > ACTIVE_MINING_HOLD_MAX_RANGE_M)
            ):
                continue
            fwd_m = float(getattr(rock, 'fwd_m', 0.0) or 0.0)
            right_m = float(getattr(rock, 'right_m', 0.0) or 0.0)
            up_m = float(getattr(rock, 'up_m', 0.0) or 0.0)
            mag = math.sqrt(fwd_m * fwd_m + right_m * right_m + up_m * up_m)
            if mag < 1e-3:
                continue
            in_front = fwd_m >= 0.0
            az_deg = math.degrees(math.atan2(right_m, fwd_m))
            el_deg = math.degrees(math.asin(max(-1.0, min(1.0, up_m / mag))))
            off_deg = math.degrees(math.acos(max(-1.0, min(1.0, fwd_m / mag))))
            uvec = (right_m / mag, fwd_m / mag, up_m / mag)
        out.append(
            ProjectedAsteroid(
                persist_id=pid,
                distance_m=dist_m,
                surface_m=surface_m,
                radius_m=radius_m,
                fwd_m=fwd_m,
                right_m=right_m,
                up_m=up_m,
                azimuth_deg=az_deg,
                elevation_deg=el_deg,
                off_axis_deg=off_deg,
                in_front=in_front,
                unit_vec=uvec,
                is_active_mining=is_held,
            )
        )
    return out


def select_sonar_targets(
    projected: Sequence[ProjectedAsteroid],
    *,
    sticky_persist_id: tuple[int, int] | None = None,
    max_secondary: int = MAX_SECONDARY_ROCKS,
) -> MiningSonarSelection:
    """Select active-mining rock (when held <= 600 m) or sticky closest unprospected rock + up to 3 secondaries."""
    if not projected:
        return MiningSonarSelection()

    held = next((r for r in projected if r.is_active_mining), None)
    unprospected = [r for r in projected if not r.is_active_mining]
    ranked = sorted(
        unprospected,
        key=lambda r: (r.surface_m, r.off_axis_deg, r.persist_id),
    )

    if held is not None:
        primary = held
    else:
        best = ranked[0]
        primary = best
        if sticky_persist_id is not None:
            sticky_rock = next((r for r in unprospected if r.persist_id == sticky_persist_id), None)
            if sticky_rock is not None:
                dramatically_closer = (
                    (best.surface_m + STICKY_SWITCH_MARGIN_M) < sticky_rock.surface_m
                    and best.surface_m < (sticky_rock.surface_m * STICKY_SWITCH_RATIO)
                )
                if not dramatically_closer:
                    primary = sticky_rock

    secondary: list[ProjectedAsteroid] = []
    for rock in ranked:
        if rock.persist_id == primary.persist_id:
            continue
        if rock.in_front and rock.off_axis_deg <= SECONDARY_CONE_DEG and rock.surface_m <= MAX_SECONDARY_RANGE_M:
            secondary.append(rock)
            if len(secondary) >= max_secondary:
                break

    return MiningSonarSelection(
        primary=primary,
        secondary=tuple(secondary),
        eligible_count=len(unprospected),
    )
