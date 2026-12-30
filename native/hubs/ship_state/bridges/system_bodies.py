"""Pure read-only SensorSystem (+0xB40) live star-system body & planetary ring bridge.

Adapted with credit from ``@oasis1701`` (``my-build`` ``native/surroundings.py``).
Anchors ``SensorSystem`` via ``radar_obj_addr - recipe['radar_obj_to_sensor_offset']``
(vtable-verified against ``sensor_vtable_rva``), reads ``own_xform (+0x3F0)`` for
Supercruise ship pose when not supplied, caches immutable ``descriptions (+0x3A8)``
per ``(system_addr, body_count, desc_ptr)``, and transforms live ``places (+0x388)``
into ship-local ``(right, up, forward)`` (``RUF``) unit vectors and distances.

Rings are identified strictly via ``kind_code == ring_kind_code`` (``3``), parent
body kind in ``(1, 2)``, ``1e5 < inner_m < outer_m < 1e13``, and orthonormal place
axes (``0.98 < norm < 1.02``). Zero cross-hub imports, zero memory writes, zero OCR.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.core.body_profile_resolvers import (
    BodyPhysicsOffsets, SystemRingOffsets,
    resolve_body_physics_offsets, resolve_system_ring_offsets,
)
from native.core.memory import (
    _decode_cobra_ref_string_raw, _decode_utf8_cstr, _is_plausible_user_ptr,
    _read_batch_chunked, _read_chunked,
)
from native.hubs.ship_state.bridges.sensor_recipes import resolve_sensor_recipe_for_build
from native.hubs.ship_state.bridges.sensor_transforms import _discard_packet, _end_packet
from native.hubs.ship_state.views import NearbyBodyView, NearbyRingView

Vec3 = tuple[float, float, float]
_MAX_SYSTEM_BODIES, _MAX_PACKET_CMDS, _MAX_SUPERCRUISE_COORD_ABS = 1024, 1024, 1e16
_BASIS_NORM_MIN, _BASIS_NORM_MAX, _BASIS_ORTHO_MAX = 0.98, 1.02, 0.05
_KIND_STAR, _KIND_PLANET_OR_MOON, _NAME_READ_BYTES = 1, 2, 0x14 + 80
_MIN_RADIUS_M, _MAX_RADIUS_M, _MIN_RING_EDGE_M, _MAX_RING_EDGE_M = 1e3, 2e12, 1e5, 1e13


@dataclass(frozen=True)
class _CachedBodyDesc:
    row_idx: int
    body_id: int
    kind: str
    name: str
    radius_m: float | None


@dataclass(frozen=True)
class _CachedRingDesc:
    row_idx: int
    parent_row_idx: int
    ring_id: int
    parent_body_id: int
    name: str
    inner_m: float
    outer_m: float


@dataclass
class SystemBodiesCache:
    """Per-system immutable description cache keyed by ``(system_addr, body_count, desc_ptr)``."""

    build_id: str | None = None
    module_base: int | None = None
    system_key: tuple[int, int, int] | None = None
    bodies: tuple[_CachedBodyDesc, ...] = field(default=())
    rings: tuple[_CachedRingDesc, ...] = field(default=())

    def invalidate(self) -> None:
        self.system_key, self.bodies, self.rings = None, (), ()


def _dot3(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _finite_vec3(v: Vec3, *, max_abs: float = _MAX_SUPERCRUISE_COORD_ABS) -> bool:
    return all(math.isfinite(c) and abs(c) <= max_abs for c in v)


def _is_orthonormal_axes(right: Vec3, up: Vec3, fwd: Vec3) -> bool:
    for ax in (right, up, fwd):
        if not _finite_vec3(ax, max_abs=2.0):
            return False
        norm = math.sqrt(_dot3(ax, ax))
        if not (_BASIS_NORM_MIN < norm < _BASIS_NORM_MAX):
            return False
    return (
        abs(_dot3(right, up)) <= _BASIS_ORTHO_MAX
        and abs(_dot3(up, fwd)) <= _BASIS_ORTHO_MAX
        and abs(_dot3(right, fwd)) <= _BASIS_ORTHO_MAX
    )


def _to_ruf(world_vec: Vec3, own_axes: tuple[Vec3, Vec3, Vec3]) -> Vec3:
    return (float(_dot3(world_vec, own_axes[0])), float(_dot3(world_vec, own_axes[1])), float(_dot3(world_vec, own_axes[2])))


def _seen_from_ship_ruf(world_pos: Vec3, own_pos: Vec3, own_axes: tuple[Vec3, Vec3, Vec3]) -> tuple[float, Vec3] | None:
    if not _finite_vec3(world_pos):
        return None
    away: Vec3 = (world_pos[0] - own_pos[0], world_pos[1] - own_pos[1], world_pos[2] - own_pos[2])
    dist = math.sqrt(_dot3(away, away))
    if not math.isfinite(dist) or dist < 1e-3:
        return None
    ruf = _to_ruf(away, own_axes)
    dir_ruf: Vec3 = (ruf[0] / dist, ruf[1] / dist, ruf[2] / dist)
    norm = math.sqrt(_dot3(dir_ruf, dir_ruf))
    if not (math.isfinite(norm) and _BASIS_NORM_MIN < norm < _BASIS_NORM_MAX):
        return None
    return float(dist), dir_ruf


def _decode_desc_name(raw: bytes) -> str:
    if len(raw) >= 0x14:
        slen, cap = struct.unpack_from('<QQ', raw, 0)
        if 0 < slen <= 80 and slen <= cap <= 8192 and 0x14 + slen <= len(raw):
            ref_str = _decode_cobra_ref_string_raw(raw, 80)
            if ref_str and '\0' not in ref_str:
                return ref_str
    return _decode_utf8_cstr(raw).strip()


def _read_own_xform_supercruise(
    session: Any, xf_ptr: int, anchor_slot: int, *, module_base: int, dyn_vt_rva: int,
) -> tuple[Vec3, tuple[Vec3, Vec3, Vec3]] | None:
    head = session.read(xf_ptr, 8, anchor_slot, xf_ptr, 8)
    if len(head) < 8 or struct.unpack_from('<Q', head, 0)[0] - module_base != dyn_vt_rva:
        return None
    raw = session.read(xf_ptr, 0x418, anchor_slot, xf_ptr, 0x418)
    if len(raw) < 0x418:
        return None
    if raw[0x410] != 0:
        mat_off = 0x188
    else:
        r188, r278, p278 = struct.unpack_from('<3f', raw, 0x188), struct.unpack_from('<3f', raw, 0x278), struct.unpack_from('<3f', raw, 0x2A8)
        n188 = math.sqrt(_dot3(r188, r188)) if _finite_vec3(r188, max_abs=10.0) else 0.0
        n278 = math.sqrt(_dot3(r278, r278)) if _finite_vec3(r278, max_abs=10.0) else 0.0
        mat_off = 0x278 if (abs(n278 - 1.0) < 0.05 and (abs(n188 - 1.0) >= 0.05 or any(abs(v) > 1e-3 for v in p278))) else 0x188
    right = struct.unpack_from('<3f', raw, mat_off + 0x00)
    up = struct.unpack_from('<3f', raw, mat_off + 0x10)
    fwd = struct.unpack_from('<3f', raw, mat_off + 0x20)
    pos = struct.unpack_from('<3f', raw, mat_off + 0x30)
    if not _finite_vec3(pos) or not _is_orthonormal_axes(right, up, fwd):
        return None
    return (
        (float(pos[0]), float(pos[1]), float(pos[2])),
        ((float(right[0]), float(right[1]), float(right[2])),
         (float(up[0]), float(up[1]), float(up[2])),
         (float(fwd[0]), float(fwd[1]), float(fwd[2]))),
    )


def _learn_system_descriptions(
    session: Any, *, mb: int, off: SystemRingOffsets, bp_off: BodyPhysicsOffsets | None,
    model_ptr: int, body_count: int, desc_ptr: int,
) -> tuple[tuple[_CachedBodyDesc, ...], tuple[_CachedRingDesc, ...]] | None:
    raw = _read_chunked(session, desc_ptr, body_count * off.desc_entry_size, model_ptr + off.descriptions_off, desc_ptr, body_count * off.desc_entry_size)
    if len(raw) < body_count * off.desc_entry_size:
        return None
    parent: dict[int, int] = {}
    links: dict[int, int] = {}
    for k in range(body_count):
        eo = k * off.desc_entry_size
        first, children = struct.unpack_from('<II', raw, eo)
        if children > 0 and first < body_count:
            for c in range(first, min(first + children, body_count)):
                parent[c] = k
        ptr = struct.unpack_from('<Q', raw, eo + off.desc_entry_ptr_off)[0]
        if _is_plausible_user_ptr(ptr):
            links[k] = ptr
    if not links:
        return (), ()

    link_keys = sorted(links.keys())
    desc_span = max(off.desc_read_size, off.ring_read_limit)
    about_blobs = _read_batch_chunked(
        session, [(links[k], off.desc_read_size, desc_ptr + k * off.desc_entry_size + off.desc_entry_ptr_off, links[k], desc_span) for k in link_keys],
    )
    about = {k: b for k, b in zip(link_keys, about_blobs) if len(b) >= off.desc_read_size}
    types = {k: struct.unpack_from('<I', b, off.desc_kind_off)[0] for k, b in about.items()}
    body_rows = [k for k in link_keys if k in about and types[k] in (_KIND_STAR, _KIND_PLANET_OR_MOON)]
    ring_rows = [k for k in link_keys if k in about and types[k] == off.ring_kind_code and types.get(parent.get(k, -1)) in (_KIND_STAR, _KIND_PLANET_OR_MOON)]

    reqs: list[tuple[int, int, int, int, int]] = []
    tags: list[tuple[str, int, str]] = []
    for k in ring_rows:
        dptr, owner = links[k], desc_ptr + k * off.desc_entry_size + off.desc_entry_ptr_off
        reqs.append((dptr + off.ring_inner_off, 8, owner, dptr, off.ring_read_limit))
        tags.append(('ring_inner', k, '<d'))
        reqs.append((dptr + off.ring_outer_off, 8, owner, dptr, off.ring_read_limit))
        tags.append(('ring_outer', k, '<d'))
        nptr = struct.unpack_from('<Q', about[k], off.desc_name_off)[0]
        if _is_plausible_user_ptr(nptr):
            reqs.append((nptr, _NAME_READ_BYTES, dptr + off.desc_name_off, nptr, 0x100))
            tags.append(('name', k, ''))
    for k in body_rows:
        dptr, abuf = links[k], about[k]
        owner = desc_ptr + k * off.desc_entry_size + off.desc_entry_ptr_off
        if bp_off is not None:
            vt_rva = struct.unpack_from('<Q', abuf, 0)[0] - mb
            if vt_rva == bp_off.planet_body_vt_rva:
                reqs.append((dptr + bp_off.planet_radius_off, 8, owner, dptr, max(off.ring_read_limit, bp_off.planet_radius_off + 8)))
                tags.append(('radius', k, '<d'))
            elif vt_rva == bp_off.star_body_vt_rva:
                reqs.append((dptr + bp_off.star_radius_off, 4, owner, dptr, max(off.ring_read_limit, bp_off.star_radius_off + 4)))
                tags.append(('radius', k, '<f'))
        nptr = struct.unpack_from('<Q', abuf, off.desc_name_off)[0]
        if _is_plausible_user_ptr(nptr):
            reqs.append((nptr, _NAME_READ_BYTES, dptr + off.desc_name_off, nptr, 0x100))
            tags.append(('name', k, ''))

    blobs = _read_batch_chunked(session, reqs) if reqs else []
    names: dict[int, str] = {}
    radii: dict[int, float] = {}
    inners: dict[int, float] = {}
    outers: dict[int, float] = {}
    for (tag, k, fmt), blob in zip(tags, blobs):
        if tag == 'name':
            names[k] = _decode_desc_name(blob)
        elif tag == 'radius' and len(blob) >= struct.calcsize(fmt):
            val = float(struct.unpack_from(fmt, blob, 0)[0])
            if math.isfinite(val) and _MIN_RADIUS_M < val < _MAX_RADIUS_M:
                radii[k] = val
        elif tag == 'ring_inner' and len(blob) >= 8:
            inners[k] = float(struct.unpack_from('<d', blob, 0)[0])
        elif tag == 'ring_outer' and len(blob) >= 8:
            outers[k] = float(struct.unpack_from('<d', blob, 0)[0])

    bodies_out = [
        _CachedBodyDesc(
            k, int(struct.unpack_from('<Q', about[k], off.desc_body_id_off)[0]),
            'star' if types[k] == _KIND_STAR else ('moon' if types.get(parent.get(k, -1)) == _KIND_PLANET_OR_MOON else 'planet'),
            names.get(k, ''), radii.get(k),
        )
        for k in body_rows
    ]
    rings_out: list[_CachedRingDesc] = []
    for k in ring_rows:
        inner_m, outer_m = inners.get(k), outers.get(k)
        if inner_m is None or outer_m is None or not (math.isfinite(inner_m) and math.isfinite(outer_m)):
            continue
        if not (_MIN_RING_EDGE_M < inner_m < outer_m < _MAX_RING_EDGE_M):
            continue
        p_idx = parent[k]
        rings_out.append(_CachedRingDesc(
            k, p_idx, int(struct.unpack_from('<Q', about[k], off.desc_body_id_off)[0]),
            int(struct.unpack_from('<Q', about[p_idx], off.desc_body_id_off)[0]),
            names.get(k, ''), inner_m, outer_m,
        ))
    return tuple(bodies_out), tuple(rings_out)


def read_system_bodies_checked(
    session: Any, *, radar_obj_addr: int, build_id: str | None,
    cache: SystemBodiesCache | None = None,
    own_pos: Vec3 | None = None, own_axes: tuple[Vec3, Vec3, Vec3] | None = None,
) -> tuple[tuple[NearbyBodyView, ...], tuple[NearbyRingView, ...], bool]:
    """Read live bodies & rings from ``SensorSystem + 0xB40`` returning ``(bodies, rings, ok)``."""
    off = resolve_system_ring_offsets(build_id)
    recipe = resolve_sensor_recipe_for_build(build_id) if off is not None else None
    if off is None or not recipe or session is None or not _is_plausible_user_ptr(radar_obj_addr):
        return (), (), False
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
        return (), (), False
    if getattr(session, 'packet_id', None) is not None or not getattr(session, 'supports_fast_packet', False):
        return (), (), False
    mb = getattr(session, 'module_base', None)
    ss_base = radar_obj_addr - recipe['radar_obj_to_sensor_offset']
    if not isinstance(mb, int) or mb <= 0 or not _is_plausible_user_ptr(ss_base):
        return (), (), False

    bp_off = resolve_body_physics_offsets(build_id)
    if cache is not None and (cache.build_id != build_id or cache.module_base != mb):
        cache.invalidate()
        cache.build_id, cache.module_base = build_id, mb

    have_pose = own_pos is not None and own_axes is not None and _finite_vec3(own_pos) and _is_orthonormal_axes(*own_axes)
    packet_open = False
    try:
        session.begin(_MAX_PACKET_CMDS, 1500, fast=True)
        packet_open = True
        req_fields = ((off.model_ptr_off, 8),) if have_pose else ((off.own_xform_off, 8), (off.model_ptr_off, 8))
        ss_fields = session.object_fields(ss_base, off.sensor_vtable_rva, req_fields)
        if not have_pose:
            own_xf_ptr = struct.unpack('<Q', ss_fields[(off.own_xform_off, 8)])[0]
            pose = _read_own_xform_supercruise(
                session, own_xf_ptr, ss_base + off.own_xform_off, module_base=mb, dyn_vt_rva=recipe['xform_dynamic_vtable_rva'],
            ) if _is_plausible_user_ptr(own_xf_ptr) else None
            if pose is None:
                return (), (), False
            own_pos, own_axes = pose

        model_ptr = struct.unpack('<Q', ss_fields[(off.model_ptr_off, 8)])[0]
        if not _is_plausible_user_ptr(model_ptr):
            ok = _end_packet(session)
            packet_open = False
            return (), (), bool(ok)

        hdr_start, hdr_end = off.model_system_addr_off, off.descriptions_off + 8
        head = session.read(model_ptr + hdr_start, hdr_end - hdr_start, ss_base + off.model_ptr_off, model_ptr, hdr_end)
        if len(head) < hdr_end - hdr_start:
            return (), (), False
        sys_addr = struct.unpack_from('<Q', head, 0)[0]
        body_count = struct.unpack_from('<Q', head, off.model_body_count_off - hdr_start)[0]
        places_ptr = struct.unpack_from('<Q', head, off.places_off - hdr_start)[0]
        desc_count = struct.unpack_from('<Q', head, off.descriptions_count_off - hdr_start)[0]
        desc_ptr = struct.unpack_from('<Q', head, off.descriptions_off - hdr_start)[0]
        if not (0 < body_count == desc_count <= _MAX_SYSTEM_BODIES and _is_plausible_user_ptr(places_ptr) and _is_plausible_user_ptr(desc_ptr)):
            return (), (), False

        sys_key = (int(sys_addr), int(body_count), int(desc_ptr))
        if cache is not None and cache.system_key == sys_key:
            cached_bodies, cached_rings, learned = cache.bodies, cache.rings, False
        else:
            descs = _learn_system_descriptions(
                session, mb=mb, off=off, bp_off=bp_off, model_ptr=model_ptr, body_count=int(body_count), desc_ptr=desc_ptr,
            )
            if descs is None:
                return (), (), False
            cached_bodies, cached_rings = descs
            learned = True

        places_span = int(body_count) * off.places_stride
        ring_span_lo = min(off.place_axes_off, off.place_pos_off)
        ring_span_hi = max(off.place_axes_off + off.place_axes_size, off.place_pos_off + 24)
        place_reqs = [
            (places_ptr + b.row_idx * off.places_stride + off.place_pos_off, 24, model_ptr + off.places_off, places_ptr, places_span)
            for b in cached_bodies
        ] + [
            (places_ptr + r.row_idx * off.places_stride + ring_span_lo, ring_span_hi - ring_span_lo, model_ptr + off.places_off, places_ptr, places_span)
            for r in cached_rings
        ]
        place_blobs = _read_batch_chunked(session, place_reqs) if place_reqs else []
        if not _end_packet(session):
            packet_open = False
            return (), (), False
        packet_open = False
    except (PacketAnchorChanged, NativeReadError, OSError, RuntimeError, ValueError, KeyError, struct.error):
        return (), (), False
    finally:
        if packet_open:
            _discard_packet(session)

    if cache is not None and learned:
        cache.system_key, cache.bodies, cache.rings = sys_key, cached_bodies, cached_rings

    assert own_pos is not None and own_axes is not None
    n_b = len(cached_bodies)
    body_pos_by_row: dict[int, Vec3] = {}
    bodies_out: list[NearbyBodyView] = []
    for b, raw in zip(cached_bodies, place_blobs[:n_b]):
        if len(raw) < 24:
            continue
        pos_w: Vec3 = struct.unpack_from('<3d', raw, 0)
        body_pos_by_row[b.row_idx] = pos_w
        seen = _seen_from_ship_ruf(pos_w, own_pos, own_axes)
        if seen is not None:
            bodies_out.append(NearbyBodyView(b.body_id, b.name, b.kind, b.radius_m, seen[0], seen[1]))

    rings_out: list[NearbyRingView] = []
    for r, raw in zip(cached_rings, place_blobs[n_b:]):
        if len(raw) < ring_span_hi - ring_span_lo:
            continue
        axis_w: Vec3 = struct.unpack_from('<3d', raw, off.place_axes_off - ring_span_lo)
        normal_w: Vec3 = struct.unpack_from('<3d', raw, off.place_normal_off - ring_span_lo)
        pos_w = struct.unpack_from('<3d', raw, off.place_pos_off - ring_span_lo)
        if not (_finite_vec3(axis_w, max_abs=2.0) and _finite_vec3(normal_w, max_abs=2.0)):
            continue
        axis_ruf, normal_ruf = _to_ruf(axis_w, own_axes), _to_ruf(normal_w, own_axes)
        ax_n, nm_n = math.sqrt(_dot3(axis_ruf, axis_ruf)), math.sqrt(_dot3(normal_ruf, normal_ruf))
        if not (_BASIS_NORM_MIN < ax_n < _BASIS_NORM_MAX and _BASIS_NORM_MIN < nm_n < _BASIS_NORM_MAX):
            continue
        if abs(_dot3(axis_ruf, normal_ruf)) > _BASIS_ORTHO_MAX:
            continue
        if pos_w == (0.0, 0.0, 0.0) and r.parent_row_idx in body_pos_by_row:
            pos_w = body_pos_by_row[r.parent_row_idx]
        seen = _seen_from_ship_ruf(pos_w, own_pos, own_axes)
        if seen is not None:
            rings_out.append(NearbyRingView(r.ring_id, r.parent_body_id, r.name, r.inner_m, r.outer_m, normal_ruf, axis_ruf, seen[0], seen[1]))

    bodies_out.sort(key=lambda item: (item.distance_m, item.body_id))
    rings_out.sort(key=lambda item: (item.center_distance_m, item.inner_m, item.ring_id))
    return tuple(bodies_out), tuple(rings_out), True


def read_system_bodies(
    session: Any, *, radar_obj_addr: int, build_id: str | None,
    cache: SystemBodiesCache | None = None,
    own_pos: Vec3 | None = None, own_axes: tuple[Vec3, Vec3, Vec3] | None = None,
) -> tuple[tuple[NearbyBodyView, ...], tuple[NearbyRingView, ...]]:
    """Read live bodies & rings from ``SensorSystem + 0xB40`` (fail-closed ``((), ())``)."""
    bodies, rings, _ok = read_system_bodies_checked(
        session, radar_obj_addr=radar_obj_addr, build_id=build_id, cache=cache, own_pos=own_pos, own_axes=own_axes,
    )
    return bodies, rings
