"""Pure helpers for intentional locked-body approaches and ultra-close danger overrides."""
from __future__ import annotations

import math
from typing import Any

from .models import _dot3, _is_finite_number
from .geometry import min_angle_on_arc_deg

_LOCKED_STAR_MIN_MAX_DIST_M: float = 1.5e10  # ~50 Ls floor
_LOCKED_PLANET_MIN_MAX_DIST_M: float = 4.5e9  # ~15 Ls floor


def _nav_body_distance_plausible(nav_target: Any | None, *, body_kind: str) -> bool:
    """Return True when ``nav_target`` distance is absent or within plausible approach range."""
    best_dist = getattr(nav_target, 'best_distance_m', None) if nav_target is not None else None
    if not _is_finite_number(best_dist):
        return True
    raw_rad = getattr(nav_target, 'target_radius_m', None) if nav_target is not None else None
    rad = float(raw_rad) if (_is_finite_number(raw_rad) and float(raw_rad) > 0.0) else 0.0
    if body_kind == 'star':
        max_dist = max(_LOCKED_STAR_MIN_MAX_DIST_M, 120.0 * rad)
    else:
        max_dist = max(_LOCKED_PLANET_MIN_MAX_DIST_M, 400.0 * rad)
    return 0.0 <= float(best_dist) <= max_dist


def resolve_intentional_body_lock(
    *,
    supercruise: bool,
    compass_snap: Any | None,
    nav_target: Any | None = None,
    dest_is_primary_star: bool = False,
    same_body_dest: bool = False,
    body_is_planet: bool = False,
    recent_jump_arrival: bool = False,
    obscured_armed: bool = False,
    arrival_auto_active: bool | None = None,
) -> str | None:
    """Return ``'star'``, ``'planet'``, or ``None`` for a manually locked celestial body."""
    if not supercruise or obscured_armed:
        return None
    if compass_snap is None or not getattr(compass_snap, 'active', False):
        return None
    if getattr(compass_snap, 'source', 'compass') != 'compass':
        return None
    if getattr(compass_snap, 'prev_dir', 0) in (2, 4):
        return None
    if arrival_auto_active is True:
        return None
    if arrival_auto_active is None and recent_jump_arrival:
        return None

    t_type = (
        str(getattr(nav_target, 'target_type_name', '') or '').strip().lower()
        if nav_target is not None
        else ''
    )
    t_code = getattr(nav_target, 'target_type_code', None) if nav_target is not None else None
    has_code = isinstance(t_code, int) and not isinstance(t_code, bool)
    if dest_is_primary_star:
        return 'star'
    from native.core.location_types import (
        is_planetary_body_target_type,
        is_star_or_jump_target_type,
        is_surface_target_type,
    )
    if (
        (has_code and is_star_or_jump_target_type(t_code) and t_type != 'star_system')
        or t_type == 'star'
    ) and _nav_body_distance_plausible(nav_target, body_kind='star'):
        return 'star'
    if (
        (has_code and (is_surface_target_type(t_code) or is_planetary_body_target_type(t_code)))
        or t_type in ('planet', 'planet_non_landable', 'surface_port', 'surface_settlement')
    ) and _nav_body_distance_plausible(nav_target, body_kind='planet'):
        return 'planet'
    if same_body_dest and body_is_planet and t_type == '':
        return 'planet'
    return None


def collider_matches_locked_body(
    collider: Any,
    *,
    locked_body_kind: str | None,
    dest_vec: tuple[float, float, float] | None,
) -> bool:
    """Return True when ``collider`` aligns in 3D with the manually locked star or planet."""
    if locked_body_kind not in ('star', 'planet') or dest_vec is None:
        return False
    c_kind = getattr(collider, 'kind', None)
    if locked_body_kind == 'star' and c_kind != 'hazard_star':
        return False
    if locked_body_kind == 'planet' and c_kind != 'planet_body':
        return False
    pos = getattr(collider, 'position_unit', None)
    if not isinstance(pos, tuple) or len(pos) != 3:
        return False
    dot = max(-1.0, min(1.0, _dot3(dest_vec, pos)))
    if dot < 0.70:
        return False
    ang_deg = math.degrees(math.acos(dot))
    ang_rad = float(getattr(collider, 'angular_radius_deg', 0.0) or 0.0)
    return ang_deg <= max(24.0, ang_rad + 10.0)


def is_ultra_close_body_danger(
    collider: Any,
    *,
    holding_detour: bool,
    safe_scooping: bool,
    suppress_planet_body: bool,
) -> bool:
    """Return True when a manually locked star or planet enters imminent exclusion danger."""
    obs = collider.position_unit
    ang_rad = float(collider.angular_radius_deg)
    ang_to_nose = float(collider.off_axis_deg)
    is_hazard = bool(getattr(collider, 'is_hazard', False))
    kind = getattr(collider, 'kind', None)

    if kind == 'hazard_star':
        if holding_detour:
            if safe_scooping and ang_rad < 34.0:
                return False
            return bool(obs[1] > -0.10 and ang_rad >= 24.0 and ang_to_nose < min(64.0, ang_rad + 22.0))
        if safe_scooping:
            return bool(obs[1] > 0.25 and ang_rad >= 34.0 and ang_to_nose < (ang_rad + 8.0))
        return bool(
            obs[1] > 0.15
            and ang_to_nose < (ang_rad + 16.0)
            and ((is_hazard and ang_rad >= 28.0) or ang_rad >= 32.0)
        )
    if kind == 'planet_body':
        if suppress_planet_body:
            return False
        if holding_detour:
            return bool(obs[1] > -0.05 and ang_rad >= 26.0 and ang_to_nose < min(58.0, ang_rad + 18.0))
        return bool(obs[1] > 0.15 and ang_rad >= 34.0 and ang_to_nose < (ang_rad + 14.0))
    return False


def compute_collider_cone_deg(
    c: Any,
    *,
    lookahead_scale: float,
    straddling_pair: bool,
    hot_now: bool,
    effective_recent_jump: bool,
    obscured_armed: bool,
    holding_detour: bool,
    detour_kind: str | None,
) -> tuple[float, float]:
    """Compute ``(enter_cone_deg, eff_cone_deg)`` avoidance margins for collider ``c``."""
    obs = c.position_unit
    excl_mult = 2.0 if c.kind == 'hazard_star' else (1.25 if c.kind == 'planet_body' else 1.0)
    base_margin_deg = (
        24.0 if c.kind == 'hazard_star'
        else (12.0 if c.kind == 'planet_body' else 22.0)
    )
    cone_scale = min(1.45, 0.90 + 0.22 * lookahead_scale)
    max_cone = 88.0 if c.kind == 'hazard_star' else 76.0
    enter_cone_deg = min(max_cone, c.angular_radius_deg * excl_mult + base_margin_deg * cone_scale)
    if c.kind == 'hazard_star' and not straddling_pair and (hot_now or effective_recent_jump):
        enter_cone_deg = max(enter_cone_deg, 58.0)
    if obscured_armed and c.kind in ('hazard_star', 'planet_body') and obs[1] > -0.1:
        enter_cone_deg = max(enter_cone_deg, 58.0)
    if (
        holding_detour
        and detour_kind == 'hazard_star'
        and c.kind == 'hazard_star'
        and not straddling_pair
        and (hot_now or effective_recent_jump or c.threat >= 0.35)
    ):
        eff_cone_deg = min(102.0, max(enter_cone_deg + 14.0, 86.0))
    elif holding_detour:
        eff_cone_deg = min(92.0, enter_cone_deg + 10.0)
    else:
        eff_cone_deg = enter_cone_deg
    return enter_cone_deg, eff_cone_deg


def evaluate_collider_triggers(
    c: Any,
    *,
    c_idx: int,
    base_goal: tuple[float, float, float],
    dest_vec: tuple[float, float, float] | None,
    locked_body_kind: str | None,
    dest_is_primary_star: bool,
    supercruise: bool,
    lookahead_scale: float,
    straddling_pair: bool,
    hot_now: bool,
    prev_thermal_latched: bool,
    safe_scooping: bool,
    suppress_planet_now: bool,
    impact: bool,
    effective_recent_jump: bool,
    obscured_armed: bool,
    holding_detour: bool,
    detour_kind: str | None,
) -> dict[str, Any]:
    """Evaluate detour trigger, override flags, reason, and weight for one collider."""
    intentional_self_col = collider_matches_locked_body(
        c, locked_body_kind=locked_body_kind, dest_vec=dest_vec,
    )
    ultra_close_override = bool(
        supercruise and intentional_self_col and is_ultra_close_body_danger(
            c, holding_detour=holding_detour, safe_scooping=safe_scooping,
            suppress_planet_body=suppress_planet_now,
        )
    )
    if safe_scooping and c.kind == 'hazard_star' and not ultra_close_override:
        return {'triggered': False, 'intentional_self_col': intentional_self_col, 'arc_min_deg': None}

    obs = c.position_unit
    enter_cone_deg, eff_cone_deg = compute_collider_cone_deg(
        c, lookahead_scale=lookahead_scale, straddling_pair=straddling_pair,
        hot_now=hot_now, effective_recent_jump=effective_recent_jump,
        obscured_armed=obscured_armed, holding_detour=holding_detour,
        detour_kind=detour_kind,
    )
    ang_to_goal = math.degrees(math.acos(max(-1.0, min(1.0, _dot3(base_goal, obs)))))
    ang_to_nose = c.off_axis_deg
    if c.kind == 'hazard_star':
        same_or_front_y = -0.60 if holding_detour else -0.45
        front_gate_y = -0.22 if holding_detour else -0.05
    else:
        same_or_front_y = -0.10 if holding_detour else 0.05
        front_gate_y = 0.0 if holding_detour else 0.15
    same_or_front = (
        obs[1] > same_or_front_y
        or (dest_vec is not None and dest_vec[1] < 0.0 and obs[1] <= 0.05)
    )
    self_star_col = bool(dest_is_primary_star and c.kind == 'hazard_star')
    self_col_no_goal = bool(self_star_col or intentional_self_col)
    arc_min_deg: float | None = None
    arc_blocks_turn = False
    if dest_vec is not None and not straddling_pair and not self_col_no_goal and c.kind in ('hazard_star', 'planet_body'):
        arc_min_deg = min_angle_on_arc_deg((0.0, 1.0, 0.0), dest_vec, obs)
        arc_blocks_turn = bool(holding_detour and same_or_front and arc_min_deg < (enter_cone_deg + 4.0))

    blocking_goal = bool(
        dest_vec is not None
        and not self_col_no_goal
        and same_or_front
        and (ang_to_goal < eff_cone_deg or arc_blocks_turn)
    )
    nose_gate = eff_cone_deg if (dest_vec is None or c.kind == 'hazard_star') else (eff_cone_deg * 0.88)
    threat_gate = 0.22 if holding_detour else 0.30
    blocking_nose = bool(
        not intentional_self_col and obs[1] > front_gate_y and ang_to_nose < nose_gate and c.threat >= threat_gate
    )
    impact_override = bool(supercruise and impact and (c_idx == 0 or intentional_self_col) and obs[1] > -0.20)
    thermal_obs_y = -0.78 if (holding_detour and prev_thermal_latched) else -0.65
    thermal_override = bool(
        supercruise and hot_now and c.kind == 'hazard_star'
        and (c_idx == 0 or intentional_self_col) and obs[1] > thermal_obs_y
    )
    if not (blocking_goal or blocking_nose or impact_override or thermal_override or ultra_close_override):
        return {'triggered': False, 'intentional_self_col': intentional_self_col, 'arc_min_deg': arc_min_deg}

    pen_goal = max(0.0, (eff_cone_deg - ang_to_goal) / max(1.0, eff_cone_deg)) if blocking_goal else 0.0
    pen_nose = max(0.0, (eff_cone_deg - ang_to_nose) / max(1.0, eff_cone_deg)) if blocking_nose else 0.0
    pen = max(
        pen_goal, pen_nose,
        0.85 if impact_override else 0.0,
        0.95 if thermal_override else 0.0,
        0.90 if ultra_close_override else 0.0,
    )
    weight = (0.75 + 2.4 * pen) * max(0.45, c.threat) * min(1.6, lookahead_scale)
    if impact_override:
        weight = max(weight, 2.4)
    if ultra_close_override:
        weight = max(weight, 2.5)
    if thermal_override:
        weight = max(weight, 2.8)

    reason: str | None = None
    if intentional_self_col:
        if impact_override:
            reason = 'impact'
        elif thermal_override:
            reason = 'thermal'
        elif ultra_close_override:
            reason = 'ultra_close'
    return {
        'triggered': True,
        'intentional_self_col': intentional_self_col,
        'self_col_no_goal': self_col_no_goal,
        'ultra_close_override': ultra_close_override,
        'thermal_override': thermal_override,
        'impact_override': impact_override,
        'reason': reason,
        'weight': weight,
        'ang_to_nose': ang_to_nose,
        'arc_min_deg': arc_min_deg,
    }
