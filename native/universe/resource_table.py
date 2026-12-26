"""Pure read-only reader for Frontier's Global Resource StringTable.

Verified from ``GlobalResourceNameLookup_0x54d5b0`` and live mineral decoding
on build 337337 (``0x5FEF0A8`` -> table header -> descending entry table ->
UTF-8 string at ``sp + 6``).
"""
from __future__ import annotations

import struct

from elite_access.native_client import NativeReadError
from native.datastore_bridge import _is_plausible_user_ptr
from native.menu_watch_probe import PacketAnchorChanged
from native.ship_state.constants import _rethrow_if_packet_dead

from .constants import (
    RES_ENTRY_STR_PREFIX_BYTES,
    RES_TABLE_BUF_CAP_OFF,
    RES_TABLE_BUF_START_OFF,
    RES_TABLE_COUNT_U16_OFF,
    RES_TABLE_HDR_SIZE,
    RES_TABLE_STRIDE_OFF,
    RES_TABLE_ST_BASE_OFF,
    UniverseBuildRecipe,
)


_MAX_RESOURCE_STR_BYTES = 64
_MAX_CACHE_ENTRIES = 1024


class ResourceStringTableReader:
    """Cached, fail-closed decoder for 16-bit Cobra global resource string IDs."""

    def __init__(self) -> None:
        self._table_key: tuple[int, int, int, int, int] | None = None
        self._cache: dict[int, str] = {}

    def invalidate(self) -> None:
        self._table_key = None
        self._cache.clear()

    def snapshot_state(self) -> tuple[tuple[int, int, int, int, int] | None, dict[int, str]]:
        """Capture cache state before an unvalidated watch packet for atomic rollback."""
        return (self._table_key, dict(self._cache))

    def restore_state(self, state: tuple[tuple[int, int, int, int, int] | None, dict[int, str]]) -> None:
        """Restore previously snapshotted cache state on packet validation failure or abort."""
        self._table_key = state[0]
        self._cache = dict(state[1])

    def _read_header(
        self,
        session,
        mb: int,
        recipe: UniverseBuildRecipe,
    ) -> tuple[int, int, int, int, int, int, bool] | None:
        """Read and validate the global string-table descriptor in an open packet."""
        ptr_rva = recipe.resource_string_table_ptr_rva
        try:
            raw_ptr = session.module_batch([(ptr_rva, 8)])[0]
            if len(raw_ptr) < 8:
                return None
            tbl_addr = struct.unpack('<Q', raw_ptr)[0]
            if not _is_plausible_user_ptr(tbl_addr):
                return None
            hdr = session.read(tbl_addr, RES_TABLE_HDR_SIZE, mb + ptr_rva, tbl_addr, 0x100)
            if len(hdr) < RES_TABLE_HDR_SIZE:
                return None
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        stride = struct.unpack_from('<Q', hdr, RES_TABLE_STRIDE_OFF)[0]
        buf_start = struct.unpack_from('<Q', hdr, RES_TABLE_BUF_START_OFF)[0]
        buf_cap = struct.unpack_from('<Q', hdr, RES_TABLE_BUF_CAP_OFF)[0]
        st_base = struct.unpack_from('<Q', hdr, RES_TABLE_ST_BASE_OFF)[0]
        count = struct.unpack_from('<H', hdr, RES_TABLE_COUNT_U16_OFF)[0]

        if not (8 <= stride <= 64):
            return None
        if not (_is_plausible_user_ptr(buf_start) and _is_plausible_user_ptr(st_base)):
            return None
        if not (0x1000 <= buf_cap <= 0x4000000) or count == 0:
            return None
        max_span = getattr(session, 'effective_max_owner_span', None)
        if isinstance(max_span, int) and max_span > 0 and buf_cap > max_span:
            return None
        if st_base < buf_start or st_base >= buf_start + buf_cap:
            return None

        key = (tbl_addr, stride, buf_start, buf_cap, st_base)
        table_changed = self._table_key is not None and self._table_key != key
        if self._table_key != key:
            self._table_key = key
            self._cache.clear()
        return (tbl_addr, int(stride), int(buf_start), int(buf_cap), int(st_base), int(count), table_changed)

    def resolve_ids_in_packet(
        self,
        session,
        *,
        mb: int,
        recipe: UniverseBuildRecipe,
        resource_ids: set[int] | list[int] | tuple[int, ...],
    ) -> dict[int, str]:
        """Decode a bounded set of 16-bit resource IDs inside an ALREADY-OPEN packet."""
        wanted = sorted({int(mid) for mid in resource_ids if 0 < int(mid) < 0xFFFF})
        if not wanted:
            return {}

        out: dict[int, str] = {}
        missing: list[int] = []
        for mid in wanted:
            cached = self._cache.get(mid)
            if cached is not None:
                out[mid] = cached
            else:
                missing.append(mid)

        if not missing:
            return out

        hdr_info = self._read_header(session, mb, recipe)
        if hdr_info is None:
            return out

        tbl_addr, stride, buf_start, buf_cap, st_base, count, table_changed = hdr_info
        if table_changed:
            # Table relocated mid-process: discard pre-relocation cache hits so all results stay coherent
            out.clear()
            to_fetch = wanted
        else:
            to_fetch = missing

        min_ep = st_base - (count - 1) * stride
        entry_owner_slot = tbl_addr + RES_TABLE_BUF_START_OFF

        for mid in to_fetch:
            ep = st_base - mid * stride
            if ep < min_ep or ep > st_base or ep < buf_start or ep + 8 > buf_start + buf_cap:
                continue
            try:
                raw_sp = session.read(ep, 8, entry_owner_slot, buf_start, buf_cap)
                if len(raw_sp) < 8:
                    continue
                sp = struct.unpack('<Q', raw_sp)[0]
                # Mirror 0x54d5f5: reject null, odd-tagged, or non-user pointers
                if not sp or (sp & 1) != 0 or not _is_plausible_user_ptr(sp):
                    continue
                raw_str = session.read(
                    sp + RES_ENTRY_STR_PREFIX_BYTES,
                    _MAX_RESOURCE_STR_BYTES,
                    ep,
                    sp,
                    _MAX_RESOURCE_STR_BYTES + RES_ENTRY_STR_PREFIX_BYTES + 16,
                )
            except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
                _rethrow_if_packet_dead(session, exc)
                continue

            nul = raw_str.find(b'\x00')
            payload = raw_str[:nul] if nul >= 0 else raw_str
            try:
                text = payload.decode('utf-8').strip()
            except UnicodeDecodeError:
                text = payload.decode('utf-8', errors='replace').strip()
            if not text:
                continue
            if len(self._cache) >= _MAX_CACHE_ENTRIES:
                self._cache.clear()
            self._cache[mid] = text
            out[mid] = text

        return out
