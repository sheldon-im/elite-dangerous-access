"""Bounded pure-RPM reader for ``radar_obj + 0x90`` celestial icon_type & danger RGBA.

Keeps ``radar.py`` compact while enriching ``RadarSphere`` with native
``body_class`` (``star | planet | moon | other_celestial | unknown``) and
``is_danger_rgba`` (crimson exclusion color), plus far-range directional entries.
Zero writes, zero injection, zero OCR; fail-open to ``()`` / ``'unknown'`` on
unmapped or unreadable ``radar_obj`` while always re-raising ``PacketAnchorChanged``.
"""
from __future__ import annotations

from dataclasses import replace
import math
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.hubs.ship_state.bridges.radar_models import (
    RadarCelestialEntry,
    RadarSphere,
    _MAX_SPHERE_COORD_ABS,
    _MAX_SPHERE_RADIUS,
    _finite_coords,
    _is_plausible_user_ptr,
    classify_danger_rgba,
)

RADAR_OBJ_CELESTIAL_VEC_OFFSET = 0x90
RADAR_OBJ_READ_SIZE = 0xA8
RADAR_CELESTIAL_ENTRY_STRIDE = 0xD0
MAX_CELESTIAL_ENTRIES = 128
MAX_HEAP_ICON_FALLBACK_READS = 4
SPHERE_MATCH_MAX_DIST = 0.025

_ENTRY_KIND_CELESTIAL = 7
_ICON_INLINE_OFFSET = 0x30
_ICON_VEC_OFFSET = 0x80
_ENTRY_POS_OFFSET = 0xA0
_ENTRY_SPHERE_FLAG_A_OFFSET = 0xBC
_ENTRY_SPHERE_FLAG_B_OFFSET = 0xBD
_ENTRY_RADIUS_OFFSET = 0xC0
_ENTRY_RGBA_OFFSET = 0xC4
_ENTRY_STYLE_OFFSET = 0xC8

ICON_TYPE_BODY_CLASS: dict[int, str] = {
    5: 'star',
    6: 'moon',
    7: 'planet',
    8: 'other_celestial',
}


def read_radar_celestial_entries(
    session: Any,
    radar_obj_addr: int,
    robj_owner_slot: int,
) -> tuple[RadarCelestialEntry, ...]:
    """Read bounded ``radar_obj + 0x90`` celestial entries within packet budget.

    Uses at most ``1`` object header read + ``1`` array read + ``<= 4`` heap-spilled
    icon reads (inline ``+0x30`` icons cost ``0`` extra RPM calls).
    """
    if not (_is_plausible_user_ptr(radar_obj_addr) and _is_plausible_user_ptr(robj_owner_slot)):
        return ()

    try:
        obj_buf = session.read(
            radar_obj_addr,
            RADAR_OBJ_READ_SIZE,
            robj_owner_slot,
            radar_obj_addr,
            RADAR_OBJ_READ_SIZE,
        )
    except PacketAnchorChanged:
        raise
    except (NativeReadError, KeyError, ValueError, struct.error):
        return ()

    if len(obj_buf) < RADAR_OBJ_READ_SIZE:
        return ()

    cap, cnt, ptr = struct.unpack_from('<QQQ', obj_buf, RADAR_OBJ_CELESTIAL_VEC_OFFSET)
    read_cnt = min(int(cnt), int(cap), MAX_CELESTIAL_ENTRIES)
    if read_cnt <= 0 or not _is_plausible_user_ptr(ptr):
        return ()

    total_bytes = read_cnt * RADAR_CELESTIAL_ENTRY_STRIDE
    try:
        entries_blob = session.read(
            ptr,
            total_bytes,
            radar_obj_addr + RADAR_OBJ_CELESTIAL_VEC_OFFSET + 16,
            ptr,
            total_bytes,
        )
    except PacketAnchorChanged:
        raise
    except (NativeReadError, KeyError, ValueError, struct.error):
        return ()

    if len(entries_blob) < RADAR_CELESTIAL_ENTRY_STRIDE:
        return ()

    avail_cnt = min(read_cnt, len(entries_blob) // RADAR_CELESTIAL_ENTRY_STRIDE)
    entries: list[RadarCelestialEntry] = []
    heap_reads = 0

    for idx in range(avail_cnt):
        base = idx * RADAR_CELESTIAL_ENTRY_STRIDE
        entry_va = ptr + base
        entry_kind = struct.unpack_from('<I', entries_blob, base)[0]
        _icon_cap, icon_cnt, icon_ptr = struct.unpack_from('<QQQ', entries_blob, base + _ICON_VEC_OFFSET)
        x, y, z = struct.unpack_from('<3f', entries_blob, base + _ENTRY_POS_OFFSET)
        if not _finite_coords(x, y, z, max_abs=_MAX_SPHERE_COORD_ABS):
            continue

        has_sphere = bool(
            entries_blob[base + _ENTRY_SPHERE_FLAG_A_OFFSET]
            or entries_blob[base + _ENTRY_SPHERE_FLAG_B_OFFSET]
        )
        radius = struct.unpack_from('<f', entries_blob, base + _ENTRY_RADIUS_OFFSET)[0]
        if not (math.isfinite(radius) and 0.0 <= radius <= _MAX_SPHERE_RADIUS):
            has_sphere = False
            radius = 0.0

        rb, gb, bb, ab = struct.unpack_from('<4B', entries_blob, base + _ENTRY_RGBA_OFFSET)
        rgba = (rb / 255.0, gb / 255.0, bb / 255.0, ab / 255.0)
        is_danger = classify_danger_rgba(rgba)
        style = struct.unpack_from('<I', entries_blob, base + _ENTRY_STYLE_OFFSET)[0]

        icon_type = 0
        scale = 0.0
        if icon_cnt >= 1:
            if icon_ptr == entry_va + _ICON_INLINE_OFFSET:
                icon_type, scale = struct.unpack_from('<If', entries_blob, base + _ICON_INLINE_OFFSET)
            elif (
                icon_cnt <= 4
                and _is_plausible_user_ptr(icon_ptr)
                and heap_reads < MAX_HEAP_ICON_FALLBACK_READS
            ):
                heap_reads += 1
                try:
                    ibuf = session.read(
                        icon_ptr,
                        8,
                        entry_va + _ICON_VEC_OFFSET + 16,
                        icon_ptr,
                        8,
                    )
                    if len(ibuf) >= 8:
                        icon_type, scale = struct.unpack_from('<If', ibuf, 0)
                except PacketAnchorChanged:
                    raise
                except (NativeReadError, KeyError, ValueError, struct.error):
                    icon_type, scale = 0, 0.0

        if not (math.isfinite(scale) and 0.0 <= scale <= 100.0):
            scale = 0.0

        body_class = ICON_TYPE_BODY_CLASS.get(int(icon_type), 'unknown')
        if entry_kind != _ENTRY_KIND_CELESTIAL and not has_sphere and body_class == 'unknown':
            continue

        entries.append(RadarCelestialEntry(
            entry_kind=int(entry_kind),
            icon_type=int(icon_type),
            body_class=body_class,
            scale=float(scale),
            x=float(x),
            y=float(y),
            z=float(z),
            has_sphere=has_sphere,
            radius=float(radius),
            rgba=rgba,
            is_danger_rgba=is_danger,
            style=int(style),
        ))

    return tuple(entries)


def _style_mismatch(sphere: RadarSphere, entry: RadarCelestialEntry) -> int:
    if sphere.kind == 'hazard_body':
        return 0 if entry.style in (1, 2) else 1
    if sphere.kind == 'body':
        return 0 if entry.style == 0 else 1
    return 0


def _match_sphere_group(
    spheres: list[RadarSphere],
    sphere_entries: list[tuple[int, RadarCelestialEntry]],
    used_entries: set[int],
) -> tuple[RadarSphere, ...]:
    if not spheres:
        return ()

    candidates: list[tuple[tuple[int, float, float], int, int]] = []
    for si, sphere in enumerate(spheres):
        for ei, entry in sphere_entries:
            if ei in used_entries:
                continue
            dx = sphere.x - entry.x
            dy = sphere.y - entry.y
            dz = sphere.z - entry.z
            dist = math.sqrt(dx * dx + dy * dy + dz * dz)
            if dist <= SPHERE_MATCH_MAX_DIST:
                score = (_style_mismatch(sphere, entry), dist, abs(sphere.radius - entry.radius))
                candidates.append((score, si, ei))

    candidates.sort(key=lambda item: item[0])
    matched_entry_by_sphere: dict[int, RadarCelestialEntry] = {}
    used_spheres: set[int] = set()
    entry_lookup = dict(sphere_entries)
    for _score, si, ei in candidates:
        if si in used_spheres or ei in used_entries:
            continue
        used_spheres.add(si)
        used_entries.add(ei)
        matched_entry_by_sphere[si] = entry_lookup[ei]

    enriched: list[RadarSphere] = []
    for si, sphere in enumerate(spheres):
        entry = matched_entry_by_sphere.get(si)
        rgba_danger = classify_danger_rgba(sphere.rgba)
        if entry is not None:
            enriched.append(replace(
                sphere,
                body_class=entry.body_class,
                is_danger_rgba=(entry.is_danger_rgba or rgba_danger),
            ))
        else:
            enriched.append(replace(sphere, is_danger_rgba=rgba_danger))
    return tuple(enriched)


def enrich_spheres_with_celestials(
    spheres: list[RadarSphere],
    small_spheres: list[RadarSphere],
    celestial_entries: tuple[RadarCelestialEntry, ...],
) -> tuple[tuple[RadarSphere, ...], tuple[RadarSphere, ...]]:
    """Enrich ``RadarSphere`` tuples from unused ``has_sphere=True`` celestial entries."""
    sphere_entries = [(ei, entry) for ei, entry in enumerate(celestial_entries) if entry.has_sphere]
    used_entries: set[int] = set()
    enriched_spheres = _match_sphere_group(spheres, sphere_entries, used_entries)
    enriched_small = _match_sphere_group(small_spheres, sphere_entries, used_entries)
    return enriched_spheres, enriched_small


def apply_radar_celestials(
    session: Any,
    radar_obj_addr: int,
    robj_owner_slot: int,
    spheres: list[RadarSphere],
    small_spheres: list[RadarSphere],
) -> tuple[tuple[RadarCelestialEntry, ...], tuple[RadarSphere, ...], tuple[RadarSphere, ...]]:
    """Read celestial entries from ``radar_obj + 0x90`` and enrich ``RadarSphere`` lists."""
    entries = read_radar_celestial_entries(session, radar_obj_addr, robj_owner_slot)
    enriched_spheres, enriched_small = enrich_spheres_with_celestials(spheres, small_spheres, entries)
    return entries, enriched_spheres, enriched_small
