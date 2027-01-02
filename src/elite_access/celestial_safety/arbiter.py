"""Layer 2 non-coercive safety arbitration for CelestialSafetyGuard."""
from __future__ import annotations

import math

from .models import (
    BypassScope,
    CelestialSituation,
    FlightPhase,
    GuardConfig,
    SafetyDecision,
    SafetyTier,
    TargetIntent,
    phase_group_for_phase,
)
from .presentation import (
    SafetyPresentationArbiter,
    compute_emergency_escape_ruf_and_dir,
    compute_escape_tangent_ruf,
    emergency_action_ko_en,
    turn_phrase_ko_en,
)

_OCCLUSION_EXIT_HOLD_S = 1.5
_MANUAL_YIELD_HOLD_S = 1.5
_SLEW_HOLD_MIN_DWELL_S = 0.8
_SLEW_HOLD_MAX_ERROR_DEG = 15.0
_EMERGENCY_SPEECH_COOLDOWN_S = 4.0
_AWARENESS_SPEECH_COOLDOWN_S = 10.0


class CelestialSafetyArbiter:
    """Layer 2 state machine evaluating non-coercive celestial safety tiers and detours."""

    def __init__(self, *, presentation_arbiter: SafetyPresentationArbiter | None = None) -> None:
        self._presentation = presentation_arbiter if presentation_arbiter is not None else SafetyPresentationArbiter()
        self.reset()

    def reset(self) -> None:
        self._bypass_scope: BypassScope | None = None
        self._detour_active: bool = False
        self._detour_enter_mono: float | None = None
        self._detour_clear_since_mono: float | None = None
        self._committed_tangent_ruf: tuple[float, float, float] | None = None
        self._hold_announced: bool = False
        self._last_speech_mono: float = -1e9
        self._last_awareness_mono: float = -1e9
        self._manual_yield_since_mono: float | None = None
        self._manual_yielded: bool = False
        self._yield_clear_since_mono: float | None = None
        self._last_context_key: tuple[int, int | None, str, str, str, str] | None = None
        self._last_tier: SafetyTier = SafetyTier.CLEAR

    @property
    def active_bypass_scope(self) -> BypassScope | None:
        return self._bypass_scope

    def clear_bypass(self) -> None:
        self._bypass_scope = None

    def is_bypassed(self, situation: CelestialSituation) -> bool:
        if self._bypass_scope is None:
            return False
        if not self._bypass_scope.matches(situation.to_bypass_scope()):
            self._bypass_scope = None
            return False
        return True

    def toggle_bypass(self, situation: CelestialSituation) -> bool:
        """Toggle target/body-scoped bypass (``Left Alt + X``). Returns new bypass state."""
        if phase_group_for_phase(situation.phase) == 'reset':
            self._bypass_scope = None
            return False
        if self.is_bypassed(situation):
            self._bypass_scope = None
            return False
        self._bypass_scope = situation.to_bypass_scope()
        self._clear_detour_state()
        return True

    def _clear_detour_state(self) -> None:
        self._detour_active = False
        self._detour_enter_mono = None
        self._detour_clear_since_mono = None
        self._committed_tangent_ruf = None
        self._hold_announced = False

    def _compute_escape_tangent_ruf(
        self,
        situation: CelestialSituation,
        *,
        min_clear_deg: float,
    ) -> tuple[tuple[float, float, float], str]:
        vec, code, next_tan = compute_escape_tangent_ruf(
            situation.threat_local_ruf,
            situation.target_local_ruf,
            committed_tangent_ruf=self._committed_tangent_ruf,
            detour_active=self._detour_active,
            min_clear_deg=min_clear_deg,
        )
        self._committed_tangent_ruf = next_tan
        return vec, code

    @staticmethod
    def _is_imminent_star_exclusion(situation: CelestialSituation) -> bool:
        return bool(
            situation.phase in (
                FlightPhase.SUPERCRUISE_CRUISE,
                FlightPhase.POST_JUMP_ARRIVAL,
                FlightPhase.SUPERCRUISE_SCOOPING,
                FlightPhase.SUPERCRUISE_FSD_CHARGING,
            )
            and situation.threat_present
            and situation.threat_in_front
            and situation.threat_body_class == 'star'
            and not situation.is_intended_body
            and situation.threat_is_danger_rgba
            and (situation.threat_off_axis_deg - situation.threat_angular_radius_deg) <= 8.0
        )

    @staticmethod
    def _evaluate_thermal_tier(situation: CelestialSituation) -> tuple[SafetyTier, str]:
        phase, heat, rate = situation.phase, situation.heat_pct, situation.heat_rate_pct_per_s

        if phase == FlightPhase.SUPERCRUISE_SCA:
            return SafetyTier.CLEAR, 'sca_clear'

        if phase == FlightPhase.SUPERCRUISE_FSD_CHARGING:
            if situation.overheating or (heat is not None and heat >= 85.0):
                return SafetyTier.EMERGENCY, 'fsd_charge_overheat'
            if CelestialSafetyArbiter._is_imminent_star_exclusion(situation):
                return SafetyTier.EMERGENCY, 'star_exclusion_imminent'
            return SafetyTier.CLEAR, 'fsd_charging_safe'

        if phase == FlightPhase.SUPERCRUISE_SCOOPING:
            if situation.overheating or (heat is not None and (heat >= 82.0 or (heat >= 78.0 and rate >= 1.5))):
                return SafetyTier.EMERGENCY, 'scooping_overheat'
            if CelestialSafetyArbiter._is_imminent_star_exclusion(situation):
                return SafetyTier.EMERGENCY, 'star_exclusion_imminent'
            if situation.impact_warning:
                return SafetyTier.EMERGENCY, 'impact_warning'
            if heat is not None and heat >= 72.0:
                return SafetyTier.AWARENESS, 'scooping_warm'
            return SafetyTier.CLEAR, 'scooping_safe'

        if phase in (FlightPhase.ORBITAL_CRUISE, FlightPhase.GLIDE_AND_SURFACE):
            if situation.overheating or (heat is not None and heat >= 85.0):
                return SafetyTier.EMERGENCY, 'orbital_overheat'
            if situation.threat_body_class == 'star' and not situation.is_intended_body and heat is not None and heat >= 82.0:
                return SafetyTier.EMERGENCY, 'orbital_star_overheat'
            return SafetyTier.CLEAR, 'orbital_safe'

        if situation.overheating or (heat is not None and heat >= 82.0):
            return SafetyTier.EMERGENCY, 'thermal_critical'
        if situation.impact_warning:
            if phase == FlightPhase.NORMAL_SPACE_FLIGHT and (situation.threat_body_class == 'star' or situation.threat_is_danger_rgba):
                return SafetyTier.EMERGENCY, 'corona_impact'
            if phase in (FlightPhase.SUPERCRUISE_CRUISE, FlightPhase.POST_JUMP_ARRIVAL) and not situation.is_intended_body and situation.threat_in_front:
                return SafetyTier.EMERGENCY, 'impact_warning'
        if CelestialSafetyArbiter._is_imminent_star_exclusion(situation):
            return SafetyTier.EMERGENCY, 'star_exclusion_imminent'
        if heat is not None and heat >= 70.0 and rate >= 1.0:
            return SafetyTier.AWARENESS, 'thermal_rising'
        return SafetyTier.CLEAR, 'clear'

    def _evaluate_bypassed(
        self,
        situation: CelestialSituation,
        cfg: GuardConfig,
        lookahead: float,
    ) -> SafetyDecision:
        star_exclusion = self._is_imminent_star_exclusion(situation)
        extreme = bool(
            situation.overheating
            or situation.impact_warning
            or star_exclusion
            or (situation.heat_pct is not None and situation.heat_pct >= 85.0)
        )
        if not extreme:
            self._last_tier = SafetyTier.CLEAR
            return self._presentation.apply(
                situation,
                SafetyDecision(
                    tier=SafetyTier.CLEAR,
                    reason='bypassed',
                    phase=situation.phase,
                    target_intent=situation.target_intent,
                    bypass_active=True,
                    lookahead_scale=lookahead,
                ),
                cfg,
            )

        threat_ruf = situation.threat_local_ruf if situation.threat_present else None
        esc_ruf, esc_code = compute_emergency_escape_ruf_and_dir(
            threat_ruf,
            situation.target_local_ruf,
            min_clear_deg=65.0,
        )
        speech_ev: str | None = None
        speech_ko: str | None = None
        speech_en: str | None = None
        provisional = SafetyDecision(tier=SafetyTier.EMERGENCY, phase=situation.phase, target_intent=situation.target_intent)
        if not self._presentation.planetary_owns_presentation(situation, provisional):
            if (situation.now_mono - self._last_speech_mono) >= _EMERGENCY_SPEECH_COOLDOWN_S or self._last_tier < SafetyTier.EMERGENCY:
                self._last_speech_mono = situation.now_mono
                act_ko, act_en = emergency_action_ko_en(esc_code)
                speech_ev = 'emergency_bypass_alert'
                if situation.impact_warning and not situation.overheating:
                    speech_ko, speech_en = f'위험, 충돌 경보, {act_ko}', f'Danger, impact warning, {act_en}'
                elif (
                    star_exclusion
                    and not situation.overheating
                    and not (situation.heat_pct is not None and situation.heat_pct >= 85.0)
                ):
                    speech_ko, speech_en = f'위험, 항성 근접 경보, {act_ko}', f'Danger, star exclusion alert, {act_en}'
                else:
                    speech_ko, speech_en = f'위험, 과열 경보, {act_ko}', f'Danger, overheat alert, {act_en}'
        self._last_tier = SafetyTier.EMERGENCY
        return self._presentation.apply(
            situation,
            SafetyDecision(
                tier=SafetyTier.EMERGENCY,
                reason='bypassed_emergency_alert',
                phase=situation.phase,
                target_intent=situation.target_intent,
                bypass_active=True,
                detour_active=False,
                detour_local_ruf=esc_ruf,
                detour_direction_code=esc_code,
                override_beacon_target=False,
                speech_event=speech_ev,
                speech_ko=speech_ko,
                speech_en=speech_en,
                speech_priority=90 if speech_ev else 0,
                lookahead_scale=lookahead,
            ),
            cfg,
        )

    def _select_speech(
        self,
        situation: CelestialSituation,
        *,
        tier: SafetyTier,
        reason: str,
        detour_entered: bool,
        detour_exited: bool,
        geometric_exit: bool,
        detour_slew_converged: bool,
        detour_local_ruf: tuple[float, float, float] | None,
        detour_code: str | None,
        slew_error_deg: float | None,
    ) -> tuple[str | None, str | None, str | None, int]:
        if tier == SafetyTier.EMERGENCY:
            if (situation.now_mono - self._last_speech_mono) >= _EMERGENCY_SPEECH_COOLDOWN_S or self._last_tier < SafetyTier.EMERGENCY:
                self._last_speech_mono = situation.now_mono
                act_ko, act_en = emergency_action_ko_en(detour_code or 'up')
                if situation.phase == FlightPhase.NORMAL_SPACE_FLIGHT:
                    return 'emergency_corona_escape', f'위험, 항성 열권 이탈 필요, {act_ko}', f'Danger, star thermal zone, {act_en}', 88
                if reason == 'star_exclusion_imminent':
                    return 'emergency_star_exclusion', f'항성 근접 위험, {act_ko}', f'Star exclusion danger, {act_en}', 88
                if reason in ('impact_warning', 'corona_impact'):
                    return 'emergency_impact', f'충돌 위험, {act_ko}', f'Impact danger, {act_en}', 88
                return 'emergency_thermal', f'열 위험, {act_ko}', f'Heat danger, {act_en}', 88
            return None, None, None, 0

        if detour_entered and detour_local_ruf is not None:
            self._last_speech_mono = situation.now_mono
            turn_ko, turn_en = turn_phrase_ko_en(detour_local_ruf, slew_error_deg or 35.0)
            subj_ko = '행성 우회' if situation.threat_body_class in ('planet', 'moon') else '항성 우회'
            subj_en = 'Planet detour' if situation.threat_body_class in ('planet', 'moon') else 'Star detour'
            return 'detour_enter', f'{subj_ko}, {turn_ko}', f'{subj_en}, {turn_en}', 70

        if detour_slew_converged and not self._hold_announced:
            self._hold_announced = True
            self._last_speech_mono = situation.now_mono
            return 'detour_hold', '우회 방향 유지', 'Hold detour direction', 55

        if geometric_exit and detour_exited:
            self._last_speech_mono = situation.now_mono
            return 'path_clear', '경로 개방', 'Path clear', 60

        if tier == SafetyTier.AWARENESS and self._last_tier < SafetyTier.AWARENESS:
            if (situation.now_mono - self._last_awareness_mono) >= _AWARENESS_SPEECH_COOLDOWN_S:
                self._last_awareness_mono = situation.now_mono
                self._last_speech_mono = situation.now_mono
                if reason == 'close_star_flanking':
                    return 'star_flanking', '측면 항성 근접, 직진 유지', 'Star flanking nearby, keep clear', 50
                if reason in ('scooping_warm', 'thermal_rising') and situation.heat_pct is not None:
                    hp = int(round(situation.heat_pct))
                    return 'thermal_awareness', f'열 상승 주의, 열 {hp}%', f'Heat rising, {hp}%', 50
                return 'star_awareness', '전방 항성 주의', 'Star ahead', 50

        return None, None, None, 0

    def evaluate(
        self,
        situation: CelestialSituation,
        config: GuardConfig | None = None,
    ) -> SafetyDecision:
        """Evaluate ``situation`` and ``config`` into a non-coercive ``SafetyDecision``."""
        cfg = config if config is not None else GuardConfig()
        phase = situation.phase
        pg = phase_group_for_phase(phase)
        lookahead = min(situation.lookahead_scale, 2.0) if situation.sco_active else situation.lookahead_scale

        if pg == 'reset':
            self.reset()
            return self._presentation.apply(
                situation,
                SafetyDecision(
                    tier=SafetyTier.CLEAR,
                    reason='reset_phase',
                    phase=phase,
                    target_intent=situation.target_intent,
                    lookahead_scale=lookahead,
                ),
                cfg,
            )

        body_cf = (situation.threat_body or situation.location_body or situation.target_name).strip().casefold()
        target_cf = situation.target_name.strip().casefold()
        intent_val = situation.target_intent.value
        ctx_key = (situation.system_address, situation.locked_target_id, body_cf, pg, target_cf, intent_val)
        if self._last_context_key is not None and ctx_key != self._last_context_key:
            prev_sys, prev_tid, prev_body, prev_pg, prev_tname, prev_intent = self._last_context_key
            self._manual_yield_since_mono = None
            self._manual_yielded = False
            self._yield_clear_since_mono = None
            if (
                prev_sys != situation.system_address
                or prev_pg != pg
                or (prev_tid is not None and situation.locked_target_id != prev_tid)
                or (prev_tid is None and situation.locked_target_id is not None)
                or (prev_tid is None and prev_body != body_cf)
                or prev_tname != target_cf
                or prev_intent != intent_val
            ):
                self._clear_detour_state()
        self._last_context_key = ctx_key

        if cfg.celestial_guard_mode == 'off':
            self._clear_detour_state()
            self._manual_yield_since_mono = None
            self._manual_yielded = False
            self._last_tier = SafetyTier.CLEAR
            return self._presentation.apply(
                situation,
                SafetyDecision(
                    tier=SafetyTier.CLEAR,
                    reason='guard_off',
                    phase=phase,
                    target_intent=situation.target_intent,
                    lookahead_scale=lookahead,
                ),
                cfg,
            )

        if cfg.celestial_guard_mode != 'balanced':
            self._manual_yield_since_mono = None
            self._manual_yielded = False
            self._yield_clear_since_mono = None

        if self.is_bypassed(situation):
            return self._evaluate_bypassed(situation, cfg, lookahead)

        thermal_tier, thermal_reason = self._evaluate_thermal_tier(situation)
        entry_margin_deg = min(14.0, 6.0 + 2.0 * lookahead)
        exit_margin_deg = min(16.0, 8.0 + 2.0 * lookahead)

        close_star_flanking = bool(
            phase in (FlightPhase.SUPERCRUISE_CRUISE, FlightPhase.POST_JUMP_ARRIVAL)
            and situation.target_intent == TargetIntent.ORBITAL_STATION_APPROACH
            and situation.threat_present
            and situation.threat_in_front
            and not situation.docking_released
            and not self._detour_active
            and situation.threat_body_class == 'star'
            and situation.threat_clearance_deg > 10.0
            and not situation.target_obscured
            and thermal_tier < SafetyTier.EMERGENCY
        )

        if self._manual_yielded:
            yield_clear_now = (not situation.threat_in_front) or (
                not situation.target_obscured and situation.threat_clearance_deg >= exit_margin_deg
            )
            if yield_clear_now:
                if self._yield_clear_since_mono is None:
                    self._yield_clear_since_mono = situation.now_mono
                if (situation.now_mono - self._yield_clear_since_mono) >= _OCCLUSION_EXIT_HOLD_S:
                    self._manual_yielded = False
                    self._yield_clear_since_mono = None
            else:
                self._yield_clear_since_mono = None

        if self._detour_active and cfg.celestial_guard_mode == 'balanced' and thermal_tier < SafetyTier.EMERGENCY:
            if situation.manual_steering_toward_threat:
                if self._manual_yield_since_mono is None:
                    self._manual_yield_since_mono = situation.now_mono
                if (situation.now_mono - self._manual_yield_since_mono) >= _MANUAL_YIELD_HOLD_S:
                    self._manual_yielded = True
                    self._manual_yield_since_mono = None
                    self._clear_detour_state()
                    self._last_tier = SafetyTier.AWARENESS
                    self._last_speech_mono = situation.now_mono
                    return self._presentation.apply(
                        situation,
                        SafetyDecision(
                            tier=SafetyTier.AWARENESS,
                            reason='manual_steering_yield',
                            phase=phase,
                            target_intent=situation.target_intent,
                            detour_exited=True,
                            speech_event='manual_yield',
                            speech_ko='직접 조종 유지',
                            speech_en='Keeping manual steering',
                            speech_priority=65,
                            lookahead_scale=lookahead,
                            manual_steering_yielded=True,
                        ),
                        cfg,
                    )
            else:
                self._manual_yield_since_mono = None

        mode_allows_detour = cfg.celestial_guard_mode in ('balanced', 'assisted')
        policy_allows_detour = (cfg.beacon_detour_policy == 'auto') or (
            cfg.beacon_detour_policy == 'emergency_only' and thermal_tier == SafetyTier.EMERGENCY
        )
        scooping_preserves_detour = bool(
            phase == FlightPhase.SUPERCRUISE_SCOOPING
            and (
                thermal_tier == SafetyTier.EMERGENCY
                or (
                    self._detour_active
                    and situation.threat_body_class == 'star'
                    and not situation.is_intended_body
                )
            )
        )
        phase_allows_detour = bool(
            phase in (FlightPhase.SUPERCRUISE_CRUISE, FlightPhase.POST_JUMP_ARRIVAL)
            or scooping_preserves_detour
        )
        intent_blocks_detour = bool(
            situation.is_intended_body
            and not (
                self._detour_active
                and situation.target_intent in (TargetIntent.RING_OR_RES_DROP, TargetIntent.ORBITAL_STATION_APPROACH)
            )
            and (situation.target_intent == TargetIntent.SURFACE_LANDING or thermal_tier < SafetyTier.EMERGENCY)
        )
        detour_eligible = bool(
            mode_allows_detour
            and policy_allows_detour
            and phase_allows_detour
            and situation.beacon_active
            and situation.threat_present
            and situation.threat_in_front
            and not situation.docking_released
            and not intent_blocks_detour
            and not close_star_flanking
            and not self._manual_yielded
        )

        is_star_or_danger = bool(
            situation.threat_body_class == 'star'
            or situation.threat_is_danger_rgba
            or situation.threat_is_hazard
        )
        detour_trigger = bool(
            situation.target_obscured
            or (is_star_or_danger and situation.threat_clearance_deg < entry_margin_deg)
            or (
                thermal_tier == SafetyTier.EMERGENCY
                and situation.threat_in_front
                and (is_star_or_danger or (situation.impact_warning and not situation.is_intended_body))
            )
        )

        detour_entered = False
        detour_exited = False
        geometric_exit = False
        if not detour_eligible:
            if self._detour_active:
                detour_exited = True
            self._clear_detour_state()
        elif not self._detour_active:
            if detour_trigger:
                self._detour_active = True
                self._detour_enter_mono = situation.now_mono
                self._detour_clear_since_mono = None
                self._hold_announced = False
                detour_entered = True
        else:
            clear_now = (
                not situation.target_obscured
                and situation.threat_clearance_deg >= exit_margin_deg
                and thermal_tier < SafetyTier.EMERGENCY
            )
            if clear_now:
                if self._detour_clear_since_mono is None:
                    self._detour_clear_since_mono = situation.now_mono
                if (situation.now_mono - self._detour_clear_since_mono) >= _OCCLUSION_EXIT_HOLD_S:
                    self._clear_detour_state()
                    detour_exited = True
                    geometric_exit = True
            else:
                self._detour_clear_since_mono = None

        detour_cleared_geometrically = bool(
            geometric_exit
            or (
                detour_exited
                and mode_allows_detour
                and policy_allows_detour
                and phase_allows_detour
                and situation.beacon_active
                and not situation.docking_released
                and not intent_blocks_detour
                and not self._manual_yielded
                and (not situation.threat_present or not situation.threat_in_front)
            )
        )

        detour_local_ruf: tuple[float, float, float] | None = None
        detour_code: str | None = None
        slew_error_deg: float | None = None
        detour_slew_converged = False
        if self._detour_active:
            min_clear = (
                max(65.0, min(115.0, situation.threat_angular_radius_deg + 25.0))
                if thermal_tier == SafetyTier.EMERGENCY
                else max(35.0, min(85.0, situation.threat_angular_radius_deg + exit_margin_deg))
            )
            detour_local_ruf, detour_code = self._compute_escape_tangent_ruf(situation, min_clear_deg=min_clear)
            slew_error_deg = round(math.degrees(math.acos(max(-1.0, min(1.0, detour_local_ruf[2])))), 2)
            dwell_s = (situation.now_mono - self._detour_enter_mono) if self._detour_enter_mono is not None else 0.0
            detour_slew_converged = bool(
                not detour_entered
                and dwell_s >= _SLEW_HOLD_MIN_DWELL_S
                and slew_error_deg <= _SLEW_HOLD_MAX_ERROR_DEG
            )
        elif thermal_tier == SafetyTier.EMERGENCY:
            threat_ruf = situation.threat_local_ruf if situation.threat_present else None
            detour_local_ruf, detour_code = compute_emergency_escape_ruf_and_dir(
                threat_ruf,
                situation.target_local_ruf,
                min_clear_deg=65.0,
            )

        if thermal_tier == SafetyTier.EMERGENCY:
            tier, reason = SafetyTier.EMERGENCY, thermal_reason
        elif self._detour_active:
            tier = SafetyTier.ADVISORY_DETOUR
            reason = 'target_obscured' if situation.target_obscured else 'path_hazard'
        elif thermal_tier == SafetyTier.AWARENESS:
            tier, reason = SafetyTier.AWARENESS, thermal_reason
        elif close_star_flanking:
            tier, reason = SafetyTier.AWARENESS, 'close_star_flanking'
        elif (
            situation.threat_present
            and situation.threat_in_front
            and not situation.is_intended_body
            and is_star_or_danger
            and not situation.docking_released
            and phase in (FlightPhase.SUPERCRUISE_CRUISE, FlightPhase.POST_JUMP_ARRIVAL)
            and (situation.target_obscured or situation.threat_clearance_deg < entry_margin_deg)
        ):
            tier, reason = SafetyTier.AWARENESS, 'star_awareness'
        else:
            tier = SafetyTier.CLEAR
            reason = thermal_reason if thermal_reason != 'clear' else 'clear'

        provisional = SafetyDecision(tier=tier, phase=phase, target_intent=situation.target_intent)
        if self._presentation.planetary_owns_presentation(situation, provisional):
            speech_ev, speech_ko, speech_en, speech_prio = None, None, None, 0
        else:
            speech_ev, speech_ko, speech_en, speech_prio = self._select_speech(
                situation,
                tier=tier,
                reason=reason,
                detour_entered=detour_entered,
                detour_exited=detour_exited,
                geometric_exit=geometric_exit,
                detour_slew_converged=detour_slew_converged,
                detour_local_ruf=detour_local_ruf,
                detour_code=detour_code,
                slew_error_deg=slew_error_deg,
            )

        self._last_tier = tier
        raw_decision = SafetyDecision(
            tier=tier,
            reason=reason,
            phase=phase,
            target_intent=situation.target_intent,
            bypass_active=False,
            detour_active=self._detour_active,
            detour_entered=detour_entered,
            detour_exited=detour_exited,
            detour_cleared_geometrically=detour_cleared_geometrically,
            detour_local_ruf=detour_local_ruf,
            detour_direction_code=detour_code,
            detour_slew_converged=detour_slew_converged,
            slew_error_deg=slew_error_deg,
            override_beacon_target=self._detour_active,
            suppress_target_beacon=False,
            speech_event=speech_ev,
            speech_ko=speech_ko,
            speech_en=speech_en,
            speech_priority=speech_prio,
            lookahead_scale=lookahead,
            manual_steering_yielded=False,
        )
        return self._presentation.apply(situation, raw_decision, cfg)


__all__ = ['CelestialSafetyArbiter']
