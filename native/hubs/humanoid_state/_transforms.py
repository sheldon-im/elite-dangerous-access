"""Self-contained 3D basis validation and Cobra TransformComponent readers for HumanoidStateHub.

Kept inside ``native/hubs/humanoid_state`` so domain hubs preserve zero cross-hub imports.
Pure read-only ReadProcessMemory, fail-closed on malformed or non-orthonormal transforms.
"""
from __future__ import annotations

import math
import struct
from typing import Any

_MAX_WORLD_COORD_ABS = 1e8
_MAX_SPEED_MPS = 50_000.0


def _vec3_finite(v: tuple[float, float, float]) -> bool:
    return all(math.isfinite(x) for x in v)


def _vec3_len(v: tuple[float, float, float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _is_unit_vec(v: tuple[float, float, float], tol: float = 0.08) -> bool:
    if not _vec3_finite(v):
        return False
    return abs(_vec3_len(v) - 1.0) <= tol


def _is_orthonormal_basis(
    right: tuple[float, float, float],
    up: tuple[float, float, float],
    fwd: tuple[float, float, float],
) -> bool:
    if not (_is_unit_vec(right) and _is_unit_vec(up) and _is_unit_vec(fwd)):
        return False
    if abs(_dot3(right, up)) > 0.1 or abs(_dot3(up, fwd)) > 0.1 or abs(_dot3(right, fwd)) > 0.1:
        return False
    return True


def _finite_vec3(v: tuple[float, float, float], *, max_abs: float = _MAX_WORLD_COORD_ABS) -> bool:
    return all(math.isfinite(c) and abs(c) <= max_abs for c in v)


def _is_unit_basis_vec(v: tuple[float, float, float]) -> bool:
    if not _finite_vec3(v, max_abs=2.0):
        return False
    norm = _vec3_len(v)
    return math.isfinite(norm) and 0.85 <= norm <= 1.15


def _parse_xform_payload(
    vt_rva: int,
    raw: bytes,
    *,
    dyn_vt_rva: int,
    static_vt_rva: int,
    static_pos_off: int,
    dyn_vel_off: int,
) -> tuple[
    str,
    tuple[float, float, float] | None,
    tuple[float, float, float],
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
]:
    if vt_rva == static_vt_rva:
        need = static_pos_off + 12
        if len(raw) < need:
            return ('static', None, (0.0, 0.0, 0.0), None, None, None)
        pos = struct.unpack_from('<3f', raw, static_pos_off)
        if not _finite_vec3(pos):
            return ('static', None, (0.0, 0.0, 0.0), None, None, None)
        return ('static', pos, (0.0, 0.0, 0.0), None, None, None)

    if vt_rva == dyn_vt_rva:
        need = max(0x418, dyn_vel_off + 12)
        if len(raw) < need:
            return ('dynamic', None, (0.0, 0.0, 0.0), None, None, None)
        if raw[0x410] != 0:
            mat_off = 0x188
        else:
            r188 = struct.unpack_from('<3f', raw, 0x188)
            r278 = struct.unpack_from('<3f', raw, 0x278)
            p278 = struct.unpack_from('<3f', raw, 0x278 + 0x30)
            n188 = _vec3_len(r188) if _finite_vec3(r188, max_abs=10.0) else 0.0
            n278 = _vec3_len(r278) if _finite_vec3(r278, max_abs=10.0) else 0.0
            if abs(n278 - 1.0) < 0.05 and (abs(n188 - 1.0) >= 0.05 or any(abs(v) > 1e-3 for v in p278)):
                mat_off = 0x278
            else:
                mat_off = 0x188
        right = struct.unpack_from('<3f', raw, mat_off + 0x00)
        up = struct.unpack_from('<3f', raw, mat_off + 0x10)
        fwd = struct.unpack_from('<3f', raw, mat_off + 0x20)
        pos = struct.unpack_from('<3f', raw, mat_off + 0x30)
        vel = struct.unpack_from('<3f', raw, dyn_vel_off)
        if not (_finite_vec3(pos) and _is_unit_basis_vec(right) and _is_unit_basis_vec(up) and _is_unit_basis_vec(fwd)):
            return ('dynamic', None, (0.0, 0.0, 0.0), None, None, None)
        if not _finite_vec3(vel, max_abs=_MAX_SPEED_MPS):
            vel = (0.0, 0.0, 0.0)
        return ('dynamic', pos, vel, right, up, fwd)

    return ('unknown', None, (0.0, 0.0, 0.0), None, None, None)


def _read_xform_component(
    session: Any,
    xf_ptr: int,
    anchor_slot: int,
    *,
    module_base: int,
    dyn_vt_rva: int,
    static_vt_rva: int,
    static_pos_off: int,
    dyn_vel_off: int,
) -> tuple[
    str,
    tuple[float, float, float] | None,
    tuple[float, float, float],
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
    tuple[float, float, float] | None,
]:
    """Read Dynamic or Static TransformComponent and return ``(kind, pos, vel, right, up, fwd)``."""
    head = session.read(xf_ptr, 8, anchor_slot, xf_ptr, 8)
    if len(head) < 8:
        return ('unknown', None, (0.0, 0.0, 0.0), None, None, None)
    vt_rva = struct.unpack_from('<Q', head, 0)[0] - module_base

    if vt_rva == static_vt_rva:
        need = static_pos_off + 12
        sraw = session.read(xf_ptr, need, anchor_slot, xf_ptr, need)
        return _parse_xform_payload(
            vt_rva, sraw,
            dyn_vt_rva=dyn_vt_rva, static_vt_rva=static_vt_rva,
            static_pos_off=static_pos_off, dyn_vel_off=dyn_vel_off,
        )

    if vt_rva == dyn_vt_rva:
        need = max(0x418, dyn_vel_off + 12)
        xraw = session.read(xf_ptr, need, anchor_slot, xf_ptr, need)
        return _parse_xform_payload(
            vt_rva, xraw,
            dyn_vt_rva=dyn_vt_rva, static_vt_rva=static_vt_rva,
            static_pos_off=static_pos_off, dyn_vel_off=dyn_vel_off,
        )

    return ('unknown', None, (0.0, 0.0, 0.0), None, None, None)
