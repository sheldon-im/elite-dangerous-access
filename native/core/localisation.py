"""Pure read-only ReadProcessMemory bridge for Elite Dangerous Native Localisation Table.

Resolves Frontier ``$TokenName;`` and parameterized ``$Token:#param=val;``
strings directly from the live ``EliteDangerous64.exe`` OVL ``txt`` table
(179,167 localized entries on Odyssey 4.4.2.1), keeping native in-game wording
for whatever language the game is running in.

Verified layout on ``EliteDangerous64.exe`` (build ``ed5a8f8c...``):
- 1-hop ``.data`` anchor: ``lm = *(u64*)(module_base + 0x5F2C888)``,
  ``root_tbl = *(u64*)(lm + 0x48)``.
- OVL resource table dispatch (vtable slot 1 RVA):
  - ``0x6F4630``: Collection container (``+0x88 u32 count``, ``+0x90`` array of 32-byte entries, child ptr at ``+0x00``).
  - ``0x6F4540``: Wrapper (child ptr at ``+0x88``).
  - ``0x6F4550``: OVL archive (``+0xE0 n_types``, ``+0xE8 n_entries``, ``+0x138 entries_ptr``,
    ``+0xDC n_children``, ``+0x148 children_ptr``, ``+0x1C0 idx_ptr``, ``+0x218 buckets_ptr``,
    ``+0x2A0 parent_ovl``, ``+0x2B8 type_hashes_ptr``).
- ``'txt'`` bucket: sorted 12-byte index entries ``(u32 f0, u32 djb2_lower_hash, u32 f2)``.
- 40-byte entry at ``entries_ptr + (start + mid) * 40``: ``sptr = *(u64*)(entry + 8) & ~3``.
- Localized text at ``sptr``: ``[u32 byte_len][UTF-8 bytes]``.

Zero writes, zero injection, zero OCR; fail-closed on unknown builds.
"""
from __future__ import annotations

from dataclasses import dataclass
import struct

from native.core.profile_resolvers import resolve_localisation_profile, snapshot_baseline
from typing import Any

from elite_access.native_client import NativeReadError
from native.core.memory import _is_plausible_user_ptr, _packet_invalidated, _read_chunked
from native.core.frontier_tokens import (
    format_builtin_frontier_token as _format_builtin_token,
    format_frontier_number as _format_number,
    is_frontier_token_start,
    parse_frontier_token_at,
    resolve_frontier_text,
    substitute_frontier_params as _substitute_params,
)
from native.collector.batching import exec_read_batch_optional
from native.collector.packet_session import PacketAnchorChanged


def djb2_lower(text: str) -> int:
    """Frontier's exact case-insensitive DJB2 32-bit hash (signed char add)."""
    h = 5381
    for ch in text.encode('utf-8'):
        if 0x41 <= ch <= 0x5A:
            ch += 0x20
        c = ch if ch < 128 else ch - 256
        h = (h * 33 + c) & 0xFFFFFFFF
    return h


@dataclass(frozen=True)
class LocalisationBuildProfile:
    manager_ptr_rva: int
    root_table_offset: int
    collection_slot1_rva: int
    wrapper_slot1_rva: int
    ovl_slot1_rva: int


KNOWN_LOCALISATION_PROFILES_BY_BUILD: dict[str, LocalisationBuildProfile] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': LocalisationBuildProfile(
        manager_ptr_rva=0x5F2C888,
        root_table_offset=0x48,
        collection_slot1_rva=0x6F4630,
        wrapper_slot1_rva=0x6F4540,
        ovl_slot1_rva=0x6F4550,
    ),
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': LocalisationBuildProfile(
        manager_ptr_rva=0x5FF1F50,
        root_table_offset=0x48,
        collection_slot1_rva=0x6F7470,
        wrapper_slot1_rva=0x6F7380,
        ovl_slot1_rva=0x6F7390,
    ),
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': LocalisationBuildProfile(
        manager_ptr_rva=0x5FF1F50,
        root_table_offset=0x48,
        collection_slot1_rva=0x6F7510,
        wrapper_slot1_rva=0x6F7420,
        ovl_slot1_rva=0x6F7430,
    ),
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': LocalisationBuildProfile(
        manager_ptr_rva=0x5FF1F50,
        root_table_offset=0x48,
        collection_slot1_rva=0x6F74D0,
        wrapper_slot1_rva=0x6F73E0,
        ovl_slot1_rva=0x6F73F0,
    ),
}
_LOCALISATION_BASELINE = snapshot_baseline(KNOWN_LOCALISATION_PROFILES_BY_BUILD)


@dataclass(frozen=True)
class TxtOvlIndex:
    build_id: str
    pid: int
    creation: str
    module_base: int
    ovl_ptr: int
    entries_ptr: int
    entries_owner_slot: int
    entries_span: int
    start_idx: int
    count: int
    idx_bytes: bytes  # count * 12 bytes, sorted ascending by uint32 djb2_lower hash at +4


def _decode_utf8_cstr(raw_txt: bytes) -> str:
    nul = raw_txt.find(b'\x00')
    return (raw_txt[:nul] if nul >= 0 else raw_txt).decode('utf-8', errors='replace')


def _collect_frontier_token_keys(
    text: str,
    out: list[str],
    seen: set[str],
    *,
    max_depth: int,
) -> None:
    """Extract all closed, non-placeholder Frontier token keys matching ``resolve_frontier_text``."""
    def _scan_span(src: str, depth: int) -> None:
        if depth >= max_depth or '$' not in src:
            return
        i = 0
        n = len(src)
        while i < n:
            if src[i] == '$' and is_frontier_token_start(src, i):
                tok = parse_frontier_token_at(src, i)
                if tok is not None:
                    _scan_token(tok, depth + 1)
                    i = tok.end
                    continue
            i += 1

    def _scan_token(tok, depth: int) -> None:
        for _, raw_v in tok.params_raw:
            if '$' in raw_v:
                _scan_span(raw_v, depth + 1)
        if tok.inner_expr is not None:
            inner_tok = parse_frontier_token_at(tok.inner_expr, 0)
            if inner_tok is not None and len(inner_tok.raw) < len(tok.raw):
                _scan_token(inner_tok, depth + 1)
            return
        if not tok.closed or not tok.key or tok.key.startswith('#'):
            return
        ck = tok.key.strip().lower()
        if ck and ck not in seen:
            seen.add(ck)
            out.append(tok.key)

    _scan_span(text, 0)


class NativeLocalisationBridge:
    """Session-cached read-only resolver for Frontier's in-RAM localisation table."""

    def __init__(self) -> None:
        self._index: TxtOvlIndex | None = None
        self._indices: tuple[TxtOvlIndex, ...] = ()
        self._text_cache: dict[str, str | None] = {}
        self._failed_load_packet: tuple[int, Any] | None = None
        self._failed_load_identity: tuple[str, int, str, int] | None = None

    def invalidate(self) -> None:
        self._index = None
        self._indices = ()
        self._text_cache.clear()
        self._failed_load_packet = None
        self._failed_load_identity = None

    def _profile(self, session, game: dict[str, Any]) -> tuple[str, LocalisationBuildProfile] | None:
        build_id = getattr(session, 'build_id', None) or game.get('build_id')
        if not isinstance(build_id, str):
            return None
        profile = resolve_localisation_profile(
            build_id,
            cls=LocalisationBuildProfile,
            legacy_map=KNOWN_LOCALISATION_PROFILES_BY_BUILD,
            baseline_map=_LOCALISATION_BASELINE,
        )
        if profile is None:
            return None
        return build_id, profile

    def ensure_loaded(self, session, game: dict[str, Any]) -> TxtOvlIndex | None:
        """Discover the main ``'txt'`` OVL and cache its sorted hash index once per session."""
        prof_pair = self._profile(session, game)
        pid = game.get('pid')
        creation = str(game.get('creation', ''))
        mb = getattr(session, 'module_base', None)
        if prof_pair is None or type(pid) is not int or not creation or not isinstance(mb, int) or mb <= 0:
            self.invalidate()
            return None
        build_id, profile = prof_pair

        if (
            self._index is not None
            and self._index.build_id == build_id
            and self._index.pid == pid
            and self._index.creation == creation
            and self._index.module_base == mb
        ):
            self._failed_load_packet = None
            self._failed_load_identity = None
            return self._index

        identity = (build_id, pid, creation, mb)
        packet_id = getattr(session, 'packet_id', None)
        pkt_key = (id(session), packet_id) if packet_id is not None else None
        if (
            pkt_key is not None
            and self._failed_load_packet == pkt_key
            and self._failed_load_identity == identity
        ):
            return None

        self.invalidate()
        lm_ptr = struct.unpack('<Q', session.module_batch([(profile.manager_ptr_rva, 8)])[0])[0]
        if not _is_plausible_user_ptr(lm_ptr):
            return None
        lm_data = session.read(lm_ptr, 0x80, mb + profile.manager_ptr_rva, lm_ptr, 0x100)
        root_tbl = struct.unpack_from('<Q', lm_data, profile.root_table_offset)[0]
        if not _is_plausible_user_ptr(root_tbl):
            return None

        txt_hash = djb2_lower('txt')
        vt_slot1_cache: dict[int, int] = {}

        mod_size = int(getattr(session, 'module_size', 0) or 0)
        max_rva = (mod_size - 16) if mod_size > 16 else (0x8000000 - 16)

        def get_slot1(vt_addr: int) -> int:
            if vt_addr not in vt_slot1_cache:
                rva = vt_addr - mb
                if 0 <= rva <= max_rva:
                    raw = session.module_batch([(rva, 16)])[0]
                    vt_slot1_cache[vt_addr] = struct.unpack_from('<Q', raw, 8)[0] - mb
                else:
                    vt_slot1_cache[vt_addr] = 0
            return vt_slot1_cache[vt_addr]

        candidates: list[dict[str, int]] = []
        visited: set[int] = set()

        def walk(ptr: int, owner_slot: int, depth: int = 0) -> None:
            if not _is_plausible_user_ptr(ptr) or ptr in visited or depth > 6:
                return
            visited.add(ptr)
            try:
                raw = session.read(ptr, 0x2C8, owner_slot, ptr, 0x2C8)
            except PacketAnchorChanged:
                if _packet_invalidated(session):
                    raise
                return
            except (NativeReadError, ValueError):
                if getattr(session, 'connection_failed', False):
                    raise
                return
            fn1 = get_slot1(struct.unpack_from('<Q', raw, 0)[0])
            if fn1 == profile.collection_slot1_rva:
                cnt = struct.unpack_from('<I', raw, 0x88)[0]
                arr = struct.unpack_from('<Q', raw, 0x90)[0]
                if 0 < cnt < 256 and _is_plausible_user_ptr(arr):
                    try:
                        abuf = _read_chunked(session, arr, cnt * 32, ptr + 0x90, arr, cnt * 32)
                    except PacketAnchorChanged:
                        if _packet_invalidated(session):
                            raise
                        return
                    except (NativeReadError, ValueError):
                        if getattr(session, 'connection_failed', False):
                            raise
                        return
                    for i in range(cnt):
                        if i * 32 + 8 > len(abuf):
                            break
                        cp = struct.unpack_from('<Q', abuf, i * 32)[0]
                        if cp:
                            walk(cp, arr + i * 32, depth + 1)
            elif fn1 == profile.wrapper_slot1_rva:
                cp = struct.unpack_from('<Q', raw, 0x88)[0]
                if cp:
                    walk(cp, ptr + 0x88, depth + 1)
            elif fn1 == profile.ovl_slot1_rva:
                state = struct.unpack_from('<I', raw, 0x18)[0]
                n_types = struct.unpack_from('<I', raw, 0xE0)[0]
                n_entries = struct.unpack_from('<I', raw, 0xE8)[0]
                th_ptr = struct.unpack_from('<Q', raw, 0x2B8)[0]
                if state == 4 and 0 < n_types < 256 and n_entries > 0 and _is_plausible_user_ptr(th_ptr):
                    try:
                        th_raw = session.read(th_ptr, n_types * 4, ptr + 0x2B8, th_ptr, n_types * 4)
                    except PacketAnchorChanged:
                        if _packet_invalidated(session):
                            raise
                        th_raw = b''
                    except (NativeReadError, ValueError):
                        if getattr(session, 'connection_failed', False):
                            raise
                        th_raw = b''
                    if len(th_raw) == n_types * 4:
                        th = struct.unpack(f'<{n_types}I', th_raw)
                        if txt_hash in th:
                            ti = th.index(txt_hash)
                            e_ptr = struct.unpack_from('<Q', raw, 0x138)[0]
                            i_ptr = struct.unpack_from('<Q', raw, 0x1C0)[0]
                            b_ptr = struct.unpack_from('<Q', raw, 0x218)[0]
                            if (
                                _is_plausible_user_ptr(e_ptr)
                                and _is_plausible_user_ptr(i_ptr)
                                and _is_plausible_user_ptr(b_ptr)
                            ):
                                candidates.append({
                                    'ptr': ptr,
                                    'ti': ti,
                                    'n_types': n_types,
                                    'n_entries': n_entries,
                                    'entries_ptr': e_ptr,
                                    'idx_ptr': i_ptr,
                                    'buckets_ptr': b_ptr,
                                })
                parent_ovl = struct.unpack_from('<Q', raw, 0x2A0)[0]
                if parent_ovl:
                    walk(parent_ovl, ptr + 0x2A0, depth + 1)
                n_ch = struct.unpack_from('<I', raw, 0xDC)[0]
                ch_ptr = struct.unpack_from('<Q', raw, 0x148)[0]
                if 0 < n_ch < 256 and _is_plausible_user_ptr(ch_ptr):
                    try:
                        cbuf = session.read(ch_ptr, n_ch * 8, ptr + 0x148, ch_ptr, n_ch * 8)
                    except PacketAnchorChanged:
                        if _packet_invalidated(session):
                            raise
                        return
                    except (NativeReadError, ValueError):
                        if getattr(session, 'connection_failed', False):
                            raise
                        return
                    for i in range(n_ch):
                        if i * 8 + 8 > len(cbuf):
                            break
                        cp = struct.unpack_from('<Q', cbuf, i * 8)[0]
                        if cp:
                            walk(cp, ch_ptr + i * 8, depth + 1)

        walk(root_tbl, lm_ptr + profile.root_table_offset, 0)
        if not candidates:
            if pkt_key is not None and getattr(session, 'packet_id', None) == packet_id:
                self._failed_load_packet = pkt_key
                self._failed_load_identity = identity
            return None

        # Index ALL loaded 'txt' OVL archives (sorted largest-first) so mission/DLC
        # string tables outside the single biggest archive are also resolved.
        candidates.sort(key=lambda c: c['n_entries'], reverse=True)
        max_span = int(getattr(session, 'effective_max_owner_span', 1048576))
        loaded_indices: list[TxtOvlIndex] = []
        seen_ovl_ptrs: set[int] = set()
        for cand in candidates:
            if cand['ptr'] in seen_ovl_ptrs:
                continue
            seen_ovl_ptrs.add(cand['ptr'])
            try:
                bbuf = _read_chunked(
                    session,
                    cand['buckets_ptr'],
                    cand['n_types'] * 24,
                    cand['ptr'] + 0x218,
                    cand['buckets_ptr'],
                    cand['n_types'] * 24,
                )
            except PacketAnchorChanged:
                if _packet_invalidated(session):
                    raise
                continue
            except (NativeReadError, ValueError):
                if getattr(session, 'connection_failed', False):
                    raise
                continue
            if len(bbuf) < (cand['ti'] + 1) * 24:
                continue
            _q0, _q8, start_i, cnt_i = struct.unpack_from('<QQII', bbuf, cand['ti'] * 24)
            if cnt_i == 0 or cnt_i > 1_000_000 or start_i + cnt_i > cand['n_entries']:
                continue

            idx_total_span = (start_i + cnt_i) * 12
            entries_total_span = cand['n_entries'] * 40
            if idx_total_span > max_span or entries_total_span > max_span:
                # Fail-safe partial cap if talking to an older 1 MB collector binary
                usable_cnt = max(0, (max_span // 12) - start_i)
                if usable_cnt <= 0:
                    continue
                cnt_i = min(cnt_i, usable_cnt)
                idx_total_span = (start_i + cnt_i) * 12
                entries_total_span = min(entries_total_span, max_span)

            try:
                idx_bytes = _read_chunked(
                    session,
                    cand['idx_ptr'] + start_i * 12,
                    cnt_i * 12,
                    cand['ptr'] + 0x1C0,
                    cand['idx_ptr'],
                    idx_total_span,
                )
            except PacketAnchorChanged:
                if _packet_invalidated(session):
                    raise
                continue
            except (NativeReadError, ValueError):
                if getattr(session, 'connection_failed', False):
                    raise
                continue
            if len(idx_bytes) != cnt_i * 12:
                continue

            loaded_indices.append(TxtOvlIndex(
                build_id=build_id,
                pid=pid,
                creation=creation,
                module_base=mb,
                ovl_ptr=cand['ptr'],
                entries_ptr=cand['entries_ptr'],
                entries_owner_slot=cand['ptr'] + 0x138,
                entries_span=entries_total_span,
                start_idx=int(start_i),
                count=int(cnt_i),
                idx_bytes=idx_bytes,
            ))

        if not loaded_indices:
            return None
        self._indices = tuple(loaded_indices)
        self._index = loaded_indices[0]
        self._failed_load_packet = None
        self._failed_load_identity = None
        return self._index

    def _binary_search_hash(self, index: TxtOvlIndex, target_hash: int) -> int | None:
        """Pure-Python O(log N) binary search over the cached 12-byte sorted index (0 IPC)."""
        buf = index.idx_bytes
        lo = 0
        hi = index.count - 1
        while lo <= hi:
            mid = (lo + hi) >> 1
            mh = struct.unpack_from('<I', buf, mid * 12 + 4)[0]
            if mh == target_hash:
                return index.start_idx + mid
            if mh < target_hash:
                lo = mid + 1
            else:
                hi = mid - 1
        return None

    def _find_entry(self, index: TxtOvlIndex, norm: str) -> tuple[TxtOvlIndex, int] | None:
        target_hash = djb2_lower(norm)
        for idx_tbl in (self._indices or (index,)):
            eidx = self._binary_search_hash(idx_tbl, target_hash)
            if eidx is not None and (eidx + 1) * 40 <= idx_tbl.entries_span:
                return idx_tbl, eidx
        return None

    def lookup_key(self, session, game: dict[str, Any], key: str) -> str | None:
        """Look up a single Frontier localisation key (without ``$`` / ``;``) from RAM."""
        norm = key.strip()
        if not norm:
            return None
        index = self.ensure_loaded(session, game)
        if index is None:
            return None
        cache_key = norm.lower()
        if cache_key in self._text_cache:
            return self._text_cache[cache_key]

        matched = self._find_entry(index, norm)
        if matched is None:
            self._text_cache[cache_key] = None
            return None
        index, eidx = matched

        try:
            eraw = session.read(
                index.entries_ptr + eidx * 40,
                40,
                index.entries_owner_slot,
                index.entries_ptr,
                index.entries_span,
            )
            raw_sptr = struct.unpack_from('<Q', eraw, 8)[0]
            if (raw_sptr & 3) != 0 or not _is_plausible_user_ptr(raw_sptr):
                self._text_cache[cache_key] = None
                return None
            page_rem = 4096 - (raw_sptr & 0xFFF)
            if page_rem < 4:
                self._text_cache[cache_key] = None
                return None
            probe_sz = min(256, page_rem)
            sb = session.read(raw_sptr, probe_sz, index.entries_ptr + eidx * 40 + 8, raw_sptr, max(probe_sz, 4096))
            if len(sb) < 4:
                return None
            slen = struct.unpack_from('<I', sb, 0)[0]
            if slen == 0:
                val = ''
            elif slen <= len(sb) - 4:
                val = _decode_utf8_cstr(sb[4:4 + slen])
            elif slen <= 4092:
                full = session.read(raw_sptr + 4, slen, index.entries_ptr + eidx * 40 + 8, raw_sptr, 4 + slen)
                val = _decode_utf8_cstr(full)
            else:
                val = None
            self._text_cache[cache_key] = val
            return val
        except PacketAnchorChanged:
            if _packet_invalidated(session):
                raise
            return None
        except (NativeReadError, ValueError):
            if getattr(session, 'connection_failed', False):
                raise
            return None

    def lookup_keys(self, session, game: dict[str, Any], keys) -> dict[str, str | None]:
        """Batch-look up Frontier localisation keys, returning a dict keyed by ``key.strip().lower()``."""
        index = self.ensure_loaded(session, game)
        if index is None:
            return {}
        res: dict[str, str | None] = {}
        missing: list[tuple[str, str]] = []
        seen: set[str] = set()
        for key in keys:
            if not isinstance(key, str):
                continue
            norm = key.strip()
            if not norm:
                continue
            ck = norm.lower()
            if ck in seen:
                continue
            seen.add(ck)
            if ck in self._text_cache:
                res[ck] = self._text_cache[ck]
            else:
                missing.append((ck, norm))
                res[ck] = None

        if not missing:
            return res
        if (
            not getattr(session, 'supports_read_batch', False)
            or not callable(getattr(session, 'read_batch', None))
            or len(missing) <= 1
        ):
            for ck, norm in missing:
                res[ck] = self.lookup_key(session, game, norm)
            return res

        pending_cache: dict[str, str | None] = {}
        sptr_items: list[tuple[str, int]] = []
        sptr_reqs: list[tuple[int, int, int, int, int]] = []
        for ck, norm in missing:
            matched = self._find_entry(index, norm)
            if matched is None:
                pending_cache[ck] = None
                continue
            idx_tbl, eidx = matched
            owner_slot = idx_tbl.entries_ptr + eidx * 40 + 8
            sptr_items.append((ck, owner_slot))
            sptr_reqs.append((
                owner_slot,
                8,
                idx_tbl.entries_owner_slot,
                idx_tbl.entries_ptr,
                idx_tbl.entries_span,
            ))

        if sptr_reqs:
            sptr_raws = exec_read_batch_optional(session, sptr_reqs)
            probe_items: list[tuple[str, int, int]] = []
            probe_reqs: list[tuple[int, int, int, int, int]] = []
            for (ck, owner_slot), sraw in zip(sptr_items, sptr_raws):
                if sraw is None or len(sraw) < 8:
                    continue
                raw_sptr = struct.unpack_from('<Q', sraw, 0)[0]
                if (raw_sptr & 3) != 0 or not _is_plausible_user_ptr(raw_sptr):
                    pending_cache[ck] = None
                    continue
                page_rem = 4096 - (raw_sptr & 0xFFF)
                if page_rem < 4:
                    pending_cache[ck] = None
                    continue
                probe_sz = min(256, page_rem)
                probe_items.append((ck, owner_slot, raw_sptr))
                probe_reqs.append((raw_sptr, probe_sz, owner_slot, raw_sptr, max(probe_sz, 4096)))

            if probe_reqs:
                probe_raws = exec_read_batch_optional(session, probe_reqs)
                overflow_items: list[str] = []
                overflow_reqs: list[tuple[int, int, int, int, int]] = []
                for (ck, owner_slot, raw_sptr), sb in zip(probe_items, probe_raws):
                    if sb is None or len(sb) < 4:
                        continue
                    slen = struct.unpack_from('<I', sb, 0)[0]
                    if slen == 0:
                        pending_cache[ck] = ''
                    elif slen <= len(sb) - 4:
                        pending_cache[ck] = _decode_utf8_cstr(sb[4:4 + slen])
                    elif slen <= 4092:
                        overflow_items.append(ck)
                        overflow_reqs.append((raw_sptr + 4, slen, owner_slot, raw_sptr, 4 + slen))
                    else:
                        pending_cache[ck] = None

                if overflow_reqs:
                    overflow_raws = exec_read_batch_optional(session, overflow_reqs)
                    for ck, req, full in zip(overflow_items, overflow_reqs, overflow_raws):
                        if full is None or len(full) < req[1]:
                            continue
                        pending_cache[ck] = _decode_utf8_cstr(full)

        if pending_cache:
            self._text_cache.update(pending_cache)
            res.update(pending_cache)
        return res

    def prefetch_texts(
        self,
        session,
        game: dict[str, Any],
        texts,
        *,
        max_depth: int = 6,
    ) -> None:
        """Batch-prefetch Frontier ``$Token;`` keys in ``texts`` and resolved nested templates."""
        if texts is None or max_depth <= 0:
            return
        frontier = [t for t in texts if isinstance(t, str) and '$' in t]
        if not frontier:
            return
        seen_keys: set[str] = set()
        for _ in range(max_depth):
            wave_keys: list[str] = []
            for src in frontier:
                _collect_frontier_token_keys(src, wave_keys, seen_keys, max_depth=max_depth)
            if not wave_keys:
                break
            resolved = self.lookup_keys(session, game, wave_keys)
            if not resolved:
                break
            frontier = [val for val in resolved.values() if isinstance(val, str) and '$' in val]
            if not frontier:
                break

    def resolve_text(
        self,
        session,
        game: dict[str, Any],
        text: str,
        *,
        max_depth: int = 6,
        drop_unresolved: bool = False,
    ) -> str:
        """Resolve all ``$Token;`` and nested ``$Token:#k=v;`` sequences via recursive parsing."""
        if not text or '$' not in text:
            return text
        return resolve_frontier_text(
            text,
            lambda key: self.lookup_key(session, game, key),
            drop_unresolved=drop_unresolved,
            max_depth=max_depth,
        )
