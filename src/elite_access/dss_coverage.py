"""Pure 3D DSS spherical coverage, ring-occlusion, and optimal gap-target solver.

Zero I/O, zero memory reads, zero OCR. Uses the verified right-handed coordinate
frames from ``native.hubs.universe.dss_reader``:
- ``ProbeImpact.unit_local`` transformed by ``planet_frame.planet_axes_world``,
- ``camera_axes`` = ``(cam_R, cam_U, cam_F)`` right-handed orthonormal basis,
- ``planet_dir_world`` = unit vector from ship toward planet center.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Sequence

from .dss_aim import (
    ProbePatternTarget,
    _sector_name,
    direction_cone_signs,
    probe_footprint_half_angle_deg,
)

Vec3 = tuple[float, float, float]
Mat3 = tuple[Vec3, Vec3, Vec3]

DSS_DEFAULT_PROBE_EXPANSION_S = 5.0
DSS_SKIP_CLUSTER_DEG = 15.0
_FIB_SAMPLE_COUNT = 400


def _dot3(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross3(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _norm3(v: Vec3) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _normalize3(v: Vec3) -> Vec3 | None:
    m = _norm3(v)
    if m <= 1e-9 or not math.isfinite(m):
        return None
    return (v[0] / m, v[1] / m, v[2] / m)


def _build_fibonacci_sphere(n: int) -> tuple[Vec3, ...]:
    ga = math.pi * (3.0 - math.sqrt(5.0))
    pts: list[Vec3] = []
    for i in range(n):
        y = 1.0 - (2.0 * (i + 0.5) / n)
        r = math.sqrt(max(0.0, 1.0 - y * y))
        theta = ga * i
        pts.append((math.cos(theta) * r, y, math.sin(theta) * r))
    return tuple(pts)


_FIB_SPHERE_400: tuple[Vec3, ...] = _build_fibonacci_sphere(_FIB_SAMPLE_COUNT)


def impact_cos_alpha(frac_area: float, elapsed_s: float = DSS_DEFAULT_PROBE_EXPANSION_S) -> float:
    """Exact Cobra spherical-cap cosine threshold from ``fn_0x13996e0``."""
    t_eff = min(1.0, max(0.0, float(elapsed_s) / DSS_DEFAULT_PROBE_EXPANSION_S))
    return max(-1.0, min(1.0, 1.0 - 2.0 * float(frac_area) * (t_eff * t_eff)))


def local_to_world(u_local: Vec3, axes: Mat3) -> Vec3:
    """Transform a planet-local unit vector into world coordinates."""
    ax0, ax1, ax2 = axes
    raw = (
        u_local[0] * ax0[0] + u_local[1] * ax1[0] + u_local[2] * ax2[0],
        u_local[0] * ax0[1] + u_local[1] * ax1[1] + u_local[2] * ax2[1],
        u_local[0] * ax0[2] + u_local[1] * ax1[2] + u_local[2] * ax2[2],
    )
    return _normalize3(raw) or (0.0, 1.0, 0.0)


def _screen_basis(planet_dir_world: Vec3, camera_axes: Mat3) -> tuple[Vec3, Vec3] | None:
    phat = _normalize3(planet_dir_world)
    if phat is None:
        return None
    _cam_r, cam_u, cam_f = camera_axes
    sr = _normalize3(_cross3(cam_u, phat))
    if sr is None:
        sr = _normalize3(_cross3(cam_f, phat))
    if sr is None:
        return None
    su = _normalize3(_cross3(phat, sr))
    if su is None:
        return None
    return (sr, su)


def world_to_screen_polar(
    q_world: Vec3,
    planet_dir_world: Vec3,
    camera_axes: Mat3,
) -> tuple[float, float]:
    """Project a planet-surface unit normal into ``(incidence_deg, screen_angle_deg)``."""
    phat = _normalize3(planet_dir_world) or (0.0, 0.0, 1.0)
    q = _normalize3(q_world) or (-phat[0], -phat[1], -phat[2])
    front = (-phat[0], -phat[1], -phat[2])
    inc_deg = math.degrees(math.acos(max(-1.0, min(1.0, _dot3(q, front)))))
    basis = _screen_basis(phat, camera_axes)
    if basis is None:
        return (round(inc_deg, 2), 0.0)
    sr, su = basis
    ang = math.degrees(math.atan2(_dot3(q, sr), _dot3(q, su))) % 360.0
    return (round(inc_deg, 2), round(ang, 2))


def screen_polar_to_world(
    incidence_deg: float,
    screen_angle_deg: float,
    planet_dir_world: Vec3,
    camera_axes: Mat3,
) -> Vec3:
    """Inverse of ``world_to_screen_polar``: polar target -> planet-surface unit normal."""
    phat = _normalize3(planet_dir_world) or (0.0, 0.0, 1.0)
    front = (-phat[0], -phat[1], -phat[2])
    inc_r = math.radians(max(0.0, min(180.0, float(incidence_deg))))
    ang_r = math.radians(float(screen_angle_deg))
    basis = _screen_basis(phat, camera_axes)
    if basis is None:
        return front
    sr, su = basis
    s_i = math.sin(inc_r)
    c_i = math.cos(inc_r)
    s_a = math.sin(ang_r)
    c_a = math.cos(ang_r)
    tang = (s_a * sr[0] + c_a * su[0], s_a * sr[1] + c_a * su[1], s_a * sr[2] + c_a * su[2])
    raw = (
        c_i * front[0] + s_i * tang[0],
        c_i * front[1] + s_i * tang[1],
        c_i * front[2] + s_i * tang[2],
    )
    return _normalize3(raw) or front


def predict_aim_world_point(
    camera_axes: Mat3,
    planet_dir_world: Vec3,
    incidence_deg: float,
) -> Vec3 | None:
    """Predict the 3D surface unit vector targeted by the current DSS camera aim."""
    phat = _normalize3(planet_dir_world)
    if phat is None or not math.isfinite(incidence_deg):
        return None
    _cam_r, _cam_u, cam_f = camera_axes
    f_dot_p = _dot3(cam_f, phat)
    tang = _normalize3((
        cam_f[0] - f_dot_p * phat[0],
        cam_f[1] - f_dot_p * phat[1],
        cam_f[2] - f_dot_p * phat[2],
    ))
    front = (-phat[0], -phat[1], -phat[2])
    inc_r = math.radians(max(0.0, min(180.0, float(incidence_deg))))
    if tang is None:
        return front if inc_r < math.pi * 0.5 else phat
    raw = (
        front[0] * math.cos(inc_r) + tang[0] * math.sin(inc_r),
        front[1] * math.cos(inc_r) + tang[1] * math.sin(inc_r),
        front[2] * math.cos(inc_r) + tang[2] * math.sin(inc_r),
    )
    return _normalize3(raw)


def estimate_hud_focal_px(
    camera_axes: Mat3 | None,
    planet_dir_world: Vec3 | None,
    target_dot_dist_px: float | None,
) -> float | None:
    """Estimate screen projection focal length (px) from camera offset and HUD dot distance."""
    if camera_axes is None or planet_dir_world is None:
        return None
    if (
        isinstance(target_dot_dist_px, bool)
        or not isinstance(target_dot_dist_px, (int, float))
        or not math.isfinite(target_dot_dist_px)
        or float(target_dot_dist_px) < 20.0
    ):
        return None
    phat = _normalize3(planet_dir_world)
    if phat is None:
        return None
    _cam_r, _cam_u, cam_f = camera_axes
    cam_off = math.acos(max(-1.0, min(1.0, _dot3(cam_f, phat))))
    if not (math.radians(1.0) <= cam_off <= math.radians(80.0)):
        return None
    f_px = float(target_dot_dist_px) / math.tan(cam_off)
    if not (math.isfinite(f_px) and 100.0 <= f_px <= 20000.0):
        return None
    return round(f_px, 2)


def _interp_tick_px(
    inc_deg: float,
    ticks: Sequence[tuple[float, float]],
) -> float | None:
    """Linearly interpolate HUD tick distance (px) for ``inc_deg`` without external imports."""
    pts: list[tuple[float, float]] = []
    for item in ticks:
        if not isinstance(item, (tuple, list)) or len(item) < 2:
            continue
        deg, dist = item[0], item[1]
        if (
            isinstance(deg, (int, float))
            and isinstance(dist, (int, float))
            and not isinstance(deg, bool)
            and not isinstance(dist, bool)
            and math.isfinite(deg)
            and math.isfinite(dist)
            and deg > 0.0
            and dist > 0.0
        ):
            pts.append((float(deg), abs(float(dist))))
    if not pts:
        return None
    pts.sort(key=lambda pair: pair[0])
    norm: list[tuple[float, float]] = []
    for deg, dist in pts:
        if norm and (deg <= norm[-1][0] or dist <= norm[-1][1]):
            continue
        norm.append((deg, dist))
    if not norm:
        return None
    ang = max(0.0, min(180.0, float(inc_deg)))
    if ang <= 0.0:
        return 0.0
    prev_deg, prev_d = 0.0, 0.0
    for deg, tick_d in norm:
        if ang <= deg:
            span = deg - prev_deg
            if span <= 1e-9:
                return tick_d
            return prev_d + ((ang - prev_deg) / span) * (tick_d - prev_d)
        prev_deg, prev_d = deg, tick_d
    return prev_d


def _occluding_ring(
    q_world: Vec3,
    planet_frame: Any,
    *,
    ticks: Sequence[tuple[float, float]] = (),
    hud_focal_px: float | None = None,
) -> Any | None:
    """Return the widest ring visually overlapping ``q_world`` on screen, or ``None``."""
    rings = getattr(planet_frame, 'rings', ()) or ()
    if not rings:
        return None
    radius_m = float(planet_frame.radius_m)
    dist_m = float(planet_frame.distance_m)
    phat = _normalize3(planet_frame.planet_dir_world)
    if phat is None or radius_m <= 0.0 or dist_m <= 0.0:
        return None

    # Ship relative to planet center O = -dist * phat.
    ox, oy, oz = -dist_m * phat[0], -dist_m * phat[1], -dist_m * phat[2]
    front = (-phat[0], -phat[1], -phat[2])
    inc_deg = math.degrees(math.acos(max(-1.0, min(1.0, _dot3(q_world, front)))))

    use_reticle_ray = (
        bool(ticks)
        and isinstance(hud_focal_px, (int, float))
        and not isinstance(hud_focal_px, bool)
        and math.isfinite(hud_focal_px)
        and 100.0 <= float(hud_focal_px) <= 20000.0
    )
    if use_reticle_ray:
        tgt_px = _interp_tick_px(inc_deg, ticks)
        if tgt_px is not None:
            q_dot_p = _dot3(q_world, phat)
            tang = _normalize3((
                q_world[0] - q_dot_p * phat[0],
                q_world[1] - q_dot_p * phat[1],
                q_world[2] - q_dot_p * phat[2],
            ))
            if tang is None or tgt_px <= 0.0:
                vis_rad = 0.0
                d_aim = phat
            else:
                vis_rad = math.atan(tgt_px / float(hud_focal_px))
                c = math.cos(vis_rad)
                s = math.sin(vis_rad)
                d_aim = (
                    c * phat[0] + s * tang[0],
                    c * phat[1] + s * tang[1],
                    c * phat[2] + s * tang[2],
                )
            sin_v = math.sin(vis_rad)
            disc = radius_m * radius_m - (dist_m * sin_v) ** 2
            t_planet = (dist_m * math.cos(vis_rad) - math.sqrt(disc)) if disc >= 0.0 else math.inf

            best_ring = None
            best_outer = -1.0
            for ring in rings:
                nw = _normalize3(ring.normal_world)
                if nw is None:
                    continue
                inner_m = float(ring.inner_m)
                outer_m = float(ring.outer_m)
                if inner_m <= 0.0 or outer_m <= inner_m:
                    continue
                h_o = ox * nw[0] + oy * nw[1] + oz * nw[2]
                denom = d_aim[0] * nw[0] + d_aim[1] * nw[1] + d_aim[2] * nw[2]
                if abs(denom) <= 1e-6:
                    continue
                t = -h_o / denom
                if not (0.0 < t < t_planet):
                    continue
                ix = ox + t * d_aim[0]
                iy = oy + t * d_aim[1]
                iz = oz + t * d_aim[2]
                rc = math.sqrt(ix * ix + iy * iy + iz * iz)
                if (0.96 * inner_m <= rc <= 1.04 * outer_m) and outer_m > best_outer:
                    best_outer = outer_m
                    best_ring = ring
            return best_ring

    # Fallback (no HUD ticks/focal length): pure straight view-ray check to surface point P.
    px, py, pz = radius_m * q_world[0], radius_m * q_world[1], radius_m * q_world[2]
    best_ring = None
    best_outer = -1.0
    for ring in rings:
        nw = _normalize3(ring.normal_world)
        if nw is None:
            continue
        inner_m = float(ring.inner_m)
        outer_m = float(ring.outer_m)
        if inner_m <= 0.0 or outer_m <= inner_m:
            continue
        h_o = ox * nw[0] + oy * nw[1] + oz * nw[2]
        h_p = px * nw[0] + py * nw[1] + pz * nw[2]
        if h_o * h_p >= 0.0:
            continue
        denom = h_o - h_p
        if abs(denom) <= 1e-6:
            continue
        t = h_o / denom
        if not (0.0 < t < 1.0):
            continue
        ix = ox + t * (px - ox)
        iy = oy + t * (py - oy)
        iz = oz + t * (pz - oz)
        r_cross = math.sqrt(ix * ix + iy * iy + iz * iz)
        if (0.95 * inner_m <= r_cross <= 1.05 * outer_m) and outer_m > best_outer:
            best_outer = outer_m
            best_ring = ring
    return best_ring


def is_world_point_ring_occluded(
    q_world: Vec3,
    planet_frame: Any,
    *,
    ticks: Sequence[tuple[float, float]] = (),
    hud_focal_px: float | None = None,
) -> bool:
    """Return ``True`` when the aiming ray/view ray to ``q_world`` overlaps a planetary ring."""
    return _occluding_ring(q_world, planet_frame, ticks=ticks, hud_focal_px=hud_focal_px) is not None


def compute_ring_clearance_guidance(
    gap_world: Vec3,
    ring_normal_world: Vec3,
    ref_axes: Mat3,
) -> tuple[str, str]:
    """Return bilingual orbital move direction ``(ko, en)`` to cross the ring plane toward ``gap_world``."""
    nw = _normalize3(ring_normal_world)
    if nw is None:
        return ('고리 위나 아래', 'above or below the ring plane')
    sign = 1.0 if _dot3(gap_world, nw) >= 0.0 else -1.0
    mw = (sign * nw[0], sign * nw[1], sign * nw[2])
    right_ax, up_ax, _fwd_ax = ref_axes
    mr = _dot3(mw, right_ax)
    mu = _dot3(mw, up_ax)
    sx, sy = direction_cone_signs(mr, mu)
    if sx == 0 and sy == 0:
        return ('고리 위나 아래', 'above or below the ring plane')
    ko_parts: list[str] = []
    en_parts: list[str] = []
    if sx != 0:
        ko_parts.append('오른쪽' if sx > 0 else '왼쪽')
        en_parts.append('right' if sx > 0 else 'left')
    if sy != 0:
        ko_parts.append('위' if sy > 0 else '아래')
        en_parts.append('up' if sy > 0 else 'down')
    return (' '.join(ko_parts), ' '.join(en_parts))


def _make_target_from_polar(inc_deg: float, screen_angle_deg: float) -> ProbePatternTarget:
    inc_i = int(round(max(0.0, min(180.0, inc_deg))))
    if inc_i < 10:
        return ProbePatternTarget('앞면 중앙', 'front center', 0.0, 0.0, 'front')
    if inc_i > 170:
        return ProbePatternTarget('뒷면 중앙', 'back center', 0.0, 180.0, 'back')
    ko_sec, en_sec = _sector_name(screen_angle_deg)
    side = 'back' if inc_deg > 90.0 else 'front'
    if side == 'back':
        return ProbePatternTarget(
            f'뒷면 {ko_sec} {inc_i}도',
            f'back {en_sec} {inc_i} degrees',
            screen_angle_deg,
            inc_deg,
            side,
        )
    return ProbePatternTarget(
        f'{ko_sec} {inc_i}도',
        f'{en_sec} {inc_i} degrees',
        screen_angle_deg,
        inc_deg,
        side,
    )


@dataclass(frozen=True)
class DssCoverageAdvice:
    """Real-time spherical coverage and ring-aware next-probe recommendation."""

    estimated_coverage_pct: float
    effective_cap_half_angle_deg: float
    uncovered_count: int
    clear_uncovered_count: int
    ring_blocked_uncovered_count: int
    all_remaining_ring_blocked: bool
    reposition_direction_ko: str | None = None
    reposition_direction_en: str | None = None
    recommended_target: ProbePatternTarget | None = None
    recommended_world_pt: Vec3 | None = None


def _build_world_caps(
    planet_frame: Any,
    probe_impacts: Sequence[Any],
    efficiency_target: int | None,
    in_flight_world_pts: Sequence[tuple[Vec3, float]] = (),
) -> tuple[list[tuple[Vec3, float]], float]:
    axes = planet_frame.planet_axes_world
    caps: list[tuple[Vec3, float]] = []
    last_alpha: float | None = None
    for imp in probe_impacts:
        qw = local_to_world(imp.unit_local, axes)
        ca = impact_cos_alpha(imp.frac_area, imp.elapsed_s)
        caps.append((qw, ca))
        last_alpha = math.degrees(math.acos(impact_cos_alpha(imp.frac_area, DSS_DEFAULT_PROBE_EXPANSION_S)))
    alpha_deg = last_alpha if last_alpha is not None else probe_footprint_half_angle_deg(efficiency_target)
    cos_default = math.cos(math.radians(max(0.5, min(179.0, alpha_deg))))
    for pt_w, _ts in in_flight_world_pts:
        nw = _normalize3(pt_w)
        if nw is not None:
            caps.append((nw, cos_default))
    return (caps, alpha_deg)


def evaluate_dss_coverage(
    planet_frame: Any,
    camera_axes: Mat3,
    ship_axes: Mat3 | None,
    probe_impacts: Sequence[Any],
    efficiency_target: int | None,
    *,
    in_flight_world_pts: Sequence[tuple[Vec3, float]] = (),
    current_target_world: Vec3 | None = None,
    ring_skipped_world: Sequence[Vec3] = (),
    ticks: Sequence[tuple[float, float]] = (),
    hud_focal_px: float | None = None,
) -> DssCoverageAdvice:
    """Evaluate exact uncovered spherical points, ring occlusion, and optimal next aim point."""
    caps, alpha_deg = _build_world_caps(planet_frame, probe_impacts, efficiency_target, in_flight_world_pts)
    cos_full = math.cos(math.radians(max(0.5, min(179.0, alpha_deg))))
    cos_keep = math.cos(math.radians(max(0.5, min(179.0, alpha_deg * 0.55))))
    cos_skip = math.cos(math.radians(DSS_SKIP_CLUSTER_DEG))

    uncovered: list[Vec3] = []
    clear_pts: list[Vec3] = []
    blocked_pts: list[Vec3] = []
    occluding_rings: list[Any] = []
    covered_count = 0

    for pt in _FIB_SPHERE_400:
        is_cov = any(_dot3(pt, cw) >= ca for cw, ca in caps)
        if is_cov:
            covered_count += 1
            continue
        uncovered.append(pt)
        ring = _occluding_ring(pt, planet_frame, ticks=ticks, hud_focal_px=hud_focal_px)
        if ring is not None:
            blocked_pts.append(pt)
            occluding_rings.append(ring)
        else:
            clear_pts.append(pt)

    est_pct = round(100.0 * covered_count / len(_FIB_SPHERE_400), 2)
    uncov_n = len(uncovered)
    clear_n = len(clear_pts)
    blocked_n = len(blocked_pts)

    if uncov_n == 0:
        return DssCoverageAdvice(
            estimated_coverage_pct=est_pct,
            effective_cap_half_angle_deg=round(alpha_deg, 2),
            uncovered_count=0,
            clear_uncovered_count=0,
            ring_blocked_uncovered_count=0,
            all_remaining_ring_blocked=False,
        )

    def _make_reposition_advice(source_pts: Sequence[Vec3], ring_pool: Sequence[Any]) -> DssCoverageAdvice:
        sn = len(source_pts)
        cx = sum(p[0] for p in source_pts) / sn
        cy = sum(p[1] for p in source_pts) / sn
        cz = sum(p[2] for p in source_pts) / sn
        gap_w = _normalize3((cx, cy, cz)) or source_pts[0]
        widest_ring = max(ring_pool, key=lambda r: float(r.outer_m))
        ko_dir, en_dir = compute_ring_clearance_guidance(
            gap_w,
            widest_ring.normal_world,
            ship_axes if ship_axes is not None else camera_axes,
        )
        return DssCoverageAdvice(
            estimated_coverage_pct=est_pct,
            effective_cap_half_angle_deg=round(alpha_deg, 2),
            uncovered_count=uncov_n,
            clear_uncovered_count=clear_n,
            ring_blocked_uncovered_count=blocked_n,
            all_remaining_ring_blocked=True,
            reposition_direction_ko=ko_dir,
            reposition_direction_en=en_dir,
        )

    probe_pts = max(4.0, _FIB_SAMPLE_COUNT * (1.0 - cos_full) * 0.5)
    min_useful_gain = max(3, int(round(0.15 * probe_pts)))
    mostly_ring_blocked = (blocked_n >= 4 and (blocked_n / uncov_n) >= 0.75)
    all_blocked = (clear_n == 0) or (clear_n < 4 and (clear_n / uncov_n) < 0.08)
    if all_blocked and blocked_pts:
        return _make_reposition_advice(blocked_pts, occluding_rings)

    candidates = [
        pt for pt in clear_pts
        if not any(_dot3(pt, sw) >= cos_skip for sw in ring_skipped_world)
    ]
    if not candidates:
        rings = getattr(planet_frame, 'rings', ()) or ()
        if blocked_pts:
            return _make_reposition_advice(blocked_pts, occluding_rings)
        if rings:
            source_pts = ring_skipped_world if ring_skipped_world else uncovered
            return _make_reposition_advice(source_pts, rings)
        candidates = clear_pts

    best_pt = candidates[0]
    best_gain = 0
    best_score = -1.0
    best_polar = world_to_screen_polar(best_pt, planet_frame.planet_dir_world, camera_axes)
    for cand in candidates:
        gain = sum(1 for u in clear_pts if _dot3(cand, u) >= cos_full)
        inc_deg, scr_ang = world_to_screen_polar(cand, planet_frame.planet_dir_world, camera_axes)
        score = gain + 0.08 * (180.0 - inc_deg) / 180.0
        if score > best_score:
            best_score = score
            best_gain = gain
            best_pt = cand
            best_polar = (inc_deg, scr_ang)

    if mostly_ring_blocked and best_gain < min_useful_gain:
        return _make_reposition_advice(blocked_pts, occluding_rings)

    # Hysteresis: keep current dynamic target while still uncovered, clear, and worthwhile.
    if current_target_world is not None:
        cw = _normalize3(current_target_world)
        if cw is not None:
            still_needed = not any(_dot3(cw, p_w) >= cos_keep for p_w, _ca in caps)
            skipped = any(_dot3(cw, sw) >= cos_skip for sw in ring_skipped_world)
            worthwhile = (
                not mostly_ring_blocked
                or sum(1 for u in clear_pts if _dot3(cw, u) >= cos_full) >= min_useful_gain
            )
            if (
                still_needed
                and not skipped
                and worthwhile
                and not is_world_point_ring_occluded(cw, planet_frame, ticks=ticks, hud_focal_px=hud_focal_px)
            ):
                inc_deg, scr_ang = world_to_screen_polar(cw, planet_frame.planet_dir_world, camera_axes)
                return DssCoverageAdvice(
                    estimated_coverage_pct=est_pct,
                    effective_cap_half_angle_deg=round(alpha_deg, 2),
                    uncovered_count=uncov_n,
                    clear_uncovered_count=clear_n,
                    ring_blocked_uncovered_count=blocked_n,
                    all_remaining_ring_blocked=False,
                    recommended_target=_make_target_from_polar(inc_deg, scr_ang),
                    recommended_world_pt=cw,
                )

    return DssCoverageAdvice(
        estimated_coverage_pct=est_pct,
        effective_cap_half_angle_deg=round(alpha_deg, 2),
        uncovered_count=uncov_n,
        clear_uncovered_count=clear_n,
        ring_blocked_uncovered_count=blocked_n,
        all_remaining_ring_blocked=False,
        recommended_target=_make_target_from_polar(best_polar[0], best_polar[1]),
        recommended_world_pt=best_pt,
    )


def evaluate_crosshair_surface_state(
    camera_axes: Mat3 | None,
    planet_frame: Any,
    cur_incidence_deg: float | None,
    probe_impacts: Sequence[Any],
    *,
    efficiency_target: int | None = None,
    in_flight_world_pts: Sequence[tuple[Vec3, float]] = (),
) -> str:
    """Return ``'mapped'``, ``'unmapped'``, or ``'unknown'`` for the current DSS aim point."""
    if camera_axes is None or planet_frame is None or cur_incidence_deg is None:
        return 'unknown'
    if not probe_impacts and not in_flight_world_pts:
        return 'unmapped'
    pred_w = predict_aim_world_point(camera_axes, planet_frame.planet_dir_world, cur_incidence_deg)
    if pred_w is None:
        return 'unknown'
    caps, _alpha = _build_world_caps(planet_frame, probe_impacts, efficiency_target, in_flight_world_pts)
    return 'mapped' if any(_dot3(pred_w, cw) >= ca for cw, ca in caps) else 'unmapped'


__all__ = [
    'DSS_DEFAULT_PROBE_EXPANSION_S',
    'DSS_SKIP_CLUSTER_DEG',
    'DssCoverageAdvice',
    'compute_ring_clearance_guidance',
    'estimate_hud_focal_px',
    'evaluate_crosshair_surface_state',
    'evaluate_dss_coverage',
    'impact_cos_alpha',
    'is_world_point_ring_occluded',
    'local_to_world',
    'predict_aim_world_point',
    'screen_polar_to_world',
    'world_to_screen_polar',
]
