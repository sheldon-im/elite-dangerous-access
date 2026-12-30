"""Live DSS (Detailed Surface Scanner) guidance engine combining native pools and SaaHUDApp.

Uses verified read-only snapshots from ``native.hubs.universe.read_dss_native_state`` and
``native.hubs.scaleform.read_saa_hud`` to provide:
- bilingual KO/EN entry, body-change, probe-launch, status-warning, and milestone speech,
- continuous Synthizer stereo/pitch aim audio toward optimal probe pattern targets (or ring lock),
- front/back view tracking, over-efficiency warnings, and post-scan biological/geological filter announcements.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any, Callable

from ._spatial_synth import _elevation_pitch_bend
from .dss_guide import (
    DSS_AIM_MAX_GAIN,
    DSS_COVERAGE_MILESTONES,
    DssAudioBackend,
)
from .i18n import pick, plural_en, t

DSS_SESSION_LOCK_ENTER_DEG = 5.0
DSS_SESSION_LOCK_EXIT_DEG = 8.0
DSS_SESSION_REANNOUNCE_COOLDOWN_S = 1.8
DSS_SESSION_REANNOUNCE_MIN_DELTA_DEG = 8.0
DSS_SESSION_MISS_COOLDOWN_S = 2.0


@dataclass(frozen=True)
class ProbePatternTarget:
    """One recommended probe aim point on the planetary sphere (screen angle + incidence)."""

    label_ko: str
    label_en: str
    screen_angle_deg: float
    incidence_deg: float
    side: str = 'front'

    @property
    def label(self) -> str:
        return pick(self.label_ko, self.label_en)


def build_probe_pattern(efficiency_target: int | None) -> tuple[ProbePatternTarget, ...]:
    """Return a balanced probe sequence sized for the body's efficiency target."""
    eff = efficiency_target if type(efficiency_target) is int and efficiency_target > 0 else 7
    front_center = ProbePatternTarget('앞면 중앙', 'front center', 0.0, 0.0, 'front')
    back_center = ProbePatternTarget('뒷면 중앙', 'back center', 0.0, 0.0, 'back')

    if eff == 1:
        return (front_center,)
    if eff == 2:
        return (front_center, back_center)
    if eff == 3:
        return (
            front_center,
            ProbePatternTarget('상단 가장자리', 'top edge', 0.0, 80.0, 'front'),
            ProbePatternTarget('하단 가장자리', 'bottom edge', 180.0, 80.0, 'front'),
        )
    if eff == 4:
        return (
            front_center,
            ProbePatternTarget('오른쪽 65도', 'right 65 degrees', 90.0, 65.0, 'front'),
            ProbePatternTarget('왼쪽 65도', 'left 65 degrees', 270.0, 65.0, 'front'),
            back_center,
        )
    if eff in (5, 6):
        ring_deg = 65.0
        pts = [
            front_center,
            ProbePatternTarget('상단 65도', 'top 65 degrees', 0.0, ring_deg, 'front'),
            ProbePatternTarget('오른쪽 65도', 'right 65 degrees', 90.0, ring_deg, 'front'),
            ProbePatternTarget('하단 65도', 'bottom 65 degrees', 180.0, ring_deg, 'front'),
            ProbePatternTarget('왼쪽 65도', 'left 65 degrees', 270.0, ring_deg, 'front'),
        ]
        if eff >= 6:
            pts.append(back_center)
        return tuple(pts)

    # 7+ probes: front center, evenly spaced outer ring at 75 deg, and back center (plus extra back ring if >= 8)
    ring_count = 5 if eff == 7 else min(6, max(4, eff - 3))
    pts = [front_center]
    step = 360.0 / ring_count
    for i in range(ring_count):
        ang = round(i * step, 1)
        ko, en = _sector_name(ang)
        pts.append(ProbePatternTarget(f'{ko} 75도', f'{en} 75 degrees', ang, 75.0, 'front'))
    pts.append(back_center)
    extra = eff - len(pts)
    for i in range(max(0, extra)):
        ang = round((i * (360.0 / max(1, extra))) % 360.0, 1)
        ko, en = _sector_name(ang)
        pts.append(ProbePatternTarget(f'뒷면 {ko} 60도', f'back {en} 60 degrees', ang, 60.0, 'back'))
    return tuple(pts)


def _sector_name(screen_angle_deg: float) -> tuple[str, str]:
    ang = screen_angle_deg % 360.0
    if ang < 22.5 or ang >= 337.5:
        return ('상단', 'top')
    if ang < 67.5:
        return ('오른쪽 위', 'upper right')
    if ang < 112.5:
        return ('오른쪽', 'right')
    if ang < 157.5:
        return ('오른쪽 아래', 'lower right')
    if ang < 202.5:
        return ('하단', 'bottom')
    if ang < 247.5:
        return ('왼쪽 아래', 'lower left')
    if ang < 292.5:
        return ('왼쪽', 'left')
    return ('왼쪽 위', 'upper left')


def _sphere_vec(incidence_deg: float, screen_angle_deg: float) -> tuple[float, float, float]:
    inc = math.radians(max(0.0, min(180.0, incidence_deg)))
    ang = math.radians(screen_angle_deg)
    sin_i = math.sin(inc)
    return (sin_i * math.sin(ang), sin_i * math.cos(ang), math.cos(inc))


def _great_circle_deg(inc_a: float, ang_a: float, inc_b: float, ang_b: float) -> float:
    ax, ay, az = _sphere_vec(inc_a, ang_a)
    bx, by, bz = _sphere_vec(inc_b, ang_b)
    cx = ay * bz - az * by
    cy = az * bx - ax * bz
    cz = ax * by - ay * bx
    dot = max(-1.0, min(1.0, ax * bx + ay * by + az * bz))
    return math.degrees(math.atan2(math.sqrt(cx * cx + cy * cy + cz * cz), dot))


def _format_speed_limit(speed_m_s: float | None) -> str:
    if speed_m_s is None or not math.isfinite(speed_m_s) or speed_m_s <= 0.0:
        return ''
    if speed_m_s >= 1000.0:
        km_s = speed_m_s / 1000.0
        return t('최대 속도 {v}km/s', 'max speed {v} km/s', v=f'{km_s:.0f}' if km_s >= 100 else f'{km_s:.1f}')
    return t('최대 속도 {v}m/s', 'max speed {v} m/s', v=f'{speed_m_s:.0f}')


def _format_steering_text(
    err_right: float,
    err_up: float,
    off_axis_deg: float,
    *,
    locked: bool,
    is_miss: bool,
    is_ring: bool,
) -> str:
    if is_ring and locked:
        return pick('고리 조준 정렬', 'Ring aimed')
    if locked:
        return pick('목표 조준 정렬', 'Target centred')
    mag = math.hypot(err_right, err_up)
    if mag <= 1e-6:
        return pick('거의 중앙', 'almost centred')
    parts: list[str] = []
    if is_miss:
        parts.append(pick('빗나감', 'Miss'))
    # Decompose screen-space steering vector into crisp directional components.
    # Suppress minor orthogonal drift below 20% of the dominant axis so speech stays concise.
    abs_r, abs_u = abs(err_right), abs(err_up)
    dom = max(abs_r, abs_u)
    if abs_r >= dom * 0.2:
        parts.append(pick('오른쪽', 'right') if err_right > 0 else pick('왼쪽', 'left'))
    if abs_u >= dom * 0.2:
        parts.append(pick('위', 'up') if err_up > 0 else pick('아래', 'down'))
    deg_val = round(off_axis_deg, 1 if off_axis_deg < 5.0 else None)
    if isinstance(deg_val, float) and deg_val.is_integer():
        deg_val = int(deg_val)
    direction = ' '.join(parts) if parts else pick('중앙', 'center')
    if off_axis_deg > 0.0:
        return t('{dir} {deg}도', '{dir} {deg} degrees', dir=direction, deg=deg_val)
    return direction


@dataclass(frozen=True)
class DssSessionAim:
    """Computed real-time aim vector, audio parameters, and concise KO/EN cue."""

    off_axis_deg: float
    err_right_px: float
    err_up_px: float
    cur_incidence_deg: float | None
    cur_screen_angle_deg: float | None
    is_ring: bool
    is_miss: bool
    locked: bool
    pan: float
    pitch_bend: float
    gain: float
    direction_text: str


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def compute_dss_aim_error(
    hud_snap: Any,
    target: ProbePatternTarget,
    *,
    is_ring: bool = False,
    was_locked: bool = False,
    lock_enter_deg: float = DSS_SESSION_LOCK_ENTER_DEG,
    lock_exit_deg: float = DSS_SESSION_LOCK_EXIT_DEG,
) -> DssSessionAim | None:
    """Compute screen-space steering error and spherical off-axis angle from live SaaHudSnapshot."""
    if hud_snap is None or not getattr(hud_snap, 'active', False):
        return None
    from native.hubs.scaleform import interpolate_angle_to_px, interpolate_incidence_deg
    angle_kind = getattr(hud_snap, 'angle_kind', 'none') or 'none'
    dot_x = getattr(hud_snap, 'target_dot_x_px', None)
    dot_y = getattr(hud_snap, 'target_dot_y_px', None)
    dot_dist = getattr(hud_snap, 'target_dot_dist_px', None)
    ticks = getattr(hud_snap, 'tick_distances_px', ()) or ()
    dot_vis = getattr(hud_snap, 'target_dot_visible', None)
    raw_screen_ang = getattr(hud_snap, 'screen_angle_deg', None)
    screen_ang = float(raw_screen_ang) if _is_finite_number(raw_screen_ang) else None

    ring_hit = (angle_kind == 'ring')
    is_miss = (angle_kind == 'miss')

    if ring_hit and (is_ring or dot_x is None or dot_y is None):
        return DssSessionAim(
            off_axis_deg=0.0,
            err_right_px=0.0,
            err_up_px=0.0,
            cur_incidence_deg=None,
            cur_screen_angle_deg=screen_ang,
            is_ring=True,
            is_miss=False,
            locked=True,
            pan=0.0,
            pitch_bend=1.0,
            gain=0.0,
            direction_text=pick('고리 조준 정렬', 'Ring aimed'),
        )

    if dot_vis is False or not _is_finite_number(dot_x) or not _is_finite_number(dot_y):
        return None
    if dot_dist is not None and not _is_finite_number(dot_dist):
        return None

    dot_x = float(dot_x)
    dot_y = float(dot_y)
    if dot_dist is None:
        dot_dist = math.hypot(dot_x, dot_y)
        if not math.isfinite(dot_dist):
            return None
    else:
        dot_dist = float(dot_dist)

    # Current incidence angle from HUD text when available, else interpolated from tick distances.
    raw_inc = getattr(hud_snap, 'angle_deg', None) if angle_kind == 'angle' else None
    cur_inc = float(raw_inc) if _is_finite_number(raw_inc) else None
    if cur_inc is None:
        cur_inc = interpolate_incidence_deg(dot_dist, ticks)

    cur_ang = screen_ang
    if cur_ang is None and dot_dist > 1e-6:
        cur_ang = (math.degrees(math.atan2(dot_x, -dot_y)) % 360.0)

    # When missing the planet or targeting a ring, steer directly back toward planet center (0, 0).
    if is_miss or is_ring or target.incidence_deg <= 0.0:
        tx, ty = 0.0, 0.0
        tgt_inc, tgt_ang = 0.0, 0.0
    else:
        tgt_px = interpolate_angle_to_px(target.incidence_deg, ticks)
        if tgt_px is None:
            tx, ty = 0.0, 0.0
            tgt_inc, tgt_ang = 0.0, 0.0
        else:
            rad = math.radians(target.screen_angle_deg)
            tx = math.sin(rad) * tgt_px
            ty = -math.cos(rad) * tgt_px
            tgt_inc, tgt_ang = target.incidence_deg, target.screen_angle_deg

    # Flash +X is right, +Y is down -> steering up is (dot_y - ty).
    err_right = tx - dot_x
    err_up = dot_y - ty
    err_mag = math.hypot(err_right, err_up)

    if cur_inc is not None and cur_ang is not None:
        off_axis_deg = _great_circle_deg(cur_inc, cur_ang, tgt_inc, tgt_ang)
    elif ticks:
        est = interpolate_incidence_deg(err_mag, ticks)
        off_axis_deg = est if est is not None else 0.0
    else:
        off_axis_deg = 0.0 if err_mag < 25.0 else min(180.0, err_mag / 20.0)

    if is_ring:
        locked = ring_hit
    elif is_miss:
        locked = False
    else:
        threshold = lock_exit_deg if was_locked else lock_enter_deg
        locked = off_axis_deg <= threshold

    if locked or err_mag <= 1e-6:
        pan = 0.0
        pitch_bend = 1.0
        gain = 0.0
    else:
        pan = max(-1.0, min(1.0, err_right / err_mag))
        elev_deg = math.degrees(math.atan2(err_up, max(abs(err_right), 1e-6)))
        pitch_bend = _elevation_pitch_bend(elev_deg)
        gain = round(DSS_AIM_MAX_GAIN * min(1.0, 0.32 + 0.68 * (off_axis_deg / 90.0)), 4)

    text = _format_steering_text(
        err_right,
        err_up,
        off_axis_deg,
        locked=locked,
        is_miss=is_miss,
        is_ring=(is_ring or ring_hit),
    )
    return DssSessionAim(
        off_axis_deg=round(off_axis_deg, 2),
        err_right_px=round(err_right, 2),
        err_up_px=round(err_up, 2),
        cur_incidence_deg=cur_inc,
        cur_screen_angle_deg=cur_ang,
        is_ring=(is_ring or ring_hit),
        is_miss=is_miss,
        locked=locked,
        pan=round(pan, 4),
        pitch_bend=round(pitch_bend, 4),
        gain=gain,
        direction_text=text,
    )


def _format_status_warning(kind: str, max_speed_m_s: float | None) -> str:
    if kind == 'too_fast':
        lim = _format_speed_limit(max_speed_m_s)
        return (
            t('속도가 너무 빠릅니다, {lim}', 'Too fast to launch probe, {lim}', lim=lim)
            if lim
            else pick('속도가 너무 빠릅니다', 'Too fast to launch probe')
        )
    if kind == 'too_close':
        return pick('행성에 너무 가깝습니다', 'Too close to planet')
    if kind == 'out_of_range':
        return pick('사거리 밖입니다', 'Out of range')
    if kind == 'out_of_ammo':
        return pick('프로브를 재장전할 수 없습니다', 'Out of probes')
    if kind == 'reloading':
        return pick('프로브 재장전 중', 'Reloading probe')
    return ''


def _format_side_label(side: str) -> str:
    if side == 'back':
        return pick('뒷면 보기', 'Back view')
    if side == 'front':
        return pick('앞면 보기', 'Front view')
    return pick('면 미확인', 'Side unknown')


class DssSessionGuide:
    """Stateful live DSS guide coordinating audio, pattern targeting, and event speech."""

    def __init__(
        self,
        *,
        audio: Any = None,
        audio_enabled: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        if audio is not None:
            self._audio = audio
            self._owns_audio = False
        elif audio_enabled:
            self._audio = DssAudioBackend()
            self._owns_audio = True
        else:
            self._audio = None
            self._owns_audio = False
        self._closed = False
        self.reset()

    def reset(self) -> None:
        self._active = False
        self._body_id: int | None = None
        self._body_name: str | None = None
        self._efficiency_target: int | None = None
        self._remaining_probes: int | None = None
        self._total_probes: int | None = None
        self._active_probes_count = 0
        self._coverage_pct = 0
        self._num_impacts: int | None = None
        self._impacts_over_efficiency = False
        self._planet_side = 'unknown'
        self._status_kind = ''
        self._max_launch_speed_m_s: float | None = None
        self._is_ring = False
        self._active_filter: str | None = None
        self._scan_complete = False
        self._milestones_spoken: set[int] = set()
        self._pattern: tuple[ProbePatternTarget, ...] = build_probe_pattern(None)
        self._pattern_idx = 0
        self._locked = False
        self._last_aim: DssSessionAim | None = None
        self._last_aim_spoken_at = -math.inf
        self._last_miss_spoken_at = -math.inf
        self._last_hud = None
        self._last_native = None
        self.silence()

    def silence(self) -> None:
        if not self._closed and self._audio is not None:
            self._audio.silence()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_audio and self._audio is not None:
            self._audio.close()
        elif self._audio is not None:
            self._audio.silence()

    @property
    def current_target(self) -> ProbePatternTarget:
        if not self._pattern:
            self._pattern = build_probe_pattern(self._efficiency_target)
            self._pattern_idx = 0
        return self._pattern[self._pattern_idx % len(self._pattern)]

    def _reset_for_body(self, *, body_id: int | None, body_name: str | None, eff_target: int | None) -> None:
        self._body_id = body_id
        self._body_name = body_name
        self._efficiency_target = eff_target
        self._pattern = build_probe_pattern(eff_target)
        self._pattern_idx = 0
        self._coverage_pct = 0
        self._num_impacts = None
        self._impacts_over_efficiency = False
        self._scan_complete = False
        self._milestones_spoken.clear()
        self._locked = False
        self._last_aim = None
        self._last_aim_spoken_at = -math.inf
        self._last_miss_spoken_at = -math.inf
        self._remaining_probes = None
        self._active_probes_count = 0
        self._status_kind = ''
        self._active_filter = None

    def _resolve_side(self, native_snap: Any, hud_snap: Any) -> str:
        hud_side = getattr(hud_snap, 'planet_side', 'unknown') if hud_snap is not None else 'unknown'
        if hud_side in ('front', 'back'):
            return hud_side
        nat_side = getattr(native_snap, 'planet_side', None) if native_snap is not None else None
        if nat_side == 1:
            return 'back'
        if nat_side == 0:
            return 'front'
        return 'unknown'

    def update(
        self,
        native_snap: Any,
        hud_snap: Any,
        *,
        fallback_body_name: str | None = None,
        dashboard_open: bool = False,
        foreground: bool = True,
    ) -> list[tuple[str, str]]:
        native_active = bool(getattr(native_snap, 'active', False))
        hud_active = bool(getattr(hud_snap, 'active', False))
        if self._closed or not (native_active or hud_active):
            self.silence()
            return []

        native_snap = native_snap if native_active else None
        hud_snap = hud_snap if hud_active else None
        self._last_native = native_snap
        self._last_hud = hud_snap
        said: list[tuple[str, str]] = []
        now = self._clock()

        body_id = getattr(native_snap, 'target_body_id', None) if native_snap is not None else None
        raw_name = (getattr(hud_snap, 'target_name', None) if hud_snap is not None else None) or fallback_body_name
        body_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None

        eff_target = getattr(hud_snap, 'efficiency_target', None) if hud_snap is not None else None
        rem_probes = (
            getattr(hud_snap, 'remaining_probes', None)
            if hud_snap is not None and getattr(hud_snap, 'remaining_probes', None) is not None
            else (getattr(native_snap, 'remaining_probes', None) if native_snap is not None else None)
        )
        tot_probes = (
            getattr(hud_snap, 'total_probes', None)
            if hud_snap is not None and getattr(hud_snap, 'total_probes', None) is not None
            else (getattr(native_snap, 'total_probes', None) if native_snap is not None else None)
        )
        ap_cnt = getattr(native_snap, 'active_probes_count', 0) if native_snap is not None else 0
        is_ring = bool(getattr(native_snap, 'is_ring', False)) if native_snap is not None else False
        max_spd = getattr(native_snap, 'max_launch_speed_m_s', None) if native_snap is not None else None
        if max_spd is not None:
            self._max_launch_speed_m_s = max_spd
        self._is_ring = is_ring

        entering = not self._active
        body_changed = (
            self._active
            and (
                (body_id is not None and self._body_id is not None and body_id != self._body_id)
                or (body_name is not None and self._body_name is not None and body_name.casefold() != self._body_name.casefold())
            )
        )
        if entering or body_changed:
            self._reset_for_body(body_id=body_id, body_name=body_name, eff_target=eff_target)
            self._active = True
            self._total_probes = tot_probes
            self._remaining_probes = rem_probes
            self._active_probes_count = ap_cnt
            self._planet_side = self._resolve_side(native_snap, hud_snap)
            parts = [
                t('지표면 스캐너 활성, {body}', 'Surface scanner active, {body}', body=body_name)
                if body_name
                else pick('지표면 스캐너 활성', 'Surface scanner active')
            ]
            if is_ring:
                parts.append(pick('고리 대상', 'ring target'))
            elif type(eff_target) is int and eff_target > 0:
                parts.append(t('효율 목표 {n}개', 'efficiency target {n}', n=eff_target))
            if type(rem_probes) is int:
                parts.append(t('프로브 {n}개 남음', '{probes} remaining', n=rem_probes, probes=plural_en(rem_probes, 'probe')))
            said.append(('dss:enter', ', '.join(parts)))
        else:
            if body_id is not None and self._body_id is None:
                self._body_id = body_id
            if body_name is not None and self._body_name is None:
                self._body_name = body_name
            if type(eff_target) is int and eff_target > 0 and self._efficiency_target != eff_target:
                self._efficiency_target = eff_target
                self._pattern = build_probe_pattern(eff_target)
                self._pattern_idx = min(self._pattern_idx, len(self._pattern) - 1)
            if type(tot_probes) is int:
                self._total_probes = tot_probes

            # Probe launch detection -> advance recommended target automatically.
            launched = (
                (self._remaining_probes is not None and rem_probes is not None and rem_probes < self._remaining_probes)
                or (ap_cnt > self._active_probes_count)
            )
            if rem_probes is not None:
                self._remaining_probes = rem_probes
            self._active_probes_count = ap_cnt
            if launched and not self._scan_complete:
                if not is_ring and len(self._pattern) > 1:
                    self._pattern_idx = (self._pattern_idx + 1) % len(self._pattern)
                    self._locked = False
                    nxt = self.current_target
                    msg = t('프로브 발사, 다음 목표 {lbl}', 'Probe launched, next target {lbl}', lbl=nxt.label)
                    if nxt.side != self._planet_side and self._planet_side in ('front', 'back'):
                        msg += ', ' + pick('V 키로 반대면 전환', 'press V to flip view')
                    said.append(('dss:launch', msg))
                else:
                    said.append(('dss:launch', pick('프로브 발사', 'Probe launched')))

        # Front / back view transition
        side = self._resolve_side(native_snap, hud_snap)
        if not entering and side in ('front', 'back') and side != self._planet_side and self._planet_side in ('front', 'back'):
            self._planet_side = side
            said.append(('dss:side', _format_side_label(side)))
        elif side in ('front', 'back'):
            self._planet_side = side

        # Probe status warnings (too_fast, too_close, out_of_range, out_of_ammo, reloading)
        if hud_snap is not None:
            new_status = getattr(hud_snap, 'status_kind', '')
            if new_status != self._status_kind:
                prev_status = self._status_kind
                self._status_kind = new_status
                if new_status in ('too_fast', 'too_close', 'out_of_range', 'out_of_ammo', 'reloading'):
                    txt = _format_status_warning(new_status, self._max_launch_speed_m_s)
                    if txt:
                        said.append(('dss:status', txt))
                elif prev_status in ('too_fast', 'too_close', 'out_of_range', 'out_of_ammo', 'reloading') and new_status == '':
                    said.append(('dss:status', pick('발사 준비 완료', 'Ready to launch')))

        # Impact count & over-efficiency warning
        if hud_snap is not None:
            ni = getattr(hud_snap, 'num_impacts', None)
            if type(ni) is int:
                self._num_impacts = ni
            over = bool(getattr(hud_snap, 'impacts_over_efficiency', False))
            if over and not self._impacts_over_efficiency:
                self._impacts_over_efficiency = True
                said.append(('dss:efficiency', pick('효율 목표 프로브 수 초과', 'Efficiency target exceeded')))
            elif not over:
                self._impacts_over_efficiency = False

        # Coverage milestones & completion
        if hud_snap is not None and not self._scan_complete:
            cov = getattr(hud_snap, 'coverage_pct', None)
            if type(cov) is int and 0 <= cov <= 100:
                self._coverage_pct = max(self._coverage_pct, cov)
                if self._coverage_pct >= 100:
                    self._milestones_spoken.update(DSS_COVERAGE_MILESTONES)
                    said.extend(self._complete_scan(self._body_name))
                else:
                    crossed = [m for m in DSS_COVERAGE_MILESTONES if m <= self._coverage_pct and m not in self._milestones_spoken]
                    if crossed:
                        self._milestones_spoken.update(crossed)
                        highest = crossed[-1]
                        if self._audio is not None:
                            self._audio.play_milestone_pip(highest / 100.0)
                        said.append(('dss:coverage', t('스캔 진행률 {pct}퍼센트', 'Mapping coverage {pct} percent', pct=highest)))

        # Post-scan surface signal / genus filter cycling
        if hud_snap is not None:
            flt = getattr(hud_snap, 'active_filter', None)
            if flt and flt != self._active_filter:
                prev_flt = self._active_filter
                self._active_filter = flt
                if prev_flt is not None or self._scan_complete:
                    said.append(('dss:filter', t('필터 {name}', 'Filter {name}', name=flt)))

        # Continuous audio + debounced aim cue
        can_audio = bool(foreground and not dashboard_open and not self._scan_complete and hud_snap is not None)
        if not can_audio:
            self.silence()
            return said

        aim = compute_dss_aim_error(
            hud_snap,
            self.current_target,
            is_ring=is_ring,
            was_locked=self._locked,
        )
        if aim is None:
            self.silence()
            self._last_aim = None
            return said

        prev_locked = self._locked
        prev_aim = self._last_aim
        self._last_aim = aim
        self._locked = aim.locked

        if self._audio is not None:
            if aim.locked:
                self._audio.silence()
            else:
                self._audio.set_aim(aim.pan, aim.gain, aim.pitch_bend)

        if aim.locked and not prev_locked:
            if self._audio is not None:
                self._audio.play_lock_chime()
            self._last_aim_spoken_at = now
            said.append(('dss:locked', aim.direction_text))
        elif aim.is_miss and (now - self._last_miss_spoken_at) >= DSS_SESSION_MISS_COOLDOWN_S:
            self._last_miss_spoken_at = now
            said.append(('dss:aim', aim.direction_text))
        elif not aim.locked and not aim.is_miss and not entering:
            delta = abs(aim.off_axis_deg - prev_aim.off_axis_deg) if prev_aim is not None else math.inf
            if (
                prev_locked
                or (
                    (now - self._last_aim_spoken_at) >= DSS_SESSION_REANNOUNCE_COOLDOWN_S
                    and delta >= DSS_SESSION_REANNOUNCE_MIN_DELTA_DEG
                )
            ):
                self._last_aim_spoken_at = now
                said.append(('dss:aim', aim.direction_text))

        return said

    def _complete_scan(self, body_name: str | None) -> list[tuple[str, str]]:
        if self._scan_complete:
            return []
        self._scan_complete = True
        self._coverage_pct = 100
        self._locked = False
        self.silence()
        if self._audio is not None:
            self._audio.play_milestone_pip(1.0)
        label = body_name or self._body_name
        parts = [
            t('지표면 스캔 완료, {name}', 'Surface scan complete, {name}', name=label)
            if label
            else pick('지표면 스캔 완료', 'Surface scan complete')
        ]
        if self._num_impacts is not None and self._num_impacts > 0:
            eff = self._efficiency_target
            if eff is not None and eff > 0:
                if self._num_impacts <= eff:
                    parts.append(t(
                        '프로브 {n}개, 효율 목표 {target}개 달성',
                        '{probes}, efficiency target {target} met',
                        n=self._num_impacts,
                        probes=plural_en(self._num_impacts, 'probe'),
                        target=eff,
                    ))
                else:
                    parts.append(t(
                        '프로브 {n}개, 효율 목표 {target}개',
                        '{probes}, efficiency target {target}',
                        n=self._num_impacts,
                        probes=plural_en(self._num_impacts, 'probe'),
                        target=eff,
                    ))
        return [('dss:complete', ', '.join(parts))]

    def on_saa_scan_complete(self, body_name: str | None, probes_used: int | None, eff_target: int | None) -> None:
        if type(probes_used) is int:
            self._num_impacts = probes_used
        if type(eff_target) is int and eff_target > 0:
            self._efficiency_target = eff_target
        if body_name and not self._body_name:
            self._body_name = body_name
        self._scan_complete = True
        self._coverage_pct = 100
        self._milestones_spoken.update(DSS_COVERAGE_MILESTONES)
        self.silence()

    def cycle_next_target(self) -> str:
        if not self._pattern:
            self._pattern = build_probe_pattern(self._efficiency_target)
        self._pattern_idx = (self._pattern_idx + 1) % len(self._pattern)
        self._locked = False
        nxt = self.current_target
        msg = t(
            '다음 목표 {idx}/{total}, {lbl}',
            'Next target {idx} of {total}, {lbl}',
            idx=self._pattern_idx + 1,
            total=len(self._pattern),
            lbl=nxt.label,
        )
        if nxt.side != self._planet_side and self._planet_side in ('front', 'back'):
            msg += ', ' + pick('V 키로 반대면 전환', 'press V to flip view')
        return msg

    def format_summary(self) -> str:
        parts: list[str] = []
        if self._body_name:
            parts.append(self._body_name)
        else:
            parts.append(pick('지표면 스캐너', 'Surface scanner'))
        if self._scan_complete:
            parts.append(pick('스캔 완료 100퍼센트', 'scan complete 100 percent'))
        else:
            parts.append(t('진행률 {pct}퍼센트', 'coverage {pct} percent', pct=self._coverage_pct))
        if type(self._remaining_probes) is int:
            if type(self._total_probes) is int:
                parts.append(t('프로브 {rem}/{tot}', 'probes {rem} of {tot}', rem=self._remaining_probes, tot=self._total_probes))
            else:
                parts.append(t('프로브 {rem}개 남음', '{probes} remaining', rem=self._remaining_probes, probes=plural_en(self._remaining_probes, 'probe')))
        if type(self._num_impacts) is int and type(self._efficiency_target) is int and self._efficiency_target > 0:
            parts.append(t('충돌 {n}, 효율 목표 {t}', '{n} impacted, target {t}', n=self._num_impacts, t=self._efficiency_target))
        if self._planet_side in ('front', 'back'):
            parts.append(_format_side_label(self._planet_side))
        if self._status_kind:
            warn = _format_status_warning(self._status_kind, self._max_launch_speed_m_s)
            if warn:
                parts.append(warn)
        if self._active_filter:
            parts.append(t('필터 {name}', 'filter {name}', name=self._active_filter))
        return ', '.join(parts)

    def format_aim_readout(self) -> str:
        if self._scan_complete:
            return pick('이미 스캔이 완료되었습니다', 'Surface scan already complete')
        if self._last_aim is None:
            return pick('조준 위치를 읽을 수 없습니다', 'Aim position unavailable')
        if self._is_ring:
            return self._last_aim.direction_text
        tgt = self.current_target
        return t('목표 {lbl}, {dir}', 'Target {lbl}, {dir}', lbl=tgt.label, dir=self._last_aim.direction_text)

    def state(self) -> dict[str, Any]:
        return {
            'active': self._active,
            'body_id': self._body_id,
            'body_name': self._body_name,
            'coverage_pct': self._coverage_pct,
            'remaining_probes': self._remaining_probes,
            'total_probes': self._total_probes,
            'efficiency_target': self._efficiency_target,
            'num_impacts': self._num_impacts,
            'impacts_over_efficiency': self._impacts_over_efficiency,
            'planet_side': self._planet_side,
            'status_kind': self._status_kind,
            'is_ring': self._is_ring,
            'active_filter': self._active_filter,
            'scan_complete': self._scan_complete,
            'pattern_idx': self._pattern_idx,
            'locked': self._locked,
        }


__all__ = [
    'DSS_SESSION_LOCK_ENTER_DEG',
    'DSS_SESSION_LOCK_EXIT_DEG',
    'DssSessionAim',
    'DssSessionGuide',
    'ProbePatternTarget',
    'build_probe_pattern',
    'compute_dss_aim_error',
]
