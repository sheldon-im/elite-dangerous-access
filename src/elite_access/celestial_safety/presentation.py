"""Layer 2 presentation, geometry formatting, and single-audio-channel arbiter."""
from __future__ import annotations

from dataclasses import replace
import math
from typing import Any

from .models import (
    CelestialSituation,
    FlightPhase,
    GuardConfig,
    SafetyDecision,
    SafetyTier,
)

_AXIS_THRESHOLD = 0.28


def dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def norm3(v: tuple[float, float, float]) -> tuple[float, float, float]:
    mag = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if not math.isfinite(mag) or mag < 1e-6:
        return (0.0, 1.0, 0.0)
    return (v[0] / mag, v[1] / mag, v[2] / mag)


def orth_unit(
    vec: tuple[float, float, float],
    obs: tuple[float, float, float],
) -> tuple[tuple[float, float, float] | None, float]:
    proj = dot3(vec, obs)
    tx = vec[0] - proj * obs[0]
    ty = vec[1] - proj * obs[1]
    tz = vec[2] - proj * obs[2]
    tlen = math.sqrt(tx * tx + ty * ty + tz * tz)
    if not math.isfinite(tlen) or tlen < 1e-6:
        return None, 0.0
    return (tx / tlen, ty / tlen, tz / tlen), tlen


def direction_code_from_ruf(vec: tuple[float, float, float]) -> str:
    r, u, _f = vec
    lat = math.hypot(r, u)
    if lat < 0.08:
        return 'up'
    rn = r / lat
    un = u / lat
    horiz = 'right' if rn >= _AXIS_THRESHOLD else ('left' if rn <= -_AXIS_THRESHOLD else None)
    vert = 'up' if un >= _AXIS_THRESHOLD else ('down' if un <= -_AXIS_THRESHOLD else None)
    if vert and horiz:
        return f'{vert}_{horiz}'
    if vert:
        return vert
    if horiz:
        return horiz
    return 'up'


def turn_phrase_ko_en(vec: tuple[float, float, float], slew_deg: float) -> tuple[str, str]:
    r, u, f = vec
    deg = max(1, int(round(slew_deg)))
    az_deg = round(math.degrees(math.atan2(r, max(1e-4, f))))
    el_deg = round(math.degrees(math.asin(max(-1.0, min(1.0, u)))))
    if f < 0.0:
        if r >= 0.15:
            return f'오른쪽 뒤로 {deg}도 회전', f'turn right behind {deg} degrees'
        if r <= -0.15:
            return f'왼쪽 뒤로 {deg}도 회전', f'turn left behind {deg} degrees'
        return f'뒤로 {deg}도 회전', f'turn around {deg} degrees'
    parts_ko: list[str] = []
    parts_en: list[str] = []
    if abs(az_deg) >= 5:
        parts_ko.append(f'오른쪽으로 {abs(az_deg)}도' if az_deg > 0 else f'왼쪽으로 {abs(az_deg)}도')
        parts_en.append(f'right {abs(az_deg)} degrees' if az_deg > 0 else f'left {abs(az_deg)} degrees')
    if abs(el_deg) >= 5:
        parts_ko.append(f'위로 {abs(el_deg)}도' if el_deg > 0 else f'아래로 {abs(el_deg)}도')
        parts_en.append(f'up {abs(el_deg)} degrees' if el_deg > 0 else f'down {abs(el_deg)} degrees')
    if parts_ko:
        return f'{", ".join(parts_ko)} 회전', f'turn {", ".join(parts_en)}'
    if abs(u) >= abs(r):
        return (
            (f'위로 {deg}도 기수를 올리세요', f'pitch up {deg} degrees')
            if u >= 0
            else (f'아래로 {deg}도 기수를 내리세요', f'pitch down {deg} degrees')
        )
    return (
        (f'오른쪽으로 {deg}도 선회', f'turn right {deg} degrees')
        if r >= 0
        else (f'왼쪽으로 {deg}도 선회', f'turn left {deg} degrees')
    )


def emergency_action_ko_en(code: str) -> tuple[str, str]:
    mapping = {
        'up': ('위로 기수를 올리세요', 'pitch up'),
        'down': ('아래로 기수를 내리세요', 'pitch down'),
        'left': ('왼쪽으로 선회하세요', 'turn left'),
        'right': ('오른쪽으로 선회하세요', 'turn right'),
        'up_left': ('왼쪽 위로 선회하세요', 'steer up left'),
        'up_right': ('오른쪽 위로 선회하세요', 'steer up right'),
        'down_left': ('왼쪽 아래로 선회하세요', 'steer down left'),
        'down_right': ('오른쪽 아래로 선회하세요', 'steer down right'),
        'forward_clear': ('전진해 벗어나세요', 'fly forward to clear'),
    }
    return mapping.get(code, ('위로 기수를 올리세요', 'pitch up'))


def compute_escape_tangent_ruf(
    threat_local_ruf: tuple[float, float, float] | None,
    target_local_ruf: tuple[float, float, float] | None,
    *,
    committed_tangent_ruf: tuple[float, float, float] | None = None,
    detour_active: bool = False,
    min_clear_deg: float = 35.0,
) -> tuple[tuple[float, float, float], str, tuple[float, float, float] | None]:
    """Compute direct escape tangent RUF vector, direction code, and updated tangent commitment."""
    obs = threat_local_ruf
    if obs is None:
        return (0.0, 1.0, 0.0), 'up', committed_tangent_ruf
    goal = target_local_ruf if target_local_ruf is not None else (0.0, 0.0, 1.0)
    dest_tan, dest_tlen = orth_unit(goal, obs)

    chosen_tan: tuple[float, float, float] | None = None
    if detour_active and committed_tangent_ruf is not None:
        prev_tan, _ = orth_unit(committed_tangent_ruf, obs)
        if prev_tan is not None:
            if dest_tan is None or dest_tlen < 0.25:
                chosen_tan = prev_tan
            elif dot3(dest_tan, prev_tan) >= 0.25:
                chosen_tan = dest_tan
            elif dot3(dest_tan, prev_tan) >= -0.15:
                chosen_tan = norm3((
                    prev_tan[0] * 0.55 + dest_tan[0] * 0.45,
                    prev_tan[1] * 0.55 + dest_tan[1] * 0.45,
                    prev_tan[2] * 0.55 + dest_tan[2] * 0.45,
                ))
            else:
                chosen_tan = prev_tan

    if chosen_tan is None:
        if dest_tan is not None and dest_tlen >= 0.18:
            chosen_tan = dest_tan
        else:
            ux, uy, uz = obs
            lat = math.hypot(ux, uy)
            if uz >= 0.45 and lat < 0.28:
                chosen_tan, _ = orth_unit((0.0, 1.0, 0.0), obs)
            elif lat > 1e-5:
                chosen_tan, _ = orth_unit((-ux, -uy, 0.0), obs)
            if chosen_tan is None:
                chosen_tan, _ = orth_unit((0.35, 0.94, 0.0), obs)
            if chosen_tan is None:
                chosen_tan = (0.0, 1.0, 0.0)

    theta = math.radians(min(155.0, max(5.0, float(min_clear_deg))))
    c, s = math.cos(theta), math.sin(theta)
    detour_vec = norm3((
        c * obs[0] + s * chosen_tan[0],
        c * obs[1] + s * chosen_tan[1],
        c * obs[2] + s * chosen_tan[2],
    ))
    return detour_vec, direction_code_from_ruf(detour_vec), chosen_tan


def compute_emergency_escape_ruf_and_dir(
    threat_local_ruf: tuple[float, float, float] | None,
    goal_local_ruf: tuple[float, float, float] | None = (0.0, 0.0, 1.0),
    *,
    min_clear_deg: float = 65.0,
) -> tuple[tuple[float, float, float], str]:
    """Compute a safe forward-clearing or away-from-threat Tier 3 escape RUF vector and code."""
    if not _is_valid_vec3(threat_local_ruf):
        return (0.0, 0.0, 1.0), 'forward_clear'
    obs = norm3((float(threat_local_ruf[0]), float(threat_local_ruf[1]), float(threat_local_ruf[2])))
    ux, uy, uz = obs
    if uz <= -0.65:
        return (0.0, 0.0, 1.0), 'forward_clear'

    front_thresh = math.cos(math.radians(max(5.0, min(89.0, float(min_clear_deg)))))
    if uz < front_thresh:
        esc = norm3((-ux, -uy, max(0.45, -uz)))
        return esc, direction_code_from_ruf(esc)

    esc, code, _tan = compute_escape_tangent_ruf(
        obs,
        goal_local_ruf,
        committed_tangent_ruf=None,
        detour_active=False,
        min_clear_deg=min_clear_deg,
    )
    return esc, code


def _is_valid_vec3(vec: Any) -> bool:
    return (
        isinstance(vec, tuple)
        and len(vec) == 3
        and all(not isinstance(c, bool) and isinstance(c, (int, float)) and math.isfinite(float(c)) for c in vec)
    )


def _escape_ruf_from_threat(threat_ruf: tuple[float, float, float] | None) -> tuple[float, float, float]:
    esc, _code = compute_emergency_escape_ruf_and_dir(threat_ruf)
    return esc


def _compute_audio_pan_pitch(esc_ruf: tuple[float, float, float]) -> tuple[float, float]:
    r, u, f = float(esc_ruf[0]), float(esc_ruf[1]), float(esc_ruf[2])
    mag = math.sqrt(r * r + u * u + f * f)
    if mag <= 1e-5:
        return 0.0, 1.0
    nr, nu = r / mag, u / mag
    pan = max(-1.0, min(1.0, nr * 1.15))
    pitch_bend = max(0.70, min(1.42, 2.0 ** (0.48 * nu)))
    return round(pan, 4), round(pitch_bend, 4)


class SafetyPresentationArbiter:
    """Enforces single pitch/speech ownership and a single silent-by-default audio channel."""

    @staticmethod
    def planetary_owns_presentation(
        situation: CelestialSituation,
        decision: SafetyDecision,
    ) -> bool:
        """Return True when ``PlanetaryFlightMonitor`` owns all pitch/voice/audio presentation."""
        if situation.phase not in (FlightPhase.ORBITAL_CRUISE, FlightPhase.GLIDE_AND_SURFACE):
            return False
        if situation.is_intended_body:
            return True
        return decision.tier < SafetyTier.EMERGENCY and situation.threat_body_class != 'star'

    @staticmethod
    def audio_allowed(
        situation: CelestialSituation,
        decision: SafetyDecision,
        config: GuardConfig,
        *,
        planetary_owns: bool,
    ) -> bool:
        """Return True only when the single celestial spatial audio channel may play."""
        if config.celestial_guard_mode == 'off' or config.celestial_audio_mode == 'off':
            return False
        if config.celestial_audio_mode == 'emergency_only' and decision.tier < SafetyTier.EMERGENCY:
            return False
        if planetary_owns:
            return False
        if situation.phase in (
            FlightPhase.DOCKED_OR_LANDED,
            FlightPhase.HYPERSPACE,
            FlightPhase.SUPERCRUISE_SCA,
        ):
            return False
        if situation.gui_focus not in (None, 0) or not situation.window_focused or situation.dashboard_open:
            return False
        if situation.docking_computer_active and situation.phase == FlightPhase.NORMAL_SPACE_FLIGHT:
            return False
        if decision.bypass_active and decision.tier < SafetyTier.EMERGENCY:
            return False
        if not situation.beacon_active and decision.tier < SafetyTier.EMERGENCY:
            return False
        if decision.tier == SafetyTier.CLEAR:
            return False
        if (
            situation.phase == FlightPhase.SUPERCRUISE_SCOOPING
            and decision.tier < SafetyTier.EMERGENCY
            and not decision.detour_active
        ):
            return False
        if not situation.threat_in_front and decision.tier < SafetyTier.EMERGENCY:
            return False
        return True

    def apply(
        self,
        situation: CelestialSituation,
        decision: SafetyDecision,
        config: GuardConfig | None = None,
    ) -> SafetyDecision:
        """Resolve single presentation owner and single spatial audio channel outputs."""
        cfg = config if config is not None else GuardConfig()
        planetary_owns = self.planetary_owns_presentation(situation, decision)

        if planetary_owns:
            return replace(
                decision,
                detour_active=False,
                detour_entered=False,
                detour_exited=False,
                detour_cleared_geometrically=False,
                override_beacon_target=False,
                suppress_target_beacon=False,
                speech_event=None,
                speech_ko=None,
                speech_en=None,
                speech_priority=0,
                audio_cue_active=False,
                audio_level=0,
                audio_pan=0.0,
                audio_pitch_bend=1.0,
                planetary_monitor_owns_presentation=True,
            )

        if not self.audio_allowed(situation, decision, cfg, planetary_owns=False):
            return replace(
                decision,
                audio_cue_active=False,
                audio_level=0,
                audio_pan=0.0,
                audio_pitch_bend=1.0,
                planetary_monitor_owns_presentation=False,
            )

        esc_ruf = (
            decision.detour_local_ruf
            if _is_valid_vec3(decision.detour_local_ruf)
            else _escape_ruf_from_threat(situation.threat_local_ruf)
        )
        pan, pitch_bend = _compute_audio_pan_pitch(esc_ruf)
        level = (
            2
            if (
                decision.tier >= SafetyTier.EMERGENCY
                or (decision.tier == SafetyTier.ADVISORY_DETOUR and situation.threat_clearance_deg < 4.0)
            )
            else 1
        )
        return replace(
            decision,
            audio_cue_active=True,
            audio_level=level,
            audio_pan=pan,
            audio_pitch_bend=pitch_bend,
            planetary_monitor_owns_presentation=False,
        )


__all__ = [
    'SafetyPresentationArbiter',
    'compute_emergency_escape_ruf_and_dir',
    'compute_escape_tangent_ruf',
    'direction_code_from_ruf',
    'dot3',
    'emergency_action_ko_en',
    'norm3',
    'orth_unit',
    'turn_phrase_ko_en',
]
