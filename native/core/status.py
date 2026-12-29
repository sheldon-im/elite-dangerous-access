"""Pure read-only ReadProcessMemory bridge for Elite Dangerous StatusManager.

Reads Frontier's live in-memory ``StatusManager`` singleton directly via a 1-hop
``.data`` pool pointer, bypassing the game's hardcoded 1.0-second ``Status.json``
disk-write throttle (``RVA 0x4DE165C = 1.0f`` in ``StatusManager::Update``).

Verified layout on ``EliteDangerous64.exe`` (build ``4.5.0.2``, ``b1e9c86c...``):
- 1-hop ``.data`` anchor: ``slab = *(u64*)(module_base + 0x6073110)``,
  ``status_mgr = slab + 0x80``, verified by ``*(u64*)(status_mgr) == module_base + 0x53EE170``.
- Fields (loaded from ``native/profiles/<build_id>.json`` ``struct_offsets.status_manager``):
  - ``+0x088``: ``f32`` disk throttle elapsed seconds
  - ``+0x08C``: ``u8`` dirty flag
  - ``+0x098..+0x0B7``: 32 x ``u8`` booleans packed into ``Flags`` (bits 0..31)
  - ``+0x0B8..+0x0CF``: 24 x ``u8`` booleans packed into ``Flags2`` (bits 0..23)
  - ``+0x0D0``: ``i32`` ``FireGroup``
  - ``+0x0D4, +0x0D8, +0x0DC``: 3 x ``i32`` ``Pips`` ``[SYS, ENG, WEP]``
  - ``+0x0E0``: ``i32`` ``GuiFocus``
  - ``+0x100``: ``i64`` ``Balance``
  - ``+0x108``: ``f32`` ``Latitude``, ``+0x10C``: ``f32`` ``Longitude``
  - ``+0x110``: ``f32`` ``Altitude`` (meters; rounded half-to-even to ``i32`` matching ``Status.json``, omitted on foot)
  - ``+0x114``: ``f32`` ``PlanetRadius``
  - ``+0x118``: ``f32`` ``FuelMain``, ``+0x11C``: ``f32`` ``FuelReservoir``
  - ``+0x120``: ``f32`` ``Cargo``
  - ``+0x124``: ``f32`` ``Gravity``, ``+0x128``: ``f32`` ``Oxygen``, ``+0x12C``: ``f32`` ``Health``, ``+0x130``: ``f32`` ``Temperature``
  - ``+0x134``: ``i32`` ``prev_heading`` (internal heading debounce slot, NOT ``Altitude``)
  - ``+0x138``: ``i32`` ``Heading``, ``+0x13C``: ``i32`` ``LegalState`` enum

Zero writes, zero injection, zero OCR; fail-closed on unknown builds, unverified altitude offsets, or races.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
import math
import struct
from typing import Any

from elite_access.native_client import NativeReadError
from native.core.build_profiles import BuildProfile, get_cached_build_profile, is_valid_build_id
from native.core.memory import _is_plausible_user_ptr, _packet_invalidated, _read_chunked
from native.collector.packet_session import PacketAnchorChanged

_LOGGER = logging.getLogger(__name__)
_WARNED_UNVERIFIED_ALTITUDE_BUILDS: set[str] = set()

LEGAL_STATE_NAMES: dict[int, str] = {
    0: 'Clean',
    1: 'IllegalCargo',
    2: 'Speeding',
    3: 'Wanted',
    4: 'Hostile',
    5: 'PassengerWanted',
    6: 'Warrant',
    7: 'Thargoid',
    8: 'Allied',
}


@dataclass(frozen=True)
class StatusManagerBuildProfile:
    pool_slab_rva: int
    slab_instance_offset: int
    vtable_rva: int


KNOWN_STATUS_PROFILES_BY_BUILD: dict[str, StatusManagerBuildProfile] = {
    'ed5a8f8cd10f9a80d3bda5badd7ba1d4fcfc15996c8c7e018852cb170e264b63': StatusManagerBuildProfile(
        pool_slab_rva=0x5FACE70,
        slab_instance_offset=0x80,
        vtable_rva=0x533AEF0,
    ),
    'acfbf3b2e497bb93390756dbb8c8e763982a22b14e790574a0f249bb1cbb18fd': StatusManagerBuildProfile(
        pool_slab_rva=0x6073100,
        slab_instance_offset=0x80,
        vtable_rva=0x53EDE80,
    ),
    'ab682e9ac14c595729e260b7ee952b396672b0865a4a841f6782c51ed26d229e': StatusManagerBuildProfile(
        pool_slab_rva=0x6073100,
        slab_instance_offset=0x80,
        vtable_rva=0x53EE0C0,
    ),
    'b1e9c86ca6c3d7ea693cc86972562cedd6251702b19d1e1565b37108378ae8ae': StatusManagerBuildProfile(
        pool_slab_rva=0x6073110,
        slab_instance_offset=0x80,
        vtable_rva=0x53EE170,
    ),
}
_STATUS_PROFILE_BASELINE: dict[str, StatusManagerBuildProfile] = dict(KNOWN_STATUS_PROFILES_BY_BUILD)


def resolve_status_profile_for_build(build_id: str | None) -> StatusManagerBuildProfile | None:
    """Resolve ``StatusManagerBuildProfile`` for ``build_id`` (BuildProfile-first)."""
    from native.core.profile_resolvers import resolve_status_profile  # noqa: PLC0415

    return resolve_status_profile(
        build_id,
        cls=StatusManagerBuildProfile,
        legacy_map=KNOWN_STATUS_PROFILES_BY_BUILD,
        baseline_map=_STATUS_PROFILE_BASELINE,
    )


@dataclass(frozen=True)
class StatusManagerFieldOffsets:
    """Validated per-build StatusManager field offsets (relative to instance base)."""

    elapsed_f32: int
    dirty_u8: int
    flags_base: int
    fire_group_i32: int
    pips_i32: int
    gui_focus_i32: int
    balance_i64: int
    latitude_f32: int
    longitude_f32: int
    altitude_f32: int | None
    planet_radius_f32: int
    fuel_main_f32: int
    fuel_reservoir_f32: int
    cargo_f32: int
    oxygen_f32: int
    health_f32: int
    heading_i32: int
    legal_state_i32: int
    min_read_size: int
    read_size: int


_CORE_STATUS_FIELD_SIZES: dict[str, int] = {
    'elapsed_f32': 4,
    'dirty_u8': 1,
    'flags_base': 56,
    'fire_group_i32': 4,
    'pips_i32': 12,
    'gui_focus_i32': 4,
    'balance_i64': 8,
    'latitude_f32': 4,
    'longitude_f32': 4,
    'planet_radius_f32': 4,
    'fuel_main_f32': 4,
    'fuel_reservoir_f32': 4,
    'cargo_f32': 4,
    'oxygen_f32': 4,
    'health_f32': 4,
    'heading_i32': 4,
    'legal_state_i32': 4,
}

# Historical builds without a bundled BuildProfile JSON keep verified core fields
# but fail closed on Altitude (never reading prev_heading at +0x134 or extrapolating +0x110).
_LEGACY_UNVERIFIED_ALTITUDE_OFFSETS = StatusManagerFieldOffsets(
    elapsed_f32=0x88,
    dirty_u8=0x8C,
    flags_base=0x98,
    fire_group_i32=0xD0,
    pips_i32=0xD4,
    gui_focus_i32=0xE0,
    balance_i64=0x100,
    latitude_f32=0x108,
    longitude_f32=0x10C,
    altitude_f32=None,
    planet_radius_f32=0x114,
    fuel_main_f32=0x118,
    fuel_reservoir_f32=0x11C,
    cargo_f32=0x120,
    oxygen_f32=0x128,
    health_f32=0x12C,
    heading_i32=0x138,
    legal_state_i32=0x13C,
    min_read_size=0x140,
    read_size=0x150,
)


def _is_valid_field_offset(value: Any) -> bool:
    return type(value) is int and 0x08 <= value <= 0x1000


def resolve_status_manager_offsets(
    build_id: str | None,
    *,
    profile: BuildProfile | None = None,
) -> StatusManagerFieldOffsets | None:
    """Resolve verified StatusManager field offsets for ``build_id``.

    Uses ``profile`` (or cached bundled profile) when present. Historical builds in
    ``KNOWN_STATUS_PROFILES_BY_BUILD`` without a bundled profile keep verified fields
    while failing closed with ``altitude_f32=None``. Malformed, partial, or unknown
    builds return ``None``.
    """
    if profile is None:
        if not is_valid_build_id(build_id):
            return None
        profile = get_cached_build_profile(build_id)
    if profile is not None:
        sm = profile.struct_offsets.get('status_manager')
        if not isinstance(sm, Mapping):
            return None
        parsed: dict[str, int] = {}
        for key in _CORE_STATUS_FIELD_SIZES:
            val = sm.get(key)
            if not _is_valid_field_offset(val):
                return None
            parsed[key] = val
        altitude_f32: int | None = None
        if 'altitude_f32' in sm:
            alt_val = sm['altitude_f32']
            if not _is_valid_field_offset(alt_val) or alt_val == parsed['heading_i32']:
                return None
            altitude_f32 = alt_val
        ends = [parsed[k] + sz for k, sz in _CORE_STATUS_FIELD_SIZES.items()]
        if altitude_f32 is not None:
            ends.append(altitude_f32 + 4)
        min_read_size = max(ends)
        read_size = max(0x150, (min_read_size + 0x0F) & ~0x0F)
        return StatusManagerFieldOffsets(
            elapsed_f32=parsed['elapsed_f32'],
            dirty_u8=parsed['dirty_u8'],
            flags_base=parsed['flags_base'],
            fire_group_i32=parsed['fire_group_i32'],
            pips_i32=parsed['pips_i32'],
            gui_focus_i32=parsed['gui_focus_i32'],
            balance_i64=parsed['balance_i64'],
            latitude_f32=parsed['latitude_f32'],
            longitude_f32=parsed['longitude_f32'],
            altitude_f32=altitude_f32,
            planet_radius_f32=parsed['planet_radius_f32'],
            fuel_main_f32=parsed['fuel_main_f32'],
            fuel_reservoir_f32=parsed['fuel_reservoir_f32'],
            cargo_f32=parsed['cargo_f32'],
            oxygen_f32=parsed['oxygen_f32'],
            health_f32=parsed['health_f32'],
            heading_i32=parsed['heading_i32'],
            legal_state_i32=parsed['legal_state_i32'],
            min_read_size=min_read_size,
            read_size=read_size,
        )
    if isinstance(build_id, str) and resolve_status_profile_for_build(build_id) is not None:
        return _LEGACY_UNVERIFIED_ALTITUDE_OFFSETS
    return None


@dataclass(frozen=True)
class LiveStatusSnapshot:
    flags: int
    flags2: int
    fire_group: int
    pips: tuple[int, int, int]
    gui_focus: int
    balance: int
    fuel_main: float
    fuel_reservoir: float
    cargo: float
    latitude: float | None
    longitude: float | None
    heading: int
    altitude: int | None
    planet_radius: float
    legal_state: str | None
    disk_throttle_elapsed_s: float
    dirty: bool
    status_mgr_addr: int
    oxygen: float | None = None
    health: float | None = None

    @property
    def is_transient_zero_frame(self) -> bool:
        """True when ExternalToolsDataStore/StatusManager is transiently zeroed mid-spawn.

        During SupercruiseExit / FSDJump instance transitions, Frontier's live StatusManager
        briefly holds InMainShip (bit 24) with pips=(0, 0, 0) and fuel=(0.0, 0.0) for ~200-300ms
        before the normal-space ship finishes spawning. A live spawned ship always has non-zero
        distributor pips or non-zero fuel.
        """
        in_main_ship = bool(self.flags & (1 << 24))
        docked_or_landed = bool(self.flags & ((1 << 0) | (1 << 1)))
        return bool(
            in_main_ship
            and not docked_or_landed
            and self.pips == (0, 0, 0)
            and self.fuel_main <= 0.0
            and self.fuel_reservoir <= 0.0
        )

    def to_status_dict(self) -> dict[str, Any]:
        """Return a Status.json-compatible dictionary directly from live RAM."""
        out: dict[str, Any] = {
            'event': 'Status',
            'Flags': self.flags,
            'Flags2': self.flags2,
            'Pips': list(self.pips),
            'FireGroup': self.fire_group,
            'GuiFocus': self.gui_focus,
            'Fuel': {
                'FuelMain': round(self.fuel_main, 6),
                'FuelReservoir': round(self.fuel_reservoir, 6),
            },
            'Cargo': round(self.cargo, 6),
            'Balance': self.balance,
        }
        if self.legal_state is not None:
            out['LegalState'] = self.legal_state
        on_foot = bool(self.flags2 & 1)
        if on_foot:
            if self.oxygen is not None and math.isfinite(self.oxygen) and 0.0 <= self.oxygen <= 1.0:
                out['Oxygen'] = round(self.oxygen, 6)
            if self.health is not None and math.isfinite(self.health) and 0.0 <= self.health <= 1.0:
                out['Health'] = round(self.health, 6)
        has_lat_lon = bool(self.flags & (1 << 21))
        if has_lat_lon and self.latitude is not None and self.longitude is not None:
            out['Latitude'] = self.latitude
            out['Longitude'] = self.longitude
            out['Heading'] = self.heading
            if not on_foot and self.altitude is not None:
                out['Altitude'] = self.altitude
            if self.planet_radius > 0.0:
                out['PlanetRadius'] = self.planet_radius
        return out


class NativeStatusBridge:
    """Cached, 1-hop pure read-only reader for live ExternalToolsDataStore / StatusManager RAM."""

    ETDS_SUBSYSTEM_OFFSETS: dict[str, int] = {
        'telemetry_service': 0x208,
        'journal_logging': 0x218,
        'operations_scenario': 0x228,
        'player_manager': 0x230,
        'wing_manager': 0x248,
        'micro_resource_manager': 0x258,
        'game_telemetry': 0x268,
        'cargo_bay': 0x280,
        'defence_system': 0x2B0,
        'docking': 0x2C8,
        'fuel_scoop': 0x2E0,
        'fuel_manager': 0x2F8,
        'heat_manager': 0x310,
        'energy_manager': 0x358,
        'ship_control': 0x388,
        'hyperdrive': 0x3A0,
        'altitude': 0x3E8,
        'planet_proximity': 0x400,
        'night_vision': 0x418,
        'taxi': 0x430,
        'planet_gravity': 0x448,
        'location_targeting': 0x4A8,
        'vessel_ownership': 0x4D8,
        'auto_cruise': 0x508,
        'vessel_info': 0x520,
        'ui_module_manager': 0x550,
        'orbital_hud': 0x580,
        'npc_crew': 0x5E8,
    }

    def __init__(self) -> None:
        self._cached_ident: tuple[str, int, str, int] | None = None
        self._slab_base: int = 0
        self._status_mgr: int = 0
        self._profile: StatusManagerBuildProfile | None = None
        self._field_offsets: StatusManagerFieldOffsets | None = None

    def invalidate(self) -> None:
        self._cached_ident = None
        self._slab_base = 0
        self._status_mgr = 0
        self._profile = None
        self._field_offsets = None

    def _resolve_identity_and_profile(
        self,
        session,
        game: dict[str, Any],
    ) -> tuple[tuple[str, int, str, int], StatusManagerBuildProfile, StatusManagerFieldOffsets, int] | None:
        build_id = getattr(session, 'build_id', None) or game.get('build_id')
        pid = game.get('pid')
        creation = str(game.get('creation', ''))
        mb = getattr(session, 'module_base', None)
        if not isinstance(build_id, str) or type(pid) is not int or not creation or not isinstance(mb, int) or mb <= 0:
            return None
        profile = resolve_status_profile_for_build(build_id)
        if profile is None:
            return None
        offsets = resolve_status_manager_offsets(build_id)
        if offsets is None:
            return None
        if offsets.altitude_f32 is None and build_id not in _WARNED_UNVERIFIED_ALTITUDE_BUILDS:
            _WARNED_UNVERIFIED_ALTITUDE_BUILDS.add(build_id)
            _LOGGER.warning(
                'StatusManager altitude offset unverified for build %s; withholding live Altitude (fail-closed)',
                build_id[:12],
            )
        return (build_id, pid, creation, mb), profile, offsets, mb

    def _resolve(
        self,
        session,
        game: dict[str, Any],
    ) -> tuple[int, int, StatusManagerBuildProfile, StatusManagerFieldOffsets] | None:
        resolved_cfg = self._resolve_identity_and_profile(session, game)
        if resolved_cfg is None:
            return None
        ident, profile, offsets, mb = resolved_cfg
        if (
            self._cached_ident == ident
            and self._status_mgr
            and self._profile == profile
            and self._field_offsets == offsets
        ):
            return self._slab_base, self._status_mgr, profile, offsets

        self.invalidate()
        slab_raw = session.module_batch([(profile.pool_slab_rva, 8)])[0]
        slab_base = struct.unpack('<Q', slab_raw)[0]
        if not _is_plausible_user_ptr(slab_base):
            return None
        expected_vt = mb + profile.vtable_rva
        status_mgr = slab_base + profile.slab_instance_offset
        try:
            vt_raw = session.read(status_mgr, 8, mb + profile.pool_slab_rva, slab_base, 0x200)
        except PacketAnchorChanged:
            if _packet_invalidated(session):
                raise
            return None
        except (NativeReadError, ValueError):
            return None
        if struct.unpack('<Q', vt_raw)[0] != expected_vt:
            # After star-system transitions or cockpit recreation, Cobra's slab allocator
            # can place the new StatusManager instance past slot 0 (e.g. +0x6a8).
            # Scan the slab (<= 64KB in one fast read) to re-lock automatically.
            slab_size = 0x8000
            try:
                hdr = session.read(slab_base, 0x50, mb + profile.pool_slab_rva, slab_base, 0x200)
                if len(hdr) >= 0x50:
                    raw_sz = struct.unpack_from('<Q', hdr, 0x48)[0]
                    if 0x1000 <= raw_sz <= 0x10000:
                        slab_size = int(raw_sz)
            except PacketAnchorChanged:
                if _packet_invalidated(session):
                    raise
            except (NativeReadError, ValueError):
                pass
            try:
                slab_buf = _read_chunked(session, slab_base, slab_size, mb + profile.pool_slab_rva, slab_base, slab_size + 0x200)
            except PacketAnchorChanged:
                if _packet_invalidated(session):
                    raise
                return None
            except (NativeReadError, ValueError):
                return None
            found_addr = 0
            limit = len(slab_buf) - offsets.read_size
            for off in range(profile.slab_instance_offset, max(profile.slab_instance_offset, limit + 1), 8):
                if struct.unpack_from('<Q', slab_buf, off)[0] == expected_vt:
                    found_addr = slab_base + off
                    break
            if not found_addr:
                return None
            status_mgr = found_addr

        self._cached_ident = ident
        self._slab_base = slab_base
        self._status_mgr = status_mgr
        self._profile = profile
        self._field_offsets = offsets
        return slab_base, status_mgr, profile, offsets

    @staticmethod
    def _parse_raw_snapshot(
        raw: bytes,
        status_mgr: int,
        offsets: StatusManagerFieldOffsets,
    ) -> LiveStatusSnapshot:
        fb = raw[offsets.flags_base:offsets.flags_base + 56]
        flags = 0
        for i in range(32):
            if fb[i]:
                flags |= (1 << i)
        flags2 = 0
        for i in range(24):
            if fb[32 + i]:
                flags2 |= (1 << i)

        elapsed = struct.unpack_from('<f', raw, offsets.elapsed_f32)[0]
        dirty = bool(raw[offsets.dirty_u8])
        fire_group = struct.unpack_from('<i', raw, offsets.fire_group_i32)[0]
        pip_sys, pip_eng, pip_wep = struct.unpack_from('<3i', raw, offsets.pips_i32)
        gui_focus = struct.unpack_from('<i', raw, offsets.gui_focus_i32)[0]
        balance = struct.unpack_from('<q', raw, offsets.balance_i64)[0]
        lat = struct.unpack_from('<f', raw, offsets.latitude_f32)[0]
        lon = struct.unpack_from('<f', raw, offsets.longitude_f32)[0]
        planet_rad = struct.unpack_from('<f', raw, offsets.planet_radius_f32)[0]
        fuel_main = struct.unpack_from('<f', raw, offsets.fuel_main_f32)[0]
        fuel_res = struct.unpack_from('<f', raw, offsets.fuel_reservoir_f32)[0]
        cargo = struct.unpack_from('<f', raw, offsets.cargo_f32)[0]
        oxygen_raw = struct.unpack_from('<f', raw, offsets.oxygen_f32)[0]
        health_raw = struct.unpack_from('<f', raw, offsets.health_f32)[0]
        altitude: int | None = None
        if offsets.altitude_f32 is not None:
            alt_raw = struct.unpack_from('<f', raw, offsets.altitude_f32)[0]
            if math.isfinite(alt_raw) and -10_000.0 <= alt_raw <= 1e9:
                altitude = int(round(alt_raw))
        heading = struct.unpack_from('<i', raw, offsets.heading_i32)[0]
        legal_idx = struct.unpack_from('<i', raw, offsets.legal_state_i32)[0]

        def _clean_float(val: float, default: float = 0.0) -> float:
            return float(val) if math.isfinite(val) else default

        def _clean_unit_float(val: float) -> float | None:
            return float(val) if math.isfinite(val) and 0.0 <= val <= 1.0 else None

        return LiveStatusSnapshot(
            flags=flags,
            flags2=flags2,
            fire_group=int(fire_group),
            pips=(int(pip_sys), int(pip_eng), int(pip_wep)),
            gui_focus=int(gui_focus),
            balance=int(balance),
            fuel_main=_clean_float(fuel_main),
            fuel_reservoir=_clean_float(fuel_res),
            cargo=_clean_float(cargo),
            latitude=float(lat) if math.isfinite(lat) else None,
            longitude=float(lon) if math.isfinite(lon) else None,
            heading=int(heading),
            altitude=altitude,
            planet_radius=_clean_float(planet_rad),
            legal_state=LEGAL_STATE_NAMES.get(int(legal_idx)),
            disk_throttle_elapsed_s=_clean_float(elapsed),
            dirty=dirty,
            status_mgr_addr=status_mgr,
            oxygen=_clean_unit_float(oxygen_raw),
            health=_clean_unit_float(health_raw),
        )

    def read_status_bundle(self, session, game: dict[str, Any]) -> tuple[bool, LiveStatusSnapshot | None]:
        """Read StatusManager in one collector bundle round-trip when supported."""
        resolved_cfg = self._resolve_identity_and_profile(session, game)
        if resolved_cfg is None:
            return True, None
        ident, profile, offsets, mb = resolved_cfg
        expected_vt = mb + profile.vtable_rva

        if (
            self._cached_ident == ident
            and self._status_mgr
            and self._profile == profile
            and self._field_offsets == offsets
        ):
            slab_base = self._slab_base
            status_mgr = self._status_mgr
            read_span = max(offsets.read_size + 0x1B0, (status_mgr - slab_base) + offsets.read_size + 0x1B0)
            try:
                res = session.bundle(
                    4,
                    400,
                    [{
                        'op': 'read',
                        'address': status_mgr,
                        'size': offsets.read_size,
                        'owner_slot': mb + profile.pool_slab_rva,
                        'expected_owner': slab_base,
                        'span': read_span,
                    }],
                    fast=True,
                )
            except PacketAnchorChanged:
                self.invalidate()
                raise
            except (NativeReadError, ValueError, KeyError, IndexError, struct.error):
                self.invalidate()
                return True, None
            raw = res['results'][0]['bytes']
            if len(raw) < offsets.min_read_size or struct.unpack_from('<Q', raw, 0)[0] != expected_vt:
                self.invalidate()
                return True, None
            return True, self._parse_raw_snapshot(raw, status_mgr, offsets)

        self.invalidate()
        cold_span = offsets.read_size + profile.slab_instance_offset + 0x1B0
        try:
            res = session.bundle(
                4,
                400,
                [
                    {'op': 'module', 'rva': profile.pool_slab_rva, 'size': 8},
                    {
                        'op': 'read',
                        'address': {'ref_op': 0, 'ref_item': 0, 'byte_off': 0, 'add': profile.slab_instance_offset},
                        'size': offsets.read_size,
                        'owner_slot': mb + profile.pool_slab_rva,
                        'expected_owner': {'ref_op': 0, 'ref_item': 0, 'byte_off': 0, 'add': 0},
                        'span': cold_span,
                    },
                ],
                fast=True,
            )
        except PacketAnchorChanged:
            raise
        except (NativeReadError, ValueError, KeyError, IndexError, struct.error) as exc:
            if getattr(exc, 'args', None) and exc.args[0] == 'absolute_read_requires_bounded_owner_anchor':
                return True, None
            return False, None
        slab_bytes = res['results'][0]['bytes']
        if len(slab_bytes) < 8:
            return True, None
        slab_base = struct.unpack('<Q', slab_bytes[:8])[0]
        if not _is_plausible_user_ptr(slab_base):
            return True, None
        raw = res['results'][1]['bytes']
        if len(raw) < offsets.min_read_size:
            return True, None
        if struct.unpack_from('<Q', raw, 0)[0] != expected_vt:
            return False, None
        status_mgr = slab_base + profile.slab_instance_offset
        self._cached_ident = ident
        self._slab_base = slab_base
        self._status_mgr = status_mgr
        self._profile = profile
        self._field_offsets = offsets
        return True, self._parse_raw_snapshot(raw, status_mgr, offsets)

    def read_snapshot(self, session, game: dict[str, Any]) -> LiveStatusSnapshot | None:
        """Read live StatusManager fields in a single ~0.4ms owned read inside an active packet."""
        resolved = self._resolve(session, game)
        if resolved is None:
            return None
        slab_base, status_mgr, profile, offsets = resolved
        mb = session.module_base
        read_span = max(offsets.read_size + 0x1B0, (status_mgr - slab_base) + offsets.read_size + 0x1B0)
        try:
            raw = session.read(status_mgr, offsets.read_size, mb + profile.pool_slab_rva, slab_base, read_span)
        except PacketAnchorChanged:
            self.invalidate()
            if _packet_invalidated(session):
                raise
            return None
        except (NativeReadError, ValueError):
            self.invalidate()
            return None
        if len(raw) < offsets.min_read_size or struct.unpack_from('<Q', raw, 0)[0] != mb + profile.vtable_rva:
            self.invalidate()
            return None
        return self._parse_raw_snapshot(raw, status_mgr, offsets)

    def read_etds_subsystems(self, session, game: dict[str, Any]) -> dict[str, int] | None:
        """Read 1-hop live subsystem interface pointers from ExternalToolsDataStore (+0x208..+0x5F0)."""
        resolved = self._resolve(session, game)
        if resolved is None:
            return None
        slab_base, status_mgr, profile, _ = resolved
        mb = session.module_base
        read_span = max(0x640, (status_mgr - slab_base) + 0x640)
        try:
            raw = _read_chunked(session, status_mgr + 0x208, 0x3E8, mb + profile.pool_slab_rva, slab_base, read_span)
        except PacketAnchorChanged:
            self.invalidate()
            if _packet_invalidated(session):
                raise
            return None
        except (NativeReadError, ValueError):
            self.invalidate()
            return None
        if len(raw) < 0x3E8:
            return None
        out: dict[str, int] = {}
        for name, off in self.ETDS_SUBSYSTEM_OFFSETS.items():
            rel = off - 0x208
            if 0 <= rel <= len(raw) - 8:
                ptr = struct.unpack_from('<Q', raw, rel)[0]
                if _is_plausible_user_ptr(ptr):
                    out[name] = ptr
        return out
