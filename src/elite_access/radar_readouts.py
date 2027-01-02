"""Neutral 3D radar readouts for nearest star (Left Alt+F) and hostile contacts (Left Alt+E).

Pure read-only formatters consuming verified ``RadarSnapshot`` and fused ``SensorSystem``
telemetry. Angles match ``native.scaleform.hud.compass_math.format_compass_direction``
(used by ``Left Alt + G``) so both new hotkeys share one consistent degree vocabulary.
Never fabricates absolute distances for non-locked radar spheres or supercruise contacts.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Any

from . import i18n
from .dashboard import SCOOPABLE_STAR_CLASSES
from .i18n import format_degrees
from .star_avoidance import format_radar_distance
from .ui import UIProvider


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def _positive_finite_number(val: Any) -> float | None:
    if _is_finite_number(val) and float(val) > 0.0:
        return float(val)
    return None


def _format_hud_target_distance(clean_tdist: str | None, *, use_ko: bool) -> str | None:
    if not clean_tdist:
        return None
    from native.hubs.scaleform import _DIST_UNIT_RE, _DIST_UNIT_SPECS

    m = _DIST_UNIT_RE.match(clean_tdist)
    if m:
        ko_unit, en_unit = _DIST_UNIT_SPECS[m.group(2)]
        return f'{m.group(1)} {ko_unit if use_ko else en_unit}'
    return clean_tdist


def _clean_text(raw: Any) -> str | None:
    if not isinstance(raw, str) or '\0' in raw:
        return None
    cleaned = ' '.join(raw.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ').split()).strip()
    if not cleaned or cleaned.startswith('$'):
        return None
    return cleaned


def _fmt_deg(val: int, use_ko: bool) -> str:
    return format_degrees(val, lang=('ko' if use_ko else 'en'))


def format_neutral_3d_bearing(x: float, y: float, z: float, *, ko: bool | None = None) -> str:
    """Format ship-local radar ``(x=Right, y=Up, z=Forward)`` as neutral 3D degrees.

    Exact wording parity with ``native.scaleform.hud.compass_math.format_compass_direction``
    so ``Left Alt + F`` and ``Left Alt + E`` match ``Left Alt + G`` radar readouts.
    Returns ``''`` on non-finite or boolean coordinates (fail-closed).
    """
    if not (_is_finite_number(x) and _is_finite_number(y) and _is_finite_number(z)):
        return ''
    from native.hubs.ship_state import radar_local_to_compass_vector

    use_ko = i18n.is_korean() if ko is None else bool(ko)
    _vec, az, el, off, in_front, aligned = radar_local_to_compass_vector(float(x), float(y), float(z))
    if aligned:
        return '정면 정렬' if use_ko else 'Aligned ahead'

    el_abs = round(abs(float(el)))
    if el >= 5.0:
        v_part = f'위 {_fmt_deg(el_abs, True)}' if use_ko else f'up {_fmt_deg(el_abs, False)}'
        is_level_el = False
    elif el <= -5.0:
        v_part = f'아래 {_fmt_deg(el_abs, True)}' if use_ko else f'down {_fmt_deg(el_abs, False)}'
        is_level_el = False
    else:
        v_part = '수평' if use_ko else 'level'
        is_level_el = True

    if in_front:
        az_abs = round(abs(float(az)))
        if az >= 5.0:
            h_part = f'오른쪽 {_fmt_deg(az_abs, True)}' if use_ko else f'right {_fmt_deg(az_abs, False)}'
        elif az <= -5.0:
            h_part = f'왼쪽 {_fmt_deg(az_abs, True)}' if use_ko else f'left {_fmt_deg(az_abs, False)}'
        else:
            h_part = '좌우 정면' if use_ko else 'centered horizontally'
        ahead_lbl = '앞쪽' if use_ko else 'ahead'
        return f'{ahead_lbl}, {h_part}, {v_part}'

    off_r = round(float(off))
    parts = [f'뒤쪽 {_fmt_deg(off_r, True)}' if use_ko else f'behind {_fmt_deg(off_r, False)}']
    if 10.0 < az < 170.0:
        parts.append('오른쪽' if use_ko else 'right')
    elif -170.0 < az < -10.0:
        parts.append('왼쪽' if use_ko else 'left')
    if not is_level_el:
        parts.append(v_part)
    return ', '.join(parts)


def detect_fuel_scoop_installed(
    modules_info: Mapping[str, Any] | None,
    *,
    loadout_modules: Sequence[Mapping[str, Any]] | None = None,
) -> bool | None:
    """Return True/False if a Fuel Scoop is installed, or None when module data is unavailable."""
    raw_mods: Sequence[Any] | None = None
    if isinstance(modules_info, Mapping):
        cand = modules_info.get('Modules')
        if isinstance(cand, Sequence) and not isinstance(cand, (str, bytes)) and cand:
            raw_mods = cand
    if (
        raw_mods is None
        and isinstance(loadout_modules, Sequence)
        and not isinstance(loadout_modules, (str, bytes))
        and loadout_modules
    ):
        raw_mods = loadout_modules
    if raw_mods is None:
        return None
    for entry in raw_mods:
        if not isinstance(entry, Mapping):
            continue
        item = str(entry.get('Item') or '').casefold()
        if 'fuelscoop' in item:
            return True
    return False


def resolve_current_system_star_class(
    system_name: str | None,
    *,
    tracked_star: tuple[str | None, str] | None = None,
    nav_route: Mapping[str, Any] | None = None,
) -> str | None:
    """Resolve the current system's arrival star class without guessing across mismatched systems."""
    sys_clean = _clean_text(system_name)
    sys_cf = sys_clean.casefold() if sys_clean else None

    if isinstance(tracked_star, tuple) and len(tracked_star) == 2:
        t_sys_raw, t_cls_raw = tracked_star
        t_cls = _clean_text(t_cls_raw)
        if t_cls:
            t_sys = _clean_text(t_sys_raw)
            if t_sys is None:
                if sys_cf is None:
                    return t_cls
            elif sys_cf is not None and t_sys.casefold() == sys_cf:
                return t_cls

    if sys_cf and isinstance(nav_route, Mapping):
        route = nav_route.get('Route')
        if isinstance(route, Sequence) and not isinstance(route, (str, bytes)):
            for entry in route:
                if not isinstance(entry, Mapping):
                    continue
                e_sys = _clean_text(entry.get('StarSystem'))
                if e_sys and e_sys.casefold() == sys_cf:
                    e_cls = _clean_text(entry.get('StarClass'))
                    if e_cls:
                        return e_cls
    return None


def is_scoopable_star_class(star_class: str | None) -> bool | None:
    """Return True if ``star_class`` is KGBFOAM scoopable, False if not, or None if unknown."""
    cleaned = _clean_text(star_class)
    if not cleaned:
        return None
    return cleaned.split('_', 1)[0].upper() in SCOOPABLE_STAR_CLASSES


def format_star_status_readout(
    radar_snap: Any,
    *,
    docked: bool = False,
    landed: bool = False,
    body_is_planet: bool = False,
    scooping: bool = False,
    scoop_rate_text: str | None = None,
    overheating: bool = False,
    heat_pct: float | None = None,
    fuel_main: float | None = None,
    fuel_capacity: float | None = None,
    star_class: str | None = None,
    has_fuel_scoop: bool | None = None,
    ko: bool | None = None,
) -> str:
    """Format on-demand ``Left Alt + F`` neutral nearest-star bearing and fuel-scoop context."""
    use_ko = i18n.is_korean() if ko is None else bool(ko)
    if docked:
        return (
            '정거장에 도킹 중입니다. 가까운 항성 정보가 비활성 상태입니다'
            if use_ko
            else 'Docked at station. Nearest star info inactive'
        )
    if landed:
        return (
            '행성에 착륙 중입니다. 가까운 항성 정보가 비활성 상태입니다'
            if use_ko
            else 'Landed on surface. Nearest star info inactive'
        )
    if radar_snap is None or not getattr(radar_snap, 'visible', False):
        return '현재 3D 레이더가 비활성 상태입니다' if use_ko else '3D radar is currently inactive'

    body = getattr(radar_snap, 'primary_body', None)
    if body is None:
        return (
            '레이더에 감지된 가까운 항성이 없습니다'
            if use_ko
            else 'No nearby star detected on 3D radar'
        )

    is_hazard = bool(getattr(body, 'is_hazard', False))
    is_danger_rgba = bool(getattr(body, 'is_danger_rgba', False))
    raw_bcls = getattr(body, 'body_class', 'unknown')
    body_class = raw_bcls.strip().casefold() if isinstance(raw_bcls, str) and raw_bcls.strip() else 'unknown'

    if body_class == 'planet':
        is_planet = True
        is_star = False
        subj = '가장 가까운 천체(행성 근접)' if use_ko else 'Nearest body (near planet)'
    elif body_class == 'moon':
        is_planet = True
        is_star = False
        subj = '가장 가까운 천체(위성 근접)' if use_ko else 'Nearest body (near moon)'
    elif body_class == 'star':
        is_planet = False
        is_star = True
        subj = '가까운 항성' if use_ko else 'Nearest star'
    elif body_class == 'other_celestial':
        is_planet = False
        is_star = False
        subj = '가장 가까운 천체' if use_ko else 'Nearest celestial body'
    else:
        is_planet = bool(body_is_planet and not is_hazard and not scooping)
        is_star = not is_planet
        if is_planet:
            subj = '가장 가까운 천체(행성 근접)' if use_ko else 'Nearest body (near planet)'
        else:
            subj = '가까운 항성' if use_ko else 'Nearest star'

    bearing = format_neutral_3d_bearing(
        getattr(body, 'x', None),
        getattr(body, 'y', None),
        getattr(body, 'z', None),
        ko=use_ko,
    )
    parts: list[str] = [f'{subj}, {bearing}' if bearing else subj]

    has_heat_pct = bool(_is_finite_number(heat_pct) and 0.0 <= float(heat_pct) <= 500.0)
    hot_thermal = bool(overheating or (has_heat_pct and float(heat_pct) >= 65.0))
    if is_star:
        if is_hazard or is_danger_rgba or hot_thermal:
            parts.append('열권 근접' if use_ko else 'in thermal hazard zone')
        else:
            dist_n = getattr(body, 'distance_norm', None)
            rad = getattr(body, 'radius', None)
            if (
                _is_finite_number(dist_n)
                and float(dist_n) > 1e-4
                and _is_finite_number(rad)
                and float(rad) >= 0.0
                and (float(rad) / float(dist_n)) >= 0.22
            ):
                parts.append('근접' if use_ko else 'close')
            else:
                parts.append('위험 반경 밖' if use_ko else 'outside hazard zone')
    elif is_danger_rgba or is_hazard:
        parts.append('진입 금지 반경 근접' if use_ko else 'near exclusion zone')

    clean_rate = _clean_text(scoop_rate_text)
    if scooping and is_star:
        if clean_rate:
            parts.append(f'연료 채취 중 {clean_rate}' if use_ko else f'scooping fuel {clean_rate}')
        else:
            parts.append('연료 채취 중' if use_ko else 'scooping fuel')
    elif is_star:
        if has_fuel_scoop is False:
            parts.append('연료 스쿠프 미장착' if use_ko else 'no fuel scoop')
        clean_cls = _clean_text(star_class)
        if clean_cls:
            scoopable = is_scoopable_star_class(clean_cls)
            if scoopable is True:
                parts.append(f'{clean_cls}형 채취 가능' if use_ko else f'class {clean_cls} scoopable')
            elif scoopable is False:
                parts.append(f'{clean_cls}형 채취 불가' if use_ko else f'class {clean_cls} non-scoopable')

    if has_heat_pct:
        hp = int(round(float(heat_pct)))
        if overheating or float(heat_pct) >= 80.0:
            parts.append(f'열 {hp}% 위험' if use_ko else f'heat {hp}% critical')
        else:
            parts.append(f'열 {hp}%' if use_ko else f'heat {hp}%')
    elif overheating:
        parts.append('과열 위험' if use_ko else 'overheating')

    if _is_finite_number(fuel_main) and float(fuel_main) >= 0.0:
        if _is_finite_number(fuel_capacity) and float(fuel_capacity) > 0.0:
            fp = max(0, min(100, int(round((float(fuel_main) / float(fuel_capacity)) * 100.0))))
            parts.append(f'연료 {fp}%' if use_ko else f'fuel {fp}%')
        else:
            fm = float(fuel_main)
            parts.append(f'연료 {fm:.1f}톤' if use_ko else f'fuel {fm:.1f} tons')

    return ', '.join(parts)


def _format_contact_metrics(
    blip: Any,
    *,
    supercruise: bool,
    clean_tdist: str | None,
    use_ko: bool,
) -> list[str]:
    """Return distance + closing/opening metrics; strictly fail-closed in supercruise."""
    is_targeted = bool(getattr(blip, 'targeted', False))
    if supercruise:
        if is_targeted and clean_tdist:
            fmt_tdist = _format_hud_target_distance(clean_tdist, use_ko=use_ko)
            if fmt_tdist:
                return [fmt_tdist]
        return []

    out: list[str] = []
    dm = getattr(blip, 'distance_m', None)
    if _is_finite_number(dm) and float(dm) >= 0.0:
        dist_txt = format_radar_distance(float(dm), ko=use_ko)
        if dist_txt:
            out.append(dist_txt)
    elif is_targeted and clean_tdist:
        fmt_tdist = _format_hud_target_distance(clean_tdist, use_ko=use_ko)
        if fmt_tdist:
            out.append(fmt_tdist)

    cs = getattr(blip, 'closing_speed_mps', None)
    if _is_finite_number(cs):
        if float(cs) >= 35.0:
            out.append('접근 중' if use_ko else 'closing')
        elif float(cs) <= -35.0:
            out.append('이탈 중' if use_ko else 'opening')
    return out


def format_hostile_status_readout(
    radar_snap: Any,
    *,
    docked: bool = False,
    landed: bool = False,
    supercruise: bool = False,
    target_name: str | None = None,
    target_distance: str | None = None,
    ko: bool | None = None,
) -> str:
    """Format on-demand ``Left Alt + E`` hostile contact count, neutral 3D bearing, and distance."""
    use_ko = i18n.is_korean() if ko is None else bool(ko)
    if docked:
        return (
            '정거장에 도킹 중입니다. 적대 표적 정보가 비활성 상태입니다'
            if use_ko
            else 'Docked at station. Hostile contact info inactive'
        )
    if landed:
        return (
            '행성에 착륙 중입니다. 적대 표적 정보가 비활성 상태입니다'
            if use_ko
            else 'Landed on surface. Hostile contact info inactive'
        )
    if radar_snap is None or not getattr(radar_snap, 'visible', False):
        return '현재 3D 레이더가 비활성 상태입니다' if use_ko else '3D radar is currently inactive'

    from native.hubs.ship_state import blip_sort_distance

    blips = tuple(getattr(radar_snap, 'blips', ()) or ())
    hostiles = sorted(
        (b for b in blips if getattr(b, 'affiliation', None) == 'hostile_red'),
        key=blip_sort_distance,
    )
    armed = sorted(
        (
            b
            for b in blips
            if getattr(b, 'affiliation', None) != 'hostile_red'
            and (bool(getattr(b, 'hardpoints', False)) or getattr(b, 'affiliation', None) == 'armed_orange')
        ),
        key=blip_sort_distance,
    )
    clean_tname = _clean_text(target_name)
    clean_tdist = _clean_text(target_distance)

    if hostiles:
        h0 = hostiles[0]
        count = len(hostiles)
        bearing = format_neutral_3d_bearing(
            getattr(h0, 'x', None),
            getattr(h0, 'y', None),
            getattr(h0, 'z', None),
            ko=use_ko,
        )
        is_cmdr = bool(getattr(h0, 'hollow', False))
        if use_ko:
            count_part = f'적대 {count}척'
            nearest_lbl = '가장 가까운 적(플레이어)' if is_cmdr else '가장 가까운 적'
            lock_part = (
                (f'잠금 중 {clean_tname}' if clean_tname else '잠금 중')
                if bool(getattr(h0, 'targeted', False))
                else '미잠금'
            )
        else:
            count_part = '1 hostile' if count == 1 else f'{count} hostiles'
            nearest_lbl = 'nearest CMDR' if is_cmdr else 'nearest'
            lock_part = (
                (f'locked {clean_tname}' if clean_tname else 'locked')
                if bool(getattr(h0, 'targeted', False))
                else 'unlocked'
            )
        metrics = _format_contact_metrics(h0, supercruise=supercruise, clean_tdist=clean_tdist, use_ko=use_ko)
        nearest_part = f'{nearest_lbl} {bearing}' if bearing else nearest_lbl
        return ', '.join([count_part, nearest_part, *metrics, lock_part])

    if armed:
        a0 = armed[0]
        count = len(armed)
        bearing = format_neutral_3d_bearing(
            getattr(a0, 'x', None),
            getattr(a0, 'y', None),
            getattr(a0, 'z', None),
            ko=use_ko,
        )
        metrics = _format_contact_metrics(a0, supercruise=supercruise, clean_tdist=clean_tdist, use_ko=use_ko)
        if use_ko:
            parts = ['적대 표적 없음', f'무장 전개 함선 {count}척']
        else:
            parts = ['No hostile targets', '1 armed ship' if count == 1 else f'{count} armed ships']
        if bearing:
            parts.append(bearing)
        parts.extend(metrics)
        return ', '.join(parts)

    return '감지된 적대 표적이 없습니다' if use_ko else 'No hostile targets detected'


def _fresh_radar_snapshot(worker: Any, *, max_age_s: float = 2.5) -> Any:
    import time

    provider = getattr(worker, 'provider', None)
    if isinstance(provider, UIProvider):
        snap = provider.latest_radar_snapshot(max_age_s=max_age_s)
        if snap is not None:
            return snap
    cached = getattr(worker, '_latest_radar_snap', None)
    ts = float(getattr(worker, '_latest_radar_snap_mono', 0.0) or 0.0)
    if cached is not None and ts > 0.0 and (time.monotonic() - ts) <= max_age_s:
        return cached
    return None


def build_star_status_readout(worker: Any, *, max_age_s: float = 2.5) -> tuple[str, Any]:
    """Collect live worker telemetry (non-blocking) and format the ``Left Alt + F`` readout."""
    _val = worker._read_valid_state
    docked_now = _val('vehicle.docked') is True
    landed_now = _val('vehicle.landed') is True
    scooping_now = _val('flight.scooping_fuel') is True
    overheating_now = _val('warning.overheating') is True
    near_planet_now = bool(
        getattr(worker, '_orbital_monitor_active', False)
        or getattr(worker, '_orbital_hud_live', False)
        or _val('position.altitude') is not None
    )
    snap = None if (docked_now or landed_now) else _fresh_radar_snapshot(worker, max_age_s=max_age_s)

    ship_snap = worker._latest_ship_state_snapshot() if hasattr(worker, '_latest_ship_state_snapshot') else None
    ship_fuel = getattr(ship_snap, 'fuel', None) if ship_snap is not None else None
    fuel_main = _val('fuel.main')
    if not _is_finite_number(fuel_main) and ship_fuel is not None:
        cand_fm = getattr(ship_fuel, 'main_current', None)
        fuel_main = float(cand_fm) if _is_finite_number(cand_fm) else None
    fuel_cap = _positive_finite_number(_val('ship.fuel_capacity'))
    if fuel_cap is None and ship_fuel is not None:
        fuel_cap = _positive_finite_number(getattr(ship_fuel, 'main_capacity', None))
    if fuel_cap is None:
        ctrl = getattr(worker, 'controller', None)
        ship_fb = getattr(ctrl, '_ship_feedback', None) if ctrl is not None else None
        fuel_cap = _positive_finite_number(getattr(ship_fb, '_fuel_capacity', None))

    heat_fn = getattr(worker, '_fresh_heat_pct', None)
    heat_pct = heat_fn() if callable(heat_fn) else None

    scoop_rate_text = None
    provider = getattr(worker, 'provider', None)
    if scooping_now and isinstance(provider, UIProvider):
        surv_fn = getattr(provider, 'latest_survival_snapshot', None)
        if callable(surv_fn):
            surv = surv_fn(max_age_s=max_age_s)
            if surv is not None:
                scoop_rate_text = getattr(surv, 'fuel_scoop_rate_text', None)

    engine = getattr(worker, 'engine', None)
    mod_snap = engine.companion_snapshot('ModulesInfo') if hasattr(engine, 'companion_snapshot') else None
    mod_payload = mod_snap if isinstance(mod_snap, Mapping) else getattr(mod_snap, 'payload', None)
    lo_mods = engine.loadout_modules() if callable(getattr(engine, 'loadout_modules', None)) else None
    has_fuel_scoop = detect_fuel_scoop_installed(mod_payload, loadout_modules=lo_mods)

    nav_route = engine.companion_snapshot('NavRoute') if hasattr(engine, 'companion_snapshot') else None
    star_class = resolve_current_system_star_class(
        _val('location.system'),
        tracked_star=getattr(worker, '_current_system_star_class', None),
        nav_route=(nav_route if isinstance(nav_route, Mapping) else getattr(nav_route, 'payload', None)),
    )

    text = format_star_status_readout(
        snap,
        docked=docked_now,
        landed=landed_now,
        body_is_planet=near_planet_now,
        scooping=scooping_now,
        scoop_rate_text=scoop_rate_text,
        overheating=overheating_now,
        heat_pct=heat_pct,
        fuel_main=(float(fuel_main) if _is_finite_number(fuel_main) else None),
        fuel_capacity=fuel_cap,
        star_class=star_class,
        has_fuel_scoop=has_fuel_scoop,
    )
    return text, snap


def build_hostile_status_readout(worker: Any, *, max_age_s: float = 2.5) -> tuple[str, Any]:
    """Collect live worker telemetry (non-blocking) and format the ``Left Alt + E`` readout."""
    _val = worker._read_valid_state
    docked_now = _val('vehicle.docked') is True
    landed_now = _val('vehicle.landed') is True
    supercruise_now = _val('flight.supercruise') is True
    snap = None if (docked_now or landed_now) else _fresh_radar_snapshot(worker, max_age_s=max_age_s)
    hud_tname, hud_tdist = worker._fresh_hud_target_meta(max_age_s=3.5)
    text = format_hostile_status_readout(
        snap,
        docked=docked_now,
        landed=landed_now,
        supercruise=supercruise_now,
        target_name=hud_tname,
        target_distance=hud_tdist,
    )
    return text, snap
