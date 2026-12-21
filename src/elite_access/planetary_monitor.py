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

from dataclasses import dataclass
import math
import re
import time
from typing import Any

from .flight_monitor import parse_distance_km
from .i18n import pick, t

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

DIVE_SLOPE_ENTER_MIN_DEG = 32.0
DIVE_SLOPE_ENTER_MAX_DEG = 48.0
DIVE_SLOPE_HOLD_MIN_DEG = 25.0
DIVE_SLOPE_HOLD_MAX_DEG = 52.0


def compute_glide_slope_deg(altitude_m: float | None, target_dist_km: float | None) -> float | None:
    """Compute depression angle (deg, 0..90) from ship altitude to a surface target at slant distance."""
    if (altitude_m is None or target_dist_km is None
            or not math.isfinite(altitude_m) or not math.isfinite(target_dist_km)):
        return None
    alt_km = altitude_m / 1000.0
    if alt_km <= 0.5 or target_dist_km <= 0.5:
        return None
    ratio = min(1.0, max(0.0, alt_km / target_dist_km))
    return math.degrees(math.asin(ratio))


@dataclass(frozen=True)
class PlanetaryCueResult:
    alerts: tuple[tuple[str, int, str], ...] = ()
    terrain_ready_chime: bool = False
    hold_level: bool = False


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
        self._drp_climb_announced = False
        self._oc_100k_announced = False
        self._in_dive_corridor = False
        self._last_dive_announce_at = -999.0
        self._last_overhead_warn_at = -999.0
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

    @staticmethod
    def _clean_landing_feedback(raw: Any) -> str:
        if not isinstance(raw, str) or '\0' in raw:
            return ''
        cleaned = ' '.join(raw.split()).strip()
        if not cleaned or cleaned.startswith('$') or cleaned.startswith('&'):
            return ''
        return cleaned

    def update(
        self,
        orbital_snap: Any | None,
        *,
        body_name: str | None = None,
        altitude_m: float | None = None,
        altitude_from_mean_radius: bool = False,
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
    ) -> PlanetaryCueResult:
        if docked or landed:
            self.reset()
            return PlanetaryCueResult()
        orbital_active = bool(orbital_snap is not None and getattr(orbital_snap, 'active', False))
        alt_m = float(altitude_m) if isinstance(altitude_m, (int, float)) and math.isfinite(altitude_m) else None
        if not orbital_active and alt_m is None:
            # Keep _gravity_announced_body across transient HUD dropouts so we never
            # spam gravity briefings; full resets happen on Docked/Landed/LeaveBody/Jump.
            self._reset_flight_state()
            return PlanetaryCueResult()

        now = time.monotonic() if now_mono is None else float(now_mono)
        alerts: list[tuple[str, int, str]] = []
        terrain_chime = False

        if orbital_active:
            pitch_deg = getattr(orbital_snap, 'pitch_deg', None)
            raw_roll = getattr(orbital_snap, 'roll_deg', None)
            roll_deg = (
                float(raw_roll)
                if isinstance(raw_roll, (int, float)) and not isinstance(raw_roll, bool) and math.isfinite(raw_roll)
                else None
            )
            gravity_g = getattr(orbital_snap, 'gravity_g', None)
            lg_shown = bool(getattr(orbital_snap, 'landing_guide_shown', False))
            lg_state = int(getattr(orbital_snap, 'landing_guide_state', 0) or 0)
            suitable = bool(getattr(orbital_snap, 'suitable_terrain', False))
            lg_locked = bool(getattr(orbital_snap, 'landing_locked', False))
            lg_feedback = self._clean_landing_feedback(getattr(orbital_snap, 'landing_feedback', None))
        else:
            pitch_deg = None
            roll_deg = None
            gravity_g = None
            lg_shown = False
            lg_state = 0
            suitable = False
            lg_locked = False
            lg_feedback = ''

        is_inverted = roll_deg is not None and abs(roll_deg) > 90.0
        roll_upright_side = (
            (pick('왼쪽으로', 'left') if roll_deg > 0.0 else pick('오른쪽으로', 'right'))
            if is_inverted
            else ''
        )

        raw_dist = None
        speed_ms = None
        if hud_snap is not None:
            raw_dist = getattr(hud_snap, 'cruise_distance', None) or getattr(hud_snap, 'target_distance', None)
            speed_ms = parse_normal_speed_ms(getattr(hud_snap, 'speed_text', None))
        target_dist_km = parse_distance_km(raw_dist) if raw_dist else None

        compass_in_front = None
        compass_el = None
        if compass_snap is not None and getattr(compass_snap, 'active', False):
            compass_in_front = bool(getattr(compass_snap, 'in_front', False))
            el_v = getattr(compass_snap, 'elevation_deg', None)
            if isinstance(el_v, (int, float)) and math.isfinite(el_v):
                compass_el = float(el_v)

        clean_body = body_name.strip() if isinstance(body_name, str) and body_name.strip() else None
        body_key = clean_body or '__planet__'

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
            self._prev_target_dist_km = target_dist_km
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
            if supercruise and target_dist_km is not None:
                for dm in OC_APPROACH_MILESTONES_KM:
                    if target_dist_km <= dm:
                        self._oc_dist_milestones_hit.add(dm)
            init_slope = compute_glide_slope_deg(alt_m, target_dist_km) if (supercruise and not glide_mode) else None
            init_in_dive = bool(
                supercruise and not glide_mode
                and init_slope is not None and DIVE_SLOPE_ENTER_MIN_DEG <= init_slope <= DIVE_SLOPE_ENTER_MAX_DEG
                and target_dist_km is not None and target_dist_km <= 220.0
                and alt_m is not None and alt_m >= 26_000.0
                and compass_in_front is not False
            )
            self._in_dive_corridor = init_in_dive
            init_hold_level = bool(supercruise and not glide_mode and target_dist_km is not None and not init_in_dive)
            return PlanetaryCueResult(alerts=tuple(alerts), terrain_ready_chime=False, hold_level=init_hold_level)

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
            self._oc_dist_milestones_hit.clear()
            if target_dist_km is not None:
                for dm in OC_APPROACH_MILESTONES_KM:
                    if target_dist_km <= dm:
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
        if not supercruise and not glide_mode:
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

        # 3. Orbital Cruise climb safety, 30km DRP, 100km safe band, occlusion, & exact glide slope timing
        hold_level = False
        if supercruise and not glide_mode:
            slope_deg = compute_glide_slope_deg(alt_m, target_dist_km)
            was_in_dive = self._in_dive_corridor
            if was_in_dive:
                self._in_dive_corridor = bool(
                    slope_deg is not None and DIVE_SLOPE_HOLD_MIN_DEG <= slope_deg <= DIVE_SLOPE_HOLD_MAX_DEG
                    and target_dist_km is not None and target_dist_km <= 240.0
                    and compass_in_front is not False
                )
            else:
                self._in_dive_corridor = bool(
                    slope_deg is not None and DIVE_SLOPE_ENTER_MIN_DEG <= slope_deg <= DIVE_SLOPE_ENTER_MAX_DEG
                    and target_dist_km is not None and target_dist_km <= 220.0
                    and alt_m is not None and alt_m >= 26_000.0
                    and compass_in_front is not False
                )
            hold_level = bool(target_dist_km is not None and not self._in_dive_corridor)
            far_target = (target_dist_km is None or (slope_deg is None or slope_deg < 28.0))
            if alt_m is not None:
                # Climbing out from planet: warn if leveling off too early below 35km DRP!
                if (far_target and alt_m < 35_000.0 and pitch_deg is not None and pitch_deg < 15.0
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
                    alerts.append((
                        pick(
                            '고도 100킬로미터 궤도 진입 완료. 피치를 수평에서 위 5도로 유지하며 목표 방향으로 이동하세요',
                            'Reached 100 kilometer orbital altitude. Hold pitch level to 5 degrees up toward target',
                        ),
                        FOCUS,
                        'planet:oc_ready',
                    ))

            # Target occluded behind planet curve (> 280km away & below horizon)
            if (verbosity != 'quiet' and alt_m is not None and alt_m >= 35_000.0
                    and target_dist_km is not None and target_dist_km > 280.0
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

            # Exact glide dive corridor entry (32..48 deg depression angle -> lands 5..10km over port!)
            if self._in_dive_corridor and not was_in_dive and (now - self._last_dive_announce_at) >= 15.0:
                self._last_dive_announce_at = now
                target_pitch = max(30, min(42, int(round(slope_deg or 35.0))))
                if is_inverted:
                    dive_msg = t(
                        '지금 하강 시작! 목표 {dist}킬로미터, 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 피치 아래 {pitch}도로 내려가세요',
                        'Start descent now! Target {dist} kilometers, ship inverted, roll {side} upright first, then pitch down {pitch} degrees',
                        dist=int(round(target_dist_km)), pitch=target_pitch, side=roll_upright_side,
                    )
                else:
                    dive_msg = t(
                        '지금 하강 시작! 목표 {dist}킬로미터, 피치 아래 {pitch}도로 내려가세요',
                        'Start descent now! Target {dist} kilometers, pitch down {pitch} degrees',
                        dist=int(round(target_dist_km)), pitch=target_pitch,
                    )
                alerts.append((dive_msg, FOCUS + 10, 'planet:glide_window'))
            elif (not self._in_dive_corridor and slope_deg is not None and slope_deg > DIVE_SLOPE_HOLD_MAX_DEG
                  and alt_m is not None and 30_000.0 <= alt_m <= 250_000.0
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
            elif (not self._in_dive_corridor and verbosity != 'quiet'
                  and alt_m is not None and alt_m >= 30_000.0
                  and target_dist_km is not None and prev_dist_km is not None
                  and target_dist_km < prev_dist_km and compass_in_front is not False):
                for dm in reversed(OC_APPROACH_MILESTONES_KM):
                    if dm not in self._oc_dist_milestones_hit and prev_dist_km > dm >= target_dist_km:
                        for passed in OC_APPROACH_MILESTONES_KM:
                            if passed >= dm:
                                self._oc_dist_milestones_hit.add(passed)
                        if slope_deg is not None and slope_deg >= 24.0:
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
        else:
            self._in_dive_corridor = False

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
            dist_txt = _fmt_dist(target_dist_km)
            if target_dist_km is None or target_dist_km <= 30.0:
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
        rod_danger = bool(
            orbital_active
            and getattr(orbital_snap, 'rate_of_descent_shown', False)
            and getattr(orbital_snap, 'rate_of_descent_danger', False)
        )
        if rod_danger:
            if prev_alt is not None and alt_m is not None and alt_m > prev_alt:
                rod_danger = False
            elif self._observed_descent_mps is not None and self._observed_descent_mps < 8.0:
                rod_danger = False
            elif (self._observed_descent_mps is None
                  and self._alt_ref_m is not None
                  and alt_m is not None
                  and alt_m >= self._alt_ref_m - 1.0):
                rod_danger = False
            elif (pitch_deg is not None and pitch_deg >= 15.0
                  and (self._observed_descent_mps is None or self._observed_descent_mps < 15.0)):
                rod_danger = False
        if not supercruise and not glide_mode and rod_danger and (now - self._last_rod_warn_at) >= 4.5:
            self._last_rod_warn_at = now
            if is_inverted:
                rod_msg = t(
                    '하강 속도가 너무 빠릅니다, 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 R 키로 수직 상승 감속하세요',
                    'Excessive descent rate, ship inverted, roll {side} upright first, then hold R for upward vertical thrusters',
                    side=roll_upright_side,
                )
            else:
                rod_msg = pick(
                    '하강 속도가 너무 빠릅니다, R 키로 수직 상승 감속하세요',
                    'Excessive descent rate, hold R for upward vertical thrusters',
                )
            alerts.append((rod_msg, CRITICAL, 'planet:rate_of_descent'))

        if not supercruise and not glide_mode and not altitude_from_mean_radius and alt_m is not None:
            if (alt_m <= 350.0 and pitch_deg is not None and pitch_deg <= -10.0
                    and speed_ms is not None and speed_ms >= 35.0
                    and (now - self._last_pullup_warn_at) >= 5.0):
                self._last_pullup_warn_at = now
                if is_inverted:
                    pullup_msg = t(
                        '저고도 하강 주의! 고도 {alt}미터, 기체 뒤집힘, 먼저 {side} 롤해 정자세로 세운 뒤 기수를 올리세요',
                        'Low altitude descent warning! Altitude {alt} meters, ship inverted, roll {side} upright first, then pull up',
                        alt=max(0, int(round(alt_m))), side=roll_upright_side,
                    )
                else:
                    pullup_msg = t(
                        '저고도 하강 주의! 고도 {alt}미터, 기수를 올리세요',
                        'Low altitude descent warning! Altitude {alt} meters, pull up',
                        alt=max(0, int(round(alt_m))),
                    )
                alerts.append((pullup_msg, CRITICAL, 'planet:pull_up'))
            elif prev_alt is not None and alt_m < prev_alt and verbosity != 'quiet':
                thresholds = GPWS_LANDING_THRESHOLDS_M if (landing_gear or lg_shown) else GPWS_CRUISE_THRESHOLDS_M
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

        # 7. Manual surface landingGuide transitions + flat-terrain chime
        if lg_shown:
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
            if lg_feedback:
                if eff_state == 1:
                    fb_prio = FOCUS + 10
                elif eff_state in (2, 4, 5):
                    fb_prio = WARNING
                else:
                    fb_prio = FOCUS
                if lg_feedback != self._prev_lg_feedback or not self._prev_lg_shown:
                    if cooldown_ok or fb_prio >= WARNING:
                        if verbosity != 'quiet' or fb_prio >= WARNING:
                            self._last_lg_announce_at = now
                            alerts.append((lg_feedback, fb_prio, 'planet:landing_guide'))
                        self._prev_lg_shown = True
                        self._prev_lg_state = eff_state
                        self._prev_lg_feedback = lg_feedback
                else:
                    self._prev_lg_shown = True
                    self._prev_lg_state = eff_state
            else:
                state_msg: tuple[str, int] | None = None
                if eff_state == 1:
                    state_msg = (
                        pick(
                            '착륙 가능 지형, 수평 정렬 완료, F 키로 천천히 하강하세요',
                            'Suitable terrain, ship aligned, hold F to descend slowly',
                        ),
                        FOCUS + 10,
                    )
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
                        self._prev_lg_shown = True
                        self._prev_lg_state = eff_state
                        self._prev_lg_feedback = None
                else:
                    self._prev_lg_shown = True
                    self._prev_lg_feedback = None
        elif orbital_active:
            self._prev_lg_shown = False
            self._prev_lg_state = None
            self._prev_lg_feedback = None
            self._prev_suitable = False

        self._prev_alt_m = alt_m
        self._prev_target_dist_km = target_dist_km
        self._prev_mass_locked = mass_locked
        self._prev_supercruise = supercruise
        self._prev_glide = glide_mode

        return PlanetaryCueResult(alerts=tuple(alerts), terrain_ready_chime=terrain_chime, hold_level=hold_level)
