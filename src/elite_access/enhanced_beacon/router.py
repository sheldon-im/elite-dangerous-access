"""Speed/TTC-scaled continuous potential-field collider soundscape & safe-flow router."""
from __future__ import annotations

import math
import time
from typing import Any

from ..star_avoidance import is_safe_fuel_scooping
from .models import (
    ColliderPoint,
    GuidedBeaconSolution,
    MAX_COLLIDER_EMITTERS,
    MIN_BEACON_DUCK_SCALE,
    _angles_from_unit_vec,
    _clone_compass_snapshot,
    _cross3,
    _dot3,
    _is_finite_number,
    _norm3,
    parse_speed_lookahead_scale,
    ship_local_linear_velocity,
)


class EnhancedBeaconRouter:
    """Speed/TTC-scaled continuous potential-field collider soundscape & safe-flow router."""

    def __init__(self, *, max_colliders: int = MAX_COLLIDER_EMITTERS) -> None:
        self._max_colliders = max(1, min(6, int(max_colliders)))
        self.reset()

    def reset(self) -> None:
        self._detour_active = False
        self._detour_kind: str | None = None
        self._clear_since_mono: float | None = None
        self._last_path_clear_mono: float = -1e9
        self._last_detour_enter_mono: float = -1e9
        self._side_bias: tuple[float, float, float] | None = None
        self._smoothed_vec: tuple[float, float, float] | None = None
        self._prev_primary_dist: float | None = None
        self._prev_eval_mono: float | None = None
        self._closing_boost = 1.0
        self._last_compass_key: tuple[str, str] | None = None
        self._star_latched: bool = False

    @property
    def leading_around(self) -> bool:
        """Whether a detour around a star or obstacle is currently active."""
        return self._detour_active

    def _extract_supercruise_colliders(
        self,
        radar_snap: Any,
        *,
        lookahead_scale: float,
        suppress_planet_body: bool,
        body_is_planet: bool,
        recent_jump_arrival: bool,
        impact: bool,
        overheating: bool,
        scooping: bool,
        heat_pct: float | None,
        obscured_armed: bool,
        dest_vec: tuple[float, float, float] | None,
        now_mono: float,
    ) -> list[ColliderPoint]:
        if radar_snap is None or not getattr(radar_snap, 'visible', False):
            self._prev_primary_dist = None
            self._closing_boost = 1.0
            self._star_latched = False
            return []
        spheres = tuple(getattr(radar_snap, 'spheres', ()) or ())
        if not spheres:
            self._prev_primary_dist = None
            self._closing_boost = 1.0
            self._star_latched = False
            return []

        # Track closing rate on the closest sphere to dynamically expand lookahead (TTC braking).
        primary = getattr(radar_snap, 'primary_body', None)
        if primary is None or body_is_planet or suppress_planet_body:
            self._star_latched = False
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
        safe_scooping = is_safe_fuel_scooping(
            supercruise=True,
            scooping=scooping,
            overheating=overheating,
            heat_pct=heat_pct,
            impact=impact,
            obscured=obscured_armed,
        )
        hot_now = bool(
            overheating
            or (scooping and not safe_scooping)
            or (not safe_scooping and _is_finite_number(heat_pct) and float(heat_pct) >= 65.0)
        )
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
            # Filter out far-away background point bodies unless hazard, hot/scooping, obscured, or IMPACT.
            ang_ratio = min(0.99, rad / max(dist, 1e-4))
            primary_emergency = bool((hot_now or obscured_armed or impact) and sp is primary)
            if not is_hazard and not primary_emergency:
                if rad < 0.015 or ang_ratio < 0.045:
                    if sp is primary:
                        self._star_latched = False
                    continue

            if sp is primary and ang_ratio < 0.048 and not is_hazard and not hot_now and not recent_jump_arrival:
                self._star_latched = False
            is_arrival_star = bool(
                sp is primary
                and not body_is_planet
                and not suppress_planet_body
                and (recent_jump_arrival or self._star_latched)
            )
            kind = (
                'hazard_star'
                if (
                    is_hazard
                    or is_arrival_star
                    or (hot_now and sp is primary)
                    or (safe_scooping and sp is primary and not body_is_planet)
                )
                else 'planet_body'
            )
            if sp is primary and kind == 'hazard_star' and not body_is_planet and not suppress_planet_body:
                self._star_latched = True
            # Convert radar (Right, Up, Forward) -> Synthizer Z-up (Right, Forward, Up)
            pos_unit = _norm3((rx_f, rz_f, ry_f))
            off_axis_deg = math.degrees(math.acos(max(-1.0, min(1.0, pos_unit[1]))))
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
            if dest_vec is not None and (ang_ratio >= 0.065 or is_hazard or primary_emergency):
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

            if safe_scooping and kind == 'hazard_star':
                gain = max(0.32, min(0.46, 0.32 + 0.45 * threat))
                pitch_bend = 0.95
            else:
                gain = max(0.45, min(1.0, 0.46 + 0.54 * (threat ** 0.70)))
                pitch_bend = max(0.92, min(1.14, 0.96 + 0.14 * threat))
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
                overheating=overheating,
                scooping=scooping,
                heat_pct=None,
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
        impact: bool = False,
        overheating: bool = False,
        scooping: bool = False,
        heat_pct: float | None = None,
        obscured_armed: bool = False,
        now_mono: float | None = None,
    ) -> GuidedBeaconSolution:
        """Compute live 3D collider soundscape points and speed/TTC-scaled safe guide vector."""
        now = time.monotonic() if now_mono is None else float(now_mono)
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

        if supercruise:
            colliders = self._extract_supercruise_colliders(
                radar_snap,
                lookahead_scale=lookahead_scale,
                suppress_planet_body=suppress_planet_now,
                body_is_planet=body_is_planet,
                recent_jump_arrival=recent_jump_arrival,
                impact=impact,
                overheating=overheating,
                scooping=scooping,
                heat_pct=heat_pct,
                obscured_armed=obscured_armed,
                dest_vec=dest_vec,
                now_mono=now,
            )
        else:
            self._star_latched = False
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

        base_goal = dest_vec if dest_vec is not None else (0.0, 1.0, 0.0)
        safe_scooping = is_safe_fuel_scooping(
            supercruise=supercruise,
            scooping=scooping,
            overheating=overheating,
            heat_pct=heat_pct,
            impact=impact,
            obscured=obscured_armed,
        )
        hot_now = bool(
            overheating
            or (scooping and not safe_scooping)
            or (not safe_scooping and _is_finite_number(heat_pct) and float(heat_pct) >= 65.0)
        )
        has_left_col = any(c.position_unit[0] < -0.18 for c in colliders)
        has_right_col = any(c.position_unit[0] > 0.18 for c in colliders)
        straddling_pair = (len(colliders) >= 2 and has_left_col and has_right_col)
        thermal_escape_active = False
        repulse_x = 0.0
        repulse_y = 0.0
        repulse_z = 0.0
        detour_needed = False
        dominant_kind: str | None = None
        dominant_weight = 0.0

        for c_idx, c in enumerate(colliders):
            if safe_scooping and c.kind == 'hazard_star':
                continue
            obs = c.position_unit
            excl_mult = 2.0 if c.kind == 'hazard_star' else (1.25 if c.kind == 'planet_body' else 1.0)
            base_margin_deg = (
                24.0 if c.kind == 'hazard_star'
                else (12.0 if c.kind == 'planet_body' else 22.0)
            )
            cone_scale = min(1.45, 0.90 + 0.22 * lookahead_scale)
            max_cone = 88.0 if c.kind == 'hazard_star' else 76.0
            enter_cone_deg = min(max_cone, c.angular_radius_deg * excl_mult + base_margin_deg * cone_scale)
            if c.kind == 'hazard_star' and not straddling_pair and (hot_now or recent_jump_arrival):
                enter_cone_deg = max(enter_cone_deg, 58.0)
            if obscured_armed and c.kind in ('hazard_star', 'planet_body') and obs[1] > -0.1:
                enter_cone_deg = max(enter_cone_deg, 58.0)
            if (
                self._detour_active
                and self._detour_kind == 'hazard_star'
                and c.kind == 'hazard_star'
                and not straddling_pair
                and (hot_now or recent_jump_arrival or c.threat >= 0.42)
            ):
                eff_cone_deg = max(enter_cone_deg + 8.0, 82.0)
            else:
                eff_cone_deg = (enter_cone_deg + 6.0) if self._detour_active else enter_cone_deg

            ang_to_goal = math.degrees(math.acos(max(-1.0, min(1.0, _dot3(base_goal, obs)))))
            ang_to_nose = c.off_axis_deg
            same_or_front = (
                obs[1] > (-0.45 if c.kind == 'hazard_star' else 0.05)
                or (dest_vec is not None and dest_vec[1] < 0.0 and obs[1] <= 0.05)
            )
            blocking_goal = bool(dest_vec is not None and same_or_front and ang_to_goal < eff_cone_deg)
            nose_gate = eff_cone_deg if (dest_vec is None or c.kind == 'hazard_star') else (eff_cone_deg * 0.88)
            front_gate_y = -0.05 if c.kind == 'hazard_star' else 0.15
            blocking_nose = bool(obs[1] > front_gate_y and ang_to_nose < nose_gate and c.threat >= 0.30)
            impact_override = bool(supercruise and impact and c_idx == 0 and obs[1] > -0.20)
            thermal_override = bool(supercruise and hot_now and c.kind == 'hazard_star' and c_idx == 0 and obs[1] > -0.65)
            if not (blocking_goal or blocking_nose or impact_override or thermal_override):
                continue

            detour_needed = True
            if thermal_override:
                thermal_escape_active = True
            penetration_goal = max(0.0, (eff_cone_deg - ang_to_goal) / max(1.0, eff_cone_deg)) if blocking_goal else 0.0
            penetration_nose = max(0.0, (eff_cone_deg - ang_to_nose) / max(1.0, eff_cone_deg)) if blocking_nose else 0.0
            pen = max(
                penetration_goal,
                penetration_nose,
                0.85 if impact_override else 0.0,
                0.95 if thermal_override else 0.0,
            )
            weight = (0.75 + 2.4 * pen) * max(0.45, c.threat) * min(1.6, lookahead_scale)
            if impact_override:
                weight = max(weight, 2.4)
            if thermal_override:
                weight = max(weight, 2.8)
            if weight > dominant_weight:
                dominant_weight = weight
                dominant_kind = c.kind

            if c.escape_hint_unit is not None:
                tangent = c.escape_hint_unit
            else:
                proj = _dot3(base_goal, obs)
                tx = base_goal[0] - proj * obs[0]
                ty = base_goal[1] - proj * obs[1]
                tz = base_goal[2] - proj * obs[2]
                tlen = math.sqrt(tx * tx + ty * ty + tz * tz)
                if tlen >= 0.14:
                    tangent = (tx / tlen, ty / tlen, tz / tlen)
                    self._side_bias = tangent
                else:
                    if self._side_bias is not None:
                        sb_proj = _dot3(self._side_bias, obs)
                        sx = self._side_bias[0] - sb_proj * obs[0]
                        sy = self._side_bias[1] - sb_proj * obs[1]
                        sz = self._side_bias[2] - sb_proj * obs[2]
                        if math.sqrt(sx * sx + sy * sy + sz * sz) >= 0.15:
                            tangent = _norm3((sx, sy, sz))
                        else:
                            tangent = _norm3(_cross3(obs, (1.0, 0.0, 0.0)))
                    else:
                        cand = _norm3((0.35, 0.0, 0.94))
                        c_proj = _dot3(cand, obs)
                        tangent = _norm3((cand[0] - c_proj * obs[0], cand[1] - c_proj * obs[1], cand[2] - c_proj * obs[2]))
                        self._side_bias = tangent

            if thermal_override:
                rep_vec = _norm3((
                    tangent[0] * 0.65 - obs[0] * 0.75,
                    tangent[1] * 0.65 - obs[1] * 0.75,
                    tangent[2] * 0.65 - obs[2] * 0.75,
                ))
            else:
                radial_y = -obs[1] * (0.35 if ang_to_nose < 22.0 else 0.12)
                rep_vec = _norm3((
                    tangent[0] * 0.90 - obs[0] * 0.30,
                    tangent[1] * 0.90 + radial_y,
                    tangent[2] * 0.90 - obs[2] * 0.30,
                ))
            repulse_x += rep_vec[0] * weight
            repulse_y += rep_vec[1] * weight
            repulse_z += rep_vec[2] * weight

        was_detour = self._detour_active
        detour_entered = False
        path_just_cleared = False

        if detour_needed:
            self._clear_since_mono = None
            self._detour_active = True
            self._detour_kind = dominant_kind or self._detour_kind
            if not was_detour and (now - self._last_detour_enter_mono) >= 3.0:
                detour_entered = True
                self._last_detour_enter_mono = now
            attract_w = 0.20 if thermal_escape_active else (1.0 if has_dest else 0.25)
            raw_guided = _norm3((
                base_goal[0] * attract_w + repulse_x,
                base_goal[1] * attract_w + repulse_y,
                base_goal[2] * attract_w + repulse_z,
            ))
            if straddling_pair and base_goal[1] > 0.25:
                raw_guided = _norm3((
                    raw_guided[0] * 0.35,
                    max(0.55, raw_guided[1]),
                    raw_guided[2] + 0.85,
                ))
            for _pass in range(2):
                adj_x, adj_y, adj_z = raw_guided
                pushed = False
                for c in colliders:
                    obs = c.position_unit
                    if c.kind == 'hazard_star' and not straddling_pair:
                        if thermal_escape_active:
                            min_clear_deg = max(92.0, min(115.0, c.angular_radius_deg * 2.0 + 30.0))
                        else:
                            min_clear_deg = min(
                                82.0,
                                max(52.0 if recent_jump_arrival else 34.0, c.angular_radius_deg * 1.8 + 18.0),
                            )
                    else:
                        min_clear_deg = min(65.0, c.angular_radius_deg + (16.0 if c.kind == 'hazard_star' else 12.0))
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
                        ty_dir = (ty / tlen) if thermal_escape_active else max(-0.15, (ty / tlen))
                        adj_y += ty_dir * push_w
                        adj_z += (tz / tlen) * push_w + (0.45 * pen_c if len(colliders) >= 2 else 0.0)
                        pushed = True
                if not pushed:
                    break
                if base_goal[1] > 0.25 and len(colliders) >= 2 and adj_y < 0.35:
                    adj_y = 0.35
                raw_guided = _norm3((adj_x, adj_y, adj_z))
        else:
            if was_detour:
                if safe_scooping and self._detour_kind == 'hazard_star':
                    self._detour_active = False
                    self._detour_kind = None
                    self._side_bias = None
                    self._clear_since_mono = None
                    raw_guided = base_goal
                else:
                    if self._clear_since_mono is None:
                        self._clear_since_mono = now
                    if (now - self._clear_since_mono) >= 0.75:
                        self._detour_active = False
                        self._detour_kind = None
                        self._side_bias = None
                        self._clear_since_mono = None
                        if (now - self._last_path_clear_mono) >= 3.0:
                            path_just_cleared = True
                            self._last_path_clear_mono = now
                        raw_guided = base_goal
                    else:
                        raw_guided = self._smoothed_vec if self._smoothed_vec is not None else base_goal
            else:
                self._clear_since_mono = None
                self._side_bias = None
                raw_guided = base_goal

        if not self._detour_active and has_dest:
            # Preserve exact source snapshot semantics (cargo_scoop capture zone, location_pointer
            # alignment, radar_target/radar_contact instant vectors) when no detour is active.
            guided_vec = base_goal
            self._smoothed_vec = guided_vec
            az, el, off, in_front, aligned = _angles_from_unit_vec(guided_vec)
            guided_snap = compass_snap
        else:
            if self._smoothed_vec is None or not has_dest or (thermal_escape_active and not was_detour):
                guided_vec = raw_guided
            else:
                alpha = 0.48 if self._detour_active else 0.62
                guided_vec = _norm3((
                    self._smoothed_vec[0] + (raw_guided[0] - self._smoothed_vec[0]) * alpha,
                    self._smoothed_vec[1] + (raw_guided[1] - self._smoothed_vec[1]) * alpha,
                    self._smoothed_vec[2] + (raw_guided[2] - self._smoothed_vec[2]) * alpha,
                ))
            self._smoothed_vec = guided_vec
            az, el, off, in_front, aligned = _angles_from_unit_vec(guided_vec)
            guided_snap = None
            if has_dest or self._detour_active:
                guided_snap = _clone_compass_snapshot(compass_snap, guided_vec)

        return GuidedBeaconSolution(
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
        )
