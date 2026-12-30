"""Bilingual KO/EN ring-guidance coaching formatter and throttled NVDA monitor.

Zero Scaleform imports, zero OCR. Throttles repeated frames and debounces brief
transitions so ring-avoidance updates never spam NVDA.
"""
from __future__ import annotations

from dataclasses import replace
import math
import time
from typing import Any

from native.core.compass_geometry import compass_display_horizontal_deg

from ..i18n import format_degrees, format_ring_guidance_cue, t
from .models import (
    GuidedBeaconSolution,
    _angles_from_unit_vec,
    _clone_compass_snapshot,
    _is_finite_number,
    _norm3,
)

_DEFAULT_COOLDOWN_S = 4.0
_DEFAULT_TRANSITION_GAP_S = 1.0


def _turn_hint_from_compass_vec(
    compass_vec: tuple[float, float, float],
    *,
    lang: str | None = None,
) -> str | None:
    az, el, off, in_front, aligned = _angles_from_unit_vec(compass_vec)
    if aligned:
        return None
    lat_deg, h_deg = compass_display_horizontal_deg(az, el)
    el_abs = int(round(abs(el)))
    h_abs = int(round(abs(h_deg)))
    off_abs = max(1, int(round(off)))
    if not in_front:
        if lat_deg >= 10.0:
            return t('오른쪽 뒤로 {deg} 회전', 'turn right behind {deg}', deg=format_degrees(off_abs, lang=lang), lang=lang)
        if lat_deg <= -10.0:
            return t('왼쪽 뒤로 {deg} 회전', 'turn left behind {deg}', deg=format_degrees(off_abs, lang=lang), lang=lang)
        return t('뒤로 {deg} 회전', 'turn around {deg}', deg=format_degrees(off_abs, lang=lang), lang=lang)
    parts: list[str] = []
    if lat_deg >= 5.0:
        parts.append(t('오른쪽으로 {deg}', 'right {deg}', deg=format_degrees(h_abs, lang=lang), lang=lang))
    elif lat_deg <= -5.0:
        parts.append(t('왼쪽으로 {deg}', 'left {deg}', deg=format_degrees(h_abs, lang=lang), lang=lang))
    if el >= 5.0:
        parts.append(t('위로 {deg}', 'up {deg}', deg=format_degrees(el_abs, lang=lang), lang=lang))
    elif el <= -5.0:
        parts.append(t('아래로 {deg}', 'down {deg}', deg=format_degrees(el_abs, lang=lang), lang=lang))
    if not parts:
        return None
    return t('{dirs} 회전', 'turn {dirs}', dirs=', '.join(parts), lang=lang)


def format_ring_guidance_text(
    step_or_solution: Any,
    *,
    concise: bool = False,
    lang: str | None = None,
) -> str | None:
    """Format bilingual KO/EN status/coaching text from a ``RingStep`` or ``GuidedBeaconSolution``."""
    if step_or_solution is None:
        return None
    stage = getattr(step_or_solution, 'stage', None) or getattr(step_or_solution, 'ring_stage', None)
    ring_name = getattr(step_or_solution, 'ring_name', None)
    slant = bool(getattr(step_or_solution, 'slant_approach', False))
    path_cleared = bool(getattr(step_or_solution, 'path_just_cleared', False))

    if stage == 'direct' or path_cleared:
        if path_cleared:
            return format_ring_guidance_cue('path_clear', ring_name=ring_name, lang=lang)
        return None
    if stage not in ('around', 'away'):
        return None

    base = format_ring_guidance_cue(stage, ring_name=ring_name, slant=slant, lang=lang)
    if concise:
        return base

    compass_vec = getattr(step_or_solution, 'compass_vector', None)
    if compass_vec is None:
        guided = getattr(step_or_solution, 'guided_vector', None)
        if isinstance(guided, tuple) and len(guided) == 3 and all(_is_finite_number(c) for c in guided):
            compass_vec = guided
    if isinstance(compass_vec, tuple) and len(compass_vec) == 3 and all(math.isfinite(c) for c in compass_vec):
        hint = _turn_hint_from_compass_vec(compass_vec, lang=lang)
        if hint:
            return f'{base}, {hint}'
    return base


class RingSpeechMonitor:
    """Throttled NVDA announcement monitor for 3D ``RingGuide`` transitions."""

    def __init__(
        self,
        *,
        cooldown_s: float = _DEFAULT_COOLDOWN_S,
        transition_gap_s: float = _DEFAULT_TRANSITION_GAP_S,
    ) -> None:
        self._cooldown_s = max(0.5, float(cooldown_s))
        self._transition_gap_s = max(0.2, float(transition_gap_s))
        self.reset()

    def reset(self) -> None:
        self._was_leading: bool = False
        self._last_stage: str | None = None
        self._last_ring_key: str = ''
        self._last_spoke_mono: float = -1e9
        self._pending_detour_entered: bool = False
        self._pending_path_clear: bool = False
        self._pending_clear_ring_name: str | None = None

    @property
    def has_pending_transition(self) -> bool:
        return bool(self._pending_detour_entered or self._pending_path_clear)

    def update(
        self,
        step_or_solution: Any | None,
        *,
        verbosity: str = 'normal',
        now_mono: float | None = None,
        lang: str | None = None,
        can_speak: bool = True,
    ) -> tuple[str, int, str] | None:
        """Process one ring-guidance tick; return throttled ``(text, priority, key)`` or ``None``."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        if step_or_solution is None:
            self.reset()
            return None

        stage = getattr(step_or_solution, 'stage', None) or getattr(step_or_solution, 'ring_stage', None)
        ring_name = getattr(step_or_solution, 'ring_name', None)
        ring_key = (ring_name or '').strip().casefold()
        path_cleared = bool(getattr(step_or_solution, 'path_just_cleared', False))
        detour_entered = bool(getattr(step_or_solution, 'detour_entered', False))

        if stage in ('around', 'away') and not path_cleared:
            self._pending_path_clear = False
            self._pending_clear_ring_name = None
            if not can_speak:
                if detour_entered:
                    self._pending_detour_entered = True
                return None

            effective_detour_entered = detour_entered or self._pending_detour_entered
            self._pending_detour_entered = False
            same_state = self._was_leading and self._last_stage == stage and self._last_ring_key == ring_key
            if same_state:
                return None

            elapsed = now - self._last_spoke_mono
            if self._was_leading:
                if stage == 'away':
                    if elapsed < self._transition_gap_s:
                        return None
                elif elapsed < self._cooldown_s:
                    return None
            elif not effective_detour_entered and elapsed < self._transition_gap_s:
                return None

            if verbosity == 'quiet' and stage == 'around' and not effective_detour_entered:
                return None

            txt = format_ring_guidance_text(step_or_solution, concise=(verbosity == 'quiet'), lang=lang)
            if not txt:
                return None

            self._was_leading = True
            self._last_stage = stage
            self._last_ring_key = ring_key
            self._last_spoke_mono = now
            prio = 70 if stage == 'away' else 66
            return (txt, prio, f'ring:{stage}')

        if stage == 'direct' or path_cleared or self._pending_path_clear:
            self._pending_detour_entered = False
            if not can_speak:
                if path_cleared and self._was_leading:
                    self._pending_path_clear = True
                    self._pending_clear_ring_name = ring_name
                elif not self._pending_path_clear:
                    self._was_leading = False
                    self._last_stage = stage
                return None

            effective_path_cleared = path_cleared or self._pending_path_clear
            use_ring_name = ring_name or self._pending_clear_ring_name
            self._pending_path_clear = False
            self._pending_clear_ring_name = None
            if effective_path_cleared and self._was_leading:
                self._was_leading = False
                self._last_stage = 'direct'
                self._last_ring_key = (use_ring_name or '').strip().casefold()
                self._last_spoke_mono = now
                txt = format_ring_guidance_cue('path_clear', ring_name=use_ring_name, lang=lang)
                if txt:
                    return (txt, 60, 'ring:path_clear')
            self._was_leading = False
            self._last_stage = stage
            return None

        self._pending_detour_entered = False
        if not can_speak:
            return None
        self._was_leading = False
        self._last_stage = stage
        return None


def apply_ring_detour_to_solution(
    ring_guide: Any | None,
    solution: GuidedBeaconSolution,
    *,
    compass_snap: Any | None,
    base_goal: tuple[float, float, float],
    has_dest: bool,
    nearby_rings: tuple[Any, ...] = (),
    nearby_bodies: tuple[Any, ...] = (),
    body_physics: Any | None = None,
    ring_bypass: bool = False,
    nav_dist_now: float | None = None,
    allow_ring: bool = True,
    now: float = 0.0,
) -> GuidedBeaconSolution:
    """Apply ``RingGuide`` deflection onto a ``GuidedBeaconSolution`` when safety permits."""
    if ring_guide is None:
        return solution
    if (
        not allow_ring
        or ring_bypass
        or solution.detour_active
        or solution.safety_tier >= 3
        or not has_dest
        or not nearby_rings
        or nav_dist_now is None
        or not _is_finite_number(nav_dist_now)
        or float(nav_dist_now) <= 0.0
    ):
        ring_guide.reset()
        return solution

    target_ruf = (base_goal[0], base_goal[2], base_goal[1])
    step = ring_guide.evaluate(
        nearby_rings=nearby_rings,
        target_ruf=target_ruf,
        distance_m=float(nav_dist_now),
        now=now,
        body_physics=body_physics,
        nearby_bodies=nearby_bodies,
    )
    if step is None:
        return solution
    if step.off_compass:
        guided_vec = _norm3(step.compass_vector)
        az, el, off, in_front, aligned = _angles_from_unit_vec(guided_vec)
        return replace(
            solution,
            guided_vector=guided_vec,
            guided_azimuth_deg=az,
            guided_elevation_deg=el,
            guided_off_axis_deg=off,
            guided_in_front=in_front,
            guided_aligned=aligned,
            guided_snapshot=_clone_compass_snapshot(compass_snap, guided_vec),
            detour_active=True,
            detour_kind='ring_approach',
            detour_entered=bool(solution.detour_entered or step.detour_entered),
            detour_reason=('ring_away' if step.stage == 'away' else 'ring_approach'),
            ring_stage=step.stage,
            ring_name=step.ring_name,
            slant_approach=bool(step.slant_approach),
        )
    return replace(
        solution,
        path_just_cleared=bool(solution.path_just_cleared or step.path_just_cleared),
        ring_stage='direct',
        ring_name=step.ring_name,
        slant_approach=False,
    )


__all__ = ['RingSpeechMonitor', 'apply_ring_detour_to_solution', 'format_ring_guidance_text']
