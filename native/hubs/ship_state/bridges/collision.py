"""Pure read-only ReadProcessMemory bridge for ship 3D transform and CollisionWarning telemetry.

Uses the live-verified ``CollisionWarning`` component (vtable ``0x5337868`` on build
``ed5a8f8c...``, ``sizeof == 0x5a0``):
- ``+0x60`` (int32): ``impact_state`` (``0`` = clear, ``1`` = forward obstruction
  ``Warning_Obstruction``, ``2`` = imminent impact ``Warning_CloseObstruction``)
- ``+0x64`` (int32): ``proximity_state`` (``0`` = clear, ``1`` = close proximity
  ``Warning_CloseProximity``, ``2`` = danger proximity ``Warning_DangerProximity``)
- ``+0x200`` (float32[4]): ``impact_point_world`` (3D world hit point from sweep)
- ``+0x210`` (float32): ``obstruction_duration_s``
- ``+0x3c0`` (float32[4]): ``sweep_start`` (ship world position at sweep start)
- ``+0x3d0`` (float32[4]): ``sweep_end`` (projected forward trajectory endpoint)
- ``+0x3f8`` (uint32): ``sweep_hit_count``
- ``+0x4c0`` (float32[4]): ``hit0_point_world``
- ``+0x4d0`` (float32[4]): ``hit0_normal_world`` (unit 3D surface normal pointing away from obstacle)
- ``+0x540`` (float32): ``hit0_distance_m`` (distance along forward sweep in meters)
- ``+0x578`` (uint64): ``outer_proximity_body`` (``0`` on inactive pool slots)
  -> ``+0x28`` (uint64): ``physics_xform``
  -> ``+0x90`` (float32[16]): orthonormal 4x4 world matrix:
     - ``+0x90``: ship Right axis ``(rx, ry, rz)``
     - ``+0xa0``: ship Up axis ``(ux, uy, uz)``
     - ``+0xb0``: ship Forward axis ``(fx, fy, fz)``
     - ``+0xc0``: ship World Position ``(px, py, pz)``

Zero writes, zero injection, zero OCR; fail-closed on unknown builds, inactive pool
slots, non-orthonormal matrices, or stale hit points when ``impact_state == 0``.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import number
from native.core.memory import _packet_invalidated, _read_chunked
from native.collector.packet_session import PacketAnchorChanged
from collections.abc import Mapping
from native.core.profile_resolvers import resolve_collision_warning_pool, resolve_singleton_vtables, snapshot_baseline
from native.core.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD

CW_IMPACT_STATE_OFFSET = 0x60
CW_PROX_STATE_OFFSET = 0x64
CW_IMPACT_PT_OFFSET = 0x200
CW_OBSTRUCTION_DUR_OFFSET = 0x210
CW_SWEEP_START_OFFSET = 0x3C0
CW_SWEEP_END_OFFSET = 0x3D0
CW_SWEEP_HIT_COUNT_OFFSET = 0x3F8
CW_HIT0_PT_OFFSET = 0x4C0
CW_HIT0_NORMAL_OFFSET = 0x4D0
CW_HIT0_DIST_OFFSET = 0x540
CW_OUTER_BODY_PTR_OFFSET = 0x578

BODY_XFORM_PTR_OFFSET = 0x28
XFORM_MATRIX_OFFSET = 0x90

CW_FIELDS: tuple[tuple[int, int], ...] = (
    (CW_IMPACT_STATE_OFFSET, 8),
    (CW_IMPACT_PT_OFFSET, 20),
    (CW_SWEEP_START_OFFSET, 32),
    (CW_SWEEP_HIT_COUNT_OFFSET, 4),
    (CW_HIT0_PT_OFFSET, 32),
    (CW_HIT0_DIST_OFFSET, 4),
    (CW_OUTER_BODY_PTR_OFFSET, 8),
)

# Verified 1-hop Cobra `.data` pool descriptors (pool_rva, slab_offset, instance_offset)
# keyed by exact EliteDangerous64.exe SHA-256. Eliminates the ~2s cold vtable heap scan.
KNOWN_COLLISION_WARNING_POOLS_BY_BUILD: dict[str, tuple[int, int, int]] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': (0x5FA6FD0, 0x30, 0x80),
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': (0x606D260, 0x30, 0x80),
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': (0x606D260, 0x30, 0x80),
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': (0x606D270, 0x30, 0x80),
}
_COLLISION_BASELINE = snapshot_baseline(KNOWN_COLLISION_WARNING_POOLS_BY_BUILD)

_USER_ADDR_MIN = 0x10000
_USER_ADDR_MAX = 1 << 47
_MAX_VALID_IMPACT_DIST_M = 2000.0
_ESCAPE_AXIS_THRESHOLD = 0.28


def _is_plausible_user_ptr(addr: int) -> bool:
    return type(addr) is int and _USER_ADDR_MIN <= addr < _USER_ADDR_MAX and (addr & 7) == 0


def _vec3_finite(v: tuple[float, float, float]) -> bool:
    return all(math.isfinite(x) for x in v)


def _vec3_len(v: tuple[float, float, float]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _is_unit_vec(v: tuple[float, float, float], tol: float = 0.08) -> bool:
    if not _vec3_finite(v):
        return False
    length = _vec3_len(v)
    return abs(length - 1.0) <= tol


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


def classify_escape_direction(
    normal_local_ruf: tuple[float, float, float] | None,
    impact_local_ruf: tuple[float, float, float] | None = None,
) -> str | None:
    """Classify the safest ship-local evasion direction from wall normal & obstacle offset.

    ``normal_local_ruf`` is the obstacle's unit surface normal projected onto
    ``(ship_right, ship_up, ship_forward)``, pointing OUT of the obstacle surface
    toward open space.
    """
    if normal_local_ruf is not None and _vec3_finite(normal_local_ruf):
        nr, nu, nf = normal_local_ruf
        nlen = _vec3_len((nr, nu, nf))
        if nlen > 0.25:
            nr /= nlen
            nu /= nlen
            nf /= nlen
            horiz = 'right' if nr >= _ESCAPE_AXIS_THRESHOLD else ('left' if nr <= -_ESCAPE_AXIS_THRESHOLD else None)
            vert = 'up' if nu >= _ESCAPE_AXIS_THRESHOLD else ('down' if nu <= -_ESCAPE_AXIS_THRESHOLD else None)
            if vert and horiz:
                return f'{vert}_{horiz}'
            if vert:
                return vert
            if horiz:
                return horiz
            if nf <= -0.5:
                return 'reverse'

    if impact_local_ruf is not None and _vec3_finite(impact_local_ruf):
        ir, iu, ifwd = impact_local_ruf
        ilen = _vec3_len((ir, iu, ifwd))
        if ilen > 0.5:
            # Steer away from lateral/vertical obstacle offset.
            er = -ir / ilen
            eu = -iu / ilen
            horiz = 'right' if er >= _ESCAPE_AXIS_THRESHOLD else ('left' if er <= -_ESCAPE_AXIS_THRESHOLD else None)
            vert = 'up' if eu >= _ESCAPE_AXIS_THRESHOLD else ('down' if eu <= -_ESCAPE_AXIS_THRESHOLD else None)
            if vert and horiz:
                return f'{vert}_{horiz}'
            if vert:
                return vert
            if horiz:
                return horiz
            if ifwd > 0.0:
                return 'reverse'
    return None


@dataclass(frozen=True)
class CollisionSpatialSnapshot:
    """Immutable pure-RPM snapshot of live ship 3D transform and CollisionWarning state."""

    ship_position: tuple[float, float, float]
    ship_right: tuple[float, float, float]
    ship_up: tuple[float, float, float]
    ship_forward: tuple[float, float, float]
    impact_state: int
    proximity_state: int
    obstruction_duration_s: float = 0.0
    sweep_length_m: float = 0.0
    sweep_hit_count: int = 0
    impact_point_world: tuple[float, float, float] | None = None
    impact_normal_world: tuple[float, float, float] | None = None
    impact_distance_m: float | None = None
    impact_local_ruf: tuple[float, float, float] | None = None
    escape_local_ruf: tuple[float, float, float] | None = None
    escape_direction_code: str | None = None
    cw_addr: int = 0

    def to_record(self) -> dict[str, Any]:
        return {
            'ship_position': [round(x, 2) for x in self.ship_position],
            'ship_forward': [round(x, 4) for x in self.ship_forward],
            'ship_up': [round(x, 4) for x in self.ship_up],
            'impact_state': self.impact_state,
            'proximity_state': self.proximity_state,
            'obstruction_duration_s': round(self.obstruction_duration_s, 3),
            'sweep_length_m': round(self.sweep_length_m, 2),
            'sweep_hit_count': self.sweep_hit_count,
            'impact_distance_m': round(self.impact_distance_m, 1) if self.impact_distance_m is not None else None,
            'escape_direction_code': self.escape_direction_code,
            'impact_local_ruf': [round(x, 1) for x in self.impact_local_ruf] if self.impact_local_ruf is not None else None,
            'escape_local_ruf': [round(x, 3) for x in self.escape_local_ruf] if self.escape_local_ruf is not None else None,
            'cw_addr': hex(self.cw_addr) if self.cw_addr else '0x0',
        }


@dataclass
class CollisionBridgeCache:
    """Per-process cache for the active player CollisionWarning address and scan cooldown."""

    module_base: int | None = None
    cw_vtable_rva: int | None = None
    cw_addr: int | None = None
    cw_entity: int | None = None
    last_scan_mono: float = -1e9
    scan_cooldown_s: float = 3.0
    pid: int | None = None
    creation: str | None = None
    build_id: str | None = None

    def invalidate(self) -> None:
        self.cw_addr = None
        self.cw_entity = None


def _session_identity_matches(session: Any, game: dict[str, Any]) -> tuple[bool, str | None, int | None, str | None]:
    if session is None or not isinstance(game, dict):
        return False, None, None, None
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
        return False, None, None, None
    if getattr(session, 'packet_id', None) is not None:
        return False, None, None, None
    pid_raw = game.get('pid')
    try:
        pid = number(pid_raw) if pid_raw is not None else None
    except ValueError:
        return False, None, None, None
    creation_raw = game.get('creation')
    if creation_raw is None:
        creation_raw = game.get('creation_filetime')
    creation = str(creation_raw) if creation_raw is not None else None

    s_game = getattr(session, 'game', None)
    if s_game is not None:
        if not isinstance(s_game, dict):
            return False, None, None, None
        s_pid_raw = s_game.get('pid')
        try:
            s_pid = number(s_pid_raw) if s_pid_raw is not None else None
        except ValueError:
            return False, None, None, None
        s_creation_raw = s_game.get('creation')
        if s_creation_raw is None:
            s_creation_raw = s_game.get('creation_filetime')
        s_creation = str(s_creation_raw) if s_creation_raw is not None else None
        if pid is None or creation is None or s_pid != pid or s_creation != creation:
            return False, None, None, None

    s_build = getattr(session, 'build_id', None)
    g_build = game.get('build_id')
    if g_build is not None and s_build is not None and g_build != s_build:
        return False, None, None, None
    build_id = s_build if isinstance(s_build, str) and s_build else (g_build if isinstance(g_build, str) and g_build else None)
    if not build_id:
        return False, None, None, None
    return True, build_id, pid, creation


def _end_packet(session: Any) -> bool:
    end_fn = getattr(session, 'end_retry', None)
    if not callable(end_fn):
        end_fn = getattr(session, 'end', None)
    if not callable(end_fn):
        return False
    res = end_fn()
    if isinstance(res, dict) and res.get('validated') is not True:
        return False
    return True


def _discard_packet(session: Any) -> None:
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
        return
    if hasattr(session, 'packet_id') and getattr(session, 'packet_id', None) is None:
        return
    discard = getattr(session, 'discard', None)
    if callable(discard):
        try:
            discard()
        except Exception:
            pass


def _parse_cw_snapshot(
    cw_addr: int,
    fields: dict[tuple[int, int], bytes],
    b_mat: bytes,
    *,
    preferred_entity: int | None = None,
) -> CollisionSpatialSnapshot | None:
    if preferred_entity:
        ent_raw = fields.get((_CW_ENTITY_OFFSET, 8))
        if ent_raw is None or len(ent_raw) < 8 or struct.unpack('<Q', ent_raw[:8])[0] != preferred_entity:
            return None
    impact_state, prox_state = struct.unpack('<ii', fields[(CW_IMPACT_STATE_OFFSET, 8)])
    if impact_state not in (0, 1, 2) or prox_state not in (0, 1, 2):
        return None
    if len(b_mat) != 64:
        return None
    r_ax = struct.unpack_from('<3f', b_mat, 0)
    u_ax = struct.unpack_from('<3f', b_mat, 16)
    f_ax = struct.unpack_from('<3f', b_mat, 32)
    spos = struct.unpack_from('<3f', b_mat, 48)
    if not _vec3_finite(spos) or not _is_orthonormal_basis(r_ax, u_ax, f_ax):
        return None

    imp_pt_raw = struct.unpack_from('<3f', fields[(CW_IMPACT_PT_OFFSET, 20)], 0)
    obs_dur_raw = struct.unpack_from('<f', fields[(CW_IMPACT_PT_OFFSET, 20)], 16)[0]
    obs_dur = float(obs_dur_raw) if math.isfinite(obs_dur_raw) and obs_dur_raw >= 0.0 else 0.0

    sw_raw = fields[(CW_SWEEP_START_OFFSET, 32)]
    sw_start = struct.unpack_from('<3f', sw_raw, 0)
    sw_end = struct.unpack_from('<3f', sw_raw, 16)
    sw_len = 0.0
    if _vec3_finite(sw_start) and _vec3_finite(sw_end):
        sw_len = _vec3_len((sw_end[0] - sw_start[0], sw_end[1] - sw_start[1], sw_end[2] - sw_start[2]))
    sw_hit_count = struct.unpack('<I', fields[(CW_SWEEP_HIT_COUNT_OFFSET, 4)])[0]

    hit_raw = fields[(CW_HIT0_PT_OFFSET, 32)]
    hit0_pt = struct.unpack_from('<3f', hit_raw, 0)
    hit0_nrm = struct.unpack_from('<3f', hit_raw, 16)
    hit0_dist_raw = struct.unpack('<f', fields[(CW_HIT0_DIST_OFFSET, 4)])[0]

    impact_pt: tuple[float, float, float] | None = None
    impact_nrm: tuple[float, float, float] | None = None
    impact_dist: float | None = None
    impact_local: tuple[float, float, float] | None = None
    escape_local: tuple[float, float, float] | None = None
    escape_code: str | None = None

    # Strictly gate obstacle point/normal/distance on active impact_state > 0 so stale
    # hits from previous locations are never surfaced during clear flight.
    if impact_state > 0:
        cand_pt = imp_pt_raw if _vec3_finite(imp_pt_raw) else (hit0_pt if _vec3_finite(hit0_pt) else None)
        if cand_pt is not None:
            dx = cand_pt[0] - spos[0]
            dy = cand_pt[1] - spos[1]
            dz = cand_pt[2] - spos[2]
            dist_world = _vec3_len((dx, dy, dz))
            if 0.05 <= dist_world <= _MAX_VALID_IMPACT_DIST_M:
                impact_pt = cand_pt
                impact_local = (_dot3((dx, dy, dz), r_ax), _dot3((dx, dy, dz), u_ax), _dot3((dx, dy, dz), f_ax))
                hit0_dist_consistent = (
                    not math.isfinite(hit0_dist_raw)
                    or abs(hit0_dist_raw - dist_world) <= max(25.0, 0.5 * dist_world)
                )
                hit0_fresh = (
                    sw_hit_count > 0
                    and _vec3_finite(hit0_pt)
                    and _vec3_len((
                        hit0_pt[0] - impact_pt[0],
                        hit0_pt[1] - impact_pt[1],
                        hit0_pt[2] - impact_pt[2],
                    )) <= max(15.0, 0.35 * dist_world)
                    and hit0_dist_consistent
                )
                # Prefer sweep hit distance only when hit0 is fresh and within sane bounds.
                if (
                    hit0_fresh
                    and math.isfinite(hit0_dist_raw)
                    and 0.05 <= hit0_dist_raw <= _MAX_VALID_IMPACT_DIST_M
                ):
                    impact_dist = float(hit0_dist_raw)
                else:
                    impact_dist = float(dist_world)

                if hit0_fresh and _is_unit_vec(hit0_nrm, tol=0.15):
                    impact_nrm = hit0_nrm
                    escape_local = (
                        _dot3(hit0_nrm, r_ax),
                        _dot3(hit0_nrm, u_ax),
                        _dot3(hit0_nrm, f_ax),
                    )
                escape_code = classify_escape_direction(escape_local, impact_local)

    return CollisionSpatialSnapshot(
        ship_position=spos,
        ship_right=r_ax,
        ship_up=u_ax,
        ship_forward=f_ax,
        impact_state=impact_state,
        proximity_state=prox_state,
        obstruction_duration_s=obs_dur,
        sweep_length_m=sw_len,
        sweep_hit_count=int(sw_hit_count),
        impact_point_world=impact_pt,
        impact_normal_world=impact_nrm,
        impact_distance_m=impact_dist,
        impact_local_ruf=impact_local,
        escape_local_ruf=escape_local,
        escape_direction_code=escape_code,
        cw_addr=cw_addr,
    )


def _read_single_cw_bundle(
    session,
    cw_addr: int,
    cw_vt: int,
    *,
    preferred_entity: int | None = None,
) -> CollisionSpatialSnapshot | None:
    """Read CollisionWarning + outer_proximity_body -> p_xform -> 64B matrix in 1 bundle IPC."""
    req_fields = (*CW_FIELDS, (_CW_ENTITY_OFFSET, 8)) if preferred_entity else CW_FIELDS
    outer_byte_off = sum(sz for _off, sz in CW_FIELDS[:-1])
    matrix_op = 'read_single' if getattr(session, 'supports_read_single', False) is True else 'read'
    res = session.bundle(
        8,
        500,
        [
            {
                'op': 'object',
                'address': cw_addr,
                'vtable_rva': cw_vt,
                'fields': req_fields,
            },
            {
                'op': 'read',
                'address': {'ref_op': 0, 'ref_item': 0, 'byte_off': outer_byte_off, 'add': BODY_XFORM_PTR_OFFSET},
                'size': 8,
                'owner_slot': cw_addr + CW_OUTER_BODY_PTR_OFFSET,
                'expected_owner': {'ref_op': 0, 'ref_item': 0, 'byte_off': outer_byte_off, 'add': 0},
                'span': 0x30,
            },
            {
                'op': matrix_op,
                'address': {'ref_op': 1, 'ref_item': 0, 'byte_off': 0, 'add': XFORM_MATRIX_OFFSET},
                'size': 64,
                'owner_slot': {'ref_op': 0, 'ref_item': 0, 'byte_off': outer_byte_off, 'add': BODY_XFORM_PTR_OFFSET},
                'expected_owner': {'ref_op': 1, 'ref_item': 0, 'byte_off': 0, 'add': 0},
                'span': 0xD0,
            },
        ],
        fast=True,
    )
    results = res['results']
    fields = results[0]['fields']
    p578 = struct.unpack('<Q', fields[(CW_OUTER_BODY_PTR_OFFSET, 8)])[0]
    p_xform = struct.unpack('<Q', results[1]['bytes'])[0]
    if not _is_plausible_user_ptr(p578) or not _is_plausible_user_ptr(p_xform):
        return None
    return _parse_cw_snapshot(cw_addr, fields, results[2]['bytes'], preferred_entity=preferred_entity)


def _read_single_cw(
    session,
    cw_addr: int,
    cw_vt: int,
    *,
    preferred_entity: int | None = None,
) -> CollisionSpatialSnapshot | None:
    """Read one CollisionWarning object + its live ship transform inside an open fast packet."""
    req_fields = (*CW_FIELDS, (_CW_ENTITY_OFFSET, 8)) if preferred_entity else CW_FIELDS
    fields = session.object_fields(cw_addr, cw_vt, req_fields)
    if preferred_entity:
        ent_raw = fields.get((_CW_ENTITY_OFFSET, 8))
        if ent_raw is None or len(ent_raw) < 8 or struct.unpack('<Q', ent_raw[:8])[0] != preferred_entity:
            return None
    impact_state, prox_state = struct.unpack('<ii', fields[(CW_IMPACT_STATE_OFFSET, 8)])
    if impact_state not in (0, 1, 2) or prox_state not in (0, 1, 2):
        return None
    p578 = struct.unpack('<Q', fields[(CW_OUTER_BODY_PTR_OFFSET, 8)])[0]
    if not _is_plausible_user_ptr(p578):
        return None

    b_xform_ptr = session.read(p578 + BODY_XFORM_PTR_OFFSET, 8, cw_addr + CW_OUTER_BODY_PTR_OFFSET, p578, 0x30)
    p_xform = struct.unpack('<Q', b_xform_ptr)[0]
    if not _is_plausible_user_ptr(p_xform):
        return None

    b_mat = session.read(p_xform + XFORM_MATRIX_OFFSET, 64, p578 + BODY_XFORM_PTR_OFFSET, p_xform, 0xD0)
    return _parse_cw_snapshot(cw_addr, fields, b_mat, preferred_entity=preferred_entity)


_SLAB_SIZE_HDR_OFFSET = 0x48
_MIN_SLAB_SCAN_BYTES = 0x1000
_MAX_SLAB_SCAN_BYTES = 0x10000
_CW_ENTITY_OFFSET = 0x38
_CW_STRUCT_MIN_SIZE = 0x5A0


def _try_resolve_cw_1hop(
    session,
    *,
    build_id: str,
    cw_vt: int,
    preferred_entity: int | None = None,
) -> tuple[int | None, CollisionSpatialSnapshot | None, bool]:
    """Resolve and read the player ship's CollisionWarning via 1-hop `.data` pool (<0.5ms).

    Returns ``(cw_addr, snapshot, slab_valid)``. When ``slab_valid`` is True and
    ``snapshot`` is None (for example during Supercruise where normal-space
    ``outer_proximity_body`` is NULL on every slot), callers MUST NOT fall back
    to a 3-second full-heap ``scan_vtable``.
    """
    pool_spec = resolve_collision_warning_pool(
        build_id, legacy_map=KNOWN_COLLISION_WARNING_POOLS_BY_BUILD, baseline_map=_COLLISION_BASELINE,
    )
    if pool_spec is None:
        return None, None, False
    module_batch = getattr(session, 'module_batch', None)
    if not callable(module_batch):
        return None, None, False
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
        return None, None, False
    if getattr(session, 'packet_id', None) is not None:
        return None, None, False
    pool_rva, slab_off, inst_off = pool_spec
    mb = getattr(session, 'module_base', None)
    if not isinstance(mb, int) or mb <= 0:
        return None, None, False
    expected_vt_va = mb + cw_vt
    packet_open = False
    slab_resolved = False
    try:
        session.begin(64, 600, fast=True)
        packet_open = True
        blobs = module_batch([(pool_rva + slab_off, 8)])
        if not blobs or len(blobs[0]) < 8:
            return None, None, False
        slab = struct.unpack('<Q', blobs[0][:8])[0]
        if not _is_plausible_user_ptr(slab):
            return None, None, False
        slab_resolved = True

        # Fast check on slot 0 first (common single-ship case, zero slab scan).
        cand_list: list[int] = []
        slot0 = slab + inst_off
        try:
            s0_hdr = session.read(slot0, 0x40, mb + pool_rva + slab_off, slab, 0x200)
        except PacketAnchorChanged:
            if _packet_invalidated(session):
                raise
            s0_hdr = b''
        except (NativeReadError, ValueError):
            if getattr(session, 'connection_failed', False):
                raise
            s0_hdr = b''
        slot0_entity_ok = (
            len(s0_hdr) >= 0x40
            and struct.unpack_from('<Q', s0_hdr, 0)[0] == expected_vt_va
            and (not preferred_entity or struct.unpack_from('<Q', s0_hdr, _CW_ENTITY_OFFSET)[0] == preferred_entity)
        )
        if slot0_entity_ok:
            snap0 = _read_single_cw(session, slot0, cw_vt)
            if snap0 is not None:
                validated = _end_packet(session)
                packet_open = False
                if validated:
                    return slot0, snap0, True
                return None, None, True

        # Multi-slot slab scan (<= 64KB in one read, <0.4ms) to locate the player ship slot
        # when NPCs occupy earlier slots after star-system jumps.
        slab_size = _MAX_SLAB_SCAN_BYTES
        try:
            hdr = session.read(slab, 0x50, mb + pool_rva + slab_off, slab, 0x200)
            if len(hdr) >= 0x50:
                raw_sz = struct.unpack_from('<Q', hdr, _SLAB_SIZE_HDR_OFFSET)[0]
                if _MIN_SLAB_SCAN_BYTES <= raw_sz <= _MAX_SLAB_SCAN_BYTES:
                    slab_size = int(raw_sz)
        except PacketAnchorChanged:
            if _packet_invalidated(session):
                raise
        except (NativeReadError, ValueError):
            if getattr(session, 'connection_failed', False):
                raise

        try:
            slab_buf = _read_chunked(session, slab, slab_size, mb + pool_rva + slab_off, slab, slab_size + 0x200)
        except PacketAnchorChanged:
            if _packet_invalidated(session):
                raise
            slab_buf = b''
        except (NativeReadError, ValueError):
            if getattr(session, 'connection_failed', False):
                raise
            slab_buf = b''

        preferred_cands: list[int] = []
        active_cands: list[int] = []
        limit = len(slab_buf) - _CW_STRUCT_MIN_SIZE
        for off in range(inst_off, max(inst_off, limit + 1), 8):
            if struct.unpack_from('<Q', slab_buf, off)[0] != expected_vt_va:
                continue
            outer = struct.unpack_from('<Q', slab_buf, off + CW_OUTER_BODY_PTR_OFFSET)[0]
            if not _is_plausible_user_ptr(outer):
                continue
            addr = slab + off
            if addr == slot0 and slot0_entity_ok:
                continue
            if preferred_entity:
                if struct.unpack_from('<Q', slab_buf, off + _CW_ENTITY_OFFSET)[0] == preferred_entity:
                    preferred_cands.append(addr)
            else:
                active_cands.append(addr)
        cand_list = (preferred_cands if preferred_entity else active_cands)[:8]

        for cand in cand_list:
            snap = _read_single_cw(session, cand, cw_vt, preferred_entity=preferred_entity)
            if snap is not None:
                validated = _end_packet(session)
                packet_open = False
                if validated:
                    return cand, snap, True
                return None, None, True

        _end_packet(session)
        packet_open = False
        return None, None, True
    except PacketAnchorChanged:
        return None, None, True  # the packet was late or something moved, so try again next time and don't search
    except (NativeReadError, ValueError, KeyError, struct.error):
        return None, None, slab_resolved
    finally:
        if packet_open:
            _discard_packet(session)


def read_collision_spatial(
    session,
    *,
    game: dict[str, Any],
    cache: CollisionBridgeCache | None = None,
    now_mono: float | None = None,
    preferred_entity: int | None = None,
) -> CollisionSpatialSnapshot | None:
    """Read live ship 3D transform and CollisionWarning state purely via ReadProcessMemory.

    Prefers the verified 1-hop Cobra `.data` pool (<0.5ms, zero heap scan) and falls
    back to vtable heap scanning only on unknown builds or sessions without 1-hop pool
    support. Fails closed (returns ``None``) on unknown builds, inactive pool slots
    (e.g. Supercruise), or transient races.
    """
    ok, build_id, pid, creation = _session_identity_matches(session, game)
    if not ok or build_id is None:
        return None
    has_1hop_pool = (
        resolve_collision_warning_pool(
            build_id, legacy_map=KNOWN_COLLISION_WARNING_POOLS_BY_BUILD, baseline_map=_COLLISION_BASELINE,
        ) is not None
        and callable(getattr(session, 'module_batch', None))
    )
    if not has_1hop_pool and not getattr(session, 'supports_vtable_scan', False):
        return None
    vtables = resolve_singleton_vtables(build_id, legacy_map=KNOWN_SINGLETON_VTABLES_BY_BUILD)
    if not isinstance(vtables, Mapping):
        return None
    cw_vt = vtables.get('CollisionWarning')
    if not isinstance(cw_vt, int) or cw_vt <= 0:
        return None

    now = time.monotonic() if now_mono is None else float(now_mono)
    state = cache if cache is not None else CollisionBridgeCache()
    bid = build_id
    mod_base = getattr(session, 'module_base', None)
    if (
        state.pid != pid
        or state.creation != creation
        or state.build_id != bid
        or state.module_base != mod_base
        or state.cw_vtable_rva != cw_vt
    ):
        state.pid = pid
        state.creation = creation
        state.build_id = bid
        state.module_base = mod_base
        state.cw_vtable_rva = cw_vt
        state.cw_addr = None
        state.cw_entity = None
        state.last_scan_mono = -1e9

    if preferred_entity and state.cw_addr is not None and state.cw_entity != preferred_entity:
        state.invalidate()

    if state.cw_addr is None:
        if has_1hop_pool:
            cand, snap, slab_valid = _try_resolve_cw_1hop(
                session,
                build_id=bid,
                cw_vt=cw_vt,
                preferred_entity=preferred_entity,
            )
            if snap is not None and cand is not None:
                state.cw_addr = cand
                state.cw_entity = preferred_entity
                return snap
            if slab_valid:
                # 1-hop slab is live and verified, but no active collision body exists
                # (e.g. Supercruise). Never fall back to a 3-second full-heap scan.
                return None
        if not getattr(session, 'supports_vtable_scan', False):
            return None
        if (now - state.last_scan_mono) < state.scan_cooldown_s:
            return None
        state.last_scan_mono = now
        try:
            hits = session.scan_vtable(cw_vt, max_hits=8, max_ms=3000)
        except (NativeReadError, ValueError):
            return None
        finally:
            state.last_scan_mono = time.monotonic() if now_mono is None else now
        plausible = [h for h in hits if _is_plausible_user_ptr(h)]
        if not plausible:
            return None
        # Probe candidate pool slots and pick the active player ship CollisionWarning
        # (non-null outer proximity body + valid orthonormal ship 4x4 world matrix).
        for cand in plausible:
            if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
                return None
            if getattr(session, 'packet_id', None) is not None:
                return None
            packet_open = False
            try:
                session.begin(24, 600, fast=True)
                packet_open = True
                snap = _read_single_cw(session, cand, cw_vt, preferred_entity=preferred_entity)
                if snap is None:
                    continue
                validated = _end_packet(session)
                packet_open = False
                if not validated:
                    continue
                state.cw_addr = cand
                state.cw_entity = preferred_entity
                return snap
            except PacketAnchorChanged:
                packet_open = False
                continue
            except (NativeReadError, ValueError, KeyError, struct.error):
                continue
            finally:
                if packet_open:
                    _discard_packet(session)
        return None

    cw_addr = state.cw_addr
    if getattr(session, 'supports_bundle', False) is True and callable(getattr(session, 'bundle', None)):
        try:
            snap = _read_single_cw_bundle(session, cw_addr, cw_vt, preferred_entity=preferred_entity)
            if snap is None:
                state.invalidate()
                return None
            return snap
        except PacketAnchorChanged as exc:
            reason = getattr(exc, 'reason', str(exc))
            if any(tok in str(reason) for tok in (
                'object_vtable_mismatch', 'owner_anchor_mismatch',
                'read_failed_or_partial', 'bundle_binding_invalid_pointer',
            )):
                state.invalidate()
            return None
        except (NativeReadError, ValueError, KeyError, IndexError, struct.error) as exc:
            msg = str(exc)
            if any(tok in msg for tok in (
                'object_vtable_mismatch', 'owner_anchor_mismatch',
                'read_failed_or_partial', 'range_not_readable',
                'absolute_read_requires_bounded_owner_anchor',
            )):
                state.invalidate()
            return None
    packet_open = False
    try:
        session.begin(24, 500, fast=True)
        packet_open = True
        snap = _read_single_cw(session, cw_addr, cw_vt, preferred_entity=preferred_entity)
        validated = _end_packet(session)
        packet_open = False
        if not validated:
            return None
        if snap is None:
            # Active slot went inactive (e.g. respawn/menu transition); invalidate to re-scan on cooldown.
            state.invalidate()
            return None
        return snap
    except PacketAnchorChanged as exc:
        packet_open = False
        reason = getattr(exc, 'reason', str(exc))
        if any(tok in str(reason) for tok in ('object_vtable_mismatch', 'owner_anchor_mismatch', 'read_failed_or_partial')):
            state.invalidate()
        return None
    except (NativeReadError, ValueError, KeyError, struct.error) as exc:
        msg = str(exc)
        if any(tok in msg for tok in ('object_vtable_mismatch', 'owner_anchor_mismatch', 'read_failed_or_partial', 'range_not_readable')):
            state.invalidate()
        return None
    finally:
        if packet_open:
            _discard_packet(session)
