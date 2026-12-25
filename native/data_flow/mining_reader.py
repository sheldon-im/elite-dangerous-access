"""1-hop read-only native reader for RefineryModule and PlayerResourceIgnoreListComponent.

Verified live on EliteDangerous64.exe build 337337 (acfbf3b2...):
- ``RefineryModule`` (pool ``0x607FB20``, vt ``0x540EDA0``, elem ``0x340``):
  owned by the player's ``ModuleManager`` interface at ``comp + 0xB8`` (``sub + 0x60``),
  matched against ``CockpitDataComponent + 0xBE8`` so NPC refineries in the same slab are
  strictly excluded.
  - ``sub + 0x1A0`` (``comp + 0x1F8``): hopper vector (``+0x10`` count u64, ``+0x18`` ptr, stride ``0x10``)
  - ``sub + 0x27C`` (``comp + 0x2D4``): u8 buffer selector (``switch_27c``)
  - unallocated vector: ``sub + 0x1C8`` if ``switch_27c != 0`` else ``sub + 0x208``
  - bins vector: ``sub + 0x1E8`` if ``switch_27c != 0`` else ``sub + 0x230``
    (``+0x00`` cap u64, ``+0x10`` count u64, ``+0x18`` ptr, stride ``0x10``)
  - each ``0x10``-byte slot: ``+0x00`` ``ResourceItemDesc*`` (0 = empty), ``+0x08`` u8 fill% (0..100)
  - ``ResourceItemDesc`` name: ``*(u64*)(desc + 0x08)`` ``CobraRefString*`` canonical symbol
    with fallback to ``*(u64*)(desc + 0x98)`` (stripping ``$..._name;``).
- ``PlayerResourceIgnoreListComponent`` (pool ``0x605C4B0``, vt ``0x5354FA0``, elem ``0x240``):
  Cobra bitset hash-set at ``comp + 0x108`` (count u64), ``+0x110`` (cap u64), ``+0x118`` (buf ptr),
  bitset size ``((cap + 63) // 64) * 8``, element stride 8 bytes (``ResourceItemDesc*``).

Unknown builds fail closed (return ``(None, None)``).
"""
from __future__ import annotations

import re
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.datastore_bridge import _is_plausible_user_ptr, _read_chunked
from native.menu_watch_probe import PacketAnchorChanged
from native.ship_state.constants import (
    _CDC_MODULE_MGR_OFF,
    _MM_IF_VT_BY_BUILD,
    _SLAB_SIZE_HDR_OFFSET,
    _SUB_OFF,
    _read_cobra_ref_string,
    _rethrow_if_packet_dead,
)
from native.ui_root import CobraComponentPoolSpec, CobraPoolRegistry

from .models import RefineryBinView, RefineryView, ResourceIgnoreListView


BUILD_337337 = 'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd'
BUILD_4502 = 'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae'

KNOWN_MINING_DATA_POOLS_BY_BUILD: dict[str, tuple[CobraComponentPoolSpec, ...]] = {
    BUILD_337337: (
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0C0, vtable_rva=0x53E9660),
        CobraComponentPoolSpec('RefineryModule', 0x607FB20, vtable_rva=0x540EDA0),
        CobraComponentPoolSpec('PlayerResourceIgnoreListComponent', 0x605C4B0, vtable_rva=0x5354FA0),
    ),
    # Patch 4.5.0.2 — statically verified against EliteDangerous64.exe PE64 disassembly
    BUILD_4502: (
        CobraComponentPoolSpec('CockpitDataComponent', 0x606D0D0, vtable_rva=0x53E9958),
        CobraComponentPoolSpec('RefineryModule', 0x607FB30, vtable_rva=0x540F090),
        CobraComponentPoolSpec('PlayerResourceIgnoreListComponent', 0x605C4C0, vtable_rva=0x5355160),
    ),
}

_MIN_SLAB_BYTES = 0x1000
_MAX_SLAB_BYTES = 0x20000

_REF_READ_SIZE = 0x340
_REF_OWNER_MM_OFF = _SUB_OFF + 0x60         # 0xB8
_REF_HOPPER_VEC_OFF = _SUB_OFF + 0x1A0      # 0x1F8
_REF_UNALLOC_TRUE_OFF = _SUB_OFF + 0x1C8    # 0x220
_REF_UNALLOC_FALSE_OFF = _SUB_OFF + 0x208   # 0x260
_REF_BINS_TRUE_OFF = _SUB_OFF + 0x1E8       # 0x240
_REF_BINS_FALSE_OFF = _SUB_OFF + 0x230      # 0x288
_REF_SWITCH_27C_OFF = _SUB_OFF + 0x27C      # 0x2D4
_REF_SLOT_STRIDE = 0x10
_MAX_REFINERY_SLOTS = 16

_RES_DESC_READ_SIZE = 0xA8
_RES_DESC_SYM_PTR_OFF = 0x08
_RES_DESC_TOK_PTR_OFF = 0x98

_IGNORE_READ_SIZE = 0x130
_IGNORE_COUNT_OFF = 0x108
_IGNORE_CAP_OFF = 0x110
_IGNORE_BUF_OFF = 0x118
_MAX_IGNORE_COUNT = 512
_MAX_IGNORE_CAP = 2048

_RE_TOKEN_WRAP = re.compile(r'^\$|(?:_name)?;$')


def _clean_resource_name(raw: str) -> str:
    text = (raw or '').strip()
    if not text:
        return ''
    if text.startswith('$') or text.endswith(';'):
        text = _RE_TOKEN_WRAP.sub('', text).strip()
    return text


def _read_resource_desc_name(
    session,
    owner_slot: int,
    desc_ptr: int,
    cache: dict[int, str],
) -> str:
    if not (_is_plausible_user_ptr(desc_ptr) and (desc_ptr & 7) == 0):
        return ''
    cached = cache.get(desc_ptr)
    if cached is not None:
        return cached
    name = ''
    try:
        dbuf = session.read(desc_ptr, _RES_DESC_READ_SIZE, owner_slot, desc_ptr, 0x100)
        if len(dbuf) >= _RES_DESC_SYM_PTR_OFF + 8:
            sym_ptr = struct.unpack_from('<Q', dbuf, _RES_DESC_SYM_PTR_OFF)[0]
            if _is_plausible_user_ptr(sym_ptr) and (sym_ptr & 7) == 0:
                name = _clean_resource_name(
                    _read_cobra_ref_string(session, desc_ptr + _RES_DESC_SYM_PTR_OFF, sym_ptr, max_len=64)
                )
        if not name and len(dbuf) >= _RES_DESC_TOK_PTR_OFF + 8:
            tok_ptr = struct.unpack_from('<Q', dbuf, _RES_DESC_TOK_PTR_OFF)[0]
            if _is_plausible_user_ptr(tok_ptr) and (tok_ptr & 7) == 0:
                name = _clean_resource_name(
                    _read_cobra_ref_string(session, desc_ptr + _RES_DESC_TOK_PTR_OFF, tok_ptr, max_len=80)
                )
    except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
    cache[desc_ptr] = name
    return name


def _read_refinery_vector(
    session,
    ref_inst: int,
    ref_buf: bytes,
    vec_off: int,
    *,
    keep_empty: bool,
    desc_cache: dict[int, str],
) -> tuple[bool, int, tuple[RefineryBinView, ...]]:
    if len(ref_buf) < vec_off + 0x20:
        return False, 0, ()
    cap = struct.unpack_from('<Q', ref_buf, vec_off)[0]
    cnt = struct.unpack_from('<Q', ref_buf, vec_off + 0x10)[0]
    ptr = struct.unpack_from('<Q', ref_buf, vec_off + 0x18)[0]
    clean_cap = int(cap) if cap <= _MAX_REFINERY_SLOTS else 0
    if cnt == 0:
        return True, clean_cap, ()
    if cnt > _MAX_REFINERY_SLOTS or not _is_plausible_user_ptr(ptr):
        return False, clean_cap, ()
    total_bytes = int(cnt) * _REF_SLOT_STRIDE
    try:
        vbuf = _read_chunked(
            session,
            ptr,
            total_bytes,
            ref_inst + vec_off + 0x18,
            ptr,
            total_bytes + 0x80,
        )
    except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
        _rethrow_if_packet_dead(session, exc)
        return False, clean_cap, ()
    if len(vbuf) < total_bytes:
        return False, clean_cap, ()

    slots: list[RefineryBinView] = []
    non_null_descs = 0
    named_descs = 0
    for idx in range(int(cnt)):
        eo = idx * _REF_SLOT_STRIDE
        desc_ptr = struct.unpack_from('<Q', vbuf, eo)[0]
        raw_pct = vbuf[eo + 8]
        fill_pct = min(100, int(raw_pct)) if desc_ptr else 0
        if desc_ptr == 0:
            if keep_empty:
                slots.append(RefineryBinView(name='', fill_pct=0))
            continue
        non_null_descs += 1
        name = _read_resource_desc_name(session, ptr + eo, desc_ptr, desc_cache)
        if name:
            named_descs += 1
        if name or fill_pct > 0 or keep_empty:
            slots.append(RefineryBinView(name=name, fill_pct=fill_pct))
    if non_null_descs > 0 and named_descs == 0:
        return False, clean_cap, ()
    return True, clean_cap, tuple(slots)


class NativeMiningDataReader:
    """Pure read-only reader for player's RefineryModule and ResourceIgnoreList."""

    def __init__(
        self,
        pools_by_build: dict[str, tuple[CobraComponentPoolSpec, ...]] | None = None,
    ) -> None:
        self._pools_by_build = (
            pools_by_build if pools_by_build is not None else KNOWN_MINING_DATA_POOLS_BY_BUILD
        )
        self.pool_registry = CobraPoolRegistry(self._pools_by_build)

    def invalidate(self) -> None:
        self.pool_registry.invalidate()

    @staticmethod
    def _read_slab_bytes(
        session,
        mb: int,
        sp: CobraComponentPoolSpec,
    ) -> tuple[str, int, bytes]:
        """Return ``('empty', 0, b'')`` on null pool slab, ``('ok', slab, buf)`` on complete read, else ``('error', 0, b'')``."""
        slot_va = mb + sp.pool_rva + sp.slab_offset
        try:
            raw_slab = session.module_batch([(sp.pool_rva + sp.slab_offset, 8)])[0]
            if len(raw_slab) < 8:
                return 'error', 0, b''
            slab = struct.unpack('<Q', raw_slab)[0]
            if slab == 0:
                return 'empty', 0, b''
            if not _is_plausible_user_ptr(slab):
                return 'error', 0, b''
            hdr = session.read(slab, 0x50, slot_va, slab, 0x200)
            if len(hdr) < 0x50:
                return 'error', 0, b''
            raw_sz = struct.unpack_from('<Q', hdr, _SLAB_SIZE_HDR_OFFSET)[0]
            slab_size = int(raw_sz) if _MIN_SLAB_BYTES <= raw_sz <= _MAX_SLAB_BYTES else _MAX_SLAB_BYTES
            sbuf = _read_chunked(session, slab, slab_size, slot_va, slab, slab_size + 0x200)
            if len(sbuf) < slab_size:
                return 'error', 0, b''
            return 'ok', slab, sbuf
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return 'error', 0, b''

    def _resolve_player_mm_if(
        self,
        session,
        game: dict[str, Any],
        *,
        build_id: str,
        mb: int,
        specs_by_name: dict[str, CobraComponentPoolSpec],
    ) -> int:
        expected_mm_vt_rva = _MM_IF_VT_BY_BUILD.get(build_id)
        cdc_sp = specs_by_name.get('CockpitDataComponent')
        if expected_mm_vt_rva is None or cdc_sp is None:
            return 0
        active = self.pool_registry.resolve_active_components(
            session, game, names=('CockpitDataComponent',),
        )
        cdc_inst = active.get('CockpitDataComponent')
        if not cdc_inst:
            return 0
        cached_cdc = self.pool_registry._slot_cache.get('CockpitDataComponent')
        cdc_slab = cached_cdc[0] if cached_cdc is not None else (cdc_inst - cdc_sp.instance_offset)
        cdc_slot = mb + cdc_sp.pool_rva + cdc_sp.slab_offset
        try:
            raw_mm = session.read(
                cdc_inst + _CDC_MODULE_MGR_OFF,
                8,
                cdc_slot,
                cdc_slab,
                (cdc_inst - cdc_slab) + _CDC_MODULE_MGR_OFF + 0x40,
            )
            if len(raw_mm) < 8:
                return 0
            mm_if = struct.unpack('<Q', raw_mm)[0]
            if not (_is_plausible_user_ptr(mm_if) and (mm_if & 7) == 0):
                return 0
            vt_raw = session.read(mm_if, 8, cdc_inst + _CDC_MODULE_MGR_OFF, mm_if, 0x40)
            if len(vt_raw) >= 8 and struct.unpack('<Q', vt_raw)[0] == (mb + expected_mm_vt_rva):
                return mm_if
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
        return 0

    def _read_refinery_in_packet(
        self,
        session,
        *,
        mb: int,
        ref_sp: CobraComponentPoolSpec,
        player_mm_if: int,
        desc_cache: dict[int, str],
    ) -> RefineryView | None:
        if not player_mm_if or ref_sp.vtable_rva is None:
            return None
        state, slab, sbuf = self._read_slab_bytes(session, mb, ref_sp)
        if state == 'empty':
            return RefineryView(installed=False)
        if state != 'ok' or not slab or len(sbuf) < _REF_READ_SIZE:
            return None
        expected_vt = mb + ref_sp.vtable_rva
        limit = len(sbuf) - _REF_READ_SIZE
        for off in range(ref_sp.instance_offset, max(ref_sp.instance_offset, limit + 1), 8):
            if struct.unpack_from('<Q', sbuf, off)[0] != expected_vt:
                continue
            cand = sbuf[off:off + _REF_READ_SIZE]
            if struct.unpack_from('<Q', cand, _REF_OWNER_MM_OFF)[0] != player_mm_if:
                continue
            ref_inst = slab + off
            switch_27c = cand[_REF_SWITCH_27C_OFF] != 0
            h_ok, _hcap, hopper = _read_refinery_vector(
                session, ref_inst, cand, _REF_HOPPER_VEC_OFF, keep_empty=False, desc_cache=desc_cache,
            )
            unalloc_off = _REF_UNALLOC_TRUE_OFF if switch_27c else _REF_UNALLOC_FALSE_OFF
            u_ok, _ucap, unallocated = _read_refinery_vector(
                session, ref_inst, cand, unalloc_off, keep_empty=False, desc_cache=desc_cache,
            )
            bins_off = _REF_BINS_TRUE_OFF if switch_27c else _REF_BINS_FALSE_OFF
            b_ok, bcap, bins = _read_refinery_vector(
                session, ref_inst, cand, bins_off, keep_empty=True, desc_cache=desc_cache,
            )
            if not (h_ok and u_ok and b_ok):
                return None
            capacity = bcap if bcap > 0 else len(bins)
            return RefineryView(
                installed=True,
                capacity=capacity,
                bins=bins,
                hopper=hopper,
                unallocated=unallocated,
            )
        return RefineryView(installed=False)

    def _read_ignore_list_in_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        mb: int,
        ign_sp: CobraComponentPoolSpec,
        desc_cache: dict[int, str],
    ) -> ResourceIgnoreListView | None:
        active = self.pool_registry.resolve_active_components(
            session, game, names=('PlayerResourceIgnoreListComponent',),
        )
        ign_inst = active.get('PlayerResourceIgnoreListComponent')
        if not ign_inst:
            return None
        cached = self.pool_registry._slot_cache.get('PlayerResourceIgnoreListComponent')
        ign_slab = cached[0] if cached is not None else (ign_inst - ign_sp.instance_offset)
        ign_slot = mb + ign_sp.pool_rva + ign_sp.slab_offset
        try:
            ibuf = session.read(
                ign_inst,
                _IGNORE_READ_SIZE,
                ign_slot,
                ign_slab,
                (ign_inst - ign_slab) + _IGNORE_READ_SIZE + 0x80,
            )
            if len(ibuf) < _IGNORE_BUF_OFF + 8:
                return None
            cnt = struct.unpack_from('<Q', ibuf, _IGNORE_COUNT_OFF)[0]
            cap = struct.unpack_from('<Q', ibuf, _IGNORE_CAP_OFF)[0]
            buf_ptr = struct.unpack_from('<Q', ibuf, _IGNORE_BUF_OFF)[0]
            if cnt == 0:
                return ResourceIgnoreListView(ignored_resources=())
            if (
                cnt > _MAX_IGNORE_COUNT
                or not (1 <= cap <= _MAX_IGNORE_CAP)
                or (cap & (cap - 1)) != 0
                or not _is_plausible_user_ptr(buf_ptr)
            ):
                return None
            bitset_bytes = ((int(cap) + 63) // 64) * 8
            total_bytes = bitset_bytes + int(cap) * 8
            mbuf = _read_chunked(
                session,
                buf_ptr,
                total_bytes,
                ign_inst + _IGNORE_BUF_OFF,
                buf_ptr,
                total_bytes + 0x100,
            )
            if len(mbuf) < total_bytes:
                return None
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        names: set[str] = set()
        for bidx in range(int(cap)):
            word = struct.unpack_from('<Q', mbuf, (bidx >> 6) * 8)[0]
            if not ((word >> (bidx & 63)) & 1):
                continue
            eo = bitset_bytes + bidx * 8
            desc_ptr = struct.unpack_from('<Q', mbuf, eo)[0]
            nm = _read_resource_desc_name(session, buf_ptr + eo, desc_ptr, desc_cache)
            if nm:
                names.add(nm)
        if cnt > 0 and not names:
            return None
        return ResourceIgnoreListView(ignored_resources=tuple(sorted(names, key=str.lower)))

    def read_in_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        build_id: str,
    ) -> tuple[RefineryView | None, ResourceIgnoreListView | None]:
        """Read player's RefineryModule and ResourceIgnoreList inside an ALREADY-OPEN packet."""
        specs = self._pools_by_build.get(build_id)
        if not specs:
            return None, None
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            return None, None
        if not callable(getattr(session, 'module_batch', None)) or not callable(getattr(session, 'read', None)):
            return None, None
        specs_by_name = {sp.name: sp for sp in specs}
        desc_cache: dict[int, str] = {}

        player_mm_if = self._resolve_player_mm_if(
            session, game, build_id=build_id, mb=mb, specs_by_name=specs_by_name,
        )
        refinery: RefineryView | None = None
        ref_sp = specs_by_name.get('RefineryModule')
        if ref_sp is not None and player_mm_if:
            refinery = self._read_refinery_in_packet(
                session, mb=mb, ref_sp=ref_sp, player_mm_if=player_mm_if, desc_cache=desc_cache,
            )

        ignore_list: ResourceIgnoreListView | None = None
        ign_sp = specs_by_name.get('PlayerResourceIgnoreListComponent')
        if ign_sp is not None:
            ignore_list = self._read_ignore_list_in_packet(
                session, game, mb=mb, ign_sp=ign_sp, desc_cache=desc_cache,
            )

        return refinery, ignore_list
