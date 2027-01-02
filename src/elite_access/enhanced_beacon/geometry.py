"""Pure spherical geometry and thermal-escape hysteresis helpers for Enhanced 3D Beacon."""
from __future__ import annotations

from dataclasses import is_dataclass, replace
import math
from typing import Any

from .models import (
    ColliderPoint,
    GuidedBeaconSolution,
    MIN_BEACON_DUCK_SCALE,
    _angles_from_unit_vec,
    _clone_compass_snapshot,
    _cross3,
    _dot3,
    _is_finite_number,
    _norm3,
)

THERMAL_ESCAPE_ENTER_HEAT_PCT: float = 65.0
THERMAL_ESCAPE_EXIT_HEAT_PCT: float = 57.0

SIDE_COMMIT_MIN_GOAL_TLEN: float = 0.35
SIDE_SWITCH_STRONG_TLEN: float = 0.65
SIDE_SWITCH_OPPOSITE_DOT: float = -0.55
SIDE_SWITCH_HOLD_S: float = 1.5


def update_thermal_escape_latch(
    latched: bool,
    *,
    supercruise: bool,
    safe_scooping: bool,
    overheating: bool,
    scooping: bool,
    heat_pct: float | None,
) -> bool:
    """Apply a Schmitt-trigger deadband to supercruise thermal escape state."""
    if not supercruise or safe_scooping:
        return False
    if overheating or scooping:
        return True
    if _is_finite_number(heat_pct):
        hp = float(heat_pct)
        if hp >= THERMAL_ESCAPE_ENTER_HEAT_PCT:
            return True
        if hp <= THERMAL_ESCAPE_EXIT_HEAT_PCT:
            return False
        return bool(latched)
    return False


_SELF_STAR_MAX_DISTANCE_M: float = 1.5e10  # ~50 Ls


def is_self_targeted_star(
    *,
    supercruise: bool,
    body_is_planet: bool,
    nav_target: Any | None,
    body_name: str | None = None,
    system_name: str | None = None,
    dest_name: str | None = None,
    dest_bid: int | None = None,
    current_star_bid: int | None = None,
    current_star_name: str | None = None,
    current_system_address: int | None = None,
) -> bool:
    """Return True when the locked compass destination is the current in-system primary star.

    Explicitly rejects ``star_system`` (next-hop hyperspace targets) and distant
    companion stars so occluded jump destinations keep full star-avoidance detours.
    """
    if not supercruise or body_is_planet:
        return False
    t_type = str(getattr(nav_target, 'target_type_name', '') or '').strip().lower() if nav_target is not None else ''
    if t_type and t_type != 'star':
        return False
    best_dist = getattr(nav_target, 'best_distance_m', None) if nav_target is not None else None
    if _is_finite_number(best_dist) and float(best_dist) > _SELF_STAR_MAX_DISTANCE_M:
        return False
    body_addr = getattr(nav_target, 'body_address', 0) if nav_target is not None else 0
    has_addr = (type(body_addr) is int and body_addr > 0)
    addr_bid = ((body_addr >> 55) & 0x1FF) if has_addr else None
    addr_sys = (body_addr & ((1 << 55) - 1)) if has_addr else None
    if (
        has_addr
        and type(current_system_address) is int
        and current_system_address > 0
        and addr_sys != current_system_address
    ):
        return False
    raw_dn = dest_name if isinstance(dest_name, str) and dest_name.strip() else (
        getattr(nav_target, 'target_name', '') if nav_target is not None else ''
    )
    dn = raw_dn.strip().casefold() if isinstance(raw_dn, str) else ''
    bn = body_name.strip().casefold() if isinstance(body_name, str) else ''
    csn = current_star_name.strip().casefold() if isinstance(current_star_name, str) else ''
    sn = system_name.strip().casefold() if isinstance(system_name, str) else ''
    primary_a = f'{sn} a' if sn else ''
    if t_type == 'star':
        if dn and (
            (bn and dn == bn)
            or (csn and dn == csn)
            or (sn and dn == sn and (not bn or bn == sn))
            or (primary_a and dn == primary_a and (not bn or bn in (sn, primary_a)))
        ):
            return True
        if _is_finite_number(best_dist) and 0.0 <= float(best_dist) <= _SELF_STAR_MAX_DISTANCE_M:
            return True
        if addr_bid is not None and type(current_star_bid) is int and addr_bid == current_star_bid:
            return True
        if addr_bid == 0 and (not dn or not bn) and best_dist is None:
            return True
        if type(dest_bid) is int and type(current_star_bid) is int and dest_bid == current_star_bid:
            return True
        if dest_bid == 0 and (not dn or not bn) and best_dist is None:
            return True
        return False
    bid_matches = type(dest_bid) is int and (
        dest_bid == 0 or (type(current_star_bid) is int and dest_bid == current_star_bid)
    )
    if bid_matches and dn and ((bn and dn == bn) or (csn and dn == csn) or (sn and dn in (sn, primary_a))):
        return True
    if dn and bn and sn and dn == bn and bn in (sn, primary_a):
        return True
    return False


def _orth_unit(
    vec: tuple[float, float, float],
    obs: tuple[float, float, float],
) -> tuple[tuple[float, float, float] | None, float]:
    """Project ``vec`` onto the plane orthogonal to unit ``obs``."""
    proj = _dot3(vec, obs)
    tx = vec[0] - proj * obs[0]
    ty = vec[1] - proj * obs[1]
    tz = vec[2] - proj * obs[2]
    tlen = math.sqrt(tx * tx + ty * ty + tz * tz)
    if not math.isfinite(tlen) or tlen < 1e-6:
        return None, 0.0
    return (tx / tlen, ty / tlen, tz / tlen), tlen


def _fallback_tangent(
    obs: tuple[float, float, float],
    seed: tuple[float, float, float] = (0.35, 0.0, 0.94),
) -> tuple[float, float, float]:
    tan, tlen = _orth_unit(_norm3(seed), obs)
    if tan is not None and tlen >= 0.12:
        return tan
    cross = _cross3(obs, (1.0, 0.0, 0.0))
    c_len = math.sqrt(cross[0] ** 2 + cross[1] ** 2 + cross[2] ** 2)
    if c_len >= 1e-6:
        return (cross[0] / c_len, cross[1] / c_len, cross[2] / c_len)
    cross_y = _cross3(obs, (0.0, 1.0, 0.0))
    return _norm3(cross_y)


def min_angle_on_arc_deg(
    start_unit: tuple[float, float, float],
    end_unit: tuple[float, float, float],
    obstacle_unit: tuple[float, float, float],
) -> float:
    """Return minimum angular distance (deg) from ``obstacle_unit`` to shortest arc start->end."""
    a = _norm3(start_unit)
    b = _norm3(end_unit)
    o = _norm3(obstacle_unit)
    max_dot = max(_dot3(a, o), _dot3(b, o))
    n = _cross3(a, b)
    n_mag = math.sqrt(n[0] * n[0] + n[1] * n[1] + n[2] * n[2])
    if n_mag > 1e-6 and _dot3(a, b) > -0.9999:
        n_u = (n[0] / n_mag, n[1] / n_mag, n[2] / n_mag)
        dn = _dot3(o, n_u)
        px = o[0] - dn * n_u[0]
        py = o[1] - dn * n_u[1]
        pz = o[2] - dn * n_u[2]
        p_mag = math.sqrt(px * px + py * py + pz * pz)
        if p_mag > 1e-6:
            p_u = (px / p_mag, py / p_mag, pz / p_mag)
            if (
                _dot3(_cross3(a, p_u), n_u) >= -1e-6
                and _dot3(_cross3(p_u, b), n_u) >= -1e-6
            ):
                max_dot = max(max_dot, p_mag)
    return math.degrees(math.acos(max(-1.0, min(1.0, max_dot))))


def resolve_committed_tangent(
    base_goal: tuple[float, float, float],
    obs: tuple[float, float, float],
    *,
    committed_tangent: tuple[float, float, float] | None,
    smoothed_vec: tuple[float, float, float] | None,
    opposite_since_mono: float | None,
    now_mono: float,
    detour_active: bool,
) -> tuple[tuple[float, float, float], float | None, bool]:
    """Choose a stable tangent side around ``obs``, preventing left/right hemisphere flips.

    Returns ``(tangent_unit, next_opposite_since_mono, switched_side)``.
    """
    obs_u = _norm3(obs)
    dest_tan, dest_tlen = _orth_unit(_norm3(base_goal), obs_u)

    if detour_active and committed_tangent is not None:
        prev_tan, _ = _orth_unit(committed_tangent, obs_u)
        if prev_tan is None and smoothed_vec is not None:
            prev_tan, _ = _orth_unit(smoothed_vec, obs_u)
        if prev_tan is not None:
            if dest_tan is None or dest_tlen < SIDE_COMMIT_MIN_GOAL_TLEN:
                return prev_tan, None, False
            align = _dot3(dest_tan, prev_tan)
            if align >= 0.25:
                return dest_tan, None, False
            if align >= -0.15:
                blended = (
                    prev_tan[0] * 0.55 + dest_tan[0] * 0.45,
                    prev_tan[1] * 0.55 + dest_tan[1] * 0.45,
                    prev_tan[2] * 0.55 + dest_tan[2] * 0.45,
                )
                b_tan, _ = _orth_unit(blended, obs_u)
                return (b_tan if b_tan is not None else prev_tan), None, False
            # Opposite-hemisphere candidate: only switch after sustained strong dominance.
            if dest_tlen >= SIDE_SWITCH_STRONG_TLEN and align <= SIDE_SWITCH_OPPOSITE_DOT:
                since = now_mono if opposite_since_mono is None else opposite_since_mono
                if (now_mono - since) >= SIDE_SWITCH_HOLD_S:
                    return dest_tan, None, True
                return prev_tan, since, False
            return prev_tan, None, False

    if dest_tan is not None and dest_tlen >= 0.18:
        return dest_tan, None, False
    return _fallback_tangent(obs_u), None, False


def project_outside_cone(
    vec: tuple[float, float, float],
    obs: tuple[float, float, float],
    min_clear_deg: float,
    *,
    preferred_tangent: tuple[float, float, float] | None = None,
) -> tuple[float, float, float]:
    """Project unit ``vec`` onto the sphere boundary at ``min_clear_deg`` from ``obs``."""
    v = _norm3(vec)
    o = _norm3(obs)
    ang = math.degrees(math.acos(max(-1.0, min(1.0, _dot3(v, o)))))
    if ang >= min_clear_deg:
        return v

    t_vec, t_len = _orth_unit(v, o)
    pref_vec, _ = (
        _orth_unit(preferred_tangent, o)
        if preferred_tangent is not None
        else (None, 0.0)
    )
    if t_vec is None or t_len < 0.12:
        t_use = pref_vec if pref_vec is not None else _fallback_tangent(o, (0.0, 0.2, 1.0))
    elif pref_vec is not None and _dot3(t_vec, pref_vec) < -0.15:
        t_use = pref_vec
    else:
        t_use = t_vec

    theta = math.radians(min(165.0, max(1.0, float(min_clear_deg))))
    c = math.cos(theta)
    s = math.sin(theta)
    return _norm3((
        c * o[0] + s * t_use[0],
        c * o[1] + s * t_use[1],
        c * o[2] + s * t_use[2],
    ))


def slew_unit_vec(
    prev_vec: tuple[float, float, float],
    target_vec: tuple[float, float, float],
    dt_s: float,
    *,
    max_deg_per_s: float = 75.0,
    alpha: float = 0.42,
) -> tuple[float, float, float]:
    """Move ``prev_vec`` toward ``target_vec`` on the unit sphere with dt-capped SLERP."""
    p = _norm3(prev_vec)
    q = _norm3(target_vec)
    dot = max(-1.0, min(1.0, _dot3(p, q)))
    ang_rad = math.acos(dot)
    ang_deg = math.degrees(ang_rad)
    if ang_deg < 0.05:
        return q

    dt = max(0.02, min(0.50, float(dt_s)))
    max_step_deg = max(3.5, float(max_deg_per_s) * dt)
    frac = min(1.0, min(float(alpha), max_step_deg / max(1e-3, ang_deg)))

    if ang_rad >= math.pi - 1e-4:
        ortho = _fallback_tangent(p, (0.0, 0.0, 1.0))
        step_rad = frac * ang_rad
        return _norm3((
            math.cos(step_rad) * p[0] + math.sin(step_rad) * ortho[0],
            math.cos(step_rad) * p[1] + math.sin(step_rad) * ortho[1],
            math.cos(step_rad) * p[2] + math.sin(step_rad) * ortho[2],
        ))

    if ang_rad > 1e-4:
        sin_a = math.sin(ang_rad)
        w0 = math.sin((1.0 - frac) * ang_rad) / sin_a
        w1 = math.sin(frac * ang_rad) / sin_a
        return _norm3((
            w0 * p[0] + w1 * q[0],
            w0 * p[1] + w1 * q[1],
            w0 * p[2] + w1 * q[2],
        ))
    return q


def thread_straddling_gap(
    raw_guided: tuple[float, float, float],
    base_goal: tuple[float, float, float],
    colliders: list,
) -> tuple[float, float, float]:
    """Thread ``raw_guided`` through a gap flanked by straddling left/right colliders."""
    guided = raw_guided
    if base_goal[1] > 0.25:
        guided = _norm3((
            guided[0] * 0.35,
            max(0.55, guided[1]),
            guided[2] + 0.85,
        ))
    for _pass in range(2):
        adj_x, adj_y, adj_z = guided
        pushed = False
        for c in colliders:
            obs = c.position_unit
            min_clear_deg = min(
                65.0,
                c.angular_radius_deg + (16.0 if c.kind == 'hazard_star' else 12.0),
            )
            ang_c = math.degrees(math.acos(max(-1.0, min(1.0, _dot3((adj_x, adj_y, adj_z), obs)))))
            if ang_c < min_clear_deg:
                pen_c = (min_clear_deg - ang_c) / max(1.0, min_clear_deg)
                dot_co = _dot3((adj_x, adj_y, adj_z), obs)
                tx = adj_x - dot_co * obs[0]
                ty = adj_y - dot_co * obs[1]
                tz = adj_z - dot_co * obs[2]
                tlen = math.sqrt(tx * tx + ty * ty + tz * tz)
                if tlen < 0.08:
                    tx, ty, tz = (0.0, 0.2, 1.0)
                    tlen = math.sqrt(tx * tx + ty * ty + tz * tz)
                push_w = 0.65 + 1.1 * pen_c
                adj_x += (tx / tlen) * push_w
                adj_y += max(-0.15, (ty / tlen)) * push_w
                adj_z += (tz / tlen) * push_w + 0.45 * pen_c
                pushed = True
        if not pushed:
            break
        if base_goal[1] > 0.25 and adj_y < 0.35:
            adj_y = 0.35
        guided = _norm3((adj_x, adj_y, adj_z))
    return guided


def build_transition_record(
    event: str,
    *,
    detour_kind: str | None,
    heat_pct: float | None,
    hot_latched: bool,
    thermal_escape: bool,
    recent_jump: bool,
    arrival_latched: bool,
    arc_min_deg: float | None,
    primary_off_axis_deg: float | None,
    guided_az: float,
    guided_el: float,
) -> dict[str, object]:
    """Build a compact diagnostic dict for ``enhanced_beacon_transition`` trace records."""
    return {
        'event': event,
        'detour_kind': detour_kind,
        'heat_pct': round(float(heat_pct), 1) if _is_finite_number(heat_pct) else None,
        'hot_latched': bool(hot_latched),
        'thermal_escape': bool(thermal_escape),
        'recent_jump': bool(recent_jump),
        'arrival_latched': bool(arrival_latched),
        'arc_min_deg': round(arc_min_deg, 1) if arc_min_deg is not None else None,
        'primary_off_axis_deg': round(primary_off_axis_deg, 1) if primary_off_axis_deg is not None else None,
        'guided_az': round(guided_az, 1),
        'guided_el': round(guided_el, 1),
    }


def apply_single_collider_clamps(
    raw_guided: tuple[float, float, float],
    colliders: list,
    *,
    safe_scooping: bool,
    thermal_escape_active: bool,
    effective_recent_jump: bool,
    committed_tangent: tuple[float, float, float] | None,
    ultra_close_escape: bool = False,
) -> tuple[float, float, float]:
    """Project ``raw_guided`` outside every active collider's safety cone."""
    guided = raw_guided
    for c_idx, c in enumerate(colliders):
        if safe_scooping and c.kind == 'hazard_star' and not ultra_close_escape:
            continue
        if c.kind == 'hazard_star':
            if thermal_escape_active:
                min_clear_deg = max(92.0, min(115.0, c.angular_radius_deg * 2.0 + 30.0))
            else:
                min_clear_deg = min(
                    82.0,
                    max(54.0 if effective_recent_jump else 34.0, c.angular_radius_deg * 1.8 + 18.0),
                )
        elif ultra_close_escape and c.kind == 'planet_body':
            min_clear_deg = min(72.0, max(62.0, c.angular_radius_deg + 24.0))
        else:
            min_clear_deg = min(65.0, c.angular_radius_deg + 12.0)
        guided = project_outside_cone(
            guided,
            c.position_unit,
            min_clear_deg,
            preferred_tangent=(committed_tangent if c_idx == 0 else None),
        )
    return guided


def compute_supercruise_collider_gain_pitch(
    threat: float,
    *,
    safe_scooping: bool,
    kind: str,
) -> tuple[float, float]:
    """Map threat in ``[0.18, 1.0]`` to gain and pitch bend.

    Preserves the audited ``hazard_star`` audible floor across rear/90-deg sweeps
    while eliminating the ``0 -> 0.62`` entry cliff on ``planet_body`` colliders.
    """
    th = max(0.0, min(1.0, float(threat)))
    if safe_scooping and kind == 'hazard_star':
        return (max(0.24, min(0.42, 0.24 + 0.55 * th)), 0.95)
    pitch_bend = max(0.92, min(1.14, 0.96 + 0.14 * th))
    if kind == 'hazard_star':
        gain = max(0.45, min(1.0, 0.46 + 0.54 * (th ** 0.70)))
        return (gain, pitch_bend)
    t_norm = max(0.0, min(1.0, (th - 0.18) / 0.82))
    gain = max(0.08, min(1.0, 0.08 + 0.92 * (t_norm ** 0.70)))
    return (gain, pitch_bend)


def build_arrival_auto_target(
    payload: dict[str, Any],
    *,
    now_mono: float,
) -> dict[str, Any] | None:
    """Build post-jump auto-retained arrival primary body state from an FSDJump payload."""
    if not isinstance(payload, dict):
        return None
    raw_btype = payload.get('BodyType')
    body_type = raw_btype.strip() if isinstance(raw_btype, str) and raw_btype.strip() else None
    raw_bid = payload.get('BodyID')
    body_id = raw_bid if type(raw_bid) is int else None
    arm = bool(
        body_type in ('Star', 'Planet')
        or (body_id is not None and body_id in (0, 1) and body_type != 'Station')
    )
    if not arm:
        return None
    raw_sys = payload.get('StarSystem')
    sys_name = raw_sys.strip() if isinstance(raw_sys, str) and raw_sys.strip() else None
    raw_sys_addr = payload.get('SystemAddress')
    sys_addr = raw_sys_addr if type(raw_sys_addr) is int and raw_sys_addr > 0 else None
    raw_body = payload.get('Body')
    body_name = raw_body.strip() if isinstance(raw_body, str) and raw_body.strip() else None
    if not sys_name and sys_addr is None and not body_name:
        return None
    return {
        'system_name': sys_name,
        'system_address': sys_addr,
        'body_name': body_name,
        'body_id': body_id,
        'body_type': body_type,
        'armed_mono': float(now_mono),
        'seen_auto_lock': False,
        'inactive_since_mono': None,
    }


def suppress_compass_snapshot(snapshot: Any) -> Any:
    """Return an inactive copy tagged as auto-arrival-suppressed."""
    if snapshot is None:
        return None
    if is_dataclass(snapshot):
        return replace(snapshot, active=False, source='auto_arrival_suppressed')
    return None


def evaluate_arrival_auto_target_suppression(
    arrival_state: dict[str, Any] | None,
    *,
    compass_snap: Any | None = None,
    supercruise: bool = True,
    supercruise_assist: bool = False,
    escape_align_active: bool = False,
    interdicted: bool = False,
    nav_target: Any | None = None,
    status_dest: dict[str, Any] | None = None,
    status_dest_known: bool = False,
    dest_name: str | None = None,
    dest_bid: int | None = None,
    hud_target_name: str | None = None,
    now_mono: float = 0.0,
) -> tuple[bool, bool, dict[str, Any] | None]:
    """Suppress Elite's post-jump auto-retained arrival star/planet until manually locked.

    Returns ``(suppress_compass, suppress_approach, next_state)`` without mutating ``arrival_state``.
    """
    if arrival_state is None or not isinstance(arrival_state, dict):
        return (False, False, None)
    if supercruise_assist:
        return (False, False, None)

    raw_sys_addr = arrival_state.get('system_address')
    arr_sys_addr = raw_sys_addr if type(raw_sys_addr) is int and raw_sys_addr > 0 else None
    raw_sys_name = arrival_state.get('system_name')
    arr_sys_name = raw_sys_name.strip().casefold() if isinstance(raw_sys_name, str) and raw_sys_name.strip() else ''
    raw_body_id = arrival_state.get('body_id')
    arr_body_id = raw_body_id if type(raw_body_id) is int else None
    raw_body_name = arrival_state.get('body_name')
    arr_body_name = raw_body_name.strip().casefold() if isinstance(raw_body_name, str) and raw_body_name.strip() else ''

    arrival_names: set[str] = set()
    if arr_body_name:
        arrival_names.add(arr_body_name)
    if arr_sys_name:
        arrival_names.add(arr_sys_name)
        if arr_body_id in (0, 1):
            arrival_names.add(f'{arr_sys_name} a')
    arrival_bids: set[int] = set()
    if arr_body_id is not None:
        arrival_bids.add(arr_body_id)
        if arr_body_id == 1:
            arrival_bids.add(0)

    age_s = max(0.0, float(now_mono) - float(arrival_state.get('armed_mono', now_mono)))
    seen_auto_lock = bool(arrival_state.get('seen_auto_lock', False))

    matches_arrival = False
    nt_is_locked = False
    nt_is_cleared = False
    has_nt_addr = False
    nt_decided = False

    # Source 1: 1-hop RAM LocationTargetingSystem nav_target
    if nav_target is not None:
        nt_locked_id = getattr(nav_target, 'locked_target_id', None)
        nt_is_locked = type(nt_locked_id) is int and nt_locked_id >= 0
        nt_sys_count = getattr(nav_target, 'system_target_count', 0)
        nt_name = str(getattr(nav_target, 'target_name', '') or '').strip().casefold()
        nt_type = str(getattr(nav_target, 'target_type_name', '') or '').strip().lower()
        nt_is_cleared = bool(
            type(nt_sys_count) is int and nt_sys_count > 0 and not nt_is_locked and not nt_name
        )
        nt_addr = getattr(nav_target, 'body_address', 0)
        has_nt_addr = type(nt_addr) is int and nt_addr > 0
        nt_sys = (nt_addr & ((1 << 55) - 1)) if has_nt_addr else None
        nt_bid = ((nt_addr >> 55) & 0x1FF) if has_nt_addr else None

        if nt_type and nt_type not in ('star', 'planet'):
            return (False, False, None)
        if has_nt_addr and arr_sys_addr is not None and nt_sys != arr_sys_addr:
            return (False, False, None)
        if has_nt_addr and arrival_bids and nt_bid not in arrival_bids:
            return (False, False, None)
        if nt_name and arrival_names and nt_name not in arrival_names:
            return (False, False, None)

        if (nt_is_locked or nt_name) and nt_type in ('', 'star', 'planet'):
            addr_match = (
                has_nt_addr
                and (arr_sys_addr is None or nt_sys == arr_sys_addr)
                and (not arrival_bids or nt_bid in arrival_bids)
            )
            name_match = bool(nt_name and nt_name in arrival_names)
            if addr_match or name_match:
                matches_arrival = True
                nt_decided = True

    # Source 2: Status.json Destination (skipped if RAM reports cleared)
    st_decided = False
    if not matches_arrival and not nt_is_cleared and isinstance(status_dest, dict):
        st_sys = status_dest.get('System')
        st_bid = status_dest.get('Body')
        st_raw_name = status_dest.get('Name_Localised') or status_dest.get('Name') or ''
        st_name = st_raw_name.strip().casefold() if isinstance(st_raw_name, str) else ''

        if type(st_sys) is int and arr_sys_addr is not None and st_sys != arr_sys_addr:
            if seen_auto_lock or age_s >= 2.0 or has_nt_addr:
                return (False, False, None)
            return (False, False, arrival_state)
        if type(st_bid) is int and arrival_bids and st_bid not in arrival_bids:
            return (False, False, None)
        if st_name and arrival_names and st_name not in arrival_names:
            return (False, False, None)

        sys_match = (
            type(st_sys) is int
            and arr_sys_addr is not None
            and st_sys == arr_sys_addr
            and (not arrival_bids or (type(st_bid) is int and st_bid in arrival_bids))
        )
        name_match = bool(st_name and st_name in arrival_names)
        if sys_match or name_match:
            matches_arrival = True
            st_decided = True

    # Source 3: Engine destination name / body_id fallback
    dn = dest_name.strip().casefold() if isinstance(dest_name, str) and dest_name.strip() else ''
    if not matches_arrival and not nt_decided and not st_decided and not nt_is_cleared:
        if dn and arrival_names and dn not in arrival_names:
            return (False, False, None)
        if type(dest_bid) is int and arrival_bids and dest_bid not in arrival_bids:
            return (False, False, None)
        if (
            dn
            and dn in arrival_names
            and (dest_bid is None or not arrival_bids or dest_bid in arrival_bids)
        ):
            matches_arrival = True

    # Source 4: positive-only HUD target name fallback when no nav source exists
    if (
        not matches_arrival
        and nav_target is None
        and not status_dest_known
        and status_dest is None
        and not dn
        and isinstance(hud_target_name, str)
    ):
        hn = hud_target_name.strip().casefold()
        if hn and hn in arrival_names:
            matches_arrival = True

    if not matches_arrival:
        if supercruise:
            if nt_is_cleared and (seen_auto_lock or age_s >= 2.5):
                return (False, False, None)
            if status_dest_known and status_dest is None and not nt_is_locked and (seen_auto_lock or age_s >= 3.5):
                return (False, False, None)
            if (
                compass_snap is not None
                and getattr(compass_snap, 'source', 'compass') == 'compass'
                and not getattr(compass_snap, 'active', False)
            ):
                inactive_since = arrival_state.get('inactive_since_mono')
                if inactive_since is None:
                    inactive_since = float(now_mono)
                if (seen_auto_lock or age_s >= 3.5) and (float(now_mono) - float(inactive_since)) >= 1.5:
                    return (False, False, None)
                return (False, False, {**arrival_state, 'inactive_since_mono': float(inactive_since)})
        return (False, False, arrival_state)

    next_state = {**arrival_state, 'seen_auto_lock': True, 'inactive_since_mono': None}
    suppress_approach = bool(supercruise and not interdicted)
    if (
        compass_snap is None
        or not getattr(compass_snap, 'active', False)
        or getattr(compass_snap, 'source', 'compass') != 'compass'
        or getattr(compass_snap, 'prev_dir', 0) in (2, 4)
        or escape_align_active
        or interdicted
    ):
        return (False, suppress_approach, next_state)
    return (True, suppress_approach, next_state)


def build_solution_from_safety_decision(
    router: Any,
    *,
    compass_snap: Any | None,
    base_goal: tuple[float, float, float],
    has_dest: bool,
    colliders: list[ColliderPoint],
    safety_decision: Any,
    safety_situation: Any | None,
    lookahead_scale: float,
    has_native_tele: bool,
    safe_disengage_now: bool,
    speed_too_fast_now: bool,
    nav_dist_now: float | None,
    nav_eta_now: float | None,
    heat_pct: float | None,
    recent_jump_arrival: bool,
    now: float,
    nearby_rings: tuple[Any, ...] = (), nearby_bodies: tuple[Any, ...] = (),
    body_physics: Any | None = None, ring_bypass: bool = False,
    guard_mode: str | None = None, detour_policy: str | None = None,
) -> GuidedBeaconSolution:
    """Build ``GuidedBeaconSolution`` directly from Layer 2 ``SafetyDecision`` authority."""
    planetary_owns = bool(getattr(safety_decision, 'planetary_monitor_owns_presentation', False))
    tier_val = int(getattr(safety_decision, 'tier', 0) or 0)
    reason_str = str(getattr(safety_decision, 'reason', 'clear') or 'clear')
    beacon_active_sit = bool(getattr(safety_situation, 'beacon_active', True)) if safety_situation is not None else True
    audio_allowed = bool(getattr(safety_decision, 'audio_cue_active', False)) and not planetary_owns and (beacon_active_sit or tier_val >= 3)

    if planetary_owns:
        router._detour_active = False
        router._detour_kind = None
        router._clear_since_mono = None
        router._committed_tangent = None
        router._opposite_side_since_mono = None
        router._smoothed_vec = base_goal
        if getattr(router, '_ring_guide', None) is not None:
            router._ring_guide.reset()
        az, el, off, in_front, aligned = _angles_from_unit_vec(base_goal)
        return GuidedBeaconSolution(
            colliders=(),
            guided_vector=base_goal,
            guided_azimuth_deg=az,
            guided_elevation_deg=el,
            guided_off_axis_deg=off,
            guided_in_front=in_front,
            guided_aligned=aligned,
            guided_snapshot=compass_snap,
            detour_active=False,
            detour_kind=None,
            detour_entered=False,
            path_just_cleared=False,
            beacon_duck_scale=1.0,
            lookahead_scale=float(getattr(safety_decision, 'lookahead_scale', lookahead_scale) or lookahead_scale),
            primary_collider_position=None,
            safe_disengage_ready=safe_disengage_now,
            speed_too_fast=speed_too_fast_now,
            nav_distance_m=nav_dist_now,
            nav_eta_s=nav_eta_now,
            telemetry_source=('ship_state_hub' if has_native_tele else 'hud'),
            intentional_body_approach=True,
            detour_reason=None,
            detour_alert_chime=False,
            detour_slew_converged=False,
            safety_tier=tier_val,
            safety_reason=reason_str,
        )

    bcls = str(getattr(safety_situation, 'threat_body_class', 'unknown') or 'unknown').casefold()
    detour_active = bool(getattr(safety_decision, 'detour_active', False))
    detour_entered = bool(getattr(safety_decision, 'detour_entered', False))
    path_just_cleared = bool(getattr(safety_decision, 'detour_cleared_geometrically', False))
    detour_slew_converged = bool(getattr(safety_decision, 'detour_slew_converged', False))
    detour_kind: str | None = (
        ('planet_body' if bcls in ('planet', 'moon', 'other_celestial') else 'hazard_star')
        if detour_active
        else None
    )
    detour_reason: str | None = None
    if tier_val >= 3:
        detour_reason = 'impact' if 'impact' in reason_str else 'thermal'

    # Single celestial audio channel: keep at most 1 celestial collider when audio is allowed.
    active_colliders: tuple[ColliderPoint, ...] = ()
    if audio_allowed:
        if colliders:
            preferred_kind = 'planet_body' if bcls in ('planet', 'moon', 'other_celestial') else 'hazard_star'
            chosen = next((c for c in colliders if c.kind == preferred_kind), colliders[0])
            active_colliders = (chosen,)
        elif safety_situation is not None and getattr(safety_situation, 'threat_present', False):
            truf = getattr(safety_situation, 'threat_local_ruf', None)
            if isinstance(truf, tuple) and len(truf) == 3:
                pos_u = _norm3((float(truf[0]), float(truf[2]), float(truf[1])))
                kind_syn = 'planet_body' if bcls in ('planet', 'moon', 'other_celestial') else 'hazard_star'
                lvl = int(getattr(safety_decision, 'audio_level', 1) or 1)
                gain = 0.85 if lvl >= 2 else 0.55
                active_colliders = (
                    ColliderPoint(
                        collider_id=f'sc:{kind_syn}:0',
                        kind=kind_syn,
                        position_unit=pos_u,
                        gain=gain,
                        pitch_bend=1.05 if lvl >= 2 else 0.98,
                        threat=0.90 if lvl >= 2 else 0.55,
                        angular_radius_deg=float(getattr(safety_situation, 'threat_angular_radius_deg', 12.0) or 12.0),
                        off_axis_deg=float(getattr(safety_situation, 'threat_off_axis_deg', 45.0) or 45.0),
                        distance_metric=float(getattr(safety_situation, 'threat_distance_norm', 1.0) or 1.0),
                        is_hazard=(bcls == 'star'),
                    ),
                )

    max_threat = max((c.threat for c in active_colliders), default=0.0)
    duck_scale = (
        1.0
        if (max_threat <= 0.05 and not detour_active)
        else max(MIN_BEACON_DUCK_SCALE, min(1.0, 1.0 - 0.42 * (max_threat ** 0.72)))
    )

    router._detour_active = detour_active
    router._detour_kind = detour_kind
    if not detour_active:
        router._clear_since_mono = None
        router._committed_tangent = None
        router._opposite_side_since_mono = None

    detour_vec = getattr(safety_decision, 'detour_compass_vector', None)
    if detour_active and detour_vec is not None:
        guided_vec = _norm3(detour_vec)
        router._smoothed_vec = guided_vec
        az, el, off, in_front, aligned = _angles_from_unit_vec(guided_vec)
        guided_snap = _clone_compass_snapshot(compass_snap, guided_vec) if (has_dest or detour_active) else None
    else:
        guided_vec = base_goal
        router._smoothed_vec = guided_vec
        az, el, off, in_front, aligned = _angles_from_unit_vec(guided_vec)
        guided_snap = compass_snap

    eff_lookahead = float(getattr(safety_decision, 'lookahead_scale', lookahead_scale) or lookahead_scale)
    sol = GuidedBeaconSolution(
        colliders=active_colliders,
        guided_vector=guided_vec,
        guided_azimuth_deg=az,
        guided_elevation_deg=el,
        guided_off_axis_deg=off,
        guided_in_front=in_front,
        guided_aligned=aligned,
        guided_snapshot=guided_snap,
        detour_active=detour_active,
        detour_kind=detour_kind,
        detour_entered=detour_entered,
        path_just_cleared=path_just_cleared,
        beacon_duck_scale=round(duck_scale, 3),
        lookahead_scale=eff_lookahead,
        primary_collider_position=(active_colliders[0].position_unit if active_colliders else None),
        safe_disengage_ready=safe_disengage_now,
        speed_too_fast=speed_too_fast_now,
        nav_distance_m=nav_dist_now,
        nav_eta_s=nav_eta_now,
        telemetry_source=('ship_state_hub' if has_native_tele else 'hud'),
        intentional_body_approach=bool(getattr(safety_situation, 'is_intended_body', False)),
        detour_reason=(detour_reason if detour_active else None),
        detour_alert_chime=bool(
            detour_entered
            and (
                tier_val >= 3
                or bool(getattr(safety_situation, 'threat_is_hazard', False))
                or bool(getattr(safety_situation, 'threat_is_danger_rgba', False))
            )
        ),
        detour_slew_converged=detour_slew_converged,
        safety_tier=tier_val,
        safety_reason=reason_str,
    )
    from .ring_speech import apply_ring_detour_to_solution
    eff_gm = str(guard_mode or getattr(safety_decision, 'celestial_guard_mode', '') or getattr(safety_decision, 'guard_mode', '') or '').strip().casefold()
    eff_dp = str(detour_policy or getattr(safety_decision, 'beacon_detour_policy', '') or getattr(safety_decision, 'detour_policy', '') or '').strip().casefold()
    ring_ok = bool(
        not detour_active and not getattr(safety_decision, 'override_beacon_target', False)
        and not getattr(safety_decision, 'bypass_active', False) and not getattr(safety_decision, 'manual_steering_yielded', False)
        and tier_val < 3 and beacon_active_sit
        and reason_str not in ('guard_off', 'manual_steering_yield', 'reset_phase', 'bypassed')
        and eff_gm not in ('off', 'alert_only') and eff_dp != 'never'
    )
    sol = apply_ring_detour_to_solution(getattr(router, '_ring_guide', None), sol, compass_snap=compass_snap, base_goal=base_goal, has_dest=has_dest, nearby_rings=nearby_rings, nearby_bodies=nearby_bodies, body_physics=body_physics, ring_bypass=ring_bypass, nav_dist_now=nav_dist_now, allow_ring=ring_ok, now=now)
    router._detour_active, router._detour_kind, router._smoothed_vec = sol.detour_active, sol.detour_kind, sol.guided_vector
    trans_ctx = dict(
        detour_kind=sol.detour_kind,
        heat_pct=heat_pct,
        hot_latched=(tier_val >= 3),
        thermal_escape=(tier_val >= 3),
        recent_jump=recent_jump_arrival,
        arrival_latched=sol.detour_active,
        arc_min_deg=getattr(safety_situation, 'threat_angular_radius_deg', None) if safety_situation is not None else None,
        primary_off_axis_deg=getattr(safety_situation, 'threat_off_axis_deg', None) if safety_situation is not None else None,
        guided_az=sol.guided_azimuth_deg,
        guided_el=sol.guided_elevation_deg,
    )
    if sol.detour_entered:
        router._emit_transition('detour_enter', **trans_ctx)
    if sol.path_just_cleared:
        router._emit_transition('path_clear', **trans_ctx)
    return sol
