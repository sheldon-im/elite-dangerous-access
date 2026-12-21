"""Always-on 1-hop native reader for plotted galaxy routes via PlayerRouteManager.

Verified on ``EliteDangerous64.exe``:
- Build ``ed5a8f8c...`` (``pool_rva=0x5F95870``, ``vtable_rva=0x529E1C8``,
  ``+0x58`` interface ``vt=0x529E2F8``): Slot 0 sentinel at ``inst + 0x168``.
- Build ``b1e9c86c...`` (4.5.0.2, ``pool_rva=0x605BA70``, ``vtable_rva=0x5350588``,
  ``+0x58`` interface ``vt=0x53506C8``): Slot 0 sentinel shifted ``+0x18`` bytes
  to ``inst + 0x180`` (verified in ``0x26471D0``, ``0x2652610``, ``0x264B240``,
  ``0x264A1A0``, ``0x2630210``, and ``0x2676750``).
- Sentinel header (``0x20`` bytes relative to ``sentinel``):
  - ``+0x00``: ``u64 head_next`` (equals ``sentinel`` when no route is plotted)
  - ``+0x08``: ``u64 head_prev`` (equals ``sentinel`` when no route is plotted)
  - ``+0x10``: companion hash set base
  - ``+0x18``: ``u64 count`` (active hop count in the companion hash set)
- Each linked-list hop node (56 bytes, unchanged in 4.5.0.2 serializer ``0x268B853``):
  - ``+0x00``: ``u64 next``
  - ``+0x08``: ``u64 prev``
  - ``+0x10``: ``u64 system_address`` (64-bit Stellar Forge SystemAddress)
  - ``+0x18``: ``f32 x``, ``+0x1C``: ``f32 y``, ``+0x20``: ``f32 z`` (galactic coords offset by Sol origin ``(49985, 40985, 24105)``)
  - ``+0x28``: ``CobraRefString* star_system``
  - ``+0x30``: ``u32 star_class_enum`` (indexed into Frontier's 49-entry ``.data`` table)

Pure read-only ``ModuleWatchSession`` reads only; fail-closed on unknown or unverified builds or races.
"""
from __future__ import annotations

import logging
import math
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.datastore_bridge import _is_plausible_user_ptr
from native.menu_watch_probe import PacketAnchorChanged
from native.ship_state.constants import _rethrow_if_packet_dead
from native.ui_root import CobraComponentPoolSpec, CobraPoolRegistry

from .mission_reader import _read_exact_cobra_ref_string
from .models import RouteHop

KNOWN_ROUTE_POOLS_BY_BUILD: dict[str, tuple[CobraComponentPoolSpec, ...]] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': (
        CobraComponentPoolSpec('PlayerRouteManager', 0x5F95870, vtable_rva=0x529E1C8),
    ),
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': (
        CobraComponentPoolSpec('PlayerRouteManager', 0x605BA60, vtable_rva=0x53503C8),
    ),
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': (
        CobraComponentPoolSpec('PlayerRouteManager', 0x605BA60, vtable_rva=0x5350528),
    ),
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': (
        CobraComponentPoolSpec('PlayerRouteManager', 0x605BA70, vtable_rva=0x5350588),
    ),
}

# Verified directly from EliteDangerous64.exe .data StarClass string pointer table (indices 0..48).
STAR_CLASS_BY_ENUM: tuple[str, ...] = (
    'O', 'B', 'A', 'F', 'G', 'K', 'M', 'L', 'T', 'TTS',
    'AeBe', 'Y', 'W', 'WN', 'WNC', 'WC', 'WO', 'CS', 'C', 'CN',
    'CJ', 'CH', 'CHd', 'MS', 'S', 'D', 'DA', 'DAB', 'DAO', 'DAZ',
    'DAV', 'DB', 'DBZ', 'DBV', 'DO', 'DOV', 'DQ', 'DC', 'DCV', 'DX',
    'N', 'H', 'SupermassiveBlackHole', 'X', 'Nebula', 'RemnantNebula',
    'BigText', 'NoSystem', 'ERROR',
)

_LOGGER = logging.getLogger(__name__)

# Verified Slot-0 route linked-list sentinel offset from PlayerRouteManager instance base.
# Unverified historical or future builds fail closed rather than extrapolating offsets.
ROUTE_SENTINEL_OFFSET_BY_BUILD: dict[str, int] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': 0x168,
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': 0x180,
}


def route_sentinel_offset(build_id: str | None) -> int | None:
    """Return the verified Slot-0 sentinel offset on ``PlayerRouteManager`` for ``build_id``."""
    if not isinstance(build_id, str) or not build_id:
        return None
    off = ROUTE_SENTINEL_OFFSET_BY_BUILD.get(build_id)
    if type(off) is not int or off < 0:
        return None
    return off


_SOL_ORIGIN = (49985.0, 40985.0, 24105.0)
_ROUTE_HDR_SIZE = 0x20  # head_next(+0), head_prev(+8), companion_set(+16), count(+24)
_ROUTE_NODE_SIZE = 0x38
_MAX_ROUTE_HOPS = 128


def decode_star_class(enum_val: int) -> str:
    """Decode Frontier's native ``u32`` StarClass enum into canonical journal/UI label."""
    if 0 <= enum_val < len(STAR_CLASS_BY_ENUM):
        label = STAR_CLASS_BY_ENUM[enum_val]
        if label not in ('NoSystem', 'ERROR', 'BigText'):
            return label
    return ''


def decode_route_star_pos(gx: float, gy: float, gz: float) -> tuple[float, float, float] | None:
    """Convert raw galactic-grid float coords to Sol-centered Elite ``StarPos`` (ly)."""
    if not (math.isfinite(gx) and math.isfinite(gy) and math.isfinite(gz)):
        return None
    return (
        round(gx - _SOL_ORIGIN[0], 5),
        round(gy - _SOL_ORIGIN[1], 5),
        round(gz - _SOL_ORIGIN[2], 5),
    )


def build_route_hops_from_raw(
    raw_entries: list[tuple[str, int, tuple[float, float, float] | None, int]],
) -> tuple[RouteHop, ...]:
    """Convert raw ``(name, sys_addr, star_pos, star_class_enum)`` tuples into ``RouteHop``s."""
    out: list[RouteHop] = []
    prev_pos: tuple[float, float, float] | None = None
    for name, sys_addr, star_pos, sclass_enum in raw_entries:
        if not name:
            continue
        dist_ly: float | None = None
        if star_pos is not None:
            if prev_pos is not None:
                dx = star_pos[0] - prev_pos[0]
                dy = star_pos[1] - prev_pos[1]
                dz = star_pos[2] - prev_pos[2]
                dist_ly = round(math.sqrt(dx * dx + dy * dy + dz * dz), 2)
            prev_pos = star_pos
        out.append(RouteHop(
            star_system=name,
            star_class=decode_star_class(sclass_enum),
            distance_ly=dist_ly,
            system_address=(sys_addr if sys_addr > 0 else None),
            star_pos=star_pos,
        ))
    return tuple(out)


class NativeRouteReader:
    """1-hop pure read-only reader for plotted multi-hop routes via ``PlayerRouteManager``."""

    def __init__(
        self,
        pools_by_build: dict[str, tuple[CobraComponentPoolSpec, ...]] | None = None,
        sentinel_offsets_by_build: dict[str, int] | None = None,
    ) -> None:
        self._pools_by_build = (
            pools_by_build if pools_by_build is not None else KNOWN_ROUTE_POOLS_BY_BUILD
        )
        self._sentinel_offsets_by_build = (
            sentinel_offsets_by_build
            if sentinel_offsets_by_build is not None
            else ROUTE_SENTINEL_OFFSET_BY_BUILD
        )
        self.pool_registry = CobraPoolRegistry(self._pools_by_build)
        self._cache_key: tuple[int, int, int, int] | None = None
        self._cached_hops: tuple[RouteHop, ...] = ()
        self.last_reject_reason: str | None = None
        self.reject_count: int = 0
        self._logged_reject_keys: set[tuple[str, str]] = set()

    def invalidate(self) -> None:
        self.pool_registry.invalidate()
        self._cache_key = None
        self._cached_hops = ()
        self.last_reject_reason = None
        self.reject_count = 0

    def _sentinel_offset_for(self, build_id: str) -> int | None:
        off = self._sentinel_offsets_by_build.get(build_id)
        if type(off) is not int or off < 0:
            return None
        return off

    def _record_reject(self, build_id: str, reason: str, detail: str = '') -> None:
        self.last_reject_reason = reason
        self.reject_count += 1
        key = (build_id, reason)
        if key not in self._logged_reject_keys:
            self._logged_reject_keys.add(key)
            _LOGGER.warning(
                'NativeRouteReader rejected read (build=%s reason=%s%s)',
                build_id[:12],
                reason,
                f' {detail}' if detail else '',
            )

    def read_in_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        build_id: str,
    ) -> tuple[RouteHop, ...] | None:
        """Read all plotted route hops in an open collector packet."""
        specs = self._pools_by_build.get(build_id)
        if not specs:
            return None
        sentinel_off = self._sentinel_offset_for(build_id)
        if sentinel_off is None:
            self._record_reject(build_id, 'unsupported_sentinel_build')
            return None
        mb = getattr(session, 'module_base', None)
        if not isinstance(mb, int) or mb <= 0:
            return None
        active = self.pool_registry.resolve_active_components(
            session, game, names=('PlayerRouteManager',),
        )
        inst = active.get('PlayerRouteManager')
        if not inst:
            return None
        sp = specs[0]
        cached = self.pool_registry._slot_cache.get('PlayerRouteManager')
        slab = cached[0] if cached is not None else (inst - sp.instance_offset)
        owner_slot = mb + sp.pool_rva + sp.slab_offset
        sentinel = inst + sentinel_off

        try:
            hdr = session.read(
                sentinel,
                _ROUTE_HDR_SIZE,
                owner_slot,
                slab,
                (inst - slab) + sentinel_off + _ROUTE_HDR_SIZE + 0x40,
            )
            if len(hdr) < _ROUTE_HDR_SIZE:
                self._record_reject(build_id, 'short_header', f'len={len(hdr)}')
                return None
            head_next, head_prev, _unk, hop_count = struct.unpack('<QQQQ', hdr)
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        is_empty_circular = head_next == sentinel and head_prev == sentinel and hop_count == 0
        is_zeroed = head_next == 0 and head_prev == 0 and hop_count == 0
        if is_empty_circular or is_zeroed:
            self.last_reject_reason = None
            self._cache_key = (inst, head_next, head_prev, 0)
            self._cached_hops = ()
            return ()

        if (
            hop_count == 0
            or hop_count > _MAX_ROUTE_HOPS
            or head_next == sentinel
            or head_prev == sentinel
            or not _is_plausible_user_ptr(head_next)
            or not _is_plausible_user_ptr(head_prev)
        ):
            self._record_reject(
                build_id,
                'bad_header',
                f'off=0x{sentinel_off:x} next=0x{head_next:x} prev=0x{head_prev:x} count={hop_count}',
            )
            return None

        key = (inst, head_next, head_prev, hop_count)
        if self._cache_key == key:
            self.last_reject_reason = None
            return self._cached_hops

        raw_entries: list[tuple[str, int, tuple[float, float, float] | None, int]] = []
        seen: set[int] = set()
        cur = head_next
        cur_owner_slot = sentinel
        limit = min(int(hop_count) + 4, _MAX_ROUTE_HOPS)

        try:
            while cur and cur != sentinel and cur not in seen and len(raw_entries) < limit:
                if not _is_plausible_user_ptr(cur):
                    self._record_reject(build_id, 'bad_node_ptr', f'addr=0x{cur:x}')
                    return None
                seen.add(cur)
                nb = session.read(cur, _ROUTE_NODE_SIZE, cur_owner_slot, cur, _ROUTE_NODE_SIZE + 0x20)
                if len(nb) < _ROUTE_NODE_SIZE:
                    self._record_reject(build_id, 'short_node', f'addr=0x{cur:x} len={len(nb)}')
                    return None
                nxt, _prv, sys_addr, gx, gy, gz, _pad, name_ptr, sclass = struct.unpack_from(
                    '<QQQfffIQI', nb, 0,
                )
                name = ''
                if _is_plausible_user_ptr(name_ptr):
                    name = _read_exact_cobra_ref_string(session, cur + 0x28, name_ptr, max_len=160)
                    if not name:
                        # Transient hop-name read failure: fail closed without poisoning route cache.
                        self._record_reject(build_id, 'bad_hop_name', f'node=0x{cur:x}')
                        return None
                pos = decode_route_star_pos(gx, gy, gz)
                raw_entries.append((name, int(sys_addr), pos, int(sclass)))
                cur_owner_slot = cur
                cur = nxt
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        if cur != sentinel:
            # Torn list read mid-replot: fail closed for this tick without poisoning cache.
            self._record_reject(build_id, 'torn_list', f'entries={len(raw_entries)} count={hop_count}')
            return None

        hops = build_route_hops_from_raw(raw_entries)
        self.last_reject_reason = None
        self._cache_key = key
        self._cached_hops = hops
        return hops
