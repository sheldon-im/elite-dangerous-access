"""Pure DSS aim math, probe pattern generation, and ring-name helpers.

Zero I/O, zero Scaleform imports at module load time, zero OCR. Keeps
``dss_session.py`` focused on session state transitions and speech debouncing.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any

from ._spatial_synth import _elevation_pitch_bend
from .dss_guide import DSS_AIM_MAX_GAIN
from .i18n import pick, t

DSS_SESSION_LOCK_ENTER_DEG = 5.0
DSS_SESSION_LOCK_EXIT_DEG = 8.0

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


def lock_thresholds_for_efficiency(efficiency_target: int | None) -> tuple[float, float]:
    """Return adaptive ``(enter_deg, exit_deg)`` lock tolerances scaled to body size."""
    if type(efficiency_target) is int and 0 < efficiency_target <= 3:
        return (15.0, 20.0)
    if type(efficiency_target) is int and 4 <= efficiency_target <= 8:
        return (10.0, 14.0)
    if type(efficiency_target) is int and efficiency_target >= 9:
        return (8.0, 11.0)
    return (10.0, 14.0)


def _compute_aim_audio(err_right: float, err_up: float, off_axis_deg: float) -> tuple[float, float, float]:
    """Compute proportional stereo pan, pitch bend, and gain that converge smoothly to center."""
    err_mag = math.hypot(err_right, err_up)
    if err_mag <= 1e-6:
        return (0.0, 1.0, 0.0)
    ux = err_right / err_mag
    uy = err_up / err_mag
    clamped_off = min(90.0, max(0.0, float(off_axis_deg)))
    mag_shaped = (clamped_off / 90.0) ** 0.72
    pan = max(-1.0, min(1.0, ux * mag_shaped))
    vert_deg = uy * clamped_off
    pitch_bend = _elevation_pitch_bend(vert_deg)
    gain = round(DSS_AIM_MAX_GAIN * min(1.0, 0.32 + 0.68 * (clamped_off / 90.0)), 4)
    return (round(pan, 4), round(pitch_bend, 4), gain)


def _format_direction_words(err_right: float, err_up: float) -> str:
    """Decompose a (right, up) steering vector into concise KO/EN words (8-way cones)."""
    parts: list[str] = []
    abs_r, abs_u = abs(err_right), abs(err_up)
    dom = max(abs_r, abs_u)
    if dom <= 1e-6:
        return pick('중앙', 'center')
    # Standard 8-way compass cone (~±22.5 deg, tan(22.5°) ≈ 0.414) avoids diagonal chatter.
    if abs_r >= dom * 0.4:
        parts.append(pick('오른쪽', 'right') if err_right > 0 else pick('왼쪽', 'left'))
    if abs_u >= dom * 0.4:
        parts.append(pick('위', 'up') if err_up > 0 else pick('아래', 'down'))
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
    if cur_inc is None:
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
            rad = math.radians(target.screen_angle_deg)
            ox = math.sin(rad) * tgt_px
            oy = -math.cos(rad) * tgt_px
            tgt_inc, tgt_ang = target.incidence_deg, target.screen_angle_deg

    # Target position relative to crosshair (0, 0) in Flash coords is (dot_x + ox, dot_y + oy).
    # Convert to (right, up) steering vector.
    err_right = dot_x + ox
    err_up = -(dot_y + oy)
    err_mag = math.hypot(err_right, err_up)

    if cur_inc is not None and aim_ang is not None:
        off_axis_deg = _great_circle_deg(cur_inc, aim_ang, tgt_inc, tgt_ang)
    elif ticks:
        est = interpolate_incidence_deg(err_mag, ticks)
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
    'DSS_SESSION_LOCK_ENTER_DEG',
    'DSS_SESSION_LOCK_EXIT_DEG',
    'DssSessionAim',
    'ProbePatternTarget',
    'build_probe_pattern',
    'compute_dss_aim_error',
    'has_non_finite_dot_fields',
    'is_ring_body_name',
    'lock_thresholds_for_efficiency',
    'ring_parent_body_name',
]
