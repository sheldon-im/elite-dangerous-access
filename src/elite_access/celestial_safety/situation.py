"""Layer 1 situation derivation for CelestialSafetyGuard."""
from __future__ import annotations

import math
from typing import Any

from native.core.location_types import (
    LT_TYPE_LANDABLE_PLANET,
    LT_TYPE_NEARBY_SYSTEM,
    LT_TYPE_PLANET,
    LT_TYPE_STAR,
    is_orbital_station_target_type,
    is_ring_or_res_target_type,
    is_star_or_jump_target_type,
    is_surface_target_type,
    split_body_address,
)

from .models import (
    CelestialSituation,
    FlightPhase,
    SafetySituationInput,
    TargetIntent,
    normalize_locked_target_id,
)

_HEAT_EMA_TAU_S = 0.8
_HEAT_MIN_DT_S = 0.02
_HEAT_RESET_DT_S = 5.0
_SCOOP_FULL_TANK_PCT = 99.5
_SCOOP_GRACE_DURATION_S = 8.0
_THREAT_IN_FRONT_MIN_UZ = 0.10
_PHYS_MATCH_MIN_DOT = math.cos(math.radians(20.0))
_STAR_EXCLUSION_RADIUS_SCALE = 1.45


def _extract_body_id(raw_id: Any) -> int | None:
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id < 0:
        return None
    if raw_id > 0x1FF:
        _, unpacked = split_body_address(raw_id)
        return unpacked
    return raw_id


def _is_finite(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def _norm3(v: tuple[float, float, float]) -> tuple[float, float, float] | None:
    if len(v) != 3 or not all(_is_finite(c) for c in v):
        return None
    x, y, z = float(v[0]), float(v[1]), float(v[2])
    mag = math.sqrt(x * x + y * y + z * z)
    if not math.isfinite(mag) or mag < 1e-6:
        return None
    return (x / mag, y / mag, z / mag)


def _dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _angle_deg(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.degrees(math.acos(max(-1.0, min(1.0, _dot3(a, b)))))


def _clean_text(raw: Any) -> str:
    if not isinstance(raw, str) or '\0' in raw:
        return ''
    return ' '.join(raw.split()).strip()


def _classify_target_intent(type_code: int | None, type_name: str) -> TargetIntent:
    if type_code is not None:
        if is_surface_target_type(type_code):
            return TargetIntent.SURFACE_LANDING
        if is_ring_or_res_target_type(type_code):
            return TargetIntent.RING_OR_RES_DROP
        if is_orbital_station_target_type(type_code):
            return TargetIntent.ORBITAL_STATION_APPROACH
        if is_star_or_jump_target_type(type_code):
            return TargetIntent.STAR_OR_JUMP
        return TargetIntent.NONE_OR_OTHER

    low = type_name.strip().casefold()
    if low in ('planet', 'surface_port', 'surface_settlement'):
        return TargetIntent.SURFACE_LANDING
    if low in ('ring_or_belt', 'belt_cluster', 'surface_or_signal', 'res_site'):
        return TargetIntent.RING_OR_RES_DROP
    if low in (
        'outpost_or_port',
        'orbis_ocellus_starport',
        'starport',
        'outpost',
        'fleet_carrier',
        'orbital_construction_site',
        'installation_or_outpost',
        'megaship',
    ):
        return TargetIntent.ORBITAL_STATION_APPROACH
    if low in ('star', 'star_system'):
        return TargetIntent.STAR_OR_JUMP
    return TargetIntent.NONE_OR_OTHER


def _extract_target_local_ruf(compass_snap: Any) -> tuple[float, float, float] | None:
    if compass_snap is None or not getattr(compass_snap, 'active', False):
        return None
    vec = getattr(compass_snap, 'vector', None)
    if not isinstance(vec, (tuple, list)) or len(vec) != 3:
        return None
    # CompassSnapshot.vector is Synthizer (Right, Forward, Up) -> RUF (Right, Up, Forward)
    return _norm3((float(vec[0]), float(vec[2]), float(vec[1])))


def _extract_sphere_metrics(sp: Any) -> dict[str, Any] | None:
    rx = getattr(sp, 'x', None)
    ry = getattr(sp, 'y', None)
    rz = getattr(sp, 'z', None)
    if not (_is_finite(rx) and _is_finite(ry) and _is_finite(rz)):
        return None
    x, y, z = float(rx), float(ry), float(rz)
    xyz_mag = math.sqrt(x * x + y * y + z * z)
    if not math.isfinite(xyz_mag) or xyz_mag <= 1e-5:
        return None
    ux, uy, uz = x / xyz_mag, y / xyz_mag, z / xyz_mag
    raw_dist = getattr(sp, 'distance_norm', None)
    dist = float(raw_dist) if (_is_finite(raw_dist) and float(raw_dist) > 1e-5) else xyz_mag
    if not math.isfinite(dist) or dist <= 1e-5:
        dist = xyz_mag
    raw_rad = getattr(sp, 'radius', 0.0)
    rad = max(0.0, float(raw_rad)) if _is_finite(raw_rad) else 0.0
    ang_ratio = min(0.999, max(0.0, rad / dist))
    ang_rad_deg = math.degrees(math.asin(ang_ratio))
    off_axis_deg = math.degrees(math.acos(max(-1.0, min(1.0, uz))))
    raw_cls = _clean_text(getattr(sp, 'body_class', 'unknown')).casefold()
    body_class = raw_cls if raw_cls in ('star', 'planet', 'moon', 'other_celestial', 'unknown') else 'unknown'
    return {
        'sphere': sp,
        'local_ruf': (ux, uy, uz),
        'uz': uz,
        'in_front': uz > _THREAT_IN_FRONT_MIN_UZ,
        'dist': dist,
        'ang_rad_deg': ang_rad_deg,
        'off_axis_deg': off_axis_deg,
        'body_class': body_class,
        'is_danger_rgba': bool(getattr(sp, 'is_danger_rgba', False)),
        'is_hazard': bool(getattr(sp, 'is_hazard', False)),
        'body_name': _clean_text(getattr(sp, 'body_name', '')),
        'body_id': None,
        'phys_radius_m': None,
        'phys_distance_m': None,
    }


def _classes_compatible(cls_a: str, cls_b: str) -> bool:
    if cls_a in ('unknown', 'other_celestial', '') or cls_b in ('unknown', 'other_celestial', ''):
        return True
    if cls_a in ('planet', 'moon') and cls_b in ('planet', 'moon'):
        return True
    return cls_a == cls_b


def _valid_physical_radius_dist(
    radius_m: Any,
    distance_m: Any,
    *,
    is_star: bool = False,
) -> tuple[float, float, float] | None:
    if not (_is_finite(radius_m) and _is_finite(distance_m)):
        return None
    r, d = float(radius_m), float(distance_m)
    if not (0.0 < r < d and r >= 1000.0):
        return None
    eff_r = (r * _STAR_EXCLUSION_RADIUS_SCALE) if is_star else r
    ang_deg = math.degrees(math.asin(min(0.999, eff_r / d)))
    return (r, d, ang_deg)


def _metric_from_physical_body(
    *,
    dir_ruf: tuple[float, float, float],
    radius_m: float,
    distance_m: float,
    ang_rad_deg: float,
    body_class: str,
    body_name: str,
    body_id: int | None = None,
) -> dict[str, Any]:
    uz = dir_ruf[2]
    return {
        'sphere': None,
        'local_ruf': dir_ruf,
        'uz': uz,
        'in_front': uz > _THREAT_IN_FRONT_MIN_UZ,
        'dist': min(1.0, max(0.05, radius_m / distance_m)),
        'ang_rad_deg': ang_rad_deg,
        'off_axis_deg': math.degrees(math.acos(max(-1.0, min(1.0, uz)))),
        'body_class': body_class if body_class in ('star', 'planet', 'moon') else 'unknown',
        'is_danger_rgba': False,
        'is_hazard': (body_class == 'star'),
        'body_name': body_name,
        'body_id': body_id,
        'phys_radius_m': radius_m,
        'phys_distance_m': distance_m,
    }


def _enrich_metrics_with_physics(
    metrics: list[dict[str, Any]],
    *,
    body_physics: Any = None,
    nearby_bodies: tuple[Any, ...] = (),
    synthesize_missing: bool = True,
) -> list[dict[str, Any]]:
    bp_class = (
        'star'
        if getattr(body_physics, 'is_star', False)
        else ('planet' if getattr(body_physics, 'is_planet', False) else 'unknown')
    ) if body_physics is not None else 'unknown'
    bp_vals = (
        _valid_physical_radius_dist(
            getattr(body_physics, 'radius_m', None),
            getattr(body_physics, 'distance_m', None),
            is_star=(bp_class == 'star'),
        )
        if body_physics is not None
        else None
    )
    bp_bid = _extract_body_id(getattr(body_physics, 'body_id', None)) if body_physics is not None else None
    bp_same_place = bool(getattr(body_physics, 'same_place', False)) if body_physics is not None else False
    raw_bp_dir = getattr(body_physics, 'direction_ruf', None) if (body_physics is not None and bp_same_place) else None
    bp_dir = (
        _norm3((float(raw_bp_dir[0]), float(raw_bp_dir[1]), float(raw_bp_dir[2])))
        if isinstance(raw_bp_dir, (tuple, list)) and len(raw_bp_dir) == 3
        else None
    )
    bp_name = _clean_text(getattr(body_physics, 'name', '')) if body_physics is not None else ''
    bp_cls_matches = sum(1 for m in metrics if _classes_compatible(m['body_class'], bp_class))

    nb_entries: list[tuple[str, str, int | None, tuple[float, float, float], float, float, float]] = []
    for nb in nearby_bodies:
        nb_cls = _clean_text(getattr(nb, 'kind', 'unknown')).casefold()
        nb_vals = _valid_physical_radius_dist(
            getattr(nb, 'radius_m', None),
            getattr(nb, 'distance_m', None),
            is_star=(nb_cls == 'star'),
        )
        raw_nb_dir = getattr(nb, 'direction_ruf', None)
        if nb_vals is None or not isinstance(raw_nb_dir, (tuple, list)) or len(raw_nb_dir) != 3:
            continue
        nb_dir = _norm3((float(raw_nb_dir[0]), float(raw_nb_dir[1]), float(raw_nb_dir[2])))
        if nb_dir is None:
            continue
        nb_name = _clean_text(getattr(nb, 'name', ''))
        nb_bid = _extract_body_id(getattr(nb, 'body_id', None))
        nb_entries.append((nb_cls, nb_name, nb_bid, nb_dir, *nb_vals))

    for m in metrics:
        matched = False
        if bp_vals is not None and _classes_compatible(m['body_class'], bp_class):
            if bp_dir is not None:
                matched = _dot3(bp_dir, m['local_ruf']) >= _PHYS_MATCH_MIN_DOT
            elif bp_name and m['body_name']:
                matched = bp_name.casefold() == m['body_name'].casefold()
            elif bp_cls_matches == 1 and (m['in_front'] or len(metrics) == 1):
                matched = True
            if matched:
                m['phys_radius_m'], m['phys_distance_m'], m['ang_rad_deg'] = bp_vals
                if m['body_class'] == 'unknown' and bp_class != 'unknown':
                    m['body_class'] = bp_class
                if not m['body_name'] and bp_name:
                    m['body_name'] = bp_name
                if m['body_id'] is None and bp_bid is not None:
                    m['body_id'] = bp_bid
                continue

        best_nb: tuple[float, str, str, int | None, float, float, float] | None = None
        for nb_cls, nb_name, nb_bid, nb_dir, nb_r, nb_d, nb_ang in nb_entries:
            if not _classes_compatible(m['body_class'], nb_cls):
                continue
            d_val = _dot3(nb_dir, m['local_ruf'])
            if d_val >= _PHYS_MATCH_MIN_DOT and (best_nb is None or d_val > best_nb[0]):
                best_nb = (d_val, nb_cls, nb_name, nb_bid, nb_r, nb_d, nb_ang)
        if best_nb is not None:
            _, nb_cls, nb_name, nb_bid, nb_r, nb_d, nb_ang = best_nb
            m['phys_radius_m'], m['phys_distance_m'], m['ang_rad_deg'] = nb_r, nb_d, nb_ang
            if m['body_class'] == 'unknown' and nb_cls in ('star', 'planet', 'moon'):
                m['body_class'] = nb_cls
            if not m['body_name'] and nb_name:
                m['body_name'] = nb_name
            if m['body_id'] is None and nb_bid is not None:
                m['body_id'] = nb_bid

    if synthesize_missing:
        if bp_vals is not None and bp_dir is not None:
            bp_r, bp_d, bp_ang = bp_vals
            has_match = any(
                _classes_compatible(m['body_class'], bp_class) and _dot3(bp_dir, m['local_ruf']) >= _PHYS_MATCH_MIN_DOT
                for m in metrics
            )
            if not has_match and (bp_ang >= 3.0 or bp_d <= 20.0 * bp_r):
                metrics.append(_metric_from_physical_body(
                    dir_ruf=bp_dir, radius_m=bp_r, distance_m=bp_d, ang_rad_deg=bp_ang,
                    body_class=bp_class, body_name=bp_name, body_id=bp_bid,
                ))
        for nb_cls, nb_name, nb_bid, nb_dir, nb_r, nb_d, nb_ang in nb_entries:
            has_match = any(
                _classes_compatible(m['body_class'], nb_cls) and _dot3(nb_dir, m['local_ruf']) >= _PHYS_MATCH_MIN_DOT
                for m in metrics
            )
            if not has_match and (nb_ang >= 3.0 or nb_d <= 20.0 * nb_r):
                metrics.append(_metric_from_physical_body(
                    dir_ruf=nb_dir, radius_m=nb_r, distance_m=nb_d, ang_rad_deg=nb_ang,
                    body_class=nb_cls, body_name=nb_name, body_id=nb_bid,
                ))
    return metrics


def _is_physically_blocking(
    m: dict[str, Any],
    *,
    target_local_ruf: tuple[float, float, float] | None,
    target_dist_m: float | None,
    target_intent: TargetIntent,
    target_body_id: int | None = None,
    target_name: str = '',
    is_direct_body_target: bool = False,
) -> bool:
    is_star = m.get('body_class') == 'star'
    if target_intent == TargetIntent.SURFACE_LANDING and not is_star:
        return False
    r_m = m.get('phys_radius_m')
    d_m = m.get('phys_distance_m')
    if r_m is None or d_m is None or target_dist_m is None or target_local_ruf is None or not m['in_front']:
        return False
    if is_direct_body_target:
        m_bid = m.get('body_id')
        if target_body_id is not None and m_bid is not None and m_bid == target_body_id:
            return False
        m_name = str(m.get('body_name') or '').strip().casefold()
        t_name = target_name.strip().casefold()
        if m_name and t_name and m_name == t_name:
            return False
        # Guard against high-supercruise timestamp lag when body_id/name are unavailable on a direct body target.
        if (
            m_bid is None
            and not m_name
            and abs(target_dist_m - d_m) <= max(r_m, 0.02 * d_m)
            and _angle_deg(m['local_ruf'], target_local_ruf) <= max(5.0, m['ang_rad_deg'])
        ):
            return False
    along = d_m * _dot3(m['local_ruf'], target_local_ruf)
    if along <= 0.0 or target_dist_m <= along:
        return False
    perp = math.sqrt(max(0.0, d_m * d_m - along * along))
    eff_r = (r_m * _STAR_EXCLUSION_RADIUS_SCALE) if is_star else r_m
    return perp <= 1.05 * eff_r


def _select_threat_sphere(
    spheres: tuple[Any, ...],
    *,
    phase: FlightPhase,
    target_intent: TargetIntent,
    target_local_ruf: tuple[float, float, float] | None,
    overheating: bool,
    heat_pct: float | None,
    target_obscured: bool = False,
    impact_warning: bool = False,
    body_physics: Any = None,
    nearby_bodies: tuple[Any, ...] = (),
    target_dist_m: float | None = None,
    target_body_id: int | None = None,
    target_name: str = '',
    is_direct_body_target: bool = False,
    synthesize_missing: bool = True,
) -> dict[str, Any] | None:
    metrics = [m for m in (_extract_sphere_metrics(sp) for sp in spheres) if m is not None]
    _enrich_metrics_with_physics(
        metrics,
        body_physics=body_physics,
        nearby_bodies=nearby_bodies,
        synthesize_missing=synthesize_missing,
    )
    if not metrics:
        return None
    if len(metrics) == 1:
        return metrics[0]

    hot_now = overheating or (heat_pct is not None and heat_pct >= 70.0)
    orbital_surface = phase in (FlightPhase.ORBITAL_CRUISE, FlightPhase.GLIDE_AND_SURFACE)

    def _rank(m: dict[str, Any]) -> tuple[int, float, float]:
        bcls = m['body_class']
        in_front = m['in_front']
        is_danger = m['is_danger_rgba'] or m['is_hazard']
        phys_block = _is_physically_blocking(
            m,
            target_local_ruf=target_local_ruf,
            target_dist_m=target_dist_m,
            target_intent=target_intent,
            target_body_id=target_body_id,
            target_name=target_name,
            is_direct_body_target=is_direct_body_target,
        )
        if hot_now and (bcls == 'star' or m['is_danger_rgba']):
            prio = 0 if in_front else 1
        elif orbital_surface and not hot_now and bcls in ('planet', 'moon') and in_front:
            prio = 0
        elif target_local_ruf is not None and in_front and (
            bcls == 'star' or is_danger or target_obscured or impact_warning or phys_block
        ):
            sep = _angle_deg(target_local_ruf, m['local_ruf'])
            prio = 0 if sep <= (m['ang_rad_deg'] + 10.0) else (1 if is_danger else 2)
        elif in_front and (bcls == 'star' or is_danger):
            prio = 1
        elif in_front:
            prio = 2
        elif is_danger or bcls == 'star':
            prio = 3 if hot_now else 4
        else:
            prio = 5
        return (prio, -m['ang_rad_deg'], m['dist'])

    # Note: in orbital/surface without thermal heat, prefer front planet over distant star;
    # when target_intent is SURFACE_LANDING and a planet is right ahead while star is behind,
    # front planet ranks cleanly ahead of rear star (prio 2 vs 4).
    if target_intent == TargetIntent.SURFACE_LANDING and not hot_now:
        front_planets = [m for m in metrics if m['in_front'] and m['body_class'] in ('planet', 'moon')]
        front_stars = [m for m in metrics if m['in_front'] and (m['body_class'] == 'star' or m['is_hazard'])]
        if front_planets and not front_stars:
            return min(front_planets, key=lambda m: (-m['ang_rad_deg'], m['dist']))

    return min(metrics, key=_rank)


class CelestialSituationBuilder:
    """Stateful Layer 1 builder deriving ``CelestialSituation`` from verified inputs."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._prev_heat_pct: float | None = None
        self._prev_heat_mono: float | None = None
        self._heat_rate_ema: float = 0.0
        self._prev_scooping: bool = False
        self._scoop_grace_until_mono: float = -1e9
        self._docking_released: bool = False
        self._docking_target_key: tuple[int | None, str] | None = None
        self._prev_system_address: int = 0
        self._obscured_planet_active: bool = False
        self._obscured_target_key: tuple[int, int | None, str, str] | None = None

    def _reset_thermal_filter(self) -> None:
        self._prev_heat_pct = None
        self._prev_heat_mono = None
        self._heat_rate_ema = 0.0

    def _update_heat_rate(self, heat_pct: Any, now_mono: float) -> tuple[float | None, float]:
        if not _is_finite(heat_pct):
            self._reset_thermal_filter()
            return None, 0.0
        val = float(heat_pct)
        if val < 0.0 or val > 500.0:
            self._reset_thermal_filter()
            return None, 0.0

        if (
            self._prev_heat_pct is None
            or self._prev_heat_mono is None
            or now_mono < self._prev_heat_mono
            or (now_mono - self._prev_heat_mono) > _HEAT_RESET_DT_S
        ):
            self._prev_heat_pct = val
            self._prev_heat_mono = now_mono
            self._heat_rate_ema = 0.0
            return val, 0.0

        dt = now_mono - self._prev_heat_mono
        if dt >= _HEAT_MIN_DT_S:
            raw_rate = (val - self._prev_heat_pct) / dt
            alpha = 1.0 - math.exp(-dt / _HEAT_EMA_TAU_S)
            self._heat_rate_ema += alpha * (raw_rate - self._heat_rate_ema)
            self._prev_heat_pct = val
            self._prev_heat_mono = now_mono
        return val, self._heat_rate_ema

    def build(self, inp: SafetySituationInput) -> CelestialSituation:
        """Transform one ``SafetySituationInput`` tick into a ``CelestialSituation``."""
        now = float(inp.now_mono) if _is_finite(inp.now_mono) else 0.0
        sys_addr = (
            inp.system_address
            if (not isinstance(inp.system_address, bool) and isinstance(inp.system_address, int) and inp.system_address > 0)
            else 0
        )

        # System jump resets thermal EMA, scoop grace, and docking release.
        if sys_addr > 0 and self._prev_system_address > 0 and sys_addr != self._prev_system_address:
            self._reset_thermal_filter()
            self._scoop_grace_until_mono = -1e9
            self._prev_scooping = False
            self._docking_released = False
            self._docking_target_key = None
            self._obscured_planet_active = False
            self._obscured_target_key = None
        if sys_addr > 0:
            self._prev_system_address = sys_addr

        # Nav target extraction (accepts compass_mode == 8 cleanly for surface ports/settlements).
        nt = inp.nav_target
        locked_tid = normalize_locked_target_id(getattr(nt, 'locked_target_id', None) if nt is not None else None)
        target_name = _clean_text(getattr(nt, 'target_name', '') if nt is not None else '')
        target_type_token = _clean_text(getattr(nt, 'target_type_token', '') if nt is not None else '')
        raw_tcode = getattr(nt, 'target_type_code', None) if nt is not None else None
        target_type_code = raw_tcode if (not isinstance(raw_tcode, bool) and isinstance(raw_tcode, int)) else None
        target_type_name = _clean_text(getattr(nt, 'target_type_name', '') if nt is not None else '')

        raw_bid = getattr(nt, 'body_id', None) if nt is not None else None
        target_body_id = raw_bid if (not isinstance(raw_bid, bool) and isinstance(raw_bid, int) and raw_bid >= 0) else None
        raw_nt_sys = getattr(nt, 'system_address', None) if nt is not None else None
        target_sys_addr = raw_nt_sys if (not isinstance(raw_nt_sys, bool) and isinstance(raw_nt_sys, int) and raw_nt_sys > 0) else None
        if (target_body_id is None or target_sys_addr is None) and nt is not None:
            baddr = getattr(nt, 'body_address', 0)
            if not isinstance(baddr, bool) and isinstance(baddr, int) and baddr > 0:
                s_a, b_i = split_body_address(baddr)
                if target_body_id is None:
                    target_body_id = b_i
                if target_sys_addr is None and s_a > 0:
                    target_sys_addr = s_a

        target_intent = _classify_target_intent(target_type_code, target_type_name)

        # DockingGranted release lifecycle.
        cur_tkey = (locked_tid, target_name.casefold())
        if inp.docked or inp.landed or inp.hyperspace:
            self._docking_released = False
            self._docking_target_key = None
        else:
            if self._docking_released and self._docking_target_key is not None and not inp.docking_granted:
                prev_tid, prev_tname = self._docking_target_key
                tid_changed = prev_tid is not None and locked_tid is not None and locked_tid != prev_tid
                name_changed = bool(prev_tname and target_name and target_name.casefold() != prev_tname)
                if tid_changed or name_changed:
                    self._docking_released = False
                    self._docking_target_key = None
            if inp.docking_granted:
                self._docking_released = True
                self._docking_target_key = cur_tkey

        # 8s full-tank scoop grace lifecycle.
        # Elite Dangerous can keep Flags.ScoopingFuel latched at 100% tank with 0.00/s intake;
        # treat that as exited scooping once rate is explicitly confirmed inactive so the 8s grace runs.
        full_tank_now = bool(_is_finite(inp.fuel_pct) and float(inp.fuel_pct) >= _SCOOP_FULL_TANK_PCT)
        active_scooping = bool(inp.fuel_scooping and not (full_tank_now and inp.fuel_scoop_rate_active is False))
        grace_blocked = bool(
            inp.docked
            or inp.landed
            or inp.hyperspace
            or inp.fsd_charging
            or inp.sca_active
            or not inp.supercruise
        )
        if grace_blocked:
            self._scoop_grace_until_mono = -1e9
            scoop_grace_active = False
        elif active_scooping:
            self._scoop_grace_until_mono = -1e9
            scoop_grace_active = False
        else:
            if self._prev_scooping and full_tank_now:
                self._scoop_grace_until_mono = now + _SCOOP_GRACE_DURATION_S
            scoop_grace_active = now < self._scoop_grace_until_mono

        self._prev_scooping = bool(active_scooping and inp.supercruise and not (inp.docked or inp.landed or inp.hyperspace))

        # Mutually exclusive FlightPhase precedence (Status.Flags/Flags2 + Journal only).
        if inp.docked or inp.landed:
            phase = FlightPhase.DOCKED_OR_LANDED
        elif inp.hyperspace:
            phase = FlightPhase.HYPERSPACE
        elif inp.glide_mode or (not inp.supercruise and inp.has_lat_long):
            phase = FlightPhase.GLIDE_AND_SURFACE
        elif inp.supercruise and (inp.has_lat_long or inp.orbital_cruise_active):
            phase = FlightPhase.ORBITAL_CRUISE
        elif inp.supercruise and inp.fsd_charging:
            phase = FlightPhase.SUPERCRUISE_FSD_CHARGING
        elif inp.supercruise and inp.sca_active:
            phase = FlightPhase.SUPERCRUISE_SCA
        elif inp.supercruise and (active_scooping or scoop_grace_active):
            phase = FlightPhase.SUPERCRUISE_SCOOPING
        elif inp.supercruise and inp.post_jump_arrival_active:
            phase = FlightPhase.POST_JUMP_ARRIVAL
        elif inp.supercruise:
            phase = FlightPhase.SUPERCRUISE_CRUISE
        else:
            phase = FlightPhase.NORMAL_SPACE_FLIGHT

        heat_val, heat_rate = self._update_heat_rate(inp.heat_pct, now)

        # Lookahead cap under SCO overdrive.
        raw_lookahead = float(inp.lookahead_scale) if _is_finite(inp.lookahead_scale) else 1.0
        eff_lookahead = max(1.0, raw_lookahead)
        eff_lookahead = min(eff_lookahead, 2.0 if inp.sco_active else 2.4)

        loc_body = _clean_text(inp.location_body)
        loc_body_id = (
            inp.location_body_id
            if (not isinstance(inp.location_body_id, bool) and isinstance(inp.location_body_id, int) and inp.location_body_id >= 0)
            else None
        )

        cur_obscured_key = (sys_addr, locked_tid, target_name.casefold(), target_intent.value)
        if cur_obscured_key != self._obscured_target_key:
            self._obscured_planet_active = False
            self._obscured_target_key = cur_obscured_key
        obscured_phase_blocked = bool(
            inp.docked
            or inp.landed
            or inp.hyperspace
            or not inp.supercruise
            or inp.sca_active
            or self._docking_released
            or phase in (FlightPhase.ORBITAL_CRUISE, FlightPhase.GLIDE_AND_SURFACE)
        )
        if obscured_phase_blocked:
            self._obscured_planet_active = False

        is_non_landable_planet_target = bool(
            target_type_code == LT_TYPE_PLANET
            or (target_type_code is None and target_type_name.casefold() == 'planet_non_landable')
        )
        is_direct_body_target = bool(
            target_type_code in (LT_TYPE_LANDABLE_PLANET, LT_TYPE_PLANET, LT_TYPE_STAR)
            or (target_type_code is None and target_type_name.casefold() in ('planet', 'planet_non_landable', 'star'))
        )
        target_local_ruf = _extract_target_local_ruf(inp.compass_snap)
        raw_nt_dist = getattr(nt, 'best_distance_m', None) if nt is not None else None
        nt_dist_m = float(raw_nt_dist) if _is_finite(raw_nt_dist) and float(raw_nt_dist) > 0.0 else None
        radar_visible = bool(inp.radar_snap is not None and getattr(inp.radar_snap, 'visible', False))
        spheres = tuple(getattr(inp.radar_snap, 'spheres', ()) or ()) if radar_visible else ()
        threat_m = _select_threat_sphere(
            spheres,
            phase=phase,
            target_intent=target_intent,
            target_local_ruf=target_local_ruf,
            overheating=bool(inp.overheating),
            heat_pct=heat_val,
            target_obscured=bool(inp.target_obscured or self._obscured_planet_active),
            impact_warning=bool(inp.impact_warning),
            body_physics=inp.body_physics,
            nearby_bodies=tuple(inp.nearby_bodies or ()),
            target_dist_m=nt_dist_m,
            target_body_id=target_body_id,
            target_name=target_name,
            is_direct_body_target=is_direct_body_target,
            synthesize_missing=not (inp.docked or inp.landed or inp.hyperspace),
        )

        threat_present = threat_m is not None
        threat_body_class = threat_m['body_class'] if threat_m is not None else 'unknown'
        threat_is_danger_rgba = threat_m['is_danger_rgba'] if threat_m is not None else False
        threat_is_hazard = threat_m['is_hazard'] if threat_m is not None else False
        threat_in_front = threat_m['in_front'] if threat_m is not None else False
        threat_uz = threat_m['uz'] if threat_m is not None else 0.0
        threat_local_ruf = threat_m['local_ruf'] if threat_m is not None else None
        threat_off_axis_deg = threat_m['off_axis_deg'] if threat_m is not None else 180.0
        threat_ang_rad_deg = threat_m['ang_rad_deg'] if threat_m is not None else 0.0
        threat_dist = threat_m['dist'] if threat_m is not None else 0.0
        threat_body = (threat_m['body_name'] if threat_m is not None else '') or loc_body

        target_sep_deg: float | None = None
        if target_local_ruf is not None and threat_local_ruf is not None:
            target_sep_deg = _angle_deg(target_local_ruf, threat_local_ruf)

        if threat_present:
            nose_clear = threat_off_axis_deg - threat_ang_rad_deg
            if target_local_ruf is not None and target_local_ruf[2] > 0.0 and target_sep_deg is not None:
                threat_clearance_deg = min(nose_clear, target_sep_deg - threat_ang_rad_deg)
            else:
                threat_clearance_deg = nose_clear
        else:
            threat_clearance_deg = 180.0

        physical_obscured = bool(
            threat_m is not None
            and _is_physically_blocking(
                threat_m,
                target_local_ruf=target_local_ruf,
                target_dist_m=nt_dist_m,
                target_intent=target_intent,
                target_body_id=target_body_id,
                target_name=target_name,
                is_direct_body_target=is_direct_body_target,
            )
        )
        effective_inp_obscured = bool(inp.target_obscured or physical_obscured)

        if not obscured_phase_blocked:
            if effective_inp_obscured and threat_present and threat_in_front and threat_body_class in ('planet', 'moon'):
                self._obscured_planet_active = True
            elif not effective_inp_obscured and self._obscured_planet_active:
                still_blocking_planet = bool(
                    threat_present
                    and threat_in_front
                    and threat_body_class in ('planet', 'moon')
                    and (
                        (target_sep_deg is not None and target_sep_deg <= (threat_ang_rad_deg + 10.0))
                        or threat_clearance_deg < 16.0
                    )
                )
                if not still_blocking_planet:
                    self._obscured_planet_active = False

        # Intended-body matching (never use truthy ``if body_id:``; body_id == 0 is primary star!).
        cone_deg = max(35.0, threat_ang_rad_deg + 18.0)
        in_cone = bool(
            threat_present
            and (
                threat_off_axis_deg <= cone_deg
                or (target_sep_deg is not None and target_sep_deg <= cone_deg)
            )
        )
        bid_match = (target_body_id is not None and loc_body_id is not None and target_body_id == loc_body_id)
        loc_cf = loc_body.casefold()
        token_match = bool(
            loc_cf
            and (
                (target_type_token and target_type_token.casefold() == loc_cf)
                or (target_name and target_name.casefold() == loc_cf)
            )
        )

        threat_name_cf = threat_m['body_name'].casefold() if (threat_m is not None and threat_m.get('body_name')) else ''
        target_name_cf = target_name.casefold()
        threat_matches_target_name = bool(threat_name_cf and target_name_cf and threat_name_cf == target_name_cf)
        threat_conflicts_target_name = bool(threat_name_cf and target_name_cf and threat_name_cf != target_name_cf)
        threat_body_id = threat_m.get('body_id') if threat_m is not None else None
        threat_bid_match = (target_body_id is not None and threat_body_id is not None and target_body_id == threat_body_id)
        threat_bid_conflict = (target_body_id is not None and threat_body_id is not None and target_body_id != threat_body_id)

        is_intended_body = False
        if target_intent == TargetIntent.SURFACE_LANDING and threat_body_class != 'star':
            if bid_match or token_match:
                is_intended_body = True
            elif in_cone and (threat_body_class in ('planet', 'moon') or not threat_is_hazard):
                is_intended_body = True
        elif target_intent == TargetIntent.STAR_OR_JUMP:
            is_jump_system = (
                target_type_code == LT_TYPE_NEARBY_SYSTEM
                or target_type_name.casefold() == 'star_system'
                or (target_sys_addr is not None and sys_addr > 0 and target_sys_addr != sys_addr)
            )
            if not is_jump_system:
                if bid_match or token_match:
                    is_intended_body = True
                elif threat_body_class == 'star' and in_cone:
                    is_intended_body = True
                elif threat_body_class == 'unknown' and threat_is_hazard and in_cone and target_type_code == LT_TYPE_STAR:
                    is_intended_body = True
        elif target_intent in (TargetIntent.RING_OR_RES_DROP, TargetIntent.ORBITAL_STATION_APPROACH):
            if (
                threat_present
                and threat_body_class in ('planet', 'moon')
                and not threat_is_danger_rgba
                and in_cone
                and not effective_inp_obscured
                and not inp.impact_warning
            ):
                is_intended_body = True
        elif (
            is_non_landable_planet_target
            and threat_body_class != 'star'
            and not threat_conflicts_target_name
            and not threat_bid_conflict
        ):
            if (
                (bid_match or token_match or threat_bid_match or threat_matches_target_name)
                and not effective_inp_obscured
                and not inp.impact_warning
            ):
                is_intended_body = True
            elif (
                threat_present
                and threat_body_class in ('planet', 'moon')
                and not threat_is_danger_rgba
                and in_cone
                and not effective_inp_obscured
                and not inp.impact_warning
            ):
                is_intended_body = True

        geometric_obscured = bool(
            threat_present
            and threat_in_front
            and not is_intended_body
            and target_sep_deg is not None
            and (threat_body_class == 'star' or threat_is_hazard or threat_is_danger_rgba)
            and target_sep_deg <= (threat_ang_rad_deg + 4.0)
        )
        target_obscured = bool(effective_inp_obscured or geometric_obscured)

        return CelestialSituation(
            now_mono=now,
            phase=phase,
            target_intent=target_intent,
            scoop_grace_active=scoop_grace_active,
            docking_released=self._docking_released,
            heat_pct=heat_val,
            heat_rate_pct_per_s=heat_rate,
            overheating=bool(inp.overheating),
            impact_warning=bool(inp.impact_warning),
            sco_active=bool(inp.sco_active),
            lookahead_scale=eff_lookahead,
            beacon_active=bool(inp.beacon_active),
            system_address=sys_addr,
            location_body=loc_body,
            locked_target_id=locked_tid,
            target_name=target_name,
            target_type_code=target_type_code,
            target_local_ruf=target_local_ruf,
            threat_present=threat_present,
            threat_body=threat_body,
            threat_body_class=threat_body_class,
            threat_is_danger_rgba=threat_is_danger_rgba,
            threat_is_hazard=threat_is_hazard,
            threat_in_front=threat_in_front,
            threat_uz=threat_uz,
            threat_local_ruf=threat_local_ruf,
            threat_off_axis_deg=threat_off_axis_deg,
            threat_angular_radius_deg=threat_ang_rad_deg,
            threat_clearance_deg=threat_clearance_deg,
            threat_distance_norm=threat_dist,
            is_intended_body=is_intended_body,
            target_obscured=target_obscured,
            target_angular_sep_deg=target_sep_deg,
            manual_steering_toward_threat=bool(inp.manual_steering_toward_threat),
            gui_focus=inp.gui_focus,
            window_focused=bool(inp.window_focused),
            dashboard_open=bool(inp.dashboard_open),
            docking_computer_active=bool(inp.docking_computer_active),
        )


__all__ = ['CelestialSituationBuilder']
