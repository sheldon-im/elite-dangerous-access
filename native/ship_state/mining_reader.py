"""1-hop read-only reader for ShipMiningComponent and DroneControlModuleComponent.

Verified live on EliteDangerous64.exe build 337337 (acfbf3b2...):
- ``ShipMiningComponent`` (pool ``0x604F540``, vt ``0x530DC00``, entity at ``+0x38``):
  prospected asteroid persist-ID vector at ``+0x410`` (cap u64), ``+0x420`` (count u64),
  ``+0x428`` (ptr to 16-byte ``(u64 pid_lo, u32 pid_hi, u32 pad)`` records).
- ``DroneControlModuleComponent`` (pool ``0x606E070``, vt ``0x53EC860``, elem ``0x4C0``):
  owned by the player's ``ModuleManager`` interface at ``comp + 0xF8`` (``sub + 0xA0``),
  matched against ``CockpitDataComponent + 0xBE8`` so NPC limpet controllers in the same
  slab are strictly excluded.
  - ``comp + 0x2AC`` (``sub + 0x254``): ``i32`` controller state code
  - ``comp + 0x2C8`` / ``+0x2D0`` (``sub + 0x270`` / ``+0x278``): supported mode array
    (count u64, ptr to ``0x48``-byte structs, ``+0x00`` u32 mode enum)
  - ``comp + 0x458`` (``sub + 0x400``): ``u32`` active deployed limpet count
  - ``comp + 0x2A0`` (``sub + 0x248``) -> ``+0x18`` -> ``+0x98`` -> ``+0x0C``: ``u32`` max active

Unknown builds fail closed (return ``None``).
"""
from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Any, Callable

from elite_access.native_client import NativeReadError
from native.datastore_bridge import _is_plausible_user_ptr, _read_chunked
from native.menu_watch_probe import PacketAnchorChanged
from native.ui_root import CobraComponentPoolSpec

from .constants import (
    DRONE_MODE_NAMES,
    _CDC_MODULE_MGR_OFF,
    _MM_IF_VT_BY_BUILD,
    _SUB_OFF,
    _rethrow_if_packet_dead,
)
from .views import LimpetControllerView, ShipMiningView


BUILD_337337 = 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'
BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'

_MAX_PROSPECTED_IDS = 512
_MAX_PROSPECTED_CAP = 4096
_MAX_DRONE_MODES = 8
_MAX_ACTIVE_LIMPETS = 32
_MAX_CONTROLLERS = 16
_MODE_STRUCT_STRIDE = 0x48


@dataclass(frozen=True)
class _MiningStructLayout:
    # ShipMiningComponent
    smc_read_size: int = 0x450
    smc_prospected_cap_off: int = 0x410
    smc_prospected_count_off: int = 0x420
    smc_prospected_ptr_off: int = 0x428
    # DroneControlModuleComponent
    dcm_read_size: int = 0x4B0
    dcm_owner_mm_off: int = _SUB_OFF + 0xA0       # 0xF8
    dcm_cfg_ptr_off: int = _SUB_OFF + 0x248       # 0x2A0
    dcm_state_off: int = _SUB_OFF + 0x254         # 0x2AC
    dcm_mode_count_off: int = _SUB_OFF + 0x270    # 0x2C8
    dcm_mode_ptr_off: int = _SUB_OFF + 0x278      # 0x2D0
    dcm_active_count_off: int = _SUB_OFF + 0x400  # 0x458
    dcm_cfg_hop1_off: int = 0x18
    dcm_cfg_hop2_off: int = 0x98
    dcm_cfg_max_off: int = 0x0C


_MINING_LAYOUT_BY_BUILD: dict[str, _MiningStructLayout] = {
    BUILD_337337: _MiningStructLayout(),
    BUILD_4502: _MiningStructLayout(),
}


def _resolve_player_mm_if(
    session,
    *,
    build_id: str,
    mb: int,
    resolved_slabs: dict[str, tuple[CobraComponentPoolSpec, int]],
    read_slab_size: Callable[[Any, int, CobraComponentPoolSpec, int], int],
    comp_slot_cache: dict[str, tuple[int, int]],
) -> int:
    """Resolve and vtable-verify the player's ModuleManager interface via CockpitDataComponent + 0xBE8."""
    expected_mm_vt_rva = _MM_IF_VT_BY_BUILD.get(str(build_id))
    entry = resolved_slabs.get('CockpitDataComponent')
    if expected_mm_vt_rva is None or entry is None:
        return 0
    cd_sp, cd_slab = entry
    if cd_sp.vtable_rva is None:
        return 0
    expected_cd_vt = mb + cd_sp.vtable_rva
    expected_mm_vt = mb + expected_mm_vt_rva
    cd_slot = mb + cd_sp.pool_rva + cd_sp.slab_offset

    def _verify_mm_at(cdc_inst: int, cdc_off: int) -> int:
        try:
            raw_mm = session.read(
                cdc_inst + _CDC_MODULE_MGR_OFF,
                8,
                cd_slot,
                cd_slab,
                cdc_off + _CDC_MODULE_MGR_OFF + 0x40,
            )
            if len(raw_mm) < 8:
                return 0
            mm_if = struct.unpack('<Q', raw_mm)[0]
            if not (_is_plausible_user_ptr(mm_if) and (mm_if & 7) == 0):
                return 0
            mm_vt_raw = session.read(mm_if, 8, cdc_inst + _CDC_MODULE_MGR_OFF, mm_if, 0x40)
            if len(mm_vt_raw) >= 8 and struct.unpack('<Q', mm_vt_raw)[0] == expected_mm_vt:
                return mm_if
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
        return 0

    # Fast path: cached CockpitDataComponent offset
    cached = comp_slot_cache.get('CockpitDataComponent')
    if cached is not None and cached[0] == cd_slab:
        c_off = cached[1]
        try:
            vt_raw = session.read(cd_slab + c_off, 8, cd_slot, cd_slab, c_off + 0x40)
            if len(vt_raw) >= 8 and struct.unpack('<Q', vt_raw)[0] == expected_cd_vt:
                mm_if = _verify_mm_at(cd_slab + c_off, c_off)
                if mm_if:
                    return mm_if
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)

    # Bounded slab scan for CockpitDataComponent
    slab_size = read_slab_size(session, mb, cd_sp, cd_slab)
    try:
        sbuf = _read_chunked(session, cd_slab, slab_size, cd_slot, cd_slab, slab_size + 0x200)
    except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
        return 0

    limit = len(sbuf) - (_CDC_MODULE_MGR_OFF + 8)
    for off in range(cd_sp.instance_offset, max(cd_sp.instance_offset, limit + 1), 8):
        if struct.unpack_from('<Q', sbuf, off)[0] != expected_cd_vt:
            continue
        mm_if = _verify_mm_at(cd_slab + off, off)
        if mm_if:
            comp_slot_cache['CockpitDataComponent'] = (cd_slab, off)
            return mm_if
    return 0


def _read_prospected_ids(
    session,
    smc_inst: int,
    smc_buf: bytes,
    layout: _MiningStructLayout,
) -> tuple[tuple[int, int], ...]:
    if len(smc_buf) < layout.smc_prospected_ptr_off + 8:
        return ()
    cap = struct.unpack_from('<Q', smc_buf, layout.smc_prospected_cap_off)[0]
    cnt = struct.unpack_from('<Q', smc_buf, layout.smc_prospected_count_off)[0]
    ptr = struct.unpack_from('<Q', smc_buf, layout.smc_prospected_ptr_off)[0]
    if cnt == 0 or cnt > _MAX_PROSPECTED_IDS or cap > _MAX_PROSPECTED_CAP or (cap > 0 and cnt > cap):
        return ()
    if not _is_plausible_user_ptr(ptr):
        return ()
    total_bytes = int(cnt) * 16
    try:
        arr = _read_chunked(
            session,
            ptr,
            total_bytes,
            smc_inst + layout.smc_prospected_ptr_off,
            ptr,
            total_bytes + 0x100,
        )
    except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
        return ()
    if len(arr) < total_bytes:
        return ()
    out: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for i in range(int(cnt)):
        pid_lo, pid_hi, _pad = struct.unpack_from('<QII', arr, i * 16)
        if pid_lo == 0 and pid_hi == 0:
            continue
        pair = (int(pid_lo), int(pid_hi))
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return tuple(out)


def _read_controller_max_active(
    session,
    dcm_inst: int,
    dcm_buf: bytes,
    layout: _MiningStructLayout,
) -> int:
    p0 = struct.unpack_from('<Q', dcm_buf, layout.dcm_cfg_ptr_off)[0]
    if not _is_plausible_user_ptr(p0):
        return 0
    try:
        r1 = session.read(p0 + layout.dcm_cfg_hop1_off, 8, dcm_inst + layout.dcm_cfg_ptr_off, p0, 0x80)
        if len(r1) < 8:
            return 0
        p1 = struct.unpack('<Q', r1)[0]
        if not _is_plausible_user_ptr(p1):
            return 0
        r2 = session.read(p1 + layout.dcm_cfg_hop2_off, 8, p0 + layout.dcm_cfg_hop1_off, p1, 0x100)
        if len(r2) < 8:
            return 0
        p2 = struct.unpack('<Q', r2)[0]
        if not _is_plausible_user_ptr(p2):
            return 0
        r3 = session.read(p2 + layout.dcm_cfg_max_off, 4, p1 + layout.dcm_cfg_hop2_off, p2, 0x40)
        if len(r3) < 4:
            return 0
        val = struct.unpack('<I', r3)[0]
        return int(val) if val <= _MAX_ACTIVE_LIMPETS else 0
    except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
        return 0


def _read_controller_modes(
    session,
    dcm_inst: int,
    dcm_buf: bytes,
    layout: _MiningStructLayout,
) -> tuple[str, ...]:
    mode_cnt = struct.unpack_from('<Q', dcm_buf, layout.dcm_mode_count_off)[0]
    mode_ptr = struct.unpack_from('<Q', dcm_buf, layout.dcm_mode_ptr_off)[0]
    if not (1 <= mode_cnt <= _MAX_DRONE_MODES) or not _is_plausible_user_ptr(mode_ptr):
        return ()
    total_bytes = int(mode_cnt) * _MODE_STRUCT_STRIDE
    try:
        mbuf = _read_chunked(
            session,
            mode_ptr,
            total_bytes,
            dcm_inst + layout.dcm_mode_ptr_off,
            mode_ptr,
            total_bytes + 0x100,
        )
    except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
        return ()
    if len(mbuf) < total_bytes:
        return ()
    modes: list[str] = []
    for i in range(int(mode_cnt)):
        code = int(struct.unpack_from('<I', mbuf, i * _MODE_STRUCT_STRIDE)[0])
        name = DRONE_MODE_NAMES.get(code, f'mode_{code}')
        if name not in modes:
            modes.append(name)
    return tuple(modes)


def read_ship_mining_view_in_packet(
    session,
    *,
    build_id: str,
    mb: int,
    resolved_slabs: dict[str, tuple[CobraComponentPoolSpec, int]],
    _read_verified: Callable[[str, int], tuple[int, bytes] | None],
    _entity_matches: Callable[[bytes], bool],
    read_slab_size: Callable[[Any, int, CobraComponentPoolSpec, int], int],
    comp_slot_cache: dict[str, tuple[int, int]],
    null_slab_names: set[str] | frozenset[str] = frozenset(),
) -> ShipMiningView | None:
    """Read player's ShipMiningComponent + DroneControlModuleComponents inside an open watch packet."""
    layout = _MINING_LAYOUT_BY_BUILD.get(str(build_id))
    if layout is None:
        return None

    has_smc = False
    prospected_ids: tuple[tuple[int, int], ...] = ()
    smc = _read_verified('ShipMiningComponent', layout.smc_read_size)
    if smc is not None and _entity_matches(smc[1]):
        has_smc = True
        prospected_ids = _read_prospected_ids(session, smc[0], smc[1], layout)

    controllers: list[LimpetControllerView] = []
    scanned_dcm = False
    player_mm_if = _resolve_player_mm_if(
        session,
        build_id=build_id,
        mb=mb,
        resolved_slabs=resolved_slabs,
        read_slab_size=read_slab_size,
        comp_slot_cache=comp_slot_cache,
    )
    dcm_entry = resolved_slabs.get('DroneControlModuleComponent')
    if player_mm_if and dcm_entry is None and 'DroneControlModuleComponent' in null_slab_names:
        scanned_dcm = True
    elif player_mm_if and dcm_entry is not None:
        dcm_sp, dcm_slab = dcm_entry
        if dcm_sp.vtable_rva is not None:
            expected_dcm_vt = mb + dcm_sp.vtable_rva
            dcm_slot = mb + dcm_sp.pool_rva + dcm_sp.slab_offset
            slab_size = read_slab_size(session, mb, dcm_sp, dcm_slab)
            try:
                sbuf = _read_chunked(session, dcm_slab, slab_size, dcm_slot, dcm_slab, slab_size + 0x200)
                scanned_dcm = len(sbuf) >= slab_size
            except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
                _rethrow_if_packet_dead(session, exc)
                sbuf = b''
            if scanned_dcm:
                limit = len(sbuf) - layout.dcm_read_size
                for off in range(dcm_sp.instance_offset, max(dcm_sp.instance_offset, limit + 1), 8):
                    if struct.unpack_from('<Q', sbuf, off)[0] != expected_dcm_vt:
                        continue
                    cand = sbuf[off:off + layout.dcm_read_size]
                    if struct.unpack_from('<Q', cand, layout.dcm_owner_mm_off)[0] != player_mm_if:
                        continue
                    dcm_inst = dcm_slab + off
                    modes = _read_controller_modes(session, dcm_inst, cand, layout)
                    raw_active = struct.unpack_from('<I', cand, layout.dcm_active_count_off)[0]
                    active_count = int(raw_active) if raw_active <= _MAX_ACTIVE_LIMPETS else 0
                    max_active = _read_controller_max_active(session, dcm_inst, cand, layout)
                    state_code = int(struct.unpack_from('<i', cand, layout.dcm_state_off)[0])
                    controllers.append(
                        LimpetControllerView(
                            modes=modes,
                            active_count=active_count,
                            max_active=max_active,
                            state_code=state_code,
                        )
                    )
                    if len(controllers) >= _MAX_CONTROLLERS:
                        break

    if not has_smc and not scanned_dcm:
        return None
    controllers.sort(key=lambda c: (c.modes, -c.max_active, -c.active_count))
    return ShipMiningView(
        controllers=tuple(controllers),
        prospected_ids=prospected_ids,
        controllers_observed=scanned_dcm,
    )
