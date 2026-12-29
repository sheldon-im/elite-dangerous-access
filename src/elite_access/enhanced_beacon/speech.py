"""Action-oriented turn directives and real-time turn countdown speech monitor."""
from __future__ import annotations

import re
import time
from typing import Any

from native.core.compass_geometry import (
    compass_display_horizontal_deg,
    compass_lateral_arc_deg,
)

from ..i18n import format_degrees, pick, t
from .models import _is_finite_number

_RE_THREAT_TOKEN = re.compile(r'\$USS_ThreatLevel:#threatLevel=([^;]+);', re.IGNORECASE)
_RE_GENERIC_TOKEN = re.compile(r'\$([A-Za-z0-9_]+)(?::[^;]*)?;')


def clean_beacon_destination_name(raw: str | None) -> str | None:
    """Convert raw Frontier ``$USS_*;`` signal tokens into clean localized player labels."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if '$' not in text:
        return text

    parts: list[str] = []
    threat_m = _RE_THREAT_TOKEN.search(text)
    threat_val = threat_m.group(1).strip() if threat_m else ''
    cleaned = _RE_THREAT_TOKEN.sub('', text)

    low = cleaned.lower()
    if '$uss_type_missiontarget;' in low or '$uss_mission;' in low:
        parts.append(pick('임무 신호원', 'Mission signal source'))
        cleaned = re.sub(r'\$USS_(?:Type_MissionTarget|Mission|);', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\$USS;', '', cleaned, flags=re.IGNORECASE)
    elif '$uss;' in low:
        parts.append(pick('미확인 신호원', 'Signal source'))
        cleaned = re.sub(r'\$USS;', '', cleaned, flags=re.IGNORECASE)

    def _replace_tok(m: re.Match[str]) -> str:
        name = m.group(1)
        for prefix in ('USS_Type_', 'USS_', 'MissionUtil_'):
            if name.startswith(prefix):
                name = name[len(prefix):]
        name = name.removesuffix('_Name').removesuffix('_name')
        name = re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', name.replace('_', ' ')).strip()
        return name

    rem = re.sub(r'\s+', ' ', _RE_GENERIC_TOKEN.sub(_replace_tok, cleaned)).strip(' ,;')
    if rem and rem not in parts:
        parts.append(rem)
    if threat_val:
        parts.append(t('위험도 {n}', 'Threat {n}', n=threat_val))
    result = ', '.join(p for p in parts if p)
    return result or None


def _detour_reason_prefix(detour_reason: str | None) -> str | None:
    if detour_reason == 'thermal':
        return pick('열 위험', 'Heat danger')
    if detour_reason == 'impact':
        return pick('충돌 위험', 'Impact danger')
    if detour_reason == 'ultra_close':
        return pick('초근접 위험', 'Too close')
    return None


def _detour_prefix(detour_kind: str | None) -> str:
    if detour_kind == 'hazard_star':
        return pick('항성 우회', 'Star detour')
    if detour_kind == 'planet_body':
        return pick('행성 우회', 'Planet detour')
    if detour_kind == 'normal_obstacle':
        return pick('장애물 우회', 'Obstacle detour')
    return pick('안전 우회', 'Detour')


def format_turn_directive(
    snapshot: Any | None,
    *,
    destination_name: str | None = None,
    detour_active: bool = False,
    detour_kind: str | None = None,
    detour_reason: str | None = None,
    detour_slew_converged: bool = True,
    concise: bool = False,
    jump_ready: bool = False,
    safe_disengage_ready: bool = False,
    lock_key_hint: str | None = None,
) -> str:
    """Format an action-oriented KO/EN turn directive aligned with 3D guide beacon polarity."""
    clean_dest = clean_beacon_destination_name(destination_name)
    src = getattr(snapshot, 'source', 'compass') if snapshot is not None else 'compass'
    if src in ('tracked', 'no_scanner') and not getattr(snapshot, 'active', False):
        return pick('스캐너 정보 없음', 'No scanner reading')
    if (
        snapshot is not None
        and not detour_active
        and src in ('cargo_scoop', 'location_pointer', 'radar_target', 'radar_contact')
    ):
        from native.hubs.scaleform import format_compass_direction

        return format_compass_direction(
            snapshot,
            destination_name=clean_dest,
            concise=concise,
            lock_key_hint=lock_key_hint,
        )

    prefix_parts: list[str] = []
    reason_txt = _detour_reason_prefix(detour_reason) if detour_active else None
    if detour_active:
        if reason_txt:
            prefix_parts.append(reason_txt)
        prefix_parts.append(_detour_prefix(detour_kind))
    elif not concise and clean_dest:
        prefix_parts.append(str(clean_dest))
    prefix = f'{", ".join(prefix_parts)}, ' if prefix_parts else ''

    if snapshot is None or not getattr(snapshot, 'active', False):
        no_dest = pick('선택된 목적지 없음', 'No destination selected')
        return f'{prefix}{no_dest}' if prefix else no_dest

    if getattr(snapshot, 'aligned', False) and not detour_active:
        if safe_disengage_ready:
            return f'{prefix}{pick("정면 정렬, 안전 해제 가능", "Aligned ahead, safe disengage ready")}'
        if jump_ready:
            return f'{prefix}{pick("정면 정렬, 점프 가능", "Aligned ahead, ready to jump")}'
        return f'{prefix}{pick("정면 정렬", "Aligned ahead")}'

    raw_az = getattr(snapshot, 'azimuth_deg', 0.0)
    raw_el = getattr(snapshot, 'elevation_deg', 0.0)
    raw_off = getattr(snapshot, 'off_axis_deg', 0.0)
    az = float(raw_az) if _is_finite_number(raw_az) else 0.0
    el = float(raw_el) if _is_finite_number(raw_el) else 0.0
    off = max(1, int(round(float(raw_off)))) if _is_finite_number(raw_off) else 1
    in_front = bool(getattr(snapshot, 'in_front', True))
    lat_deg, h_deg = compass_display_horizontal_deg(az, el)

    el_abs = int(round(abs(el)))
    if el >= 5.0:
        v_part = t('위로 {deg}', 'up {deg}', deg=format_degrees(el_abs))
    elif el <= -5.0:
        v_part = t('아래로 {deg}', 'down {deg}', deg=format_degrees(el_abs))
    else:
        v_part = None

    if in_front:
        h_abs = int(round(abs(h_deg)))
        if lat_deg >= 5.0:
            h_part = t('오른쪽으로 {deg}', 'right {deg}', deg=format_degrees(h_abs))
        elif lat_deg <= -5.0:
            h_part = t('왼쪽으로 {deg}', 'left {deg}', deg=format_degrees(h_abs))
        else:
            h_part = None

        if h_part and v_part:
            core = t('{h}, {v} 회전', 'Turn {h}, {v}', h=h_part, v=v_part)
        elif h_part:
            core = t('{h} 회전', 'Turn {h}', h=h_part)
        elif v_part:
            core = t('{v} 회전', 'Pitch {v}', v=v_part)
        elif detour_active and detour_slew_converged:
            hold_txt = pick(
                f'{_detour_prefix(detour_kind)} 방향 유지',
                f'Hold {_detour_prefix(detour_kind).lower()} heading',
            )
            return f'{reason_txt}, {hold_txt}' if reason_txt else hold_txt
        elif detour_active:
            if abs(el) >= abs(lat_deg):
                core = t('위로 {deg} 회전', 'Pitch up {deg}', deg=format_degrees(max(1, el_abs))) if el >= 0 else t('아래로 {deg} 회전', 'Pitch down {deg}', deg=format_degrees(max(1, el_abs)))
            else:
                core = t('오른쪽으로 {deg} 회전', 'Turn right {deg}', deg=format_degrees(max(1, int(round(abs(h_deg)))))) if h_deg >= 0 else t('왼쪽으로 {deg} 회전', 'Turn left {deg}', deg=format_degrees(max(1, int(round(abs(h_deg))))))
        else:
            core = pick('정면 정렬', 'Aligned ahead')
        return f'{prefix}{core}'

    # Rear hemisphere: give unmistakable turn direction + total angle
    if lat_deg >= 10.0:
        rear_core = t('오른쪽 뒤로 {deg} 회전', 'Turn right behind {deg}', deg=format_degrees(off))
    elif lat_deg <= -10.0:
        rear_core = t('왼쪽 뒤로 {deg} 회전', 'Turn left behind {deg}', deg=format_degrees(off))
    else:
        rear_core = t('뒤로 {deg} 회전', 'Turn around {deg}', deg=format_degrees(off))
    if v_part:
        core = f'{rear_core}, {v_part}'
    else:
        core = rear_core
    return f'{prefix}{core}'


class TurnCountdownMonitor:
    """Real-time turning countdown monitor (AttitudeSpeechMonitor-style) for Enhanced 3D Beacon.

    Emits concise adaptive remaining-angle callouts while actively steering:
    - Large angles (>= 60 deg): 30 deg steps (150, 120, 90, 60)
    - Closer angles (< 60 deg): 15 deg steps (45, 30, 15)
    - Settled exact-angle readout (~0.38s after steering pauses) when outside aligned cone.
    - Rate-limited and cooldown-synced with manual `Left Alt + G` reads.
    """

    def __init__(
        self,
        *,
        step_cooldown_s: float = 0.42,
        settle_delay_s: float = 0.38,
        manual_suppress_s: float = 2.0,
    ) -> None:
        self._step_cooldown_s = max(0.15, float(step_cooldown_s))
        self._settle_delay_s = max(0.15, float(settle_delay_s))
        self._manual_suppress_s = max(0.5, float(manual_suppress_s))
        self.reset()

    def reset(self) -> None:
        self._seeded = False
        self._last_off: float | None = None
        self._milestone_ref_off: float | None = None
        self._last_az: float | None = None
        self._last_el: float | None = None
        self._anchor_off: float | None = None
        self._last_move_mono: float = -1e9
        self._moving = False
        self._last_step_spoke_mono: float = -1e9
        self._last_step_bucket: int | None = None
        self._last_settled_off: float | None = None
        self._last_manual_mono: float = -1e9
        self._was_detour = False

    def note_manual_read(self, now_mono: float | None = None) -> None:
        """Suppress immediate redundant whisper/countdown right after manual Left Alt + G."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        self._last_manual_mono = now
        self._moving = False

    @staticmethod
    def _crossed_countdown_milestone(prev_off: float, cur_off: float) -> int | None:
        """Return crossed adaptive countdown milestone when turning CLOSER (or meaningfully wider)."""
        milestones = (15, 30, 45, 60, 90, 120, 150)
        if cur_off < prev_off:
            crossed = [m for m in milestones if cur_off <= m < prev_off]
            return min(crossed) if crossed else None
        if cur_off > prev_off:
            crossed = [m for m in milestones if prev_off < m <= cur_off]
            return max(crossed) if crossed else None
        return None

    @staticmethod
    def _format_step_callout(milestone_deg: int, *, az: float, el: float, in_front: bool) -> str:
        deg_s = format_degrees(milestone_deg)
        lat_deg = compass_lateral_arc_deg(az, el)
        if not in_front:
            if lat_deg >= 10.0:
                return t('오른쪽 뒤 {deg}', 'Right behind {deg}', deg=deg_s)
            if lat_deg <= -10.0:
                return t('왼쪽 뒤 {deg}', 'Left behind {deg}', deg=deg_s)
            return t('뒤 {deg}', 'Behind {deg}', deg=deg_s)
        if abs(el) > abs(lat_deg) * 1.25 and abs(el) >= 10.0:
            if el > 0.0:
                return t('위로 {deg}', 'Up {deg}', deg=deg_s)
            return t('아래로 {deg}', 'Down {deg}', deg=deg_s)
        if lat_deg >= 6.0:
            return t('오른쪽으로 {deg}', 'Right {deg}', deg=deg_s)
        if lat_deg <= -6.0:
            return t('왼쪽으로 {deg}', 'Left {deg}', deg=deg_s)
        if el > 0.0:
            return t('위로 {deg}', 'Up {deg}', deg=deg_s)
        if el < 0.0:
            return t('아래로 {deg}', 'Down {deg}', deg=deg_s)
        return deg_s

    def update(
        self,
        snapshot: Any | None,
        *,
        detour_active: bool = False,
        detour_kind: str | None = None,
        detour_reason: str | None = None,
        detour_entered: bool = False,
        path_just_cleared: bool = False,
        detour_slew_converged: bool = True,
        suppress_detour_transitions: bool = False,
        verbosity: str = 'normal',
        aligned_suppress_deg: float = 9.0,
        angular_speed_deg_s: float | None = None,
        now_mono: float | None = None,
    ) -> tuple[str, int, str] | None:
        """Process one guided compass tick; return optional ``(text, priority, key)``."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        if snapshot is None or not getattr(snapshot, 'active', False):
            if path_just_cleared:
                self.reset()
                self._last_step_spoke_mono = now
                return (pick('경로 개방', 'Path clear'), 60, 'beacon:path_clear')
            self.reset()
            return None

        raw_az = getattr(snapshot, 'azimuth_deg', 0.0)
        raw_el = getattr(snapshot, 'elevation_deg', 0.0)
        raw_off = getattr(snapshot, 'off_axis_deg', 0.0)
        az = float(raw_az) if _is_finite_number(raw_az) else 0.0
        el = float(raw_el) if _is_finite_number(raw_el) else 0.0
        off = float(raw_off) if _is_finite_number(raw_off) else 0.0
        in_front = bool(getattr(snapshot, 'in_front', True))
        aligned = bool(getattr(snapshot, 'aligned', False)) and not detour_active

        # High-value state transitions fire even in quiet verbosity (unless SafetyDecision handles them).
        if path_just_cleared:
            self._was_detour = False
            self._moving = False
            self._last_step_bucket = None
            self._last_settled_off = None
            self._last_step_spoke_mono = now
            self._seeded = True
            self._last_off = self._anchor_off = self._milestone_ref_off = off
            self._last_az = az
            self._last_el = el
            if suppress_detour_transitions:
                return None
            if aligned:
                return (pick('경로 개방, 정면 정렬', 'Path clear, aligned ahead'), 62, 'beacon:path_clear')
            return (pick('경로 개방', 'Path clear'), 60, 'beacon:path_clear')

        if detour_entered:
            self._was_detour = True
            self._moving = False
            self._last_step_bucket = None
            self._last_settled_off = None
            self._last_step_spoke_mono = now
            self._seeded = True
            self._last_off = self._anchor_off = self._milestone_ref_off = off
            self._last_az = az
            self._last_el = el
            if suppress_detour_transitions:
                return None
            text = format_turn_directive(
                snapshot,
                detour_active=True,
                detour_kind=detour_kind,
                detour_reason=detour_reason,
                detour_slew_converged=detour_slew_converged,
                concise=True,
            )
            if detour_reason in ('thermal', 'impact', 'ultra_close'):
                return (text, 75, f'beacon:detour_danger:{detour_reason}')
            return (text, 66, 'beacon:detour_enter')

        if not self._seeded:
            self._seeded = True
            self._last_off = self._anchor_off = self._milestone_ref_off = off
            self._last_az = az
            self._last_el = el
            self._was_detour = detour_active
            return None

        self._last_off = off
        self._last_az = az
        self._last_el = el
        self._was_detour = detour_active

        if verbosity == 'quiet':
            return None

        if aligned or off <= aligned_suppress_deg:
            self._moving = False
            self._last_step_bucket = None
            self._milestone_ref_off = off
            return None

        if (now - self._last_manual_mono) < self._manual_suppress_s:
            self._milestone_ref_off = off
            return None

        if self._anchor_off is None or abs(off - self._anchor_off) >= 3.0:
            self._moving = True
            self._last_move_mono = now
            self._anchor_off = off
        elif _is_finite_number(angular_speed_deg_s) and float(angular_speed_deg_s) >= 6.0:
            # 1-hop ShipPhysicsComponent confirms active ship rotation during slow deliberate turns
            self._moving = True
            self._last_move_mono = now

        # 1. Active turning milestone countdown (30 deg far, 15 deg near; works at 20 Hz+)
        ref_off = self._milestone_ref_off
        if self._moving and ref_off is not None and (now - self._last_step_spoke_mono) >= self._step_cooldown_s:
            milestone = self._crossed_countdown_milestone(ref_off, off)
            if milestone is not None and milestone != self._last_step_bucket:
                self._last_step_bucket = milestone
                self._milestone_ref_off = off
                self._last_step_spoke_mono = now
                self._last_settled_off = float(milestone)
                spoken_deg = milestone
                if (
                    getattr(snapshot, 'source', None) == 'cargo_scoop'
                    and not detour_active
                    and not getattr(snapshot, 'scoop_out_of_cone', False)
                ):  # the scoop panel's doubled scale, not a detour or a radar direction
                    from native.hubs.scaleform import cargo_scoop_true_deg

                    spoken_deg = round(cargo_scoop_true_deg(milestone))
                text = self._format_step_callout(spoken_deg, az=az, el=el, in_front=in_front)
                return (text, 46, f'beacon:countdown:{milestone}')

        # 2. Settled exact-angle turn directive once steering pauses
        if self._moving and (now - self._last_move_mono) >= self._settle_delay_s:
            self._moving = False
            self._milestone_ref_off = off
            if self._last_settled_off is None or abs(off - self._last_settled_off) >= 6.0:
                if (now - self._last_step_spoke_mono) >= 0.9:
                    self._last_settled_off = off
                    self._last_step_spoke_mono = now
                    text = format_turn_directive(
                        snapshot,
                        detour_active=detour_active,
                        detour_kind=detour_kind,
                        detour_slew_converged=detour_slew_converged,
                        concise=True,
                    )
                    return (text, 45, 'beacon:turn_settle')

        return None
