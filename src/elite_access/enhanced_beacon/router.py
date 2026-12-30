"""Speed/TTC-scaled continuous potential-field collider soundscape & safe-flow router."""
from __future__ import annotations

import math
import time
from typing import Any

from ..star_avoidance import is_safe_fuel_scooping
from .body_approach import evaluate_collider_triggers, resolve_intentional_body_lock
from .geometry import (
    apply_single_collider_clamps,
    build_solution_from_safety_decision,
    build_transition_record,
    compute_supercruise_collider_gain_pitch,
    resolve_committed_tangent,
    slew_unit_vec,
    thread_straddling_gap,
    update_thermal_escape_latch,
)
from .models import (
    ColliderPoint,
    GuidedBeaconSolution,
    MAX_COLLIDER_EMITTERS,
    MIN_BEACON_DUCK_SCALE,
    _angles_from_unit_vec,
    _clone_compass_snapshot,
    _dot3,
    _is_finite_number,
    _norm3,
    parse_speed_lookahead_scale,
    ship_local_linear_velocity,
)
from .ring_guide import RingGuide
from .ring_speech import apply_ring_detour_to_solution

_MAX_TRANSITION_EVENTS = 8


class EnhancedBeaconRouter:
    """Speed/TTC-scaled continuous potential-field collider soundscape & safe-flow router."""

    def __init__(self, *, max_colliders: int = MAX_COLLIDER_EMITTERS) -> None:
        self._max_colliders = max(1, min(6, int(max_colliders)))
        self._ring_guide = RingGuide()
        self.reset()

    def reset(self) -> None:
        self._ring_guide.reset()
        self._detour_active = False
        self._detour_kind: str | None = None
        self._clear_since_mono: float | None = None
        self._last_path_clear_mono: float = -1e9
        self._last_detour_enter_mono: float = -1e9
        self._committed_tangent: tuple[float, float, float] | None = None
        self._opposite_side_since_mono: float | None = None
        self._smoothed_vec: tuple[float, float, float] | None = None
        self._prev_primary_dist: float | None = None
        self._prev_eval_mono: float | None = None
        self._closing_boost = 1.0
        self._last_compass_key: tuple[str, str] | None = None
        self._thermal_escape_latched: bool = False
        self._arrival_detour_latched: bool = False
        self._last_intentional_approach_mono: float = -1e9
        self._transition_events: list[dict[str, Any]] = []

    @property
    def leading_around(self) -> bool:
        """Whether a detour around a star or obstacle is currently active."""
        return self._detour_active

    @property
    def detour_kind(self) -> str | None:
        """Active detour category ('hazard_star', 'planet_body', 'normal_obstacle') or None."""
        return self._detour_kind if self._detour_active else None

    def pop_transition_events(self) -> list[dict[str, Any]]:
        """Drain compact state-transition diagnostics emitted during evaluate()."""
        if not self._transition_events:
            return []
        events = list(self._transition_events)
        self._transition_events.clear()
        return events

    def _emit_transition(self, event: str, **kwargs: Any) -> None:
        self._transition_events.append(build_transition_record(event, **kwargs))
        if len(self._transition_events) > _MAX_TRANSITION_EVENTS:
            del self._transition_events[:-_MAX_TRANSITION_EVENTS]

    def _extract_supercruise_colliders(
        self,
        radar_snap: Any,
        *,
        lookahead_scale: float,
        suppress_planet_body: bool,
        body_is_planet: bool,
        recent_jump_arrival: bool,
        near_star: bool = False,
        impact: bool,
        hot_now: bool,
        safe_scooping: bool,
        obscured_armed: bool,
        dest_vec: tuple[float, float, float] | None,
        dest_is_primary_star: bool = False,
        locked_body_kind: str | None = None,
        now_mono: float,
    ) -> list[ColliderPoint]:
        if radar_snap is None or not getattr(radar_snap, 'visible', False):
            self._prev_primary_dist = None
            self._closing_boost = 1.0
            return []
        spheres = tuple(getattr(radar_snap, 'spheres', ()) or ())
        if not spheres:
            self._prev_primary_dist = None
            self._closing_boost = 1.0
            return []

        # Track closing rate on the closest sphere to dynamically expand lookahead (TTC braking).
        primary = getattr(radar_snap, 'primary_body', None)
        if primary is not None:
            raw_pdist = getattr(primary, 'distance_norm', 0.0)
            pdist = float(raw_pdist) if _is_finite_number(raw_pdist) else 0.0
            if (
                self._prev_primary_dist is not None
                and self._prev_eval_mono is not None
                and 0.04 <= (now_mono - self._prev_eval_mono) <= 2.0
            ):
                dt = now_mono - self._prev_eval_mono
                rate = (self._prev_primary_dist - pdist) / dt  # > 0 means closing
                if rate > 0.05:
                    target_boost = min(1.65, 1.0 + rate * 0.45)
                else:
                    target_boost = 1.0
                self._closing_boost += (target_boost - self._closing_boost) * 0.35
            self._prev_primary_dist = pdist
        else:
            self._prev_primary_dist = None
            self._closing_boost = 1.0

        eff_lookahead = min(2.8, lookahead_scale * self._closing_boost)
        out: list[ColliderPoint] = []
        for idx, sp in enumerate(spheres):
            rx = getattr(sp, 'x', 0.0)
            ry = getattr(sp, 'y', 0.0)  # radar +Y = Up
            rz = getattr(sp, 'z', 0.0)  # radar +Z = Forward
            if not (_is_finite_number(rx) and _is_finite_number(ry) and _is_finite_number(rz)):
                continue
            rx_f, ry_f, rz_f = float(rx), float(ry), float(rz)
            raw_dist = getattr(sp, 'distance_norm', 0.0)
            dist = (
                float(raw_dist)
                if (_is_finite_number(raw_dist) and float(raw_dist) > 0.0)
                else math.sqrt(rx_f * rx_f + ry_f * ry_f + rz_f * rz_f)
            )
            if not math.isfinite(dist) or dist < 1e-4:
                continue
            raw_rad = getattr(sp, 'radius', 0.0)
            rad = max(0.0, float(raw_rad)) if _is_finite_number(raw_rad) else 0.0
            is_hazard = bool(getattr(sp, 'is_hazard', False))
            raw_bcls = getattr(sp, 'body_class', 'unknown')
            body_class = raw_bcls.strip().casefold() if isinstance(raw_bcls, str) and raw_bcls.strip() else 'unknown'
            # Filter out far-away background point bodies unless hazard, hot/scooping, obscured, or IMPACT.
            ang_ratio = min(0.99, rad / max(dist, 1e-4))
            primary_emergency = bool((hot_now or obscured_armed or impact) and sp is primary)
            if not is_hazard and not primary_emergency:
                if rad < 0.015 or ang_ratio < 0.045:
                    continue

            # Convert radar (Right, Up, Forward) -> Synthizer Z-up (Right, Forward, Up)
            pos_unit = _norm3((rx_f, rz_f, ry_f))
            off_axis_deg = math.degrees(math.acos(max(-1.0, min(1.0, pos_unit[1]))))
            low_far_side = bool(
                not is_hazard and not hot_now
                and (ang_ratio < 0.048 or (ang_ratio < 0.065 and off_axis_deg >= 85.0))
            )
            is_arrival_star = bool(
                sp is primary
                and body_class in ('star', 'unknown')
                and not body_is_planet
                and not suppress_planet_body
                and not low_far_side
                and (recent_jump_arrival or near_star)
            )
            self_star_match = bool(
                (dest_is_primary_star or locked_body_kind == 'star')
                and (sp is primary or locked_body_kind == 'star')
                and body_class in ('star', 'unknown')
                and not body_is_planet
                and not suppress_planet_body
                and (dest_vec is None or _dot3(dest_vec, pos_unit) > 0.7)
            )
            if body_class in ('planet', 'moon', 'other_celestial'):
                kind = 'planet_body'
            elif body_class == 'star':
                kind = 'hazard_star'
            else:
                kind = (
                    'hazard_star'
                    if (
                        is_hazard
                        or is_arrival_star
                        or self_star_match
                        or (hot_now and sp is primary and not body_is_planet)
                        or (safe_scooping and sp is primary and not body_is_planet)
                    )
                    else 'planet_body'
                )
            ang_rad_deg = math.degrees(math.asin(ang_ratio))
            if ang_rad_deg < 6.0 and (is_hazard or primary_emergency):
                ang_rad_deg = 6.0

            # If landing on this planet and target is in front, do not treat destination planet as repulsive.
            if kind == 'planet_body' and suppress_planet_body and not obscured_armed and not impact:
                if dest_vec is None or _dot3(dest_vec, pos_unit) > 0.35:
                    continue

            clearance = max(0.0, dist - rad * (1.8 if kind == 'hazard_star' else 1.15))
            prox_horizon = (4.2 if kind == 'hazard_star' else 1.65) * min(1.85, eff_lookahead)
            proximity_score = max(0.0, min(1.0, 1.0 - (clearance / prox_horizon)))
            angular_score = max(0.0, min(1.0, (ang_ratio * min(1.85, eff_lookahead) - 0.06) / 0.26))
            front_weight = max(0.0, min(1.0, (pos_unit[1] + 0.35) / 1.15))

            occludes_dest = False
            skip_self_occ = bool(
                (dest_is_primary_star and kind == 'hazard_star')
                or (
                    dest_vec is not None and _dot3(dest_vec, pos_unit) >= 0.70
                    and ((locked_body_kind == 'star' and kind == 'hazard_star')
                         or (locked_body_kind == 'planet' and kind == 'planet_body'))
                )
            )
            if dest_vec is not None and not skip_self_occ and (ang_ratio >= 0.065 or is_hazard or primary_emergency):
                same_or_front = (
                    pos_unit[1] > (-0.45 if kind == 'hazard_star' else 0.05)
                    or (dest_vec[1] < 0.0 and pos_unit[1] <= 0.05)
                )
                if same_or_front:
                    dest_ang = math.degrees(math.acos(max(-1.0, min(1.0, _dot3(dest_vec, pos_unit)))))
                    cone_scale = min(1.45, 0.90 + 0.22 * eff_lookahead)
                    excl_rad = ang_rad_deg * (2.0 if kind == 'hazard_star' else 1.25)
                    inflated_deg = excl_rad + (16.0 if kind == 'hazard_star' else 11.0) * cone_scale
                    occludes_dest = dest_ang <= inflated_deg

            near_presence = max(proximity_score, angular_score)
            threat = max(proximity_score * front_weight, angular_score * front_weight)
            star_floor_active = bool(
                is_hazard
                or (
                    kind == 'hazard_star'
                    and (ang_ratio >= 0.065 or (is_arrival_star and ang_ratio >= 0.055))
                )
            )
            if star_floor_active:
                threat = max(threat, min(1.0, (0.45 + 0.55 * near_presence) * max(0.43, front_weight)))
            if hot_now and sp is primary:
                threat = max(threat, 0.78 if pos_unit[1] > -0.65 else 0.42)
            if impact and sp is primary and pos_unit[1] > -0.2:
                threat = max(threat, 0.90)
            if occludes_dest:
                threat = max(threat, 0.55)
            if obscured_armed and sp is primary and pos_unit[1] > -0.1:
                threat = max(threat, 0.72)

            if pos_unit[1] <= -0.25 and not occludes_dest and not (hot_now and sp is primary) and not (impact and sp is primary):
                if star_floor_active:
                    rear_t = max(0.0, min(1.0, (-pos_unit[1] - 0.25) / 0.75))
                    rear_scale = 1.0 - 0.28 * rear_t
                    threat = max(threat * rear_scale, 0.19 + 0.10 * near_presence * (1.0 - 0.4 * rear_t))
                else:
                    threat *= 0.25

            if safe_scooping and kind == 'hazard_star':
                threat = min(max(threat, 0.22 if sp is primary else threat), 0.28)
            elif threat < 0.18:
                continue

            gain, pitch_bend = compute_supercruise_collider_gain_pitch(threat, safe_scooping=safe_scooping, kind=kind)
            out.append(ColliderPoint(
                collider_id=f'sc:{kind}:{idx}',
                kind=kind,
                position_unit=pos_unit,
                gain=round(gain, 3),
                pitch_bend=round(pitch_bend, 3),
                threat=round(min(1.0, threat), 3),
                angular_radius_deg=round(ang_rad_deg, 2),
                off_axis_deg=round(off_axis_deg, 2),
                distance_metric=round(dist, 4),
                is_hazard=is_hazard,
            ))
        out.sort(key=lambda c: (-c.threat, c.distance_metric))
        return out[:self._max_colliders]

    def _extract_normal_colliders(
        self,
        collision_snap: Any,
        radar_snap: Any,
        *,
        lookahead_scale: float,
        speed_mps: float | None,
        local_velocity_mps: tuple[float, float, float] | None = None,
        overheating: bool,
        scooping: bool,
        now_mono: float,
    ) -> list[ColliderPoint]:
        out: list[ColliderPoint] = []
        if collision_snap is not None:
            impact_state = int(getattr(collision_snap, 'impact_state', 0) or 0)
            prox_state = int(getattr(collision_snap, 'proximity_state', 0) or 0)
            imp_ruf = getattr(collision_snap, 'impact_local_ruf', None)
            esc_ruf = getattr(collision_snap, 'escape_local_ruf', None)
            dist_m = getattr(collision_snap, 'impact_distance_m', None)
            has_dist = _is_finite_number(dist_m) and float(dist_m) > 0.0

            if impact_state in (1, 2) or prox_state >= 1:
                if (
                    isinstance(imp_ruf, tuple)
                    and len(imp_ruf) == 3
                    and all(_is_finite_number(x) for x in imp_ruf)
                    and math.sqrt(imp_ruf[0] ** 2 + imp_ruf[1] ** 2 + imp_ruf[2] ** 2) > 0.05
                ):
                    pos_unit = _norm3((imp_ruf[0], imp_ruf[2], imp_ruf[1]))
                elif (
                    isinstance(esc_ruf, tuple)
                    and len(esc_ruf) == 3
                    and all(_is_finite_number(x) for x in esc_ruf)
                ):
                    pos_unit = _norm3((-esc_ruf[0], max(0.35, -esc_ruf[2]), -esc_ruf[1]))
                else:
                    pos_unit = (0.0, 1.0, 0.0)

                esc_hint: tuple[float, float, float] | None = None
                if (
                    isinstance(esc_ruf, tuple)
                    and len(esc_ruf) == 3
                    and all(_is_finite_number(x) for x in esc_ruf)
                    and math.sqrt(esc_ruf[0] ** 2 + esc_ruf[1] ** 2 + esc_ruf[2] ** 2) > 0.1
                ):
                    esc_hint = _norm3((esc_ruf[0], max(0.0, esc_ruf[2]), esc_ruf[1]))

                spd = max(25.0, float(speed_mps or 0.0))
                if has_dist:
                    closing_mps: float | None = None
                    if local_velocity_mps is not None:
                        closing_mps = _dot3(local_velocity_mps, pos_unit)
                    if closing_mps is not None and closing_mps > 5.0:
                        eff_spd = max(closing_mps, 0.5 * spd)
                    else:
                        eff_spd = spd
                    ttc_s = float(dist_m) / max(15.0, eff_spd)
                    ttc_threat = max(0.0, min(1.0, 1.0 - (ttc_s / (5.5 * lookahead_scale))))
                    if closing_mps is not None and closing_mps < -5.0 and impact_state < 2:
                        ttc_threat *= 0.35
                    dist_threat = max(0.0, min(1.0, 1.0 - (float(dist_m) / (140.0 * lookahead_scale))))
                    threat = max(ttc_threat, dist_threat)
                    if impact_state >= 2:
                        threat = max(threat, 0.80)
                    elif impact_state == 1:
                        threat = max(threat, 0.48)
                else:
                    threat = 0.82 if impact_state >= 2 else (0.55 if impact_state == 1 else (0.45 if prox_state >= 2 else 0.28))

                off_deg = math.degrees(math.acos(max(-1.0, min(1.0, pos_unit[1]))))
                gain = max(0.50, min(1.0, 0.52 + 0.48 * (threat ** 0.65)))
                pitch_bend = max(0.94, min(1.16, 0.96 + 0.16 * threat))
                out.append(ColliderPoint(
                    collider_id='ns:obstacle:0',
                    kind='normal_obstacle',
                    position_unit=pos_unit,
                    gain=round(gain, 3),
                    pitch_bend=round(pitch_bend, 3),
                    threat=round(min(1.0, threat), 3),
                    angular_radius_deg=24.0 if impact_state >= 2 else 18.0,
                    off_axis_deg=round(off_deg, 2),
                    distance_metric=round(float(dist_m), 1) if has_dist else 50.0,
                    escape_hint_unit=esc_hint,
                ))

        if (overheating or scooping) and radar_snap is not None and getattr(radar_snap, 'visible', False):
            sc_hot = self._extract_supercruise_colliders(
                radar_snap,
                lookahead_scale=1.0,
                suppress_planet_body=True,
                body_is_planet=False,
                recent_jump_arrival=False,
                impact=False,
                hot_now=True,
                safe_scooping=False,
                obscured_armed=False,
                dest_vec=None,
                now_mono=now_mono,
            )
            for c in sc_hot:
                if c.kind == 'hazard_star':
                    out.append(c)

        out.sort(key=lambda c: (-c.threat, c.distance_metric))
        return out[:self._max_colliders]

    def evaluate(
        self,
        compass_snap: Any | None,
        *,
        radar_snap: Any | None = None,
        collision_snap: Any | None = None,
        supercruise: bool = False,
        speed_text: str | None = None,
        speed_ms: float | None = None,
        speed_ms_native: float | None = None,
        ship_physics: Any | None = None,
        nav_target: Any | None = None,
        landing_approach: bool = False,
        body_is_planet: bool = False,
        recent_jump_arrival: bool = False,
        near_star: bool = False,
        impact: bool = False,
        overheating: bool = False,
        scooping: bool = False,
        heat_pct: float | None = None,
        obscured_armed: bool = False,
        dest_is_primary_star: bool = False,
        same_body_dest: bool = False,
        arrival_auto_active: bool | None = None,
        sco_active: bool = False,
        safety_decision: Any = None,
        safety_situation: Any = None,
        nearby_rings: tuple[Any, ...] = (), nearby_bodies: tuple[Any, ...] = (),
        body_physics: Any | None = None, ring_bypass: bool = False,
        now_mono: float | None = None,
    ) -> GuidedBeaconSolution:
        """Compute live 3D collider soundscape points and speed/TTC-scaled safe guide vector."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        prev_eval_mono = self._prev_eval_mono
        dt_s = (
            (now - prev_eval_mono)
            if (prev_eval_mono is not None and now >= prev_eval_mono)
            else 0.05
        )
        eff_native_speed = speed_ms_native
        if eff_native_speed is None and ship_physics is not None:
            phys_spd = getattr(ship_physics, 'speed_m_s', None)
            if _is_finite_number(phys_spd) and float(phys_spd) >= 0.0 and not supercruise:
                eff_native_speed = float(phys_spd)
        lookahead_scale, parsed_mps = parse_speed_lookahead_scale(
            speed_text,
            supercruise=supercruise,
            speed_ms_fallback=speed_ms,
            speed_ms_native=eff_native_speed,
            sco_active=sco_active,
        )
        local_vel = ship_local_linear_velocity(ship_physics) if not supercruise else None
        has_native_tele = bool(eff_native_speed is not None or ship_physics is not None or nav_target is not None)
        safe_disengage_now = bool(supercruise and nav_target is not None and getattr(nav_target, 'safe_disengage_ready', False))
        speed_too_fast_now = bool(supercruise and nav_target is not None and getattr(nav_target, 'speed_too_fast', False))
        raw_nav_dist = getattr(nav_target, 'best_distance_m', None) if nav_target is not None else None
        raw_nav_eta = getattr(nav_target, 'eta_seconds', None) if nav_target is not None else None
        nav_dist_now = float(raw_nav_dist) if _is_finite_number(raw_nav_dist) else None
        nav_eta_now = float(raw_nav_eta) if _is_finite_number(raw_nav_eta) else None
        suppress_planet_now = bool(
            landing_approach
            or (
                supercruise
                and nav_target is not None
                and getattr(nav_target, 'distance_in_range', False)
                and not impact
            )
        )

        has_dest = bool(compass_snap is not None and getattr(compass_snap, 'active', False))
        dest_vec: tuple[float, float, float] | None = None
        compass_key: tuple[str, str] | None = None
        if has_dest:
            compass_key = (
                str(getattr(compass_snap, 'source', 'compass') or 'compass'),
                str(getattr(compass_snap, 'target_name', '') or ''),
            )
            if self._last_compass_key is not None and self._last_compass_key != compass_key:
                self._smoothed_vec = None
            raw_v = getattr(compass_snap, 'vector', (0.0, 1.0, 0.0))
            if isinstance(raw_v, (tuple, list)) and len(raw_v) == 3 and all(_is_finite_number(c) for c in raw_v):
                dest_vec = _norm3((float(raw_v[0]), float(raw_v[1]), float(raw_v[2])))
            else:
                dest_vec = (0.0, 1.0, 0.0)
        self._last_compass_key = compass_key

        safe_scooping = is_safe_fuel_scooping(
            supercruise=supercruise,
            scooping=scooping,
            overheating=overheating,
            heat_pct=heat_pct,
            impact=impact,
            obscured=obscured_armed,
        )
        prev_thermal_latched = self._thermal_escape_latched
        self._thermal_escape_latched = update_thermal_escape_latch(
            self._thermal_escape_latched,
            supercruise=supercruise,
            safe_scooping=safe_scooping,
            overheating=overheating,
            scooping=scooping,
            heat_pct=heat_pct,
        )
        hot_now = self._thermal_escape_latched
        if not supercruise or safe_scooping or body_is_planet or suppress_planet_now:
            self._arrival_detour_latched = False
        effective_recent_jump = bool(recent_jump_arrival or self._arrival_detour_latched)

        if supercruise:
            locked_body_kind = resolve_intentional_body_lock(
                supercruise=supercruise, compass_snap=compass_snap, nav_target=nav_target,
                dest_is_primary_star=dest_is_primary_star, same_body_dest=same_body_dest,
                body_is_planet=body_is_planet, recent_jump_arrival=recent_jump_arrival,
                obscured_armed=obscured_armed, arrival_auto_active=arrival_auto_active,
            )
            colliders = self._extract_supercruise_colliders(
                radar_snap,
                lookahead_scale=lookahead_scale,
                suppress_planet_body=suppress_planet_now,
                body_is_planet=body_is_planet,
                recent_jump_arrival=effective_recent_jump,
                near_star=near_star,
                impact=impact,
                hot_now=hot_now,
                safe_scooping=safe_scooping,
                obscured_armed=obscured_armed,
                dest_vec=dest_vec,
                dest_is_primary_star=dest_is_primary_star,
                locked_body_kind=locked_body_kind,
                now_mono=now,
            )
            if not any(c.kind == 'hazard_star' for c in colliders):
                self._arrival_detour_latched = False
                effective_recent_jump = bool(recent_jump_arrival)
        else:
            locked_body_kind = None
            self._arrival_detour_latched = False
            colliders = self._extract_normal_colliders(
                collision_snap,
                radar_snap,
                lookahead_scale=lookahead_scale,
                speed_mps=parsed_mps,
                local_velocity_mps=local_vel,
                overheating=overheating,
                scooping=scooping,
                now_mono=now,
            )
        self._prev_eval_mono = now

        max_threat = max((c.threat for c in colliders), default=0.0)
        if max_threat <= 0.05:
            duck_scale = 1.0
        else:
            duck_scale = max(MIN_BEACON_DUCK_SCALE, min(1.0, 1.0 - 0.42 * (max_threat ** 0.72)))

        primary_pos = colliders[0].position_unit if colliders else None
        primary_off_axis = colliders[0].off_axis_deg if colliders else None

        base_goal = dest_vec if dest_vec is not None else (0.0, 1.0, 0.0)
        if safety_decision is not None and supercruise:
            return build_solution_from_safety_decision(
                self,
                compass_snap=compass_snap,
                base_goal=base_goal,
                has_dest=has_dest,
                colliders=colliders,
                safety_decision=safety_decision,
                safety_situation=safety_situation,
                lookahead_scale=lookahead_scale,
                has_native_tele=has_native_tele,
                safe_disengage_now=safe_disengage_now,
                speed_too_fast_now=speed_too_fast_now,
                nav_dist_now=nav_dist_now,
                nav_eta_now=nav_eta_now,
                heat_pct=heat_pct, recent_jump_arrival=recent_jump_arrival, now=now,
                nearby_rings=nearby_rings, nearby_bodies=nearby_bodies,
                body_physics=body_physics, ring_bypass=ring_bypass,
            )
        has_left_col = any(c.position_unit[0] < -0.18 for c in colliders)
        has_right_col = any(c.position_unit[0] > 0.18 for c in colliders)
        straddling_pair = (len(colliders) >= 2 and has_left_col and has_right_col)
        holding_detour = bool(self._detour_active)
        thermal_escape_active = False
        repulse_x = 0.0
        repulse_y = 0.0
        repulse_z = 0.0
        detour_needed = False
        dominant_kind: str | None = None
        dominant_weight = 0.0
        primary_arc_min_deg: float | None = None
        side_switched = False
        intentional_body_approach_seen = False
        self_body_override_active = False
        ultra_close_escape_active = False
        detour_reason: str | None = None

        for c_idx, c in enumerate(colliders):
            trig = evaluate_collider_triggers(
                c, c_idx=c_idx, base_goal=base_goal, dest_vec=dest_vec,
                locked_body_kind=locked_body_kind, dest_is_primary_star=dest_is_primary_star,
                supercruise=supercruise, lookahead_scale=lookahead_scale,
                straddling_pair=straddling_pair, hot_now=hot_now,
                prev_thermal_latched=prev_thermal_latched, safe_scooping=safe_scooping,
                suppress_planet_now=suppress_planet_now, impact=impact,
                effective_recent_jump=effective_recent_jump, obscured_armed=obscured_armed,
                holding_detour=holding_detour, detour_kind=self._detour_kind,
            )
            if c_idx == 0 and trig['arc_min_deg'] is not None:
                primary_arc_min_deg = trig['arc_min_deg']
            if not trig['triggered']:
                if trig['intentional_self_col']:
                    intentional_body_approach_seen = True
                continue

            detour_needed = True
            obs = c.position_unit
            thermal_override = bool(trig['thermal_override'])
            if trig['intentional_self_col']:
                self_body_override_active = True
            if trig['ultra_close_override']:
                ultra_close_escape_active = True
            if thermal_override:
                thermal_escape_active = True
            r_col = trig['reason']
            if r_col == 'impact' or (r_col == 'thermal' and detour_reason != 'impact') or (
                r_col == 'ultra_close' and detour_reason not in ('impact', 'thermal')
            ):
                detour_reason = r_col
            weight = float(trig['weight'])
            if weight > dominant_weight:
                dominant_weight = weight
                dominant_kind = c.kind

            if c.escape_hint_unit is not None:
                tangent = c.escape_hint_unit
            else:
                tangent, next_opp_since, switched = resolve_committed_tangent(
                    ((0.0, 1.0, 0.0) if trig['self_col_no_goal'] else base_goal),
                    obs,
                    committed_tangent=(self._committed_tangent if c_idx == 0 else None),
                    smoothed_vec=self._smoothed_vec,
                    opposite_since_mono=(self._opposite_side_since_mono if c_idx == 0 else None),
                    now_mono=now,
                    detour_active=holding_detour,
                )
                if c_idx == 0:
                    self._committed_tangent = tangent
                    self._opposite_side_since_mono = next_opp_since
                    if switched:
                        side_switched = True

            if thermal_override:
                rep_vec = _norm3((
                    tangent[0] * 0.68 - obs[0] * 0.72,
                    tangent[1] * 0.68 - obs[1] * 0.72,
                    tangent[2] * 0.68 - obs[2] * 0.72,
                ))
            else:
                radial_y = -obs[1] * (0.35 if trig['ang_to_nose'] < 22.0 else 0.12)
                rep_vec = _norm3((
                    tangent[0] * 0.90 - obs[0] * 0.30,
                    tangent[1] * 0.90 + radial_y,
                    tangent[2] * 0.90 - obs[2] * 0.30,
                ))
            repulse_x += rep_vec[0] * weight
            repulse_y += rep_vec[1] * weight
            repulse_z += rep_vec[2] * weight

        was_ring_detour = bool(self._detour_active and self._detour_kind == 'ring_approach')
        was_detour = self._detour_active
        detour_entered = False
        path_just_cleared = False
        detour_alert_chime = False
        was_recent_intentional = (now - self._last_intentional_approach_mono) <= 2.0

        if detour_needed:
            self._clear_since_mono = None
            self._detour_active = True
            self._detour_kind = dominant_kind or self._detour_kind
            if supercruise and recent_jump_arrival and self._detour_kind == 'hazard_star':
                self._arrival_detour_latched = True
            if not was_detour and (now - self._last_detour_enter_mono) >= 3.0:
                detour_entered = True
                self._last_detour_enter_mono = now
            unlocked_handoff = bool(detour_entered and not has_dest and was_recent_intentional and detour_reason is None)
            if unlocked_handoff:
                detour_reason = 'unlocked_handoff'
            detour_alert_chime = bool(detour_entered and (self_body_override_active or unlocked_handoff))
            if detour_entered:
                self._last_intentional_approach_mono = -1e9
            self_body_detour = bool((dest_is_primary_star and dominant_kind == 'hazard_star') or self_body_override_active)
            steer_goal = (0.0, 1.0, 0.0) if self_body_detour else base_goal
            attract_w = 0.20 if thermal_escape_active else (0.25 if (not has_dest or self_body_detour) else 1.0)
            raw_guided = _norm3((
                steer_goal[0] * attract_w + repulse_x,
                steer_goal[1] * attract_w + repulse_y,
                steer_goal[2] * attract_w + repulse_z,
            ))
            if straddling_pair:
                raw_guided = thread_straddling_gap(raw_guided, base_goal, colliders)
            else:
                raw_guided = apply_single_collider_clamps(
                    raw_guided, colliders, safe_scooping=safe_scooping,
                    thermal_escape_active=thermal_escape_active,
                    effective_recent_jump=effective_recent_jump,
                    committed_tangent=self._committed_tangent,
                    ultra_close_escape=ultra_close_escape_active,
                )
        else:
            detour_reason = None
            if was_detour and not was_ring_detour:
                if safe_scooping and self._detour_kind == 'hazard_star':
                    self._detour_active = False
                    self._detour_kind = None
                    self._committed_tangent = None
                    self._opposite_side_since_mono = None
                    self._arrival_detour_latched = False
                    self._clear_since_mono = None
                    raw_guided = base_goal
                else:
                    if self._clear_since_mono is None:
                        self._clear_since_mono = now
                    if (now - self._clear_since_mono) >= 0.75:
                        self._detour_active = False
                        self._detour_kind = None
                        self._committed_tangent = None
                        self._opposite_side_since_mono = None
                        self._arrival_detour_latched = False
                        self._clear_since_mono = None
                        if (now - self._last_path_clear_mono) >= 3.0:
                            path_just_cleared = True
                            self._last_path_clear_mono = now
                        raw_guided = base_goal
                    else:
                        raw_guided = self._smoothed_vec if self._smoothed_vec is not None else base_goal
            else:
                if was_ring_detour:
                    self._detour_active = False
                    self._detour_kind = None
                self._clear_since_mono = None
                self._committed_tangent = None
                self._opposite_side_since_mono = None
                raw_guided = base_goal

        intentional_approach_now = bool(
            not self._detour_active and (intentional_body_approach_seen or locked_body_kind is not None)
        )
        if intentional_approach_now:
            self._last_intentional_approach_mono = now

        if not self._detour_active and has_dest:
            # Preserve exact source snapshot semantics (cargo_scoop capture zone, location_pointer
            # alignment, radar_target/radar_contact instant vectors) when no detour is active.
            guided_vec = base_goal
            self._smoothed_vec = guided_vec
            az, el, off, in_front, aligned = _angles_from_unit_vec(guided_vec)
            guided_snap = compass_snap
        else:
            snap_immediate = (
                self._smoothed_vec is None
                or (not has_dest and not was_detour)
                or (ultra_close_escape_active and not was_detour)
                or (thermal_escape_active and (not was_detour or not prev_thermal_latched))
            )
            if snap_immediate:
                guided_vec = raw_guided
            elif self._detour_active:
                guided_vec = slew_unit_vec(
                    self._smoothed_vec,
                    raw_guided,
                    dt_s,
                    max_deg_per_s=75.0,
                    alpha=0.42,
                )
            else:
                guided_vec = slew_unit_vec(
                    self._smoothed_vec,
                    raw_guided,
                    dt_s,
                    max_deg_per_s=110.0,
                    alpha=0.62,
                )
            self._smoothed_vec = guided_vec
            az, el, off, in_front, aligned = _angles_from_unit_vec(guided_vec)
            guided_snap = None
            if has_dest or self._detour_active:
                guided_snap = _clone_compass_snapshot(compass_snap, guided_vec)

        trans_ctx = dict(
            detour_kind=self._detour_kind,
            heat_pct=heat_pct,
            hot_latched=self._thermal_escape_latched,
            thermal_escape=thermal_escape_active,
            recent_jump=recent_jump_arrival,
            arrival_latched=self._arrival_detour_latched,
            arc_min_deg=primary_arc_min_deg,
            primary_off_axis_deg=primary_off_axis,
            guided_az=az,
            guided_el=el,
        )
        if self._thermal_escape_latched != prev_thermal_latched:
            self._emit_transition('thermal_enter' if self._thermal_escape_latched else 'thermal_exit', **trans_ctx)
        if detour_entered:
            self._emit_transition('detour_enter', **trans_ctx)
        if side_switched:
            self._emit_transition('side_switch', **trans_ctx)
        if path_just_cleared:
            self._emit_transition('path_clear', **trans_ctx)

        sol = GuidedBeaconSolution(
            colliders=tuple(colliders),
            guided_vector=guided_vec,
            guided_azimuth_deg=az,
            guided_elevation_deg=el,
            guided_off_axis_deg=off,
            guided_in_front=in_front,
            guided_aligned=aligned,
            guided_snapshot=guided_snap,
            detour_active=self._detour_active,
            detour_kind=self._detour_kind,
            detour_entered=detour_entered,
            path_just_cleared=path_just_cleared,
            beacon_duck_scale=round(duck_scale, 3),
            lookahead_scale=lookahead_scale,
            primary_collider_position=primary_pos,
            safe_disengage_ready=safe_disengage_now,
            speed_too_fast=speed_too_fast_now,
            nav_distance_m=nav_dist_now,
            nav_eta_s=nav_eta_now,
            telemetry_source=('ship_state_hub' if has_native_tele else 'hud'),
            intentional_body_approach=intentional_approach_now,
            detour_reason=(detour_reason if self._detour_active else None),
            detour_alert_chime=detour_alert_chime,
        )
        sol = apply_ring_detour_to_solution(
            self._ring_guide, sol, compass_snap=compass_snap, base_goal=base_goal, has_dest=has_dest,
            nearby_rings=nearby_rings, nearby_bodies=nearby_bodies, body_physics=body_physics,
            ring_bypass=ring_bypass, nav_dist_now=nav_dist_now,
            allow_ring=bool(supercruise and (not self._detour_active or self._detour_kind == 'ring_approach')), now=now,
        )
        if sol.detour_kind == 'ring_approach' or (was_ring_detour and not detour_needed):
            self._detour_active, self._detour_kind, self._smoothed_vec = sol.detour_active, sol.detour_kind, sol.guided_vector
        if sol.detour_entered and not detour_entered:
            self._emit_transition('detour_enter', **{**trans_ctx, 'detour_kind': sol.detour_kind, 'guided_az': sol.guided_azimuth_deg, 'guided_el': sol.guided_elevation_deg})
        if sol.path_just_cleared and not path_just_cleared:
            self._emit_transition('path_clear', **{**trans_ctx, 'detour_kind': 'ring_approach', 'guided_az': sol.guided_azimuth_deg, 'guided_el': sol.guided_elevation_deg})
        return sol
