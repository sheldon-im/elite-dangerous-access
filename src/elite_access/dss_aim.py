"""Pure DSS aim math, probe pattern generation, and ring-name helpers.

Zero I/O, zero Scaleform imports at module load time, zero OCR. Keeps
``dss_session.py`` focused on session state transitions and speech debouncing.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any

from ._beacon_math import semitone_pitch_bend
from .dss_guide import DSS_AIM_MAX_GAIN
from .i18n import pick, plural_en, t

DSS_SESSION_LOCK_ENTER_DEG = 5.0
DSS_SESSION_LOCK_EXIT_DEG = 8.0
DSS_TAP_CAPTURE_RADIUS_PX = 75.0
DSS_NARROW_TARGET_RADIUS_PX = 180.0
DSS_AUDIO_MAX_SEMITONES = 7.0

_LETTERED_RING_RE = re.compile(r'^(.+?)\s+[A-Za-z]\s+Ring$', re.IGNORECASE)
_GENERIC_RING_RE = re.compile(r'^(.+?)\s+Ring$', re.IGNORECASE)


def ring_parent_body_name(name: str | None) -> str | None:
    """Return the parent body name for a Journal ring name, or ``None`` if not a ring."""
    if not isinstance(name, str):
        return None
    stripped = name.strip()
    if not stripped:
        return None
    match = _LETTERED_RING_RE.match(stripped) or _GENERIC_RING_RE.match(stripped)
    if match is None:
        return None
    parent = match.group(1).strip()
    return parent or None


def is_ring_body_name(name: str | None) -> bool:
    """Return ``True`` when a Journal body name refers to a planetary or stellar ring."""
    return ring_parent_body_name(name) is not None


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def has_non_finite_dot_fields(hud_snap: Any) -> bool:
    """Return ``True`` when any present target-dot numeric field is non-finite or non-numeric."""
    for field in ('target_dot_x_px', 'target_dot_y_px', 'target_dot_dist_px'):
        val = getattr(hud_snap, field, None)
        if val is not None and not _is_finite_number(val):
            return True
    return False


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


def _ring_targets(inc_deg: float, count: int, phase_deg: float = 0.0) -> list[ProbePatternTarget]:
    """Generate evenly spaced probe targets on a latitude ring with unique labels."""
    side = 'back' if inc_deg > 90.0 else 'front'
    inc_i = int(round(inc_deg))
    step = 360.0 / count
    angles = [round((phase_deg + i * step) % 360.0, 1) for i in range(count)]
    sectors = [_sector_name(ang) for ang in angles]
    counts: dict[str, int] = {}
    for ko, _en in sectors:
        counts[ko] = counts.get(ko, 0) + 1
    out: list[ProbePatternTarget] = []
    for ang, (ko, en) in zip(angles, sectors):
        if counts[ko] > 1:
            az_i = int(round(ang))
            ko_lbl = f'{ko} {az_i}방향 {inc_i}도'
            en_lbl = f'{en} {az_i} deg {inc_i} degrees'
        else:
            ko_lbl = f'{ko} {inc_i}도'
            en_lbl = f'{en} {inc_i} degrees'
        if side == 'back':
            ko_lbl = f'뒷면 {ko_lbl}'
            en_lbl = f'back {en_lbl}'
        out.append(ProbePatternTarget(ko_lbl, en_lbl, ang, inc_deg, side))
    return out


def _allocate_ring_counts(total: int, ring_degs: tuple[float, ...]) -> list[int]:
    """Distribute ``total`` probes across latitude rings proportionally to sin(incidence)."""
    weights = [max(0.05, math.sin(math.radians(d))) for d in ring_degs]
    w_sum = sum(weights)
    quotas = [total * w / w_sum for w in weights]
    counts = [max(1, int(math.floor(q))) for q in quotas]
    while sum(counts) > total:
        # Reduce the ring with the smallest fractional excess above 1.
        idx = min((i for i, c in enumerate(counts) if c > 1), key=lambda i: quotas[i] - counts[i])
        counts[idx] -= 1
    while sum(counts) < total:
        # Add to the ring with the largest remainder (standard Hamilton allocation).
        idx = max(range(len(counts)), key=lambda i: quotas[i] - counts[i])
        counts[idx] += 1
    return counts


def build_probe_pattern(efficiency_target: int | None) -> tuple[ProbePatternTarget, ...]:
    """Return a balanced spherical probe sequence using true 180-deg slingshot back geometry."""
    eff = efficiency_target if type(efficiency_target) is int and efficiency_target > 0 else 7
    front_center = ProbePatternTarget('앞면 중앙', 'front center', 0.0, 0.0, 'front')
    back_center = ProbePatternTarget('뒷면 중앙', 'back center', 0.0, 180.0, 'back')

    if eff == 1:
        return (front_center,)
    if eff == 2:
        return (front_center, back_center)
    if eff == 3:
        return (
            front_center,
            ProbePatternTarget('상단 100도', 'top 100 degrees', 0.0, 100.0, 'back'),
            ProbePatternTarget('하단 100도', 'bottom 100 degrees', 180.0, 100.0, 'back'),
        )
    if eff == 4:
        return (front_center, *_ring_targets(110.0, 3, 0.0))
    if eff in (5, 6, 7):
        return (front_center, *_ring_targets(90.0, eff - 2, 0.0), back_center)

    # 8+ probes: front center, sin(theta)-weighted latitude rings, and 180-deg back center.
    if eff <= 13:
        ring_degs: tuple[float, ...] = (60.0, 120.0)
    elif eff <= 24:
        ring_degs = (50.0, 90.0, 135.0)
    else:
        ring_degs = (40.0, 75.0, 110.0, 145.0)
    counts = _allocate_ring_counts(eff - 2, ring_degs)
    pts: list[ProbePatternTarget] = [front_center]
    for r_idx, (inc_deg, cnt) in enumerate(zip(ring_degs, counts)):
        if r_idx % 2 == 1 and cnt <= 6:
            phase = 180.0 / cnt
        elif r_idx == 2 and cnt == 6:
            phase = 180.0 / cnt
        else:
            phase = 0.0
        pts.extend(_ring_targets(inc_deg, cnt, phase))
    pts.append(back_center)
    return tuple(pts)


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


def _format_completion_message(
    label: str | None,
    num_impacts: int | None,
    efficiency_target: int | None,
) -> str:
    parts = [
        t('지표면 스캔 완료, {name}', 'Surface scan complete, {name}', name=label)
        if label
        else pick('지표면 스캔 완료', 'Surface scan complete')
    ]
    if num_impacts is not None and num_impacts > 0 and efficiency_target is not None and efficiency_target > 0:
        if num_impacts <= efficiency_target:
            parts.append(t(
                '프로브 {n}개, 효율 목표 {target}개 달성',
                '{probes}, efficiency target {target} met',
                n=num_impacts,
                probes=plural_en(num_impacts, 'probe'),
                target=efficiency_target,
            ))
        else:
            parts.append(t(
                '프로브 {n}개, 효율 목표 {target}개',
                '{probes}, efficiency target {target}',
                n=num_impacts,
                probes=plural_en(num_impacts, 'probe'),
                target=efficiency_target,
            ))
    return ', '.join(parts)


def _format_summary_text(
    *,
    body_name: str | None,
    scan_complete: bool,
    coverage_pct: int,
    mapped_rings_count: int,
    remaining_probes: int | None,
    total_probes: int | None,
    num_impacts: int | None,
    efficiency_target: int | None,
    planet_side: str,
    status_kind: str,
    max_launch_speed_m_s: float | None,
    active_filter: str | None,
) -> str:
    parts = [body_name if body_name else pick('지표면 스캐너', 'Surface scanner')]
    parts.append(
        pick('스캔 완료 100퍼센트', 'scan complete 100 percent')
        if scan_complete
        else t('진행률 {pct}퍼센트', 'coverage {pct} percent', pct=coverage_pct)
    )
    if mapped_rings_count > 0:
        parts.append(t('고리 {n}개 완료', '{rings} mapped', n=mapped_rings_count, rings=plural_en(mapped_rings_count, 'ring')))
    if type(remaining_probes) is int:
        if type(total_probes) is int:
            parts.append(t('프로브 {rem}/{tot}', 'probes {rem} of {tot}', rem=remaining_probes, tot=total_probes))
        else:
            parts.append(t('프로브 {rem}개 남음', '{probes} remaining', rem=remaining_probes, probes=plural_en(remaining_probes, 'probe')))
    if type(num_impacts) is int and type(efficiency_target) is int and efficiency_target > 0:
        parts.append(t('충돌 {n}, 효율 목표 {t}', '{n} impacted, target {t}', n=num_impacts, t=efficiency_target))
    if planet_side in ('front', 'back'):
        parts.append(_format_side_label(planet_side))
    if status_kind:
        warn = _format_status_warning(status_kind, max_launch_speed_m_s)
        if warn:
            parts.append(warn)
    if active_filter:
        parts.append(t('필터 {name}', 'filter {name}', name=active_filter))
    return ', '.join(parts)


def _format_reposition_message(dir_ko: str | None, dir_en: str | None) -> str:
    """Format proactive bilingual orbital-reposition guidance for ring-occluded gaps."""
    move_dir = pick(dir_ko, dir_en) if (dir_ko and dir_en) else pick('고리 위나 아래', 'above or below the ring plane')
    return t(
        '남은 미스캔 구역이 고리에 가려져 있습니다. 스캐너를 닫고 함선을 {dir} 방향으로 이동해 고리 건너편으로 궤도를 옮겨 보세요',
        'Remaining unmapped area is behind the rings. Exit the scanner and fly your ship {dir} to cross the ring plane',
        dir=move_dir,
    )


def _format_surface_coverage_suffix(surface_state: str) -> str:
    if surface_state == 'unmapped':
        return pick('미스캔 구역', 'unmapped area')
    if surface_state == 'mapped':
        return pick('이미 스캔된 구역', 'already mapped')
    return ''


def probe_footprint_half_angle_deg(efficiency_target: int | None) -> float:
    """Return the spherical cap half-angle (degrees) covered by one probe for a given efficiency target."""
    eff = efficiency_target if type(efficiency_target) is int and efficiency_target > 0 else 7
    if eff == 1:
        return 180.0
    cos_a = max(-1.0, min(1.0, 1.0 - 2.0 / eff))
    return math.degrees(math.acos(cos_a))


def apparent_capture_radius_px(ticks: tuple[tuple[float, float], ...] = ()) -> float | None:
    """Return the apparent pixel radius of the planet limb (90 deg incidence) from HUD ticks."""
    if not ticks:
        return None
    from native.hubs.scaleform import interpolate_angle_to_px

    val = interpolate_angle_to_px(90.0, ticks)
    if val is None or not math.isfinite(val) or val <= 0.0:
        return None
    return float(val)


def lock_thresholds_for_efficiency(
    efficiency_target: int | None,
    *,
    ticks: tuple[tuple[float, float], ...] = (),
    target_incidence_deg: float = 0.0,
    cap_half_angle_deg: float | None = None,
) -> tuple[float, float]:
    """Return adaptive ``(enter_deg, exit_deg)`` lock tolerances scaled to probe footprint and apparent size."""
    eff = efficiency_target if type(efficiency_target) is int and efficiency_target > 0 else 7
    if eff == 1:
        base_enter = 75.0
        safe_max = 80.0
    else:
        alpha = (
            float(cap_half_angle_deg)
            if _is_finite_number(cap_half_angle_deg) and 0.5 <= float(cap_half_angle_deg) <= 180.0
            else probe_footprint_half_angle_deg(eff)
        )
        base_enter = max(7.5, min(32.0, 0.28 * alpha))
        safe_max = max(12.0, min(45.0, 0.55 * alpha))

    enter = base_enter
    if ticks:
        from native.hubs.scaleform import (
        extrapolate_incidence_deg,
        interpolate_angle_to_px,
        interpolate_incidence_deg,
    )

        inc = max(0.0, min(180.0, float(target_incidence_deg))) if _is_finite_number(target_incidence_deg) else 0.0
        center_px = interpolate_angle_to_px(inc, ticks)
        if center_px is not None and math.isfinite(center_px):
            hi_deg = interpolate_incidence_deg(center_px + DSS_TAP_CAPTURE_RADIUS_PX, ticks)
            lo_deg = interpolate_incidence_deg(max(0.0, center_px - DSS_TAP_CAPTURE_RADIUS_PX), ticks)
            spans: list[float] = []
            if hi_deg is not None and math.isfinite(hi_deg) and hi_deg > inc:
                spans.append(hi_deg - inc)
            if lo_deg is not None and math.isfinite(lo_deg) and inc > lo_deg:
                spans.append(inc - lo_deg)
            if spans:
                enter = max(base_enter, min(safe_max, max(spans)))

    exit_deg = min(175.0, enter + max(4.5, 0.35 * enter))
    return (round(enter, 2), round(exit_deg, 2))


def _compute_aim_audio(err_right: float, err_up: float, off_axis_deg: float) -> tuple[float, float, float]:
    """Compute proportional stereo pan, pitch bend, and gain across the full 0..180 deg sphere."""
    err_mag = math.hypot(err_right, err_up)
    if err_mag <= 1e-6:
        return (0.0, 1.0, 0.0)
    ux = err_right / err_mag
    uy = err_up / err_mag
    clamped_off = min(180.0, max(0.0, float(off_axis_deg)))
    u = clamped_off / 180.0
    pan = max(-1.0, min(1.0, ux * (u ** 0.62)))
    vert_deg = uy * clamped_off
    pitch_bend = semitone_pitch_bend(
        vert_deg,
        max_deg=180.0,
        max_semitones=DSS_AUDIO_MAX_SEMITONES,
        exponent=0.55,
        deadzone_deg=0.5,
        min_bend=0.65,
        max_bend=1.50,
    )
    gain = round(DSS_AIM_MAX_GAIN * min(1.0, 0.28 + 0.72 * (u ** 0.75)), 4)
    return (round(pan, 4), round(pitch_bend, 4), gain)


def direction_cone_signs(err_right: float, err_up: float) -> tuple[int, int]:
    """Return 8-way compass cone signs ``(sx, sy)`` in ``{-1, 0, 1}`` using tan(22.5°)≈0.4."""
    abs_r, abs_u = abs(err_right), abs(err_up)
    dom = max(abs_r, abs_u)
    if dom <= 1e-6:
        return (0, 0)
    sx = (1 if err_right > 0 else -1) if abs_r >= dom * 0.4 else 0
    sy = (1 if err_up > 0 else -1) if abs_u >= dom * 0.4 else 0
    return (sx, sy)


def _format_direction_words(err_right: float, err_up: float) -> str:
    """Decompose a (right, up) steering vector into concise KO/EN words (8-way cones)."""
    sx, sy = direction_cone_signs(err_right, err_up)
    parts: list[str] = []
    if sx != 0:
        parts.append(pick('오른쪽', 'right') if sx > 0 else pick('왼쪽', 'left'))
    if sy != 0:
        parts.append(pick('위', 'up') if sy > 0 else pick('아래', 'down'))
    return ' '.join(parts) if parts else pick('중앙', 'center')


def _format_steering_text(
    err_right: float,
    err_up: float,
    off_axis_deg: float,
    *,
    locked: bool,
    is_miss: bool,
    is_ring: bool,
    over_ring: bool = False,
    omit_deg: bool = False,
) -> str:
    if is_ring and locked:
        return pick('고리 조준 정렬', 'Ring aimed')
    if locked:
        return pick('목표 조준 정렬', 'Target centred')
    mag = math.hypot(err_right, err_up)
    if mag <= 1e-6:
        base = pick('거의 중앙', 'almost centred')
        return t('고리 위, {dir}', 'Over ring, {dir}', dir=base) if over_ring else base
    direction = _format_direction_words(err_right, err_up)
    if omit_deg:
        if over_ring:
            return t('고리 위, {dir} 방향', 'Over ring, steer {dir}', dir=direction)
        if is_miss:
            return t('빗나감, {dir} 방향', 'Miss, steer {dir}', dir=direction)
        return t('{dir} 방향', 'steer {dir}', dir=direction)
    if is_miss:
        direction = f"{pick('빗나감', 'Miss')} {direction}"
    deg_val = round(off_axis_deg, 1 if off_axis_deg < 5.0 else None)
    if isinstance(deg_val, float) and deg_val.is_integer():
        deg_val = int(deg_val)
    text = t('{dir} {deg}도', '{dir} {deg} degrees', dir=direction, deg=deg_val) if off_axis_deg > 0.0 else direction
    if over_ring:
        return t('고리 위, {dir}', 'Over ring, {dir}', dir=text)
    return text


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


def compute_dss_aim_error(
    hud_snap: Any,
    target: ProbePatternTarget,
    *,
    is_ring: bool = False,
    prefer_planet: bool = False,
    was_locked: bool = False,
    lock_enter_deg: float = DSS_SESSION_LOCK_ENTER_DEG,
    lock_exit_deg: float = DSS_SESSION_LOCK_EXIT_DEG,
) -> DssSessionAim | None:
    """Compute screen-space steering error and spherical off-axis angle from live SaaHudSnapshot."""
    if hud_snap is None or not getattr(hud_snap, 'active', False) or has_non_finite_dot_fields(hud_snap):
        return None
    from native.hubs.scaleform import (
        extrapolate_incidence_deg,
        interpolate_angle_to_px,
        interpolate_incidence_deg,
    )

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
    has_dot = (dot_vis is not False and _is_finite_number(dot_x) and _is_finite_number(dot_y))
    ring_lock_mode = (not prefer_planet) and (ring_hit or (is_ring and angle_kind != 'angle'))

    # Branch A: ring lock mode when not prioritizing planet mapping.
    if ring_hit and not prefer_planet:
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

    # Branch B: crossing a ring in planet-priority mode without a visible dot.
    # Per Reticle.setTargetData bytecode, direction.rotation (screen_ang) still points
    # from the crosshair (0, 0) toward the planet center (0=up, 90=right, 180=down, 270=left).
    if ring_hit and prefer_planet and not has_dot:
        if screen_ang is not None:
            rad = math.radians(screen_ang)
            err_right = math.sin(rad)
            err_up = math.cos(rad)
            pan, pitch_bend, gain = _compute_aim_audio(err_right, err_up, 180.0)
            dir_words = _format_direction_words(err_right, err_up)
            return DssSessionAim(
                off_axis_deg=180.0,
                err_right_px=round(err_right, 4),
                err_up_px=round(err_up, 4),
                cur_incidence_deg=None,
                cur_screen_angle_deg=screen_ang,
                is_ring=True,
                is_miss=False,
                locked=False,
                pan=pan,
                pitch_bend=pitch_bend,
                gain=gain,
                direction_text=t('고리 위, {dir} 방향', 'Over ring, steer {dir}', dir=dir_words),
            )
        return DssSessionAim(
            off_axis_deg=180.0,
            err_right_px=0.0,
            err_up_px=0.0,
            cur_incidence_deg=None,
            cur_screen_angle_deg=screen_ang,
            is_ring=True,
            is_miss=False,
            locked=False,
            pan=0.0,
            pitch_bend=1.0,
            gain=0.0,
            direction_text=pick('고리 위, 행성 쪽으로 이동하세요', 'Over ring, aim toward planet'),
        )

    # Branch C: explicit miss without a visible dot (use direction arrow when available).
    if is_miss and not has_dot:
        if screen_ang is not None:
            rad = math.radians(screen_ang)
            err_right = math.sin(rad)
            err_up = math.cos(rad)
            pan, pitch_bend, gain = _compute_aim_audio(err_right, err_up, 180.0)
            dir_words = _format_direction_words(err_right, err_up)
            return DssSessionAim(
                off_axis_deg=180.0,
                err_right_px=round(err_right, 4),
                err_up_px=round(err_up, 4),
                cur_incidence_deg=None,
                cur_screen_angle_deg=screen_ang,
                is_ring=False,
                is_miss=True,
                locked=False,
                pan=pan,
                pitch_bend=pitch_bend,
                gain=gain,
                direction_text=t('빗나감, {dir} 방향', 'Miss, steer {dir}', dir=dir_words),
            )
        return DssSessionAim(
            off_axis_deg=180.0,
            err_right_px=0.0,
            err_up_px=0.0,
            cur_incidence_deg=None,
            cur_screen_angle_deg=screen_ang,
            is_ring=False,
            is_miss=True,
            locked=False,
            pan=0.0,
            pitch_bend=1.0,
            gain=0.0,
            direction_text=pick('빗나감, 행성 방향으로 이동하세요', 'Miss, aim back toward planet'),
        )

    # Branch D: no visible dot and no explicit miss/ring state.
    if not has_dot:
        return None

    # Branch E: visible finite dot.
    # Verified Reticle.setTargetData convention (Flash +X right, +Y down):
    # crosshair is at (0, 0), and targetDot (dot_x, dot_y) is the PLANET CENTER
    # relative to the crosshair.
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
    ext_inc: float | None = None
    if cur_inc is None:
        ext_inc = extrapolate_incidence_deg(dot_dist, ticks)
        if ext_inc is not None and ext_inc <= 180.0:
            cur_inc = ext_inc
        elif ext_inc is None:
            cur_inc = interpolate_incidence_deg(dot_dist, ticks)

    cur_planet_ang = screen_ang
    if cur_planet_ang is None and dot_dist > 1e-6:
        cur_planet_ang = math.degrees(math.atan2(dot_x, -dot_y)) % 360.0

    # Crosshair polar angle on the planet sphere is opposite the planet center direction.
    if cur_planet_ang is not None:
        aim_ang: float | None = (cur_planet_ang + 180.0) % 360.0
    elif cur_inc == 0.0:
        aim_ang = 0.0
    else:
        aim_ang = None

    # Target offset (ox, oy) relative to planet center in Flash coords (+X right, +Y down).
    if is_miss or ring_lock_mode or target.incidence_deg <= 0.0:
        ox, oy = 0.0, 0.0
        tgt_inc, tgt_ang = 0.0, 0.0
    else:
        tgt_px = interpolate_angle_to_px(target.incidence_deg, ticks)
        if tgt_px is None:
            ox, oy = 0.0, 0.0
            tgt_inc, tgt_ang = 0.0, 0.0
        else:
            if target.incidence_deg >= 179.0:
                tgt_screen_ang = (
                    aim_ang
                    if (aim_ang is not None and (cur_inc is None or cur_inc > 15.0))
                    else target.screen_angle_deg
                )
            else:
                tgt_screen_ang = target.screen_angle_deg
            rad = math.radians(tgt_screen_ang)
            ox = math.sin(rad) * tgt_px
            oy = -math.cos(rad) * tgt_px
            tgt_inc, tgt_ang = target.incidence_deg, tgt_screen_ang

    # Target position relative to crosshair (0, 0) in Flash coords is (dot_x + ox, dot_y + oy).
    # Convert to (right, up) steering vector.
    err_right = dot_x + ox
    err_up = -(dot_y + oy)
    err_mag = math.hypot(err_right, err_up)

    if cur_inc is not None and aim_ang is not None:
        off_axis_deg = _great_circle_deg(cur_inc, aim_ang, tgt_inc, tgt_ang)
    elif ext_inc is not None and ext_inc > 180.0 and aim_ang is not None:
        excess_deg = ext_inc - 180.0
        base_deg = _great_circle_deg(180.0, aim_ang, tgt_inc, tgt_ang)
        err_ext = extrapolate_incidence_deg(err_mag, ticks)
        off_axis_deg = min(360.0, max(base_deg + excess_deg, err_ext if err_ext is not None else 0.0))
    elif ticks:
        est = extrapolate_incidence_deg(err_mag, ticks) or interpolate_incidence_deg(err_mag, ticks)
        off_axis_deg = est if est is not None else 0.0
    else:
        off_axis_deg = 0.0 if err_mag < 25.0 else min(180.0, err_mag / 20.0)

    if ring_hit and prefer_planet:
        locked = False
    elif ring_lock_mode:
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
        pan, pitch_bend, gain = _compute_aim_audio(err_right, err_up, off_axis_deg)

    outside_capture = bool(ext_inc is not None and ext_inc > 180.0)
    over_ring = bool(ring_hit and prefer_planet)
    is_ring_out = bool(ring_lock_mode or ring_hit)
    text = _format_steering_text(
        err_right,
        err_up,
        off_axis_deg,
        locked=locked,
        is_miss=is_miss,
        is_ring=is_ring_out,
        over_ring=over_ring,
        omit_deg=bool(outside_capture or off_axis_deg > 180.0),
    )
    return DssSessionAim(
        off_axis_deg=round(off_axis_deg, 2),
        err_right_px=round(err_right, 2),
        err_up_px=round(err_up, 2),
        cur_incidence_deg=cur_inc,
        cur_screen_angle_deg=cur_planet_ang,
        is_ring=is_ring_out,
        is_miss=is_miss,
        locked=locked,
        pan=round(pan, 4),
        pitch_bend=round(pitch_bend, 4),
        gain=gain,
        direction_text=text,
    )


__all__ = [
    'DSS_NARROW_TARGET_RADIUS_PX',
    'DSS_SESSION_LOCK_ENTER_DEG',
    'DSS_SESSION_LOCK_EXIT_DEG',
    'DSS_TAP_CAPTURE_RADIUS_PX',
    'DssSessionAim',
    'ProbePatternTarget',
    'apparent_capture_radius_px',
    'build_probe_pattern',
    'compute_dss_aim_error',
    'direction_cone_signs',
    'has_non_finite_dot_fields',
    'is_ring_body_name',
    'lock_thresholds_for_efficiency',
    'probe_footprint_half_angle_deg',
    'ring_parent_body_name',
]
