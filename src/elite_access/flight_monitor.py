"""Live flight-state transition monitor for Supercruise and station approach.

Converts live verified HudTelemetrySnapshot updates into one-shot, non-spammy
NVDA flight alerts:
- Speaks live game HUD warnings verbatim (``SAFE DISENGAGE READY``, ``SLOW DOWN``,
  ``IMPACT``, ``PRESS [J] TO DISENGAGE``, cargo-scoop ``TOO FAST`` / ``ALIGN``)
- Renders pure mod-owned coaching (Supercruise 7-second rule, 7.5 km docking
  range, fuel scooping & SCO heat/fuel guards, cargo-scoop distance & direction,
  and ``Left Alt + R`` route readiness) in KO/EN via ``elite_access.i18n``.
"""
from __future__ import annotations

import math
import re
import time
from typing import Any, Callable

from .cargo_scoop_monitor import CargoScoopMonitor
from .flight_coaching import (
    MANEUVER_ROLL_PITCH_BEHIND_OFF_DEG,
    MANEUVER_ROLL_PITCH_COOLDOWN_S,
    MANEUVER_ROLL_PITCH_HOLD_S,
    MANEUVER_ROLL_PITCH_MAX_EL_DEG,
    MANEUVER_ROLL_PITCH_MIN_AZ_DEG,
    PRECISION_SPEED_COOLDOWN_S,
    PRECISION_SPEED_WARN_MS,
    PRECISION_THROTTLE_WARN_RATIO,
    ManeuverCoachingMonitor,
)
from .i18n import format_duration_short, pick, plural_en, t


WHISPER_GENERAL_COOLDOWN_S = 2.8
WHISPER_VERTICAL_REPEAT_COOLDOWN_S = 4.5
WHISPER_VERTICAL_FLIP_HYSTERESIS_S = 2.2
WHISPER_VERTICAL_JUMP_DEG = 15.0
WHISPER_ALIGNED_SUPPRESS_DEG = 8.0
_CLOCK_12_RE = re.compile(r"(?:^|[^0-9])12(?:\s*시|\s*o['’]?clock\b)", re.IGNORECASE)
_CLOCK_6_RE = re.compile(r"(?:^|[^0-9])6(?:\s*시|\s*o['’]?clock\b)", re.IGNORECASE)


DOCKING_RANGE_KM = 7.5
FUEL_SCOOP_MILESTONES_PCT: tuple[int, ...] = (50, 75, 90, 100)
SCOOP_HEAT_CAUTION_PCT = 66.0
SCOOP_HEAT_DANGER_PCT = 78.0
SCO_HEAT_CAUTION_PCT = 75.0
SCO_HEAT_DANGER_PCT = 90.0
SC_FUEL_DRAIN_THRESHOLDS_PCT: tuple[int, ...] = (25, 15)
LIGHT_SECOND_KM = 299_792.458
LIGHT_YEAR_KM = 9_460_730_472_580.8
SAFE_DISENGAGE_MAX_DIST_KM = 1_000.0   # 1.00 Mm
SAFE_DISENGAGE_MAX_SPEED_KMS = 1_000.0  # 1.00 Mm/s
_KM_OR_M_RE = re.compile(r'^([0-9]+(?:\.[0-9]+)?)\s*(km|m)$', re.IGNORECASE)
_ANY_DIST_RE = re.compile(r'^[<>]?\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*(m|km|Mm|Ls|kLs|Ly)$')
_ANY_SPEED_RE = re.compile(r'^[<>]?\s*[+\-]?([0-9]+(?:\.[0-9]+)?)\s*(m/s|km/s|Mm/s|c)?$')
_PLAIN_SPEED_RE = re.compile(r'^[+\-]?([0-9]+(?:\.[0-9]+)?)$')
_PERCENT_RE = re.compile(r'([0-9]+(?:\.[0-9]+)?)\s*%')


def parse_percent_value(text: str | None) -> float | None:
    if not isinstance(text, str):
        return None
    m = _PERCENT_RE.search(text)
    return float(m.group(1)) if m else None


def parse_normal_space_speed_ms(speed_text: str | None) -> float | None:
    """Parse normal-space speed strings like '35' or '48.2' into m/s."""
    if not isinstance(speed_text, str):
        return None
    m = _PLAIN_SPEED_RE.match(speed_text.strip())
    return float(m.group(1)) if m else None


def parse_normal_space_distance_km(dist_text: str | None) -> float | None:
    """Parse normal-space distance strings like '8.83km' or '750m' into kilometers.

    Returns None for astronomical units ('Mm', 'Ls', 'kLs', 'Ly') or unparseable text.
    """
    if not isinstance(dist_text, str):
        return None
    m = _KM_OR_M_RE.match(dist_text.strip())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    return val if unit == 'km' else val / 1000.0


def parse_distance_km(dist_text: str | None) -> float | None:
    """Parse any exact Elite HUD distance ('926m', '8.5km', '12.4Mm', '320Ls', '1.2kLs', '4.3Ly') into km.

    Threshold strings prefixed with '<' or '>' (e.g. CruisePanel '< 1.00Mm') return ``None``.
    """
    if not isinstance(dist_text, str):
        return None
    s = dist_text.strip()
    if not s or s[0] in '<>':
        return None
    m = _ANY_DIST_RE.match(s)
    if not m:
        return None
    val = float(m.group(1).replace(',', ''))
    unit = m.group(2)
    scale = {
        'm': 0.001,
        'km': 1.0,
        'Mm': 1_000.0,
        'Ls': LIGHT_SECOND_KM,
        'kLs': LIGHT_SECOND_KM * 1_000.0,
        'Ly': LIGHT_YEAR_KM,
    }.get(unit)
    return val * scale if scale is not None else None


def parse_speed_kms(speed_text: str | None) -> float | None:
    """Parse Elite HUD speed ('30.0km/s', '2.50Mm/s', '1.45c', '250m/s', '250') into km/s."""
    if not isinstance(speed_text, str):
        return None
    s = speed_text.strip()
    if not s or s[0] in '<>':
        return None
    m = _ANY_SPEED_RE.match(s)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    if unit is None or unit == 'm/s':
        return val / 1000.0
    if unit == 'km/s':
        return val
    if unit == 'Mm/s':
        return val * 1_000.0
    if unit == 'c':
        return val * LIGHT_SECOND_KM
    return None


def compute_supercruise_eta_seconds(dist_text: str | None, speed_text: str | None) -> float | None:
    """Compute physical Supercruise ETA (distance / speed) in seconds, matching HUD 0:07."""
    dist_km = parse_distance_km(dist_text)
    speed_kms = parse_speed_kms(speed_text)
    if dist_km is None or speed_kms is None or dist_km <= 0.0 or speed_kms <= 0.0:
        return None
    eta = dist_km / speed_kms
    if not (0.0 < eta <= 86_400.0):
        return None
    return eta


def format_eta(eta_seconds: float | None) -> str | None:
    """Format Supercruise ETA seconds into concise KO/EN NVDA phrasing."""
    if eta_seconds is None or eta_seconds <= 0.0:
        return None
    total = max(1, round(eta_seconds))
    if 60 <= total < 3600 and (total % 60) < 5:
        total -= (total % 60)
    dur = format_duration_short(total)
    return t('약 {dur}', 'about {dur}', dur=dur)


# Backward-compatible export used by native.scaleform.
format_eta_korean = format_eta


def format_route_readiness(
    *,
    system_name: str | None,
    destination: str | None,
    fuel_main: float | None,
    fuel_capacity: float | None,
    supercruise: bool,
    docked: bool,
    mass_locked: bool,
    fsd_cooldown: bool,
    fsd_charging: bool,
    nav_route: dict[str, Any] | None,
    scoopable_classes: frozenset[str],
    landing_gear: bool = False,
    cargo_scoop: bool = False,
    hardpoints: bool = False,
) -> str:
    """Format a concise KO/EN route, fuel, and FSD jump-readiness briefing (Left Alt + R)."""
    parts: list[str] = []
    if system_name:
        parts.append(t('현재 성계 {sys}', 'Current system {sys}', sys=system_name))

    # Fuel status
    if isinstance(fuel_main, (int, float)):
        if isinstance(fuel_capacity, (int, float)) and fuel_capacity > 0:
            pct = max(0, min(100, round((fuel_main / fuel_capacity) * 100)))
            parts.append(t('연료 {pct}%', 'Fuel {pct}%', pct=pct))
        else:
            parts.append(t('연료 {fuel:.1f}톤', 'Fuel {fuel:.1f} tons', fuel=fuel_main))

    # Next hop from NavRoute.json if available
    route_list = nav_route.get('Route') if isinstance(nav_route, dict) else None
    next_hop = None
    remaining_hops = 0
    route_status_added = False
    if isinstance(route_list, list) and len(route_list) >= 2:
        cur_idx = -1
        if system_name:
            for idx, entry in enumerate(route_list):
                if isinstance(entry, dict) and entry.get('StarSystem') == system_name:
                    cur_idx = idx
                    break
        if cur_idx >= 0 and cur_idx + 1 < len(route_list):
            next_hop = route_list[cur_idx + 1]
            remaining_hops = len(route_list) - 1 - cur_idx
        elif cur_idx == len(route_list) - 1:
            parts.append(pick('경로 최종 성계 도착', 'Arrived at final route system'))
            route_status_added = True
        elif cur_idx < 0:
            first_entry = route_list[0] if isinstance(route_list[0], dict) else {}
            final_entry = route_list[-1] if isinstance(route_list[-1], dict) else {}
            raw_first = first_entry.get('StarSystem')
            raw_final = final_entry.get('StarSystem')
            first_sys = raw_first.strip() if isinstance(raw_first, str) and raw_first.strip() else None
            final_sys = raw_final.strip() if isinstance(raw_final, str) and raw_final.strip() else None
            if system_name:
                if final_sys:
                    parts.append(t(
                        '경로 이탈 (저장된 경로 최종 목적지 {final})',
                        'Off route (plotted destination {final})',
                        final=final_sys,
                    ))
                else:
                    parts.append(pick('경로 이탈', 'Off route'))
                route_status_added = True
            elif first_sys and final_sys:
                total_hops = len(route_list) - 1
                parts.append(t(
                    '저장된 경로 출발 {first}, 최종 목적지 {final} (총 {hops}회)',
                    'Plotted route from {first} to {final} ({jumps} total)',
                    first=first_sys, final=final_sys, hops=total_hops, jumps=plural_en(total_hops, 'jump'),
                ))
                route_status_added = True
            elif final_sys:
                parts.append(t(
                    '저장된 경로 최종 목적지 {final}',
                    'Plotted route destination {final}',
                    final=final_sys,
                ))
                route_status_added = True

    if isinstance(next_hop, dict) and isinstance(next_hop.get('StarSystem'), str):
        hop_sys = next_hop['StarSystem'].strip()
        star_cls = str(next_hop.get('StarClass') or '').strip()
        hop_desc = t('다음 도약 {hop}', 'Next jump {hop}', hop=hop_sys)
        if star_cls:
            scoopable = star_cls.split('_', 1)[0].upper() in scoopable_classes
            scoop = pick('연료 보충 가능', 'scoopable') if scoopable else pick('연료 보충 불가', 'not scoopable')
            hop_desc += t(' ({star}형, {scoop})', ' (class {star}, {scoop})', star=star_cls, scoop=scoop)
        if remaining_hops > 0:
            hop_desc += t(', 남은 {hops}회', ', {jumps} remaining', hops=remaining_hops, jumps=plural_en(remaining_hops, 'jump'))
        parts.append(hop_desc)
    elif destination:
        parts.append(t('목적지 {dest}', 'Destination {dest}', dest=destination))
    elif not route_status_added:
        parts.append(pick('설정된 경로 없음', 'No route plotted'))

    # FSD readiness
    if docked:
        parts.append(pick('도킹 중', 'Docked'))
    elif fsd_charging:
        parts.append(pick('FSD 충전 중', 'FSD charging'))
    elif fsd_cooldown:
        parts.append(pick('FSD 냉각 중', 'FSD cooldown'))
    elif mass_locked:
        parts.append(pick('질량 잠금으로 도약 불가', 'Mass locked, FSD unavailable'))
    elif supercruise:
        parts.append(pick('슈퍼크루즈 비행 중', 'In Supercruise'))
    else:
        blockers: list[str] = []
        if landing_gear:
            blockers.append(pick('착륙장치 전개 중', 'landing gear deployed'))
        if cargo_scoop:
            blockers.append(pick('화물 스쿠프 전개 중', 'cargo scoop deployed'))
        if hardpoints:
            blockers.append(pick('무장 전개 중', 'hardpoints deployed'))
        if blockers:
            joined = ', '.join(blockers)
            parts.append(t('FSD 도약 불가 ({blockers})', 'FSD blocked ({blockers})', blockers=joined))
        else:
            parts.append(pick('FSD 도약 가능', 'FSD ready'))

    return ', '.join(parts) if parts else pick('항법 및 도약 상태 확인 불가', 'Navigation and FSD status unavailable')


class CompassWhisperGate:
    """Stateful KO/EN-agnostic direction filter that curbs vertical pitch-oscillation whisper spam."""

    def __init__(
        self,
        *,
        general_cooldown_s: float = WHISPER_GENERAL_COOLDOWN_S,
        vertical_repeat_cooldown_s: float = WHISPER_VERTICAL_REPEAT_COOLDOWN_S,
        vertical_flip_hysteresis_s: float = WHISPER_VERTICAL_FLIP_HYSTERESIS_S,
        vertical_jump_deg: float = WHISPER_VERTICAL_JUMP_DEG,
        aligned_suppress_deg: float = WHISPER_ALIGNED_SUPPRESS_DEG,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._general_cooldown_s = max(0.0, float(general_cooldown_s))
        self._vertical_repeat_cooldown_s = max(0.0, float(vertical_repeat_cooldown_s))
        self._vertical_flip_hysteresis_s = max(0.0, float(vertical_flip_hysteresis_s))
        self._vertical_jump_deg = max(0.0, float(vertical_jump_deg))
        self._aligned_suppress_deg = max(0.0, float(aligned_suppress_deg))
        self._clock = time.monotonic if clock is None else clock
        self._last_whisper_at: float | None = None
        self._last_bucket: str | None = None
        self._last_off_axis_deg: float | None = None

    def reset(self) -> None:
        self._last_whisper_at = None
        self._last_bucket = None
        self._last_off_axis_deg = None

    @staticmethod
    def _classify_bucket(
        *,
        azimuth_deg: float | None,
        elevation_deg: float | None,
        in_front: bool | None,
        label_text: str | None,
    ) -> tuple[str, bool]:
        cleaned = label_text.strip() if isinstance(label_text, str) else ''
        if cleaned:
            if _CLOCK_12_RE.search(cleaned):
                return ('vertical:12', True)
            if _CLOCK_6_RE.search(cleaned):
                return ('vertical:6', True)
        if (
            azimuth_deg is not None
            and elevation_deg is not None
            and abs(float(azimuth_deg)) <= 18.0
            and abs(float(elevation_deg)) >= 12.0
        ):
            return ('vertical:12' if float(elevation_deg) > 0.0 else 'vertical:6', True)
        if cleaned:
            return (f'general:{cleaned.casefold()}', False)
        az_bin = round(float(azimuth_deg) / 30.0) if azimuth_deg is not None else 0
        el_bin = round(float(elevation_deg) / 30.0) if elevation_deg is not None else 0
        front_tag = 'F' if (in_front is not False) else 'B'
        return (f'general:{front_tag}:{az_bin}:{el_bin}', False)

    def should_whisper(
        self,
        snapshot: Any = None,
        *,
        azimuth_deg: float | None = None,
        elevation_deg: float | None = None,
        off_axis_deg: float | None = None,
        in_front: bool | None = None,
        aligned: bool | None = None,
        label_text: str | None = None,
        now_mono: float | None = None,
    ) -> bool:
        """Return True when this compass whisper should be spoken, else False to suppress."""
        if snapshot is not None:
            if not getattr(snapshot, 'active', True):
                return False
            if azimuth_deg is None:
                azimuth_deg = getattr(snapshot, 'azimuth_deg', None)
            if elevation_deg is None:
                elevation_deg = getattr(snapshot, 'elevation_deg', None)
            if off_axis_deg is None:
                off_axis_deg = getattr(snapshot, 'off_axis_deg', None)
            if in_front is None:
                in_front = getattr(snapshot, 'in_front', None)
            if aligned is None:
                aligned = getattr(snapshot, 'aligned', None)

        if bool(aligned):
            return False
        off_val = float(off_axis_deg) if isinstance(off_axis_deg, (int, float)) else None
        if off_val is not None and off_val <= self._aligned_suppress_deg:
            return False

        now = self._clock() if now_mono is None else float(now_mono)
        bucket, is_vertical = self._classify_bucket(
            azimuth_deg=float(azimuth_deg) if isinstance(azimuth_deg, (int, float)) else None,
            elevation_deg=float(elevation_deg) if isinstance(elevation_deg, (int, float)) else None,
            in_front=bool(in_front) if in_front is not None else None,
            label_text=label_text,
        )

        if self._last_whisper_at is not None and now >= self._last_whisper_at:
            elapsed = now - self._last_whisper_at
            was_vertical = self._last_bucket in ('vertical:12', 'vertical:6')
            meaningful_jump = (
                off_val is not None
                and self._last_off_axis_deg is not None
                and abs(off_val - self._last_off_axis_deg) >= self._vertical_jump_deg
            )
            if is_vertical and bucket == self._last_bucket:
                if elapsed < self._vertical_repeat_cooldown_s:
                    return False
            elif is_vertical and was_vertical and bucket != self._last_bucket:
                if elapsed < self._vertical_flip_hysteresis_s and not meaningful_jump:
                    return False
            else:
                if elapsed < self._general_cooldown_s:
                    return False

        self._last_whisper_at = now
        self._last_bucket = bucket
        self._last_off_axis_deg = off_val
        return True


class FlightStateMonitor:
    """Stateful edge detector for live HUD Supercruise & docking-range alerts."""

    def __init__(self, *, cooldown_s: float = 8.0) -> None:
        self._cooldown_s = float(cooldown_s)
        self._safe_disengage_announced = False
        self._last_align_warning: str | None = None
        self._last_align_warning_at = 0.0
        self._station_drop_armed = False
        self._saw_normal_space_after_drop = False
        self._armed_station_name: str | None = None
        self._saw_outside_dock_range = False
        self._dock_range_announced_target: str | None = None
        self._last_target_name: str | None = None
        self._cargo_scoop = CargoScoopMonitor()
        # Supercruise ETA 7-second rule tracking (per target approach)
        self._sc_target_key: str | None = None
        self._leaving_supercruise = False
        self._sc_prev_dist_km: float | None = None
        self._sc_eta_prep_announced = False
        self._sc_eta_seven_announced = False
        self._sc_overspeed_warn_at: float | None = None
        self._sc_safe_zone_near_announced = False
        # Receding / overshoot tracking (per target approach). ``supercruise_receding`` is read by
        # on-demand HUD telemetry so it never reports a closing ETA while the target falls behind.
        self._sc_receding_streak = 0
        self._sc_receding_announced = False
        self.supercruise_receding = False
        # Fuel scooping & rapid supercruise fuel-drain (SCO) monitoring
        self._fuel_scooping_active = False
        self._fuel_scoop_prev_pct: float | None = None
        self._fuel_scoop_milestones_hit: set[int] = set()
        self._last_scoop_heat_caution_at = -1e9
        self._last_scoop_heat_danger_at = -1e9
        self._last_sco_heat_caution_at = -1e9
        self._last_sco_heat_danger_at = -1e9
        self._sc_prev_fuel_pct: float | None = None
        self._sc_prev_fuel_at: float | None = None
        self._sc_rapid_drain_hit: set[int] = set()
        # Normal-space obstacle-blocked (stuck against wall/structure) detector
        self._blocked_since: float | None = None
        self._blocked_dir: int = 0
        self._last_blocked_alert_at: float = -1e9
        # Normal-space maneuver & low-speed precision coaching
        self._maneuver_coaching = ManeuverCoachingMonitor()

    @staticmethod
    def _normalize_name(name: str | None) -> str | None:
        if not isinstance(name, str):
            return None
        cleaned = name.strip()
        return cleaned.casefold() if cleaned else None

    def _reset_supercruise_approach(self) -> None:
        self._sc_target_key = None
        self._sc_prev_dist_km = None
        self._sc_eta_prep_announced = False
        self._sc_eta_seven_announced = False
        self._sc_overspeed_warn_at = None
        self._sc_safe_zone_near_announced = False
        self._sc_receding_streak = 0
        self._sc_receding_announced = False
        self.supercruise_receding = False

    @staticmethod
    def _compass_off_axis_deg(compass_snap) -> float | None:
        """Verified angle between the nose and the destination from a live compass snapshot."""
        if compass_snap is None or not getattr(compass_snap, 'active', False):
            return None
        vec = getattr(compass_snap, 'vector', None)
        if not isinstance(vec, (list, tuple)) or len(vec) != 3:
            return None
        try:
            fwd = max(-1.0, min(1.0, float(vec[1])))
        except (TypeError, ValueError):
            return None
        return math.degrees(math.acos(fwd))

    @staticmethod
    def _spoken_distance(dist_raw) -> str:
        try:
            from native.hubs.scaleform import format_distance_value
            spoken = format_distance_value(dist_raw)
        except Exception:
            spoken = None
        return spoken or str(dist_raw or '').strip()

    def reset(self) -> None:
        self._safe_disengage_announced = False
        self._last_align_warning = None
        self._last_align_warning_at = 0.0
        self._station_drop_armed = False
        self._saw_normal_space_after_drop = False
        self._armed_station_name = None
        self._saw_outside_dock_range = False
        self._dock_range_announced_target = None
        self._last_target_name = None
        self._cargo_scoop.reset()
        self._reset_supercruise_approach()
        self._fuel_scooping_active = False
        self._fuel_scoop_prev_pct = None
        self._fuel_scoop_milestones_hit.clear()
        self._last_scoop_heat_caution_at = -1e9
        self._last_scoop_heat_danger_at = -1e9
        self._last_sco_heat_caution_at = -1e9
        self._last_sco_heat_danger_at = -1e9
        self._sc_prev_fuel_pct = None
        self._sc_prev_fuel_at = None
        self._sc_rapid_drain_hit.clear()
        self._blocked_since = None
        self._blocked_dir = 0
        self._last_blocked_alert_at = -1e9
        self._maneuver_coaching.reset()

    def on_flight_mode_event(self, event: str) -> None:
        """Stop approach coaching once a drop starts; the supercruise flag clears about a second later."""
        if event in ('SupercruiseDestinationDrop', 'SupercruiseExit'):
            self._leaving_supercruise = True
        elif event in ('SupercruiseEntry', 'FSDJump', 'LoadGame'):
            self._leaving_supercruise = False

    def on_station_drop(self, station_name: str | None = None) -> None:
        """Arm the 7.5 km docking-range alert right after exiting Supercruise at a station."""
        self._safe_disengage_announced = False
        self._station_drop_armed = True
        self._saw_normal_space_after_drop = False
        self._armed_station_name = self._normalize_name(station_name)
        self._saw_outside_dock_range = True
        self._dock_range_announced_target = None
        if isinstance(station_name, str) and station_name.strip():
            self._last_target_name = station_name.strip()

    def update(
        self,
        snapshot,
        *,
        supercruise: bool,
        docked: bool,
        destination_fallback: str | None = None,
        cargo_scoop: bool = False,
        compass_snap=None,
        generic_message: str | None = None,
        near_planet: bool = False,
        scooping_fuel: bool = False,
        fuel_ratio: float | None = None,
        supercruise_overcharge: bool = False,
        supercruise_assist: bool = False,
        proximity_active: bool = False,
        recent_impact: bool = False,
        suppress_destination_approach: bool = False,
        suppress_ship_flight_alerts: bool = False,
        suppress_scoop_heat_alerts: bool = False,
        now_mono: float | None = None,
    ) -> list[tuple[str, int, str]]:
        """Return list of ``(text, priority, key)`` alerts for new live HUD edges."""
        if docked or snapshot is None:
            if docked:
                self.reset()
            return []

        now = time.monotonic() if now_mono is None else float(now_mono)
        alerts: list[tuple[str, int, str]] = []
        target_name = getattr(snapshot, 'target_name', None) or destination_fallback
        norm_target = self._normalize_name(target_name)
        if norm_target and norm_target != self._normalize_name(self._last_target_name):
            self._last_target_name = target_name
            self._dock_range_announced_target = None

        if not supercruise:
            self._leaving_supercruise = False
        elif self._leaving_supercruise:
            return []

        if supercruise:
            self._cargo_scoop.forget_target()
            self._blocked_since = None
            self._blocked_dir = 0
            if self._station_drop_armed and self._saw_normal_space_after_drop:
                self._station_drop_armed = False
                self._saw_normal_space_after_drop = False
                self._armed_station_name = None
                self._saw_outside_dock_range = False
                self._dock_range_announced_target = None
            elif not self._station_drop_armed:
                self._saw_outside_dock_range = False
                self._dock_range_announced_target = None

            align_raw = (getattr(snapshot, 'cruise_alignment', None) or '').strip()
            align_up = align_raw.upper()
            generic_raw = (generic_message or '').strip()
            generic_up = generic_raw.upper()
            safe_from_align = 'SAFE DISENGAGE' in align_up
            safe_from_generic = (
                'SAFE DISENGAGE' in generic_up
                or ('DISENGAGE' in generic_up and ('PRESS' in generic_up or 'READY' in generic_up))
            )
            safe_disengage_now = safe_from_align or safe_from_generic
            if safe_disengage_now:
                if not self._safe_disengage_announced:
                    self._safe_disengage_announced = True
                    verbatim_safe = align_raw if safe_from_align else generic_raw
                    alerts.append((verbatim_safe, 80, 'flight:safe_disengage'))
            else:
                self._safe_disengage_announced = False

            warn_text = None
            if 'SLOW DOWN' in align_up or 'TOO FAST' in align_up or 'IMPACT' in align_up:
                warn_text = align_raw
            if warn_text is not None:
                if warn_text != self._last_align_warning or (now - self._last_align_warning_at) >= self._cooldown_s:
                    self._last_align_warning = warn_text
                    self._last_align_warning_at = now
                    alerts.append((warn_text, 80, 'flight:cruise_warning'))
            elif not align_up:
                self._last_align_warning = None

            # Supercruise 7-second rule (physical ETA = distance / speed, closing-only).
            dist_raw = getattr(snapshot, 'cruise_distance', None) or getattr(snapshot, 'target_distance', None)
            speed_raw = getattr(snapshot, 'speed_text', None)
            dist_km = parse_distance_km(dist_raw)
            speed_kms = parse_speed_kms(speed_raw)
            sc_key = norm_target or '__sc_target__'
            if sc_key != self._sc_target_key:
                self._reset_supercruise_approach()
                self._sc_target_key = sc_key
            if suppress_destination_approach:
                self._reset_supercruise_approach()
            elif dist_km is not None and speed_kms is not None and dist_km > 0.0 and speed_kms > 0.0:
                prev_dist = self._sc_prev_dist_km
                closing = prev_dist is not None and dist_km < prev_dist
                receding = (
                    prev_dist is not None
                    and dist_km > prev_dist * 1.01
                    and (dist_km - prev_dist) > 0.5
                )
                self._sc_prev_dist_km = dist_km
                eta_s = dist_km / speed_kms
                thr = getattr(snapshot, 'throttle_desired', None)
                if closing:
                    self._sc_receding_streak = 0
                    self._sc_receding_announced = False
                    self.supercruise_receding = False
                elif receding:
                    self._sc_receding_streak += 1
                    if self._sc_receding_streak >= 2:
                        self.supercruise_receding = True
                        if not self._sc_receding_announced and not supercruise_assist:
                            self._sc_receding_announced = True
                            behind = (
                                compass_snap is not None
                                and getattr(compass_snap, 'active', False)
                                and getattr(compass_snap, 'in_front', None) is False
                            )
                            spoken_dist = self._spoken_distance(dist_raw)
                            alerts.append((
                                t('목적지 지나침, 멀어지는 중, {dist}', 'Passed destination, receding, {dist}',
                                  dist=spoken_dist)
                                if behind
                                else t('목적지에서 멀어지는 중, {dist}', 'Receding from destination, {dist}',
                                       dist=spoken_dist),
                                75, 'flight:sc_receding',
                            ))
                if closing and not safe_disengage_now:
                    if dist_km <= SAFE_DISENGAGE_MAX_DIST_KM and speed_kms <= SAFE_DISENGAGE_MAX_SPEED_KMS:
                        if not near_planet and not self._sc_safe_zone_near_announced and not warn_text:
                            self._sc_safe_zone_near_announced = True
                            # Non-visual fact: inside drop range, but the game has not reported
                            # SAFE DISENGAGE yet (that verbatim HUD text is announced separately).
                            near_text = pick(
                                '이탈 범위 진입, 안전 이탈 아직 불가',
                                'Within drop range, safe disengage not ready yet',
                            )
                            off_axis = self._compass_off_axis_deg(compass_snap)
                            if off_axis is not None and off_axis >= 3.0:
                                near_text += t(', 정면에서 {deg}도 벗어남', ', {deg} degrees off-axis',
                                               deg=round(off_axis))
                            alerts.append((near_text, 70, 'flight:sc_safe_zone_near'))
                    elif dist_km > SAFE_DISENGAGE_MAX_DIST_KM and not supercruise_assist:
                        self._sc_safe_zone_near_announced = False
                        if 8.5 < eta_s <= 11.5 and not self._sc_eta_prep_announced and not self._sc_eta_seven_announced:
                            self._sc_eta_prep_announced = True
                            alerts.append((
                                pick(
                                    '도달 약 10초, 7초에서 감속 준비',
                                    'ETA about 10 seconds, prepare to throttle down at 7 seconds',
                                ),
                                65, 'flight:eta_prep',
                            ))
                        elif 5.2 < eta_s <= 8.0 and not self._sc_eta_seven_announced:
                            self._sc_eta_seven_announced = True
                            if isinstance(thr, (int, float)) and 0.0 < thr <= 0.78:
                                msg_7 = pick('도달 7초, 현재 감속 유지', 'ETA 7 seconds, maintain current throttle')
                            else:
                                msg_7 = pick('도달 7초, 지금 스로틀을 75%로 줄이세요', 'ETA 7 seconds, set throttle to 75% now')
                            alerts.append((msg_7, 80, 'flight:eta_seven'))
                        elif eta_s <= 5.2 and speed_kms > SAFE_DISENGAGE_MAX_SPEED_KMS:
                            self._sc_eta_seven_announced = True
                            if warn_text is None and (
                                self._sc_overspeed_warn_at is None
                                or (now - self._sc_overspeed_warn_at) >= self._cooldown_s
                            ):
                                self._sc_overspeed_warn_at = now
                                alerts.append((
                                    pick('접근 과속 주의, 스로틀을 더 줄이세요', 'Approaching too fast, reduce throttle further'),
                                    80, 'flight:eta_overspeed',
                                ))
                        elif eta_s > 16.0:
                            # Re-arm if the pilot looped around or backed far off.
                            self._sc_eta_prep_announced = False
                            self._sc_eta_seven_announced = False
            elif dist_km is None:
                self._sc_prev_dist_km = None

            # Fuel scooping milestones (50/75/90/100%) and scooping heat safety coaching
            if scooping_fuel:
                if not suppress_scoop_heat_alerts:
                    heat_pct = parse_percent_value(getattr(snapshot, 'heat_text', None))
                    if heat_pct is not None:
                        if heat_pct >= SCOOP_HEAT_DANGER_PCT and (now - self._last_scoop_heat_danger_at) >= 7.0:
                            self._last_scoop_heat_danger_at = now
                            self._last_scoop_heat_caution_at = now
                            alerts.append((
                                pick('열 위험, 즉시 항성에서 벗어나세요', 'Heat danger, pull away from the star immediately'),
                                90, 'flight:scoop_heat_danger',
                            ))
                        elif heat_pct >= SCOOP_HEAT_CAUTION_PCT and (now - self._last_scoop_heat_caution_at) >= 10.0:
                            self._last_scoop_heat_caution_at = now
                            alerts.append((
                                pick('연료 채취 중 열 상승, 항성에서 조금 멀어지세요', 'Heat rising while scooping, edge away from the star'),
                                75, 'flight:scoop_heat_caution',
                            ))
                if isinstance(fuel_ratio, (int, float)):
                    cur_pct = max(0.0, min(100.0, float(fuel_ratio) * 100.0))
                    if cur_pct > 30.0:
                        self._sc_rapid_drain_hit.clear()
                    if not self._fuel_scooping_active:
                        self._fuel_scooping_active = True
                        self._fuel_scoop_milestones_hit.clear()
                        for ms in FUEL_SCOOP_MILESTONES_PCT:
                            if (ms < 100 and cur_pct >= ms) or (ms == 100 and cur_pct >= 99.5):
                                self._fuel_scoop_milestones_hit.add(ms)
                        self._fuel_scoop_prev_pct = cur_pct
                    elif self._fuel_scoop_prev_pct is not None and cur_pct > self._fuel_scoop_prev_pct:
                        for ms in reversed(FUEL_SCOOP_MILESTONES_PCT):
                            threshold = 99.5 if ms == 100 else float(ms)
                            if ms not in self._fuel_scoop_milestones_hit and self._fuel_scoop_prev_pct < threshold <= cur_pct:
                                for passed in FUEL_SCOOP_MILESTONES_PCT:
                                    if passed <= ms:
                                        self._fuel_scoop_milestones_hit.add(passed)
                                if ms == 100:
                                    alerts.append((
                                        pick('연료 보충 완료, 항성에서 벗어나세요', 'Fuel tank full, move away from the star'),
                                        70, 'flight:fuel_scoop_100',
                                    ))
                                else:
                                    alerts.append((
                                        t('연료 {ms}%', 'Fuel {ms}%', ms=ms),
                                        50, f'flight:fuel_scoop_{ms}',
                                    ))
                                break
                        self._fuel_scoop_prev_pct = cur_pct
                    else:
                        self._fuel_scoop_prev_pct = cur_pct
                self._sc_prev_fuel_pct = None
                self._sc_prev_fuel_at = None
            else:
                self._fuel_scooping_active = False
                self._fuel_scoop_prev_pct = None
                self._fuel_scoop_milestones_hit.clear()
                # Direct SCO heat coaching when Flags2 bit 20 (SupercruiseOvercharge) is active
                if supercruise_overcharge:
                    heat_pct = parse_percent_value(getattr(snapshot, 'heat_text', None))
                    if heat_pct is not None:
                        if heat_pct >= SCO_HEAT_DANGER_PCT and (now - self._last_sco_heat_danger_at) >= 6.0:
                            self._last_sco_heat_danger_at = now
                            self._last_sco_heat_caution_at = now
                            alerts.append((
                                pick(
                                    '과충전 과열 위험, 즉시 과충전을 해제하세요',
                                    'Overcharge overheating danger, disengage overcharge immediately',
                                ),
                                95, 'flight:sco_heat_danger',
                            ))
                        elif heat_pct >= SCO_HEAT_CAUTION_PCT and (now - self._last_sco_heat_caution_at) >= 8.0:
                            self._last_sco_heat_caution_at = now
                            alerts.append((
                                pick(
                                    '과충전 열 상승, 과충전 해제를 준비하세요',
                                    'Overcharge heat rising, prepare to disengage overcharge',
                                ),
                                80, 'flight:sco_heat_caution',
                            ))
                # Rapid fuel drain warning during Supercruise (e.g. SCO boost burn)
                if isinstance(fuel_ratio, (int, float)):
                    cur_pct = max(0.0, min(100.0, float(fuel_ratio) * 100.0))
                    if cur_pct > 30.0:
                        self._sc_rapid_drain_hit.clear()
                    if self._sc_prev_fuel_pct is not None and self._sc_prev_fuel_at is not None:
                        dt = now - self._sc_prev_fuel_at
                        drop = self._sc_prev_fuel_pct - cur_pct
                        rapid_burn = dt >= 0.1 and (drop / dt) >= 1.5
                        if rapid_burn or (supercruise_overcharge and drop > 0.0):
                            for th in SC_FUEL_DRAIN_THRESHOLDS_PCT:
                                if th not in self._sc_rapid_drain_hit and cur_pct <= th:
                                    self._sc_rapid_drain_hit.add(th)
                                    if supercruise_overcharge:
                                        msg = t(
                                            '과충전 연료 부족 주의, 잔여 연료 {pct}%',
                                            'Overcharge low fuel warning, {pct}% fuel remaining',
                                            pct=round(cur_pct),
                                        )
                                    else:
                                        msg = t(
                                            '슈퍼크루즈 연료 급감 주의, 잔여 연료 {pct}%',
                                            'Rapid Supercruise fuel drain, {pct}% fuel remaining',
                                            pct=round(cur_pct),
                                        )
                                    alerts.append((msg, 85, f'flight:sc_rapid_fuel_{th}'))
                                    break
                    self._sc_prev_fuel_pct = cur_pct
                    self._sc_prev_fuel_at = now
            return alerts

        self._reset_supercruise_approach()
        self._fuel_scooping_active = False
        self._fuel_scoop_prev_pct = None
        self._fuel_scoop_milestones_hit.clear()
        self._sc_prev_fuel_pct = None
        self._sc_prev_fuel_at = None

        # Normal space: Cargo Scoop approach speed / HUD warning / distance / out-of-cone callouts
        self._safe_disengage_announced = False

        if suppress_ship_flight_alerts:
            self._blocked_since = None
            self._blocked_dir = 0
            self._station_drop_armed = False
            self._saw_normal_space_after_drop = False
            self._armed_station_name = None
            self._saw_outside_dock_range = False
            self._dock_range_announced_target = None
            if cargo_scoop and getattr(compass_snap, 'source', None) == 'cargo_scoop':
                alerts += self._cargo_scoop.update(snapshot, compass_snap, now)
            elif not cargo_scoop:
                self._cargo_scoop.forget_target()
            return alerts

        # Normal space: detect ship physically blocked against an obstacle (PROX/Impact + throttle + speed ~ 0)
        thr_val = getattr(snapshot, 'throttle_desired', None)
        norm_speed_ms = parse_normal_space_speed_ms(getattr(snapshot, 'speed_text', None))
        if (
            (proximity_active or recent_impact)
            and isinstance(thr_val, (int, float))
            and abs(float(thr_val)) >= 0.15
            and norm_speed_ms is not None
            and norm_speed_ms <= 2.0
        ):
            cur_dir = 1 if float(thr_val) > 0.0 else -1
            if self._blocked_since is None or self._blocked_dir != cur_dir:
                self._blocked_since = now
                self._blocked_dir = cur_dir
            elif (now - self._blocked_since) >= 2.0 and (now - self._last_blocked_alert_at) >= 12.0:
                self._last_blocked_alert_at = now
                if cur_dir > 0:
                    blocked_msg = pick(
                        '전방 장애물에 막혀 전진할 수 없습니다. 후진하거나 스러스터로 빠져나오세요',
                        'Blocked ahead, reverse or use thrusters',
                    )
                else:
                    blocked_msg = pick(
                        '후방 장애물에 막혀 후진할 수 없습니다. 전진하거나 스러스터로 빠져나오세요',
                        'Blocked behind, thrust forward or use thrusters',
                    )
                alerts.append((blocked_msg, 75, 'flight:blocked_obstacle'))
        else:
            self._blocked_since = None
            self._blocked_dir = 0
        if cargo_scoop and getattr(compass_snap, 'source', None) == 'cargo_scoop':
            alerts += self._cargo_scoop.update(snapshot, compass_snap, now)
        elif not cargo_scoop:
            self._cargo_scoop.forget_target()

        # Normal space: detect crossing into <= 7.5 km docking request distance
        if not self._station_drop_armed:
            return alerts
        self._saw_normal_space_after_drop = True
        if self._armed_station_name and norm_target and norm_target != self._armed_station_name:
            return alerts
        dist_km = parse_normal_space_distance_km(getattr(snapshot, 'target_distance', None))
        if dist_km is None:
            return alerts
        if dist_km > DOCKING_RANGE_KM:
            self._saw_outside_dock_range = True
            self._dock_range_announced_target = None
        elif self._saw_outside_dock_range and dist_km <= DOCKING_RANGE_KM:
            key_target = norm_target or '__target__'
            if self._dock_range_announced_target != key_target:
                self._dock_range_announced_target = key_target
                self._saw_outside_dock_range = False
                if target_name:
                    msg = t(
                        '{target}, 도킹 요청 가능 거리 7.5킬로미터 이내 진입',
                        '{target}, within 7.5 km docking request range',
                        target=target_name,
                    )
                else:
                    msg = pick(
                        '도킹 요청 가능 거리 7.5킬로미터 이내 진입',
                        'Within 7.5 km docking request range',
                    )
                alerts.append((msg, 50, 'flight:docking_range'))
        return alerts

    def evaluate_maneuver_coaching(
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
        now = time.monotonic() if now_mono is None else float(now_mono)
        return self._maneuver_coaching.evaluate(
            compass_snap,
            speed_ms=speed_ms,
            throttle_ratio=throttle_ratio,
            prox_active=prox_active,
            waypoint_active=waypoint_active,
            supercruise=supercruise,
            docked=docked,
            glide_mode=glide_mode,
            verbosity=verbosity,
            now_mono=now,
            bindings=bindings,
            suppress_roll_pitch=suppress_roll_pitch,
        )
