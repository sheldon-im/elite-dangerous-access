"""Low-frequency pure read-only reader for macro star-system topology.

Reads two verified Cobra singletons / entity components directly in RAM:
1. ``LocationTargetingSystem`` open-addressed bitset hash map -> live stars,
   planets, comets, planetary rings, asteroid belts, belt clusters, starports,
   outposts, fleet carriers, construction sites, megaships, surface ports,
   Resource Extraction Sites (RES), Nav Beacons, USS signals, and nearby systems.
2. ``StarSystemDataCache`` open-addressed bitset hash map -> system metadata
   (canonical name, galactic ``star_pos``, population, allegiance, government,
   economy) keyed by exact 64-bit Stellar Forge ``system_address``.
"""
from __future__ import annotations

import math
import re
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.datastore_bridge import _is_plausible_user_ptr, _read_chunked
from native.menu_watch_probe import PacketAnchorChanged
from native.ship_state.constants import _read_cobra_ref_string, _rethrow_if_packet_dead
from native.ui_root import CobraPoolRegistry

from . import constants as _c
from .constants import (
    UniverseBuildRecipe,
    classify_space_zone,
    sanitize_native_label,
    split_body_address,
)
from .models import (
    CelestialBodyView,
    MacroSystemView,
    NearbySystemView,
    RingBeltView,
    SignalSourceView,
    SpaceLocationView,
)


_MAX_LTS_MAP_CAP = 4096
_MAX_LTS_ENTRIES = 512
_MAX_SSDC_CAP = 1024

_RE_BELT_WORD = re.compile(r'\bbelt\b')
_RE_RING_WORD = re.compile(r'\bring\b')

_BODY_KIND_BY_TYPE: dict[int, str] = {
    _c.LT_TYPE_STAR: 'star',
    _c.LT_TYPE_LANDABLE_PLANET: 'landable_planet',
    _c.LT_TYPE_PLANET: 'planet',
    _c.LT_TYPE_COMET: 'comet',
}

_LOCATION_KIND_BY_TYPE: dict[int, str] = {
    _c.LT_TYPE_CORIOLIS_STARPORT: 'starport',
    _c.LT_TYPE_ORBIS_OCELLUS_STARPORT: 'starport',
    _c.LT_TYPE_STARPORT_GENERIC: 'starport',
    _c.LT_TYPE_OUTPOST: 'outpost',
    _c.LT_TYPE_INSTALLATION_OR_OUTPOST: 'outpost',
    _c.LT_TYPE_FLEET_CARRIER: 'fleet_carrier',
    _c.LT_TYPE_CONSTRUCTION_SITE: 'construction_site',
    _c.LT_TYPE_MEGASHIP: 'megaship',
    _c.LT_TYPE_SURFACE_PORT: 'surface_port',
    _c.LT_TYPE_SURFACE_SETTLEMENT: 'surface_port',
}

_SIGNAL_KIND_BY_TYPE: dict[int, str] = {
    _c.LT_TYPE_USS_SIGNAL: 'uss',
    _c.LT_TYPE_NAV_BEACON: 'nav_beacon',
    _c.LT_TYPE_RES_SITE: 'res_site',
}


def _bitset_byte_size(cap: int) -> int:
    """Return 64-bit word occupancy bitset byte count for power-of-2 capacity ``cap >= 1``."""
    return ((int(cap) + 63) // 64) * 8


def _clean_vec3_f64(x: float, y: float, z: float) -> tuple[float, float, float] | None:
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
        return None
    if x == 0.0 and y == 0.0 and z == 0.0:
        return None
    if max(abs(x), abs(y), abs(z)) > 1e18:
        return None
    return (float(x), float(y), float(z))


def _clean_radius_m(raw: float) -> float:
    if not math.isfinite(raw) or raw < 0.0 or raw > 1e15:
        return 0.0
    return round(float(raw), 1)


def _classify_ring_or_belt(name: str, type_code: int) -> str:
    if type_code == _c.LT_TYPE_BELT_CLUSTER:
        return 'belt_cluster'
    low = name.strip().lower()
    if low.endswith(' ring'):
        return 'planetary_ring'
    if low.endswith(' belt'):
        return 'asteroid_belt'
    if _RE_BELT_WORD.search(low):
        return 'asteroid_belt'
    if _RE_RING_WORD.search(low):
        return 'planetary_ring'
    return 'planetary_ring'


def _safe_ref_string(session, owner_slot: int, ptr: int, *, max_len: int = 128) -> str:
    if not (_is_plausible_user_ptr(ptr) and (ptr & 7) == 0):
        return ''
    try:
        raw = _read_cobra_ref_string(session, owner_slot, ptr, max_len=max_len)
    except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
        _rethrow_if_packet_dead(session, exc)
        return ''
    return sanitize_native_label(raw)


class MacroSystemReader:
    """Pure read-only reader for current star-system bodies, rings, stations, and signals."""

    def __init__(self) -> None:
        # (build_id, slab_addr, offset, entity_addr) for player's LocationTargetingSystem
        self._lts_slot_cache: tuple[str, int, int, int] | None = None
        # (build_id, ssdc_inst, system_address) -> metadata dict
        self._ssdc_meta_cache: dict[tuple[str, int, int], dict[str, Any]] = {}
        self._ssdc_registries: dict[str, CobraPoolRegistry] = {}

    def invalidate(self) -> None:
        self._lts_slot_cache = None
        self._ssdc_meta_cache.clear()
        for reg in self._ssdc_registries.values():
            reg.invalidate()
        self._ssdc_registries.clear()

    def snapshot_cache_state(self) -> tuple[Any, dict[tuple[str, int, int], dict[str, Any]], dict[str, dict[str, Any]]]:
        """Capture persistent caches (including SSDC pool slot caches) before an unvalidated packet."""
        reg_slots = {bid: dict(reg._slot_cache) for bid, reg in self._ssdc_registries.items()}
        return (self._lts_slot_cache, dict(self._ssdc_meta_cache), reg_slots)

    def restore_cache_state(self, state: tuple[Any, ...]) -> None:
        """Restore caches on packet validation failure or abort."""
        self._lts_slot_cache = state[0]
        self._ssdc_meta_cache = dict(state[1])
        reg_backup = state[2] if len(state) >= 3 else {}
        for bid in list(self._ssdc_registries.keys()):
            if bid not in reg_backup:
                self._ssdc_registries[bid].invalidate()
                del self._ssdc_registries[bid]
            else:
                self._ssdc_registries[bid]._slot_cache = dict(reg_backup[bid])

    def _get_ssdc_registry(self, recipe: UniverseBuildRecipe) -> CobraPoolRegistry:
        reg = self._ssdc_registries.get(recipe.build_id)
        if reg is None:
            reg = CobraPoolRegistry({recipe.build_id: (recipe.ssdc_pool,)})
            self._ssdc_registries[recipe.build_id] = reg
        return reg

    def _resolve_player_lts(
        self,
        session,
        *,
        mb: int,
        recipe: UniverseBuildRecipe,
        ship_entity_addr: int | None,
    ) -> tuple[int, int, bytes] | None:
        """Resolve player ship's active ``LocationTargetingSystem`` instance + bytes.

        Uses O(1) cached-slot fast path, falling back to a bounded single-slab scan
        matching ``ship_entity_addr`` (when supplied) or the sole populated map.
        """
        sp = recipe.lts_pool
        owner_slot = mb + sp.pool_rva + sp.slab_offset
        vt_target = mb + sp.vtable_rva

        try:
            raw_slab = session.module_batch([(sp.pool_rva + sp.slab_offset, 8)])[0]
            if len(raw_slab) < 8:
                return None
            slab = struct.unpack('<Q', raw_slab)[0]
            if not _is_plausible_user_ptr(slab):
                return None
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        def _has_valid_map(buf: bytes) -> bool:
            if len(buf) < recipe.lts_map_buf_off + 8:
                return False
            cnt = struct.unpack_from('<Q', buf, recipe.lts_map_count_off)[0]
            cap = struct.unpack_from('<Q', buf, recipe.lts_map_cap_off)[0]
            bp = struct.unpack_from('<Q', buf, recipe.lts_map_buf_off)[0]
            return (
                1 <= cnt <= _MAX_LTS_MAP_CAP
                and 1 <= cap <= _MAX_LTS_MAP_CAP
                and (cap & (cap - 1)) == 0
                and _is_plausible_user_ptr(bp)
            )

        # Fast path: re-validate cached (slab, off) in a single chunked read
        cached = self._lts_slot_cache
        if cached is not None and cached[0] == recipe.build_id and cached[1] == slab:
            off = cached[2]
            inst = slab + off
            try:
                buf = _read_chunked(
                    session,
                    inst,
                    _c.LTS_INST_READ_SIZE,
                    owner_slot,
                    slab,
                    off + _c.LTS_INST_READ_SIZE + 0x100,
                )
                if len(buf) >= _c.LTS_INST_READ_SIZE and struct.unpack_from('<Q', buf, 0)[0] == vt_target:
                    ent = struct.unpack_from('<Q', buf, _c.COMP_ENTITY_OFF)[0]
                    if (ship_entity_addr is None or ent == ship_entity_addr) and _has_valid_map(buf):
                        return (slab, inst, buf)
            except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
                _rethrow_if_packet_dead(session, exc)
            self._lts_slot_cache = None

        # Bounded slab scan
        try:
            hdr = session.read(slab, 0x50, owner_slot, slab, 0x200)
            slab_bytes = _c.MAX_SLAB_SCAN_BYTES
            if len(hdr) >= 0x50:
                raw_sz = struct.unpack_from('<Q', hdr, _c.SLAB_SIZE_HDR_OFF)[0]
                if _c.MIN_SLAB_SCAN_BYTES <= raw_sz <= _c.MAX_SLAB_SCAN_BYTES:
                    slab_bytes = int(raw_sz)
            sbuf = _read_chunked(session, slab, slab_bytes, owner_slot, slab, slab_bytes + 0x200)
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        fallback_match: tuple[int, int, int, bytes] | None = None
        limit = len(sbuf) - _c.LTS_INST_READ_SIZE
        for off in range(0x80, max(0x80, limit + 1), 8):
            if struct.unpack_from('<Q', sbuf, off)[0] != vt_target:
                continue
            cand = sbuf[off:off + _c.LTS_INST_READ_SIZE]
            if not _has_valid_map(cand):
                continue
            ent = struct.unpack_from('<Q', cand, _c.COMP_ENTITY_OFF)[0]
            if ship_entity_addr is not None and ent == ship_entity_addr:
                self._lts_slot_cache = (recipe.build_id, slab, off, int(ent))
                return (slab, slab + off, cand)
            if fallback_match is None:
                fallback_match = (slab, off, int(ent), cand)

        if fallback_match is not None and ship_entity_addr is None:
            f_slab, f_off, f_ent, f_buf = fallback_match
            self._lts_slot_cache = (recipe.build_id, f_slab, f_off, f_ent)
            return (f_slab, f_slab + f_off, f_buf)
        return None

    def _read_system_meta_from_cache(
        self,
        session,
        game: dict[str, Any],
        *,
        mb: int,
        recipe: UniverseBuildRecipe,
        system_address: int,
    ) -> dict[str, Any] | None:
        """Look up cached StarSystemMeta in ``StarSystemDataCache`` by ``system_address``."""
        if system_address <= 0:
            return None
        reg = self._get_ssdc_registry(recipe)
        active = reg.resolve_active_components(session, game, names=('StarSystemDataCache',))
        inst = active.get('StarSystemDataCache')
        if not inst:
            return None

        cache_key = (recipe.build_id, inst, system_address)
        cached = self._ssdc_meta_cache.get(cache_key)
        if cached is not None:
            return cached

        sp = recipe.ssdc_pool
        slot_info = reg._slot_cache.get('StarSystemDataCache')
        slab = slot_info[0] if slot_info is not None else (inst - sp.instance_offset)
        owner_slot = mb + sp.pool_rva + sp.slab_offset

        try:
            buf = _read_chunked(
                session,
                inst,
                _c.SSDC_READ_SIZE,
                owner_slot,
                slab,
                (inst - slab) + _c.SSDC_READ_SIZE + 0x100,
            )
            if len(buf) < recipe.ssdc_map_buf_off + 8:
                return None
            cnt = struct.unpack_from('<Q', buf, recipe.ssdc_map_count_off)[0]
            cap = struct.unpack_from('<Q', buf, recipe.ssdc_map_cap_off)[0]
            bptr = struct.unpack_from('<Q', buf, recipe.ssdc_map_buf_off)[0]
            if not (1 <= cnt <= _MAX_SSDC_CAP and 1 <= cap <= _MAX_SSDC_CAP):
                return None
            if (cap & (cap - 1)) != 0 or not _is_plausible_user_ptr(bptr):
                return None

            bitset_bytes = _bitset_byte_size(cap)
            table_bytes = bitset_bytes + cap * _c.SSDC_SLOT_STRIDE
            tbuf = _read_chunked(
                session,
                bptr,
                table_bytes,
                inst + recipe.ssdc_map_buf_off,
                bptr,
                table_bytes + 0x100,
            )
            if len(tbuf) < table_bytes:
                return None
        except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        expected_ss_vt = mb + recipe.star_system_vt_rva
        for bidx in range(cap):
            word = struct.unpack_from('<Q', tbuf, (bidx >> 6) * 8)[0]
            if not ((word >> (bidx & 63)) & 1):
                continue
            eo = bitset_bytes + bidx * _c.SSDC_SLOT_STRIDE
            key, ss_ptr, meta_ptr = struct.unpack_from('<QQQ', tbuf, eo)
            if key != system_address:
                continue
            if not (_is_plausible_user_ptr(ss_ptr) and _is_plausible_user_ptr(meta_ptr)):
                return None
            try:
                ss_vt_raw = session.read(ss_ptr, 8, bptr + eo + 8, ss_ptr, 0x40)
                if len(ss_vt_raw) < 8 or struct.unpack('<Q', ss_vt_raw)[0] != expected_ss_vt:
                    return None
                mbuf = session.read(meta_ptr, _c.SS_META_READ_SIZE, bptr + eo + 16, meta_ptr, 0x100)
                if len(mbuf) < _c.SS_META_READ_SIZE:
                    return None
            except (NativeReadError, PacketAnchorChanged, ValueError, struct.error) as exc:
                _rethrow_if_packet_dead(session, exc)
                return None

            name_ptr = struct.unpack_from('<Q', mbuf, _c.SS_META_NAME_PTR_OFF)[0]
            alleg_ptr = struct.unpack_from('<Q', mbuf, _c.SS_META_ALLEGIANCE_PTR_OFF)[0]
            gov_ptr = struct.unpack_from('<Q', mbuf, _c.SS_META_GOVERNMENT_PTR_OFF)[0]
            econ_ptr = struct.unpack_from('<Q', mbuf, _c.SS_META_ECONOMY_PTR_OFF)[0]
            name = _safe_ref_string(session, meta_ptr + _c.SS_META_NAME_PTR_OFF, name_ptr)
            sx, sy, sz = struct.unpack_from('<3f', mbuf, _c.SS_META_POS_F32_OFF)
            star_pos = (
                (round(float(sx), 3), round(float(sy), 3), round(float(sz), 3))
                if (math.isfinite(sx) and math.isfinite(sy) and math.isfinite(sz))
                else None
            )
            pop_raw = struct.unpack_from('<Q', mbuf, _c.SS_META_POPULATION_OFF)[0]
            population = int(pop_raw) if pop_raw < 10**14 else None
            allegiance = _safe_ref_string(session, meta_ptr + _c.SS_META_ALLEGIANCE_PTR_OFF, alleg_ptr, max_len=64)
            government = _safe_ref_string(session, meta_ptr + _c.SS_META_GOVERNMENT_PTR_OFF, gov_ptr, max_len=64)
            economy = _safe_ref_string(session, meta_ptr + _c.SS_META_ECONOMY_PTR_OFF, econ_ptr, max_len=64)

            meta = {
                'name': name,
                'star_pos': star_pos,
                'population': population,
                'allegiance': allegiance,
                'government': government,
                'economy': economy,
            }
            # Never permanently cache empty-name or transiently incomplete metadata reads
            had_transient_str_miss = any(
                _is_plausible_user_ptr(p) and (p & 7) == 0 and not val
                for p, val in ((alleg_ptr, allegiance), (gov_ptr, government), (econ_ptr, economy))
            )
            if name and not had_transient_str_miss:
                if len(self._ssdc_meta_cache) >= 32:
                    self._ssdc_meta_cache.clear()
                self._ssdc_meta_cache[cache_key] = meta
            return meta
        return None

    def read_in_packet(
        self,
        session,
        game: dict[str, Any],
        *,
        mb: int,
        recipe: UniverseBuildRecipe,
        ship_entity_addr: int | None = None,
        in_planetary_ring: bool = False,
        status_flags: int | None = None,
        fsd_state: str = '',
    ) -> MacroSystemView | None:
        """Read current star system bodies, rings, stations, signals, and metadata."""
        resolved = self._resolve_player_lts(
            session,
            mb=mb,
            recipe=recipe,
            ship_entity_addr=ship_entity_addr,
        )
        if resolved is None:
            return None
        _slab, lts_inst, lts_buf = resolved

        cnt = struct.unpack_from('<Q', lts_buf, recipe.lts_map_count_off)[0]
        cap = struct.unpack_from('<Q', lts_buf, recipe.lts_map_cap_off)[0]
        buf_ptr = struct.unpack_from('<Q', lts_buf, recipe.lts_map_buf_off)[0]
        bitset_bytes = _bitset_byte_size(cap)
        total_map_bytes = bitset_bytes + cap * 16
        if total_map_bytes > _c.MAX_SLAB_SCAN_BYTES:
            return None

        try:
            mbuf = _read_chunked(
                session,
                buf_ptr,
                total_map_bytes,
                lts_inst + recipe.lts_map_buf_off,
                buf_ptr,
                total_map_bytes + 0x200,
            )
            if len(mbuf) < total_map_bytes:
                return None
        except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
            _rethrow_if_packet_dead(session, exc)
            return None

        bodies: list[CelestialBodyView] = []
        rings_and_belts: list[RingBeltView] = []
        stations_and_ports: list[SpaceLocationView] = []
        signals_and_sites: list[SignalSourceView] = []
        nearby_systems: list[NearbySystemView] = []
        sys_addr_votes: dict[int, int] = {}
        primary_star_body_id: int | None = None
        primary_star_name = ''
        primary_star_sys_addr = 0
        inspected_count = 0
        decoded_count = 0

        for bidx in range(cap):
            if inspected_count >= _MAX_LTS_ENTRIES:
                break
            word = struct.unpack_from('<Q', mbuf, (bidx >> 6) * 8)[0]
            if not ((word >> (bidx & 63)) & 1):
                continue
            eo = bitset_bytes + bidx * 16
            _key_u64, lt_ptr = struct.unpack_from('<QQ', mbuf, eo)
            if not (_is_plausible_user_ptr(lt_ptr) and (lt_ptr & 7) == 0):
                continue
            # Bound ALL inspected buckets (including skipped entries) to stay strictly under packet command budget
            inspected_count += 1
            try:
                raw = session.read(lt_ptr, _c.LT_READ_SIZE, buf_ptr + eo + 8, lt_ptr, 0x240)
            except (NativeReadError, PacketAnchorChanged, ValueError) as exc:
                _rethrow_if_packet_dead(session, exc)
                continue
            if len(raw) < max(_c.LT_ID_OFF + 4, recipe.lt_type_off + 4):
                continue

            lt_id = int(struct.unpack_from('<i', raw, _c.LT_ID_OFF)[0])
            if lt_id < 0:
                continue
            lt_type = int(struct.unpack_from('<I', raw, recipe.lt_type_off)[0])
            body_addr = int(struct.unpack_from('<Q', raw, _c.LT_BODY_ADDR_OFF)[0])
            sys_addr, body_id = split_body_address(body_addr)
            px, py, pz = struct.unpack_from('<3d', raw, _c.LT_POS_F64_OFF)
            pos_m = _clean_vec3_f64(px, py, pz)
            rad_m = _clean_radius_m(struct.unpack_from('<d', raw, _c.LT_RADIUS_F64_OFF)[0])
            name_ptr = struct.unpack_from('<Q', raw, _c.LT_NAME_PTR_OFF)[0]
            name = _safe_ref_string(session, lt_ptr + _c.LT_NAME_PTR_OFF, name_ptr)
            if not name:
                continue
            decoded_count += 1

            if lt_type == _c.LT_TYPE_NEARBY_SYSTEM:
                nearby_systems.append(
                    NearbySystemView(target_id=lt_id, system_address=sys_addr, name=name)
                )
                continue

            if sys_addr > 0:
                sys_addr_votes[sys_addr] = sys_addr_votes.get(sys_addr, 0) + 1

            if lt_type in _BODY_KIND_BY_TYPE:
                kind = _BODY_KIND_BY_TYPE[lt_type]
                if lt_type == _c.LT_TYPE_STAR and (
                    primary_star_body_id is None
                    or body_id < primary_star_body_id
                    or (body_id == primary_star_body_id and name < primary_star_name)
                ):
                    primary_star_body_id = body_id
                    primary_star_name = name
                    primary_star_sys_addr = sys_addr
                dist_ls = (
                    round(math.sqrt(pos_m[0] ** 2 + pos_m[1] ** 2 + pos_m[2] ** 2) / _c.SPEED_OF_LIGHT_M_S, 2)
                    if pos_m is not None
                    else None
                )
                bodies.append(
                    CelestialBodyView(
                        target_id=lt_id,
                        body_id=body_id,
                        system_address=sys_addr,
                        name=name,
                        body_kind=kind,
                        type_code=lt_type,
                        radius_m=rad_m,
                        position_m=pos_m,
                        distance_ls=dist_ls,
                    )
                )
            elif lt_type in (_c.LT_TYPE_RING_OR_BELT, _c.LT_TYPE_BELT_CLUSTER):
                rings_and_belts.append(
                    RingBeltView(
                        target_id=lt_id,
                        body_id=body_id,
                        system_address=sys_addr,
                        name=name,
                        kind=_classify_ring_or_belt(name, lt_type),
                        type_code=lt_type,
                        radius_m=rad_m,
                        position_m=pos_m,
                    )
                )
            elif lt_type in _LOCATION_KIND_BY_TYPE:
                stations_and_ports.append(
                    SpaceLocationView(
                        target_id=lt_id,
                        body_id=body_id,
                        system_address=sys_addr,
                        name=name,
                        location_kind=_LOCATION_KIND_BY_TYPE[lt_type],
                        type_code=lt_type,
                        radius_m=rad_m,
                        position_m=pos_m,
                    )
                )
            elif lt_type in _SIGNAL_KIND_BY_TYPE:
                sub_ptr = struct.unpack_from('<Q', raw, _c.LT_SUBTYPE_PTR_OFF)[0]
                subtype = _safe_ref_string(session, lt_ptr + _c.LT_SUBTYPE_PTR_OFF, sub_ptr)
                signals_and_sites.append(
                    SignalSourceView(
                        target_id=lt_id,
                        parent_body_id=body_id,
                        system_address=sys_addr,
                        name=name,
                        signal_kind=_SIGNAL_KIND_BY_TYPE[lt_type],
                        subtype_token=subtype,
                        type_code=lt_type,
                        radius_m=rad_m,
                        position_m=pos_m,
                    )
                )

        if cnt > 0 and decoded_count == 0:
            # All LocationTarget reads failed transiently: fail closed instead of emitting empty topology
            return None

        # Determine authoritative active system_address (primary star preferred, else mode of votes)
        active_sys_addr = primary_star_sys_addr
        if active_sys_addr <= 0 and sys_addr_votes:
            active_sys_addr = max(sys_addr_votes.items(), key=lambda kv: kv[1])[0]

        meta = self._read_system_meta_from_cache(
            session,
            game,
            mb=mb,
            recipe=recipe,
            system_address=active_sys_addr,
        )

        star_system_name = (meta.get('name') if meta else '') or primary_star_name
        bodies.sort(key=lambda b: (b.body_id, b.type_code, b.name))
        rings_and_belts.sort(key=lambda r: (r.body_id, r.name))
        stations_and_ports.sort(key=lambda s: (s.location_kind, s.name))
        signals_and_sites.sort(key=lambda sig: (sig.signal_kind, sig.parent_body_id, sig.name))
        nearby_systems.sort(key=lambda ns: ns.name)

        space_zone = classify_space_zone(
            in_planetary_ring=in_planetary_ring,
            status_flags=status_flags,
            fsd_state=fsd_state,
        )

        return MacroSystemView(
            star_system=star_system_name,
            system_address=active_sys_addr,
            star_pos=meta.get('star_pos') if meta else None,
            population=meta.get('population') if meta else None,
            allegiance=meta.get('allegiance', '') if meta else '',
            government=meta.get('government', '') if meta else '',
            economy=meta.get('economy', '') if meta else '',
            space_zone=space_zone,
            bodies=tuple(bodies),
            rings_and_belts=tuple(rings_and_belts),
            stations_and_ports=tuple(stations_and_ports),
            signals_and_sites=tuple(signals_and_sites),
            nearby_systems=tuple(nearby_systems),
            total_targets=int(cnt),
        )
