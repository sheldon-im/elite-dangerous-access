"""Hybrid fusion combining RadarRenderSystem semantic blips with Cobra SensorSystem 3D metrics.

Extracted from ``native/radar_bridge.py`` to keep each native bridge focused and well under
the module size ceiling. Pure read-only, zero OCR, fail-closed on invalid/non-finite telemetry.
"""
from __future__ import annotations

from dataclasses import replace
import math
import time
from typing import Any


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)


def _is_finite_vec3(vec: Any) -> bool:
    return (
        isinstance(vec, (tuple, list))
        and len(vec) == 3
        and all(_is_finite_number(c) for c in vec)
    )


def classify_radar_clock(x: float, z: float) -> int:
    """Map radar ``(x=Right, z=Forward)`` to integer clock position 1..12 (12=ahead, 3=right, 6=rear, 9=left)."""
    if not (_is_finite_number(x) and _is_finite_number(z)):
        return 12
    if abs(x) < 1e-6 and abs(z) < 1e-6:
        return 12
    # atan2(x, z) gives 0 deg at +Z (12 o'clock), +90 deg at +X (3 o'clock), 180 at -Z (6 o'clock).
    deg = math.degrees(math.atan2(x, z)) % 360.0
    hour = int((deg + 15.0) // 30.0) % 12
    return 12 if hour == 0 else hour


def classify_radar_elevation(x: float, y: float, z: float) -> str:
    """Classify vertical elevation relative to ship nose plane: 'above', 'below', or 'level'."""
    if not (_is_finite_number(x) and _is_finite_number(y) and _is_finite_number(z)):
        return 'level'
    if abs(x) > 120.0 or abs(y) > 120.0 or abs(z) > 120.0:
        return 'level'
    dist = math.sqrt(x * x + y * y + z * z)
    if dist < 1e-5:
        return 'level'
    uy = y / dist
    if uy >= 0.25:
        return 'above'
    if uy <= -0.25:
        return 'below'
    return 'level'


def classify_blip_affiliation(
    r: float,
    g: float,
    b: float,
    a: float,
    *,
    hardpoints: bool = False,
) -> str:
    """Classify radar blip color into semantic affiliation/object category.

    Colors verified against live ``EliteDangerous64.exe`` combat/station radar buckets:
    - Neutral NPC orange: ``(1.0, 0.118, 0.0, 1.0)``
    - Armed / flashing yellow-orange: ``(0.945, 0.682, 0.004, 1.0)``
    - Security / ally green: ``(0.196, 0.749, 0.0, 1.0)`` or ``(0.443, 0.827, 0.0, 1.0)``
    - White wake / canister / material / beacon: ``r ~= g ~= b > 0.18``
    - Hostile red: ``r >= 0.70, g <= 0.06, b <= 0.06``
    - Unresolved/fading signature: ``a < 0.90``
    """
    if a < 0.90:
        return 'unresolved'
    if r >= 0.08 and abs(r - g) <= 0.09 and abs(g - b) <= 0.09 and abs(r - b) <= 0.09:
        return 'object_white'
    if g >= 0.45 and g > r * 1.15 and g > b * 1.5:
        return 'ally_green'
    if b >= 0.50 and b > r * 1.3:
        return 'wing_blue'
    if r >= 0.70 and g <= 0.06 and b <= 0.06:
        return 'hostile_red'
    if hardpoints or (r >= 0.75 and g >= 0.40 and b <= 0.20):
        return 'armed_orange'
    return 'neutral_orange'


# Where the game's code draws the lines (RVA 0x38CBA40, read on 4.5.0.2).
HOSTILE_STANDING, FRIENDLY_STANDING, UNIDENTIFIED_STANDING = -90.0, 4.0, 3.4e38
# While its colour changes, a mark passes through red for up to 1.2s; a mark may also blink.
RED_HOLDS_S, RED_GAP_S = 3.0, 1.5
_NO_CONTACT = 0


def is_standing(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and not math.isnan(value)


def affiliation_from_standing(standing: float) -> str:
    """How a ship stands towards us, from the game's own number."""
    if standing <= HOSTILE_STANDING:
        return 'hostile_red'
    if standing >= UNIDENTIFIED_STANDING:
        return 'unresolved'
    return 'ally_green' if standing >= FRIENDLY_STANDING else 'neutral_orange'


def held_red(red_since: dict[int, tuple[float, float]], handles: set[int], now: float) -> set[int]:
    """Contacts whose red mark has stayed or blinked for at least ``RED_HOLDS_S``."""
    for handle in handles:
        first, last = red_since.get(handle, (now, now))
        red_since[handle] = (first if now - last <= RED_GAP_S else now, now)
    for handle in [h for h, (_first, last) in red_since.items() if now - last > RED_GAP_S]:
        del red_since[handle]
    return {h for h in handles if now - red_since[h][0] >= RED_HOLDS_S}


def judged_affiliations(
    blips: Any,
    contacts: Any,
    matched: dict[int, Any],
    red_since: dict[int, tuple[float, float]],
    now: float,
) -> list[str]:
    """Determine hostile affiliation from game standing when available, keeping a 3s red fallback."""
    found = [b.affiliation for b in blips]
    if not any(is_standing(getattr(c, 'standing', None)) for c in contacts):
        return found
    held = held_red(
        red_since,
        {getattr(matched.get(i), 'handle_obj', _NO_CONTACT) for i, a in enumerate(found) if a == 'hostile_red'},
        now,
    )
    seen = {c.handle_obj for c in matched.values()}
    missed = any(
        is_standing(c.standing) and c.standing <= HOSTILE_STANDING and c.handle_obj not in seen
        for c in contacts
    )
    for i, colour in enumerate(found):
        c = matched.get(i)
        standing = getattr(c, 'standing', None)
        if is_standing(standing) and standing <= HOSTILE_STANDING:
            found[i] = 'hostile_red'
        elif colour == 'hostile_red' and (c is None or is_standing(standing)):
            if not missed and getattr(c, 'handle_obj', _NO_CONTACT) not in held:
                found[i] = 'neutral_orange'
    return found


def blip_sort_distance(blip: Any) -> float:
    """Sort key preferring true sensor meter distance over rim-saturated ``distance_norm``."""
    dm = getattr(blip, 'distance_m', None)
    if _is_finite_number(dm) and float(dm) >= 0.0:
        return float(dm)
    dn = getattr(blip, 'distance_norm', 99.0)
    return 1e9 + (float(dn) if _is_finite_number(dn) else 99.0)


def enrich_radar_snapshot_with_sensors(
    snap: Any,
    sensor_snap: Any,
    *,
    max_match_angle_deg: float = 12.0,
    red_since: dict[int, tuple[float, float]] | None = None,
    now: float = 0.0,
) -> Any:
    """Fuse ``RadarRenderSystem`` semantic blips with ``SensorSystem`` true 3D meters & velocities."""
    from native.hubs.ship_state.bridges.radar import RadarBlip, RadarSnapshot

    if not getattr(snap, 'visible', False) or sensor_snap is None:
        return snap
    contacts = tuple(getattr(sensor_snap, 'contacts', ()) or ())
    own_spd_raw = getattr(sensor_snap, 'own_speed_mps', None)
    if not contacts and not _is_finite_number(own_spd_raw):
        return snap

    blips = list(snap.blips)
    min_cos = math.cos(math.radians(max_match_angle_deg))
    matched_b_to_c: dict[int, Any] = {}
    used_c: set[int] = set()

    # 1) Direct locked-target pairing first (authoritative handle_obj lock)
    locked_c_idx: int | None = None
    for ci, c in enumerate(contacts):
        if getattr(c, 'is_locked', False):
            locked_c_idx = ci
            break
    if locked_c_idx is not None:
        locked_c = contacts[locked_c_idx]
        locked_b_idx = next((bi for bi, b in enumerate(blips) if b.targeted), None)
        if locked_b_idx is None and blips and _is_finite_vec3(getattr(locked_c, 'unit_xyz', None)):
            cux, cuy, cuz = locked_c.unit_xyz
            best_dot = min_cos
            for bi, b in enumerate(blips):
                bn = math.sqrt(b.x * b.x + b.y * b.y + b.z * b.z)
                if bn <= 1e-6:
                    continue
                dot = (b.x * cux + b.y * cuy + b.z * cuz) / bn
                if dot > best_dot:
                    best_dot = dot
                    locked_b_idx = bi
        if locked_b_idx is not None:
            matched_b_to_c[locked_b_idx] = locked_c
            used_c.add(locked_c_idx)

    # 2) Greedy minimum-angle matching for remaining blips & sensor contacts
    pairs: list[tuple[float, int, int]] = []
    for bi, b in enumerate(blips):
        if bi in matched_b_to_c:
            continue
        bn = math.sqrt(b.x * b.x + b.y * b.y + b.z * b.z)
        if bn <= 1e-6:
            continue
        bux, buy, buz = b.x / bn, b.y / bn, b.z / bn
        for ci, c in enumerate(contacts):
            if ci in used_c or not _is_finite_vec3(getattr(c, 'unit_xyz', None)):
                continue
            cux, cuy, cuz = c.unit_xyz
            dot = bux * cux + buy * cuy + buz * cuz
            if dot >= min_cos:
                pairs.append((dot, bi, ci))
    pairs.sort(key=lambda item: item[0], reverse=True)
    for _dot, bi, ci in pairs:
        if bi in matched_b_to_c or ci in used_c:
            continue
        matched_b_to_c[bi] = contacts[ci]
        used_c.add(ci)

    # 3) Build enriched blips with exact instant body-frame direction + real meters + velocity
    new_blips: list[RadarBlip] = []
    judged = judged_affiliations(blips, contacts, matched_b_to_c, {} if red_since is None else red_since, now)
    targeted_pos = snap.targeted_position
    targeted_dist_m: float | None = None
    targeted_closing_mps: float | None = None

    for bi, b in enumerate(blips):
        c = matched_b_to_c.get(bi)
        if c is None:
            new_blips.append(b if judged[bi] == b.affiliation else replace(b, affiliation=judged[bi]))
            continue
        nx, ny, nz = b.x, b.y, b.z
        clock = b.clock
        elev = b.elevation
        c_unit = getattr(c, 'unit_xyz', None)
        if _is_finite_vec3(c_unit):
            cux, cuy, cuz = float(c_unit[0]), float(c_unit[1]), float(c_unit[2])
            scale = b.distance_norm if b.distance_norm > 1e-4 else 1.0
            nx, ny, nz = cux * scale, cuy * scale, cuz * scale
            clock = classify_radar_clock(nx, nz)
            elev = classify_radar_elevation(nx, ny, nz)
        is_tgt = bool(b.targeted or getattr(c, 'is_locked', False))
        c_dist = getattr(c, 'distance_m', None)
        c_spd = getattr(c, 'speed_mps', None)
        c_cls = getattr(c, 'closing_speed_mps', None)
        dist_val = float(c_dist) if (_is_finite_number(c_dist) and float(c_dist) >= 0.0) else None
        spd_val = float(c_spd) if (_is_finite_number(c_spd) and float(c_spd) >= 0.0) else None
        cls_val = float(c_cls) if _is_finite_number(c_cls) else None
        enriched = RadarBlip(
            shape=b.shape,
            hollow=b.hollow,
            hardpoints=b.hardpoints,
            targeted=is_tgt,
            affiliation=judged[bi],
            x=float(nx),
            y=float(ny),
            z=float(nz),
            rgba=b.rgba,
            distance_norm=b.distance_norm,
            clock=clock,
            elevation=elev,
            distance_m=dist_val,
            speed_mps=spd_val,
            closing_speed_mps=cls_val,
            local_xyz_m=c.local_xyz_m if _is_finite_vec3(getattr(c, 'local_xyz_m', None)) else None,
            sensor_enriched=True,
        )
        new_blips.append(enriched)
        if is_tgt:
            if _is_finite_vec3(c_unit):
                cux, cuy, cuz = float(c_unit[0]), float(c_unit[1]), float(c_unit[2])
                tscale = min(1.0, b.distance_norm) if b.distance_norm > 1e-4 else 1.0
                targeted_pos = (float(cux * tscale), float(cuy * tscale), float(cuz * tscale))
            if dist_val is not None:
                targeted_dist_m = dist_val
            if cls_val is not None:
                targeted_closing_mps = cls_val

    if targeted_dist_m is None and locked_c_idx is not None:
        lc = contacts[locked_c_idx]
        lc_dist = getattr(lc, 'distance_m', None)
        if _is_finite_number(lc_dist) and float(lc_dist) >= 0.0:
            targeted_dist_m = float(lc_dist)
        lc_cls = getattr(lc, 'closing_speed_mps', None)
        if _is_finite_number(lc_cls):
            targeted_closing_mps = float(lc_cls)
        lc_unit = getattr(lc, 'unit_xyz', None)
        if _is_finite_vec3(lc_unit):
            targeted_pos = (float(lc_unit[0]), float(lc_unit[1]), float(lc_unit[2]))

    new_blips.sort(key=lambda b: (0 if b.targeted else 1, blip_sort_distance(b)))
    lead_u = getattr(sensor_snap, 'lead_unit_xyz', None)
    lead_pos = (
        (float(lead_u[0]), float(lead_u[1]), float(lead_u[2]))
        if _is_finite_vec3(lead_u)
        else None
    )
    lead_off_raw = getattr(sensor_snap, 'lead_offset_deg', None)
    gimbal_trk = bool(getattr(sensor_snap, 'gimbal_tracking', False))
    return RadarSnapshot(
        visible=snap.visible,
        spheres=snap.spheres,
        small_spheres=snap.small_spheres,
        blips=tuple(new_blips),
        targeted_position=targeted_pos,
        radar_sys_addr=snap.radar_sys_addr,
        radar_inst_addr=snap.radar_inst_addr,
        radar_obj_addr=snap.radar_obj_addr,
        sensor_enriched=bool(matched_b_to_c or targeted_dist_m is not None),
        own_speed_mps=float(own_spd_raw) if (_is_finite_number(own_spd_raw) and float(own_spd_raw) >= 0.0) else None,
        targeted_distance_m=targeted_dist_m,
        targeted_closing_speed_mps=targeted_closing_mps,
        lead_position=lead_pos,
        lead_offset_deg=float(lead_off_raw) if _is_finite_number(lead_off_raw) else None,
        gimbal_tracking=gimbal_trk,
        celestial_entries=snap.celestial_entries,
    )


def maybe_enrich_with_sensors(
    session: Any,
    snap: Any,
    *,
    build_id: str | None,
    cache: Any | None = None,
) -> Any:
    """Optionally enrich a visible ``RadarSnapshot`` with ``SensorSystem`` true 3D metrics (fail-closed)."""
    if not getattr(snap, 'visible', False) or not getattr(snap, 'radar_obj_addr', 0) or not build_id:
        return snap
    try:
        from native.hubs.ship_state.bridges.sensor import read_sensor_snapshot

        sensor_snap = read_sensor_snapshot(
            session,
            radar_obj_addr=snap.radar_obj_addr,
            build_id=build_id,
            cache=cache,
        )
    except Exception:
        return snap
    if sensor_snap is None:
        return snap
    return enrich_radar_snapshot_with_sensors(
        snap,
        sensor_snap,
        red_since=getattr(cache, 'red_since', None),
        now=time.monotonic(),
    )
