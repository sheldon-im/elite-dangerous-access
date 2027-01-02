"""Pure sighted-instrument planetary flight & surface landing monitor.

Translates live OrbitalHudApp + Status + HUD + Compass readings into concise,
debounced cockpit-instrument cues without injecting any flight controls:
- Surface gravity briefing (with >= 1.5G high-G warning)
- Normal-space 2km mass-lock climb milestones
- Orbital Cruise climb-out guard (< 35km DRP warning, 30km DRP, 100km safe band)
- Target behind-planet occlusion vs front glide corridor (60..180km, -30..-40 deg)
- Too-steep (<= -52 deg) and glide too-shallow (>= -7 deg) pitch guards
- Glide altitude milestones (20/10/5km) & completion docking reminder
- Low-altitude GPWS collision & descending radar altitude callouts
- Manual surface landingGuide: speaks game ``landing_feedback`` verbatim when
  present, falling back to KO/EN state descriptions + flat-terrain chime trigger
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
import time
from typing import Any

from native.core.location_types import is_planetary_body_target_type, is_surface_settlement_or_port

from .combat_arbiter import format_bound_action
from .flight_monitor import parse_distance_km, parse_speed_kms
from .i18n import pick, t
from .planetary_body_physics import evaluate_planetary_body_physics, format_horizon_coaching_cue
from .planetary_geometry import (
    DIVE_PREP_RESET_SHIP_DEG,
    DIVE_PREP_RESET_SURFACE_DEG,
    DIVE_PREP_SHIP_MIN_DEG,
    DIVE_PREP_SURFACE_MIN_DEG,
    DIVE_SLOPE_ENTER_MAX_DEG,
    DIVE_SLOPE_ENTER_MIN_DEG,
    DIVE_SLOPE_HOLD_MAX_DEG,
    DIVE_SLOPE_HOLD_MIN_DEG,
    DIVE_SURFACE_ENTER_MIN_DEG,
    DIVE_SURFACE_HOLD_MIN_DEG,
    OC_BAND_FALLBACK_MAX_ALT_M,
    OC_MIN_DIVE_ALT_M,
    compute_glide_slope_deg,
    compute_planetary_approach_geometry,
    is_in_orbital_cruise_band,
)

_SPEED_MS_RE = re.compile(r'^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:m/s)?\s*$', re.IGNORECASE)

INFO = 40
FOCUS = 55
WARNING = 70
CRITICAL = 80

CLIMB_MILESTONES_M = (500.0, 1000.0, 1500.0)
OC_APPROACH_MILESTONES_KM = (400.0, 300.0, 200.0, 150.0, 100.0)
GLIDE_MILESTONES_M = (20000.0, 10000.0, 5000.0)
GPWS_LANDING_THRESHOLDS_M = (200.0, 100.0, 50.0, 30.0, 20.0, 10.0, 5.0, 2.0)
GPWS_CRUISE_THRESHOLDS_M = (500.0, 200.0, 100.0, 50.0)

DIVE_WINDOW_PRIORITY = 100
OC_HOLD_LEVEL_MAX_ALT_M = OC_BAND_FALLBACK_MAX_ALT_M
DRP_OVERSPEED_MIN_ALT_M = 25_000.0
DRP_OVERSPEED_MAX_ALT_M = 45_000.0
DRP_OVERSPEED_LOW_ALT_KMS = 3.2
DRP_OVERSPEED_HIGH_ALT_KMS = 5.5
LOCK_RATIO_NEAR_THRESHOLD = 0.75
LOCK_RATIO_AXIS_THRESHOLD = 0.80
LOCK_RATIO_AXIS_LOW = 0.65
LOCK_RATIO_HYSTERESIS_RESET = 0.55
GLIDE_SAFE_PITCH_BAND: tuple[float, float] = (-46.0, -12.0)
OC_FREE_DESCENT_ALT_M = (200_000.0, 150_000.0, 100_000.0, 60_000.0)
FREE_DESCENT_PITCH_BAND: tuple[float, float] = (-45.0, -25.0)
FREE_DESCENT_TARGET_PITCH_DEG = -35.0
DIVE_COMMITTED_PITCH_MAX_DEG = -12.0
DIVE_OVERHEAD_SUPPRESS_PITCH_DEG = -18.0
DIVE_TARGET_MAX_DEG = 44


def _norm_target_name(raw: Any) -> str:
    if not isinstance(raw, str) or '\0' in raw:
        return ''
    return ' '.join(raw.split()).strip().casefold()


def is_body_self_target(
    *,
    body_name: str | None = None,
    destination_name: str | None = None,
    hud_target_name: str | None = None,
    nav_target: Any | None = None,
    approach_body_id: int | None = None,
    dest_body_id: int | None = None,
) -> bool:
    """Return True when the active navigation target is the planetary body itself (not a surface POI)."""
    t_code = getattr(nav_target, 'target_type_code', None) if nav_target is not None else None
    t_name_str = str(getattr(nav_target, 'target_type_name', '') or '').strip().casefold() if nav_target is not None else ''
    if (
        (isinstance(t_code, int) and not isinstance(t_code, bool) and is_surface_settlement_or_port(t_code))
        or t_name_str in ('surface_port', 'surface_settlement', 'surface_or_signal')
    ):
        return False

    norm_body = _norm_target_name(body_name)
    raw_target = hud_target_name if _norm_target_name(hud_target_name) else destination_name
    if not _norm_target_name(raw_target) and nav_target is not None:
        raw_target = getattr(nav_target, 'target_name', None)
    norm_target = _norm_target_name(raw_target)
    if norm_body and norm_target:
        return norm_target == norm_body
    if not norm_target:
        is_body_type = bool(
            (isinstance(t_code, int) and not isinstance(t_code, bool) and is_planetary_body_target_type(t_code))
            or t_name_str in ('planet', 'planet_non_landable')
        )
        if is_body_type and (
            approach_body_id is None
            or dest_body_id is None
            or approach_body_id == dest_body_id
        ):
            return True
    return False


@dataclass(frozen=True)
class PlanetaryCueResult:
    alerts: tuple[tuple[str, int, str], ...] = ()
    terrain_ready_chime: bool = False
    hold_level: bool = False
    target_pitch_deg: float = 0.0
    pitch_band: tuple[float, float] | None = None
    horizon_distance_m: float | None = None
    arrival_angle_deg: float | None = None
    horizon_cue: str | None = None


def drp_overspeed_limit_kms(altitude_m: float) -> float:
    """Return the continuous linear Orbital Cruise DRP overspeed cap (km/s) at ``altitude_m``."""
    alt_m = float(altitude_m)
    if not math.isfinite(alt_m):
        return DRP_OVERSPEED_HIGH_ALT_KMS
    span_m = DRP_OVERSPEED_MAX_ALT_M - DRP_OVERSPEED_MIN_ALT_M
    if span_m <= 0.0:
        return DRP_OVERSPEED_HIGH_ALT_KMS
    frac = max(0.0, min(1.0, (alt_m - DRP_OVERSPEED_MIN_ALT_M) / span_m))
    return DRP_OVERSPEED_LOW_ALT_KMS + frac * (DRP_OVERSPEED_HIGH_ALT_KMS - DRP_OVERSPEED_LOW_ALT_KMS)


def parse_normal_speed_ms(speed_text: str | None) -> float | None:
    """Parse normal-space speed in m/s (e.g. '216', '2,342', '120 m/s'); ignores 'c'/'km/s'."""
    if not isinstance(speed_text, str):
        return None
    low = speed_text.strip().lower()
    if not low or 'c' in low or 'km/s' in low or 'mm/s' in low:
        return None
    m = _SPEED_MS_RE.match(low)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(',', ''))
        return val if math.isfinite(val) and val >= 0.0 else None
    except ValueError:
        return None


def _fmt_dist(dist_km: float | None) -> str | None:
    if dist_km is None or not math.isfinite(dist_km) or dist_km < 0.0:
        return None
    if dist_km >= 1000.0:
        return t('{val:.2f}메가미터', '{val:.2f} megameters', val=dist_km / 1000.0)
    if dist_km >= 10.0:
        return t('{val}킬로미터', '{val} kilometers', val=int(round(dist_km)))
    if dist_km >= 1.0:
        return t('{val:.1f}킬로미터', '{val:.1f} kilometers', val=dist_km)
    return t('{val}미터', '{val} meters', val=int(round(dist_km * 1000.0)))


_fmt_dist_korean = _fmt_dist


class PlanetaryFlightMonitor:
    """Stateful edge detector for planetary orbital approach, glide, and surface landing cues."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._gravity_announced_body: str | None = None
        self._reset_flight_state()

    def _reset_flight_state(self) -> None:
        self._seeded = False
        self._prev_alt_m: float | None = None
        self._alt_ref_m: float | None = None
        self._alt_ref_mono: float | None = None
        self._observed_descent_mps: float | None = None
        self._prev_target_dist_km: float | None = None
        self._prev_mass_locked: bool | None = None
        self._prev_supercruise: bool | None = None
        self._prev_glide: bool | None = None
        self._climb_milestones_hit: set[float] = set()
        self._oc_dist_milestones_hit: set[float] = set()
        self._oc_alt_milestones_hit: set[float] = set()
        self._drp_climb_announced = False
        self._oc_100k_announced = False
        self._free_descent_announced = False
        self._in_dive_corridor = False
        self._descent_committed = False
        self._committed_dive_pitch_deg: float | None = None
        self._dive_prep_announced = False
        self._last_dive_announce_at = -999.0
        self._last_overhead_warn_at = -999.0
        self._last_drp_overspeed_at = -999.0
        self._glide_milestones_hit: set[float] = set()

        self._last_low_oc_warn_at = -999.0
        self._last_occluded_warn_at = -999.0
        self._last_steep_warn_at = -999.0
        self._last_shallow_warn_at = -999.0
        self._last_pullup_warn_at = -999.0
        self._last_rod_warn_at = -999.0
        self._last_gpws_at = -999.0
        self._last_gpws_threshold: float | None = None

        self._prev_lg_shown = False
        self._prev_lg_state: int | None = None
        self._prev_lg_feedback: str | None = None
        self._prev_suitable = False
        self._last_lg_announce_at = -999.0
        self._last_terrain_chime_at = -999.0
        self._last_lock_cue_at = -999.0
        self._last_lock_cue_kind: str | None = None
        self._last_gear_warn_at = -999.0
        self._gear_warn_armed = True
        self._last_residual_throttle_warn_at = -999.0
        self._last_level_hint_at = -999.0

    @staticmethod
    def _clean_landing_feedback(raw: Any) -> str:
        if not isinstance(raw, str) or '\0' in raw:
            return ''
        cleaned = ' '.join(raw.split()).strip()
        if not cleaned or cleaned.startswith('$') or cleaned.startswith('&'):
            return ''
        return cleaned

    @staticmethod
    def _format_down_thrust_cue(bindings: Mapping[str, Any] | None) -> str:
        if bindings is None:
            return pick(
                '착륙 가능 지형, 수평 정렬 완료, F 키로 천천히 하강하세요',
                'Suitable terrain, ship aligned, hold F to descend slowly',
            )
        down_key = format_bound_action(bindings, 'DownThrustButton')
        if down_key:
            return t(
                '착륙 가능 지형, 수평 정렬 완료, {key} 키로 천천히 하강하세요',
                'Suitable terrain, ship aligned, hold {key} to descend slowly',
                key=down_key,
            )
        return pick(
            '착륙 가능 지형, 수평 정렬 완료, 하강 스러스터로 천천히 하강하세요',
            'Suitable terrain, ship aligned, use downward thrusters to descend slowly',
        )

    @staticmethod
    def _format_free_glide_complete(alt_m: float | None, bindings: Mapping[str, Any] | None) -> str:
        alt_txt = _fmt_dist(alt_m / 1000.0) if alt_m is not None else None
        stop_key = format_bound_action(bindings, 'SetSpeedZero') if bindings is not None else 'X'
        gear_key = format_bound_action(bindings, 'LandingGearToggle') if bindings is not None else None
        if alt_txt:
            if stop_key and gear_key:
                return t(
                    '글라이드 완료, 고도 {alt}, {stop} 키로 감속하고 수평을 맞춘 뒤 {gear} 키로 착륙 장치를 전개해 착륙 지형을 찾으세요',
                    'Glide complete, altitude {alt}, press {stop} to slow down, level out, and press {gear} to deploy landing gear to find suitable terrain',
                    alt=alt_txt, stop=stop_key, gear=gear_key,
                )
            if stop_key:
                return t(
                    '글라이드 완료, 고도 {alt}, {stop} 키로 감속하고 수평을 맞춘 뒤 착륙 장치를 전개해 착륙 지형을 찾으세요',
                    'Glide complete, altitude {alt}, press {stop} to slow down, level out, and deploy landing gear to find suitable terrain',
                    alt=alt_txt, stop=stop_key,
                )
            return t(
                '글라이드 완료, 고도 {alt}, 감속하고 수평을 맞춘 뒤 착륙 장치를 전개해 착륙 지형을 찾으세요',
                'Glide complete, altitude {alt}, slow down, level out, and deploy landing gear to find suitable terrain',
                alt=alt_txt,
            )
        if stop_key and gear_key:
            return t(
                '글라이드 완료, {stop} 키로 감속하고 수평을 맞춘 뒤 {gear} 키로 착륙 장치를 전개해 착륙 지형을 찾으세요',
                'Glide complete, press {stop} to slow down, level out, and press {gear} to deploy landing gear to find suitable terrain',
                stop=stop_key, gear=gear_key,
            )
        if stop_key:
            return t(
                '글라이드 완료, {stop} 키로 감속하고 수평을 맞춘 뒤 착륙 장치를 전개해 착륙 지형을 찾으세요',
                'Glide complete, press {stop} to slow down, level out, and deploy landing gear to find suitable terrain',
                stop=stop_key,
            )
        return pick(
            '글라이드 완료, 감속하고 수평을 맞춘 뒤 착륙 장치를 전개해 착륙 지형을 찾으세요',
            'Glide complete, slow down, level out, and deploy landing gear to find suitable terrain',
        )

    def update(
        self,
        orbital_snap: Any | None,
        *,
        body_name: str | None = None,
        destination_name: str | None = None,
        altitude_m: float | None = None,
        altitude_from_mean_radius: bool = False,
        planet_radius_m: float | None = None,
        mass_locked: bool | None = None,
        supercruise: bool = False,
        glide_mode: bool = False,
        docked: bool = False,
        landed: bool = False,
        landing_gear: bool = False,
        hud_snap: Any | None = None,
        compass_snap: Any | None = None,
        verbosity: str = 'normal',
        now_mono: float | None = None,
        bindings: Mapping[str, Any] | None = None,
        body_physics: Any | None = None,
        nav_target: Any | None = None,
    ) -> PlanetaryCueResult:
        if docked or landed:
            self.reset()
            return PlanetaryCueResult()
        orbital_active = bool(orbital_snap is not None and getattr(orbital_snap, 'active', False))
        orbital_full = bool(orbital_active and not getattr(orbital_snap, 'fast_attitude', False))
        alt_m = (
            float(altitude_m)
            if isinstance(altitude_m, (int, float)) and not isinstance(altitude_m, bool) and math.isfinite(altitude_m)
            else None
        )
        if not orbital_active and alt_m is None:
            # Keep _gravity_announced_body across transient HUD dropouts so we never
            # spam gravity briefings; full resets happen on Docked/Landed/LeaveBody/Jump.
            self._reset_flight_state()
            return PlanetaryCueResult()

        now = time.monotonic() if now_mono is None else float(now_mono)
        alerts: list[tuple[str, int, str]] = []
        terrain_chime = False

        if orbital_active:
            raw_pitch = getattr(orbital_snap, 'pitch_deg', None)
            pitch_deg = (
                float(raw_pitch)
                if isinstance(raw_pitch, (int, float)) and not isinstance(raw_pitch, bool) and math.isfinite(raw_pitch)
                else None
            )
            raw_roll = getattr(orbital_snap, 'roll_deg', None)
            roll_deg = (
                float(raw_roll)
                if isinstance(raw_roll, (int, float)) and not isinstance(raw_roll, bool) and math.isfinite(raw_roll)
                else None
            )
            raw_g = getattr(orbital_snap, 'gravity_g', None)
            gravity_g = (
                float(raw_g)
                if isinstance(raw_g, (int, float)) and not isinstance(raw_g, bool) and math.isfinite(raw_g) and raw_g >= 0.0
                else None
            )
            if orbital_full:
                lg_shown = bool(getattr(orbital_snap, 'landing_guide_shown', False))
                lg_state = int(getattr(orbital_snap, 'landing_guide_state', 0) or 0)
                suitable = bool(getattr(orbital_snap, 'suitable_terrain', False))
                lg_locked = bool(getattr(orbital_snap, 'landing_locked', False))
                raw_plr = getattr(orbital_snap, 'pitch_lock_ratio', None)
                raw_rlr = getattr(orbital_snap, 'roll_lock_ratio', None)
                pitch_lock_ratio = (
                    max(0.0, min(1.0, float(raw_plr)))
                    if isinstance(raw_plr, (int, float)) and not isinstance(raw_plr, bool) and math.isfinite(raw_plr)
                    else None
                )
                roll_lock_ratio = (
                    max(0.0, min(1.0, float(raw_rlr)))
                    if isinstance(raw_rlr, (int, float)) and not isinstance(raw_rlr, bool) and math.isfinite(raw_rlr)
                    else None
                )
                lg_feedback = self._clean_landing_feedback(getattr(orbital_snap, 'landing_feedback', None))
            else:
                lg_shown = False
                lg_state = 0
                suitable = False
                lg_locked = False
                pitch_lock_ratio = None
                roll_lock_ratio = None
                lg_feedback = ''
        else:
            pitch_deg = None
            roll_deg = None
            gravity_g = None
            lg_shown = False
            lg_state = 0
            suitable = False
            lg_locked = False
            pitch_lock_ratio = None
            roll_lock_ratio = None
            lg_feedback = ''

        is_inverted = roll_deg is not None and abs(roll_deg) > 90.0
        roll_upright_side = (
            (pick('왼쪽으로', 'left') if roll_deg > 0.0 else pick('오른쪽으로', 'right'))
            if is_inverted
            else ''
        )

        raw_dist = None
        speed_ms = None
        throttle_desired = None
        if hud_snap is not None:
            raw_dist = getattr(hud_snap, 'cruise_distance', None) or getattr(hud_snap, 'target_distance', None)
            speed_ms = parse_normal_speed_ms(getattr(hud_snap, 'speed_text', None))
            raw_thr = getattr(hud_snap, 'throttle_desired', None)
            if isinstance(raw_thr, (int, float)) and not isinstance(raw_thr, bool) and math.isfinite(raw_thr):
                throttle_desired = float(raw_thr)
        target_dist_km = parse_distance_km(raw_dist) if raw_dist else None
        raw_bp_name = getattr(body_physics, 'name', None) if body_physics is not None else None
        clean_body = (
            body_name.strip()
            if isinstance(body_name, str) and body_name.strip()
            else (raw_bp_name.strip() if isinstance(raw_bp_name, str) and '\0' not in raw_bp_name and raw_bp_name.strip() else None)
        )
        body_key = clean_body or '__planet__'

        raw_target_name = None
        if hud_snap is not None:
            raw_target_name = getattr(hud_snap, 'cruise_name', None) or getattr(hud_snap, 'target_name', None)
        if not _norm_target_name(raw_target_name):
            raw_target_name = destination_name
        if not _norm_target_name(raw_target_name) and nav_target is not None:
            raw_target_name = getattr(nav_target, 'target_name', None)
        norm_body = _norm_target_name(clean_body)
        norm_target = _norm_target_name(raw_target_name)
        target_is_body = bool(norm_body and norm_target and norm_target == norm_body)
        target_is_other_poi = bool(norm_target and not target_is_body)

        phys = evaluate_planetary_body_physics(
            body_physics=body_physics, nav_target=nav_target, altitude_m=alt_m, planet_radius_m=planet_radius_m,
            target_dist_m=(target_dist_km * 1000.0 if (not target_is_body and target_dist_km is not None) else None),
            supercruise=supercruise, target_is_body=target_is_body,
        )
        alt_m = alt_m if alt_m is not None else phys.height_m
        planet_radius_m = phys.radius_m if phys.radius_m is not None else planet_radius_m
        if not target_is_body and target_dist_km is None and phys.distance_m is not None:
            target_dist_km = phys.distance_m / 1000.0
        horizon_cue = format_horizon_coaching_cue(phys)

        has_surface_target = bool(not target_is_body and target_dist_km is not None)
        is_free_surface_target = bool(target_is_body or (target_dist_km is None and not target_is_other_poi))
        surface_dist_km = target_dist_km if has_surface_target else None

        compass_in_front = None
        compass_el = None
        if compass_snap is not None and getattr(compass_snap, 'active', False):
            compass_in_front = bool(getattr(compass_snap, 'in_front', False))
            el_v = getattr(compass_snap, 'elevation_deg', None)
            if isinstance(el_v, (int, float)) and math.isfinite(el_v):
                compass_el = float(el_v)

        # 1. Surface gravity briefing (once per body; never repeat or double words on transient None)
        if gravity_g is not None and self._gravity_announced_body != body_key:
            if clean_body is None and self._gravity_announced_body is not None:
                pass
            else:
                self._gravity_announced_body = body_key
                if gravity_g >= 1.5:
                    if clean_body:
                        msg = t(
                            '고중력 행성 주의, {body} 중력 {g:.2f}G',
                            'High gravity warning, {body} gravity {g:.2f} G',
                            body=clean_body, g=gravity_g,
                        )
                    else:
                        msg = t(
                            '고중력 행성 주의, 중력 {g:.2f}G',
                            'High gravity warning, gravity {g:.2f} G',
                            g=gravity_g,
                        )
                    alerts.append((msg, WARNING, 'planet:gravity'))
                elif verbosity != 'quiet':
                    if clean_body:
                        msg = t(
                            '{body} 행성 비행, 중력 {g:.2f}G',
                            'Planetary flight at {body}, gravity {g:.2f} G',
                            body=clean_body, g=gravity_g,
                        )
                    else:
                        msg = t(
                            '행성 비행, 중력 {g:.2f}G',
                            'Planetary flight, gravity {g:.2f} G',
                            g=gravity_g,
                        )
                    alerts.append((msg, INFO, 'planet:gravity'))

        # Seed initial baselines silently so startup never fires bogus crossing transitions.
        if not self._seeded:
            self._seeded = True
            self._prev_alt_m = alt_m
            self._alt_ref_m = alt_m
            self._alt_ref_mono = now if alt_m is not None else None
            self._observed_descent_mps = None
            self._prev_target_dist_km = surface_dist_km
            self._prev_mass_locked = mass_locked
            self._prev_supercruise = supercruise
            self._prev_glide = glide_mode
            self._prev_lg_shown = lg_shown
            self._prev_lg_state = lg_state if lg_shown else None
            self._prev_lg_feedback = (lg_feedback or None) if lg_shown else None
            self._prev_suitable = suitable if lg_shown else False
            if alt_m is not None:
                for m in CLIMB_MILESTONES_M:
                    if alt_m >= m:
                        self._climb_milestones_hit.add(m)
                if supercruise and alt_m >= 30_000.0:
                    self._drp_climb_announced = True
                if supercruise and alt_m >= 100_000.0:
                    self._oc_100k_announced = True
                if supercruise:
                    for am in OC_FREE_DESCENT_ALT_M:
                        if am >= alt_m:
                            self._oc_alt_milestones_hit.add(am)
            if supercruise and surface_dist_km is not None:
                for dm in OC_APPROACH_MILESTONES_KM:
                    if surface_dist_km <= dm:
                        self._oc_dist_milestones_hit.add(dm)
            init_geom = (
                compute_planetary_approach_geometry(alt_m, surface_dist_km, planet_radius_m)
                if (supercruise and not glide_mode)
                else None
            )
            init_in_oc_band = is_in_orbital_cruise_band(alt_m, planet_radius_m)
            self._free_descent_announced = bool(
                supercruise and not glide_mode and is_free_surface_target and init_in_oc_band
            )
            init_in_dive = bool(
                init_geom is not None
                and init_geom.in_oc_band
                and not init_geom.target_occluded
                and alt_m is not None and alt_m >= OC_MIN_DIVE_ALT_M
                and DIVE_SLOPE_ENTER_MIN_DEG <= init_geom.ship_dive_deg <= DIVE_SLOPE_ENTER_MAX_DEG
                and init_geom.surface_glide_deg >= DIVE_SURFACE_ENTER_MIN_DEG
                and compass_in_front is not False
            )
            self._in_dive_corridor = init_in_dive
            if init_in_dive:
                rec_init = init_geom.ship_dive_deg if init_geom is not None else 35.0
                self._committed_dive_pitch_deg = float(-max(30, min(DIVE_TARGET_MAX_DEG, int(round(rec_init)))))
                self._descent_committed = bool(pitch_deg is not None and pitch_deg <= DIVE_COMMITTED_PITCH_MAX_DEG)
            else:
                self._committed_dive_pitch_deg = None
                self._descent_committed = False
            self._dive_prep_announced = bool(
                init_geom is not None
                and init_geom.in_oc_band
                and not init_geom.target_occluded
                and (
                    init_in_dive
                    or (
                        init_geom.ship_dive_deg >= DIVE_PREP_SHIP_MIN_DEG
                        and init_geom.surface_glide_deg >= DIVE_PREP_SURFACE_MIN_DEG
                    )
                )
            )
            init_active_dive = bool(self._in_dive_corridor or self._descent_committed)
            init_free_descent = bool(
                supercruise and not glide_mode
                and is_free_surface_target
                and init_in_oc_band
                and alt_m is not None
                and self._drp_climb_announced
                and (pitch_deg is None or pitch_deg < 15.0)
            )
            init_hold_level = bool(
                supercruise and not glide_mode
                and init_in_oc_band
                and surface_dist_km is not None and not init_active_dive
            )
            if glide_mode:
                init_target_pitch = -30.0
                init_pitch_band: tuple[float, float] | None = GLIDE_SAFE_PITCH_BAND
            elif supercruise and init_active_dive:
                init_target_pitch = (
                    self._committed_dive_pitch_deg
                    if self._committed_dive_pitch_deg is not None
                    else -35.0
                )
                init_pitch_band = None
            elif init_free_descent:
                init_target_pitch = FREE_DESCENT_TARGET_PITCH_DEG
                init_pitch_band = FREE_DESCENT_PITCH_BAND
            else:
                init_target_pitch = 0.0
                init_pitch_band = None
            return PlanetaryCueResult(
                alerts=tuple(alerts), terrain_ready_chime=False, hold_level=init_hold_level,
                target_pitch_deg=init_target_pitch, pitch_band=init_pitch_band,
                horizon_distance_m=phys.horizon_m, arrival_angle_deg=phys.arrival_deg, horizon_cue=horizon_cue,
            )

        prev_alt = self._prev_alt_m
        prev_dist_km = self._prev_target_dist_km
        prev_ml = self._prev_mass_locked
        prev_sc = self._prev_supercruise
        prev_glide = self._prev_glide

        # Mode transition resets
        if supercruise and not prev_sc:
            self._drp_climb_announced = bool(alt_m is not None and alt_m >= 30_000.0)
            self._oc_100k_announced = bool(alt_m is not None and alt_m >= 100_000.0)
            self._in_dive_corridor = False
            self._descent_committed = False
            self._committed_dive_pitch_deg = None
            self._dive_prep_announced = False
            self._free_descent_announced = False
            self._oc_dist_milestones_hit.clear()
            self._oc_alt_milestones_hit.clear()
            if alt_m is not None:
                for am in OC_FREE_DESCENT_ALT_M:
                    if am >= alt_m:
                        self._oc_alt_milestones_hit.add(am)
            if surface_dist_km is not None:
                for dm in OC_APPROACH_MILESTONES_KM:
                    if surface_dist_km <= dm:
                        self._oc_dist_milestones_hit.add(dm)
            self._climb_milestones_hit.clear()
        if glide_mode and not prev_glide:
            self._glide_milestones_hit.clear()
            if alt_m is not None:
                for gm in GLIDE_MILESTONES_M:
                    if alt_m <= gm:
                        self._glide_milestones_hit.add(gm)
        if not supercruise and not glide_mode and prev_sc:
            self._climb_milestones_hit.clear()
            self._last_gpws_threshold = None
        if supercruise != prev_sc or glide_mode != prev_glide:
            self._alt_ref_m = alt_m
            self._alt_ref_mono = now if alt_m is not None else None
            self._observed_descent_mps = None
        if supercruise or glide_mode:
            self._last_lock_cue_kind = None
            self._gear_warn_armed = True
            self._last_residual_throttle_warn_at = -999.0

        # Track verified vertical descent rate (m/s, positive = descending) from Status.json altitude.
        if alt_m is not None:
            if self._alt_ref_m is None or self._alt_ref_mono is None:
                self._alt_ref_m = alt_m
                self._alt_ref_mono = now
            else:
                dt_alt = now - self._alt_ref_mono
                delta_down = self._alt_ref_m - alt_m
                if dt_alt >= 0.4 and abs(delta_down) >= 1.0:
                    self._observed_descent_mps = delta_down / dt_alt
                    self._alt_ref_m = alt_m
                    self._alt_ref_mono = now
                elif dt_alt >= 2.5 and abs(delta_down) < 1.0:
                    self._observed_descent_mps = 0.0
                    self._alt_ref_m = alt_m
                    self._alt_ref_mono = now
        else:
            self._alt_ref_m = None
            self._alt_ref_mono = None
            self._observed_descent_mps = None

        # 2. Normal-space climb-out & 2km mass-lock escape
        lg_shown_eff = lg_shown if orbital_full else self._prev_lg_shown
        lg_eff_state = (1 if (suitable and lg_locked and lg_state == 0) else lg_state) if (orbital_full and lg_shown) else self._prev_lg_state
        if not supercruise and not glide_mode and lg_eff_state != 5:
            if (prev_ml is True and mass_locked is False
                    and (alt_m is None or alt_m >= 1800.0)):
                alerts.append((
                    pick(
                        '고도 2킬로미터 돌파, 질량 잠금 해제, Ctrl+H 키로 궤도 크루즈 진입 가능',
                        'Passed 2 kilometers altitude, mass lock cleared, press Ctrl+H for Orbital Cruise',
                    ),
                    FOCUS,
                    'planet:mass_lock_clear',
                ))
            elif (verbosity != 'quiet' and mass_locked is True
                  and alt_m is not None and prev_alt is not None and alt_m > prev_alt):
                for milestone in reversed(CLIMB_MILESTONES_M):
                    if milestone not in self._climb_milestones_hit and prev_alt < milestone <= alt_m:
                        for passed in CLIMB_MILESTONES_M:
                            if passed <= milestone:
                                self._climb_milestones_hit.add(passed)
                        if milestone >= 1000.0:
                            lbl = t('{km:.1f}킬로미터', '{km:.1f} kilometers', km=milestone / 1000.0)
                        else:
                            lbl = t('{m}미터', '{m} meters', m=int(milestone))
                        alerts.append((
                            t('상승 고도 {lbl}', 'Climbing, altitude {lbl}', lbl=lbl),
                            INFO,
                            'planet:climb_alt',
                        ))
                        break

        # 3. Orbital Cruise climb safety, 30km DRP, 100km safe band, spherical horizon & dive corridor
        hold_level = False
        free_surface_descent = False
        geom = None
        if supercruise and not glide_mode:
            geom = compute_planetary_approach_geometry(alt_m, surface_dist_km, planet_radius_m)
            in_oc_band = is_in_orbital_cruise_band(alt_m, planet_radius_m)
            was_in_dive = self._in_dive_corridor
            if was_in_dive:
                self._in_dive_corridor = bool(
                    geom is not None
                    and geom.in_oc_band
                    and not geom.target_occluded
                    and DIVE_SLOPE_HOLD_MIN_DEG <= geom.ship_dive_deg <= DIVE_SLOPE_HOLD_MAX_DEG
                    and geom.surface_glide_deg >= DIVE_SURFACE_HOLD_MIN_DEG
                    and compass_in_front is not False
                )
            else:
                self._in_dive_corridor = bool(
                    geom is not None
                    and geom.in_oc_band
                    and not geom.target_occluded
                    and alt_m is not None and alt_m >= OC_MIN_DIVE_ALT_M
                    and DIVE_SLOPE_ENTER_MIN_DEG <= geom.ship_dive_deg <= DIVE_SLOPE_ENTER_MAX_DEG
                    and geom.surface_glide_deg >= DIVE_SURFACE_ENTER_MIN_DEG
                    and compass_in_front is not False
                )
            if self._in_dive_corridor:
                if self._committed_dive_pitch_deg is None:
                    rec_now = geom.ship_dive_deg if geom is not None else 35.0
                    self._committed_dive_pitch_deg = float(-max(30, min(DIVE_TARGET_MAX_DEG, int(round(rec_now)))))
                if pitch_deg is not None and pitch_deg <= DIVE_COMMITTED_PITCH_MAX_DEG:
                    self._descent_committed = True
            else:
                keep_committed = bool(
                    self._descent_committed
                    and geom is not None
                    and geom.in_oc_band
                    and not geom.target_occluded
                    and compass_in_front is not False
                    and (pitch_deg is None or pitch_deg <= DIVE_COMMITTED_PITCH_MAX_DEG)
                )
                if keep_committed:
                    self._descent_committed = True
                else:
                    self._descent_committed = False
                    self._committed_dive_pitch_deg = None
            active_dive_guidance = bool(self._in_dive_corridor or self._descent_committed)
            hold_level = bool(in_oc_band and surface_dist_km is not None and not active_dive_guidance)
            if active_dive_guidance and surface_dist_km is not None:
                for dm in OC_APPROACH_MILESTONES_KM:
                    if dm >= surface_dist_km:
                        self._oc_dist_milestones_hit.add(dm)
            if geom is not None and (
                geom.target_occluded
                or geom.ship_dive_deg < DIVE_PREP_RESET_SHIP_DEG
                or geom.surface_glide_deg < DIVE_PREP_RESET_SURFACE_DEG
            ):
                self._dive_prep_announced = False
            if self._in_dive_corridor:
                self._dive_prep_announced = True
            far_target = (
                surface_dist_km is None
                or geom is None
                or geom.target_occluded
                or geom.ship_dive_deg < 28.0
            )
            oc_ready_emitted = False
            if alt_m is not None:
                # Climbing out from planet: warn if leveling off too early below 35km DRP!
                if (far_target and not self._drp_climb_announced and alt_m < 35_000.0
                        and pitch_deg is not None and pitch_deg < 15.0
                        and (now - self._last_low_oc_warn_at) >= 12.0):
                    self._last_low_oc_warn_at = now
                    alt_km = max(1, int(round(alt_m / 1000.0)))
                    if is_inverted:
                        climb_msg = t(
                            '고도 아직 {km}킬로미터입니다. 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 100킬로미터까지 기수를 위로 유지하세요',
                            'Altitude still {km} kilometers. Ship inverted, roll {side} upright first, then keep pitching up to 100 kilometers above drop line',
                            km=alt_km, side=roll_upright_side,
                        )
                    else:
                        climb_msg = t(
                            '고도 아직 {km}킬로미터입니다. 이탈선 위 100킬로미터까지 기수를 위로 유지하세요',
                            'Altitude still {km} kilometers. Keep pitching up to 100 kilometers above drop line',
                            km=alt_km,
                        )
                    alerts.append((climb_msg, WARNING, 'planet:climb_hold'))
                # Crossing DRP 30km upward while climbing out
                if (verbosity != 'quiet' and far_target and not self._drp_climb_announced
                        and prev_alt is not None and prev_alt < 30_000.0 <= alt_m):
                    self._drp_climb_announced = True
                    alerts.append((
                        pick(
                            '이탈선 30킬로미터 통과, 100킬로미터까지 계속 상승하세요',
                            'Passed 30 kilometer drop line, keep climbing to 100 kilometers',
                        ),
                        INFO,
                        'planet:drp_climb',
                    ))
                # Crossing 100km safe Orbital Cruise altitude upward
                if (not self._oc_100k_announced
                        and prev_alt is not None and prev_alt < 100_000.0 <= alt_m):
                    self._oc_100k_announced = True
                    oc_ready_emitted = True
                    self._free_descent_announced = True
                    alerts.append((
                        pick(
                            '고도 100킬로미터 궤도 진입 완료. 피치를 수평에서 위 5도로 유지하며 목표 방향으로 이동하세요',
                            'Reached 100 kilometer orbital altitude. Hold pitch level to 5 degrees up toward target',
                        ),
                        FOCUS,
                        'planet:oc_ready',
                    ))

            if not in_oc_band and alt_m is not None and prev_alt is not None and alt_m > prev_alt:
                self._free_descent_announced = False
                self._oc_alt_milestones_hit.clear()

            free_surface_descent = bool(
                is_free_surface_target
                and in_oc_band
                and alt_m is not None
                and self._drp_climb_announced
                and (pitch_deg is None or pitch_deg < 15.0)
            )
            if free_surface_descent and not oc_ready_emitted:
                if not self._free_descent_announced and alt_m >= OC_MIN_DIVE_ALT_M:
                    self._free_descent_announced = True
                    for am in OC_FREE_DESCENT_ALT_M:
                        if am >= alt_m:
                            self._oc_alt_milestones_hit.add(am)
                    alt_lbl = _fmt_dist(alt_m / 1000.0) or t(
                        '{km}킬로미터', '{km} kilometers', km=int(round(alt_m / 1000.0)),
                    )
                    if is_inverted:
                        free_msg = t(
                            '자유 지표 하강 가능, 고도 {alt}, 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 피치 아래 30도에서 45도로 천천히 내려가세요',
                            'Ready for surface descent, altitude {alt}, ship inverted, roll {side} upright first, then pitch down 30 to 45 degrees and descend slowly',
                            alt=alt_lbl, side=roll_upright_side,
                        )
                    else:
                        free_msg = t(
                            '자유 지표 하강 가능, 고도 {alt}, 피치 아래 30도에서 45도로 천천히 내려가세요',
                            'Ready for surface descent, altitude {alt}, pitch down 30 to 45 degrees and descend slowly',
                            alt=alt_lbl,
                        )
                    alerts.append((free_msg, FOCUS, 'planet:free_descent_ready'))
                elif verbosity != 'quiet' and prev_alt is not None and alt_m < prev_alt:
                    for am in reversed(OC_FREE_DESCENT_ALT_M):
                        if am not in self._oc_alt_milestones_hit and prev_alt > am >= alt_m:
                            for passed in OC_FREE_DESCENT_ALT_M:
                                if passed >= am:
                                    self._oc_alt_milestones_hit.add(passed)
                            km_val = int(am // 1000)
                            if am <= 60_000.0:
                                alt_msg = t(
                                    '하강 고도 {km}킬로미터, 곧 글라이드 진입, 감속하며 피치 아래 30도에서 45도 유지',
                                    'Descending, altitude {km} kilometers, glide entry ahead, slow down and hold pitch 30 to 45 degrees down',
                                    km=km_val,
                                )
                            else:
                                alt_msg = t(
                                    '하강 고도 {km}킬로미터, 피치 아래 30도에서 45도 유지',
                                    'Descending, altitude {km} kilometers, hold pitch 30 to 45 degrees down',
                                    km=km_val,
                                )
                            alerts.append((alt_msg, INFO, 'planet:oc_alt'))
                            break

            # Target occluded behind planet curve (exact spherical horizon when PlanetRadius is known)
            occluded_by_curve = (
                geom.target_occluded
                if (geom is not None and geom.horizon_dist_km is not None)
                else (surface_dist_km is not None and surface_dist_km > 280.0)
            )
            if (verbosity != 'quiet' and alt_m is not None and alt_m >= 35_000.0
                    and occluded_by_curve
                    and ((compass_el is not None and compass_el < -12.0)
                         or (pitch_deg is not None and pitch_deg < -12.0))
                    and (now - self._last_occluded_warn_at) >= 18.0):
                self._last_occluded_warn_at = now
                alerts.append((
                    pick(
                        '목표가 행성 너머에 있습니다. 고도를 유지하며 피치 수평 이상으로 돌아가세요',
                        'Target is behind the planet. Maintain altitude and fly around at level pitch or above',
                    ),
                    INFO,
                    'planet:target_occluded',
                ))

            # Exact glide dive corridor entry (ship alpha 32..48 deg & surface beta >= 24 deg)
            if self._in_dive_corridor and not was_in_dive and (now - self._last_dive_announce_at) >= 15.0:
                self._last_dive_announce_at = now
                rec_angle = geom.ship_dive_deg if geom is not None else 35.0
                target_pitch = (
                    int(round(abs(self._committed_dive_pitch_deg)))
                    if self._committed_dive_pitch_deg is not None
                    else max(30, min(DIVE_TARGET_MAX_DEG, int(round(rec_angle))))
                )
                if is_inverted:
                    dive_msg = t(
                        '지금 하강 시작! 목표 {dist}킬로미터, 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 피치 아래 {pitch}도로 내려가세요',
                        'Start descent now! Target {dist} kilometers, ship inverted, roll {side} upright first, then pitch down {pitch} degrees',
                        dist=int(round(surface_dist_km)), pitch=target_pitch, side=roll_upright_side,
                    )
                else:
                    dive_msg = t(
                        '지금 하강 시작! 목표 {dist}킬로미터, 피치 아래 {pitch}도로 내려가세요',
                        'Start descent now! Target {dist} kilometers, pitch down {pitch} degrees',
                        dist=int(round(surface_dist_km)), pitch=target_pitch,
                    )
                alerts.append((dive_msg, DIVE_WINDOW_PRIORITY, 'planet:glide_window'))
            elif (not self._in_dive_corridor
                  and not self._descent_committed
                  and (pitch_deg is None or pitch_deg > DIVE_OVERHEAD_SUPPRESS_PITCH_DEG)
                  and geom is not None and geom.in_oc_band
                  and not geom.target_occluded and geom.ship_dive_deg > DIVE_SLOPE_HOLD_MAX_DEG
                  and alt_m is not None and alt_m >= 30_000.0
                  and (now - self._last_overhead_warn_at) >= 15.0):
                self._last_overhead_warn_at = now
                alerts.append((
                    pick(
                        '목표 바로 위를 지나고 있습니다. 수평으로 조금 벗어난 뒤 돌아서 하강하세요',
                        'Passing directly over target. Fly level past it, then turn around to descend',
                    ),
                    WARNING,
                    'planet:overhead',
                ))
            elif (not active_dive_guidance and not self._dive_prep_announced
                  and geom is not None and geom.in_oc_band and not geom.target_occluded
                  and alt_m is not None and alt_m >= OC_MIN_DIVE_ALT_M
                  and geom.ship_dive_deg >= DIVE_PREP_SHIP_MIN_DEG
                  and geom.surface_glide_deg >= DIVE_PREP_SURFACE_MIN_DEG
                  and (geom.ship_dive_deg < DIVE_SLOPE_ENTER_MIN_DEG
                       or geom.surface_glide_deg < DIVE_SURFACE_ENTER_MIN_DEG)
                  and compass_in_front is not False):
                self._dive_prep_announced = True
                for dm in OC_APPROACH_MILESTONES_KM:
                    if dm >= surface_dist_km:
                        self._oc_dist_milestones_hit.add(dm)
                alerts.append((
                    pick(
                        '곧 하강 구간, 감속 준비, 수평 유지',
                        'Approaching descent corridor, prepare to slow down, hold level',
                    ),
                    FOCUS,
                    'planet:glide_prep',
                ))
            elif (not active_dive_guidance and verbosity != 'quiet'
                  and alt_m is not None and alt_m >= 30_000.0
                  and surface_dist_km is not None and prev_dist_km is not None
                  and surface_dist_km < prev_dist_km and compass_in_front is not False):
                for dm in reversed(OC_APPROACH_MILESTONES_KM):
                    if dm not in self._oc_dist_milestones_hit and prev_dist_km > dm >= surface_dist_km:
                        for passed in OC_APPROACH_MILESTONES_KM:
                            if passed >= dm:
                                self._oc_dist_milestones_hit.add(passed)
                        if (geom is not None and not geom.target_occluded
                                and geom.ship_dive_deg >= 24.0):
                            alerts.append((
                                t(
                                    '목표 {dist}킬로미터, 곧 하강 구간입니다, 수평 유지',
                                    'Target {dist} kilometers, approaching descent corridor, hold level',
                                    dist=int(dm),
                                ),
                                FOCUS,
                                'planet:oc_dist',
                            ))
                        else:
                            alerts.append((
                                t(
                                    '목표 {dist}킬로미터, 수평 유지',
                                    'Target {dist} kilometers, hold level',
                                    dist=int(dm),
                                ),
                                INFO,
                                'planet:oc_dist',
                            ))
                        break

            # DRP overspeed guard before dropping out of Orbital Cruise
            sc_speed_kms = parse_speed_kms(getattr(hud_snap, 'speed_text', None)) if hud_snap is not None else None
            if sc_speed_kms is None:
                sc_speed_kms = phys.cruise_speed_kms
            if (sc_speed_kms is not None and alt_m is not None
                    and 0.0 < alt_m <= DRP_OVERSPEED_MAX_ALT_M
                    and pitch_deg is not None and pitch_deg <= -10.0
                    and sc_speed_kms > drp_overspeed_limit_kms(alt_m)
                    and (now - self._last_drp_overspeed_at) >= 8.0):
                self._last_drp_overspeed_at = now
                alerts.append((
                    pick(
                        '하강 과속, 스로틀을 줄이세요',
                        'Descent too fast, reduce throttle',
                    ),
                    CRITICAL,
                    'planet:drp_overspeed',
                ))
        else:
            free_surface_descent = False
            self._free_descent_announced = False
            self._oc_alt_milestones_hit.clear()
            self._in_dive_corridor = False
            self._descent_committed = False
            self._committed_dive_pitch_deg = None
            self._dive_prep_announced = False

        # 4. Pitch guards during Orbital Cruise & Glide
        if (supercruise or glide_mode) and pitch_deg is not None:
            if pitch_deg <= -52.0 and (now - self._last_steep_warn_at) >= 6.0:
                self._last_steep_warn_at = now
                if is_inverted:
                    steep_msg = t(
                        '하강 각도 너무 가파름, 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 기수를 올리세요',
                        'Descent angle too steep, ship inverted, roll {side} upright first, then pitch up',
                        side=roll_upright_side,
                    )
                else:
                    steep_msg = pick('하강 각도 너무 가파름, 기수를 올리세요', 'Descent angle too steep, pitch up')
                alerts.append((steep_msg, WARNING, 'planet:too_steep'))
            elif glide_mode and pitch_deg >= -7.0 and (now - self._last_shallow_warn_at) >= 6.0:
                self._last_shallow_warn_at = now
                if is_inverted:
                    shallow_msg = t(
                        '하강 각도 너무 완만함, 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 기수를 약간 내리세요',
                        'Descent angle too shallow, ship inverted, roll {side} upright first, then pitch down slightly',
                        side=roll_upright_side,
                    )
                else:
                    shallow_msg = pick('하강 각도 너무 완만함, 기수를 약간 내리세요', 'Descent angle too shallow, pitch down slightly')
                alerts.append((shallow_msg, WARNING, 'planet:too_shallow'))

        # 5. Glide altitude milestones & completion
        if glide_mode and alt_m is not None and prev_alt is not None and alt_m < prev_alt and verbosity != 'quiet':
            for gm in reversed(GLIDE_MILESTONES_M):
                if gm not in self._glide_milestones_hit and prev_alt > gm >= alt_m:
                    for passed in GLIDE_MILESTONES_M:
                        if passed >= gm:
                            self._glide_milestones_hit.add(passed)
                    alerts.append((
                        t('글라이드 고도 {km}킬로미터', 'Glide altitude {km} kilometers', km=int(gm // 1000)),
                        INFO,
                        'planet:glide_alt',
                    ))
                    break

        if prev_glide is True and not glide_mode and not supercruise:
            if is_free_surface_target:
                alerts.append((
                    self._format_free_glide_complete(alt_m, bindings),
                    FOCUS + 10,
                    'planet:glide_complete',
                ))
            else:
                dist_txt = _fmt_dist(surface_dist_km)
                if surface_dist_km is None or surface_dist_km <= 30.0:
                    if dist_txt:
                        msg = t(
                            '글라이드 완료, 목표 거리 {dist}, X로 정지 후 7.5킬로미터 이내에서 도킹을 요청하세요. '
                            '허가 전에는 패드 위로 내려가지 마세요',
                            'Glide complete, target distance {dist}, press X to stop and request docking within '
                            '7.5 kilometers. Do not descend over pads before clearance',
                            dist=dist_txt,
                        )
                    else:
                        msg = pick(
                            '글라이드 완료, X로 정지 후 7.5킬로미터 이내에서 도킹을 요청하세요. '
                            '허가 전에는 패드 위로 내려가지 마세요',
                            'Glide complete, press X to stop and request docking within 7.5 kilometers. '
                            'Do not descend over pads before clearance',
                        )
                    alerts.append((msg, FOCUS + 10, 'planet:glide_complete'))
                else:
                    alerts.append((
                        t(
                            '글라이드 종료, 목표까지 아직 {dist} 남았습니다',
                            'Glide ended early, {dist} remaining to target',
                            dist=dist_txt,
                        ),
                        WARNING,
                        'planet:glide_early_end',
                    ))

        # 6. Normal-space low-altitude ground collision warning, excessive descent rate, & GPWS callouts
        pullup_emitted = False
        if not supercruise and not glide_mode:
            descending_now = not (prev_alt is not None and alt_m is not None and alt_m > prev_alt)
            obs_down = (
                self._observed_descent_mps
                if (descending_now and self._observed_descent_mps is not None and self._observed_descent_mps > 0.0)
                else None
            )
            obs_down_capped = (
                min(obs_down, speed_ms + 5.0)
                if (obs_down is not None and speed_ms is not None)
                else obs_down
            )
            kinematic_down = (
                speed_ms * math.sin(math.radians(-pitch_deg))
                if (pitch_deg is not None and pitch_deg <= -10.0 and speed_ms is not None and speed_ms >= 35.0)
                else None
            )
            sink_mps = max((v for v in (obs_down_capped, kinematic_down) if v is not None), default=None)

            if not altitude_from_mean_radius and alt_m is not None:
                pullup_alt_limit_m = max(350.0, min(1500.0, (sink_mps or 0.0) * 6.5))
                if (alt_m <= pullup_alt_limit_m and pitch_deg is not None and pitch_deg <= -10.0
                        and speed_ms is not None and speed_ms >= 35.0
                        and (now - self._last_pullup_warn_at) >= 5.0):
                    self._last_pullup_warn_at = now
                    pullup_emitted = True
                    steep_fwd_dive = bool(
                        pitch_deg <= -30.0
                        and (speed_ms >= 100.0 or (throttle_desired is not None and throttle_desired >= 0.25))
                    )
                    if steep_fwd_dive:
                        stop_key = format_bound_action(bindings, 'SetSpeedZero') if bindings is not None else 'X'
                        if stop_key:
                            pullup_action_ko = f'{stop_key} 키로 감속하고 기수를 올리세요'
                            pullup_action_en = f'press {stop_key} to slow down and pull up'
                        else:
                            pullup_action_ko = '감속하고 기수를 올리세요'
                            pullup_action_en = 'slow down and pull up'
                    else:
                        pullup_action_ko = '기수를 올리세요'
                        pullup_action_en = 'pull up'
                    if is_inverted:
                        pullup_msg = t(
                            '저고도 하강 주의! 고도 {alt}미터, 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 {action}',
                            'Low altitude descent warning! Altitude {alt} meters, ship inverted, roll {side} upright first, then {action}',
                            alt=max(0, int(round(alt_m))),
                            side=roll_upright_side,
                            action=pick(pullup_action_ko, pullup_action_en),
                        )
                    else:
                        pullup_msg = t(
                            '저고도 하강 주의! 고도 {alt}미터, {action}',
                            'Low altitude descent warning! Altitude {alt} meters, {action}',
                            alt=max(0, int(round(alt_m))),
                            action=pick(pullup_action_ko, pullup_action_en),
                        )
                    alerts.append((pullup_msg, CRITICAL, 'planet:pull_up'))
                elif prev_alt is not None and alt_m < prev_alt and verbosity != 'quiet':
                    thresholds = GPWS_LANDING_THRESHOLDS_M if (landing_gear or lg_shown_eff) else GPWS_CRUISE_THRESHOLDS_M
                    min_gap = 0.6 if alt_m <= 25.0 else 1.0
                    if (now - self._last_gpws_at) >= min_gap:
                        for th in reversed(thresholds):
                            if prev_alt > th >= alt_m and th != self._last_gpws_threshold:
                                self._last_gpws_at = now
                                self._last_gpws_threshold = th
                                alerts.append((
                                    t('고도 {alt}미터', 'Altitude {alt} meters', alt=int(th)),
                                    FOCUS if th <= 50.0 else INFO,
                                    'planet:gpws',
                                ))
                                break
                elif prev_alt is not None and alt_m > prev_alt + 15.0:
                    self._last_gpws_threshold = None

            rod_hud_danger = bool(
                orbital_full
                and getattr(orbital_snap, 'rate_of_descent_shown', False)
                and getattr(orbital_snap, 'rate_of_descent_danger', False)
            )
            if rod_hud_danger:
                if prev_alt is not None and alt_m is not None and alt_m > prev_alt:
                    rod_hud_danger = False
                elif self._observed_descent_mps is not None and self._observed_descent_mps < 8.0:
                    rod_hud_danger = False
                elif (self._observed_descent_mps is None
                      and self._alt_ref_m is not None
                      and alt_m is not None
                      and alt_m >= self._alt_ref_m - 1.0):
                    rod_hud_danger = False
                elif (pitch_deg is not None and pitch_deg >= 15.0
                      and (self._observed_descent_mps is None or self._observed_descent_mps < 15.0)):
                    rod_hud_danger = False
            rod_phys_danger = bool(
                not altitude_from_mean_radius
                and alt_m is not None
                and obs_down_capped is not None
                and obs_down_capped >= 35.0
                and alt_m <= max(250.0, min(1000.0, obs_down_capped * 7.0))
            )
            if (rod_hud_danger or rod_phys_danger) and not pullup_emitted and (now - self._last_rod_warn_at) >= 4.5:
                self._last_rod_warn_at = now
                if pitch_deg is not None and pitch_deg <= -30.0:
                    stop_key = format_bound_action(bindings, 'SetSpeedZero') if bindings is not None else 'X'
                    if stop_key:
                        rod_action_ko = f'{stop_key} 키로 감속하고 기수를 올리세요'
                        rod_action_en = f'press {stop_key} to slow down and pull up'
                    else:
                        rod_action_ko = '감속하고 기수를 올리세요'
                        rod_action_en = 'slow down and pull up'
                else:
                    up_key = format_bound_action(bindings, 'UpThrustButton') if bindings is not None else 'R'
                    if up_key:
                        rod_action_ko = f'{up_key} 키로 수직 상승 감속하세요'
                        rod_action_en = f'hold {up_key} for upward vertical thrusters'
                    else:
                        rod_action_ko = '수직 상승 스러스터로 감속하세요'
                        rod_action_en = 'use upward vertical thrusters to slow descent'
                if is_inverted:
                    rod_msg = t(
                        '하강 속도가 너무 빠릅니다, 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 {action}',
                        'Excessive descent rate, ship inverted, roll {side} upright first, then {action}',
                        side=roll_upright_side,
                        action=pick(rod_action_ko, rod_action_en),
                    )
                else:
                    rod_msg = t(
                        '하강 속도가 너무 빠릅니다, {action}',
                        'Excessive descent rate, {action}',
                        action=pick(rod_action_ko, rod_action_en),
                    )
                alerts.append((rod_msg, CRITICAL, 'planet:rate_of_descent'))

        if not supercruise and not glide_mode and lg_eff_state != 5:
            surface_landing_confirmed = bool(
                orbital_active
                or lg_shown_eff
                or (
                    planet_radius_m is not None
                    and planet_radius_m > 0.0
                    and alt_m is not None
                    and (alt_m > 0.0 or (prev_alt is not None and prev_alt > 0.0))
                )
            )
            if landing_gear or (not lg_shown_eff and not altitude_from_mean_radius and alt_m is not None and alt_m > 75.0):
                self._gear_warn_armed = True
            else:
                low_gear_alt = (
                    surface_landing_confirmed
                    and not altitude_from_mean_radius
                    and alt_m is not None
                    and alt_m <= 50.0
                )
                climbing_out = (not lg_shown_eff) and (
                    (pitch_deg is not None and pitch_deg >= 15.0)
                    or (self._observed_descent_mps is not None and self._observed_descent_mps <= -3.0)
                    or (prev_alt is not None and alt_m is not None and alt_m > prev_alt + 2.0)
                )
                if (lg_shown_eff or (low_gear_alt and not climbing_out)) and (
                    (self._gear_warn_armed and (now - self._last_gear_warn_at) >= 4.0)
                    or (now - self._last_gear_warn_at) >= 12.0
                ):
                    self._gear_warn_armed = False
                    self._last_gear_warn_at = now
                    gear_key = format_bound_action(bindings, 'LandingGearToggle')
                    gear_msg = (
                        t(
                            '저고도 착륙 장치 미전개, {key} 키로 착륙 장치를 전개하세요',
                            'Low altitude, landing gear retracted, press {key} to deploy',
                            key=gear_key,
                        )
                        if gear_key
                        else pick(
                            '저고도 착륙 장치 미전개, 착륙 장치를 전개하세요',
                            'Low altitude, landing gear retracted, deploy landing gear',
                        )
                    )
                    alerts.append((gear_msg, WARNING, 'planet:landing_gear'))

        # 7. Manual surface landingGuide transitions + flat-terrain chime
        if orbital_full and lg_shown:
            if not suitable:
                self._prev_suitable = False
            elif not self._prev_suitable and (now - self._last_terrain_chime_at) >= 2.5:
                self._last_terrain_chime_at = now
                self._prev_suitable = True
                terrain_chime = True
            eff_state = 1 if (suitable and lg_locked and lg_state == 0) else lg_state
            if eff_state == 1 and eff_state != self._prev_lg_state and (now - self._last_terrain_chime_at) >= 2.5:
                self._last_terrain_chime_at = now
                terrain_chime = True
            cooldown_ok = (not self._prev_lg_shown or (now - self._last_lg_announce_at) >= 1.5)
            emitted_lg_alert = False
            if lg_feedback:
                if eff_state == 1:
                    fb_prio = FOCUS + 10
                elif eff_state in (2, 4, 5):
                    fb_prio = WARNING
                else:
                    fb_prio = FOCUS
                if lg_feedback.casefold() != (self._prev_lg_feedback or '').casefold() or not self._prev_lg_shown:
                    if cooldown_ok or fb_prio >= WARNING:
                        if verbosity != 'quiet' or fb_prio >= WARNING:
                            self._last_lg_announce_at = now
                            alerts.append((lg_feedback, fb_prio, 'planet:landing_guide'))
                            emitted_lg_alert = True
                        self._prev_lg_shown = True
                        self._prev_lg_state = eff_state
                        self._prev_lg_feedback = lg_feedback
                else:
                    self._prev_lg_shown = True
                    self._prev_lg_state = eff_state
            else:
                state_msg: tuple[str, int] | None = None
                if eff_state == 1:
                    state_msg = (self._format_down_thrust_cue(bindings), FOCUS + 10)
                elif eff_state == 2:
                    state_msg = (
                        pick('기체 기울기 과다, 수평을 맞추세요', 'Ship angle too steep, level out'),
                        WARNING,
                    )
                elif eff_state == 3:
                    state_msg = (
                        pick(
                            '착륙 불가 지형, 천천히 이동하며 평지를 찾으세요',
                            'Unsuitable terrain, move slowly to find level ground',
                        ),
                        FOCUS,
                    )
                elif eff_state == 4:
                    state_msg = (
                        pick('착륙 속도 과다, X 키로 정지하세요', 'Landing speed too fast, press X to stop'),
                        WARNING,
                    )
                elif eff_state == 5:
                    state_msg = (pick('착륙 완료', 'Touchdown'), WARNING)
                if state_msg is None:
                    self._prev_lg_shown = True
                    self._prev_lg_state = eff_state
                    self._prev_lg_feedback = None
                elif eff_state != self._prev_lg_state:
                    if cooldown_ok or state_msg[1] >= WARNING:
                        if verbosity != 'quiet' or state_msg[1] >= WARNING:
                            self._last_lg_announce_at = now
                            alerts.append((state_msg[0], state_msg[1], 'planet:landing_guide'))
                            emitted_lg_alert = True
                        self._prev_lg_shown = True
                        self._prev_lg_state = eff_state
                        self._prev_lg_feedback = None
                else:
                    self._prev_lg_shown = True
                    self._prev_lg_feedback = None

            if not supercruise and not glide_mode:
                if (eff_state == 3
                        and pitch_deg is not None and roll_deg is not None
                        and (abs(pitch_deg) >= 12.0 or abs(roll_deg) >= 12.0)
                        and alt_m is not None and not altitude_from_mean_radius and alt_m <= 60.0
                        and verbosity != 'quiet'
                        and (now - self._last_level_hint_at) >= 12.0):
                    self._last_level_hint_at = now
                    alerts.append((
                        pick('착륙 전 기체 수평을 먼저 맞추세요', 'Level ship pitch and roll before landing'),
                        FOCUS,
                        'planet:landing_level_hint',
                    ))
                if lg_locked or eff_state in (1, 5):
                    self._last_lock_cue_kind = None
                elif eff_state in (0, 2):
                    if ((pitch_lock_ratio is None or pitch_lock_ratio < LOCK_RATIO_HYSTERESIS_RESET)
                            and (roll_lock_ratio is None or roll_lock_ratio < LOCK_RATIO_HYSTERESIS_RESET)):
                        self._last_lock_cue_kind = None
                    lock_kind: str | None = None
                    lock_msg: str | None = None
                    if pitch_lock_ratio is not None and roll_lock_ratio is not None:
                        if pitch_lock_ratio >= LOCK_RATIO_NEAR_THRESHOLD and roll_lock_ratio >= LOCK_RATIO_NEAR_THRESHOLD:
                            lock_kind = 'both'
                            lock_msg = pick('수평 정렬 거의 완료, 자세를 유지하세요', 'Level alignment almost locked, hold steady')
                        elif pitch_lock_ratio >= LOCK_RATIO_AXIS_THRESHOLD and roll_lock_ratio < LOCK_RATIO_AXIS_LOW:
                            lock_kind = 'pitch'
                            lock_msg = pick('피치 수평 근접, 롤을 수평으로 맞추세요', 'Pitch nearly level, level your roll')
                        elif roll_lock_ratio >= LOCK_RATIO_AXIS_THRESHOLD and pitch_lock_ratio < LOCK_RATIO_AXIS_LOW:
                            lock_kind = 'roll'
                            lock_msg = pick('롤 수평 근접, 피치를 수평으로 맞추세요', 'Roll nearly level, level your pitch')
                    elif pitch_lock_ratio is not None and pitch_lock_ratio >= LOCK_RATIO_AXIS_THRESHOLD:
                        lock_kind = 'pitch_only'
                        lock_msg = pick('피치 수평 근접', 'Pitch nearly level')
                    elif roll_lock_ratio is not None and roll_lock_ratio >= LOCK_RATIO_AXIS_THRESHOLD:
                        lock_kind = 'roll_only'
                        lock_msg = pick('롤 수평 근접', 'Roll nearly level')
                    if (lock_kind is not None and lock_msg is not None
                            and verbosity != 'quiet' and not emitted_lg_alert
                            and (now - self._last_lock_cue_at) >= 2.0
                            and (lock_kind != self._last_lock_cue_kind or (now - self._last_lock_cue_at) >= 4.5)):
                        self._last_lock_cue_at = now
                        self._last_lock_cue_kind = lock_kind
                        alerts.append((lock_msg, INFO, 'planet:landing_align_near'))

                climbing_away = (
                    (pitch_deg is not None and pitch_deg >= 15.0)
                    or (self._observed_descent_mps is not None and self._observed_descent_mps <= -3.0)
                )
                near_surface = alt_m is None or (not altitude_from_mean_radius and alt_m <= 60.0)
                residual_fwd = (
                    (throttle_desired >= 0.08 and (speed_ms is None or speed_ms >= 2.0))
                    if throttle_desired is not None
                    else (speed_ms is not None and speed_ms >= 12.0)
                )
                if (eff_state not in (4, 5) and near_surface and not climbing_away
                        and residual_fwd and (now - self._last_residual_throttle_warn_at) >= 8.0):
                    self._last_residual_throttle_warn_at = now
                    stop_key = format_bound_action(bindings, 'SetSpeedZero')
                    thr_msg = (
                        t(
                            '접지 전 전진 스로틀이 남아 있습니다. {key} 키로 정지하세요',
                            'Residual forward throttle before touchdown, press {key} to zero throttle',
                            key=stop_key,
                        )
                        if stop_key
                        else pick(
                            '접지 전 전진 스로틀이 남아 있습니다. 스로틀을 0으로 줄이세요',
                            'Residual forward throttle before touchdown, zero your throttle',
                        )
                    )
                    alerts.append((thr_msg, WARNING, 'planet:residual_throttle'))
        elif orbital_full:
            self._prev_lg_shown = False
            self._prev_lg_state = None
            self._prev_lg_feedback = None
            self._prev_suitable = False
            self._last_lock_cue_kind = None

        self._prev_alt_m = alt_m
        self._prev_target_dist_km = surface_dist_km
        self._prev_mass_locked = mass_locked
        self._prev_supercruise = supercruise
        self._prev_glide = glide_mode

        if glide_mode:
            target_pitch_deg = -30.0
            pitch_band: tuple[float, float] | None = GLIDE_SAFE_PITCH_BAND
        elif supercruise and (self._in_dive_corridor or self._descent_committed):
            target_pitch_deg = (
                self._committed_dive_pitch_deg
                if self._committed_dive_pitch_deg is not None
                else -35.0
            )
            pitch_band = None
        elif free_surface_descent:
            target_pitch_deg = FREE_DESCENT_TARGET_PITCH_DEG
            pitch_band = FREE_DESCENT_PITCH_BAND
        else:
            target_pitch_deg = 0.0
            pitch_band = None

        return PlanetaryCueResult(
            alerts=tuple(alerts), terrain_ready_chime=terrain_chime, hold_level=hold_level,
            target_pitch_deg=target_pitch_deg, pitch_band=pitch_band,
            horizon_distance_m=phys.horizon_m, arrival_angle_deg=phys.arrival_deg, horizon_cue=horizon_cue,
        )
