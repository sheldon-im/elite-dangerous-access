"""1-hop CruiseModeComponent + SpaceLocationComponent near-body physics reader.

Adapted with credit from ``@oasis1701`` (``my-build`` ``native/ship_state/body_reader.py``).
Normalizes ``SpaceLocationComponent`` body-center direction vectors strictly to
ship-local ``(right, up, forward)`` (``RUF``) matching ``RadarSphere`` and
``CollisionSpatialSnapshot`` conventions (whereas ``my-build`` ``planet_guide.py``
used ``(right, forward, up)``).

Pure read-only RPM, zero OCR, fail-closed (returns ``None``) on legacy/unknown builds,
and fail-closed (``same_place=False``, ``direction_ruf=None``) on unverified or
non-orthonormal ``SpaceLocationComponent`` frames.
"""
from __future__ import annotations

import math
import struct
import time
from typing import Any, Callable

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.core.body_profile_resolvers import BodyPhysicsOffsets, resolve_body_physics_offsets
from native.core.memory import (
    _is_plausible_user_ptr,
    _read_cobra_ref_string,
    _rethrow_if_packet_dead,
)
from .constants import _clean_float
from .views import ShipBodyPhysicsView

Vec3 = tuple[float, float, float]

_BASIS_NORM_MIN = 0.98
_BASIS_NORM_MAX = 1.02
_BASIS_ORTHO_MAX = 0.05


def _dot3(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _is_valid_basis_axes(ax_r: Vec3, ax_u: Vec3, ax_f: Vec3) -> bool:
    for ax in (ax_r, ax_u, ax_f):
        if not all(math.isfinite(c) for c in ax):
            return False
        norm = math.sqrt(_dot3(ax, ax))
        if not (_BASIS_NORM_MIN < norm < _BASIS_NORM_MAX):
            return False
    if (
        abs(_dot3(ax_r, ax_u)) > _BASIS_ORTHO_MAX
        or abs(_dot3(ax_u, ax_f)) > _BASIS_ORTHO_MAX
        or abs(_dot3(ax_r, ax_f)) > _BASIS_ORTHO_MAX
    ):
        return False
    return True


def _direction_to_centre_ruf(place: bytes, axes_off: int) -> Vec3 | None:
    """Return unit ``(right, up, forward)`` (``RUF``) vector from ship to body center.

    ``SpaceLocationComponent + axes_off`` stores ``<15d``: ship right ``[0:3]``,
    up ``[4:7]``, forward ``[8:11]``, and ship position relative to body center
    ``[12:15]`` in meters. Fails closed (``None``) unless basis axes are finite,
    orthonormal (``0.98 < norm < 1.02``), distance ``>= 1.0`` m, and final
    projected direction has unit norm ``0.98 < norm < 1.02``.
    """
    if axes_off < 0 or axes_off + 120 > len(place):
        return None
    v = struct.unpack_from('<15d', place, axes_off)
    ax_r: Vec3 = (v[0], v[1], v[2])
    ax_u: Vec3 = (v[4], v[5], v[6])
    ax_f: Vec3 = (v[8], v[9], v[10])
    here: Vec3 = (v[12], v[13], v[14])
    if not all(math.isfinite(c) for c in here):
        return None
    if not _is_valid_basis_axes(ax_r, ax_u, ax_f):
        return None
    far = math.sqrt(_dot3(here, here))
    if not math.isfinite(far) or far < 1.0:
        return None
    right = -_dot3(ax_r, here) / far
    up = -_dot3(ax_u, here) / far
    forward = -_dot3(ax_f, here) / far
    size = math.sqrt(right * right + up * up + forward * forward)
    if not (math.isfinite(size) and _BASIS_NORM_MIN < size < _BASIS_NORM_MAX):
        return None
    return (float(right), float(up), float(forward))


def read_body_physics(
    session: Any,
    *,
    build_id: str | None,
    mb: int,
    read_verified: Callable[[str, int], tuple[int, bytes] | None],
    now_mono: float | None = None,
) -> ShipBodyPhysicsView | None:
    """Read near-body physics in Supercruise via ``CruiseModeComponent`` & ``SpaceLocationComponent``.

    Returns ``None`` on legacy or unknown builds (fail closed), an empty
    ``ShipBodyPhysicsView`` when no celestial body is near (e.g. normal space),
    or a populated view with verified radius and ``RUF`` center direction.
    """
    off: BodyPhysicsOffsets | None = resolve_body_physics_offsets(build_id)
    if off is None:
        return None
    now = time.monotonic() if now_mono is None else float(now_mono)
    nothing = ShipBodyPhysicsView(captured_mono=now)

    cruise = read_verified('CruiseModeComponent', off.cruise_read_size)
    if cruise is None:
        return nothing
    at, buf = cruise
    if len(buf) < off.cruise_body_distance_off + 8:
        return nothing

    body, name_at = struct.unpack_from('<QQ', buf, off.cruise_body_off)
    distance = _clean_float(
        struct.unpack_from('<d', buf, off.cruise_body_distance_off)[0],
        min_v=1.0,
        max_v=1e17,
    )
    if not _is_plausible_user_ptr(body) or distance is None:
        return nothing

    head_sz = max(8, off.body_id_off + 8)
    body_span = max(0x800, off.planet_radius_off + 8, off.star_radius_off + 4, head_sz)
    try:
        head = session.read(body, head_sz, at + off.cruise_body_off, body, body_span)
        if len(head) < head_sz:
            return nothing
        kind = struct.unpack_from('<Q', head, 0)[0]
        number = struct.unpack_from('<Q', head, off.body_id_off)[0]
        name = (
            _read_cobra_ref_string(session, at + off.cruise_body_name_off, name_at, max_len=80)
            if _is_plausible_user_ptr(name_at)
            else ''
        )
        star = kind == mb + off.star_body_vt_rva
        planet = kind == mb + off.planet_body_vt_rva
        if not star and not planet:
            return ShipBodyPhysicsView(
                captured_mono=now,
                name=name,
                distance_m=distance,
            )
        rad_off = off.star_radius_off if star else off.planet_radius_off
        rad_sz = 4 if star else 8
        raw = session.read(body + rad_off, rad_sz, at + off.cruise_body_off, body, body_span)
        if len(raw) < rad_sz:
            return nothing
    except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
        return nothing

    radius = _clean_float(
        struct.unpack('<f' if star else '<d', raw[:rad_sz])[0],
        min_v=1e3 if star else 1e4,
        max_v=2e12 if star else 1e9,
    )

    place = read_verified('SpaceLocationComponent', off.place_read_size)
    same_id = False
    direction_ruf: Vec3 | None = None
    if place is not None and len(place[1]) >= off.place_read_size:
        place_body_id = struct.unpack_from('<Q', place[1], off.place_body_id_off)[0]
        same_id = bool(
            (star or (number >> off.body_id_shift) != 0)
            and place_body_id == number
        )
        if same_id:
            direction_ruf = _direction_to_centre_ruf(place[1], off.place_axes_off)

    same_place = bool(same_id and direction_ruf is not None)
    return ShipBodyPhysicsView(
        captured_mono=now,
        name=name,
        distance_m=distance,
        radius_m=radius,
        is_planet=not star,
        is_star=star,
        same_place=same_place,
        direction_ruf=direction_ruf,
        body_id=(int(number) if number > 0 else None),
    )
