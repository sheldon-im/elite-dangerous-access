"""Read-only native bridge to Detailed Surface Scanner (SAAModeActivity and ProbeMgr pools).

Both objects live in fixed-RVA component pools verified for Elite Dangerous 4.5.0.2:
- ``SAAModeActivity``: 1 slot at ``slab + 0x80`` (size ``0x130``)
- ``ProbeMgr``: 20 slots at ``slab + 0x80 + i * 0x920`` (slot 0 may be a freelist pointer,
  so all slots are batch-scanned and verified against primary + ammo + saa_comp vtables).

Unknown builds, closed DSS screens, or mismatched vtables fail closed to ``None``.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.collector.packet_session import PacketAnchorChanged
from native.core.memory import _is_plausible_user_ptr, _read_batch_chunked, _read_chunked
from native.hubs.scaleform.resources import _finish_packet

Vec3 = tuple[float, float, float]
Mat3 = tuple[Vec3, Vec3, Vec3]


@dataclass(frozen=True)
class DssRecipe:
    saa_activity_pool_rva: int
    saa_activity_vtable_rva: int
    probe_mgr_pool_rva: int
    probe_mgr_vtable_rva: int
    probe_mgr_ammo_vtable_rva: int
    probe_mgr_saacomp_vtable_rva: int
    probe_mgr_slot_count: int = 20
    probe_mgr_slot_stride: int = 0x920
    camera_vtable_rva: int = 0x5239708
    xform_dynamic_vtable_rva: int = 0x55F5A30
    star_system_mgr_vtable_rva: int = 0x55F8020
    model_body_count_off: int = 0x380
    places_off: int = 0x388
    places_stride: int = 0x180
    place_axes_off: int = 0x100
    place_normal_off: int = 0x120
    place_pos_off: int = 0x160
    descriptions_count_off: int = 0x3A0
    descriptions_off: int = 0x3A8
    desc_entry_size: int = 0x10
    desc_entry_ptr_off: int = 0x08
    desc_read_size: int = 0x30
    desc_body_id_off: int = 0x18
    desc_kind_off: int = 0x20
    ring_kind_code: int = 0x3
    ring_inner_off: int = 0x450
    ring_outer_off: int = 0x470
    ring_read_limit: int = 0x800
    planet_body_vt_rva: int = 0x55F77B8
    planet_radius_off: int = 0x710


KNOWN_DSS_RECIPES_BY_BUILD: dict[str, DssRecipe] = {
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': DssRecipe(
        saa_activity_pool_rva=0x6026740,
        saa_activity_vtable_rva=0x52672B0,
        probe_mgr_pool_rva=0x6025410,
        probe_mgr_vtable_rva=0x5263138,
        probe_mgr_ammo_vtable_rva=0x5263370,
        probe_mgr_saacomp_vtable_rva=0x52633F0,
        probe_mgr_slot_count=20,
        probe_mgr_slot_stride=0x920,
    ),
}

_SLAB = 0x30
_FIRST = 0x80
_USER_LIMIT = 0x7FF000000000

# SAAModeActivity offsets (verified 4.5.0.2)
_SAA_SIZE = 0x130
_SAA_TARGET_BODY_ID = 0xF0
_SAA_HAS_TARGET = 0xF8
_SAA_UI_VIS = 0xF9
_SAA_ACTIVE_FILTER = 0x110
_SAA_FILTER_INIT = 0x118

# ProbeMgr offsets (verified 4.5.0.2)
_PM_AMMO_VT = 0x70
_PM_SAACOMP_VT = 0xA8
_PM_STAR_SYSTEM_MGR = 0x148
_PM_CAMERA_XFORM_PTR = 0x1B8
_PM_OWN_XFORM_PTR = 0x248
_PM_REMAINING_PROBES = 0x4A0
_PM_MAX_LAUNCH_SPEED_XOR = 0x570
_PM_CAMERA_PTR = 0x608
_PM_CAMERA_SIDE = 0x24
_PM_CAMERA_READ_LEN = 0x30
_PM_ACTIVE_PROBES_COUNT = 0x638
_PM_BODY_MAP_COUNT = 0x698
_PM_BODY_MAP_CAP = 0x6A0
_PM_BODY_MAP_BUF = 0x6A8
_PM_TOTAL_PROBES = 0x774
_PM_IS_RING = 0x77D

# Per-body coverage hash map & ProbeImpact layout (verified 4.5.0.2)
_MAP_MAX_CAP = 512
_MAP_BUCKET_STRIDE = 0x1A0
_ENTRY_BODY_ID = 0x00
_ENTRY_IMPACT_COUNT = 0x20
_ENTRY_IMPACT_PTR = 0x28
_ENTRY_COVERAGE = 0x30
_ENTRY_IS_MAPPED = 0x41
_IMPACT_STRIDE = 0xC0
_IMPACT_POS_OFF = 0x70
_IMPACT_FRAC_AREA_OFF = 0xA0
_IMPACT_ELAPSED_OFF = 0xB0
_MAX_IMPACTS = 64

# Camera & own_xform matrix offsets (verified 4.5.0.2)
_CAM_MAT_READ_LEN = 0xB0
_CAM_RIGHT_OFF = 0x78
_CAM_UP_OFF = 0x88
_CAM_FWD_OFF = 0x98
_XFORM_READ_LEN = 0x418
_XFORM_FLAG_OFF = 0x410
_XFORM_MAT_PRIMARY = 0x188
_XFORM_MAT_ALT = 0x278

# StarSystemManager hash table offsets (from +0x58 interface ptr, verified 4.5.0.2)
_SSM_BUCKETS_PTR_OFF = 0x220
_SSM_BUCKET_COUNT_OFF = 0x228
_SSM_MAX_BUCKETS = 4096
_SSM_MAX_CHAIN = 16
_SYS_ADDR_MASK = 0x7FFFFFFFFFFFFF
_MAX_SYSTEM_BODIES = 1024
_BASIS_NORM_MIN = 0.98
_BASIS_NORM_MAX = 1.02
_BASIS_ORTHO_MAX = 0.05
_MIN_RADIUS_M = 1e3
_MAX_RADIUS_M = 2e12
_MIN_RING_EDGE_M = 1e5
_MAX_RING_EDGE_M = 1e13
_PLACE_BODY_AXES_DELTA = 0x80


def _compose_mat3(m1: Mat3, m2: Mat3) -> Mat3:
    """Compose body-local rotation ``m1`` (+0x80) with orbital-plane rotation ``m2`` (+0x100)."""
    rows: list[Vec3] = []
    for r in m1:
        rx = r[0] * m2[0][0] + r[1] * m2[1][0] + r[2] * m2[2][0]
        ry = r[0] * m2[0][1] + r[1] * m2[1][1] + r[2] * m2[2][1]
        rz = r[0] * m2[0][2] + r[1] * m2[1][2] + r[2] * m2[2][2]
        n = _norm3((rx, ry, rz))
        rows.append((rx / n, ry / n, rz / n) if n > 1e-9 else r)
    return (rows[0], rows[1], rows[2])


def _heap(ptr: int) -> bool:
    return (ptr & 7) == 0 and 0x10000 <= ptr < _USER_LIMIT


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


def _is_orthonormal_rh(right: Vec3, up: Vec3, fwd: Vec3) -> bool:
    for ax in (right, up, fwd):
        if not all(math.isfinite(c) and abs(c) <= 2.0 for c in ax):
            return False
        n = _norm3(ax)
        if not (_BASIS_NORM_MIN < n < _BASIS_NORM_MAX):
            return False
    if (
        abs(_dot3(right, up)) > _BASIS_ORTHO_MAX
        or abs(_dot3(up, fwd)) > _BASIS_ORTHO_MAX
        or abs(_dot3(right, fwd)) > _BASIS_ORTHO_MAX
    ):
        return False
    return _dot3(_cross3(right, up), fwd) > 0.9


def hash_star_system_address(sys_addr: int) -> int:
    """Compute Elite's exact 64-bit StarSystemManager hash (verified 4.5.0.2 ``0x3d76889``)."""
    mask64 = 0xFFFFFFFFFFFFFFFF
    r9 = int(sys_addr) & mask64
    r8 = ((r9 << 18) + (~r9 & mask64)) & mask64
    rax = (r8 ^ (r8 >> 31)) & mask64
    rcx = (rax * 0x15) & mask64
    rax = (rcx ^ (rcx >> 11)) & mask64
    rcx = (rax * 0x41) & mask64
    rax = (rcx ^ (rcx >> 22)) & mask64
    return rax & 0xFFFFFFFF


@dataclass(frozen=True)
class DssProbeImpact:
    """One landed DSS probe record from ``ProbeMgr + 0x690``."""

    unit_local: Vec3
    frac_area: float
    elapsed_s: float

    def to_record(self) -> dict[str, Any]:
        return {
            'unit_local': [round(c, 5) for c in self.unit_local],
            'frac_area': round(self.frac_area, 6),
            'elapsed_s': round(self.elapsed_s, 2),
        }


@dataclass(frozen=True)
class DssRingGeometry:
    """Verified 3D ring plane and radius bounds for the current DSS target body."""

    ring_id: int
    inner_m: float
    outer_m: float
    normal_world: Vec3
    is_mapped: bool = False

    def to_record(self) -> dict[str, Any]:
        return {
            'ring_id': self.ring_id,
            'inner_m': round(self.inner_m, 1),
            'outer_m': round(self.outer_m, 1),
            'normal_world': [round(c, 5) for c in self.normal_world],
            'is_mapped': self.is_mapped,
        }


@dataclass(frozen=True)
class DssPlanetFrame:
    """Target planet radius, distance, direction, local axes, and child rings in world frame."""

    radius_m: float
    distance_m: float
    planet_dir_world: Vec3
    planet_axes_world: Mat3
    rings: tuple[DssRingGeometry, ...] = ()

    def to_record(self) -> dict[str, Any]:
        return {
            'radius_m': round(self.radius_m, 1),
            'distance_m': round(self.distance_m, 1),
            'planet_dir_world': [round(c, 5) for c in self.planet_dir_world],
            'planet_axes_world': [[round(c, 5) for c in ax] for ax in self.planet_axes_world],
            'rings': [r.to_record() for r in self.rings],
        }


class DssSystemCache:
    """Lightweight per-system descriptor cache avoiding repeated StarSystemModel scans."""

    def __init__(self) -> None:
        self.key: tuple[str, int, int, int, int] | None = None
        self.body_rows: dict[int, tuple[int, float]] = {}
        self.ring_rows_by_parent: dict[int, tuple[tuple[int, int, float, float], ...]] = {}

    def invalidate(self) -> None:
        self.key = None
        self.body_rows = {}
        self.ring_rows_by_parent = {}


def decode_xor_float(qword: int) -> float | None:
    """Decode Frontier's XOR-obfuscated 32-bit float stored in a 64-bit slot."""
    if type(qword) is not int or qword < 0:
        return None
    raw = ((qword >> 32) ^ (qword & 0xFFFFFFFF)) & 0xFFFFFFFF
    val = struct.unpack('<f', struct.pack('<I', raw))[0]
    if not math.isfinite(val) or val < 0.0:
        return None
    return round(float(val), 2)


@dataclass(frozen=True)
class DssNativeSnapshot:
    """Verified read-only snapshot from ``SAAModeActivity`` and active ``ProbeMgr`` slot."""

    active: bool = True
    target_body_id: int | None = None
    has_target: bool = False
    ui_visible: bool = True
    active_filter_idx: int | None = None
    filter_initialized: bool = False
    probe_mgr_slot: int | None = None
    remaining_probes: int | None = None
    total_probes: int | None = None
    is_ring: bool = False
    max_launch_speed_m_s: float | None = None
    planet_side: int | None = None
    active_probes_count: int = 0
    native_coverage: float | None = None
    native_mapped: bool = False
    probe_impacts: tuple[DssProbeImpact, ...] = ()
    camera_axes: Mat3 | None = None
    ship_axes: Mat3 | None = None
    planet_frame: DssPlanetFrame | None = None

    def to_record(self) -> dict[str, Any]:
        rings = self.planet_frame.rings if self.planet_frame is not None else ()
        return {
            'active': self.active,
            'target_body_id': self.target_body_id,
            'has_target': self.has_target,
            'ui_visible': self.ui_visible,
            'active_filter_idx': self.active_filter_idx,
            'filter_initialized': self.filter_initialized,
            'probe_mgr_slot': self.probe_mgr_slot,
            'remaining_probes': self.remaining_probes,
            'total_probes': self.total_probes,
            'is_ring': self.is_ring,
            'max_launch_speed_m_s': self.max_launch_speed_m_s,
            'planet_side': self.planet_side,
            'active_probes_count': self.active_probes_count,
            'native_coverage': round(self.native_coverage, 5) if self.native_coverage is not None else None,
            'native_mapped': self.native_mapped,
            'probe_impacts_count': len(self.probe_impacts),
            'has_camera_axes': self.camera_axes is not None,
            'has_planet_frame': self.planet_frame is not None,
            'rings_count': len(rings),
            'mapped_rings_count': sum(1 for r in rings if r.is_mapped),
        }


def _read_camera_axes(
    session: Any,
    cam_ptr: int,
    owner_slot: int,
    *,
    module_base: int,
    cam_vt_rva: int,
) -> Mat3 | None:
    if not _is_plausible_user_ptr(cam_ptr):
        return None
    buf = session.read(cam_ptr, _CAM_MAT_READ_LEN, owner_slot, cam_ptr, _CAM_MAT_READ_LEN)
    if not isinstance(buf, (bytes, bytearray)) or len(buf) < _CAM_MAT_READ_LEN:
        return None
    if struct.unpack_from('<Q', buf, 0)[0] != module_base + cam_vt_rva:
        return None
    cam_r = struct.unpack_from('<3f', buf, _CAM_RIGHT_OFF)
    cam_u = struct.unpack_from('<3f', buf, _CAM_UP_OFF)
    cam_f = struct.unpack_from('<3f', buf, _CAM_FWD_OFF)
    r3: Vec3 = (float(cam_r[0]), float(cam_r[1]), float(cam_r[2]))
    u3: Vec3 = (float(cam_u[0]), float(cam_u[1]), float(cam_u[2]))
    f3: Vec3 = (float(cam_f[0]), float(cam_f[1]), float(cam_f[2]))
    if not _is_orthonormal_rh(r3, u3, f3):
        return None
    return (r3, u3, f3)


def _read_own_xform_local(
    session: Any,
    xf_ptr: int,
    owner_slot: int,
    *,
    module_base: int,
    dyn_vt_rva: int,
) -> tuple[Vec3, Mat3] | None:
    if not _is_plausible_user_ptr(xf_ptr):
        return None
    raw = session.read(xf_ptr, _XFORM_READ_LEN, owner_slot, xf_ptr, _XFORM_READ_LEN)
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < _XFORM_READ_LEN:
        return None
    if struct.unpack_from('<Q', raw, 0)[0] != module_base + dyn_vt_rva:
        return None
    if raw[_XFORM_FLAG_OFF] != 0:
        mat_off = _XFORM_MAT_PRIMARY
    else:
        r1 = struct.unpack_from('<3f', raw, _XFORM_MAT_PRIMARY)
        r2 = struct.unpack_from('<3f', raw, _XFORM_MAT_ALT)
        p2 = struct.unpack_from('<3f', raw, _XFORM_MAT_ALT + 0x30)
        n1 = _norm3(r1) if all(math.isfinite(c) and abs(c) <= 10.0 for c in r1) else 0.0
        n2 = _norm3(r2) if all(math.isfinite(c) and abs(c) <= 10.0 for c in r2) else 0.0
        mat_off = (
            _XFORM_MAT_ALT
            if (abs(n2 - 1.0) < 0.05 and (abs(n1 - 1.0) >= 0.05 or any(abs(v) > 1e-3 for v in p2)))
            else _XFORM_MAT_PRIMARY
        )
    right = struct.unpack_from('<3f', raw, mat_off + 0x00)
    up = struct.unpack_from('<3f', raw, mat_off + 0x10)
    fwd = struct.unpack_from('<3f', raw, mat_off + 0x20)
    pos = struct.unpack_from('<3f', raw, mat_off + 0x30)
    r3: Vec3 = (float(right[0]), float(right[1]), float(right[2]))
    u3: Vec3 = (float(up[0]), float(up[1]), float(up[2]))
    f3: Vec3 = (float(fwd[0]), float(fwd[1]), float(fwd[2]))
    p3: Vec3 = (float(pos[0]), float(pos[1]), float(pos[2]))
    if not all(math.isfinite(c) and abs(c) <= 1e16 for c in p3):
        return None
    if not _is_orthonormal_rh(r3, u3, f3):
        return None
    return (p3, (r3, u3, f3))


def _read_probe_body_map(
    session: Any,
    pm_addr: int,
    pm_buf: bytes | bytearray,
    target_body_id: int | None,
) -> tuple[float | None, bool, tuple[DssProbeImpact, ...], set[int]]:
    cnt, cap, bptr = struct.unpack_from('<QQQ', pm_buf, _PM_BODY_MAP_COUNT)
    if (
        not (1 <= cnt <= _MAP_MAX_CAP and 1 <= cap <= _MAP_MAX_CAP)
        or (cap & (cap - 1)) != 0
        or not _is_plausible_user_ptr(bptr)
    ):
        return (None, False, (), set())
    bs16 = (((cap + 7) >> 3) + 0xF) & ~0xF
    table_bytes = bs16 + cap * _MAP_BUCKET_STRIDE
    tbuf = _read_chunked(session, bptr, table_bytes, pm_addr + _PM_BODY_MAP_BUF, bptr, table_bytes)
    if len(tbuf) < table_bytes:
        return (None, False, (), set())

    native_cov: float | None = None
    native_mapped = False
    impacts: list[DssProbeImpact] = []
    mapped_ids: set[int] = set()

    for bi in range(cap):
        word = struct.unpack_from('<Q', tbuf, (bi >> 6) * 8)[0]
        if not ((word >> (bi & 63)) & 1):
            continue
        eo = bs16 + bi * _MAP_BUCKET_STRIDE
        bid = int(struct.unpack_from('<Q', tbuf, eo + _ENTRY_BODY_ID)[0])
        is_mapped = tbuf[eo + _ENTRY_IS_MAPPED] != 0
        if is_mapped and bid > 0:
            mapped_ids.add(bid)
        if target_body_id is None or bid != target_body_id:
            continue
        cov_raw = float(struct.unpack_from('<f', tbuf, eo + _ENTRY_COVERAGE)[0])
        if math.isfinite(cov_raw) and 0.0 <= cov_raw <= 1.0:
            native_cov = cov_raw
        native_mapped = is_mapped
        imp_cnt = int(struct.unpack_from('<Q', tbuf, eo + _ENTRY_IMPACT_COUNT)[0])
        imp_ptr = int(struct.unpack_from('<Q', tbuf, eo + _ENTRY_IMPACT_PTR)[0])
        if 0 < imp_cnt <= _MAX_IMPACTS and _is_plausible_user_ptr(imp_ptr):
            imp_bytes = imp_cnt * _IMPACT_STRIDE
            ibuf = _read_chunked(session, imp_ptr, imp_bytes, bptr + eo + _ENTRY_IMPACT_PTR, imp_ptr, imp_bytes)
            if len(ibuf) >= imp_bytes:
                for k in range(imp_cnt):
                    o = k * _IMPACT_STRIDE
                    x, y, z = struct.unpack_from('<3d', ibuf, o + _IMPACT_POS_OFF)
                    fa = float(struct.unpack_from('<f', ibuf, o + _IMPACT_FRAC_AREA_OFF)[0])
                    el = float(struct.unpack_from('<f', ibuf, o + _IMPACT_ELAPSED_OFF)[0])
                    if not (
                        math.isfinite(x) and math.isfinite(y) and math.isfinite(z)
                        and math.isfinite(fa) and 0.0 < fa <= 1.0
                        and math.isfinite(el) and el >= 0.0
                    ):
                        continue
                    mag = math.sqrt(x * x + y * y + z * z)
                    if mag <= 1e-3 or not math.isfinite(mag):
                        continue
                    impacts.append(DssProbeImpact((x / mag, y / mag, z / mag), fa, el))

    return (native_cov, native_mapped, tuple(impacts), mapped_ids)


def _read_planet_frame(
    session: Any,
    *,
    build_id: str,
    module_base: int,
    recipe: DssRecipe,
    pm_addr: int,
    pm_buf: bytes | bytearray,
    target_body_id: int,
    own_pos: Vec3 | None,
    mapped_body_ids: set[int],
    cache: DssSystemCache | None,
) -> tuple[
    DssPlanetFrame | None,
    tuple[
        tuple[int, int, int, int, int],
        dict[int, tuple[int, float]],
        dict[int, tuple[tuple[int, int, float, float], ...]],
    ] | None,
]:
    ssm_ptr = int(struct.unpack_from('<Q', pm_buf, _PM_STAR_SYSTEM_MGR)[0])
    if not _is_plausible_user_ptr(ssm_ptr):
        return (None, None)
    ssm_head = session.read(ssm_ptr, 8, pm_addr + _PM_STAR_SYSTEM_MGR, ssm_ptr, _SSM_BUCKET_COUNT_OFF + 8)
    if len(ssm_head) < 8 or struct.unpack_from('<Q', ssm_head, 0)[0] != module_base + recipe.star_system_mgr_vtable_rva:
        return (None, None)
    ht_raw = session.read(ssm_ptr + _SSM_BUCKETS_PTR_OFF, 16, pm_addr + _PM_STAR_SYSTEM_MGR, ssm_ptr, _SSM_BUCKET_COUNT_OFF + 8)
    if len(ht_raw) < 16:
        return (None, None)
    b_ptr, n_bkt = struct.unpack('<QQ', ht_raw)
    if not (_is_plausible_user_ptr(b_ptr) and 1 <= n_bkt <= _SSM_MAX_BUCKETS):
        return (None, None)

    sys_addr = target_body_id & _SYS_ADDR_MASK
    if sys_addr <= 0:
        return (None, None)
    idx = hash_star_system_address(sys_addr) % n_bkt
    slot_addr = b_ptr + idx * 8
    node_raw = session.read(slot_addr, 8, ssm_ptr + _SSM_BUCKETS_PTR_OFF, b_ptr, n_bkt * 8)
    if len(node_raw) < 8:
        return (None, None)
    node = int(struct.unpack('<Q', node_raw)[0])
    prev_owner = slot_addr
    model_ptr = 0
    model_owner = 0
    for _step in range(_SSM_MAX_CHAIN):
        if node == slot_addr or not _is_plausible_user_ptr(node):
            break
        nbuf = session.read(node, 0x20, prev_owner, node, 0x40)
        if len(nbuf) < 0x20:
            break
        nxt, key, _unused, val = struct.unpack_from('<QQQQ', nbuf, 0)
        if key == sys_addr:
            model_ptr = int(val)
            model_owner = node + 0x18
            break
        prev_owner = node
        node = int(nxt)
    if not _is_plausible_user_ptr(model_ptr):
        return (None, None)

    hdr_end = max(recipe.model_body_count_off, recipe.places_off, recipe.descriptions_count_off, recipe.descriptions_off) + 8
    hdr = session.read(model_ptr, hdr_end, model_owner, model_ptr, hdr_end)
    if len(hdr) < hdr_end:
        return (None, None)
    body_count = int(struct.unpack_from('<Q', hdr, recipe.model_body_count_off)[0])
    places_ptr = int(struct.unpack_from('<Q', hdr, recipe.places_off)[0])
    desc_count = int(struct.unpack_from('<Q', hdr, recipe.descriptions_count_off)[0])
    desc_ptr = int(struct.unpack_from('<Q', hdr, recipe.descriptions_off)[0])
    if (
        not (0 < body_count == desc_count <= _MAX_SYSTEM_BODIES)
        or not _is_plausible_user_ptr(places_ptr)
        or not _is_plausible_user_ptr(desc_ptr)
    ):
        return (None, None)

    pending_cache = None
    cache_key = (build_id, module_base, sys_addr, body_count, desc_ptr)
    if cache is not None and cache.key == cache_key:
        body_rows = cache.body_rows
        ring_rows_by_parent = cache.ring_rows_by_parent
    else:
        desc_bytes = body_count * recipe.desc_entry_size
        raw_desc = _read_chunked(session, desc_ptr, desc_bytes, model_ptr + recipe.descriptions_off, desc_ptr, desc_bytes)
        if len(raw_desc) < desc_bytes:
            return (None, None)
        parent: dict[int, int] = {}
        links: dict[int, int] = {}
        for k in range(body_count):
            eo = k * recipe.desc_entry_size
            first, children = struct.unpack_from('<II', raw_desc, eo)
            if children > 0 and first < body_count:
                for c in range(first, min(first + children, body_count)):
                    parent[c] = k
            ptr = int(struct.unpack_from('<Q', raw_desc, eo + recipe.desc_entry_ptr_off)[0])
            if _is_plausible_user_ptr(ptr):
                links[k] = ptr
        lkeys = sorted(links.keys())
        desc_span = max(recipe.desc_read_size, recipe.ring_read_limit, recipe.planet_radius_off + 8)
        about_blobs = _read_batch_chunked(
            session,
            [
                (links[k], recipe.desc_read_size, desc_ptr + k * recipe.desc_entry_size + recipe.desc_entry_ptr_off, links[k], desc_span)
                for k in lkeys
            ],
        )
        about = {k: b for k, b in zip(lkeys, about_blobs) if len(b) >= recipe.desc_read_size}
        types = {k: int(struct.unpack_from('<I', b, recipe.desc_kind_off)[0]) for k, b in about.items()}
        bids = {k: int(struct.unpack_from('<Q', b, recipe.desc_body_id_off)[0]) for k, b in about.items()}

        planet_keys = [k for k in lkeys if k in about and types[k] == 2]
        ring_keys = [k for k in lkeys if k in about and types[k] == recipe.ring_kind_code and parent.get(k) in about]
        reqs: list[tuple[int, int, int, int, int]] = []
        tags: list[tuple[str, int]] = []
        for k in planet_keys:
            if struct.unpack_from('<Q', about[k], 0)[0] - module_base == recipe.planet_body_vt_rva:
                reqs.append((links[k] + recipe.planet_radius_off, 8, desc_ptr + k * recipe.desc_entry_size + recipe.desc_entry_ptr_off, links[k], desc_span))
                tags.append(('radius', k))
        for k in ring_keys:
            owner = desc_ptr + k * recipe.desc_entry_size + recipe.desc_entry_ptr_off
            reqs.append((links[k] + recipe.ring_inner_off, 8, owner, links[k], desc_span))
            tags.append(('in', k))
            reqs.append((links[k] + recipe.ring_outer_off, 8, owner, links[k], desc_span))
            tags.append(('out', k))
        blobs = _read_batch_chunked(session, reqs) if reqs else []
        radii: dict[int, float] = {}
        inners: dict[int, float] = {}
        outers: dict[int, float] = {}
        for (tag, k), blob in zip(tags, blobs):
            if len(blob) < 8:
                continue
            val = float(struct.unpack('<d', blob)[0])
            if tag == 'radius' and math.isfinite(val) and _MIN_RADIUS_M < val < _MAX_RADIUS_M:
                radii[k] = val
            elif tag == 'in':
                inners[k] = val
            elif tag == 'out':
                outers[k] = val

        body_rows = {bids[k]: (k, radii[k]) for k in planet_keys if k in radii}
        ring_acc: dict[int, list[tuple[int, int, float, float]]] = {}
        for k in ring_keys:
            rin, rout = inners.get(k), outers.get(k)
            p_idx = parent.get(k)
            if (
                p_idx is None or rin is None or rout is None
                or not (math.isfinite(rin) and math.isfinite(rout))
                or not (_MIN_RING_EDGE_M < rin < rout < _MAX_RING_EDGE_M)
            ):
                continue
            p_bid = bids.get(p_idx)
            if p_bid is not None:
                ring_acc.setdefault(p_bid, []).append((k, bids[k], rin, rout))
        ring_rows_by_parent = {pb: tuple(v) for pb, v in ring_acc.items()}
        if cache is not None:
            pending_cache = (cache_key, body_rows, ring_rows_by_parent)

    target_entry = body_rows.get(target_body_id)
    if target_entry is None:
        return (None, None)
    tgt_row, radius_m = target_entry
    ring_entries = ring_rows_by_parent.get(target_body_id, ())
    places_span = body_count * recipe.places_stride
    place_reqs = [(places_ptr + tgt_row * recipe.places_stride, recipe.places_stride, model_ptr + recipe.places_off, places_ptr, places_span)]
    for r_row, _r_id, _rin, _rout in ring_entries:
        place_reqs.append((places_ptr + r_row * recipe.places_stride, recipe.places_stride, model_ptr + recipe.places_off, places_ptr, places_span))
    place_blobs = _read_batch_chunked(session, place_reqs)
    prow = place_blobs[0]
    if len(prow) < recipe.place_pos_off + 24:
        return (None, None)
    px = struct.unpack_from('<3d', prow, recipe.place_axes_off)
    py = struct.unpack_from('<3d', prow, recipe.place_axes_off + 0x20)
    pz = struct.unpack_from('<3d', prow, recipe.place_axes_off + 0x40)
    pw = struct.unpack_from('<3d', prow, recipe.place_pos_off)
    ax0: Vec3 = (float(px[0]), float(px[1]), float(px[2]))
    ax1: Vec3 = (float(py[0]), float(py[1]), float(py[2]))
    ax2: Vec3 = (float(pz[0]), float(pz[1]), float(pz[2]))
    if not _is_orthonormal_rh(ax0, ax1, ax2):
        return (None, None)
    planet_axes_world: Mat3 = (ax0, ax1, ax2)
    body_axes_off = recipe.place_axes_off - _PLACE_BODY_AXES_DELTA
    if body_axes_off >= 0 and len(prow) >= body_axes_off + 0x58:
        m1x = struct.unpack_from('<3d', prow, body_axes_off)
        m1y = struct.unpack_from('<3d', prow, body_axes_off + 0x20)
        m1z = struct.unpack_from('<3d', prow, body_axes_off + 0x40)
        m1_0: Vec3 = (float(m1x[0]), float(m1x[1]), float(m1x[2]))
        m1_1: Vec3 = (float(m1y[0]), float(m1y[1]), float(m1y[2]))
        m1_2: Vec3 = (float(m1z[0]), float(m1z[1]), float(m1z[2]))
        if _is_orthonormal_rh(m1_0, m1_1, m1_2):
            composed = _compose_mat3((m1_0, m1_1, m1_2), planet_axes_world)
            if not _is_orthonormal_rh(*composed):
                return (None, None)
            planet_axes_world = composed
    ox, oy, oz = own_pos if own_pos is not None else (0.0, 0.0, 0.0)
    dx, dy, dz = float(pw[0]) - ox, float(pw[1]) - oy, float(pw[2]) - oz
    if not (math.isfinite(dx) and math.isfinite(dy) and math.isfinite(dz)):
        return (None, None)
    dist = math.sqrt(dx * dx + dy * dy + dz * dz)
    if dist <= radius_m * 0.5 or not math.isfinite(dist):
        return (None, None)
    planet_dir_world: Vec3 = (dx / dist, dy / dist, dz / dist)

    rings_out: list[DssRingGeometry] = []
    for (_r_row, r_id, rin, rout), rbuf in zip(ring_entries, place_blobs[1:]):
        if len(rbuf) < recipe.place_normal_off + 24:
            continue
        rn = struct.unpack_from('<3d', rbuf, recipe.place_normal_off)
        n3: Vec3 = (float(rn[0]), float(rn[1]), float(rn[2]))
        nm = _norm3(n3)
        if not (math.isfinite(nm) and _BASIS_NORM_MIN < nm < _BASIS_NORM_MAX):
            continue
        rings_out.append(DssRingGeometry(
            ring_id=r_id,
            inner_m=rin,
            outer_m=rout,
            normal_world=(n3[0] / nm, n3[1] / nm, n3[2] / nm),
            is_mapped=(r_id in mapped_body_ids),
        ))

    return (
        DssPlanetFrame(
            radius_m=radius_m,
            distance_m=dist,
            planet_dir_world=planet_dir_world,
            planet_axes_world=planet_axes_world,
            rings=tuple(rings_out),
        ),
        pending_cache,
    )


def read_dss_native_state(
    session: Any,
    *,
    cache: DssSystemCache | None = None,
) -> DssNativeSnapshot | None:
    """Read live ``SAAModeActivity`` and ``ProbeMgr`` state in one bounded read-only packet."""
    recipe = KNOWN_DSS_RECIPES_BY_BUILD.get(getattr(session, 'build_id', None))
    if recipe is None or getattr(session, 'packet_id', None) is not None:
        return None
    base = session.module_base
    if type(base) is not int or base <= 0:
        return None

    pools = (recipe.saa_activity_pool_rva + _SLAB, recipe.probe_mgr_pool_rva + _SLAB)
    slab_span = _FIRST + recipe.probe_mgr_slot_count * recipe.probe_mgr_slot_stride
    failed = True
    packet_end = None
    snapshot_fields: dict[str, Any] | None = None
    pending_cache = None
    try:
        if getattr(session, 'supports_fast_packet', False) is True:
            session.begin(256, 1200, fast=True)
        else:
            session.begin(256, 1200)
        saa_slab, probe_slab = (
            struct.unpack('<Q', raw)[0] for raw in session.module_batch([(p, 8) for p in pools])
        )
        if not _heap(saa_slab):
            return None

        saa_obj = saa_slab + _FIRST
        saa_buf = session.read(saa_obj, _SAA_SIZE, base + pools[0], saa_slab, _FIRST + _SAA_SIZE)
        if (
            not isinstance(saa_buf, (bytes, bytearray))
            or len(saa_buf) < _SAA_SIZE
            or struct.unpack_from('<Q', saa_buf, 0)[0] != base + recipe.saa_activity_vtable_rva
        ):
            return None

        target_body_id = struct.unpack_from('<Q', saa_buf, _SAA_TARGET_BODY_ID)[0] or None
        has_target = saa_buf[_SAA_HAS_TARGET] != 0
        ui_visible = saa_buf[_SAA_UI_VIS] != 0
        active_filter_idx = struct.unpack_from('<i', saa_buf, _SAA_ACTIVE_FILTER)[0]
        filter_initialized = saa_buf[_SAA_FILTER_INIT] != 0

        pm_slot: int | None = None
        remaining_probes: int | None = None
        total_probes: int | None = None
        is_ring = False
        max_launch_speed: float | None = None
        planet_side: int | None = None
        active_probes_count = 0
        native_coverage: float | None = None
        native_mapped = False
        probe_impacts: tuple[DssProbeImpact, ...] = ()
        camera_axes: Mat3 | None = None
        ship_axes: Mat3 | None = None
        planet_frame: DssPlanetFrame | None = None

        if _heap(probe_slab):
            slot_addrs = [
                probe_slab + _FIRST + idx * recipe.probe_mgr_slot_stride
                for idx in range(recipe.probe_mgr_slot_count)
            ]
            slot_reqs = [
                (addr, 8, base + pools[1], probe_slab, slab_span)
                for addr in slot_addrs
            ]
            slot_heads = session.read_batch(slot_reqs)
            expected_vt = base + recipe.probe_mgr_vtable_rva
            hit_idx: int | None = None
            for idx, head in enumerate(slot_heads):
                if len(head) == 8 and struct.unpack('<Q', head)[0] == expected_vt:
                    hit_idx = idx
                    break
            if hit_idx is not None:
                pm_addr = slot_addrs[hit_idx]
                pm_buf = session.read(
                    pm_addr,
                    recipe.probe_mgr_slot_stride,
                    base + pools[1],
                    probe_slab,
                    slab_span,
                )
                if not isinstance(pm_buf, (bytes, bytearray)) or len(pm_buf) < recipe.probe_mgr_slot_stride:
                    return None
                vt_ammo = struct.unpack_from('<Q', pm_buf, _PM_AMMO_VT)[0]
                vt_saa = struct.unpack_from('<Q', pm_buf, _PM_SAACOMP_VT)[0]
                if (
                    vt_ammo == base + recipe.probe_mgr_ammo_vtable_rva
                    and vt_saa == base + recipe.probe_mgr_saacomp_vtable_rva
                ):
                    pm_slot = hit_idx
                    rem = struct.unpack_from('<I', pm_buf, _PM_REMAINING_PROBES)[0]
                    tot = struct.unpack_from('<I', pm_buf, _PM_TOTAL_PROBES)[0]
                    if tot <= 100 and rem <= 100:
                        remaining_probes = rem
                        total_probes = tot
                    is_ring = pm_buf[_PM_IS_RING] != 0
                    max_launch_speed = decode_xor_float(
                        struct.unpack_from('<Q', pm_buf, _PM_MAX_LAUNCH_SPEED_XOR)[0]
                    )
                    ap_cnt = struct.unpack_from('<Q', pm_buf, _PM_ACTIVE_PROBES_COUNT)[0]
                    if ap_cnt <= 64:
                        active_probes_count = int(ap_cnt)
                    cam_ptr = struct.unpack_from('<Q', pm_buf, _PM_CAMERA_PTR)[0]
                    if _heap(cam_ptr):
                        cam_buf = session.read(
                            cam_ptr,
                            _PM_CAMERA_READ_LEN,
                            pm_addr + _PM_CAMERA_PTR,
                            cam_ptr,
                            _PM_CAMERA_READ_LEN,
                        )
                        if not isinstance(cam_buf, (bytes, bytearray)) or len(cam_buf) <= _PM_CAMERA_SIDE:
                            return None
                        side_byte = cam_buf[_PM_CAMERA_SIDE]
                        if side_byte in (0, 1):
                            planet_side = side_byte

                    # Extended read-only telemetry (each isolated fail-soft; PacketAnchorChanged propagates).
                    mapped_body_ids: set[int] = set()
                    try:
                        native_coverage, native_mapped, probe_impacts, mapped_body_ids = _read_probe_body_map(
                            session, pm_addr, pm_buf, target_body_id,
                        )
                    except (NativeReadError, ValueError, struct.error, IndexError) as exc:
                        if isinstance(exc, PacketAnchorChanged):
                            raise
                        native_coverage, native_mapped, probe_impacts, mapped_body_ids = (None, False, (), set())

                    try:
                        cam_xform_ptr = struct.unpack_from('<Q', pm_buf, _PM_CAMERA_XFORM_PTR)[0]
                        camera_axes = _read_camera_axes(
                            session,
                            cam_xform_ptr,
                            pm_addr + _PM_CAMERA_XFORM_PTR,
                            module_base=base,
                            cam_vt_rva=recipe.camera_vtable_rva,
                        )
                    except (NativeReadError, ValueError, struct.error, IndexError) as exc:
                        if isinstance(exc, PacketAnchorChanged):
                            raise
                        camera_axes = None

                    own_pos: Vec3 | None = None
                    try:
                        own_xform_ptr = struct.unpack_from('<Q', pm_buf, _PM_OWN_XFORM_PTR)[0]
                        own_pose = _read_own_xform_local(
                            session,
                            own_xform_ptr,
                            pm_addr + _PM_OWN_XFORM_PTR,
                            module_base=base,
                            dyn_vt_rva=recipe.xform_dynamic_vtable_rva,
                        )
                        if own_pose is not None:
                            own_pos, ship_axes = own_pose
                    except (NativeReadError, ValueError, struct.error, IndexError) as exc:
                        if isinstance(exc, PacketAnchorChanged):
                            raise
                        own_pos, ship_axes = (None, None)

                    if target_body_id is not None:
                        try:
                            planet_frame, pending_cache = _read_planet_frame(
                                session,
                                build_id=session.build_id,
                                module_base=base,
                                recipe=recipe,
                                pm_addr=pm_addr,
                                pm_buf=pm_buf,
                                target_body_id=target_body_id,
                                own_pos=own_pos,
                                mapped_body_ids=mapped_body_ids,
                                cache=cache,
                            )
                        except (NativeReadError, ValueError, struct.error, IndexError) as exc:
                            if isinstance(exc, PacketAnchorChanged):
                                raise
                            planet_frame = None
                            pending_cache = None

        snapshot_fields = {
            'active': True,
            'target_body_id': target_body_id,
            'has_target': has_target,
            'ui_visible': ui_visible,
            'active_filter_idx': active_filter_idx,
            'filter_initialized': filter_initialized,
            'probe_mgr_slot': pm_slot,
            'remaining_probes': remaining_probes,
            'total_probes': total_probes,
            'is_ring': is_ring,
            'max_launch_speed_m_s': max_launch_speed,
            'planet_side': planet_side,
            'active_probes_count': active_probes_count,
            'native_coverage': native_coverage,
            'native_mapped': native_mapped,
            'probe_impacts': probe_impacts,
            'camera_axes': camera_axes,
            'ship_axes': ship_axes,
            'planet_frame': planet_frame,
        }
        failed = False
    except (PacketAnchorChanged, NativeReadError, ValueError, struct.error, IndexError):
        return None
    finally:
        packet_end = _finish_packet(session, discard_only=failed)

    if failed or snapshot_fields is None:
        return None
    if not isinstance(packet_end, dict) or packet_end.get('validated') is not True:
        return None
    if 'identity_and_file_verified_at_end' in packet_end and packet_end.get('identity_and_file_verified_at_end') is not True:
        return None
    if cache is not None and pending_cache is not None:
        cache.key, cache.body_rows, cache.ring_rows_by_parent = pending_cache
    return DssNativeSnapshot(**snapshot_fields)


__all__ = [
    'DssNativeSnapshot',
    'DssPlanetFrame',
    'DssProbeImpact',
    'DssRecipe',
    'DssRingGeometry',
    'DssSystemCache',
    'KNOWN_DSS_RECIPES_BY_BUILD',
    'decode_xor_float',
    'hash_star_system_address',
    'read_dss_native_state',
]
