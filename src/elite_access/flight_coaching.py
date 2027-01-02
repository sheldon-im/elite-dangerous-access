"""Normal-space Roll+Pitch maneuver and low-speed precision coaching."""
from __future__ import annotations

import math
import time
from typing import Any

from .combat_arbiter import format_precision_speed_warning, format_roll_pitch_coaching

MANEUVER_ROLL_PITCH_MIN_AZ_DEG = 55.0
MANEUVER_ROLL_PITCH_MAX_EL_DEG = 45.0
MANEUVER_ROLL_PITCH_BEHIND_OFF_DEG = 75.0
MANEUVER_ROLL_PITCH_HOLD_S = 1.5
MANEUVER_ROLL_PITCH_COOLDOWN_S = 20.0
PRECISION_SPEED_WARN_MS = 115.0
PRECISION_THROTTLE_WARN_RATIO = 0.65
PRECISION_SPEED_COOLDOWN_S = 12.0


def _is_finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


class ManeuverCoachingMonitor:
    """Stateful cooldown/hold tracker for normal-space maneuver & precision coaching."""

    def __init__(self) -> None:
        self._roll_pitch_offset_since: float | None = None
        self._last_roll_pitch_coach_at: float = -1e9
        self._last_precision_speed_warn_at: float = -1e9

    def reset(self) -> None:
        self._roll_pitch_offset_since = None
        self._last_roll_pitch_coach_at = -1e9
        self._last_precision_speed_warn_at = -1e9

    def evaluate(
        self,
        compass_snap: Any,
        *,
        speed_ms: float | None = None,
        throttle_ratio: float | None = None,
        prox_active: bool = False,
        waypoint_active: bool = False,
        supercruise: bool = False,
        docked: bool = False,
        glide_mode: bool = False,
        verbosity: str = 'normal',
        now_mono: float | None = None,
        bindings: Any = None,
        suppress_roll_pitch: bool = False,
    ) -> list[tuple[str, int, str]]:
        """Evaluate normal-space Roll+Pitch maneuver and low-speed precision coaching cues."""
        if docked or supercruise or glide_mode or verbosity == 'quiet':
            self._roll_pitch_offset_since = None
            return []

        now = time.monotonic() if now_mono is None else float(now_mono)
        alerts: list[tuple[str, int, str]] = []

        # 1. Roll + Pitch maneuver coaching when target/waypoint remains far off-axis laterally or behind.
        if (
            not suppress_roll_pitch
            and compass_snap is not None
            and bool(getattr(compass_snap, 'active', False))
            and not bool(getattr(compass_snap, 'aligned', False))
        ):
            in_front = bool(getattr(compass_snap, 'in_front', True))
            az_raw = getattr(compass_snap, 'azimuth_deg', None)
            el_raw = getattr(compass_snap, 'elevation_deg', None)
            off_raw = getattr(compass_snap, 'off_axis_deg', None)
            large_lateral = (
                _is_finite_number(az_raw)
                and _is_finite_number(el_raw)
                and abs(float(az_raw)) >= MANEUVER_ROLL_PITCH_MIN_AZ_DEG
                and abs(float(el_raw)) <= MANEUVER_ROLL_PITCH_MAX_EL_DEG
            )
            large_behind = (
                not in_front
                and _is_finite_number(off_raw)
                and float(off_raw) >= MANEUVER_ROLL_PITCH_BEHIND_OFF_DEG
            )
            if large_lateral or large_behind:
                if self._roll_pitch_offset_since is None or now < self._roll_pitch_offset_since:
                    self._roll_pitch_offset_since = now
                elif (
                    (now - self._roll_pitch_offset_since) >= MANEUVER_ROLL_PITCH_HOLD_S
                    and (now - self._last_roll_pitch_coach_at) >= MANEUVER_ROLL_PITCH_COOLDOWN_S
                ):
                    self._last_roll_pitch_coach_at = now
                    alerts.append((format_roll_pitch_coaching(bindings), 50, 'flight:maneuver_roll_pitch'))
            else:
                self._roll_pitch_offset_since = None
        else:
            self._roll_pitch_offset_since = None

        # 2. Low-speed precision warning near obstacles or active course waypoints.
        high_speed = (
            (_is_finite_number(speed_ms) and abs(float(speed_ms)) >= PRECISION_SPEED_WARN_MS)
            or (_is_finite_number(throttle_ratio) and abs(float(throttle_ratio)) >= PRECISION_THROTTLE_WARN_RATIO)
        )
        if (
            (prox_active or waypoint_active)
            and high_speed
            and (now - self._last_precision_speed_warn_at) >= PRECISION_SPEED_COOLDOWN_S
        ):
            self._last_precision_speed_warn_at = now
            alerts.append((format_precision_speed_warning(bindings), 65, 'flight:precision_speed_warning'))

        return alerts
