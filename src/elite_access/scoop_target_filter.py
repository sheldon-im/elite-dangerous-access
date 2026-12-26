"""Stop the canister the player is scooping from counting as an obstacle.

The game's collision sensor reports the targeted canister like any other object, so a good
approach used to raise "Obstacle ahead" and turn the beacon away from the canister. A reading
is dropped only when it fits the canister. Anything else still counts as an obstacle.
"""
from __future__ import annotations

import dataclasses
import math
import re
from typing import Any

from .flight_monitor import parse_normal_space_distance_km

# Proximity readings carry no position. On recorded passes they began 25 to 113 m from the canister.
PROXIMITY_ONLY_MAX_M = 120.0
DISTANCE_TOLERANCE_M = 25.0
DISTANCE_TOLERANCE_RATIO = 0.25
MAX_ANGLE_DEG = 25.0
# The sensor can keep reporting the canister for about a second after it is collected.
COLLECTED_GRACE_S = 3.0
# With the canister ahead and this close, its direction swings too fast between readings to compare.
ANGLE_IGNORED_BELOW_M = 30.0
# Impact distances read a little short of the canister's, so anything well beyond it is something else.
CLOSE_BEYOND_M = 10.0
# Readings arrive many times a second. An older one says nothing about where the canister is now.
REFERENCE_MAX_AGE_S = 1.5
# The cockpit's alarm can come or go a little before the sensor's reading does.
ALARM_AHEAD_OF_SENSOR_S = 1.0
_ALARM_TEXT = re.compile(r'(?:prox(?:imity)?|impact|warning|alert|danger|[\s:!.\-])+', re.IGNORECASE)
_ALARM_TEXT_FIELDS = ('alarm_text', 'flight_alarm_text', 'generic_message', 'middle_notification', 'right_notification')


def fresh_scoop_reference(stored: tuple[Any, float] | None, now: float) -> Any:
    """The reading in a stored ``(reading, time)`` pair, or None once it is too old to use."""
    return stored[0] if stored is not None and now - stored[1] <= REFERENCE_MAX_AGE_S else None


def is_scoop_reading(compass_snap: Any) -> bool:
    """Whether a compass reading is about a canister on the cargo scoop panel."""
    return getattr(compass_snap, 'source', None) == 'cargo_scoop'


def _is_proximity_only(collision_snap: Any) -> bool:
    """A "something is near" reading. An impact warning is never one, even without a distance."""
    return not getattr(collision_snap, 'impact_state', 0) and getattr(collision_snap, 'impact_distance_m', None) is None


def _canister_direction(compass_snap: Any) -> Any:
    """Real direction (right, forward, up). Readings from the scoop panel use a doubled scale."""
    if getattr(compass_snap, 'scoop_path_error', None) is None:
        return getattr(compass_snap, 'vector', None)
    from native.scaleform.hud.compass_math import cargo_scoop_true_deg

    return (
        math.tan(math.radians(cargo_scoop_true_deg(compass_snap.azimuth_deg))), 1.0,
        math.tan(math.radians(cargo_scoop_true_deg(compass_snap.elevation_deg))),
    )


def scoop_target_distance_m(compass_snap: Any) -> float | None:
    """Distance to the canister on the cargo scoop panel, or None when none is being scooped."""
    if not is_scoop_reading(compass_snap) or not getattr(compass_snap, 'active', False):
        return None
    km = parse_normal_space_distance_km(getattr(compass_snap, 'target_distance', None))
    return None if km is None else km * 1000.0


def _angle_deg(impact_ruf: Any, compass_vector: Any) -> float | None:
    """Angle between an impact point (right, up, forward) and a compass vector (right, forward, up)."""
    try:
        right, up, forward = (float(v) for v in impact_ruf)
        a = (right, forward, up)
        b = tuple(float(v) for v in compass_vector)
        size = math.sqrt(sum(v * v for v in a)) * math.sqrt(sum(v * v for v in b))
        if len(b) != 3 or not math.isfinite(size) or size <= 1e-6:
            return None
        return math.degrees(math.acos(max(-1.0, min(1.0, sum(x * y for x, y in zip(a, b)) / size))))
    except (TypeError, ValueError):
        return None


def is_scoop_target(collision_snap: Any, compass_snap: Any) -> bool:
    """Whether a collision reading fits the canister being scooped."""
    target_m = scoop_target_distance_m(compass_snap)
    if collision_snap is None or target_m is None:
        return False
    impact_m = getattr(collision_snap, 'impact_distance_m', None)
    if isinstance(impact_m, bool) or not isinstance(impact_m, (int, float)) or not math.isfinite(impact_m):
        return _is_proximity_only(collision_snap) and target_m <= PROXIMITY_ONLY_MAX_M
    if abs(impact_m - target_m) > max(DISTANCE_TOLERANCE_M, target_m * DISTANCE_TOLERANCE_RATIO):
        return False
    impact_ruf = getattr(collision_snap, 'impact_local_ruf', None)
    if (
        target_m <= ANGLE_IGNORED_BELOW_M
        and getattr(compass_snap, 'in_front', False)
        and impact_ruf is not None
        and impact_m <= target_m + CLOSE_BEYOND_M
    ):
        return True
    angle = _angle_deg(impact_ruf, _canister_direction(compass_snap))
    return angle is not None and angle <= MAX_ANGLE_DEG


class ScoopTargetFilter:
    """Clear collision readings that are only the canister being scooped."""

    def __init__(self) -> None:
        self._close_match_at = float('-inf')

    def apply(self, collision_snap: Any, compass_snap: Any, now: float) -> Any:
        """Return the reading unchanged, or cleared when it is the canister or was a moment ago."""
        if not dataclasses.is_dataclass(collision_snap):
            return collision_snap
        target_m = scoop_target_distance_m(compass_snap)
        close = target_m is not None and target_m <= PROXIMITY_ONLY_MAX_M
        if _is_proximity_only(collision_snap) and not getattr(collision_snap, 'proximity_state', 0):
            # Nothing is reported. Only remember that a canister was close.
            if close:
                self._close_match_at = now
            return collision_snap
        if is_scoop_target(collision_snap, compass_snap):
            if close:
                self._close_match_at = now
        elif not (
            target_m is None
            and now - self._close_match_at <= COLLECTED_GRACE_S
            and _is_proximity_only(collision_snap)
        ):
            return collision_snap
        return dataclasses.replace(
            collision_snap, impact_state=0, proximity_state=0, impact_distance_m=None, impact_local_ruf=None,
            escape_local_ruf=None, escape_direction_code=None,
        )


def _is_collision_alarm(text: Any) -> bool:
    """Whether a cockpit text is only about proximity or impact, such as 'PROX IMPACT'."""
    return bool(isinstance(text, str) and re.search('prox|impact', text, re.IGNORECASE) and _ALARM_TEXT.fullmatch(text.strip()))


class ScoopAlarmFilter:
    """Suppress cockpit proximity/impact alarms explained by the canister being scooped."""

    def __init__(self) -> None:
        self._canister = ScoopTargetFilter()
        self._near_at = self._ahead_since = float('-inf')

    def apply(self, alarms: Any, collision_snap: Any, compass_snap: Any, now: float) -> Any:
        """Return ship computer snapshot without alarms explained by the targeted canister."""
        if not dataclasses.is_dataclass(alarms) or not dataclasses.is_dataclass(collision_snap):
            return alarms
        texts = [f for f in _ALARM_TEXT_FIELDS if _is_collision_alarm(getattr(alarms, f, None))]
        logged = getattr(alarms, 'new_log_entries', None) or ()
        other_logged = tuple(e for e in logged if not _is_collision_alarm(e))
        raised = bool(texts or getattr(alarms, 'proximity_alarm_state', 0) or len(other_logged) != len(logged))
        target_m = scoop_target_distance_m(compass_snap)
        explained = self._canister.apply(collision_snap, compass_snap, now) is not collision_snap
        if explained or (target_m is not None and target_m <= PROXIMITY_ONLY_MAX_M):
            self._near_at = now
        silent = _is_proximity_only(collision_snap) and not getattr(collision_snap, 'proximity_state', 0)
        if not (raised and silent):
            self._ahead_since = now
        elif now - self._near_at <= COLLECTED_GRACE_S:
            explained = now - self._ahead_since <= ALARM_AHEAD_OF_SENSOR_S
        if not raised or not explained:
            return alarms
        changes: dict[str, Any] = dict.fromkeys(texts)
        if getattr(alarms, 'proximity_alarm_state', 0):
            changes['proximity_alarm_state'] = 0
        if len(other_logged) != len(logged):
            changes['new_log_entries'] = other_logged
        return dataclasses.replace(alarms, **changes)
