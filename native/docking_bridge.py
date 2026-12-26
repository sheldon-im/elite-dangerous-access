"""Pure read-only ReadProcessMemory bridge for manual station docking pad alignment.

Uses the verified ``DockingHudCtrl`` singleton -> dynamic ``ShipDockingComponent*``
chain (P0-2 live-verified on Coelho Station Pad 31 & Training Docking Pad 43):
- ``DockingHudCtrl``: unique 1-hit singleton in ``MEM_PRIVATE PAGE_READWRITE``
  - ``+0x48`` (uint64): ``ShipDockingComponent* comp`` (re-read every tick; rotates on respawn)
  - ``+0x19c`` (int32): ``mode`` (1 = ordinary flight, 2 = active pad hologram, 3 = docked)
- ``ShipDockingComponent``:
  - ``+0x4c0`` (int32): ``phase`` (5 = docked surface pad, 7 = docked hangar;
    ``IsAligned`` = ``(uint32)(phase - 4) <= 4`` i.e. ``4 <= phase <= 8``)
  - ``+0x59c`` (float32): ``orient_error`` (nose yaw/heading alignment float)
  - ``+0x5a0`` (float32): ``aux_metric`` (secondary alignment/speed float)
  - ``+0x5a8`` (float32[4]): ``(pad_x, pad_y, pad_z, pad_w)`` pad relative vector

Zero writes, zero injection, zero OCR; fail-closed on unknown builds or ambiguous hits.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import struct
import time
from typing import Any

from elite_access.native_client import NativeReadError
from native.current_menu_probe import number
from native.datastore_bridge import _packet_invalidated, _read_chunked
from native.menu_watch_probe import PacketAnchorChanged
from native.singleton_recipes import KNOWN_SINGLETON_VTABLES_BY_BUILD

# Verified native offsets for DockingHudCtrl and ShipDockingComponent.
CTRL_COMP_PTR_OFFSET = 0x48
CTRL_MODE_OFFSET = 0x19C
CTRL_FIELDS: tuple[tuple[int, int], ...] = (
    (CTRL_COMP_PTR_OFFSET, 8),
    (CTRL_MODE_OFFSET, 4),
)

COMP_PHASE_OFFSET = 0x4C0
COMP_ORIENT_OFFSET = 0x59C
COMP_AUX_OFFSET = 0x5A0
COMP_PAD_XYZ4_OFFSET = 0x5A8
COMP_REQUEST_GRANTED_OFFSET = 0x62C
COMP_FIELDS: tuple[tuple[int, int], ...] = (
    (COMP_PHASE_OFFSET, 4),
    (COMP_ORIENT_OFFSET, 4),
    (COMP_AUX_OFFSET, 4),
    (COMP_PAD_XYZ4_OFFSET, 16),
)
COMP_1HOP_FIELDS: tuple[tuple[int, int], ...] = (
    *COMP_FIELDS,
    (COMP_REQUEST_GRANTED_OFFSET, 4),
)

# Verified 1-hop Cobra `.data` pool descriptors:
# (pool_rva, slab_offset, first_inst_offset, sub_interface_offset, primary_vtable_rva)
# keyed by exact EliteDangerous64.exe SHA-256. Primary slot + 0x58 points directly to
# the ShipDockingComponent domain interface (vtable 0x5315d28), avoiding ~2s heap scans.
KNOWN_SHIP_DOCKING_POOLS_BY_BUILD: dict[str, tuple[int, int, int, int, int]] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': (0x5FAA2A0, 0x30, 0x80, 0x58, 0x5315BF8),
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': (0x6070620, 0x30, 0x80, 0x58, 0x53C84F8),
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': (0x6070620, 0x30, 0x80, 0x58, 0x53C8660),
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': (0x6070630, 0x30, 0x80, 0x58, 0x53C8710),
}
_SLAB_SIZE_HDR_OFFSET = 0x48
_MIN_SLAB_SCAN_BYTES = 0x1000
_MAX_SLAB_SCAN_BYTES = 0x10000
_COMP_ENTITY_OFFSET = 0x38
_COMP_MIN_STRIDE_TAIL = 0x690

MODE_FLIGHT = 1
MODE_PAD_ACTIVE = 2
MODE_DOCKED = 3

_USER_ADDR_MIN = 0x10000
_USER_ADDR_MAX = 1 << 47


def _is_plausible_user_ptr(addr: int) -> bool:
    return type(addr) is int and _USER_ADDR_MIN <= addr < _USER_ADDR_MAX


def _finite_float(value: float) -> float | None:
    return float(value) if math.isfinite(value) else None


def _is_aligned_phase(phase: int | None) -> bool:
    return phase is not None and 0 <= (phase - 4) <= 4


@dataclass(frozen=True)
class DockingPadSnapshot:
    """Immutable pure-RPM snapshot of station docking pad alignment telemetry."""

    mode: int
    active: bool
    docked_native: bool
    phase: int | None = None
    is_aligned: bool = False
    orient_error: float | None = None
    aux_metric: float | None = None
    pad_x: float | None = None
    pad_y: float | None = None
    pad_z: float | None = None
    pad_w: float | None = None
    ctrl_addr: int = 0
    comp_addr: int = 0

    def to_record(self) -> dict[str, Any]:
        return {
            'mode': self.mode,
            'active': self.active,
            'docked_native': self.docked_native,
            'phase': self.phase,
            'is_aligned': self.is_aligned,
            'orient_error': self.orient_error,
            'aux_metric': self.aux_metric,
            'pad_x': self.pad_x,
            'pad_y': self.pad_y,
            'pad_z': self.pad_z,
            'pad_w': self.pad_w,
            'ctrl_addr': hex(self.ctrl_addr) if self.ctrl_addr else '0x0',
            'comp_addr': hex(self.comp_addr) if self.comp_addr else '0x0',
        }


@dataclass
class DockingBridgeCache:
    """Per-process cache for the unique DockingHudCtrl singleton address and scan cooldown."""

    module_base: int | None = None
    ctrl_vtable_rva: int | None = None
    comp_vtable_rva: int | None = None
    ctrl_addr: int | None = None
    comp_addr_1hop: int | None = None
    comp_entity_1hop: int | None = None
    comp_slab_1hop: int | None = None
    last_scan_mono: float = -1e9
    scan_cooldown_s: float = 3.0
    pid: int | None = None
    creation: str | None = None
    build_id: str | None = None

    def invalidate_ctrl(self) -> None:
        self.ctrl_addr = None

    def invalidate_1hop(self) -> None:
        self.comp_addr_1hop = None
        self.comp_entity_1hop = None
        self.comp_slab_1hop = None

    def clear(self) -> None:
        self.module_base = None
        self.ctrl_vtable_rva = None
        self.comp_vtable_rva = None
        self.ctrl_addr = None
        self.comp_addr_1hop = None
        self.comp_entity_1hop = None
        self.comp_slab_1hop = None
        self.last_scan_mono = -1e9
        self.pid = None
        self.creation = None
        self.build_id = None


def _session_identity_matches(session: Any, game: dict[str, Any]) -> tuple[bool, str | None, int | None, str | None]:
    if session is None or not isinstance(game, dict):
        return False, None, None, None
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
        return False, None, None, None
    s_game = getattr(session, 'game', None)
    if not isinstance(s_game, dict):
        return False, None, None, None
    pid = game.get('pid')
    creation = game.get('creation')
    if creation is None:
        creation = game.get('creation_filetime')
    s_pid = s_game.get('pid')
    s_creation = s_game.get('creation')
    if s_creation is None:
        s_creation = s_game.get('creation_filetime')
    if pid is None or creation is None or s_pid != pid or str(s_creation) != str(creation):
        return False, None, None, None
    s_build = getattr(session, 'build_id', None)
    g_build = game.get('build_id')
    if g_build is not None and s_build is not None and g_build != s_build:
        return False, None, None, None
    build_id = s_build if isinstance(s_build, str) and s_build else (g_build if isinstance(g_build, str) else None)
    if not build_id:
        return False, None, None, None
    return True, build_id, int(pid), str(creation)


def _session_module_base(session: Any) -> int | None:
    raw = getattr(session, 'module_base', None)
    if raw is None:
        ident = getattr(session, 'identity', None)
        if isinstance(ident, dict):
            raw = ident.get('module_base')
    if raw is None:
        return None
    try:
        val = number(raw)
        return val if val > 0 else None
    except Exception:
        return None


_PAD_ACTIVE_MIN_DIST_M = 0.05
_PAD_ACTIVE_MAX_DIST_M = 120.0


def _pad_within_hologram_range(pad_xyz: tuple[float | None, float | None, float | None]) -> bool:
    px, py, pz = pad_xyz
    if px is None or py is None or pz is None:
        return False
    dist = math.sqrt(px * px + py * py + pz * pz)
    return _PAD_ACTIVE_MIN_DIST_M < dist <= _PAD_ACTIVE_MAX_DIST_M


def _derive_mode_from_component(
    phase: int,
    request_granted: bool,
    pad_xyz: tuple[float | None, float | None, float | None] = (None, None, None),
) -> int:
    if 5 <= phase <= 8:
        return MODE_DOCKED
    if phase == 4:
        return MODE_PAD_ACTIVE
    if phase in (2, 3) and _pad_within_hologram_range(pad_xyz):
        return MODE_PAD_ACTIVE
    if phase == 1 and request_granted and _pad_within_hologram_range(pad_xyz):
        return MODE_PAD_ACTIVE
    return MODE_FLIGHT


def _parse_docking_fields(comp_addr: int, comp_fields: dict[tuple[int, int], bytes]) -> DockingPadSnapshot:
    phase = struct.unpack('<i', comp_fields[(COMP_PHASE_OFFSET, 4)])[0]
    orient_raw = struct.unpack('<f', comp_fields[(COMP_ORIENT_OFFSET, 4)])[0]
    aux_raw = struct.unpack('<f', comp_fields[(COMP_AUX_OFFSET, 4)])[0]
    px, py, pz, pw = struct.unpack('<4f', comp_fields[(COMP_PAD_XYZ4_OFFSET, 16)])
    request_granted = struct.unpack('<i', comp_fields[(COMP_REQUEST_GRANTED_OFFSET, 4)])[0] == 1
    pad_x = _finite_float(px)
    pad_y = _finite_float(py)
    pad_z = _finite_float(pz)
    pad_w = _finite_float(pw)
    mode = _derive_mode_from_component(phase, request_granted, (pad_x, pad_y, pad_z))
    return DockingPadSnapshot(
        mode=mode,
        active=(mode == MODE_PAD_ACTIVE),
        docked_native=(mode == MODE_DOCKED),
        phase=phase,
        is_aligned=_is_aligned_phase(phase),
        orient_error=_finite_float(orient_raw),
        aux_metric=_finite_float(aux_raw),
        pad_x=pad_x,
        pad_y=pad_y,
        pad_z=pad_z,
        pad_w=pad_w,
        ctrl_addr=0,
        comp_addr=comp_addr,
    )


def read_docking_component_1hop(
    session: Any,
    *,
    build_id: str,
    comp_vt: int | None = None,
    player_ship_entity: int | None = None,
    cache: DockingBridgeCache | None = None,
    _slab_state: list[bool] | None = None,
) -> tuple[DockingPadSnapshot | None, bool]:
    """Read the player ship's ShipDockingComponent via 1-hop `.data` pool inside an OPEN packet.

    Returns ``(snapshot, slab_valid)``. When ``player_ship_entity`` is provided, scans the
    <=64KB slab (cached per entity) so NPC ships occupying slot 0 after star-system jumps
    never shadow the player's own ShipDockingComponent.
    """
    pool_spec = KNOWN_SHIP_DOCKING_POOLS_BY_BUILD.get(build_id)
    if pool_spec is None:
        return None, False
    module_batch = getattr(session, 'module_batch', None)
    if not callable(module_batch):
        return None, False
    mb = _session_module_base(session)
    if mb is None:
        return None, False
    if comp_vt is None:
        vtables = KNOWN_SINGLETON_VTABLES_BY_BUILD.get(build_id)
        comp_vt = vtables.get('ShipDockingComponent') if isinstance(vtables, dict) else None
    if type(comp_vt) is not int or comp_vt <= 0:
        return None, False
    pool_rva, slab_off, first_inst_off, sub_off, primary_vt_rva = pool_spec
    blobs = module_batch([(pool_rva + slab_off, 8)])
    if not blobs or len(blobs[0]) < 8:
        return None, False
    slab = struct.unpack('<Q', blobs[0][:8])[0]
    if not _is_plausible_user_ptr(slab):
        return None, False
    if _slab_state is not None:
        _slab_state[0] = True

    primary_vt_va = mb + primary_vt_rva
    comp_addr: int | None = None

    # 1. Fast path: cached player slot matching slab bounds and player_ship_entity
    if (
        cache is not None
        and cache.comp_addr_1hop
        and cache.comp_slab_1hop == slab
        and (not player_ship_entity or cache.comp_entity_1hop == player_ship_entity)
    ):
        cand_inst = cache.comp_addr_1hop - sub_off
        if slab <= cand_inst and cand_inst + 0x40 <= slab + _MAX_SLAB_SCAN_BYTES:
            try:
                hdr = session.read(cand_inst, 0x40, mb + pool_rva + slab_off, slab, _MAX_SLAB_SCAN_BYTES)
                if (
                    len(hdr) >= 0x40
                    and struct.unpack_from('<Q', hdr, 0)[0] == primary_vt_va
                    and (not player_ship_entity or struct.unpack_from('<Q', hdr, _COMP_ENTITY_OFFSET)[0] == player_ship_entity)
                ):
                    comp_addr = cache.comp_addr_1hop
            except PacketAnchorChanged:
                cache.invalidate_1hop()
                if _packet_invalidated(session):
                    raise
            except (NativeReadError, ValueError):
                cache.invalidate_1hop()
                if getattr(session, 'connection_failed', False):
                    raise
        else:
            cache.invalidate_1hop()

    # 2. Fast path: slot 0 when single-ship or matching player_ship_entity
    if comp_addr is None:
        slot0_inst = slab + first_inst_off
        try:
            s0 = session.read(slot0_inst, 0x40, mb + pool_rva + slab_off, slab, 0x200)
            if (
                len(s0) >= 0x40
                and struct.unpack_from('<Q', s0, 0)[0] == primary_vt_va
                and (not player_ship_entity or struct.unpack_from('<Q', s0, _COMP_ENTITY_OFFSET)[0] == player_ship_entity)
            ):
                comp_addr = slot0_inst + sub_off
        except PacketAnchorChanged:
            if _packet_invalidated(session):
                raise
        except (NativeReadError, ValueError):
            if getattr(session, 'connection_failed', False):
                raise

    # 3. Multi-slot slab scan (<=64KB, <0.4ms) when slot 0 is freed or owned by an NPC
    if comp_addr is None:
        slab_size = _MAX_SLAB_SCAN_BYTES
        try:
            shdr = session.read(slab, 0x50, mb + pool_rva + slab_off, slab, 0x200)
            if len(shdr) >= 0x50:
                raw_sz = struct.unpack_from('<Q', shdr, _SLAB_SIZE_HDR_OFFSET)[0]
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
        limit = len(slab_buf) - _COMP_MIN_STRIDE_TAIL
        for off in range(first_inst_off, max(first_inst_off, limit + 1), 8):
            if struct.unpack_from('<Q', slab_buf, off)[0] != primary_vt_va:
                continue
            if not player_ship_entity or struct.unpack_from('<Q', slab_buf, off + _COMP_ENTITY_OFFSET)[0] == player_ship_entity:
                comp_addr = slab + off + sub_off
                break
        if comp_addr is None:
            return None, True

    if comp_addr is None:
        return None, True

    comp_fields = session.object_fields(comp_addr, comp_vt, COMP_1HOP_FIELDS)
    if cache is not None:
        cache.comp_addr_1hop = comp_addr
        cache.comp_entity_1hop = player_ship_entity
        cache.comp_slab_1hop = slab
    return _parse_docking_fields(comp_addr, comp_fields), True


def _try_read_docking_1hop_standalone(
    session: Any,
    *,
    build_id: str,
    comp_vt: int,
    player_ship_entity: int | None = None,
    cache: DockingBridgeCache | None = None,
) -> tuple[DockingPadSnapshot | None, bool]:
    if getattr(session, 'closed', False) or getattr(session, 'connection_failed', False):
        return None, False
    if getattr(session, 'packet_id', None) is not None:
        return None, False
    packet_opened = False
    slab_state = [False]
    try:
        session.begin(48, 600, fast=True)
        packet_opened = True
        snap, slab_valid = read_docking_component_1hop(
            session,
            build_id=build_id,
            comp_vt=comp_vt,
            player_ship_entity=player_ship_entity,
            cache=cache,
            _slab_state=slab_state,
        )
        end_res = session.end_retry()
        packet_opened = False
        if isinstance(end_res, dict) and end_res.get('validated', True) is not True:
            if cache is not None:
                cache.invalidate_1hop()
            return None, slab_valid
        return snap, slab_valid
    except PacketAnchorChanged:
        if cache is not None:
            cache.invalidate_1hop()
        return None, True  # the packet was late or something moved, so try again next time and don't search
    except (NativeReadError, ValueError, KeyError, struct.error):
        if cache is not None:
            cache.invalidate_1hop()
        return None, slab_state[0]
    finally:
        if packet_opened and getattr(session, 'packet_id', None) is not None and not getattr(session, 'connection_failed', False):
            discard = getattr(session, 'discard', None)
            if callable(discard):
                try:
                    discard()
                except Exception:
                    pass


def read_docking_pad_state(
    session: Any,
    *,
    game: dict[str, Any],
    cache: DockingBridgeCache | None = None,
    read_component_when_inactive: bool = False,
    now_mono: float | None = None,
    player_ship_entity: int | None = None,
) -> DockingPadSnapshot | None:
    """Read current manual station docking pad alignment state via pure external RPM.

    Prefers the verified 1-hop ``ShipDockingComponent`` Cobra `.data` pool (<0.5ms,
    zero heap scan) when available, and falls back to the ``DockingHudCtrl`` singleton
    vtable scan only on builds or sessions without 1-hop pool support.
    """
    ok, build_id, pid, creation = _session_identity_matches(session, game)
    if not ok or build_id is None:
        return None
    has_1hop_pool = build_id in KNOWN_SHIP_DOCKING_POOLS_BY_BUILD and callable(getattr(session, 'module_batch', None))
    if not has_1hop_pool and not getattr(session, 'supports_vtable_scan', False):
        return None
    if getattr(session, 'packet_id', None) is not None:
        return None

    vtables = KNOWN_SINGLETON_VTABLES_BY_BUILD.get(build_id)
    if not isinstance(vtables, dict):
        return None
    ctrl_vt = vtables.get('DockingHudCtrl')
    comp_vt = vtables.get('ShipDockingComponent')
    if type(ctrl_vt) is not int or type(comp_vt) is not int or ctrl_vt <= 0 or comp_vt <= 0:
        return None

    state = cache if cache is not None else DockingBridgeCache()
    module_base = _session_module_base(session)
    if (state.pid != pid or state.creation != creation or state.build_id != build_id
            or state.module_base != module_base
            or state.ctrl_vtable_rva != ctrl_vt
            or state.comp_vtable_rva != comp_vt):
        state.ctrl_addr = None
        state.invalidate_1hop()
        state.last_scan_mono = -1e9
        state.pid = pid
        state.creation = creation
        state.build_id = build_id
        state.module_base = module_base
        state.ctrl_vtable_rva = ctrl_vt
        state.comp_vtable_rva = comp_vt

    if has_1hop_pool:
        direct, slab_valid = _try_read_docking_1hop_standalone(
            session,
            build_id=build_id,
            comp_vt=comp_vt,
            player_ship_entity=player_ship_entity,
            cache=state,
        )
        if direct is not None:
            return direct
        if slab_valid:
            # 1-hop slab is live and verified; never fall back to a 3-second heap scan.
            return None
        if not getattr(session, 'supports_vtable_scan', False):
            return None

    now = time.monotonic() if now_mono is None else float(now_mono)
    if state.ctrl_addr is None:
        if (now - state.last_scan_mono) < state.scan_cooldown_s:
            return None
        state.last_scan_mono = now
        try:
            hits = session.scan_vtable(ctrl_vt, max_hits=4, max_ms=3000)
        except (NativeReadError, ValueError):
            return None
        finally:
            state.last_scan_mono = time.monotonic() if now_mono is None else now
        if len(hits) != 1 or not _is_plausible_user_ptr(hits[0]):
            return None
        state.ctrl_addr = hits[0]

    ctrl_addr = state.ctrl_addr
    packet_opened = False
    ctrl_read_ok = False
    try:
        session.begin(16, 500, fast=True)
        packet_opened = True
        ctrl_fields = session.object_fields(ctrl_addr, ctrl_vt, CTRL_FIELDS)
        ctrl_read_ok = True
        comp_addr = struct.unpack('<Q', ctrl_fields[(CTRL_COMP_PTR_OFFSET, 8)])[0]
        mode = struct.unpack('<i', ctrl_fields[(CTRL_MODE_OFFSET, 4)])[0]

        phase: int | None = None
        orient_error: float | None = None
        aux_metric: float | None = None
        pad_x: float | None = None
        pad_y: float | None = None
        pad_z: float | None = None
        pad_w: float | None = None

        if _is_plausible_user_ptr(comp_addr) and (mode in (MODE_PAD_ACTIVE, MODE_DOCKED) or read_component_when_inactive):
            comp_fields = session.object_fields(comp_addr, comp_vt, COMP_FIELDS)
            phase = struct.unpack('<i', comp_fields[(COMP_PHASE_OFFSET, 4)])[0]
            orient_raw = struct.unpack('<f', comp_fields[(COMP_ORIENT_OFFSET, 4)])[0]
            aux_raw = struct.unpack('<f', comp_fields[(COMP_AUX_OFFSET, 4)])[0]
            px, py, pz, pw = struct.unpack('<4f', comp_fields[(COMP_PAD_XYZ4_OFFSET, 16)])
            orient_error = _finite_float(orient_raw)
            aux_metric = _finite_float(aux_raw)
            pad_x = _finite_float(px)
            pad_y = _finite_float(py)
            pad_z = _finite_float(pz)
            pad_w = _finite_float(pw)

        session.end_retry()
        packet_opened = False
    except PacketAnchorChanged as exc:
        packet_opened = False
        reason = getattr(exc, 'reason', str(exc))
        if 'object_vtable_mismatch' in str(reason) or (not ctrl_read_ok and 'read_failed_or_partial' in str(reason)):
            state.invalidate_ctrl()
        return None
    except (NativeReadError, ValueError, KeyError, struct.error) as exc:
        msg = str(exc)
        if 'object_vtable_mismatch' in msg or (not ctrl_read_ok and ('read_failed_or_partial' in msg or 'range_not_readable' in msg)):
            state.invalidate_ctrl()
        return None
    finally:
        if packet_opened and getattr(session, 'packet_id', None) is not None and not getattr(session, 'connection_failed', False):
            discard = getattr(session, 'discard', None)
            if callable(discard):
                try:
                    discard()
                except Exception:
                    pass

    return DockingPadSnapshot(
        mode=mode,
        active=(mode == MODE_PAD_ACTIVE),
        docked_native=(mode == MODE_DOCKED),
        phase=phase,
        is_aligned=_is_aligned_phase(phase),
        orient_error=orient_error,
        aux_metric=aux_metric,
        pad_x=pad_x,
        pad_y=pad_y,
        pad_z=pad_z,
        pad_w=pad_w,
        ctrl_addr=ctrl_addr,
        comp_addr=comp_addr if _is_plausible_user_ptr(comp_addr) else 0,
    )
