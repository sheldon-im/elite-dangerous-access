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
from native.hubs.scaleform.resources import _finish_packet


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
_PM_REMAINING_PROBES = 0x4A0
_PM_MAX_LAUNCH_SPEED_XOR = 0x570
_PM_CAMERA_PTR = 0x608
_PM_CAMERA_SIDE = 0x24
_PM_CAMERA_READ_LEN = 0x30
_PM_ACTIVE_PROBES_COUNT = 0x638
_PM_TOTAL_PROBES = 0x774
_PM_IS_RING = 0x77D


def _heap(ptr: int) -> bool:
    return (ptr & 7) == 0 and 0x10000 <= ptr < _USER_LIMIT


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

    def to_record(self) -> dict[str, Any]:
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
        }


def read_dss_native_state(session: Any) -> DssNativeSnapshot | None:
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
    try:
        if getattr(session, 'supports_fast_packet', False) is True:
            session.begin(48, 600, fast=True)
        else:
            session.begin(48, 600)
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
    return DssNativeSnapshot(**snapshot_fields)


__all__ = [
    'DssNativeSnapshot',
    'DssRecipe',
    'KNOWN_DSS_RECIPES_BY_BUILD',
    'decode_xor_float',
    'read_dss_native_state',
]
