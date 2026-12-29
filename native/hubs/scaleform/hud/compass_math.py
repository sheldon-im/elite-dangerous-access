"""3D compass / cargo scoop vector math and bilingual direction formatting."""
from __future__ import annotations

import math
import re

from native.core.compass_geometry import (
    COMPASS_ALIGN_ENTER_DEG,
    compass_display_horizontal_deg,
    compass_lateral_arc_deg,
)
from native.hubs.scaleform._i18n import _format_degrees, _pick, _t
from native.hubs.scaleform.hud.telemetry_format import format_distance_value
from native.hubs.scaleform.models import CompassSnapshot


COMPASS_RADIUS_TWIPS = 640.0
_DISPLAY_GEOM_PTR_OFFSET = 0x50

# Verified live & via ABC disassembly on EliteDangerous64.exe 4.4.2.1 (components::CargoScoop.setCanister):
# - _width=224, _height=168, _centralWidth=128, _centralHeight=72 (Scaleform twips = px * 20).
# - canisterIcon.x = pos.x * (_centralWidth / 2) + (_width / 2)  -> twips: pos.x * 1280 + 2240
# - canisterIcon.y = pos.y * (_centralHeight / 2) + (_height / 2) -> twips: pos.y * 720 + 1680
# - Central blue capture box: |pos.x| <= 1.0 and |pos.y| <= 1.0.
# - Outer visible box: [0, _width] x [0, _height]; outside -> canisterBox.visible = False.
CARGO_SCOOP_DEFAULT_WIDTH = 224.0
CARGO_SCOOP_DEFAULT_HEIGHT = 168.0
CARGO_SCOOP_DEFAULT_CENTRAL_WIDTH = 128.0
CARGO_SCOOP_DEFAULT_CENTRAL_HEIGHT = 72.0
CARGO_SCOOP_CAPTURE_CONE_DEG = 16.0
CARGO_SCOOP_ALIGN_ENTER_DEG = 4.0

# The panel is a perspective view from the scoop, and the edge of its central box is 8 degrees off
# centre (measured on 4.5.0.2 against the ship's position and the radar direction, 1.3 km to 11 m).
# The 16 degrees above is only a guide scale: it doubles small errors so the beacon can be heard.
CARGO_SCOOP_BOX_EDGE_TAN = math.tan(math.radians(8.0))
# Measured passes: 2.1 m and less than 1 m from the scoop centre were collected, and one heading
# 3.2 m wide at 44 m was missed. The real limit may be a little larger.
CARGO_SCOOP_REACH_M = 2.2
# Beyond this range the allowed error widens, because a player cannot hold metres from far away.
CARGO_SCOOP_REACH_RANGE_M = 100.0
CARGO_SCOOP_REACH_WIDENING = 0.035
_SCOOP_DISTANCE_RE = re.compile(r'^\s*(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(km|m)\s*$', re.IGNORECASE)


def cargo_scoop_true_deg(guide_deg: float) -> float:
    """Real angle from the scoop for an angle on the doubled guide scale."""
    return math.degrees(math.atan(float(guide_deg) / CARGO_SCOOP_CAPTURE_CONE_DEG * CARGO_SCOOP_BOX_EDGE_TAN))


def cargo_scoop_path_error(
    sx: float, sy: float, distance_text: str | None,
) -> tuple[float, float] | tuple[None, None]:
    """How far from the scoop the canister will pass if the ship keeps flying where it points.

    ``sx`` and ``sy`` are the icon offsets in half-boxes. Returns ``(metres, metres / allowed)``,
    so a second value of 1 or less counts as lined up. Without a distance both are ``None``.
    """
    match = _SCOOP_DISTANCE_RE.match(distance_text) if isinstance(distance_text, str) else None
    if match is None:
        return None, None
    distance_m = float(match.group(1).replace(',', '')) * (1000.0 if match.group(2).lower() == 'km' else 1.0)
    miss_m = math.hypot(sx, sy) * CARGO_SCOOP_BOX_EDGE_TAN * distance_m
    allowed_m = CARGO_SCOOP_REACH_M + max(0.0, distance_m - CARGO_SCOOP_REACH_RANGE_M) * CARGO_SCOOP_REACH_WIDENING
    return round(miss_m, 2), round(miss_m / allowed_m, 3)


def cargo_scoop_exit_vector_from_twips(
    raw_x: int | None,
    raw_y: int | None,
    *,
    width: float = CARGO_SCOOP_DEFAULT_WIDTH,
    height: float = CARGO_SCOOP_DEFAULT_HEIGHT,
    central_width: float = CARGO_SCOOP_DEFAULT_CENTRAL_WIDTH,
    central_height: float = CARGO_SCOOP_DEFAULT_CENTRAL_HEIGHT,
) -> tuple[tuple[float, float, float], float, float, float]:
    """Project a canister's last scoop-box exit edge into a rear-hemisphere 3D recovery vector.

    Returns ``((vx, vy, vz), azimuth_deg, elevation_deg, off_axis_deg)`` with ``vy < 0`` so the
    3D beacon switches smoothly into its pulsing out-of-cone cadence in the exact exit direction.
    """
    if raw_x is None or raw_y is None:
        return (0.0, -1.0, 0.0), 180.0, 0.0, 180.0
    center_x = max(1.0, float(width)) * 10.0
    center_y = max(1.0, float(height)) * 10.0
    half_cx = max(1.0, float(central_width)) * 10.0
    half_cy = max(1.0, float(central_height)) * 10.0
    sx = (float(raw_x) - center_x) / half_cx
    sy = -(float(raw_y) - center_y) / half_cy
    mag = math.hypot(sx, sy)
    if mag < 0.05:
        return (0.0, -1.0, 0.0), 180.0, 0.0, 180.0
    ux = sx / mag
    uy = sy / mag
    lat = math.sin(math.radians(120.0))  # 0.8660
    vy = math.cos(math.radians(120.0))   # -0.5000 (rear pulsing hemisphere)
    vx = ux * lat
    vz = uy * lat
    azimuth_deg = round(math.degrees(math.atan2(vx, vy)), 2)
    elevation_deg = round(math.degrees(math.asin(max(-1.0, min(1.0, vz)))), 2)
    off_axis_deg = round(math.degrees(math.acos(max(-1.0, min(1.0, vy)))), 2)
    return (round(vx, 4), round(vy, 4), round(vz, 4)), azimuth_deg, elevation_deg, off_axis_deg


def cargo_scoop_vector_from_twips(
    raw_x: int,
    raw_y: int,
    *,
    width: float = CARGO_SCOOP_DEFAULT_WIDTH,
    height: float = CARGO_SCOOP_DEFAULT_HEIGHT,
    central_width: float = CARGO_SCOOP_DEFAULT_CENTRAL_WIDTH,
    central_height: float = CARGO_SCOOP_DEFAULT_CENTRAL_HEIGHT,
    cone_deg: float = CARGO_SCOOP_CAPTURE_CONE_DEG,
    align_deg: float = CARGO_SCOOP_ALIGN_ENTER_DEG,
    distance_text: str | None = None,
) -> tuple[tuple[float, float, float], float, float, float, bool, bool, float | None]:
    """Convert CargoScoop canisterIcon twips (x, y) into a 3D unit vector and capture-zone state.

    Returns ``((vx, vy, vz), azimuth_deg, elevation_deg, off_axis_deg, aligned, in_capture_zone, path_error)``.
    With a distance, ``aligned`` and ``in_capture_zone`` say whether the path reaches the scoop. Without
    one they fall back to the icon's place on the panel.
    """
    center_x = max(1.0, float(width)) * 10.0
    center_y = max(1.0, float(height)) * 10.0
    half_cx = max(1.0, float(central_width)) * 10.0
    half_cy = max(1.0, float(central_height)) * 10.0
    sx = (float(raw_x) - center_x) / half_cx
    sy = -(float(raw_y) - center_y) / half_cy  # Flash +Y is downward; +Z is up.
    in_capture_zone = bool(abs(sx) <= 1.0 and abs(sy) <= 1.0)
    scale_deg = max(1.0, float(cone_deg))
    az_rad = math.radians(max(-45.0, min(45.0, sx * scale_deg)))
    el_rad = math.radians(max(-45.0, min(45.0, sy * scale_deg)))
    vx = math.cos(el_rad) * math.sin(az_rad)
    vy = math.cos(el_rad) * math.cos(az_rad)
    vz = math.sin(el_rad)
    azimuth_deg = round(math.degrees(math.atan2(vx, vy)), 2)
    elevation_deg = round(math.degrees(math.asin(max(-1.0, min(1.0, vz)))), 2)
    off_axis_deg = round(math.degrees(math.acos(max(-1.0, min(1.0, vy)))), 2)
    miss_m, path_error = cargo_scoop_path_error(sx, sy, distance_text)
    if miss_m is None or path_error is None:
        aligned = bool(in_capture_zone and off_axis_deg <= align_deg)
    else:
        aligned = path_error <= 1.0
        in_capture_zone = miss_m <= CARGO_SCOOP_REACH_M
    vec = (round(vx, 4), round(vy, 4), round(vz, 4))
    return vec, azimuth_deg, elevation_deg, off_axis_deg, aligned, in_capture_zone, path_error


def compass_vector_from_twips(
    raw_x: int,
    raw_y: int,
    prev_dir: int,
    *,
    radius: float = COMPASS_RADIUS_TWIPS,
    align_deg: float = COMPASS_ALIGN_ENTER_DEG,
) -> tuple[tuple[float, float, float], float, float, float, bool]:
    """Convert Scaleform compass twips (x, y) and hemisphere _prevDir into a unit 3D vector.

    Returns ``((vx, vy, vz), azimuth_deg, elevation_deg, off_axis_deg, aligned)``.
    """
    r = max(1.0, float(radius))
    nx = float(raw_x) / r
    ny = -float(raw_y) / r  # Flash/Scaleform +Y points downward; +Z is up.
    mag = math.hypot(nx, ny)
    if mag > 1.0:
        nx /= mag
        ny /= mag
    r2 = min(1.0, nx * nx + ny * ny)
    forward = math.sqrt(max(0.0, 1.0 - r2))
    in_front = prev_dir in (1, 2)
    vy = forward if in_front else -forward
    vx = nx
    vz = ny
    azimuth_deg = round(math.degrees(math.atan2(vx, vy)), 2)
    elevation_deg = round(math.degrees(math.asin(max(-1.0, min(1.0, vz)))), 2)
    off_axis_deg = round(math.degrees(math.acos(max(-1.0, min(1.0, vy)))), 2)
    aligned = bool(in_front and off_axis_deg <= align_deg)
    return (round(vx, 4), round(vy, 4), round(vz, 4)), azimuth_deg, elevation_deg, off_axis_deg, aligned


def location_pointer_vector_from_deg(
    rotation_deg: float | None,
    *,
    show_pointer: bool,
) -> tuple[tuple[float, float, float], float, float, float, bool]:
    """Map TargetSightsApp LocationPointer 2D arrow rotation (0=up, 90=right, 180=down, 270=left)
    and showPointer flag into a 3D SpatialCompassBeacon direction vector."""
    if not show_pointer or rotation_deg is None or not math.isfinite(rotation_deg):
        return (0.0, 1.0, 0.0), 0.0, 0.0, 0.0, True
    deg = float(rotation_deg) % 360.0
    rad = math.radians(deg)
    sx = math.sin(rad)
    sz = math.cos(rad)
    off_deg = 55.0
    sin_o = math.sin(math.radians(off_deg))
    cos_o = math.cos(math.radians(off_deg))
    vx = sx * sin_o
    vy = cos_o
    vz = sz * sin_o
    az_deg = math.degrees(math.atan2(vx, vy))
    el_deg = math.degrees(math.asin(max(-1.0, min(1.0, vz))))
    return (
        (round(vx, 4), round(vy, 4), round(vz, 4)),
        round(az_deg, 1),
        round(el_deg, 1),
        off_deg,
        False,
    )


def format_compass_direction(
    snapshot: CompassSnapshot | None,
    *,
    destination_name: str | None = None,
    concise: bool = False,
    lock_key_hint: str | None = None,
) -> str:
    """Format a clear bilingual direction & split horizontal/vertical angle summary."""
    if snapshot is not None and snapshot.source == 'location_pointer':
        label = snapshot.target_name or destination_name or _pick('목표 지점', 'Waypoint')
        has_rot = isinstance(snapshot.raw_x, int) and snapshot.raw_x >= 0
        dir_label = None
        clock_txt = None
        if has_rot:
            deg = (float(snapshot.raw_x) / 100.0) % 360.0
            octant = int(((deg + 22.5) % 360.0) // 45.0)
            oct_labels = (
                (_pick('위', 'up')),
                (_pick('오른쪽 위', 'right and up')),
                (_pick('오른쪽', 'right')),
                (_pick('오른쪽 아래', 'right and down')),
                (_pick('아래', 'down')),
                (_pick('왼쪽 아래', 'left and down')),
                (_pick('왼쪽', 'left')),
                (_pick('왼쪽 위', 'left and up')),
            )
            dir_label = oct_labels[octant % 8]
            clock_hr = int(((deg + 15.0) % 360.0) // 30.0) or 12
            clock_txt = _t('{}시 방향', "{} o'clock", clock_hr)
        if snapshot.aligned or snapshot.raw_y == 0:
            if dir_label and clock_txt:
                if concise:
                    return f'{_pick("정면 시야 내", "Ahead in view")}, {dir_label} {clock_txt}'
                return f'{label}, {_t("정면 시야 내 ({} {} 미세 보정), 전진하세요", "ahead in view (nudge {} at {}), fly straight", dir_label, clock_txt)}'
            body = _pick('정면 시야 내', 'Ahead in view')
            if concise:
                return body
            return f'{label}, {_pick("정면 시야 내, 전진하세요", "ahead in view, fly straight")}'
        if dir_label and clock_txt:
            if concise:
                return f'{dir_label}, {clock_txt}'
            return f'{label}, {_t("시야 밖, {} {}, 선회하세요", "off-screen, {} at {}, turn toward it", dir_label, clock_txt)}'
        return f'{label}, {_pick("시야 밖, 선회하세요", "off-screen, turn toward it")}'

    if snapshot is not None and snapshot.source == 'cargo_scoop':
        label = snapshot.target_name or destination_name
        dist = format_distance_value(snapshot.target_distance)
        warn = (
            snapshot.scoop_warning.strip()
            if isinstance(snapshot.scoop_warning, str) and snapshot.scoop_warning.strip()
            else None
        )
        head: list[str] = []
        if not concise:
            head.append(_pick('화물 스쿠프', 'Cargo scoop'))
            if label:
                head.append(label)
            if dist:
                head.append(_t('거리 {}', 'distance {}', dist))
        if not snapshot.active and not snapshot.scoop_out_of_cone and not label and not dist:
            tail = [_pick('선택된 화물 없음', 'No cargo targeted')]
            if warn:
                tail.append(warn)
            return ', '.join(head + tail)
        if not snapshot.active or snapshot.scoop_out_of_cone:
            az = float(snapshot.azimuth_deg)
            el = float(snapshot.elevation_deg)
            dir_tokens: list[str] = []
            if 10.0 < az < 170.0:
                dir_tokens.append(_pick('오른쪽', 'right'))
            elif -170.0 < az < -10.0:
                dir_tokens.append(_pick('왼쪽', 'left'))
            if el >= 10.0:
                dir_tokens.append(_pick('위', 'up'))
            elif el <= -10.0:
                dir_tokens.append(_pick('아래', 'down'))
            if dir_tokens:
                tail = [
                    _t(
                        '스쿠프 시야 밖, 마지막 방향 {}, 선회하세요',
                        'Out of scoop view, last seen {}, turn toward it',
                        ' '.join(dir_tokens),
                    )
                ]
            else:
                tail = [_pick('스쿠프 시야 밖, 천천히 선회하세요', 'Out of scoop view, turn slowly')]
            if warn:
                tail.append(warn)
            return ', '.join(head + tail)
        if snapshot.aligned:
            body_parts = [_pick('중앙 정렬', 'Centered')]
            if not concise and snapshot.scoop_in_range is True:
                body_parts.append(_pick('포획 구역', 'in capture zone'))
        else:
            az = cargo_scoop_true_deg(snapshot.azimuth_deg)
            el = cargo_scoop_true_deg(snapshot.elevation_deg)
            az_abs = max(1, round(abs(az)))
            el_abs = max(1, round(abs(el)))
            if az >= 0.5:
                h_part = _t('오른쪽 {}', 'right {}', _format_degrees(az_abs))
            elif az <= -0.5:
                h_part = _t('왼쪽 {}', 'left {}', _format_degrees(az_abs))
            else:
                h_part = _pick('좌우 정면', 'centered horizontally')
            if el >= 0.5:
                v_part = _t('위 {}', 'up {}', _format_degrees(el_abs))
            elif el <= -0.5:
                v_part = _t('아래 {}', 'down {}', _format_degrees(el_abs))
            else:
                v_part = _pick('수평', 'level')
            body_parts = [h_part, v_part]
            if not concise and snapshot.scoop_in_range is not None:
                body_parts.append(
                    _pick('포획 구역', 'in capture zone')
                    if snapshot.scoop_in_range
                    else _pick('포획 구역 밖', 'outside capture zone')
                )
        if warn:
            body_parts.append(warn)
        return ', '.join(head + body_parts)

    source_kind = getattr(snapshot, 'source', 'compass') if snapshot is not None else 'compass'
    prefix = '' if concise or not destination_name else f'{destination_name}, '
    if not concise and source_kind in ('radar_target', 'radar_contact'):
        lbl = (snapshot.target_name or destination_name) if snapshot is not None else destination_name
        if not lbl:
            lbl = _pick('표적', 'Target') if source_kind == 'radar_target' else _pick('미잠금 접촉', 'Unlocked contact')
        dist_txt = format_distance_value(getattr(snapshot, 'target_distance', None)) if snapshot is not None else None
        prefix = f'{lbl}, {dist_txt}, ' if dist_txt else f'{lbl}, '
    if not concise and source_kind == 'radar_contact':
        keys_lbl = (lock_key_hint or '').strip()
        if keys_lbl:
            contact_tail = f', {_t("{}로 잠금", "press {} to lock", keys_lbl)}'
        else:
            contact_tail = f', {_pick("G 또는 T로 잠금", "press G or T to lock")}'
    else:
        contact_tail = ''
    if snapshot is None or not snapshot.active:
        no_dest = _pick('선택된 목적지 없음', 'No destination selected')
        return f'{prefix}{no_dest}' if prefix else no_dest
    if snapshot.aligned:
        return f'{prefix}{_pick("정면 정렬", "Aligned ahead")}{contact_tail}'

    az = float(snapshot.azimuth_deg)
    el = float(snapshot.elevation_deg)
    off = round(float(snapshot.off_axis_deg))
    lat_deg, h_deg = compass_display_horizontal_deg(az, el)

    el_abs = round(abs(el))
    if el >= 5.0:
        v_part = _t('위 {}', 'up {}', _format_degrees(el_abs))
        is_level_el = False
    elif el <= -5.0:
        v_part = _t('아래 {}', 'down {}', _format_degrees(el_abs))
        is_level_el = False
    else:
        v_part = _pick('수평', 'level')
        is_level_el = True

    if snapshot.in_front:
        h_abs = round(abs(h_deg))
        if lat_deg >= 5.0:
            h_part = _t('오른쪽 {}', 'right {}', _format_degrees(h_abs))
        elif lat_deg <= -5.0:
            h_part = _t('왼쪽 {}', 'left {}', _format_degrees(h_abs))
        else:
            h_part = _pick('좌우 정면', 'centered horizontally')
        if concise:
            return f'{h_part}, {v_part}'
        ahead_lbl = _pick('앞쪽', 'ahead')
        return f'{prefix}{ahead_lbl}, {h_part}, {v_part}{contact_tail}'

    # Behind hemisphere: state rear angle + horizontal/vertical hint clearly
    parts = [_t('뒤쪽 {}', 'behind {}', _format_degrees(off))]
    if lat_deg >= 10.0:
        parts.append(_pick('오른쪽', 'right'))
    elif lat_deg <= -10.0:
        parts.append(_pick('왼쪽', 'left'))
    if not is_level_el:
        parts.append(v_part)
    body = ', '.join(parts)
    return body if concise else f'{prefix}{body}{contact_tail}'
